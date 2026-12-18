from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import niquests
from niquests.exceptions import ReadTimeout
from tenacity import (
    retry,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from backend.core.operation_diagnostics import observe_step
from backend.core.utils.misc import as_int
from backend.core.utils.request import (
    format_http_failure,
    service_session,
    should_retry_on_status,
)
from backend.enums import Service
from backend.models.media import ArrQualityProfile, ArrTag
from backend.models.services.health import HealthResult
from backend.models.services.radarr import RadarrMovie
from backend.services.playback_guard import (
    guard_arr_removal,
    playback_checkpoint,
    playback_step_completed,
)


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    if value is None:
        return default
    return bool(value)


def _as_optional_str(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _as_int_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    values: list[int] = []
    for item in value:
        parsed = as_int(item)
        if parsed is not None:
            values.append(parsed)
    return values


def _as_datetime(value: object) -> datetime | None:
    raw = _as_optional_str(value)
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


# def _mapping_list(value: object) -> list[Mapping[str, object]]:
#     if not isinstance(value, list):
#         return []
#     items: list[Mapping[str, object]] = []
#     for item in value:
#         if isinstance(item, Mapping):
#             items.append(item)
#     return items


def _movie_from_mapping(data: Mapping[str, object]) -> RadarrMovie:
    raw_movie_file = data.get("movieFile")
    movie_file = raw_movie_file if isinstance(raw_movie_file, Mapping) else {}
    return RadarrMovie(
        id=as_int(data.get("id")) or 0,
        title=_as_optional_str(data.get("title")) or "",
        title_slug=_as_optional_str(data.get("titleSlug")),
        tmdb_id=as_int(data.get("tmdbId")),
        imdb_id=_as_optional_str(data.get("imdbId")),
        year=as_int(data.get("year")),
        path=_as_optional_str(data.get("path")) or "",
        has_file=_as_bool(data.get("hasFile")),
        monitored=_as_bool(data.get("monitored")),
        tags=_as_int_list(data.get("tags")),
        file_path=_as_optional_str(movie_file.get("path")),
        file_added_at=_as_datetime(movie_file.get("dateAdded")),
        raw=data,
    )


def build_radarr_movie_from_dict(data: Mapping[str, object]) -> RadarrMovie:
    return _movie_from_mapping(data)


# Radarr MovieHistoryEventType.DownloadFolderImported
_HISTORY_EVENT_DOWNLOAD_FOLDER_IMPORTED = 3


class RadarrClient:
    """Client for interacting with Radarr API."""

    __slots__ = ("api_key", "base_url", "timeout", "session")

    def __init__(self, api_key: str, base_url: str, timeout: int = 300) -> None:
        """Initialize Radarr client.

        Args:
            api_key: Radarr API key
            base_url: Radarr server URL
            timeout: Request timeout in seconds (default: 300)
        """
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

        self.session = service_session()
        self.session.headers.update(
            {
                "X-Api-Key": self.api_key,
                "Content-Type": "application/json",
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
        self,
        method: str,
        endpoint: str,
        *,
        error_context: str | None = None,
        **kwargs: Any,
    ) -> tuple[int, Mapping[str, object] | list[Mapping[str, object]] | None]:
        """Make HTTP request to Radarr API with automatic retry.

        Returns:
            Tuple of (status_code, response_data)
        """
        if method.upper() != "GET":
            await playback_checkpoint()
        url = f"{self.base_url}/api/v3/{endpoint}"
        response = await self.session.request(method, url, **kwargs)
        try:
            response.raise_for_status()
        except niquests.HTTPError as exc:
            if error_context:
                raise ValueError(
                    format_http_failure(
                        action=error_context,
                        exception=exc,
                        response=response,
                        method=method,
                        endpoint=endpoint,
                    )
                ) from exc
            raise

        status_code = response.status_code
        if not status_code:
            raise ValueError("Status code should not be None")

        if method.upper() != "GET":
            playback_step_completed(
                "Radarr deletion completed"
                if method.upper() == "DELETE"
                else "Radarr update completed"
            )
        if response.content:
            return status_code, response.json()
        return status_code, None

    async def health(self) -> HealthResult:
        """Check server health and API key, reporting why it failed."""
        try:
            await self._make_request(
                "GET", "health", error_context="Radarr health check"
            )
        except Exception as exc:
            return HealthResult.failed(exc)
        return HealthResult.healthy()

    async def get_movie(self, movie_id: int) -> RadarrMovie:
        """Get movie by ID."""
        status_code, data = await self._make_request("GET", f"movie/{movie_id}")
        if not isinstance(data, Mapping):
            raise ValueError(
                f"Invalid response for movie {movie_id} (status: {status_code})"
            )
        return build_radarr_movie_from_dict(data)

    async def get_all_movies(self) -> list[RadarrMovie]:
        """Get all movies from Radarr."""
        _, data = await self._make_request("GET", "movie", timeout=self.timeout)
        if not isinstance(data, list):
            return []
        return [
            build_radarr_movie_from_dict(movie)
            for movie in data
            if isinstance(movie, Mapping)
        ]

    async def get_disk_space(
        self, *, strict: bool = False
    ) -> list[dict[str, int | str]]:
        """Get disk space stats from Radarr (GET /diskspace).

        Returns a list of dicts with keys: path, free_space, total_space.
        These are reported by the Radarr server itself, so they work correctly
        regardless of where Reclaimerr is running (Docker, remote machine, etc.).
        """
        status, data = await self._make_request("GET", "diskspace")
        if strict and (status != 200 or not isinstance(data, list)):
            raise ValueError("Radarr disk space is unavailable")
        if not isinstance(data, list):
            return []
        disk_space: list[dict[str, int | str]] = []
        for entry in data:
            if not isinstance(entry, Mapping):
                if strict:
                    raise ValueError("Radarr returned an invalid disk record")
                continue
            path = _as_optional_str(entry.get("path"))
            if path is None:
                if strict:
                    raise ValueError("Radarr returned a disk without a mount path")
                continue
            free = as_int(entry.get("freeSpace"))
            disk_space.append(
                {
                    "path": path,
                    "free_space": free if free is not None else (-1 if strict else 0),
                    # 0 when the mount does not report a total, which some
                    # network and remote volumes do
                    "total_space": as_int(entry.get("totalSpace")) or 0,
                    "label": _as_optional_str(entry.get("label")) or "",
                }
            )
        return disk_space

    async def get_tags(self) -> list[ArrTag]:
        """Get all tags from Radarr."""
        _, data = await self._make_request("GET", "tag")
        if not isinstance(data, list):
            return []
        tags: list[ArrTag] = []
        for tag in data:
            if not isinstance(tag, Mapping):
                continue
            tag_id = as_int(tag.get("id"))
            label = _as_optional_str(tag.get("label"))
            if tag_id is None or label is None:
                continue
            tags.append(ArrTag(id=tag_id, label=label))
        return tags

    async def get_all_tag_details(self) -> dict[str, list[int]]:
        """Get all tags with their associated movie IDs in a single call.

        Returns a dict mapping lowercase tag label → list of Radarr movie IDs.
        """
        _, data = await self._make_request("GET", "tag/detail")
        if not isinstance(data, list):
            return {}
        tag_details: dict[str, list[int]] = {}
        for tag in data:
            if not isinstance(tag, Mapping):
                continue
            label = _as_optional_str(tag.get("label"))
            if label is None:
                continue
            tag_details[label.lower()] = _as_int_list(tag.get("movieIds"))
        return tag_details

    async def create_tag(self, label: str) -> ArrTag:
        """Create a new tag.

        Args:
            label: Tag name

        Returns:
            Created tag
        """
        status_code, data = await self._make_request(
            "POST", "tag", json={"label": label}
        )
        if not isinstance(data, Mapping):
            raise ValueError(
                f"Invalid response when creating tag {label} (status: {status_code})"
            )
        tag_id = as_int(data.get("id"))
        tag_label = _as_optional_str(data.get("label"))
        if tag_id is None or tag_label is None:
            raise ValueError(
                f"Invalid response when creating tag {label} (status: {status_code})"
            )
        return ArrTag(id=tag_id, label=tag_label)

    async def get_or_create_tag(self, label: str) -> ArrTag:
        """Get existing tag by label or create if doesn't exist.

        Args:
            label: Tag name

        Returns:
            Tag object
        """
        tags = await self.get_tags()
        for tag in tags:
            if tag.label.lower() == label.lower():
                return tag
        return await self.create_tag(label)

    async def search_movie(self, tmdb_id: int) -> RadarrMovie:
        """Search for a movie by TMDB ID.

        Args:
            tmdb_id: TMDB ID of the movie

        Returns:
            Movie matching the TMDB ID
        """
        status_code, data = await self._make_request(
            "GET", "movie", params={"tmdbId": tmdb_id}
        )
        if not isinstance(data, list) or not data:
            raise ValueError(
                f"Movie with TMDB ID {tmdb_id} not found (status: {status_code})"
            )
        first_movie = data[0]
        if not isinstance(first_movie, Mapping):
            raise ValueError(
                f"Movie with TMDB ID {tmdb_id} not found (status: {status_code})"
            )
        return build_radarr_movie_from_dict(first_movie)

    async def add_tag_to_movies(
        self, movie_ids: list[int], tag_id: int
    ) -> list[RadarrMovie]:
        """Add a single tag to multiple movies (preserves existing tags).

        Args:
            movie_ids: List of Movie IDs
            tag_id: Tag ID to add

        Returns:
            List of updated movies
        """
        if not movie_ids:
            return []

        status_code, data = await self._make_request(
            "PUT",
            "movie/editor",
            json={
                "movieIds": movie_ids,
                "tags": [tag_id],
                "applyTags": "add",
            },
        )

        if not isinstance(data, list):
            raise ValueError(
                f"Invalid response updating movies {movie_ids} (status: {status_code})"
            )

        return [
            build_radarr_movie_from_dict(updated_movie)
            for updated_movie in data
            if isinstance(updated_movie, Mapping)
        ]

    async def remove_tag_from_movies(
        self, movie_ids: list[int], tag_id: int
    ) -> list[RadarrMovie]:
        """Remove a single tag from multiple movies (preserves other tags).

        Args:
            movie_ids: List of Movie IDs
            tag_id: Tag ID to remove

        Returns:
            List of updated movies
        """
        if not movie_ids:
            return []

        status_code, data = await self._make_request(
            "PUT",
            "movie/editor",
            json={
                "movieIds": movie_ids,
                "tags": [tag_id],
                "applyTags": "remove",
            },
        )

        if not isinstance(data, list):
            raise ValueError(
                f"Invalid response removing tag from movies {movie_ids} (status: {status_code})"
            )

        return [
            build_radarr_movie_from_dict(updated_movie)
            for updated_movie in data
            if isinstance(updated_movie, Mapping)
        ]

    async def get_quality_profiles(self) -> list[ArrQualityProfile]:
        """Get all quality profiles from Radarr."""
        _, data = await self._make_request("GET", "qualityprofile")
        if not isinstance(data, list):
            return []
        profiles: list[ArrQualityProfile] = []
        for entry in data:
            if not isinstance(entry, Mapping):
                continue
            profile_id = as_int(entry.get("id"))
            name = _as_optional_str(entry.get("name"))
            if profile_id is None or not name:
                continue
            profiles.append(ArrQualityProfile(id=profile_id, name=name))
        return profiles

    async def get_root_folders(self) -> list[str]:
        """Get the root folder paths new movies can be added to."""
        _, data = await self._make_request("GET", "rootfolder")
        if not isinstance(data, list):
            return []
        return [
            path
            for entry in data
            if isinstance(entry, Mapping)
            and (path := _as_optional_str(entry.get("path")))
        ]

    async def lookup_movie(self, tmdb_id: int) -> Mapping[str, object] | None:
        """Look a movie up by TMDB ID, whether or not it is in Radarr.

        The result carries a non-zero ``id`` when the movie is already added.
        Radarr's lookup leaves ``id`` out even for added movies, so the library
        is checked first.
        """
        _, existing = await self._make_request(
            "GET", "movie", params={"tmdbId": tmdb_id}
        )
        if isinstance(existing, list) and existing:
            first = existing[0]
            if isinstance(first, Mapping) and as_int(first.get("tmdbId")) == tmdb_id:
                return first
        _, data = await self._make_request(
            "GET",
            "movie/lookup/tmdb",
            params={"tmdbId": tmdb_id},
            error_context=f"Radarr lookup for TMDB {tmdb_id}",
        )
        return data if isinstance(data, Mapping) else None

    async def add_movie(
        self,
        lookup: Mapping[str, object],
        *,
        root_folder_path: str,
        quality_profile_id: int,
        search: bool,
    ) -> None:
        """Add a movie from a `lookup_movie` result, monitored."""
        payload = {
            **lookup,
            "qualityProfileId": quality_profile_id,
            "rootFolderPath": root_folder_path,
            "monitored": True,
            "minimumAvailability": lookup.get("minimumAvailability") or "released",
            "addOptions": {"searchForMovie": search, "monitor": "movieOnly"},
        }
        payload.pop("id", None)
        payload.pop("path", None)
        await self._make_request(
            "POST", "movie", json=payload, error_context="Radarr add movie"
        )

    async def add_import_exclusion(self, movie_id: int) -> None:
        """Add an exclusion while retaining the unmonitored movie entry."""
        movie = await self.get_movie(movie_id)
        raw = movie.raw or {}
        tmdb_id = as_int(raw.get("tmdbId"))
        if tmdb_id is None or tmdb_id <= 0:
            raise ValueError("Radarr movie is missing a TMDB ID; exclusion not added")
        _, exclusions = await self._make_request("GET", "exclusions")
        if not isinstance(exclusions, list):
            raise ValueError("Invalid Radarr import exclusions response")
        if any(
            isinstance(e, Mapping) and as_int(e.get("tmdbId")) == tmdb_id
            for e in exclusions
        ):
            return
        await self._make_request(
            "POST",
            "exclusions",
            json={
                "tmdbId": tmdb_id,
                "movieTitle": movie.title,
                "movieYear": movie.year,
            },
            error_context="Radarr add import exclusion",
        )

    async def remove_import_exclusion(self, tmdb_id: int) -> bool:
        """Remove the import exclusion for a TMDB ID. Returns whether one existed."""
        _, data = await self._make_request("GET", "exclusions")
        if not isinstance(data, list):
            return False
        removed = False
        for entry in data:
            if not isinstance(entry, Mapping) or as_int(entry.get("tmdbId")) != tmdb_id:
                continue
            exclusion_id = as_int(entry.get("id"))
            if exclusion_id is None:
                continue
            await self._make_request(
                "DELETE",
                f"exclusions/{exclusion_id}",
                error_context="Radarr remove import exclusion",
            )
            removed = True
        return removed

    async def set_movies_quality_profile(
        self, movie_ids: list[int], quality_profile_id: int
    ) -> list[RadarrMovie]:
        """Move movies onto a different quality profile, leaving files in place.

        Args:
            movie_ids: List of Movie IDs
            quality_profile_id: Quality profile to apply

        Returns:
            List of updated movies
        """
        if not movie_ids:
            return []

        status_code, data = await self._make_request(
            "PUT",
            "movie/editor",
            json={
                "movieIds": movie_ids,
                "qualityProfileId": quality_profile_id,
            },
        )

        if not isinstance(data, list):
            raise ValueError(
                f"Invalid response setting quality profile on movies {movie_ids} "
                f"(status: {status_code})"
            )

        return [
            build_radarr_movie_from_dict(updated_movie)
            for updated_movie in data
            if isinstance(updated_movie, Mapping)
        ]

    async def search_movies(self, movie_ids: list[int]) -> None:
        """Queue a search for movies so Radarr can grab a new release."""
        if not movie_ids:
            return

        await self._make_request(
            "POST",
            "command",
            json={"name": "MoviesSearch", "movieIds": movie_ids},
            error_context=f"Failed to queue a search for movies {movie_ids}",
        )

    @observe_step(
        "provider_delete",
        subject="provider_request",
        provider="radarr",
        reference="movie_ids",
    )
    async def delete_movies(
        self,
        movie_ids: list[int],
        delete_files: bool = True,
        add_import_exclusion: bool = False,
    ) -> None:
        """Delete multiple movies at once."""
        if delete_files:
            await guard_arr_removal(self, Service.RADARR, movie_ids)
        status_code, _ = await self._make_request(
            "DELETE",
            "movie/editor",
            json={
                "movieIds": movie_ids,
                "deleteFiles": delete_files,
                "addImportExclusion": add_import_exclusion,
            },
            error_context=f"Failed to delete movies {movie_ids} via Radarr",
        )
        if status_code != 200:
            raise ValueError(
                f"Failed to delete movies {movie_ids} (status: {status_code})"
            )

    async def get_movie_files(self, movie_id: int) -> list[dict[str, object]]:
        """Get the movie file records Radarr holds for a movie.

        Mirrors Sonarr's `get_episodes`: raw dicts, deliberately untyped, because
        the caller only needs `id` and `path` to line a file up against the
        version it wants removed.
        """
        status_code, data = await self._make_request(
            "GET",
            "moviefile",
            params={"movieId": movie_id},
            timeout=60,
        )
        if (
            status_code != 200
            or not isinstance(data, list)
            or any(not isinstance(entry, Mapping) for entry in data)
        ):
            raise ValueError(
                f"Invalid response getting movie files for movie {movie_id} "
                f"(status: {status_code})"
            )
        return [dict(entry) for entry in data]

    async def get_import_history(
        self, page_size: int = 1000
    ) -> list[dict[str, object]]:
        """Get every download-folder import event across all movies, newest first.

        Asks Radarr to filter by event type, then filters again locally in case
        an older Radarr ignores the parameter.
        """
        if page_size <= 0:
            raise ValueError("Import history page size must be positive")
        records: list[dict[str, object]] = []
        previous_page: list[object] = []
        fetched = 0
        page = 1
        while True:
            status_code, data = await self._make_request(
                "GET",
                "history",
                params={
                    "page": page,
                    "pageSize": page_size,
                    "sortKey": "date",
                    "sortDirection": "descending",
                    "eventType": _HISTORY_EVENT_DOWNLOAD_FOLDER_IMPORTED,
                },
                timeout=self.timeout,
            )
            if not isinstance(data, Mapping):
                raise ValueError(
                    f"Invalid response getting import history page {page} "
                    f"(status: {status_code})"
                )
            raw_records = data.get("records")
            if not isinstance(raw_records, list):
                raise ValueError(f"Invalid records in import history page {page}")
            total = as_int(data.get("totalRecords"))
            if not raw_records:
                if total is not None and fetched < total:
                    raise ValueError(f"Incomplete import history at page {page}")
                return records
            if raw_records == previous_page:
                raise ValueError(f"Repeated import history page {page}")
            previous_page = raw_records
            fetched += len(raw_records)
            records += [
                dict(r)
                for r in raw_records
                if isinstance(r, Mapping)
                and r.get("eventType")
                in ("downloadFolderImported", _HISTORY_EVENT_DOWNLOAD_FOLDER_IMPORTED)
            ]
            if total is not None and fetched >= total:
                return records
            page += 1

    async def get_first_import_dates(self):
        """Earliest known successful import per movie, as naive UTC datetimes."""
        dates: dict[int, datetime] = {}
        for record in await self.get_import_history():
            movie_id = as_int(record.get("movieId"))
            imported_at = _as_datetime(record.get("date"))
            if movie_id is None or movie_id <= 0 or imported_at is None:
                continue
            dates[movie_id] = min(dates.get(movie_id, imported_at), imported_at)
        return dates

    @observe_step(
        "provider_delete",
        subject="provider_request",
        provider="radarr",
        reference="movie_file_ids",
    )
    async def delete_movie_files(
        self,
        movie_file_ids: list[int],
        *,
        before_delete: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Delete individual movie files without touching the Radarr movie entry.

        This is what makes a partial version delete possible: a movie with two
        qualities under one Radarr entry can give up one of them while Radarr
        keeps the entry and its remaining file.
        """
        await guard_arr_removal(self, Service.RADARR, movie_file_ids, files=True)
        if not movie_file_ids:
            return
        if before_delete is not None:
            await before_delete()
        status_code, _ = await self._make_request(
            "DELETE",
            "moviefile/bulk",
            json={"movieFileIds": movie_file_ids},
            timeout=120,
            error_context=(f"Failed to delete movie files {movie_file_ids} via Radarr"),
        )
        if status_code not in {200, 204}:
            raise ValueError(
                f"Failed to delete movie files {movie_file_ids} (status: {status_code})"
            )

    @observe_step(
        "provider_unmonitor",
        subject="provider_request",
        provider="radarr",
        reference="movie_ids",
    )
    async def unmonitor_movies(self, movie_ids: list[int]) -> None:
        """Set multiple movies to unmonitored so Radarr won't queue re-downloads."""
        if not movie_ids:
            return
        await self._make_request(
            "PUT",
            "movie/editor",
            json={"movieIds": movie_ids, "monitored": False},
            error_context=f"Failed to unmonitor movies {movie_ids} via Radarr",
        )

    async def rescan_movies(self, movie_ids: list[int]) -> None:
        """Queue a RefreshMovie command so Radarr re-checks metadata and file status.

        Uses RefreshMovie (not RescanMovie) because RescanMovie only adds newly found files;
        RefreshMovie also removes stale file records when files have been deleted from disk.
        """
        if not movie_ids:
            return
        await self._make_request(
            "POST",
            "command",
            json={"name": "RefreshMovie", "movieIds": movie_ids},
        )

    @staticmethod
    async def test_service(url: str, api_key: str) -> bool:
        """Test Radarr service connection without full initialization."""
        async with service_session() as session:
            response = await session.get(
                f"{url.rstrip('/')}/api/v3/health",
                headers={"X-Api-Key": api_key},
            )
            response.raise_for_status()
            if response.status_code == 200:
                return True
            raise ValueError(f"Unexpected status code: {response.status_code}")
