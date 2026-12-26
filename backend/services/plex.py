from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any, TypeAlias
from urllib.parse import quote_plus
from xml.etree import ElementTree as ET

import niquests
from niquests.exceptions import HTTPError, ReadTimeout
from tenacity import (
    retry,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from backend.core.codecs import (
    normalize_audio_codec_family,
    normalize_video_codec_family,
)
from backend.core.logger import LOG
from backend.core.operation_diagnostics import observe_step
from backend.core.tmdb import AsyncTMDBClient
from backend.core.utils.filesystem import normalize_fpath
from backend.core.utils.language import normalize_language, normalize_languages
from backend.core.utils.misc import as_float, as_int, normalize_name_list
from backend.core.utils.request import (
    format_http_failure,
    service_session,
    should_retry_on_status,
)
from backend.core.utils.resolution import guesstimate_resolution
from backend.enums import LeavingSoonCollectionSort, MediaType, Service
from backend.models.live_playback import PlaybackSnapshot
from backend.models.media import (
    AggregatedEpisodeData,
    AggregatedMovieData,
    AggregatedSeasonData,
    AggregatedSeriesData,
    EpisodeVersionData,
    ExternalIDs,
    MediaWatchSnapshot,
    MovieVersionData,
    WatchUserDirectoryEntry,
)
from backend.models.services.health import HealthResult
from backend.models.services.plex import PlexMovie, PlexSeries
from backend.services.live_sessions import plex_sessions, resolve_session_paths
from backend.services.playback_guard import (
    guard_native_removal,
    playback_step_completed,
)
from backend.utils.helpers import LeavingSoonVisibility, order_leaving_soon_item_ids

# history tuple (total_view_count, max_last_viewed_at, distinct_user_count)
_HistEntry = tuple[int, datetime | None, int]
JsonDict: TypeAlias = dict[str, Any]
JsonList: TypeAlias = list[JsonDict]
JsonPayload: TypeAlias = JsonDict | JsonList
# Plex attributes the server owner's plays to account id 1 in history payloads.
PLEX_OWNER_ACCOUNT_ID = "1"
_METADATA_BATCH_SIZE = 50
_EPISODE_METADATA_BATCH_SIZE = 100
_SECTION_METADATA_PAGE_SIZE = 1000
_COLLECTION_PAGE_SIZE = 100
_COLLECTION_BATCH_SIZE = 100
_COLLECTION_URL_BUDGET = 8_192
# Plex's collection order advanced setting; DEFAULT is absent on purpose so
# it never touches whatever the user already picked for the collection.
_PLEX_COLLECTION_SORT_PREFS = {
    LeavingSoonCollectionSort.ALPHA: "1",
    LeavingSoonCollectionSort.LEAVING_SOONEST: "2",
}
_ANIME_LIST_URL = (
    "https://raw.githubusercontent.com/Anime-Lists/anime-lists/"
    "master/anime-list-full.xml"
)
_HAMA_ID_RE = re.compile(
    r"^(?P<provider>anidb[2-9]?|tvdb[2-9]?|tmdb|tsdb|imdb)-(?P<id>[^/?]+)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _ExternalIDCandidates:
    tmdb: int | None = None
    imdb: str | None = None
    tvdb: str | None = None
    anidb: str | None = None


@dataclass(frozen=True, slots=True)
class _AnimeListIDs:
    tmdb_movie: int | None = None
    tmdb_series: int | None = None
    imdb: str | None = None
    tvdb: str | None = None


def _history_record_rating_key(record: Mapping[str, object], field: str) -> str:
    """Extract a Plex rating key from either its scalar or metadata-path form."""
    direct = str(record.get(field) or "").strip()
    if direct:
        return direct

    path_field = {
        "ratingKey": "key",
        "parentRatingKey": "parentKey",
        "grandparentRatingKey": "grandparentKey",
    }.get(field)
    path = str(record.get(path_field) or "").strip() if path_field else ""
    if not path:
        return ""
    return PurePosixPath(path.rstrip("/")).name


def normalize_plex_history_guid(value: object, media_type: str) -> str | None:
    """Normalize matchable Plex GUIDs from history or current library metadata."""
    if not isinstance(value, str):
        return None
    guid = value.strip().partition("?")[0]
    scheme, _, path = guid.partition("://")
    if scheme == "plex":
        if media_type == "movie":
            path = path.partition("/edition/")[0]
        kind, _, item_id = path.partition("/")
        if kind == media_type and item_id.isalnum():
            return f"plex://{path}"
    elif path and (scheme == "tmdb" or scheme.startswith("com.plexapp.agents.")):
        return guid
    return None


class _HistoryAggregate:
    __slots__ = ("account_ids", "last_viewed_at", "view_count")

    def __init__(self) -> None:
        self.view_count = 0
        self.last_viewed_at: datetime | None = None
        self.account_ids: set[str] = set()

    def add(self, viewed_at: datetime | None, account_id: str) -> None:
        self.view_count += 1
        if viewed_at is not None and (
            self.last_viewed_at is None or viewed_at > self.last_viewed_at
        ):
            self.last_viewed_at = viewed_at
        if account_id:
            self.account_ids.add(account_id)

    def as_entry(self) -> _HistEntry:
        return (self.view_count, self.last_viewed_at, len(self.account_ids))


class PlexHistoryIncompleteError(Exception):
    """A history page failed, so the records fetched so far are only partial.

    Callers must not treat the partial records as the full history: an item
    missing from them may simply sit on a page that never arrived.
    """

    def __init__(self, records: JsonList, reason: str) -> None:
        super().__init__(reason)
        self.records = records


class PlexService:
    """Plex media server backend."""

    __slots__ = (
        "token",
        "plex_url",
        "session",
        "_plex_client_identifier",
        "_plex_user_map_cache",
        "_plex_user_map_expires_at",
        "_plex_user_map_ttl",
        "_history_records_cache",
        "_history_records_cache_expires_at",
        "_history_records_ttl",
        "_anidb_mappings",
        "_anidb_mappings_expires_at",
        "_external_id_resolution_cache",
    )

    def __init__(self, token: str, plex_url: str) -> None:
        self.token = token
        self.plex_url = plex_url.rstrip("/")
        self._plex_client_identifier = "reclaimerr"
        self._plex_user_map_cache: dict[str, str] | None = None
        self._plex_user_map_expires_at: datetime | None = None
        self._plex_user_map_ttl = timedelta(minutes=15)
        self._history_records_cache: dict[tuple[tuple[str, ...], int], JsonList] = {}
        self._history_records_cache_expires_at: dict[
            tuple[tuple[str, ...], int], datetime
        ] = {}
        self._history_records_ttl = timedelta(minutes=2)
        self._anidb_mappings: dict[str, _AnimeListIDs] | None = None
        self._anidb_mappings_expires_at: datetime | None = None
        self._external_id_resolution_cache: dict[tuple[MediaType, str, str], int] = {}

        self.session = service_session(timeout=300)
        self.session.headers.update(
            {
                "X-Plex-Token": self.token,
                "X-Plex-Client-Identifier": self._plex_client_identifier,
                "Accept": "application/json",
            }
        )

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=(
            retry_if_exception_type((ConnectionError, TimeoutError, ReadTimeout))
            | retry_if_exception(should_retry_on_status)
        ),
    )
    async def _make_request(
        self, endpoint: str, params: JsonDict | None = None, **kwargs: Any
    ) -> tuple[JsonPayload, int | None]:
        """Make HTTP request to Plex API with automatic retry."""
        response = await self.session.get(
            f"{self.plex_url}/{endpoint}", params=params, **kwargs
        )
        response.raise_for_status()
        return response.json(), response.status_code

    @staticmethod
    def _fromtimestamp(ts: object) -> datetime | None:
        """Safe wrapper around datetime.fromtimestamp (returns None for invalid/out of range values)."""
        if not ts:
            return None
        try:
            return datetime.fromtimestamp(int(str(ts)), tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None

    async def get_series_episode_order(
        self, item_id: str, *, library_orders: dict[str, str | None] | None = None
    ) -> str | None:
        """Read a show's override, resolving an inherited library preference."""
        from backend.services.episode_ordering import normalize_episode_order

        data, _ = await self._make_request(f"library/metadata/{item_id}", timeout=10)
        if not isinstance(data, dict):
            return None
        items = data.get("MediaContainer", {}).get("Metadata", [])
        if len(items) != 1:
            return None
        item = items[0]
        override = item.get("showOrdering")
        if override:
            return normalize_episode_order(override)
        section_id = item.get("librarySectionID")
        if not section_id:
            return None
        section_key = str(section_id)
        if library_orders is not None and section_key in library_orders:
            return library_orders[section_key]
        prefs, _ = await self._make_request(
            f"library/sections/{section_id}/prefs", timeout=10
        )
        if not isinstance(prefs, dict):
            return None
        for setting in prefs.get("MediaContainer", {}).get("Setting", []):
            if setting.get("id") == "showOrdering":
                order = normalize_episode_order(setting.get("value"))
                if library_orders is not None:
                    library_orders[section_key] = order
                return order
        if library_orders is not None:
            library_orders[section_key] = None
        return None

    async def get_live_sessions(self) -> PlaybackSnapshot:
        """Fetch live playback under the guard's total 10-second timeout."""
        response = await self.session.get(
            f"{self.plex_url}/status/sessions", timeout=10
        )
        response.raise_for_status()
        return await resolve_session_paths(
            self, Service.PLEX, plex_sessions(response.json())
        )

    async def health(self) -> HealthResult:
        """Check server health and API key, reporting why it failed."""
        try:
            response, status_code = await self._make_request("identity")
        except Exception as exc:
            return HealthResult.failed(
                format_http_failure(action="Plex health check", exception=exc)
            )
        if status_code == 200 and self._check_plex_healthy(response):
            return HealthResult.healthy()
        return HealthResult.failed(
            "Plex identity endpoint did not identify a Plex server "
            f"(status={status_code})"
        )

    def clear_transient_caches(self) -> None:
        """Clear large short-lived caches retained between task runs."""
        self._history_records_cache.clear()
        self._history_records_cache_expires_at.clear()

    @observe_step(
        "provider_delete",
        subject="provider_request",
        provider="plex",
        reference="rating_key",
    )
    async def delete_item(self, rating_key: str) -> None:
        """Delete an item (movie or series) from Plex.

        Args:
            rating_key: Plex rating key (item ID)
        """
        await guard_native_removal(self, Service.PLEX, rating_key)
        try:
            response = await self.session.delete(
                f"{self.plex_url}/library/metadata/{rating_key}"
            )
            response.raise_for_status()
            playback_step_completed("Media-server deletion completed")
            LOG.debug(f"Deleted Plex item {rating_key}")
        except Exception as e:
            raise ValueError(
                format_http_failure(
                    action=f"Failed to delete Plex item {rating_key}",
                    exception=e,
                )
            ) from e

    @observe_step(
        "provider_delete",
        subject="provider_request",
        provider="plex",
        reference="media_item_id",
    )
    async def delete_movie_version(self, rating_key: str, media_item_id: str) -> None:
        """Deletes one media version from a Plex metadata item."""
        await guard_native_removal(self, Service.PLEX, rating_key, media_item_id)
        try:
            response = await self.session.delete(
                f"{self.plex_url}/library/metadata/{rating_key}/media/{media_item_id}"
            )
            response.raise_for_status()
            playback_step_completed("Media-server deletion completed")
            LOG.debug(f"Deleted Plex media item {media_item_id} from {rating_key}")
        except Exception as e:
            raise ValueError(
                format_http_failure(
                    action=(
                        f"Failed to delete Plex media item {media_item_id} from {rating_key}"
                    ),
                    exception=e,
                )
            ) from e

    async def sync_leaving_soon_collections(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = (
            LeavingSoonCollectionSort.DEFAULT
        ),
        item_deadlines: Mapping[str, datetime] | None = None,
        movie_poster: bytes | None = None,
        series_poster: bytes | None = None,
        movie_thumb: bytes | None = None,
        series_thumb: bytes | None = None,
        collection_visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        """Sync managed Leaving Soon collections for movies and series.

        Titles are supplied by the caller; a blank title skips that half.
        `item_deadlines` maps a rating key to its auto-delete deadline and is
        only read for the `leaving_soonest` sort. The posters, when given, are
        re-applied to every collection this sync creates - Plex rebuilds these
        collections from scratch each run, so artwork does not survive on its
        own. `collection_visibility` is re-applied the same way.

        The thumbs are accepted and ignored: a Plex collection's thumb is its
        poster, so there is no separate landscape image to set.
        """
        del movie_thumb, series_thumb
        if movie_title := str(movie_title or "").strip():
            await self._sync_leaving_soon_collection_for_type(
                section_type="movie",
                collection_title=movie_title,
                expected_item_ids=movie_item_ids,
                collection_sort=collection_sort,
                item_deadlines=item_deadlines,
                poster=movie_poster,
                visibility=collection_visibility,
            )
        if series_title := str(series_title or "").strip():
            await self._sync_leaving_soon_collection_for_type(
                section_type="show",
                collection_title=series_title,
                expected_item_ids=series_item_ids,
                collection_sort=collection_sort,
                item_deadlines=item_deadlines,
                poster=series_poster,
                visibility=collection_visibility,
            )

    async def delete_leaving_soon_collections(
        self,
        *,
        movie_title: str | None = None,
        series_title: str | None = None,
    ) -> None:
        """Delete managed Leaving Soon collections by title."""
        await self.sync_leaving_soon_collections(
            movie_title=movie_title,
            series_title=series_title,
            movie_item_ids=set(),
            series_item_ids=set(),
        )

    async def prune_leaving_soon_items(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = (
            LeavingSoonCollectionSort.DEFAULT
        ),
        movie_poster: bytes | None = None,
        series_poster: bytes | None = None,
        collection_visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        """Remove items from managed collections before destructive media actions."""
        if movie_title := str(movie_title or "").strip():
            await self._prune_leaving_soon_collection_for_type(
                section_type="movie",
                collection_title=movie_title,
                item_ids=movie_item_ids,
                collection_sort=collection_sort,
                poster=movie_poster,
                visibility=collection_visibility,
            )
        if series_title := str(series_title or "").strip():
            await self._prune_leaving_soon_collection_for_type(
                section_type="show",
                collection_title=series_title,
                item_ids=series_item_ids,
                collection_sort=collection_sort,
                poster=series_poster,
                visibility=collection_visibility,
            )

    async def _prune_leaving_soon_collection_for_type(
        self,
        *,
        section_type: str,
        collection_title: str,
        item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = (
            LeavingSoonCollectionSort.DEFAULT
        ),
        poster: bytes | None = None,
        visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        normalized_item_ids = {
            str(item_id).strip() for item_id in item_ids if str(item_id).strip()
        }
        if not normalized_item_ids:
            return

        section_ids = await self._get_section_ids_by_type(section_type)
        for section_id in section_ids:
            collection_ids = await self._find_collection_ids_by_title(
                section_id=section_id,
                collection_title=collection_title,
            )
            for collection_id in tuple(collection_ids):
                current_item_ids = await self._get_collection_child_ids_ordered(
                    collection_id, require_complete=True
                )
                if not set(current_item_ids).intersection(normalized_item_ids):
                    continue
                # keep survivors in the order Plex already shows them, so a
                # prune does not scramble the collection between the media
                # action and the reconcile that follows it
                remaining_item_ids = [
                    item_id
                    for item_id in current_item_ids
                    if item_id not in normalized_item_ids
                ]
                new_collection_id = await self._replace_collection(
                    section_id=section_id,
                    section_type=section_type,
                    collection_title=collection_title,
                    existing_collection_ids=tuple(collection_ids),
                    replaced_collection_ids=[collection_id],
                    ordered_item_ids=remaining_item_ids,
                    collection_sort=collection_sort,
                    poster=poster,
                    visibility=visibility,
                )
                if new_collection_id is not None:
                    collection_ids.append(new_collection_id)

    async def _sync_leaving_soon_collection_for_type(
        self,
        *,
        section_type: str,
        collection_title: str,
        expected_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = (
            LeavingSoonCollectionSort.DEFAULT
        ),
        item_deadlines: Mapping[str, datetime] | None = None,
        poster: bytes | None = None,
        visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        section_ids = await self._get_section_ids_by_type(section_type)
        if not section_ids:
            return

        normalized_expected_ids = {
            str(item_id).strip()
            for item_id in expected_item_ids
            if str(item_id).strip()
        }
        expected_section_by_item_id = await self._resolve_item_section_ids(
            normalized_expected_ids
        )
        for section_id in section_ids:
            section_expected_ids = {
                item_id
                for item_id in normalized_expected_ids
                if expected_section_by_item_id.get(item_id) == section_id
            }
            existing_collection_ids = await self._find_collection_ids_by_title(
                section_id=section_id,
                collection_title=collection_title,
            )
            ordered_item_ids = order_leaving_soon_item_ids(
                section_expected_ids,
                collection_sort=collection_sort,
                item_deadlines=item_deadlines,
            )
            await self._replace_collection(
                section_id=section_id,
                section_type=section_type,
                collection_title=collection_title,
                existing_collection_ids=existing_collection_ids,
                replaced_collection_ids=existing_collection_ids,
                ordered_item_ids=ordered_item_ids,
                collection_sort=collection_sort,
                poster=poster,
                visibility=visibility,
            )

    async def _replace_collection(
        self,
        *,
        section_id: str,
        section_type: str,
        collection_title: str,
        existing_collection_ids: Sequence[str],
        replaced_collection_ids: Sequence[str],
        ordered_item_ids: Sequence[str],
        collection_sort: LeavingSoonCollectionSort,
        poster: bytes | None,
        visibility: LeavingSoonVisibility,
    ) -> str | None:
        new_collection_id = None
        if ordered_item_ids:
            new_collection_id = await self._create_collection(
                section_id=section_id,
                section_type=section_type,
                collection_title=collection_title,
                existing_collection_ids=existing_collection_ids,
                item_ids=ordered_item_ids,
            )
            await self._apply_collection_poster(
                collection_id=new_collection_id,
                section_id=section_id,
                collection_title=collection_title,
                poster=poster,
            )
            await self._apply_collection_sort(
                collection_id=new_collection_id,
                section_id=section_id,
                collection_title=collection_title,
                collection_sort=collection_sort,
                ordered_item_ids=ordered_item_ids,
            )
            await self._apply_collection_visibility(
                collection_id=new_collection_id,
                section_id=section_id,
                collection_title=collection_title,
                visibility=visibility,
            )

        for collection_id in replaced_collection_ids:
            await self._delete_collection(
                section_id=section_id, collection_id=collection_id
            )
        return new_collection_id

    async def _get_section_ids_by_type(self, section_type: str) -> list[str]:
        sections = await self.get_library_sections()
        section_ids: list[str] = []
        for section in sections:
            if str(section.get("type", "")).strip().lower() != section_type:
                continue
            section_key = str(section.get("key", "")).strip()
            if section_key:
                section_ids.append(section_key)
        return section_ids

    async def _find_collection_ids_by_title(
        self, *, section_id: str, collection_title: str
    ) -> list[str]:
        collections = await self._get_section_metadata_items(
            section_id=section_id,
            params={"type": 18},
            timeout=60,
            require_complete=True,
        )
        normalized_title = collection_title.strip().lower()
        collection_ids: list[str] = []
        for collection in collections:
            if str(collection.get("title", "")).strip().lower() != normalized_title:
                continue
            collection_id = str(collection.get("ratingKey", "")).strip()
            if collection_id:
                collection_ids.append(collection_id)
        return collection_ids

    async def _get_collection_child_ids_ordered(
        self, collection_id: str, *, require_complete: bool = False
    ) -> list[str]:
        """Return a collection's rating keys in the order Plex serves them."""
        # the collections endpoint evaluates smart collection filters; the
        # metadata endpoint returns nothing for smart collections
        item_ids: list[str] = []
        seen: set[str] = set()
        start = 0
        total: int | None = None
        try:
            while True:
                data, _ = await self._make_request(
                    f"library/collections/{collection_id}/children",
                    params={
                        "X-Plex-Container-Start": start,
                        "X-Plex-Container-Size": _COLLECTION_PAGE_SIZE,
                    },
                    timeout=120,
                )
                container = (
                    data.get("MediaContainer") if isinstance(data, dict) else None
                )
                if not isinstance(container, dict):
                    raise ValueError("Plex returned an invalid collection page")
                page = self._extract_metadata_items(data)
                reported_total = as_int(container.get("totalSize"))
                if reported_total is not None:
                    if (
                        require_complete
                        and total is not None
                        and total != reported_total
                    ):
                        raise ValueError(
                            "Plex collection size changed during pagination"
                        )
                    total = reported_total
                reported_size = as_int(container.get("size"))
                if reported_size is not None and reported_size != len(page):
                    raise ValueError("Plex returned an incomplete collection page")
                previous_count = len(item_ids)
                for item in page:
                    item_id = str(item.get("ratingKey") or "").strip()
                    if item_id and item_id not in seen:
                        seen.add(item_id)
                        item_ids.append(item_id)
                    elif require_complete:
                        raise ValueError(
                            "Plex returned an invalid or repeated collection member"
                        )
                start += len(page)
                if total is not None and start >= total:
                    if require_complete and start != total:
                        raise ValueError(
                            "Plex returned more collection members than expected"
                        )
                    return item_ids
                if total is None and len(page) < _COLLECTION_PAGE_SIZE:
                    return item_ids
                if len(item_ids) == previous_count:
                    raise ValueError("Plex collection pagination did not advance")
        except Exception:
            if require_complete:
                raise
            LOG.debug(f"Failed to fetch Plex collection children for {collection_id}")
            return []

    async def _get_collection_child_ids(self, collection_id: str) -> set[str]:
        return set(await self._get_collection_child_ids_ordered(collection_id))

    async def _get_collection_names_by_item_id(
        self, section_id: str
    ) -> dict[str, list[str]]:
        collections = await self._get_section_metadata_items(
            section_id=section_id,
            params={"type": 18},
            timeout=120,
        )
        names_by_item_id: dict[str, list[str]] = {}
        for collection in collections:
            collection_id = str(collection.get("ratingKey", "")).strip()
            collection_name = str(collection.get("title", "")).strip()
            if not collection_id or not collection_name:
                continue
            child_ids = await self._get_collection_child_ids(collection_id)
            for child_id in child_ids:
                names_by_item_id.setdefault(child_id, []).append(collection_name)
        return {
            item_id: names
            for item_id, raw_names in names_by_item_id.items()
            if (names := normalize_name_list(raw_names))
        }

    async def _create_collection(
        self,
        *,
        section_id: str,
        section_type: str,
        collection_title: str,
        existing_collection_ids: Sequence[str],
        item_ids: Sequence[str],
    ) -> str:
        """Build and verify a new collection before the caller removes any old one."""
        ordered_item_ids = list(dict.fromkeys(item_ids))
        uri_prefix = await self._get_collection_item_uri_prefix()
        create_url = f"{self.plex_url}/library/collections"
        create_params = {
            "type": "1" if section_type == "movie" else "2",
            "title": collection_title,
            "smart": "0",
            "sectionId": section_id,
        }
        first_batch = next(
            self._collection_item_batches(
                create_url, create_params, uri_prefix, ordered_item_ids
            )
        )
        response = await self.session.post(
            create_url,
            params={**create_params, "uri": uri_prefix + ",".join(first_batch)},
            timeout=60,
        )
        response.raise_for_status()
        collection_id = None
        try:
            for item in self._extract_metadata_items(response.json()):
                if rating_key := str(item.get("ratingKey") or "").strip():
                    collection_id = rating_key
                    break
        except ValueError:
            LOG.debug(
                f"Plex returned no usable metadata for new collection "
                f"{collection_title!r}"
            )

        if collection_id is None:
            matching_ids = await self._find_collection_ids_by_title(
                section_id=section_id, collection_title=collection_title
            )
            new_ids = set(matching_ids).difference(existing_collection_ids)
            if len(new_ids) == 1:
                collection_id = new_ids.pop()
        if collection_id is None or collection_id in existing_collection_ids:
            raise ValueError(
                f"Could not identify the new Plex collection {collection_title!r}"
            )

        try:
            add_url = f"{create_url}/{collection_id}/items"
            for batch in self._collection_item_batches(
                add_url, {}, uri_prefix, ordered_item_ids[len(first_batch) :]
            ):
                response = await self.session.put(
                    add_url,
                    params={"uri": uri_prefix + ",".join(batch)},
                    timeout=60,
                )
                response.raise_for_status()
            actual_ids = set(
                await self._get_collection_child_ids_ordered(
                    collection_id, require_complete=True
                )
            )
            expected_ids = set(ordered_item_ids)
            if actual_ids != expected_ids:
                raise ValueError(
                    f"Plex collection {collection_id} membership did not match "
                    f"({len(expected_ids - actual_ids)} missing, "
                    f"{len(actual_ids - expected_ids)} unexpected)"
                )
        except Exception:
            try:
                await self._delete_collection(
                    section_id=section_id, collection_id=collection_id
                )
            except Exception as e:
                LOG.warning(
                    f"Failed to clean up incomplete Plex collection {collection_id}: {e}"
                )
            raise
        return collection_id

    @staticmethod
    def _collection_item_batches(
        url: str, params: dict[str, str], uri_prefix: str, item_ids: Sequence[str]
    ) -> Iterator[list[str]]:
        if not item_ids:
            return
        # Measure the encoded URL, including the path, title and fixed query
        # parameters. Each comma separating rating keys encodes as %2C.
        base_url = (
            niquests.Request(url=url, params={**params, "uri": uri_prefix})
            .prepare()
            .url
        )
        if base_url is None:
            raise ValueError("Could not prepare the Plex collection URL")
        available = _COLLECTION_URL_BUDGET - len(base_url)
        batch: list[str] = []
        size = 0
        for item_id in item_ids:
            item_size = len(quote_plus(item_id))
            if item_size > available:
                raise ValueError("Plex collection item exceeds the encoded URL budget")
            if batch and (
                len(batch) == _COLLECTION_BATCH_SIZE or size + 3 + item_size > available
            ):
                yield batch
                batch = []
                size = 0
            size += item_size + (3 if batch else 0)
            batch.append(item_id)
        yield batch

    async def _resolve_collection_id(
        self, *, collection_id: str | None, section_id: str, collection_title: str
    ) -> str | None:
        """Recover a collection's rating key when the create did not return one.

        Passes an id straight back through, so a caller that already has one
        pays nothing for asking.
        """
        if collection_id is not None:
            return collection_id
        collection_ids = await self._find_collection_ids_by_title(
            section_id=section_id,
            collection_title=collection_title,
        )
        return collection_ids[0] if collection_ids else None

    async def _upload_collection_poster(
        self, *, collection_id: str, poster: bytes
    ) -> None:
        """Push custom artwork onto a collection, selecting it as the poster.

        Best-effort: a server that rejects the upload must not fail the sync, or
        the caller would stop recording the titles it just synced and rename
        cleanup would stall.
        """
        try:
            response = await self.session.post(
                f"{self.plex_url}/library/metadata/{collection_id}/posters",
                data=poster,
                headers={"Content-Type": "image/jpeg"},
                timeout=60,
            )
            response.raise_for_status()
        except Exception as e:
            LOG.warning(
                f"Failed uploading Plex collection poster to {collection_id}: {e}"
            )

    async def _apply_collection_poster(
        self,
        *,
        collection_id: str | None,
        section_id: str,
        collection_title: str,
        poster: bytes | None,
    ) -> str | None:
        """Upload the configured poster, returning the resolved collection id.

        The id is handed back so the sort pass that follows does not repeat the
        lookup that recovers it.
        """
        if poster is None:
            return collection_id
        collection_id = await self._resolve_collection_id(
            collection_id=collection_id,
            section_id=section_id,
            collection_title=collection_title,
        )
        if collection_id is None:
            LOG.warning(
                "Could not resolve the new Plex collection "
                f"{collection_title!r}; leaving its poster unset"
            )
            return None
        await self._upload_collection_poster(collection_id=collection_id, poster=poster)
        return collection_id

    async def apply_leaving_soon_collection_posters(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_poster: bytes | None,
        series_poster: bytes | None,
    ) -> None:
        """Push posters onto the managed collections without touching membership.

        Used for the immediate write when an admin uploads a poster, so it shows
        up before the next scan rebuilds the collections.
        """
        for section_type, collection_title, poster in (
            ("movie", movie_title, movie_poster),
            ("show", series_title, series_poster),
        ):
            if poster is None:
                continue
            if not (title := str(collection_title or "").strip()):
                continue
            for section_id in await self._get_section_ids_by_type(section_type):
                for collection_id in await self._find_collection_ids_by_title(
                    section_id=section_id,
                    collection_title=title,
                ):
                    await self._upload_collection_poster(
                        collection_id=collection_id, poster=poster
                    )

    async def _apply_collection_sort(
        self,
        *,
        collection_id: str | None,
        section_id: str,
        collection_title: str,
        collection_sort: LeavingSoonCollectionSort,
        ordered_item_ids: Sequence[str],
    ) -> str | None:
        """Push the configured ordering onto a freshly built collection.

        Returns before doing any work on the default sort, so an install that
        never opted in pays nothing - not even the lookup that recovers the new
        collection's rating key when Plex answers the create without one. The
        id, resolved or not, is handed back for the visibility pass.

        Best-effort otherwise: a server that rejects the preference or a move
        must not fail the sync, or the caller would stop recording the titles
        it just synced and rename cleanup would stall.
        """
        pref_value = _PLEX_COLLECTION_SORT_PREFS.get(collection_sort)
        if pref_value is None:
            return collection_id
        collection_id = await self._resolve_collection_id(
            collection_id=collection_id,
            section_id=section_id,
            collection_title=collection_title,
        )
        if collection_id is None:
            LOG.warning(
                "Could not resolve the new Plex collection "
                f"{collection_title!r}; leaving its sort order unset"
            )
            return None
        try:
            response = await self.session.put(
                f"{self.plex_url}/library/metadata/{collection_id}/prefs",
                params={"collectionSort": pref_value},
                timeout=60,
            )
            response.raise_for_status()
        except Exception as e:
            LOG.warning(f"Failed setting Plex collection sort on {collection_id}: {e}")
            return collection_id

        if collection_sort is not LeavingSoonCollectionSort.LEAVING_SOONEST:
            # alphabetical is computed by Plex itself; only a custom order
            # needs the item positions pushed
            return collection_id
        await self._reorder_collection_items(
            collection_id=collection_id,
            ordered_item_ids=ordered_item_ids,
        )
        return collection_id

    async def _apply_collection_visibility(
        self,
        *,
        collection_id: str | None,
        section_id: str,
        collection_title: str,
        visibility: LeavingSoonVisibility,
    ) -> None:
        """Promote a freshly built collection to the configured hubs.

        Plex keys "Visible on" to the collection's rating key, so the rebuild
        each sync drops it; this puts it back. All-off returns before doing any
        work, leaving the server alone for installs that never opted in.

        Best-effort otherwise, for the same reason as the sort pass.
        """
        if not (visibility.recommended or visibility.home):
            return
        collection_id = await self._resolve_collection_id(
            collection_id=collection_id,
            section_id=section_id,
            collection_title=collection_title,
        )
        if collection_id is None:
            LOG.warning(
                "Could not resolve the new Plex collection "
                f"{collection_title!r}; leaving its visibility unset"
            )
            return
        try:
            response = await self.session.post(
                f"{self.plex_url}/hubs/sections/{section_id}/manage",
                params={
                    "metadataItemId": collection_id,
                    "promotedToRecommended": str(int(visibility.recommended)),
                    "promotedToOwnHome": str(int(visibility.home)),
                    "promotedToSharedHome": str(int(visibility.home)),
                },
                timeout=60,
            )
            response.raise_for_status()
        except Exception as e:
            LOG.warning(
                f"Failed setting Plex collection visibility on {collection_id}: {e}"
            )

    async def _reorder_collection_items(
        self, *, collection_id: str, ordered_item_ids: Sequence[str]
    ) -> None:
        """Move each item into place, skipping the work when already correct.

        Plex seeds a new collection from the order of the create URI, so the
        read-back usually matches and no moves are issued at all. The move pass
        is the fallback for servers that ignore that ordering.
        """
        if not ordered_item_ids:
            return
        current_order = await self._get_collection_child_ids_ordered(collection_id)
        if list(current_order) == list(ordered_item_ids):
            return

        failed_item_ids: list[str] = []
        previous_item_id: str | None = None
        for item_id in ordered_item_ids:
            # no `after` puts the item first; otherwise it lands just after the
            # item already placed before it
            params = {"after": previous_item_id} if previous_item_id else None
            try:
                response = await self.session.put(
                    f"{self.plex_url}/library/collections/{collection_id}"
                    f"/items/{item_id}/move",
                    params=params,
                    timeout=60,
                )
                response.raise_for_status()
                previous_item_id = item_id
            except Exception:
                # keep going so one rejected move does not leave the rest of
                # the collection half sorted
                failed_item_ids.append(item_id)

        if failed_item_ids:
            LOG.warning(
                f"Reordered Plex collection {collection_id} with "
                f"{len(failed_item_ids)} failed move(s): "
                f"{', '.join(failed_item_ids)}"
            )

    async def _delete_collection(self, *, section_id: str, collection_id: str) -> None:
        # Preferred endpoint: collection is a metadata item, delete by ratingKey.
        try:
            response = await self.session.delete(
                f"{self.plex_url}/library/metadata/{collection_id}",
                timeout=60,
            )
            response.raise_for_status()
            return
        except HTTPError as e:
            status_code = e.response.status_code if e.response else None
            if status_code != 404:
                raise ValueError(
                    format_http_failure(
                        action=f"Failed to delete Plex collection {collection_id}",
                        exception=e,
                    )
                ) from e

        # backward compatibility fallback for older/custom builds (likely won't hit this)
        response = await self.session.delete(
            f"{self.plex_url}/library/sections/{section_id}/collection/{collection_id}",
            timeout=60,
        )
        try:
            response.raise_for_status()
        except HTTPError as e:
            raise ValueError(
                format_http_failure(
                    action=f"Failed to delete Plex collection {collection_id}",
                    exception=e,
                    response=response,
                )
            ) from e

    async def _get_collection_item_uri_prefix(self) -> str:
        identity, _ = await self._make_request("identity")
        media_container = (
            identity.get("MediaContainer", {}) if isinstance(identity, dict) else {}
        )
        machine_id = str(media_container.get("machineIdentifier", "")).strip()
        if not machine_id:
            raise ValueError("Missing Plex machine identifier")
        return f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/"

    async def _resolve_item_section_ids(self, item_ids: set[str]) -> dict[str, str]:
        item_section_ids: dict[str, str] = {}
        if not item_ids:
            return item_section_ids

        sorted_item_ids = sorted(item_id for item_id in item_ids if item_id)
        chunk_size = 100
        for idx in range(0, len(sorted_item_ids), chunk_size):
            chunk = sorted_item_ids[idx : idx + chunk_size]
            if not chunk:
                continue
            data, _ = await self._make_request(
                f"library/metadata/{','.join(chunk)}",
                timeout=60,
            )
            for item in self._extract_metadata_items(data):
                item_id = str(item.get("ratingKey", "")).strip()
                library_section_id = str(item.get("librarySectionID", "")).strip()
                if item_id and library_section_id:
                    item_section_ids[item_id] = library_section_id

        unresolved_item_ids = [
            item_id for item_id in sorted_item_ids if item_id not in item_section_ids
        ]
        for item_id in unresolved_item_ids:
            try:
                data, _ = await self._make_request(
                    f"library/metadata/{item_id}",
                    timeout=60,
                )
            except Exception:
                continue
            items = self._extract_metadata_items(data)
            if not items:
                continue
            first = items[0]
            resolved_item_id = str(first.get("ratingKey", "")).strip() or item_id
            library_section_id = str(first.get("librarySectionID", "")).strip()
            if library_section_id:
                item_section_ids[resolved_item_id] = library_section_id

        return item_section_ids

    @staticmethod
    def _extract_metadata_items(payload: JsonPayload) -> JsonList:
        if isinstance(payload, dict):
            media_container = payload.get("MediaContainer", {})
            if isinstance(media_container, dict):
                metadata = media_container.get("Metadata", [])
                if isinstance(metadata, list):
                    return [item for item in metadata if isinstance(item, dict)]
                if isinstance(metadata, dict):
                    return [metadata]
        return []

    async def _get_section_metadata_items(
        self,
        *,
        section_id: str,
        params: JsonDict | None = None,
        page_size: int = _SECTION_METADATA_PAGE_SIZE,
        timeout: int = 300,
        require_complete: bool = False,
    ) -> JsonList:
        """Fetch all metadata items for a Plex library section using pagination."""
        all_items: JsonList = []
        container_start = 0
        expected_total: int | None = None
        base_params = dict(params or {})

        while True:
            page_params = {
                **base_params,
                "X-Plex-Container-Start": container_start,
                "X-Plex-Container-Size": page_size,
            }
            data, _ = await self._make_request(
                f"library/sections/{section_id}/all",
                params=page_params,
                timeout=timeout,
            )
            container = data.get("MediaContainer") if isinstance(data, dict) else None
            if not isinstance(container, dict):
                if require_complete:
                    raise ValueError("Plex returned an invalid library section page")
                break

            total_size = as_int(container.get("totalSize"))
            if total_size is not None:
                expected_total = total_size
            elif require_complete:
                total_size = expected_total
            page_items = self._extract_metadata_items(data)
            page_size_reported = as_int(container.get("size"))
            if (
                require_complete
                and page_size_reported is not None
                and page_size_reported != len(page_items)
            ):
                raise ValueError("Plex returned an incomplete library section page")
            if not page_items:
                if (
                    require_complete
                    and total_size is not None
                    and container_start < total_size
                ):
                    raise ValueError("Plex returned an incomplete library section page")
                break

            all_items.extend(page_items)
            items_seen = page_size_reported or len(page_items)
            if items_seen <= 0:
                break

            container_start += items_seen
            if total_size is not None:
                if container_start >= total_size:
                    break
            elif items_seen < page_size:
                break

        return all_items

    async def scan_item_path(
        self, item_path: str, *, warn_unmatched: bool = True
    ) -> bool:
        """Scan a specific item path in Plex library.

        This triggers Plex to scan the specific path, similar to how Radarr/Sonarr
        notify Plex to update specific movie/series paths after deletion.

        Args:
            item_path: Filesystem path to the item (e.g., '/movies/The Matrix (1999)')
            warn_unmatched: Log a warning when no library section holds the path

        Returns:
            True if scan was triggered successfully, False otherwise
        """
        try:
            # plex's scan endpoint with path parameter scans the specific path
            # we need to find the section that contains this path first
            scan_path = normalize_fpath(item_path)
            if not scan_path:
                return False
            scan_path = scan_path.rstrip("/")
            sections = await self.get_library_sections()

            # try to find which section this path belongs to by checking location paths
            for section in sections:
                section_id = section.get("key")
                if not section_id:
                    continue

                # /library/sections includes roots; the per-section endpoint
                # returns browse views rather than filesystem locations.
                locations = section.get("Location", [])
                if not isinstance(locations, list):
                    continue

                for location in locations:
                    if not isinstance(location, dict):
                        continue
                    location_path = location.get("path")
                    if not isinstance(location_path, str):
                        continue
                    location_path = normalize_fpath(location_path)
                    if not location_path:
                        continue
                    location_path = location_path.rstrip("/")
                    if scan_path == location_path or scan_path.startswith(
                        location_path + "/"
                    ):
                        # found the right section, trigger scan with specific path
                        response = await self.session.get(
                            f"{self.plex_url}/library/sections/{section_id}/refresh",
                            params={"path": item_path},
                        )
                        response.raise_for_status()
                        LOG.debug(
                            f"Triggered Plex scan for path: {item_path} in section {section_id}"
                        )
                        return True

            log = LOG.warning if warn_unmatched else LOG.debug
            log(f"Could not find Plex section for path: {item_path}")
            return False
        except Exception as e:
            LOG.error(f"Failed to scan Plex path {item_path}: {e}")
            return False

    async def _get_media_libraries(self, media_type: str) -> list[dict[str, str]]:
        """Get list of media libraries of a specific type with their IDs and names."""
        virtual_folders, _ = await self._make_request("library/sections/all")
        media_libs: list[dict[str, str]] = []
        container = (
            virtual_folders.get("MediaContainer", {})
            if isinstance(virtual_folders, dict)
            else {}
        )
        directories = (
            container.get("Directory", []) if isinstance(container, dict) else []
        )
        for section in directories:
            if not isinstance(section, dict):
                continue
            if section.get("type") == media_type:
                item_id = section.get("uuid")
                name = section.get("title")
                if item_id and name:
                    media_libs.append({"id": item_id, "name": name})
        return media_libs

    async def get_movie_libraries(self) -> list[dict[str, str]]:
        """Get list of movie libraries with their IDs and names."""
        return await self._get_media_libraries("movie")

    async def get_series_libraries(self) -> list[dict[str, str]]:
        """Get list of TV series libraries with their IDs and names."""
        return await self._get_media_libraries("show")

    async def get_library_sections(self) -> JsonList:
        """Get all library sections."""
        data, _ = await self._make_request("library/sections")
        if not isinstance(data, dict):
            return []
        container = data.get("MediaContainer", {})
        if not isinstance(container, dict):
            return []
        directories = container.get("Directory", [])
        return (
            [section for section in directories if isinstance(section, dict)]
            if isinstance(directories, list)
            else []
        )

    async def get_series_sizes_for_section(self, section_id: str) -> dict[str, int]:
        """Get total sizes for all series in a library section by fetching all episodes in one call.

        Args:
            section_id: The Plex library section ID

        Returns:
            Dictionary mapping series rating key to total size in bytes
        """
        sizes, _, _ = await self._get_episode_data_for_section(section_id)
        return sizes

    async def get_series_paths_for_section(self, section_id: str) -> dict[str, str]:
        """Get paths for all series in a library section by extracting from first episode.

        Args:
            section_id: The Plex library section ID

        Returns:
            Dictionary mapping series rating key to series directory path
        """
        _, paths, _ = await self._get_episode_data_for_section(section_id)
        return paths

    @staticmethod
    def _filter_trashed_media(
        media_entries: JsonList, section_media: JsonList
    ) -> JsonList:
        """Prefer available copies, using trash markers from both Plex responses."""
        trashed_media_ids = {
            str(media.get("id", ""))
            for media in section_media
            if (as_int(media.get("deletedAt")) or 0) > 0
        }
        available_media = [
            media
            for media in media_entries
            if media.get("id")
            and str(media["id"]) not in trashed_media_ids
            and (as_int(media.get("deletedAt")) or 0) <= 0
        ]
        # A storage outage can temporarily mark every copy as trashed.
        return available_media or media_entries

    async def _get_episode_data_for_section(
        self,
        section_id: str,
        library_id: str | None = None,
        library_name: str | None = None,
    ) -> tuple[
        dict[str, int], dict[str, str], dict[tuple[str, int], AggregatedSeasonData]
    ]:
        """Fetch all episodes for a section once and extract sizes, paths, and season data.

        Returns:
            (series_sizes, series_paths, season_data)
            - series_sizes: series ratingKey -> total bytes
            - series_paths: series ratingKey -> series dir path
            - season_data: (series ratingKey, season_number) -> AggregatedSeasonData
        """
        episodes = await self._get_section_metadata_items(
            section_id=section_id,
            params={"type": 4},
            timeout=300,
        )
        if not episodes:
            return {}, {}, {}

        series_sizes: dict[str, int] = {}
        series_paths: dict[str, str] = {}
        # (series_key, season_number) -> accumulated size + episode count
        season_sizes: dict[tuple[str, int], int] = {}
        season_episode_counts: dict[tuple[str, int], int] = {}
        season_keys: dict[tuple[str, int], str] = {}  # season ratingKey
        season_last_viewed: dict[tuple[str, int], datetime | None] = {}
        season_view_counts: dict[tuple[str, int], int] = {}
        season_air_date: dict[tuple[str, int], datetime | None] = {}
        season_added_at: dict[tuple[str, int], datetime | None] = {}
        season_has_hdr: dict[tuple[str, int], bool] = {}
        season_has_dv: dict[tuple[str, int], bool] = {}
        season_max_width: dict[tuple[str, int], int] = {}
        season_max_height: dict[tuple[str, int], int] = {}
        season_video_families: dict[tuple[str, int], set[str]] = {}
        season_audio_families: dict[tuple[str, int], set[str]] = {}
        season_audio_languages: dict[tuple[str, int], set[str]] = {}
        season_max_audio_channels: dict[tuple[str, int], int] = {}
        season_subtitle_languages: dict[tuple[str, int], set[str]] = {}
        season_paths: dict[tuple[str, int], str] = {}
        season_episode_paths: dict[tuple[str, int], list[str]] = {}
        season_user_ratings: dict[tuple[str, int], float] = {}
        # episode data: (series_key, season_number) -> list of AggregatedEpisodeData
        season_episode_data: dict[tuple[str, int], list[AggregatedEpisodeData]] = {}

        # section-level episode list responses can omit per-stream details.
        # collect only episodes that need enrichment and fetch them in batches.
        needs_detail_keys: list[str] = []
        for episode in episodes:
            ep_key = str(episode.get("ratingKey", ""))
            if not ep_key:
                continue
            medias = episode.get("Media", [])
            if any(
                not (m.get("Part") and m["Part"] and m["Part"][0].get("Stream"))
                for m in medias
            ):
                needs_detail_keys.append(ep_key)
        detailed_episodes = await self._get_episodes_metadata_batch(needs_detail_keys)

        for episode in episodes:
            if not isinstance(episode, dict):
                continue

            source_episode = detailed_episodes.get(str(episode.get("ratingKey", "")))
            if not isinstance(source_episode, dict):
                source_episode = episode
            series_key = episode.get("grandparentRatingKey")
            season_key = episode.get("parentRatingKey")
            season_num_raw = episode.get("parentIndex")
            if not series_key or season_num_raw is None:
                continue
            try:
                season_num = int(season_num_raw)
            except (TypeError, ValueError):
                continue

            section_media = episode.get("Media", [])
            media_entries = self._filter_trashed_media(
                source_episode.get("Media") or section_media, section_media
            )
            primary_media = media_entries[0] if media_entries else {}
            primary_parts = primary_media.get("Part") or []
            primary_part = primary_parts[0] if primary_parts else None
            ep_file = primary_part.get("file") if primary_part is not None else None
            ep_path = normalize_fpath(ep_file) if ep_file else None

            # compute episode file size
            episode_size = 0
            for media in media_entries:
                for part in media.get("Part", []):
                    episode_size += part.get("size", 0)

            # accumulate series totals
            series_sizes[series_key] = series_sizes.get(series_key, 0) + episode_size

            # series path (first episode of each series)
            if series_key not in series_paths and ep_path is not None:
                series_paths[series_key] = str(PurePosixPath(ep_path).parent.parent)

            # accumulate season totals
            sk = (series_key, season_num)
            season_sizes[sk] = season_sizes.get(sk, 0) + episode_size
            season_episode_counts[sk] = season_episode_counts.get(sk, 0) + 1
            if season_key and sk not in season_keys:
                season_keys[sk] = season_key

            if ep_path is not None:
                if sk not in season_paths:
                    season_paths[sk] = str(PurePosixPath(ep_path).parent)
                season_episode_paths.setdefault(sk, []).append(ep_path)

            # season air date = earliest episode air date
            ep_air_date_raw = source_episode.get(
                "originallyAvailableAt"
            ) or episode.get("originallyAvailableAt")
            if ep_air_date_raw:
                try:
                    ep_air_date = datetime.strptime(ep_air_date_raw, "%Y-%m-%d")
                    prev_air = season_air_date.get(sk)
                    if prev_air is None or ep_air_date < prev_air:
                        season_air_date[sk] = ep_air_date
                except (TypeError, ValueError):
                    pass

            # season added_at = earliest episode addedAt
            ep_added_at = self._fromtimestamp(
                source_episode.get("addedAt") or episode.get("addedAt")
            )
            if ep_added_at:
                prev_added = season_added_at.get(sk)
                if prev_added is None or ep_added_at < prev_added:
                    season_added_at[sk] = ep_added_at

            # media aggregate signals per season
            for media in media_entries:
                video_codec_raw = media.get("videoCodec")
                audio_codec_raw = media.get("audioCodec")
                if video_codec_raw:
                    vf = normalize_video_codec_family(str(video_codec_raw))
                    if vf:
                        season_video_families.setdefault(sk, set()).add(vf)
                if audio_codec_raw:
                    af = normalize_audio_codec_family(str(audio_codec_raw))
                    if af:
                        season_audio_families.setdefault(sk, set()).add(af)
                media_audio_channels = as_int(media.get("audioChannels"))
                if media_audio_channels is not None:
                    season_max_audio_channels[sk] = max(
                        season_max_audio_channels.get(sk, 0), media_audio_channels
                    )
                media_width = as_int(media.get("width"))
                if media_width is not None:
                    season_max_width[sk] = max(season_max_width.get(sk, 0), media_width)
                media_height = as_int(media.get("height"))
                if media_height is not None:
                    season_max_height[sk] = max(
                        season_max_height.get(sk, 0), media_height
                    )
                resolution = str(media.get("videoResolution", "")).lower()
                if resolution:
                    if resolution in {"4k", "uhd"}:
                        season_max_width[sk] = max(season_max_width.get(sk, 0), 3840)
                        season_max_height[sk] = max(season_max_height.get(sk, 0), 2160)
                    elif resolution in {"1080", "1080p"}:
                        season_max_width[sk] = max(season_max_width.get(sk, 0), 1920)
                        season_max_height[sk] = max(season_max_height.get(sk, 0), 1080)
                    elif resolution in {"720", "720p"}:
                        season_max_width[sk] = max(season_max_width.get(sk, 0), 1280)
                        season_max_height[sk] = max(season_max_height.get(sk, 0), 720)
                    elif resolution in {"576", "576p"}:
                        season_max_width[sk] = max(season_max_width.get(sk, 0), 1024)
                        season_max_height[sk] = max(season_max_height.get(sk, 0), 576)
                    elif resolution in {"480", "480p"}:
                        season_max_width[sk] = max(season_max_width.get(sk, 0), 720)
                        season_max_height[sk] = max(season_max_height.get(sk, 0), 480)

                for part in media.get("Part", []):
                    for stream in part.get("Stream", []):
                        stream_type = str(stream.get("streamType", ""))
                        if stream_type == "1":
                            vcodec = stream.get("codec") or stream.get("codecID")
                            if vcodec:
                                vf = normalize_video_codec_family(str(vcodec))
                                if vf:
                                    season_video_families.setdefault(sk, set()).add(vf)
                            width = as_int(stream.get("width"))
                            if width is not None:
                                season_max_width[sk] = max(
                                    season_max_width.get(sk, 0), width
                                )
                            height = as_int(stream.get("height"))
                            if height is not None:
                                season_max_height[sk] = max(
                                    season_max_height.get(sk, 0), height
                                )
                            color_trc = str(stream.get("colorTrc", "")).lower()
                            extended_title = str(
                                stream.get("extendedDisplayTitle", "")
                            ).lower()
                            has_dv = bool(stream.get("DOVIPresent"))
                            has_hdr = has_dv or (
                                "hdr" in extended_title
                                or color_trc in {"smpte2084", "arib-std-b67"}
                            )
                            if has_dv:
                                season_has_dv[sk] = True
                            if has_hdr:
                                season_has_hdr[sk] = True
                        elif stream_type == "2":
                            acodec = stream.get("codec") or stream.get("codecID")
                            if acodec:
                                af = normalize_audio_codec_family(str(acodec))
                                if af:
                                    season_audio_families.setdefault(sk, set()).add(af)
                            alang = (
                                stream.get("languageCode")
                                or stream.get("languageTag")
                                or stream.get("language")
                            )
                            normalized_alang = normalize_language(alang)
                            if normalized_alang:
                                season_audio_languages.setdefault(sk, set()).add(
                                    normalized_alang
                                )
                            channels = as_int(stream.get("channels"))
                            if channels is not None:
                                season_max_audio_channels[sk] = max(
                                    season_max_audio_channels.get(sk, 0), channels
                                )
                        elif stream_type == "3":
                            lang = (
                                stream.get("languageCode")
                                or stream.get("languageTag")
                                or stream.get("language")
                            )
                            normalized_lang = normalize_language(lang)
                            if normalized_lang:
                                season_subtitle_languages.setdefault(sk, set()).add(
                                    normalized_lang
                                )

            # watch data per season
            ep_view_count = episode.get("viewCount", 0) or 0
            season_view_counts[sk] = season_view_counts.get(sk, 0) + ep_view_count
            ep_last_viewed_at: datetime | None = None
            if episode.get("lastViewedAt"):
                try:
                    lva = datetime.fromtimestamp(int(episode["lastViewedAt"]), tz=UTC)
                    prev = season_last_viewed.get(sk)
                    if prev is None or lva > prev:
                        season_last_viewed[sk] = lva
                    ep_last_viewed_at = lva
                except (TypeError, ValueError, OSError):
                    if sk not in season_last_viewed:
                        season_last_viewed[sk] = None
            elif sk not in season_last_viewed:
                season_last_viewed[sk] = None

            # collect episode data
            ep_index_raw = episode.get("index")
            if ep_index_raw is not None:
                try:
                    ep_num = int(ep_index_raw)
                except (TypeError, ValueError):
                    ep_num = None
                if ep_num is not None:
                    ep_size: int | None = None
                    ep_runtime_seconds: int | None = None
                    ep_duration_ms = as_float(primary_media.get("duration"))
                    if ep_duration_ms is not None:
                        ep_runtime_seconds = int(ep_duration_ms / 1000)
                    if primary_part is not None:
                        ep_size = primary_part.get("size") or episode_size or None
                    ep_air: datetime | None = None
                    _ep_air_raw = source_episode.get(
                        "originallyAvailableAt"
                    ) or episode.get("originallyAvailableAt")
                    if _ep_air_raw:
                        try:
                            ep_air = datetime.strptime(_ep_air_raw, "%Y-%m-%d")
                        except (TypeError, ValueError):
                            pass
                    season_episode_data.setdefault(sk, []).append(
                        AggregatedEpisodeData(
                            episode_number=ep_num,
                            name=source_episode.get("title")
                            or episode.get("title")
                            or None,
                            view_count=ep_view_count,
                            air_date=ep_air,
                            last_viewed_at=ep_last_viewed_at,
                            size=ep_size,
                            path=ep_path,
                            plex_rating_key=str(episode.get("ratingKey", "")),
                            media_server_user_rating=as_float(
                                source_episode.get("userRating")
                                or episode.get("userRating")
                            ),
                            runtime_seconds=ep_runtime_seconds,
                            added_at=ep_added_at,
                            versions=self._episode_versions(
                                str(episode.get("ratingKey", "")),
                                media_entries,
                                library_id or section_id,
                                library_name or "",
                                ep_added_at,
                            ),
                        )
                    )
                    episode_rating = as_float(
                        source_episode.get("userRating") or episode.get("userRating")
                    )
                    if episode_rating is not None:
                        season_user_ratings[sk] = max(
                            season_user_ratings.get(sk, episode_rating),
                            episode_rating,
                        )

        # build AggregatedSeasonData objects
        season_data: dict[tuple[str, int], AggregatedSeasonData] = {}
        for sk, size in season_sizes.items():
            series_key, season_num = sk
            agg_view = season_view_counts.get(sk, 0)
            season_last_viewed_at: datetime | None = season_last_viewed.get(sk)
            season_data[sk] = AggregatedSeasonData(
                service_series_id=series_key,
                season_number=season_num,
                size=size,
                episode_count=season_episode_counts.get(sk, 0),
                view_count=agg_view,
                last_viewed_at=season_last_viewed_at,
                added_at=season_added_at.get(sk),
                air_date=season_air_date.get(sk),
                service_season_id=season_keys.get(sk),
                has_hdr=True if season_has_hdr.get(sk) else None,
                has_dolby_vision=True if season_has_dv.get(sk) else None,
                max_video_width=season_max_width.get(sk),
                max_video_height=season_max_height.get(sk),
                video_codec_families=sorted(season_video_families.get(sk, set()))
                or None,
                audio_codec_families=sorted(season_audio_families.get(sk, set()))
                or None,
                audio_languages=sorted(season_audio_languages.get(sk, set())) or None,
                max_audio_channels=season_max_audio_channels.get(sk),
                subtitle_languages=sorted(season_subtitle_languages.get(sk, set()))
                or None,
                path=season_paths.get(sk),
                episode_paths=season_episode_paths.get(sk) or None,
                episode_data=season_episode_data.get(sk) or [],
                media_server_user_rating=season_user_ratings.get(sk),
            )

        return series_sizes, series_paths, season_data

    async def get_movies(
        self, included_libraries: list[str] | None = None
    ) -> list[PlexMovie]:
        """Get all movies from all movie libraries.

        Args:
            included_libraries: List of library IDs (section UUIDs) to include (None for all)
        """
        if included_libraries is not None and not included_libraries:
            return []

        sections = await self.get_library_sections()
        movie_sections = [s for s in sections if s.get("type") == "movie"]

        if included_libraries is not None:
            included_set = set(included_libraries)
            movie_sections = [
                s for s in movie_sections if s.get("uuid") in included_set
            ]

        all_movies = []
        for section in movie_sections:
            section_id = section["key"]
            section_uuid = section.get("uuid")
            if not section_uuid:
                LOG.warning(f"Section {section_id} missing UUID, skipping")
                continue
            section_name = section.get("title", "Unknown")
            LOG.debug(f"Processing movie library: {section_name} (ID: {section_id})")
            collection_names_by_item_id = await self._get_collection_names_by_item_id(
                section_id
            )

            # type=1 to only fetch movies, not collections
            # includeGuids=1 to get external IDs
            items = await self._get_section_metadata_items(
                section_id=section_id,
                params={"type": 1, "includeGuids": 1},
                timeout=300,
            )
            if not items:
                continue

            needs_detail_keys: list[str] = []
            for item in items:
                if item.get("type") != "movie":
                    continue
                media_entries = item.get("Media", [])
                if any(self._needs_detailed_stream_metadata(m) for m in media_entries):
                    rk = str(item.get("ratingKey", ""))
                    if rk:
                        needs_detail_keys.append(rk)

            details_by_key = await self._get_movies_metadata_batch(needs_detail_keys)

            for item in items:
                # only include actual movies, not collections or other types
                if item.get("type") != "movie":
                    continue

                ext_ids = await self._resolve_external_ids(item, MediaType.MOVIE)
                if not ext_ids:
                    continue

                # library section list responses can omit detailed stream metadata.
                # when Part/Stream is missing in section list responses, use pre-fetched
                # batched details from /library/metadata/{id1,id2,...}.
                source_item = details_by_key.get(str(item["ratingKey"]), item)
                genre_names = self._genre_names(source_item.get("Genre"))
                section_media = item.get("Media", [])
                media_entries = self._filter_trashed_media(
                    source_item.get("Media", section_media), section_media
                )
                collection_names = collection_names_by_item_id.get(
                    str(item["ratingKey"])
                )

                # build one MovieVersionData per Media entry (each = one physical file/version)
                added_at = self._fromtimestamp(item.get("addedAt"))
                versions = []
                for media in media_entries:
                    media_id = str(media.get("id", ""))
                    if not media_id:
                        continue
                    part = media.get("Part", [{}])[0] if media.get("Part") else {}
                    streams = part.get("Stream", []) if isinstance(part, dict) else []
                    video_streams = [
                        s for s in streams if str(s.get("streamType")) == "1"
                    ]
                    audio_streams = [
                        s for s in streams if str(s.get("streamType")) == "2"
                    ]
                    subtitle_streams = [
                        s for s in streams if str(s.get("streamType")) == "3"
                    ]
                    normalized_fpath = (
                        PurePosixPath(normalize_fpath(part["file"]))
                        if part.get("file")
                        else None
                    )
                    first_video = video_streams[0] if video_streams else {}
                    first_audio = audio_streams[0] if audio_streams else {}
                    video_codec_raw = (
                        first_video.get("codec")
                        or media.get("videoCodec")
                        or first_video.get("codecID")
                    )
                    audio_codec_raw = (
                        first_audio.get("codec")
                        or media.get("audioCodec")
                        or first_audio.get("codecID")
                    )
                    dolby_vision_profile = (
                        first_video.get("DOVIProfile")
                        or first_video.get("doviProfile")
                        or first_video.get("dolbyVisionProfile")
                    )
                    dolby_vision_profile = (
                        f"{dolby_vision_profile}.{first_video['DOVIBLCompatID']}"
                        if dolby_vision_profile and first_video.get("DOVIBLCompatID")
                        else str(dolby_vision_profile)
                        if dolby_vision_profile
                        else None
                    )
                    version_size = sum(p.get("size", 0) for p in media.get("Part", []))
                    width = as_int(first_video.get("width"))
                    height = as_int(first_video.get("height"))
                    versions.append(
                        MovieVersionData(
                            service=Service.PLEX,
                            service_item_id=item["ratingKey"],
                            service_media_id=media_id,
                            library_id=section_uuid,
                            library_name=section_name,
                            path=str(normalized_fpath) if normalized_fpath else None,
                            size=version_size,
                            added_at=added_at,
                            file_name=normalized_fpath.name
                            if normalized_fpath
                            else None,
                            container=media.get("container"),
                            duration=as_float(media.get("duration")),
                            video_track_count=len(video_streams) or None,
                            video_codec=video_codec_raw,
                            video_codec_family=normalize_video_codec_family(
                                video_codec_raw
                            ),
                            video_hdr=self._is_hdr(first_video),
                            video_dolby_vision=(
                                bool(first_video.get("DOVIPresent"))
                                if first_video.get("DOVIPresent") is not None
                                else None
                            ),
                            video_dolby_vision_profile=str(dolby_vision_profile)
                            if dolby_vision_profile is not None
                            else None,
                            video_bitrate=as_int(
                                first_video.get("bitrate") or media.get("bitrate")
                            ),
                            video_bit_depth=as_int(first_video.get("bitDepth")),
                            video_width=width,
                            video_height=height,
                            video_resolution=media.get("videoResolution")
                            or guesstimate_resolution(width, height)
                            if width and height
                            else None,
                            video_color_primaries=first_video.get("colorPrimaries"),
                            video_color_space=first_video.get("colorSpace"),
                            video_color_transfer=first_video.get("colorTrc"),
                            video_fps=as_float(
                                first_video.get("frameRate")
                                or first_video.get("frameRateMode")
                            ),
                            audio_count=len(audio_streams) or None,
                            audio_languages=self._unique_languages(audio_streams),
                            audio_codec=audio_codec_raw,
                            audio_codec_family=normalize_audio_codec_family(
                                audio_codec_raw
                            ),
                            audio_title=first_audio.get("displayTitle"),
                            audio_language=normalize_language(
                                first_audio.get("languageCode")
                                or first_audio.get("languageTag")
                                or first_audio.get("language")
                            ),
                            audio_channels=as_int(
                                first_audio.get("channels")
                                or media.get("audioChannels")
                            ),
                            audio_channel_layout=first_audio.get("audioChannelLayout"),
                            audio_bitrate=as_int(first_audio.get("bitrate")),
                            audio_sample_rate=as_int(first_audio.get("samplingRate")),
                            subtitle_count=len(subtitle_streams) or None,
                            subtitle_has_forced=(
                                any(bool(s.get("forced")) for s in subtitle_streams)
                                if subtitle_streams
                                else None
                            ),
                            subtitle_languages=self._unique_languages(subtitle_streams),
                            has_chapters=(
                                True
                                if source_item
                                and isinstance(source_item.get("Chapter"), list)
                                and len(source_item.get("Chapter", [])) > 0
                                else None
                            ),
                            media_server_collection_names=collection_names,
                            media_server_genres=genre_names,
                            media_server_user_rating=as_float(
                                source_item.get("userRating")
                                if source_item
                                else item.get("userRating")
                            ),
                        )
                    )

                movie = PlexMovie(
                    id=item["ratingKey"],
                    name=item.get("title", ""),
                    year=item.get("year", 0),
                    library_id=section_uuid,
                    library_name=section_name,
                    added_at=added_at,
                    updated_at=self._fromtimestamp(item.get("updatedAt")),
                    last_viewed_at=self._fromtimestamp(item.get("lastViewedAt")),
                    view_count=item.get("viewCount", 0),
                    external_ids=ext_ids,
                    versions=versions,
                    media_server_collection_names=collection_names_by_item_id.get(
                        str(item["ratingKey"])
                    ),
                    media_server_genres=genre_names,
                    media_server_user_rating=as_float(item.get("userRating")),
                )
                all_movies.append(movie)

        return all_movies

    async def _get_movies_metadata_batch(
        self, rating_keys: list[str]
    ) -> dict[str, JsonDict]:
        """Fetch full movie metadata in batches via /library/metadata/{id1,id2,...}."""
        if not rating_keys:
            return {}

        detailed: dict[str, JsonDict] = {}
        for i in range(0, len(rating_keys), _METADATA_BATCH_SIZE):
            batch = rating_keys[i : i + _METADATA_BATCH_SIZE]
            if not batch:
                continue
            ids = ",".join(batch)
            try:
                data, _ = await self._make_request(
                    f"library/metadata/{ids}",
                    params={"includeGuids": 1, "includeChapters": 1},
                    timeout=120,
                )
                if not isinstance(data, dict):
                    continue
                metadata = data.get("MediaContainer", {}).get("Metadata", [])
                if not isinstance(metadata, list):
                    continue
                for item in metadata:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("ratingKey", ""))
                    if key:
                        detailed[key] = item
            except Exception:
                LOG.debug(f"Failed to fetch batched Plex movie metadata for ids={ids}")
        return detailed

    async def _get_episodes_metadata_batch(
        self, rating_keys: list[str]
    ) -> dict[str, JsonDict]:
        """Fetch full episode metadata in batches via /library/metadata/{id1,id2,...}."""
        if not rating_keys:
            return {}

        detailed: dict[str, JsonDict] = {}
        for i in range(0, len(rating_keys), _EPISODE_METADATA_BATCH_SIZE):
            batch = rating_keys[i : i + _EPISODE_METADATA_BATCH_SIZE]
            if not batch:
                continue
            ids = ",".join(batch)
            try:
                data, _ = await self._make_request(
                    f"library/metadata/{ids}",
                    timeout=120,
                )
                if not isinstance(data, dict):
                    continue
                metadata = data.get("MediaContainer", {}).get("Metadata", [])
                if not isinstance(metadata, list):
                    continue
                for item in metadata:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("ratingKey", ""))
                    if key:
                        detailed[key] = item
            except Exception:
                LOG.debug(
                    f"Failed to fetch batched Plex episode metadata for ids={ids}"
                )
        return detailed

    async def get_series(
        self, included_libraries: list[str] | None = None
    ) -> list[PlexSeries]:
        """Get all TV series from all show libraries.

        Args:
            included_libraries: List of library IDs (section UUIDs) to include (None for all)
        """
        if included_libraries is not None and not included_libraries:
            return []

        sections = await self.get_library_sections()
        show_sections = [s for s in sections if s.get("type") == "show"]

        if included_libraries is not None:
            included_set = set(included_libraries)
            show_sections = [s for s in show_sections if s.get("uuid") in included_set]

        all_series = []
        for section in show_sections:
            section_id = section["key"]
            section_uuid = section.get("uuid")
            if not section_uuid:
                LOG.warning(f"Section {section_id} missing UUID, skipping")
                continue
            section_name = section.get("title", "Unknown")
            LOG.debug(f"Processing series library: {section_name} (ID: {section_id})")
            collection_names_by_item_id = await self._get_collection_names_by_item_id(
                section_id
            )

            # fetch all episode sizes and paths for this section in one API call
            (
                series_sizes,
                series_paths,
                season_data_map,
            ) = await self._get_episode_data_for_section(
                section_id, library_id=section_uuid, library_name=section_name
            )

            # type=2 to only fetch shows, not collections
            # includeGuids=1 to get external IDs
            items = await self._get_section_metadata_items(
                section_id=section_id,
                params={"type": 2, "includeGuids": 1},
                timeout=300,
            )
            if not items:
                continue

            for item in items:
                # only include actual shows, not collections or other types
                if item.get("type") != "show":
                    continue

                rating_key = str(item["ratingKey"])
                # get size and path from pre-calculated data
                total_size = series_sizes.get(rating_key, 0)
                series_path = series_paths.get(rating_key)

                ext_ids = await self._resolve_external_ids(item, MediaType.SERIES)
                if not ext_ids:
                    continue

                series = PlexSeries(
                    id=item["ratingKey"],
                    name=item.get("title", ""),
                    year=item.get("year", 0),
                    library_id=section_uuid,
                    library_name=section_name,
                    path=series_path,
                    added_at=self._fromtimestamp(item.get("addedAt")),
                    updated_at=self._fromtimestamp(item.get("updatedAt")),
                    last_viewed_at=self._fromtimestamp(item.get("lastViewedAt")),
                    view_count=item.get("viewCount", 0),
                    external_ids=ext_ids,
                    size=total_size,
                    season_data=list(
                        v for k, v in season_data_map.items() if k[0] == rating_key
                    ),
                    media_server_collection_names=collection_names_by_item_id.get(
                        rating_key
                    ),
                    media_server_genres=self._genre_names(item.get("Genre")),
                    media_server_user_rating=as_float(item.get("userRating")),
                )
                all_series.append(series)

        return all_series

    async def _get_all_history(
        self,
        rating_keys: set[str] | None = None,
        library_section_ids: list[str] | None = None,
        key_field: str = "ratingKey",
        page_size: int = 1000,
    ) -> tuple[dict[str, _HistEntry], bool]:
        """Fetch watch history for ALL users from /status/sessions/history/all.

        Requires an admin token so records from every account on the server are returned.
        Iterates each library section separately (if provided) and paginates fully
        through each section's history before moving to the next.

        Args:
            rating_keys: Optional set of key values to keep. Records whose extracted
                key (via key_field) is not in this set are skipped.
            library_section_ids: Numeric section IDs (the ``key`` from library sections).
                If provided, history is fetched per section. If None, a single
                server-wide call is made (no librarySectionID filter).
            key_field: Which field on each history record to use as the dict key.
                Movies: "ratingKey".
                Season-level episode roll-up: "parentRatingKey".
                Series-level episode roll-up: "grandparentRatingKey".

        Returns:
            Dict mapping the chosen key field value to
            (total_view_count, max_last_viewed_at, distinct_user_count), and
            whether every history page was fetched.
        """
        complete = True
        try:
            records = await self._get_all_history_records(
                library_section_ids=library_section_ids,
                page_size=page_size,
            )
        except PlexHistoryIncompleteError as e:
            records = e.records
            complete = False
        # key -> [view_count, max_lva, set(accountIDs)]
        aggregated: dict[str, _HistoryAggregate] = {}
        for record in records:
            key = _history_record_rating_key(record, key_field)
            if not key:
                continue
            if rating_keys is not None and key not in rating_keys:
                continue

            viewed_at = self._fromtimestamp(record.get("viewedAt"))
            account_id = str(record.get("accountID", ""))

            if key not in aggregated:
                aggregated[key] = _HistoryAggregate()

            aggregated[key].add(viewed_at, account_id)

        return (
            {key: aggregate.as_entry() for key, aggregate in aggregated.items()},
            complete,
        )

    @staticmethod
    def _history_cache_key(
        library_section_ids: list[str] | None, page_size: int
    ) -> tuple[tuple[str, ...], int]:
        if not library_section_ids:
            return (("__all__",), page_size)
        normalized = tuple(
            sorted({str(section_id) for section_id in library_section_ids})
        )
        return (normalized, page_size)

    async def _fetch_all_history_records(
        self,
        *,
        library_section_ids: list[str] | None = None,
        page_size: int = 1000,
        viewed_at_gte: datetime | None = None,
    ) -> JsonList:
        """Fetch raw watch history records for all users (uncached).

        Raises PlexHistoryIncompleteError (carrying the records fetched so far)
        when any page still fails after the request retries.
        """
        records_out: JsonList = []
        cutoff_ts = (
            int(viewed_at_gte.astimezone(UTC).timestamp())
            if viewed_at_gte is not None
            else None
        )
        sections_to_fetch: Sequence[str | None] = (
            library_section_ids if library_section_ids else [None]
        )
        failures: list[str] = []
        for section_id in sections_to_fetch:
            container_start = 0
            while True:
                params: JsonDict = {
                    "X-Plex-Container-Start": container_start,
                    "X-Plex-Container-Size": page_size,
                    "sort": "viewedAt:desc",
                }
                if section_id is not None:
                    params["librarySectionID"] = section_id
                try:
                    data, _ = await self._make_request(
                        "status/sessions/history/all", params=params, timeout=300
                    )
                except Exception as e:
                    LOG.warning(
                        f"Plex history records fetch failed at offset {container_start} "
                        f"section={section_id}: {e}"
                    )
                    failures.append(
                        f"section={section_id} offset={container_start}: {e}"
                    )
                    break
                if not isinstance(data, dict):
                    break
                container = data.get("MediaContainer", {})
                if not isinstance(container, dict):
                    break
                records = container.get("Metadata", [])
                if not records:
                    break
                page_records = [
                    record for record in records if isinstance(record, dict)
                ]
                if cutoff_ts is not None:
                    filtered_records: JsonList = []
                    hit_older_record = False
                    for record in page_records:
                        raw_viewed_at = record.get("viewedAt")
                        try:
                            viewed_at_ts = int(raw_viewed_at) if raw_viewed_at else 0
                        except (TypeError, ValueError):
                            viewed_at_ts = 0
                        if viewed_at_ts >= cutoff_ts:
                            filtered_records.append(record)
                        else:
                            # endpoint is requested sorted desc by viewedAt; once we
                            # hit an older row, subsequent pages will also be older.
                            hit_older_record = True
                    records_out.extend(filtered_records)
                    if hit_older_record:
                        break
                else:
                    records_out.extend(page_records)
                total_size = container.get("totalSize", len(records))
                container_start += len(records)
                if container_start >= total_size:
                    break
        if failures:
            raise PlexHistoryIncompleteError(records_out, "; ".join(failures))
        return records_out

    async def _get_all_history_records(
        self,
        *,
        library_section_ids: list[str] | None = None,
        page_size: int = 1000,
        viewed_at_gte: datetime | None = None,
        use_cache: bool = True,
    ) -> JsonList:
        """Fetch raw watch history records for all users (cached)."""
        if viewed_at_gte is not None or not use_cache:
            return await self._fetch_all_history_records(
                library_section_ids=library_section_ids,
                page_size=page_size,
                viewed_at_gte=viewed_at_gte,
            )

        cache_key = self._history_cache_key(library_section_ids, page_size)
        now = datetime.now(UTC)
        expires_at = self._history_records_cache_expires_at.get(cache_key)
        if (
            expires_at is not None
            and now < expires_at
            and cache_key in self._history_records_cache
        ):
            return list(self._history_records_cache[cache_key])

        # An incomplete fetch raises before reaching the cache, so a partial
        # history is never reused by the next caller within the TTL.
        records_out = await self._fetch_all_history_records(
            library_section_ids=library_section_ids,
            page_size=page_size,
            viewed_at_gte=None,
        )
        self._history_records_cache[cache_key] = records_out
        self._history_records_cache_expires_at[cache_key] = (
            now + self._history_records_ttl
        )
        return list(records_out)

    @staticmethod
    def _parse_plex_users_xml(payload: str) -> dict[str, str]:
        """Parse Plex.tv users XML and return accountID -> best display name."""
        users_by_id: dict[str, str] = {}
        if not payload:
            return users_by_id
        try:
            root = ET.fromstring(payload)
        except ET.ParseError:
            return users_by_id

        for elem in root.iter():
            tag = str(elem.tag).split("}")[-1].lower()
            if tag != "user":
                continue
            attrs = elem.attrib if isinstance(elem.attrib, Mapping) else {}
            account_id = str(attrs.get("id", "")).strip()
            if not account_id:
                continue
            username = str(attrs.get("username", "")).strip()
            title = str(attrs.get("title", "")).strip()
            friendly = str(attrs.get("friendlyName", "")).strip()
            email = str(attrs.get("email", "")).strip()
            # Keep the most stable identity first; fallback to title/friendly/email.
            display = username or title or friendly or email
            if not display:
                continue
            users_by_id[account_id] = display
        return users_by_id

    @staticmethod
    def _parse_plex_user_aliases_xml(payload: str) -> dict[str, set[str]]:
        """Parse Plex.tv users XML into accountID -> every known alias."""
        aliases_by_id: dict[str, set[str]] = {}
        if not payload:
            return aliases_by_id
        try:
            root = ET.fromstring(payload)
        except ET.ParseError:
            return aliases_by_id

        for elem in root.iter():
            tag = str(elem.tag).split("}")[-1].lower()
            if tag != "user":
                continue
            attrs = elem.attrib if isinstance(elem.attrib, Mapping) else {}
            account_id = str(attrs.get("id", "")).strip()
            if not account_id:
                continue
            aliases = {
                value
                for key in ("username", "title", "friendlyName", "email")
                if (value := str(attrs.get(key, "")).strip())
            }
            aliases.add(account_id)
            aliases_by_id.setdefault(account_id, set()).update(aliases)
        return aliases_by_id

    def _plex_tv_session(self) -> niquests.AsyncSession:
        """Session for plex.tv, which is public: TLS stays verified whatever
        SERVICE_TLS_VERIFY says, so the Plex token is never sent unverified."""
        session = niquests.AsyncSession()
        session.headers.update(self.session.headers)
        return session

    async def _fetch_owner_aliases(self) -> tuple[str, set[str]] | None:
        """Return the server owner's Plex account id and aliases.

        plex.tv/api/users lists shared users only, so without this the owner's
        plays stay keyed by the bare account id Plex reports in history.
        """
        try:
            async with self._plex_tv_session() as plex_tv:
                response = await plex_tv.get(
                    "https://plex.tv/api/v2/user",
                    headers={"accept": "application/json", "X-Plex-Token": self.token},
                    timeout=30,
                )
            response.raise_for_status()
            payload = response.json() if response.content else {}
        except Exception as e:
            LOG.debug(f"Plex owner account lookup failed: {e}")
            return None
        if not isinstance(payload, dict):
            return None
        owner_id = str(payload.get("id") or "").strip()
        if not owner_id:
            return None
        aliases = {
            value
            for key in ("username", "title", "email")
            if (value := str(payload.get(key) or "").strip())
        }
        aliases.add(owner_id)
        # Plex reports the owner as account 1 in history payloads.
        aliases.add(PLEX_OWNER_ACCOUNT_ID)
        return owner_id, aliases

    async def get_watch_user_directory(self) -> list[WatchUserDirectoryEntry]:
        """Return every Plex account that can appear in this server's history."""
        entries: dict[str, set[str]] = {}
        try:
            async with self._plex_tv_session() as plex_tv:
                response = await plex_tv.get(
                    "https://plex.tv/api/users",
                    params={
                        "X-Plex-Client-Identifier": self._plex_client_identifier,
                        "X-Plex-Token": self.token,
                    },
                    headers={"Accept": "application/xml"},
                    timeout=60,
                )
            response.raise_for_status()
            entries.update(self._parse_plex_user_aliases_xml(response.text or ""))
        except Exception as e:
            LOG.warning(f"Plex.tv user directory lookup failed: {e}")

        owner = await self._fetch_owner_aliases()
        if owner is not None:
            owner_id, owner_aliases = owner
            entries.setdefault(owner_id, set()).update(owner_aliases)

        return [
            WatchUserDirectoryEntry(
                provider_user_id=account_id,
                aliases=tuple(sorted(aliases)),
            )
            for account_id, aliases in entries.items()
        ]

    async def _fetch_plex_tv_user_map(self) -> dict[str, str]:
        """Fetch Plex account users from Plex.tv and map accountID -> display name."""
        try:
            async with self._plex_tv_session() as plex_tv:
                response = await plex_tv.get(
                    "https://plex.tv/api/users",
                    params={
                        "X-Plex-Client-Identifier": self._plex_client_identifier,
                        "X-Plex-Token": self.token,
                    },
                    headers={"Accept": "application/xml"},
                    timeout=60,
                )
            response.raise_for_status()
            user_map = self._parse_plex_users_xml(response.text or "")
            if not user_map:
                LOG.debug("Plex.tv user lookup returned no mappable users")
            return user_map
        except Exception as e:
            LOG.warning(f"Plex.tv user lookup failed: {e}")
            return {}

    async def _get_plex_tv_user_map(self) -> dict[str, str]:
        """Return cached Plex.tv user map, refreshing when TTL expires."""
        now = datetime.now(UTC)
        if (
            self._plex_user_map_cache is not None
            and self._plex_user_map_expires_at is not None
            and now < self._plex_user_map_expires_at
        ):
            return dict(self._plex_user_map_cache)

        refreshed = await self._fetch_plex_tv_user_map()
        if refreshed:
            self._plex_user_map_cache = dict(refreshed)
            self._plex_user_map_expires_at = now + self._plex_user_map_ttl
            return dict(refreshed)

        if self._plex_user_map_cache is not None:
            # Keep stale cache as best-effort fallback if refresh fails.
            return dict(self._plex_user_map_cache)
        return {}

    @staticmethod
    def _pick_watch_user_key(
        record: Mapping[str, object], plex_users_by_account_id: Mapping[str, str]
    ) -> str | None:
        for field in (
            "user",
            "username",
            "accountTitle",
            "accountName",
            "friendlyName",
        ):
            raw = str(record.get(field, "")).strip()
            if raw:
                return raw
        account_id = str(record.get("accountID", "")).strip()
        if not account_id:
            return None
        return plex_users_by_account_id.get(account_id) or account_id

    async def get_watched_user_snapshots(
        self,
        included_libraries: list[str] | None = None,
    ) -> list[MediaWatchSnapshot]:
        """Return per-user watched snapshots mapped to TMDB IDs."""
        snapshots, _ = await self.get_watched_user_snapshots_with_cursor(
            included_libraries=included_libraries
        )
        return snapshots

    async def _tmdb_by_rating_key(
        self,
        *,
        media_type: MediaType,
        included_libraries: list[str] | None = None,
    ) -> dict[str, int]:
        """Map this server's rating keys to TMDB ids for one media type.

        Watch history only needs each item's identity. get_movies()/get_series()
        additionally walk every collection, re-fetch per-item stream metadata and
        (for shows) every episode in the library - the bulk of their cost, and
        none of it is used here. Resolution itself is unchanged: the same section
        listing with the same GUIDs through the same resolver.
        """
        section_type = "movie" if media_type is MediaType.MOVIE else "show"
        item_type = 1 if media_type is MediaType.MOVIE else 2
        sections = [
            section
            for section in await self.get_library_sections()
            if section.get("type") == section_type
        ]
        if included_libraries is not None:
            included_set = set(included_libraries)
            sections = [
                section for section in sections if section.get("uuid") in included_set
            ]

        tmdb_by_rating_key: dict[str, int] = {}
        for section in sections:
            section_id = section.get("key")
            if not section_id:
                continue
            LOG.debug(
                f"Identifying {section_type} library for watch history: "
                f"{section.get('title', 'Unknown')} (ID: {section_id})"
            )
            items = await self._get_section_metadata_items(
                section_id=section_id,
                params={"type": item_type, "includeGuids": 1},
                timeout=300,
            )
            for item in items:
                if item.get("type") != section_type:
                    continue
                rating_key = str(item.get("ratingKey", "")).strip()
                if not rating_key:
                    continue
                external_ids = await self._resolve_external_ids(item, media_type)
                if external_ids is not None and external_ids.tmdb is not None:
                    tmdb_by_rating_key[rating_key] = int(external_ids.tmdb)
        return tmdb_by_rating_key

    async def get_history_guid_rating_keys(
        self, guids: set[tuple[str, str]]
    ) -> dict[tuple[str, str], set[str]]:
        """Find current rating keys for historical movie and episode GUIDs."""
        media_types = {media_type for media_type, _ in guids}
        if not media_types:
            return {}

        matches: dict[tuple[str, str], set[str]] = {}
        for section in await self.get_library_sections():
            section_id = section.get("key")
            section_type = section.get("type")
            if not section_id or section_type not in ("movie", "show"):
                continue
            media_type = "movie" if section_type == "movie" else "episode"
            if media_type not in media_types:
                continue
            items = await self._get_section_metadata_items(
                section_id=section_id,
                params={
                    "type": 1 if media_type == "movie" else 4,
                    "excludeElements": "Media",
                    "excludeFields": "summary,tagline",
                },
                require_complete=True,
            )
            for item in items:
                if item.get("type") != media_type:
                    continue
                guid = normalize_plex_history_guid(item.get("guid"), media_type)
                rating_key = _history_record_rating_key(item, "ratingKey")
                if guid and rating_key and (media_type, guid) in guids:
                    matches.setdefault((media_type, guid), set()).add(rating_key)
        return matches

    async def get_watched_user_snapshots_with_cursor(
        self,
        included_libraries: list[str] | None = None,
        *,
        viewed_at_gte: datetime | None = None,
        use_cache: bool = True,
    ) -> tuple[list[MediaWatchSnapshot], datetime | None]:
        """Return per-user watched snapshots mapped to TMDB IDs, plus max viewedAt."""
        movie_tmdb_by_rating_key = await self._tmdb_by_rating_key(
            media_type=MediaType.MOVIE, included_libraries=included_libraries
        )
        series_tmdb_by_rating_key = await self._tmdb_by_rating_key(
            media_type=MediaType.SERIES, included_libraries=included_libraries
        )

        sections = await self.get_library_sections()
        scoped_sections = sections
        if included_libraries is not None:
            included_set = set(included_libraries)
            scoped_sections = [s for s in sections if s.get("uuid") in included_set]
        section_ids = [s["key"] for s in scoped_sections if s.get("key")]
        history_records = await self._get_all_history_records(
            library_section_ids=section_ids,
            viewed_at_gte=viewed_at_gte,
            use_cache=use_cache,
        )
        plex_users_by_account_id = await self._get_plex_tv_user_map()

        # identity -> (watched_at, play_count, season_number, episode_number)
        merged: dict[
            tuple[MediaType, int, str, str | None],
            tuple[datetime, int | None, int | None, int | None],
        ] = {}
        max_viewed_at: datetime | None = None
        for record in history_records:
            watched_at = self._fromtimestamp(record.get("viewedAt"))
            if watched_at is None:
                continue
            if max_viewed_at is None or watched_at > max_viewed_at:
                max_viewed_at = watched_at
            watch_user_key = self._pick_watch_user_key(record, plex_users_by_account_id)
            if not watch_user_key:
                continue

            movie_key = _history_record_rating_key(record, "ratingKey")
            tmdb_movie = movie_tmdb_by_rating_key.get(movie_key)
            if tmdb_movie is not None:
                movie_identity = (MediaType.MOVIE, tmdb_movie, watch_user_key, None)
                prev = merged.get(movie_identity)
                if prev is None or watched_at > prev[0]:
                    merged[movie_identity] = (watched_at, None, None, None)

            series_key = _history_record_rating_key(record, "grandparentRatingKey")
            tmdb_series = series_tmdb_by_rating_key.get(series_key)
            if tmdb_series is not None:
                episode_key = _history_record_rating_key(record, "ratingKey") or None
                episode_identity = (
                    MediaType.SERIES,
                    tmdb_series,
                    watch_user_key,
                    episode_key,
                )
                prev = merged.get(episode_identity)
                if prev is None or watched_at > prev[0]:
                    merged[episode_identity] = (
                        watched_at,
                        None,
                        as_int(record.get("parentIndex")),
                        as_int(record.get("index")),
                    )

        snapshots = [
            MediaWatchSnapshot(
                media_type=media_type,
                tmdb_id=tmdb_id,
                watch_user_key=user_key,
                last_watched_at=watched_at,
                play_count=play_count,
                source_item_id=source_item_id,
                season_number=season_number,
                episode_number=episode_number,
            )
            for (media_type, tmdb_id, user_key, source_item_id), (
                watched_at,
                play_count,
                season_number,
                episode_number,
            ) in merged.items()
        ]
        return snapshots, max_viewed_at

    async def is_inventory_empty(
        self,
        media_type: MediaType,
        included_libraries: list[str] | None = None,
    ) -> bool:
        """Confirm raw library counts before reconciling an empty parsed catalog."""
        if included_libraries is not None and not included_libraries:
            return True
        included_set = (
            set(included_libraries) if included_libraries is not None else None
        )
        data, _ = await self._make_request("library/sections")
        container = data.get("MediaContainer") if isinstance(data, dict) else None
        if not isinstance(container, dict):
            return False
        sections = container.get("Directory")
        if sections is None and as_int(container.get("size")) == 0:
            sections = []
        if not isinstance(sections, list):
            return False
        if as_int(container.get("size")) not in (None, len(sections)):
            return False
        expected_type = "movie" if media_type is MediaType.MOVIE else "show"
        for section in sections:
            if not isinstance(section, dict) or not section.get("type"):
                return False
            if section["type"] != expected_type:
                continue
            if included_set is not None and section.get("uuid") not in included_set:
                continue
            if not section.get("key"):
                return False
            page, _ = await self._make_request(
                f"library/sections/{section['key']}/all",
                params={"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 1},
            )
            content = page.get("MediaContainer") if isinstance(page, dict) else None
            if not isinstance(content, dict):
                return False
            if (
                as_int(content.get("totalSize", content.get("size"))) != 0
                or as_int(content.get("size")) not in (None, 0)
                or content.get("Metadata", []) != []
            ):
                return False
        return True

    async def get_aggregated_movies(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedMovieData]:
        """Get aggregated movie data with optional section inclusion."""
        if included_libraries is not None and not included_libraries:
            return []

        movies = await self.get_movies(included_libraries=included_libraries)

        # collect the numeric section IDs that were actually used so history is
        # scoped to the same libraries (avoids pulling all server history)
        sections = await self.get_library_sections()
        movie_sections = [s for s in sections if s.get("type") == "movie"]
        if included_libraries is not None:
            included_set = set(included_libraries)
            movie_sections = [
                s for s in movie_sections if s.get("uuid") in included_set
            ]
        movie_section_ids = [s["key"] for s in movie_sections if s.get("key")]

        movie_keys = {m.id for m in movies}
        history, history_complete = await self._get_all_history(
            rating_keys=movie_keys,
            library_section_ids=movie_section_ids,
        )

        return [
            AggregatedMovieData(
                name=m.name,
                year=m.year,
                external_ids=m.external_ids,
                versions=m.versions,
                view_count=self._merge_view_count(m.view_count, history.get(m.id)),
                last_viewed_at=self._merge_last_viewed(
                    m.last_viewed_at, history.get(m.id)
                ),
                played_by_user_count=history[m.id][2] if m.id in history else None,
                media_server_user_rating=m.media_server_user_rating,
                watch_history_complete=history_complete,
            )
            for m in movies
        ]

    async def get_aggregated_series(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedSeriesData]:
        """Get aggregated series data with optional section inclusion."""
        if included_libraries is not None and not included_libraries:
            return []

        series = await self.get_series(included_libraries=included_libraries)

        # collect all series and season rating keys to scope the history fetch
        series_keys: set[str] = set()
        season_keys: set[str] = set()
        episode_keys: set[str] = set()
        for s in series:
            series_keys.add(s.id)
            for sd in s.season_data:
                if sd.service_season_id:
                    season_keys.add(sd.service_season_id)
                for ep in sd.episode_data:
                    if ep.plex_rating_key:
                        episode_keys.add(ep.plex_rating_key)

        # collect the numeric section IDs for show libraries
        sections = await self.get_library_sections()
        show_sections = [s for s in sections if s.get("type") == "show"]
        if included_libraries is not None:
            included_set = set(included_libraries)
            show_sections = [s for s in show_sections if s.get("uuid") in included_set]
        show_section_ids = [s["key"] for s in show_sections if s.get("key")]

        # fetch cross user episode history keyed by season/series ratingKey
        # episodes: ratingKey=episode, parentRatingKey=season, grandparentRatingKey=series
        season_history, season_history_complete = await self._get_all_history(
            rating_keys=season_keys,
            library_section_ids=show_section_ids,
            key_field="parentRatingKey",
        )
        series_history, series_history_complete = await self._get_all_history(
            rating_keys=series_keys,
            library_section_ids=show_section_ids,
            key_field="grandparentRatingKey",
        )
        # the library scan only reports the connected account's own plays per
        # episode, so merge cross user history at episode level too
        episode_history, episode_history_complete = await self._get_all_history(
            rating_keys=episode_keys,
            library_section_ids=show_section_ids,
            key_field="ratingKey",
        )
        history_complete = (
            season_history_complete
            and series_history_complete
            and episode_history_complete
        )

        result = []
        for s in series:
            merged_seasons = []
            for sd in s.season_data:
                hist = (
                    season_history.get(sd.service_season_id or "")
                    if sd.service_season_id
                    else None
                )
                merged_seasons.append(
                    AggregatedSeasonData(
                        service_series_id=sd.service_series_id,
                        season_number=sd.season_number,
                        size=sd.size,
                        episode_count=sd.episode_count,
                        view_count=self._merge_view_count(sd.view_count, hist),
                        last_viewed_at=self._merge_last_viewed(sd.last_viewed_at, hist),
                        added_at=sd.added_at,
                        air_date=sd.air_date,
                        service_season_id=sd.service_season_id,
                        has_hdr=sd.has_hdr,
                        has_dolby_vision=sd.has_dolby_vision,
                        max_video_width=sd.max_video_width,
                        max_video_height=sd.max_video_height,
                        video_codec_families=sd.video_codec_families,
                        audio_codec_families=sd.audio_codec_families,
                        max_audio_channels=sd.max_audio_channels,
                        subtitle_languages=sd.subtitle_languages,
                        path=sd.path,
                        episode_paths=sd.episode_paths,
                        episode_data=[
                            self._merge_episode_history(
                                ep, episode_history.get(ep.plex_rating_key or "")
                            )
                            for ep in sd.episode_data
                        ],
                        media_server_user_rating=sd.media_server_user_rating,
                    )
                )

            s_hist = series_history.get(s.id)
            result.append(
                AggregatedSeriesData(
                    id=s.id,
                    name=s.name,
                    year=s.year,
                    service=Service.PLEX,
                    library_id=s.library_id,
                    library_name=s.library_name,
                    path=s.path,
                    added_at=s.added_at,
                    external_ids=s.external_ids,
                    size=s.size,
                    view_count=self._merge_view_count(s.view_count, s_hist),
                    last_viewed_at=self._merge_last_viewed(s.last_viewed_at, s_hist),
                    played_by_user_count=s_hist[2] if s_hist else None,
                    media_server_collection_names=s.media_server_collection_names,
                    media_server_genres=s.media_server_genres,
                    media_server_user_rating=s.media_server_user_rating,
                    season_data=merged_seasons,
                    watch_history_complete=history_complete,
                )
            )
        return result

    async def _resolve_tvdb_to_tmdb(self, tvdb_id: str) -> int | None:
        """Resolve a TVDB series ID to a TMDB series ID via the TMDB /find endpoint."""
        resolved = await self._resolve_tmdb_external_id(
            provider="tvdb", provider_id=tvdb_id, media_type=MediaType.SERIES
        )
        return resolved.tmdb if resolved else None

    async def _resolve_tmdb_external_id(
        self,
        *,
        provider: str,
        provider_id: str,
        media_type: MediaType,
        imdb_id: str | None = None,
        tvdb_id: str | None = None,
    ) -> ExternalIDs | None:
        """Resolve an IMDb or TVDB identifier through TMDB's find endpoint."""
        cache_key = (media_type, provider, provider_id)
        cached_tmdb_id = self._external_id_resolution_cache.get(cache_key)
        if cached_tmdb_id is not None:
            return ExternalIDs(
                tmdb=cached_tmdb_id,
                imdb=imdb_id,
                tmdb_collection=None,
                tvdb=tvdb_id,
            )

        tmdb_id: int | None = None
        try:
            async with AsyncTMDBClient() as tmdb:
                data = await tmdb.find_by_external_id(provider_id, f"{provider}_id")
            if isinstance(data, dict):
                result_key = (
                    "movie_results" if media_type is MediaType.MOVIE else "tv_results"
                )
                results = data.get(result_key, [])
                if isinstance(results, list) and results:
                    raw_tmdb_id = results[0].get("id")
                    if raw_tmdb_id is not None:
                        tmdb_id = int(raw_tmdb_id)
        except Exception:
            LOG.warning(
                f"Failed to resolve {provider.upper()} ID {provider_id!r} "
                f"to a TMDB {media_type.value} ID"
            )

        if tmdb_id is None:
            return None
        self._external_id_resolution_cache[cache_key] = tmdb_id
        return ExternalIDs(
            tmdb=tmdb_id,
            imdb=imdb_id,
            tmdb_collection=None,
            tvdb=tvdb_id,
        )

    async def _resolve_external_ids(
        self, media: JsonDict, media_type: MediaType
    ) -> ExternalIDs | None:
        """Parse Plex GUIDs and resolve non-TMDB agents to Reclaimerr's TMDB key."""
        candidates = self._parse_external_id_candidates(media)
        if candidates.tmdb is not None:
            return ExternalIDs(
                tmdb=candidates.tmdb,
                imdb=candidates.imdb,
                tmdb_collection=None,
                tvdb=candidates.tvdb,
            )

        if candidates.anidb:
            mappings = await self._load_anidb_mappings()
            mapped = mappings.get(candidates.anidb)
            if mapped:
                mapped_tmdb = (
                    mapped.tmdb_movie
                    if media_type is MediaType.MOVIE
                    else mapped.tmdb_series
                )
                candidates = _ExternalIDCandidates(
                    tmdb=mapped_tmdb,
                    imdb=candidates.imdb or mapped.imdb,
                    tvdb=candidates.tvdb or mapped.tvdb,
                    anidb=candidates.anidb,
                )
                if candidates.tmdb is not None:
                    return ExternalIDs(
                        tmdb=candidates.tmdb,
                        imdb=candidates.imdb,
                        tmdb_collection=None,
                        tvdb=candidates.tvdb,
                    )

        if candidates.tvdb and media_type is MediaType.SERIES:
            return await self._resolve_tmdb_external_id(
                provider="tvdb",
                provider_id=candidates.tvdb,
                media_type=media_type,
                imdb_id=candidates.imdb,
                tvdb_id=candidates.tvdb,
            )
        if candidates.imdb:
            return await self._resolve_tmdb_external_id(
                provider="imdb",
                provider_id=candidates.imdb,
                media_type=media_type,
                imdb_id=candidates.imdb,
                tvdb_id=candidates.tvdb,
            )
        return None

    async def _load_anidb_mappings(self) -> dict[str, _AnimeListIDs]:
        """Load the AniDB cross-references used by Hama itself once per service."""
        now = datetime.now(UTC)
        if (
            self._anidb_mappings is not None
            and self._anidb_mappings_expires_at is not None
            and now < self._anidb_mappings_expires_at
        ):
            return self._anidb_mappings

        try:
            async with niquests.AsyncSession() as session:
                response = await session.get(_ANIME_LIST_URL, timeout=120)
                response.raise_for_status()
                payload = response.content
            if payload is None:
                raise ValueError("Anime-Lists response did not contain a body")
            if not isinstance(payload, bytes):
                payload = bytes(payload)
            self._anidb_mappings = self._parse_anidb_mappings(payload)
            self._anidb_mappings_expires_at = now + timedelta(days=1)
            LOG.info(
                "Loaded AniDB mappings for Plex Hama compatibility "
                f"({len(self._anidb_mappings)} entries)"
            )
        except Exception as exc:
            LOG.warning(
                f"Failed to load AniDB mappings for Plex Hama compatibility: {exc}"
            )
            self._anidb_mappings = {}
            self._anidb_mappings_expires_at = now + timedelta(minutes=5)
        return self._anidb_mappings

    @staticmethod
    def _parse_anidb_mappings(payload: bytes) -> dict[str, _AnimeListIDs]:
        mappings: dict[str, _AnimeListIDs] = {}
        for _, element in ET.iterparse(BytesIO(payload), events=("end",)):
            if element.tag != "anime":
                continue
            anidb_id = str(element.get("anidbid") or "").strip()
            if not anidb_id.isdigit():
                element.clear()
                continue

            tmdb_movie_raw = str(element.get("tmdbid") or "").strip()
            tmdb_series_raw = str(element.get("tmdbtv") or "").strip()
            imdb_raw = str(element.get("imdbid") or "").strip()
            tvdb_raw = str(element.get("tvdbid") or "").strip()
            mappings[anidb_id] = _AnimeListIDs(
                tmdb_movie=(int(tmdb_movie_raw) if tmdb_movie_raw.isdigit() else None),
                tmdb_series=(
                    int(tmdb_series_raw) if tmdb_series_raw.isdigit() else None
                ),
                imdb=imdb_raw if re.fullmatch(r"tt\d+", imdb_raw) else None,
                tvdb=tvdb_raw if tvdb_raw.isdigit() else None,
            )
            element.clear()
        return mappings

    @staticmethod
    def _parse_external_ids(media: JsonDict) -> ExternalIDs | None:
        candidates = PlexService._parse_external_id_candidates(media)
        if candidates.tmdb is None:
            return None
        return ExternalIDs(
            tmdb=candidates.tmdb,
            imdb=candidates.imdb,
            tmdb_collection=None,
            tvdb=candidates.tvdb,
        )

    @staticmethod
    def _parse_external_id_candidates(media: JsonDict) -> _ExternalIDCandidates:
        """Parse modern, legacy, and Hama Plex GUIDs without network lookups."""
        raw_guids: list[str] = []
        guids = media.get("Guid", [])
        if isinstance(guids, list):
            for guid in guids:
                if isinstance(guid, dict):
                    raw_guids.append(str(guid.get("id") or ""))
                elif isinstance(guid, str):
                    raw_guids.append(guid)
        legacy_guid = media.get("guid")
        if legacy_guid:
            raw_guids.append(str(legacy_guid))

        tmdb_id: int | None = None
        imdb_id: str | None = None
        tvdb_id: str | None = None
        anidb_id: str | None = None

        for raw_guid in raw_guids:
            guid = raw_guid.strip()
            if "://" not in guid:
                continue
            scheme, payload = guid.split("://", 1)
            provider = scheme.rsplit(".", 1)[-1].lower()
            payload = payload.split("?", 1)[0].strip("/")

            if provider == "hama":
                match = _HAMA_ID_RE.match(payload)
                if not match:
                    continue
                hama_provider = match.group("provider").lower()
                value = match.group("id")
                if hama_provider.startswith("anidb") and value.isdigit():
                    anidb_id = value
                elif hama_provider.startswith("tvdb") and value.isdigit():
                    tvdb_id = value
                elif hama_provider in {"tmdb", "tsdb"} and value.isdigit():
                    tmdb_id = int(value)
                elif hama_provider == "imdb" and re.fullmatch(r"tt\d+", value):
                    imdb_id = value
                continue

            value = payload.split("/", 1)[0]
            if provider in {"tmdb", "themoviedb"} and value.isdigit():
                tmdb_id = int(value)
            elif provider in {"tvdb", "thetvdb", "thetvdbdvdorder"}:
                if value.isdigit():
                    tvdb_id = value
            elif provider == "imdb" and re.fullmatch(r"tt\d+", value):
                imdb_id = value

        return _ExternalIDCandidates(
            tmdb=tmdb_id,
            imdb=imdb_id,
            tvdb=tvdb_id,
            anidb=anidb_id,
        )

    @classmethod
    def _episode_versions(
        cls,
        rating_key: str,
        media_entries: Sequence[JsonDict],
        library_id: str,
        library_name: str,
        added_at: datetime | None,
    ) -> tuple[EpisodeVersionData, ...]:
        """One EpisodeVersionData per Plex Media entry (one physical file each)."""
        versions: list[EpisodeVersionData] = []
        for media in media_entries:
            media_id = str(media.get("id", ""))
            parts = media.get("Part") or []
            if not media_id or not parts:
                continue
            part = parts[0]
            streams = part.get("Stream", []) if isinstance(part, dict) else []
            first_video = next(
                (s for s in streams if str(s.get("streamType")) == "1"), {}
            )
            first_audio = next(
                (s for s in streams if str(s.get("streamType")) == "2"), {}
            )
            width = as_int(first_video.get("width") or media.get("width"))
            height = as_int(first_video.get("height") or media.get("height"))
            video_codec_raw = first_video.get("codec") or media.get("videoCodec")
            audio_codec_raw = first_audio.get("codec") or media.get("audioCodec")
            versions.append(
                EpisodeVersionData(
                    service=Service.PLEX,
                    service_item_id=rating_key,
                    service_media_id=media_id,
                    library_id=library_id,
                    library_name=library_name,
                    path=normalize_fpath(part["file"]) if part.get("file") else None,
                    size=sum(p.get("size", 0) or 0 for p in parts),
                    added_at=added_at,
                    video_resolution=media.get("videoResolution")
                    or (
                        guesstimate_resolution(width, height)
                        if width and height
                        else None
                    ),
                    video_width=width,
                    video_height=height,
                    video_codec_family=normalize_video_codec_family(video_codec_raw),
                    video_hdr=cls._is_hdr(first_video) if first_video else None,
                    video_dolby_vision=bool(first_video.get("DOVIPresent"))
                    if first_video
                    else None,
                    video_bitrate=as_int(
                        first_video.get("bitrate") or media.get("bitrate")
                    ),
                    audio_codec_family=normalize_audio_codec_family(audio_codec_raw),
                    audio_channels=as_int(
                        first_audio.get("channels") or media.get("audioChannels")
                    ),
                )
            )
        return tuple(versions)

    @staticmethod
    def _is_hdr(stream: JsonDict) -> bool:
        # bit depth (if less than 10 bits it's not hdr)
        try:
            if int(stream["bitDepth"]) < 10:
                return False
        except Exception:
            pass
        # dolby Vision
        if stream.get("DOVIPresent") or stream.get("DOVIProfile"):
            return True
        # HDR10/HLG transfer functions
        if str(stream.get("colorTrc", "")).lower() in ("smpte2084", "arib-std-b67"):
            return True
        # BT.2020 color primaries (common for HDR)
        if str(stream.get("colorPrimaries", "")).lower() in (
            "bt2020",
            "bt.2020",
            "bt2020nc",
        ):
            return True
        # title contains "hdr"
        if "hdr" in str(stream.get("extendedDisplayTitle", "")).lower():
            return True
        return False

    @staticmethod
    def _unique_languages(streams: JsonList) -> list[str] | None:
        """Extract unique language codes from Plex stream data.

        We maintain the order and only keep the unique values.
        """
        return normalize_languages(
            [
                stream.get("languageCode")
                or stream.get("languageTag")
                or stream.get("language")
                for stream in streams
            ]
        )

    @staticmethod
    def _genre_names(raw_genres: Any) -> list[str] | None:
        """Normalize Plex ``Genre`` tag objects without mixing in TMDB genres."""
        if not isinstance(raw_genres, list):
            return None
        return normalize_name_list(
            [
                genre.get("tag") or genre.get("name")
                for genre in raw_genres
                if isinstance(genre, dict)
            ]
        )

    @classmethod
    def _needs_detailed_stream_metadata(cls, media: JsonDict) -> bool:
        parts = media.get("Part")
        if not isinstance(parts, list) or not parts:
            return True
        first_part = parts[0]
        if not isinstance(first_part, dict):
            return True
        streams = first_part.get("Stream")
        if not isinstance(streams, list) or not streams:
            return True

        typed_streams = [stream for stream in streams if isinstance(stream, dict)]
        for stream_type in {"2", "3"}:
            matching = [
                stream
                for stream in typed_streams
                if str(stream.get("streamType")) == stream_type
            ]
            if matching and cls._unique_languages(matching) is None:
                return True
        return False

    @staticmethod
    def _extract_legacy_tvdb_id(media: JsonDict) -> str | None:
        """Extract a TVDB ID from a legacy Plex agent GUID attribute.

        Handles both show level and episode level GUIDs:
          com.plexapp.agents.thetvdb://301824?lang=en       -> "301824"
          com.plexapp.agents.thetvdb://301824/1/1?lang=en   -> "301824"
        """
        guid = media.get("guid", "")
        if "agents.thetvdb://" not in guid:
            return None
        raw = guid.split("://", 1)[1].split("?")[0].split("/")[0]
        return raw if raw.isdigit() else None

    @staticmethod
    def _merge_view_count(scan_count: int, hist: _HistEntry | None) -> int:
        """Return the higher of the library-scan view count and the history count."""
        if hist is None:
            return scan_count
        return max(scan_count, hist[0])

    @classmethod
    def _merge_episode_history(
        cls, episode: AggregatedEpisodeData, hist: _HistEntry | None
    ) -> AggregatedEpisodeData:
        """Return the episode with cross user history merged into its watch data."""
        if hist is None:
            return episode
        return replace(
            episode,
            view_count=cls._merge_view_count(episode.view_count, hist),
            last_viewed_at=cls._merge_last_viewed(episode.last_viewed_at, hist),
        )

    @staticmethod
    def _merge_last_viewed(
        scan_lva: datetime | None, hist: _HistEntry | None
    ) -> datetime | None:
        """Return the most recent last-viewed timestamp between scan and history."""
        if hist is None:
            return scan_lva
        hist_lva = hist[1]
        if scan_lva is None:
            return hist_lva
        if hist_lva is None:
            return scan_lva
        return max(scan_lva, hist_lva)

    @staticmethod
    def _check_plex_healthy(response: object) -> bool:
        """Check if the Plex /identity response indicates a healthy connection.

        We'll verify the response is a dict and has the expected structure:
        ```python
        {'MediaContainer': {'size': 0, 'apiVersion': '1.2.0', 'claimed': True,
        'machineIdentifier': 'someMachineID', 'version': '1.43.1.10611-1e34174b1'}}
        ```
        """
        return (
            isinstance(response, Mapping)
            and "MediaContainer" in response
            and isinstance(response["MediaContainer"], Mapping)
            and "machineIdentifier" in response["MediaContainer"]
        )

    @staticmethod
    async def test_service(url: str, api_key: str) -> bool:
        """Test Plex service connection without full initialization."""
        async with service_session() as session:
            response = await session.get(
                f"{url.rstrip('/')}/identity",
                headers={"X-Plex-Token": api_key, "Accept": "application/json"},
            )
            response.raise_for_status()
            try:
                data = response.json()
                if PlexService._check_plex_healthy(data):
                    return True
            except Exception:
                pass  # we can just pass and raise the ValueError
            raise ValueError(
                f"Unexpected response (status code: {response.status_code})"
            )
