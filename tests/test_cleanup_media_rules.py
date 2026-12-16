from __future__ import annotations

import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.candidate_views import build_rule_preview_items
from backend.core.rule_engine import (
    RULE_VALUE_UNAVAILABLE,
    TARGET_EPISODE,
    TARGET_MOVIE_VERSION,
    TARGET_SEASON,
    TARGET_SERIES,
    ArrRuleDataResolver,
    CollectionSiblingRuleDataResolver,
    FavoritesRuleDataResolver,
    RankRuleDataResolver,
    SeerrRequestResolver,
    SonarrRuleDataResolver,
    SonarrSeasonAirState,
    _season_watch_progress,
    evaluate_advanced_rule,
    explain_advanced_rule,
)
from backend.database import Base
from backend.database.models import (
    AdminNotice,
    Episode,
    GeneralSettings,
    MediaFavorite,
    MediaWatchUser,
    MediaWatchUserEpisode,
    Movie,
    MovieArrRef,
    MovieVersion,
    PlaybackHistoryEvent,
    ProtectedMedia,
    ReclaimCandidate,
    ReclaimRule,
    Season,
    Series,
    SeriesArrRef,
    SeriesServiceRef,
    ServiceConfig,
    User,
)
from backend.enums import LeavingSoonCollectionSort, MediaType, Service
from backend.models.cleanup import RulePreviewMatchMetadata
from backend.services.seerr_cache import SeerrRequestSnapshot, SeerrSnapshotState
from backend.tasks import cleanup as cleanup_tasks
from backend.tasks.cleanup import (
    _activate_seerr_request_resolver_for_rules,
    _aggregate_sonarr_status,
    _compute_requester_has_watched_for_key,
    _compute_requester_tv_watch_targets_for_key,
    _evaluate_movie_rule,
    _evaluate_movie_version_rule,
    _evaluate_rule_for_episode,
    _evaluate_rule_for_season,
    _process_series_episodes,
    _process_series_seasons,
    _reconcile_rule_managed_protections,
    _scan_with_db,
    _sonarr_season_air_states,
    _SonarrRefRuleState,
    collect_rule_preview_matches,
    collect_rule_preview_matches_with_metadata,
    explain_requester_watch,
)
from backend.utils.helpers import LeavingSoonVisibility


def _make_rule(media_type: MediaType, **overrides: object) -> ReclaimRule:
    target_scope = str(
        overrides.pop(
            "target_scope",
            "movie_version" if media_type == MediaType.MOVIE else "series",
        )
    )
    rule = ReclaimRule(
        name="rule",
        media_type=media_type,
        enabled=True,
        target_scope=target_scope,
        definition=_definition_from_overrides(overrides),
        action={"candidate": True, "media_server_action": "delete"},
    )
    return rule


def _definition_from_overrides(overrides: dict[str, object]) -> dict[str, object]:
    children: list[dict[str, object]] = []

    def add(field: str, operator: str, value: object | None = None) -> None:
        node: dict[str, object] = {
            "type": "condition",
            "field": field,
            "operator": operator,
        }
        if operator not in {"exists", "not_exists", "is_true", "is_false"}:
            node["value"] = value
        children.append(node)

    mapping = {
        "library_ids": ("library.id", "contains_any"),
        "paths": ("media.path", "matches_any_regex"),
        "min_popularity": ("tmdb.popularity", "greater_than_or_equal"),
        "max_popularity": ("tmdb.popularity", "less_than_or_equal"),
        "min_vote_average": ("tmdb.vote_average", "greater_than_or_equal"),
        "max_vote_average": ("tmdb.vote_average", "less_than_or_equal"),
        "min_vote_count": ("tmdb.vote_count", "greater_than_or_equal"),
        "max_vote_count": ("tmdb.vote_count", "less_than_or_equal"),
        "min_view_count": ("watch.view_count", "greater_than_or_equal"),
        "max_view_count": ("watch.view_count", "less_than_or_equal"),
        "min_days_since_added": ("media.days_since_added", "greater_than_or_equal"),
        "max_days_since_added": ("media.days_since_added", "less_than_or_equal"),
        "min_days_since_last_watched": (
            "watch.days_since_last_watched",
            "greater_than_or_equal",
        ),
        "max_days_since_last_watched": (
            "watch.days_since_last_watched",
            "less_than_or_equal",
        ),
        "min_days_since_release": ("tmdb.days_since_release", "greater_than_or_equal"),
        "max_days_since_release": ("tmdb.days_since_release", "less_than_or_equal"),
        "min_days_since_first_air_date": (
            "tmdb.days_since_first_air_date",
            "greater_than_or_equal",
        ),
        "max_days_since_first_air_date": (
            "tmdb.days_since_first_air_date",
            "less_than_or_equal",
        ),
        "min_days_since_last_air_date": (
            "tmdb.days_since_last_air_date",
            "greater_than_or_equal",
        ),
        "max_days_since_last_air_date": (
            "tmdb.days_since_last_air_date",
            "less_than_or_equal",
        ),
        "min_days_since_season_air_date": (
            "season.days_since_air_date",
            "greater_than_or_equal",
        ),
        "max_days_since_season_air_date": (
            "season.days_since_air_date",
            "less_than_or_equal",
        ),
        "min_size": ("media.size", "greater_than_or_equal"),
        "max_size": ("media.size", "less_than_or_equal"),
        "series_status": ("series.status", "contains_any"),
        "video_codec_families_in": ("video.codec_family", "contains_any"),
        "video_codec_families_not_in": ("video.codec_family", "not_contains_any"),
        "audio_codec_families_in": ("audio.codec_family", "contains_any"),
        "audio_codec_families_not_in": ("audio.codec_family", "not_contains_any"),
        "min_video_width": ("video.width", "greater_than_or_equal"),
        "max_video_width": ("video.width", "less_than_or_equal"),
        "min_video_height": ("video.height", "greater_than_or_equal"),
        "max_video_height": ("video.height", "less_than_or_equal"),
        "min_audio_channels": ("audio.channels", "greater_than_or_equal"),
        "max_audio_channels": ("audio.channels", "less_than_or_equal"),
        "min_duration": ("media.duration", "greater_than_or_equal"),
        "max_duration": ("media.duration", "less_than_or_equal"),
        "min_audio_track_count": ("audio.track_count", "greater_than_or_equal"),
        "max_audio_track_count": ("audio.track_count", "less_than_or_equal"),
        "audio_languages_in": ("audio.languages", "contains_any"),
        "audio_languages_not_in": ("audio.languages", "not_contains_any"),
        "subtitle_languages_in": ("subtitle.languages", "contains_any"),
        "subtitle_languages_not_in": ("subtitle.languages", "not_contains_any"),
        "video_color_spaces_in": ("video.color_space", "contains_any"),
        "video_color_spaces_not_in": ("video.color_space", "not_contains_any"),
        "video_color_transfers_in": ("video.color_transfer", "contains_any"),
        "video_color_transfers_not_in": ("video.color_transfer", "not_contains_any"),
        "video_color_primaries_in": ("video.color_primaries", "contains_any"),
        "video_color_primaries_not_in": (
            "video.color_primaries",
            "not_contains_any",
        ),
    }
    for key, (field, operator) in mapping.items():
        value = overrides.get(key)
        if value is not None and value != []:
            add(field, operator, value)

    if overrides.get("include_never_watched") is True:
        add("watch.last_viewed_at", "not_exists")
    elif "include_never_watched" in overrides:
        add("watch.last_viewed_at", "exists")
    if overrides.get("has_hdr") is not None:
        add("video.hdr", "is_true" if overrides["has_hdr"] else "is_false")
    if overrides.get("has_dolby_vision") is not None:
        add(
            "video.dolby_vision",
            "is_true" if overrides["has_dolby_vision"] else "is_false",
        )

    return {"version": 1, "root": {"type": "group", "op": "and", "children": children}}


def _condition(
    field: str, operator: str, value: object | None = None
) -> dict[str, object]:
    node: dict[str, object] = {
        "type": "condition",
        "field": field,
        "operator": operator,
    }
    if operator not in {"exists", "not_exists", "is_true", "is_false"}:
        node["value"] = value
    return node


def _group(op: str, *children: dict[str, object]) -> dict[str, object]:
    return {"type": "group", "op": op, "children": list(children)}


def _rule_with_root(
    media_type: MediaType, target_scope: str, root: dict[str, object]
) -> ReclaimRule:
    return ReclaimRule(
        name="logical rule",
        media_type=media_type,
        enabled=True,
        target_scope=target_scope,
        definition={"version": 1, "root": root},
        action={"candidate": True, "media_server_action": "delete"},
    )


def _make_movie_version(
    *,
    service_media_id: str,
    service_item_id: str,
    library_id: str = "lib-1",
    library_name: str = "Library 1",
    **overrides: object,
) -> MovieVersion:
    version = MovieVersion(
        movie_id=1,
        service=Service.PLEX,
        service_item_id=service_item_id,
        service_media_id=service_media_id,
        library_id=library_id,
        library_name=library_name,
    )
    for key, value in overrides.items():
        setattr(version, key, value)
    return version


def _make_series_ref(
    *,
    service_id: str,
    library_id: str = "lib-1",
    library_name: str = "Library 1",
    path: str | None = None,
) -> SeriesServiceRef:
    ref = SeriesServiceRef(
        series_id=1,
        service=Service.PLEX,
        service_id=service_id,
        library_id=library_id,
        library_name=library_name,
    )
    ref.path = path
    return ref


def _make_physical_season(series_id: int, season_number: int = 1) -> Season:
    return Season(
        series_id=series_id,
        season_number=season_number,
        size=1024,
        path=f"/media/series-{series_id}/Season {season_number:02d}",
    )


def _make_single_condition_rule(
    *,
    name: str,
    media_type: MediaType,
    target_scope: str,
    field: str,
    operator: str,
    value: object | None = None,
) -> ReclaimRule:
    condition: dict[str, object] = {
        "type": "condition",
        "field": field,
        "operator": operator,
    }
    if value is not None:
        condition["value"] = value
    return ReclaimRule(
        name=name,
        media_type=media_type,
        enabled=True,
        target_scope=target_scope,
        definition={
            "version": 1,
            "root": {"type": "group", "op": "and", "children": [condition]},
        },
        action={"candidate": True, "media_server_action": "delete"},
    )


def _make_multi_condition_rule(
    *,
    name: str,
    media_type: MediaType,
    target_scope: str,
    conditions: list[dict[str, object]],
) -> ReclaimRule:
    return ReclaimRule(
        name=name,
        media_type=media_type,
        enabled=True,
        target_scope=target_scope,
        definition={
            "version": 1,
            "root": {"type": "group", "op": "and", "children": conditions},
        },
        action={"candidate": True, "media_server_action": "delete"},
    )


def _snapshot_state(
    snapshot: SeerrRequestSnapshot | None, *, config_id: int = 1
) -> SeerrSnapshotState:
    """One healthy Seerr holding `snapshot`, matching the fixtures qualified ids."""
    return SeerrSnapshotState(
        merged=snapshot,
        by_config_id={config_id: snapshot} if snapshot is not None else {},
        errors_by_config_id={} if snapshot is not None else {config_id: "unavailable"},
        healthy_config_ids={config_id} if snapshot is not None else set(),
        configured_config_ids={config_id},
    )


class _LeavingSoonSyncServiceFake:
    def __init__(
        self,
        *,
        fail_sync: bool = False,
        fail_delete_titles: set[str] | None = None,
    ) -> None:
        self.calls: list[dict[str, object]] = []
        self.delete_calls: list[tuple[str | None, str | None]] = []
        self._fail_sync = fail_sync
        self._fail_delete_titles = set(fail_delete_titles or set())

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
        if self._fail_sync:
            raise RuntimeError("sync failure")
        self.calls.append(
            {
                "movie_title": movie_title,
                "series_title": series_title,
                "movie_item_ids": set(movie_item_ids),
                "series_item_ids": set(series_item_ids),
                "collection_sort": collection_sort,
                "item_deadlines": dict(item_deadlines or {}),
                "movie_poster": movie_poster,
                "series_poster": series_poster,
                "movie_thumb": movie_thumb,
                "series_thumb": series_thumb,
                "collection_visibility": collection_visibility,
            }
        )

    async def delete_leaving_soon_collections(
        self,
        *,
        movie_title: str | None = None,
        series_title: str | None = None,
    ) -> None:
        self.delete_calls.append((movie_title, series_title))
        failed = self._fail_delete_titles & {movie_title, series_title}
        if failed:
            raise RuntimeError(f"delete failure for {sorted(failed)}")


class _SonarrTagRefreshClientFake:
    def __init__(
        self,
        *,
        series: list[SimpleNamespace] | None = None,
        tags: list[SimpleNamespace] | None = None,
        fail: bool = False,
    ) -> None:
        self._series = list(series or [])
        self._tags = list(tags or [])
        self._fail = fail

    async def get_all_series(self) -> list[SimpleNamespace]:
        if self._fail:
            raise RuntimeError("sonarr unavailable")
        return list(self._series)

    async def get_tags(self) -> list[SimpleNamespace]:
        if self._fail:
            raise RuntimeError("sonarr unavailable")
        return list(self._tags)


class _SonarrEpisodeStateClientFake:
    def __init__(
        self,
        *,
        series: list[SimpleNamespace] | None = None,
        episodes: dict[tuple[int, int], list[dict[str, object]]] | None = None,
        fail_series: bool = False,
        fail_episodes: bool = False,
    ) -> None:
        self._series = list(series or [])
        self._episodes = dict(episodes or {})
        self._fail_series = fail_series
        self._fail_episodes = fail_episodes
        self.series_calls = 0
        self.episode_calls: list[tuple[int, int | None]] = []
        self.episode_file_requests: list[int] = []
        self.get_episode_first_import_dates = AsyncMock(return_value={})

    async def get_all_series(self) -> list[SimpleNamespace]:
        self.series_calls += 1
        if self._fail_series:
            raise RuntimeError("sonarr series unavailable")
        return list(self._series)

    async def get_episodes(
        self,
        series_id: int,
        season_number: int | None = None,
        *,
        include_episode_file: bool = False,
    ) -> list[dict[str, object]]:
        self.episode_calls.append((series_id, season_number))
        if include_episode_file:
            self.episode_file_requests.append(series_id)
        if self._fail_episodes:
            raise RuntimeError("sonarr episodes unavailable")
        if season_number is None:
            return [
                episode
                for (key_series_id, _), episodes in self._episodes.items()
                if key_series_id == series_id
                for episode in episodes
            ]
        return list(self._episodes.get((series_id, season_number), []))

    async def get_disk_space(self) -> list[dict[str, object]]:
        return []


class _SonarrSharedRuleDataClientFake(_SonarrEpisodeStateClientFake):
    def __init__(
        self,
        *,
        series: list[SimpleNamespace],
        tags: list[SimpleNamespace],
        episodes: dict[tuple[int, int], list[dict[str, object]]],
    ) -> None:
        super().__init__(series=series, episodes=episodes)
        self._tags = list(tags)

    async def get_tags(self) -> list[SimpleNamespace]:
        return list(self._tags)


class _RadarrTagRefreshClientFake:
    def __init__(
        self,
        *,
        movies: list[SimpleNamespace] | None = None,
        tags: list[SimpleNamespace] | None = None,
        fail: bool = False,
    ) -> None:
        self._movies = list(movies or [])
        self._tags = list(tags or [])
        self._fail = fail

    async def get_all_movies(self) -> list[SimpleNamespace]:
        if self._fail:
            raise RuntimeError("radarr unavailable")
        return list(self._movies)

    async def get_tags(self) -> list[SimpleNamespace]:
        if self._fail:
            raise RuntimeError("radarr unavailable")
        return list(self._tags)


class CleanupMediaRuleTests(unittest.TestCase):
    def test_arr_action_resolution_logs_rule_and_fallback_sources(self) -> None:
        rule_candidate = cast(Any, SimpleNamespace(id=41, matched_rule_ids=[7, 8]))
        rules = {
            7: cast(Any, SimpleNamespace(action={"arr_action": "delete"})),
            8: cast(Any, SimpleNamespace(action={"arr_action": "unmonitor"})),
        }
        with patch.object(cleanup_tasks.LOG, "debug") as debug:
            action = cleanup_tasks._get_arr_action(
                rule_candidate, rules, default_behavior="remove_if_empty"
            )

        self.assertEqual(action, "unmonitor")
        message = debug.call_args.args[0]
        self.assertIn("candidate 41: unmonitor", message)
        self.assertIn("source=matched_rule", message)
        self.assertIn("matched_rule_ids=[7, 8]", message)
        self.assertIn("configured_fallback=remove_if_empty", message)

        fallback_candidate = cast(Any, SimpleNamespace(id=42, matched_rule_ids=[]))
        with patch.object(cleanup_tasks.LOG, "debug") as debug:
            action = cleanup_tasks._get_arr_action(
                fallback_candidate, {}, default_behavior="unmonitor"
            )

        self.assertEqual(action, "unmonitor")
        message = debug.call_args.args[0]
        self.assertIn("candidate 42: unmonitor", message)
        self.assertIn("source=global_fallback", message)
        self.assertIn("matched_rule_ids=[]", message)

    def test_movie_version_extended_metadata_fields_match(self) -> None:
        movie = Movie(
            title="Movie",
            tmdb_id=1,
            year=2005,
            original_language="en",
            origin_country=["US"],
            runtime=116,
        )
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            service=Service.JELLYFIN,
            container="mkv",
            video_bitrate=12_000_000,
            video_bit_depth=10,
            audio_bitrate=640_000,
            subtitle_count=2,
            subtitle_has_forced=True,
            size=1,
        )
        other_version = _make_movie_version(
            service_media_id="media-2",
            service_item_id="item-2",
        )
        movie.versions = [version, other_version]
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                _condition("media.year", "equals", 2005),
                _condition("media.container", "contains_any", ["MKV"]),
                _condition("tmdb.original_language", "contains_any", ["eng"]),
                _condition("tmdb.origin_country", "contains_any", ["us"]),
                _condition("tmdb.runtime_minutes", "equals", 116),
                _condition("video.bitrate_kbps", "equals", 12000),
                _condition("video.bit_depth", "equals", 10),
                _condition("audio.bitrate_kbps", "equals", 640),
                _condition("subtitle.track_count", "equals", 2),
                _condition("subtitle.has_forced", "is_true"),
                _condition("movie.version_count", "equals", 2),
            ),
        )

        self.assertTrue(_evaluate_movie_version_rule(movie, version, rule, {}, []))

    def test_movie_version_identifier_favorite_collection_and_rating_fields_match(
        self,
    ) -> None:
        now = datetime.now(UTC)
        movie = Movie(
            title="Exact Movie",
            tmdb_id=1,
            media_server_user_rating=7.5,
        )
        movie.id = 7
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=1,
            media_server_user_rating=8.5,
        )
        movie.versions = [version]
        ArrRuleDataResolver(movie_ids_by_movie_id={7: {123}}).activate()
        FavoritesRuleDataResolver({(MediaType.MOVIE, 1): {"alice"}}).activate()
        CollectionSiblingRuleDataResolver({7: now - timedelta(days=3)}).activate()
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                _condition("media.title", "equals", "exact movie"),
                _condition("media_server.user_rating", "greater_than_or_equal", 8),
                _condition("arr.movie_ids", "contains_any", ["123"]),
                _condition("favorites.exists", "is_true"),
                _condition("favorites.usernames", "contains_any", ["Alice"]),
                _condition("favorites.user_count", "equals", 1),
                _condition("collection.latest_sibling_watched_at", "exists"),
                _condition(
                    "collection.days_since_latest_sibling_watched",
                    "less_than_or_equal",
                    5,
                ),
            ),
        )

        self.assertTrue(_evaluate_movie_version_rule(movie, version, rule, {}, []))

    def test_tv_arr_favorites_ranks_and_rating_fields_match(self) -> None:
        series = Series(
            title="Exact Series",
            tmdb_id=42,
            media_server_user_rating=5.0,
        )
        series.id = 10
        season = Season(
            series_id=10,
            season_number=2,
            size=1,
            media_server_user_rating=6.0,
        )
        season.id = 20
        episode = Episode(
            season_id=20,
            episode_number=8,
            size=1,
            media_server_user_rating=7.0,
        )
        episode.id = 30
        series.seasons = [season]
        season.episodes = [episode]
        ArrRuleDataResolver(series_ids_by_series_id={10: {456}}).activate()
        FavoritesRuleDataResolver({(MediaType.SERIES, 42): {"bob"}}).activate()
        RankRuleDataResolver(
            season_rank_by_id={20: 2},
            episode_rank_by_id={30: 7},
        ).activate()
        season_rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_SEASON,
            _group(
                "and",
                _condition("media.title", "equals", "exact series"),
                _condition("arr.series_ids", "contains_any", ["456"]),
                _condition("favorites.exists", "is_true"),
                _condition("favorites.usernames", "contains_any", ["BOB"]),
                _condition("favorites.user_count", "equals", 1),
                _condition("season.position_by_air_date", "equals", 2),
                _condition("media_server.user_rating", "greater_than_or_equal", 6),
            ),
        )
        episode_rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_EPISODE,
            _group(
                "and",
                _condition("arr.series_ids", "contains_any", ["456"]),
                _condition("episode.position_by_air_date", "equals", 7),
                _condition("season.position_by_air_date", "equals", 2),
                _condition("media_server.user_rating", "equals", 7),
            ),
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, season_rule, {}, []))
        self.assertTrue(
            _evaluate_rule_for_episode(series, season, episode, episode_rule, {}, [])
        )

    def test_external_rating_fields_match_movie_version_scope(self) -> None:
        movie = Movie(
            title="Movie",
            tmdb_id=1,
            rottentomatoes_tomato_meter=91,
            rottentomatoes_tomato_vote_count=147,
            rottentomatoes_popcorn_meter=84,
            rottentomatoes_popcorn_vote_count=53440,
            metacritic_metascore=73,
            metacritic_vote_count=22,
            metacritic_user_score=88,
            metacritic_user_vote_count=2188,
            trakt_rating=90,
            trakt_vote_count=36405,
            letterboxd_score=92,
            letterboxd_vote_count=2859264,
        )
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=1,
        )
        movie.versions = [version]
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                _condition("rottentomatoes.tomato_meter", "greater_than", 90),
                _condition("rottentomatoes.tomato_vote_count", "greater_than", 100),
                _condition("rottentomatoes.popcorn_meter", "greater_than", 80),
                _condition("rottentomatoes.popcorn_vote_count", "greater_than", 50000),
                _condition("metacritic.metascore", "greater_than", 70),
                _condition("metacritic.vote_count", "greater_than", 20),
                _condition("metacritic.user_score", "greater_than", 80),
                _condition("metacritic.user_vote_count", "greater_than", 2000),
                _condition("trakt.rating", "greater_than", 85),
                _condition("trakt.vote_count", "greater_than", 30000),
                _condition("letterboxd.score", "greater_than", 90),
                _condition("letterboxd.vote_count", "greater_than", 2_000_000),
            ),
        )

        self.assertTrue(_evaluate_movie_version_rule(movie, version, rule, {}, []))

    def test_plex_bitrate_values_are_already_kbps(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            service=Service.PLEX,
            video_bitrate=8914,
            audio_bitrate=655,
            size=1,
        )
        movie.versions = [version]
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                _condition("video.bitrate_kbps", "equals", 8914),
                _condition("audio.bitrate_kbps", "equals", 655),
            ),
        )

        self.assertTrue(_evaluate_movie_version_rule(movie, version, rule, {}, []))

    def test_missing_language_and_country_fail_negative_list_matches(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=1,
        )
        movie.versions = [version]

        for field, value in [
            ("tmdb.original_language", ["eng"]),
            ("tmdb.origin_country", ["US"]),
        ]:
            with self.subTest(field=field):
                rule = _rule_with_root(
                    MediaType.MOVIE,
                    TARGET_MOVIE_VERSION,
                    _group("and", _condition(field, "not_contains_any", value)),
                )
                self.assertFalse(
                    _evaluate_movie_version_rule(movie, version, rule, {}, [])
                )

    def test_series_metadata_and_season_counts_are_inherited_by_all_scopes(
        self,
    ) -> None:
        series = Series(
            title="Series",
            tmdb_id=2,
            year=2024,
            original_language="ja",
            origin_country=["JP"],
            rottentomatoes_tomato_meter=88,
            rottentomatoes_tomato_vote_count=42,
            rottentomatoes_popcorn_meter=92,
            rottentomatoes_popcorn_vote_count=500,
            metacritic_metascore=79,
            metacritic_vote_count=24,
            metacritic_user_score=87,
            metacritic_user_vote_count=101,
            trakt_rating=86,
            trakt_vote_count=202,
            letterboxd_score=90,
            letterboxd_vote_count=303,
        )
        series.season_count = 4
        special = Season(series_id=1, season_number=0)
        season_one = Season(series_id=1, season_number=1, size=1)
        season_two = Season(series_id=1, season_number=2, size=1)
        series.seasons = [special, season_one, season_two]
        episode = Episode(season_id=1, episode_number=1)
        conditions = _group(
            "and",
            _condition("media.year", "equals", 2024),
            _condition("tmdb.original_language", "contains_any", ["jpn"]),
            _condition("tmdb.origin_country", "contains_any", ["jp"]),
            _condition("series.tmdb_season_count", "equals", 4),
            _condition("series.library_season_count", "equals", 2),
            _condition("rottentomatoes.tomato_meter", "greater_than", 80),
            _condition("rottentomatoes.tomato_vote_count", "greater_than", 40),
            _condition("rottentomatoes.popcorn_meter", "greater_than", 90),
            _condition("rottentomatoes.popcorn_vote_count", "greater_than", 400),
            _condition("metacritic.metascore", "greater_than", 75),
            _condition("metacritic.vote_count", "greater_than", 20),
            _condition("metacritic.user_score", "greater_than", 80),
            _condition("metacritic.user_vote_count", "greater_than", 100),
            _condition("trakt.rating", "greater_than", 80),
            _condition("trakt.vote_count", "greater_than", 200),
            _condition("letterboxd.score", "greater_than", 85),
            _condition("letterboxd.vote_count", "greater_than", 300),
        )

        series_rule = _rule_with_root(MediaType.SERIES, TARGET_SERIES, conditions)
        season_rule = _rule_with_root(MediaType.SERIES, TARGET_SEASON, conditions)
        episode_rule = _rule_with_root(MediaType.SERIES, TARGET_EPISODE, conditions)

        self.assertTrue(_evaluate_movie_rule(series, series_rule, {}, []))
        self.assertTrue(
            _evaluate_rule_for_season(series, season_one, season_rule, {}, [])
        )
        self.assertTrue(
            _evaluate_rule_for_episode(
                series, season_one, episode, episode_rule, {}, []
            )
        )

    def test_nested_and_or_movie_version_only_records_matching_or_branch(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            library_id="lib-1",
            size=10 * 1024**3,
        )
        movie.versions = [version]
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                _condition("media.size", "greater_than", 1024),
                _group(
                    "or",
                    _condition("library.id", "contains_any", ["lib-1"]),
                    _condition("imdb.rating", "greater_than", 9),
                ),
            ),
        )
        matched_criteria: dict = {}
        reasons: list[dict[str, object]] = []

        self.assertTrue(
            _evaluate_movie_version_rule(
                movie, version, rule, matched_criteria, reasons
            )
        )

        self.assertIn("media.size", matched_criteria)
        self.assertIn("library.id", matched_criteria)
        self.assertNotIn("imdb.rating", matched_criteria)
        self.assertEqual(len(reasons[0]["conditions"]), 2)  # type: ignore[reportArgumentType]

    def test_nested_and_or_series_scope_requires_all_and_children(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3, status="ended")
        passing_rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_SERIES,
            _group(
                "and",
                _condition("series.status", "equals", "ended"),
                _group(
                    "or",
                    _condition("media.size", "greater_than", 10),
                    _condition("arr.monitored", "is_true"),
                ),
            ),
        )
        failing_rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_SERIES,
            _group(
                "and",
                _condition("series.status", "equals", "ended"),
                _group(
                    "or",
                    _condition("media.size", "less_than", 10),
                    _condition("arr.monitored", "is_true"),
                ),
            ),
        )

        self.assertTrue(_evaluate_movie_rule(series, passing_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(series, failing_rule, {}, []))

    def test_nested_and_or_season_scope_matches_expected_branch(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        season = Season(
            series_id=1,
            season_number=1,
            size=4 * 1024**3,
            episode_count=4,
        )
        rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_SEASON,
            _group(
                "or",
                _group(
                    "and",
                    _condition("season.season_number", "equals", 1),
                    _condition("season.episode_count", "greater_than_or_equal", 4),
                ),
                _condition("season.season_number", "equals", 2),
            ),
        )
        matched_criteria: dict = {}
        reasons: list[dict[str, object]] = []

        self.assertTrue(
            _evaluate_rule_for_season(series, season, rule, matched_criteria, reasons)
        )

        self.assertEqual(matched_criteria["season.season_number"], 1)
        self.assertEqual(matched_criteria["season.episode_count"], 4)
        self.assertEqual(len(reasons[0]["conditions"]), 2)  # type: ignore[reportArgumentType]

    def test_nested_and_or_episode_scope_matches_expected_branch(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        episode = Episode(
            season_id=1,
            episode_number=3,
            size=1 * 1024**3,
            view_count=0,
        )
        rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_EPISODE,
            _group(
                "and",
                _condition("episode.number", "equals", 3),
                _group(
                    "or",
                    _condition("watch.never_watched", "is_true"),
                    _condition("watch.view_count", "greater_than", 10),
                ),
            ),
        )
        matched, criteria, rule_reasons = evaluate_advanced_rule(
            rule,
            target_scope=TARGET_EPISODE,
            series=series,
            season=season,
            episode=episode,
        )

        self.assertTrue(matched)
        self.assertEqual(criteria["episode.number"], 3)
        self.assertTrue(criteria["watch.never_watched"])
        self.assertNotIn("watch.view_count", criteria)
        self.assertEqual(len(rule_reasons), 2)

    def test_disabled_condition_is_ignored_during_evaluation(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=10 * 1024**3,
        )
        disabled_condition = _condition("media.size", "less_than", 1024)
        disabled_condition["enabled"] = False
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                disabled_condition,
                _condition("media.size", "greater_than", 1024),
            ),
        )

        matched, criteria, rule_reasons = evaluate_advanced_rule(
            rule,
            target_scope=TARGET_MOVIE_VERSION,
            movie=movie,
            version=version,
        )

        self.assertTrue(matched)
        self.assertEqual(criteria["media.size"], 10 * 1024**3)
        self.assertEqual(len(rule_reasons), 1)

    def test_disabled_group_is_ignored_during_evaluation(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=10 * 1024**3,
        )
        disabled_group = _group(
            "and",
            _condition("media.size", "less_than", 1024),
        )
        disabled_group["enabled"] = False
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group(
                "and",
                disabled_group,
                _condition("media.size", "greater_than", 1024),
            ),
        )

        matched, criteria, rule_reasons = evaluate_advanced_rule(
            rule,
            target_scope=TARGET_MOVIE_VERSION,
            movie=movie,
            version=version,
        )

        self.assertTrue(matched)
        self.assertEqual(criteria["media.size"], 10 * 1024**3)
        self.assertEqual(len(rule_reasons), 1)

    def test_malformed_runtime_group_fails_closed(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(
            service_media_id="media-1",
            service_item_id="item-1",
            size=10 * 1024**3,
        )
        rule = _rule_with_root(
            MediaType.MOVIE,
            TARGET_MOVIE_VERSION,
            _group("xor", _condition("media.size", "greater_than", 1024)),
        )

        matched, criteria, rule_reasons = evaluate_advanced_rule(
            rule,
            target_scope=TARGET_MOVIE_VERSION,
            movie=movie,
            version=version,
        )

        self.assertFalse(matched)
        self.assertEqual(criteria, {})
        self.assertEqual(rule_reasons, [])

    def test_evaluate_movie_rule_library_filter_passes_and_fails(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                library_id="lib-1",
                path="/media/movies/test.mkv",
            )
        ]
        pass_rule = _make_rule(MediaType.MOVIE, library_ids=["lib-1"])
        fail_rule = _make_rule(MediaType.MOVIE, library_ids=["lib-2"])

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_library_filter_matches_any_selected_library(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                library_id="lib-2",
                path="/media/movies/test.mkv",
            )
        ]
        pass_rule = _make_rule(MediaType.MOVIE, library_ids=["lib-1", "lib-2"])
        fail_rule = _make_rule(MediaType.MOVIE, library_ids=["lib-1", "lib-3"])

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_path_regex_passes_and_fails(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                path="/media/movies/Example.Movie.2024.mkv",
            )
        ]
        pass_rule = _make_rule(MediaType.MOVIE, paths=[r"example\.movie\.2024"])
        fail_rule = _make_rule(MediaType.MOVIE, paths=[r"nomatch"])

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_path_folder_literal_and_filename_regex_passes(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                path="/media/movies/action/Example.Movie.2024.mkv",
                file_name=None,
            )
        ]
        rule = _make_multi_condition_rule(
            name="path-folder-and-filename-regex",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            conditions=[
                {
                    "type": "condition",
                    "field": "media.path",
                    "operator": "equals",
                    "value": "/media/movies/action",
                },
                {
                    "type": "condition",
                    "field": "media.file_name",
                    "operator": "matches_any_regex",
                    "value": [r"example\.movie\.2024\.mkv$"],
                },
            ],
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_path_and_filename_regex_and_condition_uses_path_basename_fallback(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                path="/media/movies/action/Example.Movie.2024.mkv",
                file_name=None,
            )
        ]
        rule = _make_multi_condition_rule(
            name="path-and-filename-and",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            conditions=[
                {
                    "type": "condition",
                    "field": "media.path",
                    "operator": "matches_any_regex",
                    "value": [r"^/media/movies/action"],
                },
                {
                    "type": "condition",
                    "field": "media.file_name",
                    "operator": "matches_any_regex",
                    "value": [r"example\.movie\.2024\.mkv$"],
                },
            ],
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_series_rule_filename_regex_uses_series_path_basename(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.last_viewed_at = datetime.now(UTC) - timedelta(days=3)
        series.service_refs = [
            _make_series_ref(service_id="sr-1", path="/media/shows/Example.Series")
        ]
        rule = _make_single_condition_rule(
            name="series-filename-regex",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="media.file_name",
            operator="matches_any_regex",
            value=[r"example\.series$"],
        )

        self.assertTrue(_evaluate_movie_rule(series, rule, {}, []))

    def test_evaluate_movie_rule_tmdb_ranges_passes_and_fails(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.popularity = 50.0
        movie.vote_average = 7.5
        movie.vote_count = 1000
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        pass_rule = _make_rule(
            MediaType.MOVIE,
            min_popularity=10.0,
            max_popularity=100.0,
            min_vote_average=7.0,
            min_vote_count=100,
        )
        fail_rule = _make_rule(MediaType.MOVIE, max_vote_average=6.0)

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_watch_behavior_default_vs_include_never_watched(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        default_rule = _make_rule(MediaType.MOVIE, min_size=1)
        include_never_rule = _make_rule(
            MediaType.MOVIE,
            min_size=1,
            include_never_watched=True,
        )

        self.assertTrue(_evaluate_movie_rule(movie, default_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, include_never_rule, {}, []))

    def test_evaluate_movie_rule_watch_never_watched_is_true_for_unwatched_movie(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.view_count = 0
        movie.last_viewed_at = None
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = _make_single_condition_rule(
            name="movie-never-watched-true",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="watch.never_watched",
            operator="is_true",
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_watch_never_watched_is_false_for_watched_movie(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.view_count = 3
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=3)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = _make_single_condition_rule(
            name="movie-never-watched-false",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="watch.never_watched",
            operator="is_false",
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_watch_count_without_timestamp_is_watched(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.view_count = 3
        movie.last_viewed_at = None
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = _make_single_condition_rule(
            name="movie-watch-count-without-timestamp",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="watch.never_watched",
            operator="is_false",
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_watch_never_watched_treats_readded_copy_as_unwatched(
        self,
    ) -> None:
        now = datetime.now(UTC)
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.view_count = 3
        movie.last_viewed_at = now - timedelta(days=90)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                added_at=now - timedelta(days=1),
            )
        ]
        rule = _make_single_condition_rule(
            name="movie-never-watched-stale-watch-data",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="watch.never_watched",
            operator="is_true",
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_series_rule_watch_never_watched_is_true_for_unwatched_series(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.view_count = 0
        series.last_viewed_at = None
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        rule = _make_single_condition_rule(
            name="series-never-watched-true",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="watch.never_watched",
            operator="is_true",
        )

        self.assertTrue(_evaluate_movie_rule(series, rule, {}, []))

    def test_evaluate_series_rule_watch_timestamp_overrides_zero_view_count(
        self,
    ) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.view_count = 0
        series.last_viewed_at = now - timedelta(days=19)
        series.added_at = now - timedelta(days=158)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        rule = _make_single_condition_rule(
            name="series-valid-watch-timestamp",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="watch.never_watched",
            operator="is_false",
        )

        self.assertTrue(_evaluate_movie_rule(series, rule, {}, []))

    def test_evaluate_rule_for_season_watch_never_watched_is_false_for_watched_season(
        self,
    ) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.view_count = 2
        season.last_viewed_at = now - timedelta(days=2)
        season.added_at = now - timedelta(days=30)
        rule = _make_single_condition_rule(
            name="season-never-watched-false",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="watch.never_watched",
            operator="is_false",
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, rule, {}, []))

    def test_evaluate_rule_for_season_watch_never_watched_treats_readded_as_unwatched(
        self,
    ) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.view_count = 2
        season.last_viewed_at = now - timedelta(days=90)
        season.added_at = now - timedelta(days=5)
        rule = _make_single_condition_rule(
            name="season-never-watched-stale-watch-data",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="watch.never_watched",
            operator="is_true",
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, rule, {}, []))

    def test_watch_history_explains_readded_season_with_recorded_watches(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=1024)
        season = Season(series_id=1, season_number=1, size=1024)
        season.added_at = now - timedelta(days=5)
        season.last_viewed_at = now - timedelta(days=90)
        season.view_count = 24
        rule = _rule_with_root(
            MediaType.SERIES,
            TARGET_SEASON,
            _group(
                "or",
                _condition("watch.never_watched", "is_true"),
                _condition("watch.days_since_last_watched", "greater_than", 365),
                _condition("watch.last_viewed_at", "not_exists"),
            ),
        )
        current_copy = explain_advanced_rule(
            rule, target_scope=TARGET_SEASON, series=series, season=season
        )
        self.assertEqual(current_copy["state"], "pass")
        self.assertTrue(current_copy["children"][0]["actual"])
        self.assertIsNone(current_copy["children"][1]["actual"])

        rule.definition = {**(rule.definition or {}), "watch_history": "any_copy"}
        any_copy = explain_advanced_rule(
            rule, target_scope=TARGET_SEASON, series=series, season=season
        )
        self.assertEqual(any_copy["state"], "fail")
        self.assertFalse(any_copy["children"][0]["actual"])
        self.assertEqual(any_copy["children"][1]["actual"], 90)
        self.assertEqual(
            any_copy["children"][2]["actual"], season.last_viewed_at.isoformat()
        )

    def test_season_path_discriminates_a_merged_hd_and_uhd_library(self) -> None:
        """One series, two Arr roots, and a rule that must hit only the UHD copy.

        Series-level paths cannot tell two seasons apart when both Sonarr
        instances claim the show, so `Path is not <hd root>` matched nothing at
        all. The season's own folder is what the rule is really asking about.
        """
        series = Series(title="Avatar", tmdb_id=3, size=76 * 1024**3)
        series.service_refs = [
            _make_series_ref(service_id="hd", path="/data/media/tv-hd/Avatar"),
            _make_series_ref(service_id="uhd", path="/data/media/tv-uhd/Avatar"),
        ]
        hd_season = Season(series_id=1, season_number=1, size=20 * 1024**3)
        hd_season.path = "/data/media/tv-hd/Avatar/Season 01"
        uhd_season = Season(series_id=1, season_number=2, size=55 * 1024**3)
        uhd_season.path = "/data/media/tv-uhd/Avatar/Season 02"

        rule = _make_single_condition_rule(
            name="not-hd",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="media.path",
            operator="not_equals",
            value="/data/media/tv-hd",
        )

        self.assertTrue(_evaluate_rule_for_season(series, uhd_season, rule, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, hd_season, rule, {}, []))

    def test_path_negation_does_not_depend_on_ref_order(self) -> None:
        """`is not` used to test whichever path came back first.

        When a provider reports no season folder the series roots are still the
        fallback, and a season under two Arr roots must not match a negation
        just because the non-matching root sorted first.
        """
        rule = _make_single_condition_rule(
            name="not-hd",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="media.path",
            operator="not_equals",
            value="/data/media/tv-hd",
        )

        for refs in (
            ["/data/media/tv-hd/Avatar", "/data/media/tv-uhd/Avatar"],
            ["/data/media/tv-uhd/Avatar", "/data/media/tv-hd/Avatar"],
        ):
            series = Series(title="Avatar", tmdb_id=3, size=76 * 1024**3)
            series.service_refs = [
                _make_series_ref(service_id=str(index), path=path)
                for index, path in enumerate(refs)
            ]
            season = Season(series_id=1, season_number=1, size=20 * 1024**3)
            season.path = None
            self.assertFalse(_evaluate_rule_for_season(series, season, rule, {}, []))

    def test_evaluate_movie_rule_temporal_criteria_passes_and_fails(self) -> None:
        now = datetime.now(UTC)
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.added_at = now - timedelta(days=40)
        movie.last_viewed_at = now - timedelta(days=10)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        pass_rule = _make_rule(
            MediaType.MOVIE,
            min_days_since_added=30,
            max_days_since_added=60,
            min_days_since_last_watched=5,
            max_days_since_last_watched=20,
        )
        fail_rule = _make_rule(MediaType.MOVIE, min_days_since_last_watched=20)

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_days_since_release_passes_and_fails(self) -> None:
        now = datetime.now(UTC)
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_release_date = now - timedelta(days=120)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        pass_rule = _make_rule(
            MediaType.MOVIE,
            min_days_since_release=90,
            max_days_since_release=150,
        )
        fail_rule = _make_rule(MediaType.MOVIE, min_days_since_release=200)

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_tmdb_in_collection_true_false(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_collection_checked = True
        movie.tmdb_collection_id = 10
        movie.tmdb_collection_name = "Die Hard Collection"
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]

        in_collection_rule = _make_single_condition_rule(
            name="movie-in-collection",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.in_collection",
            operator="is_true",
        )
        not_in_collection_rule = _make_single_condition_rule(
            name="movie-not-in-collection",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.in_collection",
            operator="is_false",
        )

        self.assertTrue(_evaluate_movie_rule(movie, in_collection_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, not_in_collection_rule, {}, []))

    def test_evaluate_movie_rule_tmdb_in_collection_unknown_does_not_match_false(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_collection_checked = False
        movie.tmdb_collection_id = None
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = _make_single_condition_rule(
            name="movie-not-in-collection",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.in_collection",
            operator="is_false",
        )

        self.assertFalse(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_tmdb_collection_name_matches(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_collection_checked = True
        movie.tmdb_collection_id = 10
        movie.tmdb_collection_name = "Star Wars Collection"
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        match_rule = _make_single_condition_rule(
            name="movie-collection-name-match",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.collection_name",
            operator="contains_any",
            value=["star wars collection"],
        )
        miss_rule = _make_single_condition_rule(
            name="movie-collection-name-miss",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.collection_name",
            operator="equals",
            value="Die Hard Collection",
        )

        self.assertTrue(_evaluate_movie_rule(movie, match_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, miss_rule, {}, []))

    def test_evaluate_movie_rule_tmdb_collection_name_contains_all_and_negation(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_collection_checked = True
        movie.tmdb_collection_id = 10
        movie.tmdb_collection_name = "Star Wars Collection"
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]

        contains_all_rule = _make_single_condition_rule(
            name="movie-collection-contains-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.collection_name",
            operator="contains_all",
            value=["star wars collection"],
        )
        missing_one_rule = _make_single_condition_rule(
            name="movie-collection-missing-one",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.collection_name",
            operator="contains_all",
            value=["star wars collection", "die hard"],
        )
        not_contains_all_rule = _make_single_condition_rule(
            name="movie-collection-not-contains-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.collection_name",
            operator="not_contains_all",
            value=["star wars collection", "die hard"],
        )

        self.assertTrue(_evaluate_movie_rule(movie, contains_all_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, missing_one_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, not_contains_all_rule, {}, []))

    def test_evaluate_movie_rule_tmdb_genres_matches_tmdb_objects(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        cast(Any, movie).genres = [
            {"id": 28, "name": "Action"},
            {"id": 878, "name": "Science Fiction"},
        ]
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]

        match_rule = _make_single_condition_rule(
            name="movie-genre-match",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.genres",
            operator="contains_any",
            value=["science fiction"],
        )
        miss_rule = _make_single_condition_rule(
            name="movie-genre-miss",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.genres",
            operator="contains_all",
            value=["Action", "Comedy"],
        )
        not_all_rule = _make_single_condition_rule(
            name="movie-genre-not-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.genres",
            operator="not_contains_all",
            value=["Action", "Comedy"],
        )

        self.assertTrue(_evaluate_movie_rule(movie, match_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, miss_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, not_all_rule, {}, []))

    def test_evaluate_series_season_episode_rules_use_series_tmdb_genres(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.genres = ["Drama", "Mystery"]
        season = Season(
            series_id=1,
            season_number=1,
            episode_count=1,
            size=5 * 1024**3,
            view_count=0,
        )
        episode = Episode(
            season_id=1,
            episode_number=1,
            size=1024,
            view_count=0,
        )
        series.seasons = [season]
        season.episodes = [episode]

        series_rule = _make_single_condition_rule(
            name="series-genre",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="tmdb.genres",
            operator="contains_all",
            value=["Drama", "Mystery"],
        )
        season_rule = _make_single_condition_rule(
            name="season-genre",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="tmdb.genres",
            operator="contains_any",
            value=["drama"],
        )
        episode_rule = _make_single_condition_rule(
            name="episode-genre",
            media_type=MediaType.SERIES,
            target_scope="episode",
            field="tmdb.genres",
            operator="not_contains_any",
            value=["Comedy"],
        )

        self.assertTrue(_evaluate_movie_rule(series, series_rule, {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season, season_rule, {}, []))
        self.assertTrue(
            _evaluate_rule_for_episode(
                series,
                season,
                episode,
                episode_rule,
                {},
                [],
            )
        )

    def test_evaluate_movie_rule_tmdb_genres_exists_and_missing(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.genres = []
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]

        exists_rule = _make_single_condition_rule(
            name="movie-genre-exists",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.genres",
            operator="exists",
        )
        missing_rule = _make_single_condition_rule(
            name="movie-genre-missing",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="tmdb.genres",
            operator="not_exists",
        )

        self.assertFalse(_evaluate_movie_rule(movie, exists_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, missing_rule, {}, []))

    def test_provider_genres_are_source_isolated_and_fail_closed(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(service_media_id="m1", service_item_id="i1")
        version.media_server_genres = ["Animation", "Anime"]
        movie.versions = [version]

        plex_rule = _make_single_condition_rule(
            name="plex-genre",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="plex.genres",
            operator="contains_any",
            value=["anime"],
        )
        wrong_provider_negative = _make_single_condition_rule(
            name="jellyfin-genre-negative",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="jellyfin.genres",
            operator="not_contains_any",
            value=["Drama"],
        )

        self.assertTrue(_evaluate_movie_rule(movie, plex_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, wrong_provider_negative, {}, []))

    def test_series_scopes_inherit_provider_genres_from_matching_ref(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        ref = _make_series_ref(service_id="series-1")
        ref.media_server_genres = ["Drama", "Mystery"]
        series.service_refs = [ref]
        season = Season(
            series_id=1,
            season_number=1,
            episode_count=1,
            size=5 * 1024**3,
            view_count=0,
        )
        episode = Episode(
            season_id=1,
            episode_number=1,
            size=1024,
            view_count=0,
        )
        series.seasons = [season]
        season.episodes = [episode]

        for scope, evaluator in (
            ("series", lambda rule: _evaluate_movie_rule(series, rule, {}, [])),
            (
                "season",
                lambda rule: _evaluate_rule_for_season(series, season, rule, {}, []),
            ),
            (
                "episode",
                lambda rule: _evaluate_rule_for_episode(
                    series, season, episode, rule, {}, []
                ),
            ),
        ):
            rule = _make_single_condition_rule(
                name=f"plex-genre-{scope}",
                media_type=MediaType.SERIES,
                target_scope=scope,
                field="plex.genres",
                operator="contains_all",
                value=["Drama", "Mystery"],
            )
            with self.subTest(scope=scope):
                self.assertTrue(evaluator(rule))

    def test_evaluate_movie_rule_media_server_collections_matches_version(
        self,
    ) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        version = _make_movie_version(service_media_id="m1", service_item_id="i1")
        version.media_server_collection_names = ["Leaving Soon", "Holiday"]
        movie.versions = [version]

        match_rule = _make_single_condition_rule(
            name="movie-media-server-collection-match",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media_server.collections",
            operator="contains_any",
            value=["leaving soon"],
        )
        miss_rule = _make_single_condition_rule(
            name="movie-media-server-collection-miss",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media_server.collections",
            operator="contains_all",
            value=["Leaving Soon", "Kids"],
        )
        not_all_rule = _make_single_condition_rule(
            name="movie-media-server-collection-not-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media_server.collections",
            operator="not_contains_all",
            value=["Leaving Soon", "Kids"],
        )

        self.assertTrue(_evaluate_movie_rule(movie, match_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, miss_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, not_all_rule, {}, []))

    def test_evaluate_series_scopes_use_service_ref_media_server_collections(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        ref = _make_series_ref(service_id="series-1")
        ref.media_server_collection_names = ["Leaving Soon", "Favorites"]
        series.service_refs = [ref]
        season = Season(
            series_id=1,
            season_number=1,
            episode_count=1,
            size=5 * 1024**3,
            view_count=0,
        )
        episode = Episode(
            season_id=1,
            episode_number=1,
            size=1024,
            view_count=0,
        )
        series.seasons = [season]
        season.episodes = [episode]

        series_rule = _make_single_condition_rule(
            name="series-media-server-collection",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="media_server.collections",
            operator="contains_all",
            value=["Leaving Soon", "Favorites"],
        )
        season_rule = _make_single_condition_rule(
            name="season-media-server-collection",
            media_type=MediaType.SERIES,
            target_scope="season",
            field="media_server.collections",
            operator="contains_any",
            value=["leaving soon"],
        )
        episode_rule = _make_single_condition_rule(
            name="episode-media-server-collection",
            media_type=MediaType.SERIES,
            target_scope="episode",
            field="media_server.collections",
            operator="not_contains_any",
            value=["Kids"],
        )

        self.assertTrue(_evaluate_movie_rule(series, series_rule, {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season, season_rule, {}, []))
        self.assertTrue(
            _evaluate_rule_for_episode(
                series,
                season,
                episode,
                episode_rule,
                {},
                [],
            )
        )

    def test_evaluate_movie_rule_media_server_collections_missing(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = _make_single_condition_rule(
            name="movie-media-server-collection-missing",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media_server.collections",
            operator="not_exists",
        )

        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_media_path_contains_all_and_negation(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                path="/media/movies/star-wars-collection/movie.mkv",
            )
        ]

        contains_all_rule = _make_single_condition_rule(
            name="movie-path-contains-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media.path",
            operator="contains_all",
            value=["/media/movies", "/media/movies/star-wars-collection"],
        )
        not_contains_all_rule = _make_single_condition_rule(
            name="movie-path-not-contains-all",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media.path",
            operator="not_contains_all",
            value=["/media/movies", "/media/movies/does-not-exist"],
        )

        self.assertTrue(_evaluate_movie_rule(movie, contains_all_rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(movie, not_contains_all_rule, {}, []))

    def test_evaluate_movie_rule_release_date_operator_passes_and_fails(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.tmdb_release_date = datetime(2024, 1, 15)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        pass_rule = ReclaimRule(
            name="rule",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope="movie_version",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "tmdb.release_date",
                            "operator": "before",
                            "value": "2024-02-01",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        fail_rule = ReclaimRule(
            name="rule",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope="movie_version",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "tmdb.release_date",
                            "operator": "after",
                            "value": "2024-02-01",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_size_criteria_passes_and_fails(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        pass_rule = _make_rule(
            MediaType.MOVIE,
            min_size=5 * 1024**3,
            max_size=20 * 1024**3,
        )
        fail_rule = _make_rule(MediaType.MOVIE, max_size=1 * 1024**3)

        self.assertTrue(_evaluate_movie_rule(movie, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(movie, fail_rule, {}, []))

    def test_evaluate_movie_rule_series_status_passes_and_fails(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.status = "Returning Series"
        series.last_viewed_at = datetime.now(UTC) - timedelta(days=1)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        pass_rule = _make_rule(
            MediaType.SERIES,
            series_status=["Returning Series"],
        )
        fail_rule = _make_rule(MediaType.SERIES, series_status=["Ended"])

        self.assertTrue(_evaluate_movie_rule(series, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(series, fail_rule, {}, []))

    def test_sonarr_series_status_is_inherited_by_all_tv_targets(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.id = 42
        season = Season(series_id=42, season_number=1, size=4 * 1024**3)
        episode = Episode(season_id=1, episode_number=1, size=1024)
        SonarrRuleDataResolver({42: {"sonarr.series_status": "ended"}}).activate()

        rules = [
            _make_single_condition_rule(
                name=f"ended-{scope}",
                media_type=MediaType.SERIES,
                target_scope=scope,
                field="sonarr.series_status",
                operator="equals",
                value="ended",
            )
            for scope in (TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE)
        ]

        self.assertTrue(_evaluate_movie_rule(series, rules[0], {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season, rules[1], {}, []))
        self.assertTrue(
            _evaluate_rule_for_episode(series, season, episode, rules[2], {}, [])
        )

    def test_sonarr_season_air_states_summarize_each_season(self) -> None:
        now = datetime(2026, 6, 1, tzinfo=UTC)
        episodes = [
            # season 1: finale aired 100 days ago
            {"seasonNumber": 1, "airDateUtc": "2026-02-01T00:00:00Z"},
            {
                "seasonNumber": 1,
                "airDateUtc": "2026-02-21T00:00:00Z",
                "finaleType": "season",
            },
            # season 2: finale announced, last episode still to air
            {"seasonNumber": 2, "airDateUtc": "2026-05-25T00:00:00Z"},
            {
                "seasonNumber": 2,
                "airDateUtc": "2026-07-01T00:00:00Z",
                "finaleType": "season",
            },
            # season 3: an announced episode with no air date yet
            {"seasonNumber": 3, "airDateUtc": None},
        ]

        states = _sonarr_season_air_states([(episodes, {})], now)

        self.assertTrue(states[1].has_finale)
        self.assertFalse(states[1].has_unaired_episodes)
        self.assertTrue(states[1].finished_airing)
        self.assertEqual(states[1].finale_aired_at, datetime(2026, 2, 21, tzinfo=UTC))
        self.assertTrue(states[2].has_finale)
        self.assertTrue(states[2].has_unaired_episodes)
        self.assertFalse(states[2].finished_airing)
        self.assertIsNone(states[2].finale_aired_at)
        self.assertEqual(states[2].last_aired_at, datetime(2026, 5, 25, tzinfo=UTC))
        self.assertFalse(states[3].has_finale)
        self.assertTrue(states[3].has_unaired_episodes)
        self.assertIsNone(states[3].last_aired_at)

    def test_sonarr_season_fields_describe_the_target_season(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.id = 42
        season_1 = Season(series_id=42, season_number=1, size=1024)
        season_2 = Season(series_id=42, season_number=2, size=1024)
        series.seasons = [season_1, season_2]
        episode = Episode(season_id=1, episode_number=1, size=1024)
        SonarrRuleDataResolver(
            {42: {}},
            {
                (42, 1): SonarrSeasonAirState(
                    has_finale=True,
                    has_unaired_episodes=False,
                    finale_aired_at=now - timedelta(days=120),
                    last_aired_at=now - timedelta(days=120),
                ),
                (42, 2): SonarrSeasonAirState(
                    has_finale=False,
                    has_unaired_episodes=True,
                    finale_aired_at=None,
                    last_aired_at=now - timedelta(days=3),
                ),
            },
        ).activate()

        def rule(scope: str, field: str, operator: str, value: object = None):
            return _make_single_condition_rule(
                name=f"{field}-{scope}",
                media_type=MediaType.SERIES,
                target_scope=scope,
                field=field,
                operator=operator,
                value=value,
            )

        finished = rule(TARGET_SEASON, "sonarr.season_finished_airing", "is_true")
        grace = rule(
            TARGET_SEASON, "sonarr.days_since_season_finale", "greater_than", 90
        )
        oldest = rule(TARGET_SEASON, "season.is_oldest_season", "is_true")
        recent = rule(
            TARGET_SEASON, "sonarr.days_since_season_last_aired", "less_than", 7
        )
        self.assertTrue(_evaluate_rule_for_season(series, season_1, finished, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season_2, finished, {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season_1, grace, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season_2, grace, {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season_1, oldest, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season_2, oldest, {}, []))
        self.assertTrue(_evaluate_rule_for_season(series, season_2, recent, {}, []))

        airing = rule(TARGET_EPISODE, "sonarr.season_has_unaired_episodes", "is_true")
        self.assertTrue(
            _evaluate_rule_for_episode(series, season_2, episode, airing, {}, [])
        )
        self.assertFalse(
            _evaluate_rule_for_episode(series, season_1, episode, airing, {}, [])
        )

    def test_days_since_watched_this_or_earlier_carries_forward(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.id = 42
        watched = {1: 200, 2: 180, 4: 15, 6: 5}
        seasons = [
            Season(
                series_id=42,
                season_number=number,
                size=1024,
                last_viewed_at=(
                    now - timedelta(days=watched[number]) if number in watched else None
                ),
            )
            for number in range(0, 9)
        ]
        # A recent special watch is ignored.
        seasons[0].last_viewed_at = now - timedelta(days=1)
        series.seasons = seasons
        field = "season.days_since_watched_this_or_earlier"
        protect = _make_single_condition_rule(
            name="recent",
            media_type=MediaType.SERIES,
            target_scope=TARGET_SEASON,
            field=field,
            operator="less_than",
            value=90,
        )
        unwatched = _make_single_condition_rule(
            name="none",
            media_type=MediaType.SERIES,
            target_scope=TARGET_SEASON,
            field=field,
            operator="not_exists",
        )
        protected = [
            s.season_number
            for s in seasons
            if _evaluate_rule_for_season(series, s, protect, {}, [])
        ]
        self.assertEqual(protected, [4, 5, 6, 7, 8])
        self.assertTrue(
            _evaluate_rule_for_season(series, seasons[0], unwatched, {}, [])
        )
        self.assertFalse(
            _evaluate_rule_for_season(series, seasons[3], unwatched, {}, [])
        )

        # A watch from before the season's current copy was added does not count.
        seasons[1].added_at = now
        seasons[2].added_at = now
        self.assertTrue(
            _evaluate_rule_for_season(series, seasons[2], unwatched, {}, [])
        )
        unwatched.definition = {
            **(unwatched.definition or {}),
            "watch_history": "any_copy",
        }
        self.assertFalse(
            _evaluate_rule_for_season(series, seasons[2], unwatched, {}, [])
        )

        episode = Episode(season_id=1, episode_number=1, size=1024)
        episode_rule = _make_single_condition_rule(
            name="recent-ep",
            media_type=MediaType.SERIES,
            target_scope=TARGET_EPISODE,
            field=field,
            operator="less_than",
            value=90,
        )
        self.assertTrue(
            _evaluate_rule_for_episode(
                series, seasons[5], episode, episode_rule, {}, []
            )
        )
        self.assertFalse(
            _evaluate_rule_for_episode(
                series, seasons[3], episode, episode_rule, {}, []
            )
        )

    def test_sonarr_series_status_requires_consistent_refs(self) -> None:
        ended_states = [
            _SonarrRefRuleState(1, 101, series_status="ended"),
            _SonarrRefRuleState(2, 202, series_status="ENDED"),
        ]
        conflicting_states = [
            _SonarrRefRuleState(1, 101, series_status="ended"),
            _SonarrRefRuleState(2, 202, series_status="continuing"),
        ]
        missing_state = [_SonarrRefRuleState(1, 101)]

        self.assertEqual(_aggregate_sonarr_status(ended_states), "ended")
        self.assertIs(
            _aggregate_sonarr_status(conflicting_states), RULE_VALUE_UNAVAILABLE
        )
        self.assertIs(_aggregate_sonarr_status(missing_state), RULE_VALUE_UNAVAILABLE)

    def test_evaluate_series_rule_arr_tags_legacy_not_equals_is_list_aware(
        self,
    ) -> None:
        rule = _make_single_condition_rule(
            name="not-garbage",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="arr.tags",
            operator="not_equals",
            value="garbage",
        )

        untagged = Series(title="Untagged Series", tmdb_id=201, size=20 * 1024**3)
        untagged.arr_tags = []
        other_tag = Series(title="Other Tag Series", tmdb_id=202, size=20 * 1024**3)
        other_tag.arr_tags = ["rec-low-rated-barely-watched-ser"]
        missing_size = Series(title="Missing Size Series", tmdb_id=204)
        missing_size.arr_tags = []
        garbage = Series(title="Garbage Series", tmdb_id=203, size=20 * 1024**3)
        garbage.arr_tags = ["garbage"]

        self.assertTrue(_evaluate_movie_rule(untagged, rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(other_tag, rule, {}, []))
        self.assertTrue(_evaluate_movie_rule(missing_size, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(garbage, rule, {}, []))

    def test_evaluate_series_rule_arr_tags_legacy_equals_is_list_aware(self) -> None:
        rule = _make_single_condition_rule(
            name="is-garbage",
            media_type=MediaType.SERIES,
            target_scope="series",
            field="arr.tags",
            operator="equals",
            value="garbage",
        )

        tagged = Series(title="Tagged Series", tmdb_id=204, size=20 * 1024**3)
        tagged.arr_tags = ["keep", "garbage"]
        untagged = Series(title="Untagged Series", tmdb_id=205, size=20 * 1024**3)
        untagged.arr_tags = []
        other_tag = Series(title="Other Tag Series", tmdb_id=206, size=20 * 1024**3)
        other_tag.arr_tags = ["keep"]

        self.assertTrue(_evaluate_movie_rule(tagged, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(untagged, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(other_tag, rule, {}, []))

    def test_evaluate_rule_matches_stale_but_not_active_tags(self) -> None:
        rule = _make_multi_condition_rule(
            name="stale-not-active",
            media_type=MediaType.SERIES,
            target_scope="series",
            conditions=[
                {
                    "type": "condition",
                    "field": "arr.tags",
                    "operator": "matches_any_regex",
                    "value": ["tag-.*-stale$"],
                },
                {
                    "type": "condition",
                    "field": "arr.tags",
                    "operator": "not_matches_any_regex",
                    "value": ["^tag-.*(?<!-stale)$"],
                },
            ],
        )

        stale_only = Series(title="Stale Only", tmdb_id=901, size=20 * 1024**3)
        stale_only.arr_tags = ["tag-1-stale"]
        mixed = Series(title="Mixed", tmdb_id=902, size=20 * 1024**3)
        mixed.arr_tags = ["tag-1-stale", "tag-2"]
        active_only = Series(title="Active Only", tmdb_id=903, size=20 * 1024**3)
        active_only.arr_tags = ["tag-2"]
        untagged = Series(title="Untagged", tmdb_id=904, size=20 * 1024**3)
        untagged.arr_tags = []

        self.assertTrue(_evaluate_movie_rule(stale_only, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(mixed, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(active_only, rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(untagged, rule, {}, []))

    def test_evaluate_series_rule_days_since_air_dates_passes_and_fails(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.status = "Returning Series"
        series.tmdb_first_air_date = now - timedelta(days=365)
        series.tmdb_last_air_date = now - timedelta(days=30)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        pass_rule = _make_rule(
            MediaType.SERIES,
            min_days_since_first_air_date=300,
            max_days_since_last_air_date=60,
        )
        fail_rule = _make_rule(MediaType.SERIES, min_days_since_last_air_date=90)

        self.assertTrue(_evaluate_movie_rule(series, pass_rule, {}, []))
        self.assertFalse(_evaluate_movie_rule(series, fail_rule, {}, []))

    def test_evaluate_rule_for_season_applies_season_specific_fields(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.status = "Returning Series"
        series.service_refs = [
            _make_series_ref(
                service_id="sr-1", library_id="lib-1", path="/media/series"
            )
        ]
        series.popularity = 20.0
        series.vote_average = 8.0
        series.vote_count = 200

        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.view_count = 3
        season.added_at = now - timedelta(days=25)
        season.last_viewed_at = now - timedelta(days=7)

        pass_rule = _make_rule(
            MediaType.SERIES,
            target_scope="season",
            library_ids=["lib-1"],
            paths=[r"/media/series"],
            series_status=["Returning Series"],
            min_popularity=10.0,
            min_vote_average=7.0,
            min_vote_count=100,
            min_view_count=1,
            min_days_since_added=10,
            min_days_since_last_watched=5,
            min_size=1 * 1024**3,
        )
        fail_rule = _make_rule(
            MediaType.SERIES,
            target_scope="season",
            min_days_since_last_watched=20,
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, pass_rule, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season, fail_rule, {}, []))

    def test_evaluate_rule_for_season_days_since_air_date_passes_and_fails(
        self,
    ) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.air_date = now - timedelta(days=45)

        pass_rule = _make_rule(
            MediaType.SERIES,
            target_scope="season",
            min_days_since_season_air_date=30,
            max_days_since_season_air_date=60,
        )
        fail_rule = _make_rule(
            MediaType.SERIES,
            target_scope="season",
            min_days_since_season_air_date=90,
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, pass_rule, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season, fail_rule, {}, []))

    def test_evaluate_rule_for_season_air_date_operator_passes_and_fails(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.air_date = datetime(2024, 3, 1)

        pass_rule = ReclaimRule(
            name="rule",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.air_date",
                            "operator": "on_or_before",
                            "value": "2024-03-01",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        fail_rule = ReclaimRule(
            name="rule",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.air_date",
                            "operator": "after",
                            "value": "2024-04-01",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, pass_rule, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season, fail_rule, {}, []))

    def test_evaluate_rule_for_season_fully_watched_matches_all_watched(self) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1, 2]
        season.added_at = now - timedelta(days=10)
        season.episodes = [
            Episode(season_id=1, episode_number=1, view_count=1),
            Episode(
                season_id=1,
                episode_number=2,
                view_count=0,
                last_viewed_at=now - timedelta(days=1),
            ),
        ]
        rule = ReclaimRule(
            name="season-fully-watched",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "is_true",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, rule, {}, []))

    def test_evaluate_rule_for_season_watched_percent_matches_partial(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1, 2]
        season.episodes = [
            Episode(season_id=1, episode_number=1, view_count=1),
            Episode(season_id=1, episode_number=2, view_count=0),
        ]
        pass_rule = ReclaimRule(
            name="season-watched-pct-pass",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.watched_percent",
                            "operator": "greater_than_or_equal",
                            "value": 50,
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        fail_rule = ReclaimRule(
            name="season-watched-pct-fail",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.watched_percent",
                            "operator": "equals",
                            "value": 100,
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertTrue(_evaluate_rule_for_season(series, season, pass_rule, {}, []))
        self.assertFalse(_evaluate_rule_for_season(series, season, fail_rule, {}, []))

    def test_evaluate_rule_for_season_watched_progress_ignores_stale_watch_data(
        self,
    ) -> None:
        now = datetime.now(UTC)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1]
        season.added_at = now
        season.episodes = [
            Episode(
                season_id=1,
                episode_number=1,
                view_count=1,
                last_viewed_at=now - timedelta(days=1),
            )
        ]
        fully_watched_rule = ReclaimRule(
            name="season-fully-watched-stale",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "is_true",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        watched_percent_zero_rule = ReclaimRule(
            name="season-watched-zero",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.watched_percent",
                            "operator": "equals",
                            "value": 0,
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertFalse(
            _evaluate_rule_for_season(series, season, fully_watched_rule, {}, [])
        )
        self.assertTrue(
            _evaluate_rule_for_season(series, season, watched_percent_zero_rule, {}, [])
        )

    def test_upgrading_one_episode_keeps_the_rest_of_the_season_watched(
        self,
    ) -> None:
        """Replacing one file must not discard the season's other watch state.

        Staleness used to be judged against the season added date, which a
        single upgraded episode bumps, so an otherwise fully watched season
        silently read as unwatched.
        """
        now = datetime.now(UTC)
        watched_at = now - timedelta(days=10)
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1, 2, 3]
        # One episode was re-added today, which bumps the season added date.
        season.added_at = now
        season.episodes = []
        for number in (1, 2, 3):
            episode = Episode(
                season_id=1,
                episode_number=number,
                view_count=1,
                last_viewed_at=watched_at,
            )
            episode.added_at = now if number == 3 else now - timedelta(days=30)
            season.episodes.append(episode)

        fully_watched, watched_percent = _season_watch_progress(season)

        # Episode 3 is genuinely stale; 1 and 2 keep their recorded watches.
        self.assertFalse(fully_watched)
        self.assertEqual(watched_percent, 66.67)
        self.assertEqual(_season_watch_progress(season, any_copy=True), (True, 100.0))

    def test_season_watch_progress_falls_back_to_season_added_date(self) -> None:
        """Episodes synced before the per-episode date existed still work."""
        now = datetime.now(UTC)
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1]
        season.added_at = now
        stale = Episode(
            season_id=1,
            episode_number=1,
            view_count=1,
            last_viewed_at=now - timedelta(days=1),
        )
        stale.added_at = None
        season.episodes = [stale]

        fully_watched, watched_percent = _season_watch_progress(season)

        self.assertFalse(fully_watched)
        self.assertEqual(watched_percent, 0.0)

    def test_season_watch_progress_includes_missing_sonarr_episodes(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)
        season.sonarr_episode_numbers = [1, 2, 3, 4, 5, 6, 7]
        season.episodes = [
            Episode(season_id=1, episode_number=number, view_count=1)
            for number in range(1, 7)
        ]
        fully_watched_rule = ReclaimRule(
            name="season-canonical-progress",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "is_true",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        watched_percent_rule = ReclaimRule(
            name="season-canonical-percent",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.watched_percent",
                            "operator": "equals",
                            "value": 85.71,
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertFalse(
            _evaluate_rule_for_season(series, season, fully_watched_rule, {}, [])
        )
        self.assertTrue(
            _evaluate_rule_for_season(series, season, watched_percent_rule, {}, [])
        )

    def test_evaluate_rule_for_season_watched_progress_unknown_without_episodes(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        season = Season(series_id=1, season_number=1, size=4 * 1024**3)

        is_true_rule = ReclaimRule(
            name="season-fully-watched-unknown-true",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "is_true",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        not_exists_rule = ReclaimRule(
            name="season-fully-watched-unknown-missing",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope="season",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "not_exists",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        self.assertFalse(
            _evaluate_rule_for_season(series, season, is_true_rule, {}, [])
        )
        self.assertFalse(
            _evaluate_rule_for_season(series, season, not_exists_rule, {}, [])
        )

    def test_evaluate_movie_rule_combined_criteria_populates_reasons(self) -> None:
        now = datetime.now(UTC)
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.popularity = 30.0
        movie.vote_average = 7.8
        movie.vote_count = 500
        movie.view_count = 0
        movie.added_at = now - timedelta(days=120)
        movie.last_viewed_at = now - timedelta(days=45)
        movie.versions = [
            _make_movie_version(
                service_media_id="m1",
                service_item_id="i1",
                path="/media/movies/title.mkv",
            )
        ]
        rule = _make_rule(
            MediaType.MOVIE,
            library_ids=["lib-1"],
            paths=[r"title\.mkv$"],
            min_popularity=10.0,
            min_vote_average=7.0,
            min_vote_count=100,
            min_days_since_added=30,
            min_days_since_last_watched=10,
            min_size=1 * 1024**3,
        )
        matched_criteria: dict[str, object] = {}
        reasons: list[dict[str, object]] = []

        matched = _evaluate_movie_rule(movie, rule, matched_criteria, reasons)

        self.assertTrue(matched)
        self.assertIn("tmdb.popularity", matched_criteria)
        self.assertIn("media.size", matched_criteria)
        self.assertTrue(reasons)

    def test_evaluate_movie_rule_dispatches_to_movie_media_path(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        v = _make_movie_version(
            service_media_id="m1",
            service_item_id="i1",
            video_codec_family="h265",
            audio_codec_family="eac3",
            video_hdr=True,
            video_dolby_vision=False,
            video_width=3840,
            video_height=2160,
            audio_channels=6,
            duration=7_200_000,
            audio_count=2,
            audio_languages=["eng"],
            subtitle_languages=["eng"],
            video_color_space="bt2020nc",
            video_color_transfer="smpte2084",
            video_color_primaries="bt2020",
        )
        v.id = 33
        movie.versions = [v]
        rule = _make_rule(
            MediaType.MOVIE,
            video_codec_families_in=["h265"],
            has_hdr=True,
            min_video_width=3000,
            include_never_watched=True,
        )
        matched_criteria: dict[str, object] = {}
        reasons: list[dict] = []

        matched = _evaluate_movie_rule(movie, rule, matched_criteria, reasons)

        self.assertTrue(matched)
        self.assertEqual(matched_criteria["media_version_id"], 33)
        self.assertTrue(any("Video codec" in str(r.get("text", "")) for r in reasons))

    def test_evaluate_movie_rule_dispatches_to_series_aggregate_path(self) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [
            _make_series_ref(service_id="sr-1", path="/media/series")
        ]
        series.video_codec_families = ["h265"]
        series.audio_codec_families = ["eac3"]
        series.has_hdr = True
        series.has_dolby_vision = False
        series.max_video_width = 3840
        series.max_video_height = 2160
        series.max_audio_channels = 6
        series.subtitle_languages = ["eng"]
        rule = _make_rule(
            MediaType.SERIES,
            video_codec_families_in=["h265"],
            has_hdr=True,
            min_video_width=3000,
            include_never_watched=True,
        )
        matched_criteria: dict[str, object] = {}
        reasons: list[dict[str, object]] = []

        matched = _evaluate_movie_rule(series, rule, matched_criteria, reasons)

        self.assertTrue(matched)
        self.assertEqual(matched_criteria["video.width"], 3840)
        self.assertTrue(any("Video codec" in str(r.get("text", "")) for r in reasons))

    def test_evaluate_movie_rule_fails_series_with_unsupported_aggregate_fields(
        self,
    ) -> None:
        series = Series(title="Series", tmdb_id=2, size=20 * 1024**3)
        series.service_refs = [_make_series_ref(service_id="sr-1")]
        series.video_codec_families = ["h265"]
        series.audio_codec_families = ["eac3"]
        series.has_hdr = True
        series.has_dolby_vision = False
        series.max_video_width = 3840
        series.max_video_height = 2160
        series.max_audio_channels = 6
        series.subtitle_languages = ["eng"]
        rule = _make_rule(
            MediaType.SERIES,
            video_codec_families_in=["h265"],
            min_duration=1_000,
            include_never_watched=True,
        )

        matched = _evaluate_movie_rule(series, rule, {}, [])

        self.assertFalse(matched)

    def test_evaluate_movie_rule_seerr_requested_matches(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = ReclaimRule(
            name="seerr-rule",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope="movie_version",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "seerr.requested",
                            "operator": "is_true",
                        },
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        SeerrRequestResolver({(MediaType.MOVIE, 1): {11}}).activate()
        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

        SeerrRequestResolver({(MediaType.MOVIE, 1): set()}).activate()
        self.assertFalse(_evaluate_movie_rule(movie, rule, {}, []))

    def test_evaluate_movie_rule_seerr_requester_ids_matches(self) -> None:
        movie = Movie(title="Movie", tmdb_id=1, size=10 * 1024**3)
        movie.versions = [
            _make_movie_version(service_media_id="m1", service_item_id="i1")
        ]
        rule = ReclaimRule(
            name="seerr-requester-rule",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope="movie_version",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "seerr.requested_by_user_ids",
                            "operator": "contains_any",
                            "value": ["101", "303"],
                        },
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )

        SeerrRequestResolver({(MediaType.MOVIE, 1): {101, 202}}).activate()
        self.assertTrue(_evaluate_movie_rule(movie, rule, {}, []))

        SeerrRequestResolver({(MediaType.MOVIE, 1): {404}}).activate()
        self.assertFalse(_evaluate_movie_rule(movie, rule, {}, []))

    def test_compute_requester_has_watched_handles_mixed_timezone_datetimes(
        self,
    ) -> None:
        media_key: tuple[MediaType, int] = (MediaType.MOVIE, 1)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={
                media_key: {"1:101": datetime(2026, 1, 1, 12, 0, tzinfo=UTC)}
            },
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        watch_by_service_and_user: dict[
            tuple[MediaType, int], dict[Service, dict[str, datetime]]
        ] = {media_key: {Service.PLEX: {"alice": datetime(2026, 1, 1, 13, 0)}}}

        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watch_by_service_and_user,
                mappings=[],
            ),
            (True, True),
        )

        watch_by_service_and_user[media_key][Service.PLEX]["alice"] = datetime(
            2026, 1, 1, 11, 0
        )
        # Watched, but before requesting: membership holds, the gate does not.
        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watch_by_service_and_user,
                mappings=[],
            ),
            (True, False),
        )

    def test_compute_requester_has_watched_supports_series_keys(self) -> None:
        media_key: tuple[MediaType, int] = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        watch_by_service_and_user = {
            media_key: {
                Service.PLEX: {"alice": datetime(2026, 1, 2, 12, 0, tzinfo=UTC)}
            }
        }

        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watch_by_service_and_user,  # pyright: ignore[reportArgumentType]
                mappings=[],
            ),
            (True, True),
        )

    def test_requester_tv_watch_targets_require_complete_rollups(self) -> None:
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        watched_at = datetime(2026, 7, 2, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        expected = {(1, episode) for episode in range(1, 7)}
        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {"alice": {(1, 1): watched_at, (1, 2): watched_at}}
            },
            mappings=[],
            expected_episodes=expected,
        )

        self.assertTrue(result[(TARGET_EPISODE, 5920, 1, 1)])
        self.assertTrue(result[(TARGET_EPISODE, 5920, 1, 2)])
        self.assertFalse(result[(TARGET_EPISODE, 5920, 1, 3)])
        self.assertFalse(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(result[(TARGET_SERIES, 5920, None, None)])

    def test_requester_tv_watch_targets_complete_and_ignore_specials(self) -> None:
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        watched_at = datetime(2026, 7, 2, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        regular = {(1, episode) for episode in range(1, 7)}
        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {
                    "alice": {coordinate: watched_at for coordinate in regular}
                }
            },
            mappings=[],
            expected_episodes=regular | {(0, 1)},
        )

        self.assertTrue(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(result[(TARGET_SEASON, 5920, 0, None)])
        self.assertTrue(result[(TARGET_SERIES, 5920, None, None)])

    def test_requester_tv_watch_targets_ignore_pre_request_plays(self) -> None:
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 7, 2, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {"alice": {(1, 1): datetime(2026, 7, 1, tzinfo=UTC)}}
            },
            mappings=[],
            expected_episodes={(1, 1)},
        )

        self.assertFalse(result[(TARGET_EPISODE, 5920, 1, 1)])
        self.assertFalse(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(result[(TARGET_SERIES, 5920, None, None)])

    def test_requester_tv_watch_targets_do_not_union_different_requesters(self) -> None:
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        watched_at = datetime(2026, 7, 2, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101", "1:202"}},
            first_request_at_by_key_user={
                media_key: {"1:101": requested_at, "1:202": requested_at}
            },
            requester_identity_keys_by_user_id={"1:101": {"alice"}, "1:202": {"bob"}},
            latest_active_request_at_by_key={},
        )
        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {
                    "alice": {(1, 1): watched_at},
                    "bob": {(1, 2): watched_at},
                }
            },
            mappings=[],
            expected_episodes={(1, 1), (1, 2)},
        )

        self.assertFalse(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(result[(TARGET_SERIES, 5920, None, None)])

    def test_requester_tv_watch_targets_use_each_season_request_time(self) -> None:
        media_key = (MediaType.SERIES, 5920)
        season_one_request = datetime(2026, 1, 1, tzinfo=UTC)
        season_two_request = datetime(2026, 7, 1, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": season_two_request}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
            first_request_at_by_series_season_user={
                (5920, 1): {"1:101": season_one_request},
                (5920, 2): {"1:101": season_two_request},
            },
        )
        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {
                    "alice": {
                        (1, 1): datetime(2026, 2, 1, tzinfo=UTC),
                        (2, 1): datetime(2026, 6, 1, tzinfo=UTC),
                    }
                }
            },
            mappings=[],
            expected_episodes={(1, 1), (2, 1), (3, 1)},
        )

        self.assertTrue(result[(TARGET_EPISODE, 5920, 1, 1)])
        self.assertFalse(result[(TARGET_EPISODE, 5920, 2, 1)])
        self.assertFalse(result[(TARGET_EPISODE, 5920, 3, 1)])
        self.assertTrue(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(result[(TARGET_SEASON, 5920, 2, None)])
        self.assertFalse(result[(TARGET_SEASON, 5920, 3, None)])
        self.assertFalse(result[(TARGET_SERIES, 5920, None, None)])

    def test_membership_and_the_request_gate_are_answered_separately(self) -> None:
        """The reporter's case: every episode watched, still reported false.

        Their request for the season predated the plays, but a later request for
        the same season -- a 4K copy, or re-requesting as episodes aired --
        moved the bar past them. Membership and the date test are now two
        answers, so "they watched all of it" survives a re-request.
        """
        media_key = (MediaType.SERIES, 5920)
        requested = datetime(2025, 1, 1, tzinfo=UTC)
        watched = datetime(2025, 1, 6, tzinfo=UTC)
        expected = {(6, episode) for episode in range(1, 13)}
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:5"}},
            first_request_at_by_key_user={media_key: {"1:5": requested}},
            requester_identity_keys_by_user_id={"1:5": {"goldeylocks69"}},
            latest_active_request_at_by_key={},
            first_request_at_by_series_season_user={(5920, 6): {"1:5": requested}},
        )
        plays = {Service.PLEX: {"goldeylocks69": dict.fromkeys(expected, watched)}}

        ever, after = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user=plays,
            mappings=[],
            expected_episodes=expected,
        )
        self.assertTrue(ever[(TARGET_SEASON, 5920, 6, None)])
        self.assertTrue(after[(TARGET_SEASON, 5920, 6, None)])

        # Now the same plays, judged against a bar set after them. The gated
        # field goes false -- that is its job -- but membership must not.
        reissued = datetime(2026, 6, 1, tzinfo=UTC)
        snapshot.first_request_at_by_key_user[media_key] = {"1:5": reissued}
        snapshot.first_request_at_by_series_season_user[(5920, 6)] = {"1:5": reissued}

        ever, after = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user=plays,
            mappings=[],
            expected_episodes=expected,
        )
        self.assertTrue(ever[(TARGET_SEASON, 5920, 6, None)])
        self.assertFalse(after[(TARGET_SEASON, 5920, 6, None)])

    def test_membership_does_not_require_a_season_request_record(self) -> None:
        """Membership asks only whether a requester watched every episode.

        The gated field still refuses a season that requester never asked for,
        because "after their request" is meaningless without a request.
        """
        media_key = (MediaType.SERIES, 5920)
        requested = datetime(2026, 1, 1, tzinfo=UTC)
        watched = datetime(2026, 2, 1, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
            # They requested season 1 only; season 2 arrived some other way.
            first_request_at_by_series_season_user={(5920, 1): {"1:101": requested}},
        )

        ever, after = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {"alice": {(1, 1): watched, (2, 1): watched}}
            },
            mappings=[],
            expected_episodes={(1, 1), (2, 1)},
        )

        self.assertTrue(ever[(TARGET_SEASON, 5920, 1, None)])
        self.assertTrue(ever[(TARGET_SEASON, 5920, 2, None)])
        self.assertTrue(after[(TARGET_SEASON, 5920, 1, None)])
        self.assertFalse(after[(TARGET_SEASON, 5920, 2, None)])

    def test_requester_watch_counts_local_episodes_not_sonarr_inventory(self) -> None:
        """A requester can only watch the episodes that exist.

        `season.fully_watched` intentionally counts Sonarr's full inventory so a
        season with missing episodes never reads as complete. Requester watch
        state must not: an unaired episode would make a season the requester did
        finish report as unwatched, which an `is false` rule turns into a
        deletion.
        """
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        watched_at = datetime(2026, 7, 2, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"alice"}},
            latest_active_request_at_by_key={},
        )
        # Sonarr knows about episodes 1-10; only 1-8 exist locally.
        local_episodes = {(1, episode) for episode in range(1, 9)}

        _, result = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user={
                Service.PLEX: {
                    "alice": {coordinate: watched_at for coordinate in local_episodes}
                }
            },
            mappings=[],
            expected_episodes=local_episodes,
        )

        self.assertTrue(result[(TARGET_SEASON, 5920, 1, None)])
        self.assertTrue(result[(TARGET_SERIES, 5920, None, None)])

    def test_requester_tv_watch_targets_bridge_identities_through_aliases(
        self,
    ) -> None:
        """Reproduces discussion #359: Seerr name differs from the Plex one.

        The requester is known to Seerr as a display name, while Plex history is
        keyed by the Plex account username. Before the alias registry the two
        never met and a fully watched season reported as unwatched.
        """
        media_key = (MediaType.SERIES, 5920)
        requested_at = datetime(2023, 8, 23, tzinfo=UTC)
        watched_at = datetime(2025, 1, 6, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={media_key: {"1:101": requested_at}},
            requester_identity_keys_by_user_id={"1:101": {"black widow"}},
            latest_active_request_at_by_key={},
        )
        episodes = {(1, episode) for episode in range(1, 9)}
        plex_watches = {
            Service.PLEX: {
                "natasha": {coordinate: watched_at for coordinate in episodes}
            }
        }

        _, without_aliases = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user=plex_watches,
            mappings=[],
            expected_episodes=episodes,
        )
        self.assertFalse(without_aliases[(TARGET_SEASON, 5920, 1, None)])

        aliases = frozenset({"black widow", "natasha", "12345"})
        alias_index = {
            Service.PLEX: {
                "black widow": aliases,
                "natasha": aliases,
                "12345": aliases,
            }
        }
        _, with_aliases = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user=plex_watches,
            mappings=[],
            expected_episodes=episodes,
            alias_index=alias_index,
        )

        self.assertTrue(with_aliases[(TARGET_SEASON, 5920, 1, None)])
        self.assertTrue(with_aliases[(TARGET_SERIES, 5920, None, None)])
        self.assertTrue(with_aliases[(TARGET_EPISODE, 5920, 1, 8)])

    def test_requester_movie_watch_bridges_identities_through_aliases(self) -> None:
        media_key: tuple[MediaType, int] = (MediaType.MOVIE, 42)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={
                media_key: {"1:101": datetime(2026, 1, 1, tzinfo=UTC)}
            },
            requester_identity_keys_by_user_id={"1:101": {"black widow"}},
            latest_active_request_at_by_key={},
        )
        watches: dict[tuple[MediaType, int], dict[Service, dict[str, datetime]]] = {
            media_key: {Service.PLEX: {"natasha": datetime(2026, 2, 1, tzinfo=UTC)}}
        }
        aliases = frozenset({"black widow", "natasha"})

        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watches,
                mappings=[],
            ),
            (False, False),
        )
        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watches,
                mappings=[],
                alias_index={
                    Service.PLEX: {"black widow": aliases, "natasha": aliases}
                },
            ),
            (True, True),
        )

    def test_alias_expansion_is_scoped_to_the_observed_service(self) -> None:
        """A Jellyfin alias must not vouch for a Plex watch key."""
        media_key: tuple[MediaType, int] = (MediaType.MOVIE, 42)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={media_key: {"1:101"}},
            first_request_at_by_key_user={
                media_key: {"1:101": datetime(2026, 1, 1, tzinfo=UTC)}
            },
            requester_identity_keys_by_user_id={"1:101": {"black widow"}},
            latest_active_request_at_by_key={},
        )
        aliases = frozenset({"black widow", "natasha"})

        self.assertEqual(
            _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user={
                    media_key: {
                        Service.PLEX: {"natasha": datetime(2026, 2, 1, tzinfo=UTC)}
                    }
                },
                mappings=[],
                alias_index={Service.JELLYFIN: {"black widow": aliases}},
            ),
            (False, False),
        )


if __name__ == "__main__":
    unittest.main()


class ArrTagLabelCollectionTests(unittest.TestCase):
    @staticmethod
    def _tag_rule(operator: str, value: object) -> ReclaimRule:
        return _make_single_condition_rule(
            name=f"tag-rule-{operator}",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="arr.tags",
            operator=operator,
            value=value,
        )

    def test_exact_operator_values_are_collected_as_labels(self) -> None:
        rule = self._tag_rule("contains_any", ["keep"])
        self.assertEqual(cleanup_tasks._collect_arr_tag_labels([rule]), {"keep"})
        self.assertFalse(cleanup_tasks._has_non_exact_arr_tag_condition([rule]))

    def test_regex_pattern_is_not_collected_as_a_label(self) -> None:
        rule = self._tag_rule("matches_any_regex", ["archive-.*-stale$"])
        self.assertEqual(cleanup_tasks._collect_arr_tag_labels([rule]), set())
        self.assertTrue(cleanup_tasks._has_non_exact_arr_tag_condition([rule]))

    def test_substring_needle_is_not_collected_as_a_label(self) -> None:
        rule = self._tag_rule("contains_substring", ["stale"])
        self.assertEqual(cleanup_tasks._collect_arr_tag_labels([rule]), set())
        self.assertTrue(cleanup_tasks._has_non_exact_arr_tag_condition([rule]))

    def test_negated_non_exact_operators_are_recognised(self) -> None:
        for operator, value in (
            ("not_matches_any_regex", ["archive-.*$"]),
            ("not_contains_substring", ["stale"]),
        ):
            with self.subTest(operator=operator):
                rule = self._tag_rule(operator, value)
                self.assertEqual(cleanup_tasks._collect_arr_tag_labels([rule]), set())
                self.assertTrue(cleanup_tasks._has_non_exact_arr_tag_condition([rule]))

    def test_mixed_rules_collect_exact_labels_and_flag_non_exact(self) -> None:
        rules = [
            self._tag_rule("contains_any", ["keep"]),
            self._tag_rule("matches_any_regex", ["archive-.*-stale$"]),
        ]
        self.assertEqual(cleanup_tasks._collect_arr_tag_labels(rules), {"keep"})
        self.assertTrue(cleanup_tasks._has_non_exact_arr_tag_condition(rules))

    def test_non_tag_field_conditions_are_ignored(self) -> None:
        rule = _make_single_condition_rule(
            name="not-a-tag-rule",
            media_type=MediaType.MOVIE,
            target_scope="movie_version",
            field="media.title",
            operator="contains_substring",
            value=["stale"],
        )
        self.assertEqual(cleanup_tasks._collect_arr_tag_labels([rule]), set())
        self.assertFalse(cleanup_tasks._has_non_exact_arr_tag_condition([rule]))

    def test_all_catalog_labels_normalises_case_and_skips_blanks(self) -> None:
        tags = [
            SimpleNamespace(id=1, label=" Keep "),
            SimpleNamespace(id=2, label="ARCHIVE-ONE-STALE"),
            SimpleNamespace(id=3, label=""),
            SimpleNamespace(id=4, label=None),
        ]
        self.assertEqual(
            cleanup_tasks._all_catalog_labels(tags),
            {"keep", "archive-one-stale"},
        )


class CleanupScanIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp_root = Path("tests/.tmp")
        tmp_root.mkdir(parents=True, exist_ok=True)
        self._db_path = tmp_root / f"test_cleanup_{uuid4().hex}.db"
        self._engine = create_async_engine(f"sqlite+aiosqlite:///{self._db_path}")
        self._sessionmaker = async_sessionmaker(
            self._engine,
            expire_on_commit=False,
            autoflush=False,
            autocommit=False,
        )
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self._async_db_patch = patch.object(
            cleanup_tasks,
            "async_db",
            self._sessionmaker,
        )
        self._media_watch_async_db_patch = patch(
            "backend.services.media_watch_snapshot_cache.async_db",
            self._sessionmaker,
        )
        self._async_db_patch.start()
        self._media_watch_async_db_patch.start()

    async def asyncTearDown(self) -> None:
        self._media_watch_async_db_patch.stop()
        self._async_db_patch.stop()
        await self._engine.dispose()
        if self._db_path.exists():
            self._db_path.unlink()

    async def test_watch_history_mode_in_preview_and_auto_delete_recheck(self) -> None:
        now = datetime.now(UTC).replace(tzinfo=None)
        async with self._sessionmaker() as db:
            series = Series(title="Rebuilt library", tmdb_id=591, size=1024)
            rule = _rule_with_root(
                MediaType.SERIES,
                TARGET_SEASON,
                _group(
                    "or",
                    _condition("watch.never_watched", "is_true"),
                    _condition("watch.days_since_last_watched", "greater_than", 365),
                ),
            )
            rule.action = {"outcome": "candidate", "auto_delete_enabled": True}
            db.add_all([series, rule])
            await db.flush()
            season = _make_physical_season(series.id)
            season.added_at = now - timedelta(days=5)
            season.last_viewed_at = now - timedelta(days=90)
            season.view_count = 24
            db.add(season)
            await db.flush()
            candidate = ReclaimCandidate(
                media_type=MediaType.SERIES,
                series_id=series.id,
                season_id=season.id,
                matched_rule_ids=[rule.id],
                matched_criteria={},
                reason="Matched before watch history setting changed",
            )
            db.add(candidate)
            await db.commit()
            rule_id, season_id, candidate_id = rule.id, season.id, candidate.id

        async with self._sessionmaker() as db:
            rule = (
                await db.scalars(select(ReclaimRule).where(ReclaimRule.id == rule_id))
            ).one()
            current_copy = await collect_rule_preview_matches(db, [rule])
            self.assertEqual([match.season_id for match in current_copy], [season_id])

            rule.definition = {**(rule.definition or {}), "watch_history": "any_copy"}
            await db.commit()
            self.assertEqual(await collect_rule_preview_matches(db, [rule]), [])

        recheck = await cleanup_tasks._revalidate_auto_delete_candidate_ids(
            [candidate_id]
        )
        self.assertEqual(recheck.candidate_ids, [])
        self.assertEqual(recheck.revalidated_out, 1)

    async def test_season_inventory_warning_respects_rule_scope(self) -> None:
        rule = ReclaimRule(
            name="Scoped season completion",
            media_type=MediaType.SERIES,
            enabled=True,
            target_scope=TARGET_SEASON,
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "library.id",
                            "operator": "contains_any",
                            "value": ["tv"],
                        },
                        {
                            "type": "condition",
                            "field": "season.fully_watched",
                            "operator": "is_true",
                        },
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        scoped = Series(title="Scoped Show", tmdb_id=12001, size=1024)
        out_of_scope = Series(title="Kids Show", tmdb_id=12002, size=1024)
        async with self._sessionmaker() as db:
            db.add_all([rule, scoped, out_of_scope])
            await db.flush()
            db.add_all(
                [
                    SeriesServiceRef(
                        series_id=scoped.id,
                        service=Service.PLEX,
                        service_id="scoped",
                        library_id="tv",
                        library_name="TV",
                    ),
                    SeriesServiceRef(
                        series_id=out_of_scope.id,
                        service=Service.PLEX,
                        service_id="kids",
                        library_id="kids",
                        library_name="Kids",
                    ),
                    Season(
                        series_id=scoped.id,
                        season_number=1,
                        size=512,
                        path="/media/scoped/Season 01",
                    ),
                    Season(
                        series_id=out_of_scope.id,
                        season_number=1,
                        size=512,
                        path="/media/kids/Season 01",
                    ),
                ]
            )
            await db.commit()

        async with self._sessionmaker() as db:
            rule = (await db.execute(select(ReclaimRule))).scalar_one()
            result = await collect_rule_preview_matches_with_metadata(db, [rule])

        self.assertEqual(result.matches, [])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 0)
        self.assertEqual(result.metadata.season_inventory_unavailable_count, 1)
        self.assertEqual(
            result.metadata.season_inventory_unavailable_examples,
            ["Scoped Show S01"],
        )

    async def test_requester_watch_ignores_partial_durable_movie_sessions(
        self,
    ) -> None:
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        rule = ReclaimRule(
            name="Requester completed movie",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope=TARGET_MOVIE_VERSION,
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "seerr.requester_has_watched",
                            "operator": "is_true",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.MOVIE, 123): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.MOVIE, 123): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
        )
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.TAUTULLI,
                base_url="http://tautulli",
                api_key="key",
                enabled=True,
            )
            db.add_all([rule, Movie(title="Movie", tmdb_id=123), config])
            await db.flush()
            db.add(
                PlaybackHistoryEvent(
                    source_service=Service.TAUTULLI,
                    source_service_config_id=config.id,
                    source_event_key="partial",
                    source_item_id="movie-123",
                    provider_media_type="movie",
                    played_at=datetime(2026, 7, 2),
                    duration_seconds=3600,
                    completed=False,
                    source_user_id="7",
                    source_username="alice",
                    tmdb_id=123,
                )
            )
            await db.commit()

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                ready, error = await _activate_seerr_request_resolver_for_rules(
                    db,
                    [rule],
                    require_fresh=False,
                    allow_stale_on_failure=True,
                )

        self.assertTrue(ready)
        self.assertIsNone(error)
        resolver = SeerrRequestResolver.current()
        self.assertIsNotNone(resolver)
        assert resolver is not None
        self.assertFalse(resolver.resolve_requester_has_watched(MediaType.MOVIE, 123))

        async with self._sessionmaker() as db:
            config_id = await db.scalar(
                select(ServiceConfig.id).where(
                    ServiceConfig.service_type == Service.TAUTULLI
                )
            )
            assert config_id is not None
            db.add(
                PlaybackHistoryEvent(
                    source_service=Service.TAUTULLI,
                    source_service_config_id=config_id,
                    source_event_key="complete",
                    source_item_id="movie-123",
                    provider_media_type="movie",
                    played_at=datetime(2026, 7, 3),
                    duration_seconds=3600,
                    completed=True,
                    source_user_id="7",
                    source_username="alice",
                    tmdb_id=123,
                )
            )
            await db.commit()

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                await _activate_seerr_request_resolver_for_rules(
                    db,
                    [rule],
                    require_fresh=False,
                    allow_stale_on_failure=True,
                )

        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        self.assertTrue(resolver.resolve_requester_has_watched(MediaType.MOVIE, 123))

    async def test_one_unreachable_seerr_skips_every_seerr_rule(self) -> None:
        """Fail closed: a Seerr that is down still holds requests we cannot see.

        Answering from the instance that did respond would report "not
        requested" for those titles, and a deletion rule acts on that.
        """
        rule = ReclaimRule(
            name="Requested",
            media_type=MediaType.MOVIE,
            enabled=True,
            target_scope="movie_version",
            definition={
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "and",
                    "children": [
                        {
                            "type": "condition",
                            "field": "seerr.requested",
                            "operator": "is_false",
                        }
                    ],
                },
            },
            action={"candidate": True, "media_server_action": "delete"},
        )
        async with self._sessionmaker() as db:
            overseerr = ServiceConfig(
                service_type=Service.SEERR,
                name="Overseerr",
                base_url="http://overseerr",
                api_key="key",
                enabled=True,
            )
            jellyseerr = ServiceConfig(
                service_type=Service.SEERR,
                name="Jellyseerr",
                base_url="http://jellyseerr",
                api_key="key",
                enabled=True,
            )
            db.add_all([rule, Movie(title="Movie", tmdb_id=123), overseerr, jellyseerr])
            await db.commit()
            healthy_id = overseerr.id
            down_id = jellyseerr.id

        degraded = SeerrSnapshotState(
            merged=None,
            by_config_id={},
            errors_by_config_id={down_id: "connection refused"},
            healthy_config_ids={healthy_id},
            configured_config_ids={healthy_id, down_id},
        )
        metadata = RulePreviewMatchMetadata()
        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=degraded),
            ),
        ):
            async with self._sessionmaker() as db:
                ready, error = await _activate_seerr_request_resolver_for_rules(
                    db,
                    [rule],
                    require_fresh=True,
                    allow_stale_on_failure=False,
                    metadata=metadata,
                )

        self.assertFalse(ready)
        assert error is not None
        self.assertIn("Jellyseerr", error)
        self.assertIn("connection refused", error)
        self.assertEqual(metadata.seerr_unavailable_instances, ["Jellyseerr"])
        # The resolver is installed but empty, so conditions read unknown rather
        # than false while the scan drops the rule.
        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        self.assertIsNone(resolver.resolve(MediaType.MOVIE, 123))

    async def _run_requester_watch_resolver(
        self, rule: ReclaimRule, snapshot: SeerrRequestSnapshot
    ) -> RulePreviewMatchMetadata:
        metadata = RulePreviewMatchMetadata()
        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
            patch.object(
                type(cleanup_tasks.media_watch_snapshot_cache),
                "ensure_fresh_snapshot",
                new=AsyncMock(return_value=(True, None)),
            ),
        ):
            async with self._sessionmaker() as db:
                await _activate_seerr_request_resolver_for_rules(
                    db,
                    [rule],
                    require_fresh=False,
                    allow_stale_on_failure=True,
                    metadata=metadata,
                )
        return metadata

    async def test_requester_watch_is_unknown_when_its_server_cannot_be_read(
        self,
    ) -> None:
        """An unreadable media server must not read as "nobody watched it".

        Both used to be False, so an `is false` cleanup rule would delete media
        purely because the server that knew about the plays was unavailable.
        """
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        rule = _make_single_condition_rule(
            name="requester-unknown",
            media_type=MediaType.MOVIE,
            target_scope=TARGET_MOVIE_VERSION,
            field="seerr.requester_has_watched",
            operator="is_false",
        )
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.MOVIE, 123): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.MOVIE, 123): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
        )
        async with self._sessionmaker() as db:
            movie = Movie(title="Movie", tmdb_id=123)
            # Configured but never synced, so its watch state is unreadable.
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            db.add_all([rule, movie, plex])
            await db.flush()
            db.add(
                MovieVersion(
                    movie_id=movie.id,
                    service=Service.PLEX,
                    service_item_id="plex-item",
                    service_media_id="plex-media",
                    library_id="lib-1",
                    library_name="Movies",
                )
            )
            await db.commit()

        metadata = await self._run_requester_watch_resolver(rule, snapshot)

        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        self.assertIsNone(resolver.resolve_requester_has_watched(MediaType.MOVIE, 123))
        self.assertEqual(metadata.requester_watch_unavailable_count, 1)

    async def test_requester_watch_answers_when_its_server_is_readable(self) -> None:
        """A readable server still gives a definite "not watched"."""
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        rule = _make_single_condition_rule(
            name="requester-known",
            media_type=MediaType.MOVIE,
            target_scope=TARGET_MOVIE_VERSION,
            field="seerr.requester_has_watched",
            operator="is_false",
        )
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.MOVIE, 123): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.MOVIE, 123): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
        )
        async with self._sessionmaker() as db:
            movie = Movie(title="Movie", tmdb_id=123)
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            plex.extra_settings = {
                "watch_snapshot_sync": {
                    "available": True,
                    "last_success_at": "2026-07-05T00:00:00Z",
                }
            }
            db.add_all([rule, movie, plex])
            await db.flush()
            db.add(
                MovieVersion(
                    movie_id=movie.id,
                    service=Service.PLEX,
                    service_item_id="plex-item",
                    service_media_id="plex-media",
                    library_id="lib-1",
                    library_name="Movies",
                )
            )
            await db.commit()

        metadata = await self._run_requester_watch_resolver(rule, snapshot)

        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        self.assertIs(
            resolver.resolve_requester_has_watched(MediaType.MOVIE, 123), False
        )
        self.assertEqual(metadata.requester_watch_unavailable_count, 0)

    async def test_explain_requester_watch_agrees_with_the_resolver(self) -> None:
        """The explanation must never disagree with what a rule would do."""
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        rule = _make_single_condition_rule(
            name="requester-explain",
            media_type=MediaType.MOVIE,
            target_scope=TARGET_MOVIE_VERSION,
            field="seerr.requester_has_watched",
            operator="is_true",
        )
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.MOVIE, 123): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.MOVIE, 123): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
        )
        async with self._sessionmaker() as db:
            movie = Movie(title="Movie", tmdb_id=123)
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            plex.extra_settings = {
                "watch_snapshot_sync": {
                    "available": True,
                    "last_success_at": "2026-07-05T00:00:00Z",
                }
            }
            db.add_all([rule, movie, plex])
            await db.flush()
            db.add_all(
                [
                    MovieVersion(
                        movie_id=movie.id,
                        service=Service.PLEX,
                        service_item_id="plex-item",
                        service_media_id="plex-media",
                        library_id="lib-1",
                        library_name="Movies",
                    ),
                    MediaWatchUser(
                        media_type=MediaType.MOVIE,
                        tmdb_id=123,
                        watch_user_key="Alice",
                        watch_user_key_normalized="alice",
                        source_service=Service.PLEX,
                        source_service_config_id=plex.id,
                        last_watched_at=datetime(2026, 7, 2),
                    ),
                ]
            )
            await db.commit()

        await self._run_requester_watch_resolver(rule, snapshot)
        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        resolver_result = resolver.resolve_requester_has_watched(MediaType.MOVIE, 123)

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                explanation = await explain_requester_watch(
                    db, media_type=MediaType.MOVIE, tmdb_id=123
                )

        self.assertTrue(resolver_result)
        self.assertIs(explanation.result, resolver_result)
        self.assertEqual(explanation.title, "Movie")
        self.assertEqual([r.seerr_user_id for r in explanation.requesters], [7])
        self.assertIn("alice", explanation.requesters[0].identity_keys)
        self.assertEqual(
            explanation.requesters[0].movie_watched_at,
            datetime(2026, 7, 2, tzinfo=UTC),
        )
        self.assertFalse(explanation.requesters[0].movie_watched_before_request)
        self.assertEqual(
            [(e.watch_user_key, e.matched_requester_ids) for e in explanation.evidence],
            [("alice", ["1:7"])],
        )
        self.assertEqual(explanation.holding_services, [Service.PLEX])
        self.assertEqual(explanation.unobservable_services, [])

    async def test_explain_scopes_required_episodes_and_names_the_shortfall(
        self,
    ) -> None:
        """A season target must explain itself in terms of that season.

        It used to list every episode in the series as "required", and never
        showed the request date it compared against -- so a false verdict was
        unanswerable without reading the database.
        """
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.SERIES, 321): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.SERIES, 321): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
            first_request_at_by_series_season_user={(321, 1): {"1:7": requested_at}},
        )
        async with self._sessionmaker() as db:
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            plex.extra_settings = {
                "watch_snapshot_sync": {
                    "available": True,
                    "last_success_at": "2026-07-05T00:00:00Z",
                }
            }
            series = Series(title="Show", tmdb_id=321)
            db.add_all([plex, series])
            await db.flush()
            db.add(
                SeriesServiceRef(
                    series_id=series.id,
                    service=Service.PLEX,
                    service_id="plex-show",
                    library_id="lib-1",
                    library_name="TV",
                )
            )
            for season_number, episodes in ((1, 2), (2, 3)):
                season = Season(series_id=series.id, season_number=season_number)
                db.add(season)
                await db.flush()
                for episode_number in range(1, episodes + 1):
                    db.add(Episode(season_id=season.id, episode_number=episode_number))
            # S01E01 was watched in time; S01E02 was watched before requesting.
            db.add_all(
                [
                    MediaWatchUserEpisode(
                        series_tmdb_id=321,
                        season_number=1,
                        episode_number=1,
                        watch_user_key="Alice",
                        watch_user_key_normalized="alice",
                        source_service=Service.PLEX,
                        source_service_config_id=plex.id,
                        last_watched_at=datetime(2026, 7, 2),
                    ),
                    MediaWatchUserEpisode(
                        series_tmdb_id=321,
                        season_number=1,
                        episode_number=2,
                        watch_user_key="Alice",
                        watch_user_key_normalized="alice",
                        source_service=Service.PLEX,
                        source_service_config_id=plex.id,
                        last_watched_at=datetime(2026, 1, 1),
                    ),
                ]
            )
            await db.commit()

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                explanation = await explain_requester_watch(
                    db,
                    media_type=MediaType.SERIES,
                    tmdb_id=321,
                    target_scope=TARGET_SEASON,
                    season_number=1,
                )

        # Only season 1, not the five episodes across both seasons.
        self.assertEqual(explanation.expected_episodes, ["S01E01", "S01E02"])
        # Watched every episode, but not all of it after requesting.
        self.assertTrue(explanation.result)
        self.assertFalse(explanation.result_after_request)
        detail = explanation.requesters[0]
        self.assertEqual(detail.requested_at, requested_at)
        self.assertEqual(detail.requested_seasons, {1: requested_at})
        self.assertEqual(detail.missing_episodes, [])
        self.assertEqual(detail.episodes_watched_before_request, ["S01E02"])

    async def test_ignoring_request_dates_drops_the_gate_for_rules_and_explain(
        self,
    ) -> None:
        """The User Signals switch has to move both the rule and the dialog.

        Reproduces the reported shape: a requester finished every episode of a
        season, and every one of those plays predates the request -- a Seerr
        that was rebuilt or re-requested dates its rows after the plays they
        describe. Gated, that is false for the whole library. With the switch
        on it is true, and the explanation has to say so, or the dialog reads
        as a contradiction of the rule beside it.
        """
        watched_at = datetime(2025, 1, 6)
        requested_at = datetime(2026, 8, 21, tzinfo=UTC)
        rule = _make_single_condition_rule(
            name="requester-ungated",
            media_type=MediaType.SERIES,
            target_scope=TARGET_SEASON,
            field="seerr.requester_watched_after_request",
            operator="is_true",
        )
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.SERIES, 654): {"1:3"}},
            first_request_at_by_key_user={
                (MediaType.SERIES, 654): {"1:3": requested_at}
            },
            requester_identity_keys_by_user_id={"1:3": {"black widow"}},
            latest_active_request_at_by_key={},
            requester_ids_by_series_season={(654, 1): {"1:3"}},
            first_request_at_by_series_season_user={(654, 1): {"1:3": requested_at}},
        )
        async with self._sessionmaker() as db:
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            plex.extra_settings = {
                "watch_snapshot_sync": {
                    "available": True,
                    "last_success_at": "2026-08-22T00:00:00Z",
                }
            }
            series = Series(title="Ahsoka", tmdb_id=654)
            db.add_all(
                [
                    plex,
                    series,
                    GeneralSettings(requester_watch_ignore_request_date=True),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    rule,
                    SeriesServiceRef(
                        series_id=series.id,
                        service=Service.PLEX,
                        service_id="plex-show",
                        library_id="lib-1",
                        library_name="TV",
                    ),
                ]
            )
            season = Season(series_id=series.id, season_number=1)
            db.add(season)
            await db.flush()
            for episode_number in (1, 2):
                db.add(Episode(season_id=season.id, episode_number=episode_number))
                db.add(
                    MediaWatchUserEpisode(
                        series_tmdb_id=654,
                        season_number=1,
                        episode_number=episode_number,
                        watch_user_key="Black Widow",
                        watch_user_key_normalized="black widow",
                        source_service=Service.PLEX,
                        source_service_config_id=plex.id,
                        last_watched_at=watched_at,
                    )
                )
            await db.commit()

        await self._run_requester_watch_resolver(rule, snapshot)
        resolver = SeerrRequestResolver.current()
        assert resolver is not None
        resolver_result = resolver.resolve_requester_watched_after_request(
            MediaType.SERIES, 654, target_scope=TARGET_SEASON, season_number=1
        )

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                explanation = await explain_requester_watch(
                    db,
                    media_type=MediaType.SERIES,
                    tmdb_id=654,
                    target_scope=TARGET_SEASON,
                    season_number=1,
                )

        self.assertIs(resolver_result, True)
        self.assertIs(explanation.result_after_request, resolver_result)
        self.assertTrue(explanation.request_date_gate_ignored)
        self.assertIn("ignored", explanation.reason)
        # The raw comparison stays visible -- the dialog labels it as counted
        # rather than hiding why the gated answer would have been false.
        detail = explanation.requesters[0]
        self.assertEqual(detail.episodes_watched_before_request, ["S01E01", "S01E02"])

    async def test_explain_requester_watch_reports_an_unreadable_server(self) -> None:
        requested_at = datetime(2026, 7, 1, tzinfo=UTC)
        snapshot = SeerrRequestSnapshot(
            requester_ids_by_key={(MediaType.MOVIE, 123): {"1:7"}},
            first_request_at_by_key_user={
                (MediaType.MOVIE, 123): {"1:7": requested_at}
            },
            requester_identity_keys_by_user_id={"1:7": {"alice"}},
            latest_active_request_at_by_key={},
        )
        async with self._sessionmaker() as db:
            movie = Movie(title="Movie", tmdb_id=123)
            # Configured but never synced.
            plex = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                enabled=True,
            )
            db.add_all([movie, plex])
            await db.flush()
            db.add(
                MovieVersion(
                    movie_id=movie.id,
                    service=Service.PLEX,
                    service_item_id="plex-item",
                    service_media_id="plex-media",
                    library_id="lib-1",
                    library_name="Movies",
                )
            )
            await db.commit()

        with (
            patch.object(cleanup_tasks.service_manager, "_seerr", SimpleNamespace()),
            patch.object(
                type(cleanup_tasks.seerr_snapshot_cache),
                "get_request_snapshot_state",
                new=AsyncMock(return_value=_snapshot_state(snapshot)),
            ),
        ):
            async with self._sessionmaker() as db:
                explanation = await explain_requester_watch(
                    db, media_type=MediaType.MOVIE, tmdb_id=123
                )

        self.assertIsNone(explanation.result)
        self.assertIn("Unknown", explanation.reason)
        self.assertEqual(explanation.unobservable_services, [Service.PLEX])

    async def test_scan_ends_notice_transaction_before_nested_provider_write(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(MediaType.MOVIE, min_size=1)
            config = ServiceConfig(
                service_type=Service.JELLYFIN,
                base_url="http://jellyfin",
                api_key="key",
                enabled=True,
            )
            notice = AdminNotice(
                kind="seerr_rule_skip",
                title="Old notice",
                message="Old notice",
                dedupe_key="seerr_rules_skipped",
            )
            db.add_all([rule, config, notice])
            await db.commit()
            config_id = config.id

        async def nested_provider_write(*_args, **_kwargs):
            async with self._sessionmaker() as provider_db:
                stored = await provider_db.get(ServiceConfig, config_id)
                assert stored is not None
                stored.extra_settings = {"provider_write_completed": True}
                await provider_db.commit()
            return cleanup_tasks._PlaybackRuleDataResult(snapshot=None)

        with (
            patch.object(
                cleanup_tasks,
                "_ensure_favorites_snapshot_if_enabled",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch.object(
                cleanup_tasks, "_load_arr_disk_space", new=AsyncMock(return_value=[])
            ),
            patch.object(
                cleanup_tasks, "_load_path_mappings", new=AsyncMock(return_value=[])
            ),
            patch.object(cleanup_tasks, "_refresh_arr_tags_for_rules", new=AsyncMock()),
            patch.object(
                cleanup_tasks, "_refresh_arr_monitoring_for_rules", new=AsyncMock()
            ),
            patch.object(
                cleanup_tasks,
                "_activate_seerr_request_resolver_for_rules",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch.object(
                cleanup_tasks,
                "_activate_sonarr_rule_data_for_rules",
                new=AsyncMock(
                    return_value=cleanup_tasks._SonarrRuleDataResult(set(), set())
                ),
            ),
            patch.object(
                cleanup_tasks,
                "_activate_playback_history_for_rules",
                new=nested_provider_write,
            ),
            patch.object(
                cleanup_tasks,
                "_reconcile_rule_managed_protections",
                new=AsyncMock(return_value=(0, 0, 0)),
            ),
            patch.object(
                cleanup_tasks, "_process_media", new=AsyncMock(return_value=(0, 0, 0))
            ),
            patch.object(
                cleanup_tasks, "_sync_leaving_soon_collections", new=AsyncMock()
            ),
        ):
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)

        self.assertEqual(result, (0, 0, 0))
        async with self._sessionmaker() as db:
            stored = await db.get(ServiceConfig, config_id)
            self.assertIsNotNone(stored)
            assert stored is not None
            self.assertEqual(stored.extra_settings, {"provider_write_completed": True})
            stored_notice = (
                await db.execute(
                    select(AdminNotice).where(
                        AdminNotice.dedupe_key == "seerr_rules_skipped"
                    )
                )
            ).scalar_one()
            self.assertFalse(stored_notice.is_active)

    async def _scan_with_playback_result(
        self, playback_result: object
    ) -> tuple[AsyncMock, AdminNotice | None]:
        async with self._sessionmaker() as db:
            rule = _make_rule(MediaType.MOVIE, min_size=1)
            rule.definition = {
                "version": 1,
                "root": {
                    "type": "group",
                    "op": "or",
                    "children": [
                        {
                            "type": "condition",
                            "field": "playback.play_count",
                            "operator": "less_than",
                            "value": 6,
                        },
                        {
                            "type": "condition",
                            "field": "watch.view_count",
                            "operator": "less_than",
                            "value": 6,
                        },
                    ],
                },
            }
            db.add(rule)
            await db.commit()

        process_media = AsyncMock(return_value=(0, 0, 0))
        with (
            patch.object(
                cleanup_tasks,
                "_ensure_favorites_snapshot_if_enabled",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch.object(
                cleanup_tasks, "_load_arr_disk_space", new=AsyncMock(return_value=[])
            ),
            patch.object(
                cleanup_tasks, "_load_path_mappings", new=AsyncMock(return_value=[])
            ),
            patch.object(cleanup_tasks, "_refresh_arr_tags_for_rules", new=AsyncMock()),
            patch.object(
                cleanup_tasks, "_refresh_arr_monitoring_for_rules", new=AsyncMock()
            ),
            patch.object(
                cleanup_tasks,
                "_activate_seerr_request_resolver_for_rules",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch.object(
                cleanup_tasks,
                "_activate_sonarr_rule_data_for_rules",
                new=AsyncMock(
                    return_value=cleanup_tasks._SonarrRuleDataResult(set(), set())
                ),
            ),
            patch.object(
                cleanup_tasks,
                "_activate_playback_history_for_rules",
                new=AsyncMock(return_value=playback_result),
            ),
            patch.object(
                cleanup_tasks,
                "_reconcile_rule_managed_protections",
                new=AsyncMock(return_value=(0, 0, 0)),
            ),
            patch.object(cleanup_tasks, "_process_media", new=process_media),
            patch.object(
                cleanup_tasks, "_sync_leaving_soon_collections", new=AsyncMock()
            ),
        ):
            async with self._sessionmaker() as db:
                await _scan_with_db(db)

        async with self._sessionmaker() as db:
            notice = (
                await db.execute(
                    select(AdminNotice).where(
                        AdminNotice.dedupe_key == "playback_rule_data_unavailable"
                    )
                )
            ).scalar_one_or_none()
        return process_media, notice

    async def test_scan_runs_playback_rules_when_only_some_targets_unobservable(
        self,
    ) -> None:
        process_media, notice = await self._scan_with_playback_result(
            cleanup_tasks._PlaybackRuleDataResult(
                snapshot=None,
                unavailable_count=11,
                error="Some media targets are not observable",
            )
        )

        process_media.assert_awaited_once()
        self.assertEqual(len(process_media.await_args.args[1]), 1)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertTrue(notice.is_active)

    async def test_scan_skips_playback_rules_when_provider_data_unverified(
        self,
    ) -> None:
        process_media, notice = await self._scan_with_playback_result(
            cleanup_tasks._PlaybackRuleDataResult(
                snapshot=None,
                unavailable_count=11,
                error="Tautulli unreachable",
                blocking=True,
            )
        )

        process_media.assert_not_awaited()
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertTrue(notice.is_active)

    async def test_automated_protection_wins_over_matching_candidate(self) -> None:
        async with self._sessionmaker() as db:
            protection_rule = _make_rule(MediaType.MOVIE, min_size=1)
            protection_rule.name = "Protect large movies"
            protection_rule.action = {"outcome": "protect"}
            candidate_rule = _make_rule(MediaType.MOVIE, min_size=1)
            candidate_rule.name = "Delete large movies"
            movie = Movie(title="Protected Movie", tmdb_id=10001, size=1024)
            db.add_all([protection_rule, candidate_rule, movie])
            await db.flush()
            version = _make_movie_version(
                service_media_id="protected-version",
                service_item_id="protected-item",
            )
            version.movie_id = movie.id
            version.size = 1024
            db.add(version)
            await db.commit()

        async with self._sessionmaker() as db:
            result = await _scan_with_db(db)
            self.assertEqual(result, (0, 0, 0))
            candidates = (await db.execute(select(ReclaimCandidate))).scalars().all()
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(ProtectedMedia.source == "rule")
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(candidates, [])
            self.assertEqual(len(protections), 1)
            self.assertEqual(protections[0].source_rule_id, protection_rule.id)

    async def test_automated_protection_respects_library_scope(self) -> None:
        async with self._sessionmaker() as db:
            protection_rule = _make_rule(
                MediaType.MOVIE,
                library_ids=["protected-library"],
                min_size=1,
            )
            protection_rule.action = {"outcome": "protect"}
            protected_movie = Movie(
                title="Protected Library Movie",
                tmdb_id=10006,
                size=1024,
            )
            other_movie = Movie(
                title="Other Library Movie",
                tmdb_id=10007,
                size=1024,
            )
            db.add_all([protection_rule, protected_movie, other_movie])
            await db.flush()

            protected_version = _make_movie_version(
                service_media_id="protected-library-version",
                service_item_id="protected-library-item",
                library_id="protected-library",
            )
            protected_version.movie_id = protected_movie.id
            protected_version.size = 1024
            other_version = _make_movie_version(
                service_media_id="other-library-version",
                service_item_id="other-library-item",
                library_id="other-library",
            )
            other_version.movie_id = other_movie.id
            other_version.size = 1024
            db.add_all([protected_version, other_version])
            await db.commit()
            protected_version_id = protected_version.id

        async with self._sessionmaker() as db:
            await _scan_with_db(db)
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(ProtectedMedia.source == "rule")
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(protections), 1)
            self.assertEqual(
                protections[0].movie_version_id,
                protected_version_id,
            )

    async def test_rule_reconciliation_preserves_manual_protection(self) -> None:
        async with self._sessionmaker() as db:
            user = User(username="admin", password_hash="x")
            rule = _make_rule(MediaType.SERIES, min_size=1)
            rule.action = {"outcome": "protect"}
            series = Series(title="Protected Series", tmdb_id=10002, size=1024)
            db.add_all([user, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    ProtectedMedia(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        protected_by_user_id=user.id,
                        source="manual",
                        reason="Keep manually",
                    ),
                ]
            )
            await db.commit()
            series_id = series.id

        async with self._sessionmaker() as db:
            await _scan_with_db(db)
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(
                            ProtectedMedia.series_id == series_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(
                {entry.source for entry in protections}, {"manual", "rule"}
            )

            series = await db.get(Series, series_id)
            self.assertIsNotNone(series)
            assert series is not None
            series.size = 0
            await db.commit()

        async with self._sessionmaker() as db:
            await _scan_with_db(db)
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(
                            ProtectedMedia.series_id == series_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(protections), 1)
            self.assertEqual(protections[0].source, "manual")

    async def test_multiple_protection_rules_create_separate_entries(self) -> None:
        async with self._sessionmaker() as db:
            first_rule = _make_rule(MediaType.SERIES, min_size=1)
            first_rule.name = "Protect one"
            first_rule.action = {"outcome": "protect"}
            second_rule = _make_rule(MediaType.SERIES, min_size=1)
            second_rule.name = "Protect two"
            second_rule.action = {"outcome": "protect"}
            series = Series(title="Twice Protected", tmdb_id=10003, size=1024)
            db.add_all([first_rule, second_rule, series])
            await db.flush()
            db.add(_make_physical_season(series.id))
            await db.commit()

        async with self._sessionmaker() as db:
            await _scan_with_db(db)
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(ProtectedMedia.source == "rule")
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(protections), 2)
            self.assertEqual(
                {entry.source_rule_id for entry in protections},
                {first_rule.id, second_rule.id},
            )

    async def test_skipped_protection_rule_can_preserve_existing_entries(self) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(MediaType.SERIES, min_size=1)
            rule.action = {"outcome": "protect"}
            series = Series(title="Preserved Series", tmdb_id=10004, size=1024)
            db.add_all([rule, series])
            await db.flush()
            db.add(
                ProtectedMedia(
                    media_type=MediaType.SERIES,
                    series_id=series.id,
                    protected_by_user_id=None,
                    source="rule",
                    source_rule_id=rule.id,
                    reason="Existing managed protection",
                )
            )
            await db.commit()
            rule_id = rule.id

        async with self._sessionmaker() as db:
            result = await _reconcile_rule_managed_protections(
                db,
                [],
                preserve_rule_ids={rule_id},
            )
            self.assertEqual(result, (0, 0, 0))
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(ProtectedMedia.source == "rule")
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(protections), 1)

    async def test_protection_preview_includes_already_protected_media(self) -> None:
        async with self._sessionmaker() as db:
            user = User(username="admin", password_hash="x")
            rule = _make_rule(MediaType.SERIES, min_size=1)
            rule.action = {"outcome": "protect"}
            series = Series(title="Preview Protected", tmdb_id=10005, size=1024)
            db.add_all([user, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    ProtectedMedia(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        protected_by_user_id=user.id,
                        reason="Manual protection",
                    ),
                ]
            )
            await db.commit()
            series_id = series.id

        async with self._sessionmaker() as db:
            rule = (await db.execute(select(ReclaimRule))).scalar_one()
            result = await collect_rule_preview_matches_with_metadata(db, [rule])
            self.assertEqual([match.series_id for match in result.matches], [series_id])
            self.assertEqual(result.metadata.skipped_protected_count, 0)

    async def test_match_only_preview_includes_already_protected_media(self) -> None:
        async with self._sessionmaker() as db:
            user = User(username="admin", password_hash="x")
            rule = _make_rule(MediaType.SERIES, min_size=1)
            rule.action = {"outcome": "match"}
            series = Series(title="Preview Match", tmdb_id=10008, size=1024)
            db.add_all([user, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    ProtectedMedia(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        protected_by_user_id=user.id,
                        reason="Manual protection",
                    ),
                ]
            )
            await db.commit()
            series_id = series.id

        async with self._sessionmaker() as db:
            rule = (await db.execute(select(ReclaimRule))).scalar_one()
            result = await collect_rule_preview_matches_with_metadata(db, [rule])
            self.assertEqual([match.series_id for match in result.matches], [series_id])
            self.assertEqual(result.metadata.skipped_protected_count, 0)

    async def test_scan_ignores_match_only_rules(self) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(MediaType.MOVIE, min_size=1)
            rule.action = {"outcome": "match", "tag_enabled": True}
            movie = Movie(title="Matched Movie", tmdb_id=10009, size=1024)
            db.add_all([rule, movie])
            await db.flush()
            version = _make_movie_version(
                service_media_id="match-version",
                service_item_id="match-item",
            )
            version.movie_id = movie.id
            version.size = 1024
            db.add(version)
            await db.commit()

        async with self._sessionmaker() as db:
            with patch(
                "backend.tasks.cleanup._refresh_arr_tags_for_rules",
                new=AsyncMock(),
            ) as refresh_tags:
                result = await _scan_with_db(db)
            # a scan with only match-only rules behaves as if no rules exist
            self.assertIsNone(result)
            refresh_tags.assert_not_awaited()
            self.assertEqual(
                (await db.execute(select(ReclaimCandidate))).scalars().all(), []
            )
            self.assertEqual(
                (await db.execute(select(ProtectedMedia))).scalars().all(), []
            )

    async def test_sonarr_rule_fetches_only_latest_regular_season(self) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-latest",
                api_key="x",
                name="sonarr-latest",
                enabled=True,
            )
            rule = _make_multi_condition_rule(
                name="latest-season-state",
                media_type=MediaType.SERIES,
                target_scope="series",
                conditions=[
                    {
                        "type": "condition",
                        "field": "sonarr.latest_season_has_unaired_episodes",
                        "operator": "is_true",
                    },
                    {
                        "type": "condition",
                        "field": "sonarr.latest_season_has_finale",
                        "operator": "is_true",
                    },
                ],
            )
            series = Series(title="Latest Season", tmdb_id=11001, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=501,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id
            series_id = series.id

        future = datetime.now(UTC) + timedelta(days=7)
        fake_client = _SonarrEpisodeStateClientFake(
            series=[
                SimpleNamespace(
                    id=501,
                    seasons=[
                        SimpleNamespace(season_number=0, statistics={}),
                        SimpleNamespace(season_number=1, statistics={}),
                        SimpleNamespace(season_number=2, statistics={}),
                    ],
                )
            ],
            episodes={
                (501, 2): [
                    {
                        "seasonNumber": 2,
                        "episodeNumber": 1,
                        "airDateUtc": future.isoformat(),
                        "finaleType": "season",
                    }
                ]
            },
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                result = await collect_rule_preview_matches_with_metadata(db, [rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(fake_client.episode_calls, [(501, 2)])
        self.assertEqual([match.series_id for match in result.matches], [series_id])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 0)

    async def test_sonarr_season_air_rule_fetches_whole_series_once(self) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-season-air",
                api_key="x",
                name="sonarr-season-air",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="finished-seasons",
                media_type=MediaType.SERIES,
                target_scope="season",
                field="sonarr.season_finished_airing",
                operator="is_true",
            )
            series = Series(title="Season Air", tmdb_id=11010, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            season_1 = _make_physical_season(series.id, 1)
            season_2 = _make_physical_season(series.id, 2)
            db.add_all(
                [
                    season_1,
                    season_2,
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=510,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id
            season_1_id = season_1.id

        past = datetime.now(UTC) - timedelta(days=30)
        future = datetime.now(UTC) + timedelta(days=7)
        fake_client = _SonarrEpisodeStateClientFake(
            series=[SimpleNamespace(id=510, seasons=[])],
            episodes={
                (510, 1): [
                    {
                        "seasonNumber": 1,
                        "airDateUtc": past.isoformat(),
                        "finaleType": "season",
                    }
                ],
                (510, 2): [
                    {"seasonNumber": 2, "airDateUtc": past.isoformat()},
                    {"seasonNumber": 2, "airDateUtc": future.isoformat()},
                ],
            },
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                # episode ordering is covered elsewhere; this test is about
                # which season matches
                with patch.object(
                    cleanup_tasks.EpisodeOrderingSnapshot,
                    "check_series",
                    new=AsyncMock(return_value=None),
                ):
                    result = await collect_rule_preview_matches_with_metadata(
                        db, [rule]
                    )
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(fake_client.episode_calls, [(510, None)])
        self.assertEqual([match.season_id for match in result.matches], [season_1_id])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 0)

    async def test_sonarr_season_air_failure_reports_unavailable(self) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-season-air-fail",
                api_key="x",
                name="sonarr-season-air-fail",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="airing-seasons",
                media_type=MediaType.SERIES,
                target_scope="season",
                field="sonarr.season_has_unaired_episodes",
                operator="is_false",
            )
            series = Series(title="Season Air Fail", tmdb_id=11011, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id, 1),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=511,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id

        fake_client = _SonarrEpisodeStateClientFake(
            series=[SimpleNamespace(id=511, seasons=[])],
            fail_episodes=True,
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                with patch.object(
                    cleanup_tasks.EpisodeOrderingSnapshot,
                    "check_series",
                    new=AsyncMock(return_value=None),
                ):
                    result = await collect_rule_preview_matches_with_metadata(
                        db, [rule]
                    )
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(result.matches, [])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 1)

    async def test_season_finale_preview_uses_file_status_and_first_import(
        self,
    ) -> None:
        downloaded = _make_single_condition_rule(
            name="downloaded-finale",
            media_type=MediaType.SERIES,
            target_scope=TARGET_SEASON,
            field="sonarr.season_finale_downloaded",
            operator="is_true",
        )
        aged = _make_single_condition_rule(
            name="old-finale-import",
            media_type=MediaType.SERIES,
            target_scope=TARGET_SEASON,
            field="sonarr.days_since_season_finale_imported",
            operator="greater_than",
            value=90,
        )
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-finale",
                api_key="x",
                name="sonarr-finale",
                enabled=True,
            )
            series = Series(title="Finale", tmdb_id=11012, size=1024)
            other_series = Series(title="Other Finale", tmdb_id=11013, size=1024)
            db.add_all([config, series, other_series, downloaded, aged])
            await db.flush()
            seasons = [_make_physical_season(series.id, i) for i in range(1, 4)]
            other_season = _make_physical_season(other_series.id)
            db.add_all([*seasons, other_season])
            db.add_all(
                SeriesArrRef(
                    series_id=row.id,
                    service_config_id=config.id,
                    arr_series_id=arr_id,
                    tmdb_id=row.tmdb_id,
                )
                for row, arr_id in [(series, 512), (other_series, 513)]
            )
            await db.commit()
            config_id = config.id
            downloaded_id, missing_id, recent_id = [season.id for season in seasons]
            fallback_id = other_season.id

        now = datetime.now(UTC)
        old = now - timedelta(days=120)
        recent = now - timedelta(days=5)
        fake_client = _SonarrEpisodeStateClientFake(
            series=[SimpleNamespace(id=arr_id, seasons=[]) for arr_id in (512, 513)],
            episodes={
                (512, 1): [
                    {
                        "id": 1,
                        "seasonNumber": 1,
                        "finaleType": "season",
                        "hasFile": True,
                        "episodeFile": {"dateAdded": recent.isoformat()},
                    },
                ],
                (512, 2): [
                    {
                        "id": 2,
                        "seasonNumber": 2,
                        "finaleType": "season",
                        "hasFile": False,
                    },
                    {"id": 3, "seasonNumber": 2, "hasFile": True},
                ],
                (512, 3): [
                    {
                        "id": 4,
                        "seasonNumber": 3,
                        "finaleType": "series",
                        "hasFile": True,
                    },
                ],
                (513, 1): [
                    {
                        "id": 5,
                        "seasonNumber": 1,
                        "finaleType": "season",
                        "hasFile": True,
                        "episodeFile": {"dateAdded": old.isoformat()},
                    },
                ],
            },
        )
        fake_client.get_episode_first_import_dates.return_value = {
            1: old,
            2: old,
            3: old,
            4: recent,
        }
        with (
            patch.object(
                cleanup_tasks.service_manager,
                "_sonarr_clients",
                {config_id: fake_client},
            ),
            patch.object(cleanup_tasks.service_manager, "_sonarr", None),
            patch.object(
                cleanup_tasks.EpisodeOrderingSnapshot,
                "check_series",
                new=AsyncMock(return_value=None),
            ),
        ):
            async with self._sessionmaker() as db:
                rules = {
                    rule.name: rule
                    for rule in (await db.execute(select(ReclaimRule))).scalars()
                }
                status = await collect_rule_preview_matches_with_metadata(
                    db, [rules[downloaded.name]]
                )
                self.assertEqual(fake_client.episode_file_requests, [])
                fake_client.get_episode_first_import_dates.assert_not_awaited()
                age = await collect_rule_preview_matches_with_metadata(
                    db, [rules[aged.name]]
                )
                fake_client.get_episode_first_import_dates.assert_awaited_once()
                self.assertCountEqual(fake_client.episode_file_requests, [512, 513])

                fake_client.get_episode_first_import_dates.side_effect = RuntimeError(
                    "history unavailable"
                )
                unavailable = await collect_rule_preview_matches_with_metadata(
                    db, [rules[aged.name]]
                )

        self.assertCountEqual(
            [match.season_id for match in status.matches],
            [downloaded_id, recent_id, fallback_id],
        )
        self.assertCountEqual(
            [match.season_id for match in age.matches], [downloaded_id, fallback_id]
        )
        self.assertEqual(age.metadata.sonarr_unavailable_count, 0)
        self.assertNotIn(missing_id, [match.season_id for match in age.matches])
        self.assertEqual(unavailable.matches, [])
        self.assertEqual(unavailable.metadata.sonarr_unavailable_count, 2)

    async def test_sonarr_status_rule_uses_bulk_series_without_episode_fetch(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-status",
                api_key="x",
                name="sonarr-status",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="ended-series",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="sonarr.series_status",
                operator="equals",
                value="ended",
            )
            series = Series(title="Ended Series", tmdb_id=11101, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=601,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id
            series_id = series.id

        fake_client = _SonarrEpisodeStateClientFake(
            series=[SimpleNamespace(id=601, status="ended", seasons=[])]
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                result = await collect_rule_preview_matches_with_metadata(db, [rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual([match.series_id for match in result.matches], [series_id])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 0)
        self.assertEqual(fake_client.series_calls, 1)
        self.assertEqual(fake_client.episode_calls, [])

    async def test_sonarr_status_conflict_fails_closed(self) -> None:
        async with self._sessionmaker() as db:
            configs = [
                ServiceConfig(
                    service_type=Service.SONARR,
                    base_url=f"http://sonarr-status-{index}",
                    api_key="x",
                    name=f"sonarr-status-{index}",
                    enabled=True,
                )
                for index in (1, 2)
            ]
            rule = _make_single_condition_rule(
                name="status-conflict",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="sonarr.series_status",
                operator="not_equals",
                value="deleted",
            )
            series = Series(title="Conflicting Series", tmdb_id=11102, size=1024)
            db.add_all([*configs, rule, series])
            await db.flush()
            for config, arr_series_id in zip(configs, (602, 603), strict=True):
                db.add(
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=arr_series_id,
                        tmdb_id=series.tmdb_id,
                    )
                )
            await db.commit()
            config_ids = [config.id for config in configs]

        clients = {
            config_ids[0]: _SonarrEpisodeStateClientFake(
                series=[SimpleNamespace(id=602, status="ended", seasons=[])]
            ),
            config_ids[1]: _SonarrEpisodeStateClientFake(
                series=[SimpleNamespace(id=603, status="continuing", seasons=[])]
            ),
        }
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = clients  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                result = await collect_rule_preview_matches_with_metadata(db, [rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(result.matches, [])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 1)
        self.assertTrue(all(client.episode_calls == [] for client in clients.values()))

    async def test_sonarr_next_airing_proves_unaired_without_episode_fetch(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-next-airing",
                api_key="x",
                name="sonarr-next-airing",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="has-unaired",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="sonarr.latest_season_has_unaired_episodes",
                operator="is_true",
            )
            series = Series(title="Next Airing", tmdb_id=11002, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=502,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id

        fake_client = _SonarrEpisodeStateClientFake(
            series=[
                SimpleNamespace(
                    id=502,
                    seasons=[
                        SimpleNamespace(
                            season_number=3,
                            statistics={
                                "nextAiring": (
                                    datetime.now(UTC) + timedelta(days=2)
                                ).isoformat()
                            },
                        )
                    ],
                )
            ]
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                result = await collect_rule_preview_matches_with_metadata(db, [rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(len(result.matches), 1)
        self.assertEqual(fake_client.episode_calls, [])

    async def test_sonarr_rule_refreshes_share_one_bulk_series_snapshot(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-shared-snapshot",
                api_key="x",
                name="sonarr-shared-snapshot",
                enabled=True,
            )
            rule = _make_multi_condition_rule(
                name="shared-sonarr-snapshot",
                media_type=MediaType.SERIES,
                target_scope="series",
                conditions=[
                    {
                        "type": "condition",
                        "field": "arr.tags",
                        "operator": "contains_any",
                        "value": ["keep"],
                    },
                    {
                        "type": "condition",
                        "field": "arr.monitored",
                        "operator": "is_true",
                    },
                    {
                        "type": "condition",
                        "field": "sonarr.latest_season_has_finale",
                        "operator": "is_true",
                    },
                ],
            )
            series = Series(title="Shared Snapshot", tmdb_id=11005, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=505,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id
            series_id = series.id

        fake_client = _SonarrSharedRuleDataClientFake(
            series=[
                SimpleNamespace(
                    id=505,
                    monitored=True,
                    tags=[1],
                    seasons=[
                        SimpleNamespace(
                            season_number=1,
                            monitored=True,
                            statistics={},
                        )
                    ],
                )
            ],
            tags=[SimpleNamespace(id=1, label="keep")],
            episodes={
                (505, 1): [
                    {
                        "seasonNumber": 1,
                        "episodeNumber": 10,
                        "airDateUtc": datetime.now(UTC).isoformat(),
                        "finaleType": "season",
                    }
                ]
            },
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                    result = await collect_rule_preview_matches_with_metadata(
                        db, [rule]
                    )
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(fake_client.series_calls, 1)
        self.assertEqual(fake_client.episode_calls, [(505, 1)])
        self.assertEqual([match.series_id for match in result.matches], [series_id])

    async def test_sonarr_rule_skips_fetch_when_local_or_branch_matches(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-local-branch",
                api_key="x",
                name="sonarr-local-branch",
                enabled=True,
            )
            rule = _make_multi_condition_rule(
                name="local-or-sonarr",
                media_type=MediaType.SERIES,
                target_scope="series",
                conditions=[
                    {
                        "type": "condition",
                        "field": "media.size",
                        "operator": "greater_than",
                        "value": 1,
                    },
                    {
                        "type": "condition",
                        "field": "sonarr.latest_season_has_finale",
                        "operator": "is_true",
                    },
                ],
            )
            rule.definition["root"]["op"] = "or"  # pyright: ignore[reportOptionalSubscript]
            series = Series(title="Local Match", tmdb_id=11003, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id),
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=503,
                        tmdb_id=series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = config.id

        fake_client = _SonarrEpisodeStateClientFake(
            series=[
                SimpleNamespace(
                    id=503,
                    seasons=[SimpleNamespace(season_number=1, statistics={})],
                )
            ]
        )
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                result = await collect_rule_preview_matches_with_metadata(db, [rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        self.assertEqual(len(result.matches), 1)
        self.assertEqual(fake_client.episode_calls, [])
        self.assertEqual(result.metadata.sonarr_unavailable_count, 0)

    async def test_sonarr_failure_preserves_affected_managed_protection(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-failure",
                api_key="x",
                name="sonarr-failure",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="protect-unfinished",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="sonarr.latest_season_has_finale",
                operator="is_false",
            )
            rule.action = {"outcome": "protect"}
            series = Series(title="Preserve on Failure", tmdb_id=11004, size=1024)
            db.add_all([config, rule, series])
            await db.flush()
            db.add_all(
                [
                    SeriesArrRef(
                        series_id=series.id,
                        service_config_id=config.id,
                        arr_series_id=504,
                        tmdb_id=series.tmdb_id,
                    ),
                    ProtectedMedia(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        protected_by_user_id=None,
                        source="rule",
                        source_rule_id=rule.id,
                        reason="Existing Sonarr protection",
                    ),
                ]
            )
            await db.commit()
            config_id = config.id
            series_id = series.id

        fake_client = _SonarrEpisodeStateClientFake(fail_series=True)
        previous_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {
            config_id: fake_client  # pyright: ignore[reportAttributeAccessIssue]
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            async with self._sessionmaker() as db:
                await _scan_with_db(db)
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            protections = (
                (
                    await db.execute(
                        select(ProtectedMedia).where(
                            ProtectedMedia.series_id == series_id,
                            ProtectedMedia.source == "rule",
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(protections), 1)

    async def test_scan_movie_candidate_create_update_remove(self) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=1001, size=5 * 1024**3)
            db.add_all([rule, movie])
            await db.flush()

            version = _make_movie_version(
                service_media_id="mv-1",
                service_item_id="item-1",
            )
            version.movie_id = movie.id
            db.add(version)
            await db.flush()
            version_id = version.id
            await db.commit()
            movie_id = movie.id

        async with self._sessionmaker() as db:
            first = await _scan_with_db(db)
            self.assertIsNotNone(first)
            self.assertEqual(first, (1, 0, 0))

            candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.MOVIE
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].movie_id, movie_id)

        async with self._sessionmaker() as db:
            second = await _scan_with_db(db)
            self.assertIsNotNone(second)
            self.assertEqual(second, (0, 1, 0))

        async with self._sessionmaker() as db:
            movie = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            movie.size = 0
            await db.commit()

        async with self._sessionmaker() as db:
            third = await _scan_with_db(db)
            self.assertIsNotNone(third)
            self.assertEqual(third, (0, 0, 1))

            remaining = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.MOVIE
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(remaining, [])

    async def test_process_series_season_candidate_create_update_remove(self) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(
                MediaType.SERIES,
                target_scope="season",
                min_size=1,
                include_never_watched=True,
            )
            series = Series(title="Series", tmdb_id=2001, size=8 * 1024**3)
            db.add_all([rule, series])
            await db.flush()

            series_ref = _make_series_ref(
                service_id="series-1",
                library_id="lib-1",
                path="/media/series",
            )
            series_ref.series_id = series.id
            db.add(series_ref)

            season = Season(
                series_id=series.id,
                season_number=1,
                size=3 * 1024**3,
                path="/media/series/Season 01",
            )
            db.add(season)
            await db.commit()
            season_id = season.id

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            first = await _process_series_seasons(db, [rule])
            self.assertEqual(first, (1, 0, 0))

            season_candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.SERIES,
                            ReclaimCandidate.season_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(season_candidates), 1)
            self.assertEqual(season_candidates[0].season_id, season_id)

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            second = await _process_series_seasons(db, [rule])
            self.assertEqual(second, (0, 1, 0))

        async with self._sessionmaker() as db:
            season = (
                await db.execute(select(Season).where(Season.id == season_id))
            ).scalar_one()
            season.size = 0
            await db.commit()

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            third = await _process_series_seasons(db, [rule])
            self.assertEqual(third, (0, 0, 1))

            remaining_season_candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.SERIES,
                            ReclaimCandidate.season_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(remaining_season_candidates, [])

    async def test_process_series_episode_candidates_skip_protected_episode(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(
                MediaType.SERIES,
                target_scope="episode",
                min_size=1,
            )
            user = User(username="admin", password_hash="x")
            series = Series(title="Series", tmdb_id=2101, size=8 * 1024**3)
            db.add_all([rule, user, series])
            await db.flush()

            season = Season(
                series_id=series.id,
                season_number=1,
                size=4 * 1024**3,
                path="/media/series/Season 01",
            )
            db.add(season)
            await db.flush()

            protected_episode = Episode(
                season_id=season.id,
                episode_number=1,
                size=2 * 1024**3,
                path="/media/series/Season 01/S01E01.mkv",
            )
            unprotected_episode = Episode(
                season_id=season.id,
                episode_number=2,
                size=2 * 1024**3,
                path="/media/series/Season 01/S01E02.mkv",
            )
            db.add_all([protected_episode, unprotected_episode])
            await db.flush()

            db.add(
                ProtectedMedia(
                    media_type=MediaType.SERIES,
                    series_id=series.id,
                    season_id=season.id,
                    episode_id=protected_episode.id,
                    protected_by_user_id=user.id,
                    reason="protected",
                )
            )
            await db.commit()
            unprotected_episode_id = unprotected_episode.id

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            result = await _process_series_episodes(db, [rule])
            self.assertEqual(result, (1, 0, 0))

            candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.SERIES,
                            ReclaimCandidate.episode_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0].episode_id, unprotected_episode_id)

    async def test_process_series_episode_candidates_remove_stale_protected_episode(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(
                MediaType.SERIES,
                target_scope="episode",
                min_size=1,
            )
            user = User(username="admin", password_hash="x")
            series = Series(title="Series", tmdb_id=2201, size=8 * 1024**3)
            db.add_all([rule, user, series])
            await db.flush()

            season = Season(
                series_id=series.id,
                season_number=1,
                size=4 * 1024**3,
                path="/media/series/Season 01",
            )
            db.add(season)
            await db.flush()

            episode_one = Episode(
                season_id=season.id,
                episode_number=1,
                size=2 * 1024**3,
                path="/media/series/Season 01/S01E01.mkv",
            )
            episode_two = Episode(
                season_id=season.id,
                episode_number=2,
                size=2 * 1024**3,
                path="/media/series/Season 01/S01E02.mkv",
            )
            db.add_all([episode_one, episode_two])
            await db.commit()

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            first = await _process_series_episodes(db, [rule])
            self.assertEqual(first, (2, 0, 0))

        async with self._sessionmaker() as db:
            episode_one = (
                await db.execute(select(Episode).where(Episode.episode_number == 1))
            ).scalar_one()
            season = (
                await db.execute(
                    select(Season).where(Season.id == episode_one.season_id)
                )
            ).scalar_one()
            series = (
                await db.execute(select(Series).where(Series.id == season.series_id))
            ).scalar_one()
            user = (await db.execute(select(User))).scalar_one()
            db.add(
                ProtectedMedia(
                    media_type=MediaType.SERIES,
                    series_id=series.id,
                    season_id=season.id,
                    episode_id=episode_one.id,
                    protected_by_user_id=user.id,
                    reason="protected",
                )
            )
            await db.commit()

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.media_type == MediaType.SERIES
                    )
                )
            ).scalar_one()
            second = await _process_series_episodes(db, [rule])
            self.assertEqual(second, (0, 1, 1))

            remaining_candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.SERIES,
                            ReclaimCandidate.episode_id.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(len(remaining_candidates), 1)
            self.assertNotEqual(remaining_candidates[0].episode_id, episode_one.id)

    async def test_collect_rule_preview_matches_does_not_persist_candidates(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Preview Movie", tmdb_id=3001, size=6 * 1024**3)
            movie.tmdb_collection_id = 77
            movie.tmdb_collection_name = "Preview Collection"
            movie.tmdb_collection_checked = True
            db.add_all([rule, movie])
            await db.flush()

            version = _make_movie_version(
                service_media_id="preview-mv-1",
                service_item_id="preview-item-1",
                file_name="Preview.Movie.mkv",
                video_height=2160,
                video_resolution="2160p",
                video_hdr=True,
            )
            version.movie_id = movie.id
            db.add(version)
            await db.flush()
            version_id = version.id
            await db.commit()

        async with self._sessionmaker() as db:
            rule = (
                await db.execute(
                    select(ReclaimRule).where(ReclaimRule.media_type == MediaType.MOVIE)
                )
            ).scalar_one()
            matches = await collect_rule_preview_matches(db, [rule])

            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].movie_version_id, version_id)

            candidates = (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.media_type == MediaType.MOVIE
                        )
                    )
                )
                .scalars()
                .all()
            )
            self.assertEqual(candidates, [])

            preview_items = await build_rule_preview_items(db, matches)
            self.assertEqual(len(preview_items), 1)
            self.assertEqual(preview_items[0].media_title, "Preview Movie")
            self.assertEqual(preview_items[0].version_video_resolution, "2160p")
            self.assertEqual(preview_items[0].tmdb_collection_id, 77)
            self.assertEqual(
                preview_items[0].tmdb_collection_name, "Preview Collection"
            )
            self.assertTrue(preview_items[0].tmdb_in_collection)
            self.assertTrue(preview_items[0].reason_tokens)

    async def test_collect_rule_preview_matches_arr_tags_legacy_not_equals(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="not-garbage-series",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="not_equals",
                value="garbage",
            )
            untagged = Series(
                title="Untagged Preview Series",
                tmdb_id=3101,
                size=20 * 1024**3,
                arr_tags=[],
            )
            other_tag = Series(
                title="Other Tag Preview Series",
                tmdb_id=3102,
                size=20 * 1024**3,
                arr_tags=["rec-low-rated-barely-watched-ser"],
            )
            missing_size = Series(
                title="Missing Size Preview Series",
                tmdb_id=3104,
                arr_tags=[],
            )
            garbage = Series(
                title="Garbage Preview Series",
                tmdb_id=3103,
                size=20 * 1024**3,
                arr_tags=["garbage"],
            )
            db.add_all([rule, untagged, other_tag, missing_size, garbage])
            await db.flush()
            db.add_all(
                [
                    _make_physical_season(series.id)
                    for series in (untagged, other_tag, missing_size, garbage)
                ]
            )
            await db.flush()

            matches = await collect_rule_preview_matches(db, [rule])

            matched_series_ids = {match.series_id for match in matches}
            self.assertEqual(
                matched_series_ids, {untagged.id, other_tag.id, missing_size.id}
            )

    async def test_collect_rule_preview_matches_metadata_reports_exclusions(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                favorites_ignore_enabled=True,
                favorites_protect_all_users=True,
                favorites_usernames=["mason"],
            )
            user = User(username="admin", password_hash="x")
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex-a",
                api_key="x",
                name="plex-a",
                enabled=True,
            )
            rule = _make_single_condition_rule(
                name="not-garbage-series",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="not_contains_any",
                value=["garbage"],
            )
            matched = Series(title="Matched Series", tmdb_id=3201, size=20 * 1024**3)
            favorite = Series(title="Favorite Series", tmdb_id=3202, size=20 * 1024**3)
            protected = Series(
                title="Protected Series", tmdb_id=3203, size=20 * 1024**3
            )
            garbage = Series(
                title="Garbage Series",
                tmdb_id=3204,
                size=20 * 1024**3,
                arr_tags=["garbage"],
            )
            db.add_all(
                [
                    settings,
                    user,
                    plex_config,
                    rule,
                    matched,
                    favorite,
                    protected,
                    garbage,
                ]
            )
            await db.flush()
            db.add_all(
                [
                    *[
                        _make_physical_season(series.id)
                        for series in (matched, favorite, protected, garbage)
                    ],
                    MediaFavorite(
                        media_type=MediaType.SERIES,
                        tmdb_id=favorite.tmdb_id,
                        username="mason",
                        username_normalized="mason",
                        source_service=Service.PLEX,
                        source_service_config_id=plex_config.id,
                    ),
                    ProtectedMedia(
                        media_type=MediaType.SERIES,
                        series_id=protected.id,
                        protected_by_user_id=user.id,
                        reason="protected",
                    ),
                ]
            )
            await db.commit()

            with patch.object(
                cleanup_tasks,
                "_ensure_favorites_snapshot_if_enabled",
                new=AsyncMock(return_value=(True, None)),
            ):
                result = await collect_rule_preview_matches_with_metadata(db, [rule])

            self.assertEqual(len(result.matches), 1)
            self.assertEqual(result.matches[0].series_id, matched.id)
            self.assertEqual(result.metadata.source_media_count, 4)
            self.assertEqual(result.metadata.skipped_favorites_count, 1)
            self.assertEqual(result.metadata.skipped_protected_count, 1)
            self.assertEqual(result.metadata.matched_count, 1)

    async def test_refresh_arr_tags_for_rules_uses_sonarr_series_and_tag_catalog(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="sonarr-tag-rule",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="contains_any",
                value=["garbage"],
            )
            sonarr_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-a",
                api_key="x",
                name="sonarr-a",
                enabled=True,
            )
            tagged_series = Series(
                title="Tagged Series",
                tmdb_id=90001,
                arr_tags=["keep", "garbage"],
            )
            stale_series = Series(
                title="Stale Series",
                tmdb_id=90002,
                arr_tags=["keep2", "garbage"],
            )
            db.add_all([rule, sonarr_config, tagged_series, stale_series])
            await db.flush()
            db.add_all(
                [
                    SeriesArrRef(
                        series_id=tagged_series.id,
                        service_config_id=sonarr_config.id,
                        arr_series_id=1001,
                        tmdb_id=tagged_series.tmdb_id,
                    ),
                    SeriesArrRef(
                        series_id=stale_series.id,
                        service_config_id=sonarr_config.id,
                        arr_series_id=1002,
                        tmdb_id=stale_series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_id = sonarr_config.id
            tagged_series_id = tagged_series.id
            stale_series_id = stale_series.id

        fake_client = _SonarrTagRefreshClientFake(
            series=[
                SimpleNamespace(id=1001, tags=[1]),
                SimpleNamespace(id=1002, tags=[]),
            ],
            tags=[SimpleNamespace(id=1, label="garbage")],
        )
        previous_sonarr_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_sonarr_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            refreshed_tagged = (
                await db.execute(select(Series).where(Series.id == tagged_series_id))
            ).scalar_one()
            refreshed_stale = (
                await db.execute(select(Series).where(Series.id == stale_series_id))
            ).scalar_one()

            self.assertEqual(refreshed_tagged.arr_tags, ["garbage", "keep"])
            self.assertEqual(refreshed_stale.arr_tags, ["keep2"])

    async def test_refresh_arr_tags_for_rules_preserves_failed_sonarr_config_rows(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="sonarr-tag-rule-failure",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="contains_any",
                value=["garbage"],
            )
            good_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-good",
                api_key="x",
                name="sonarr-good",
                enabled=True,
            )
            bad_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-bad",
                api_key="x",
                name="sonarr-bad",
                enabled=True,
            )
            good_series = Series(
                title="Good Config Series",
                tmdb_id=91001,
                arr_tags=["keep", "garbage"],
            )
            bad_series = Series(
                title="Bad Config Series",
                tmdb_id=91002,
                arr_tags=["keepbad", "garbage"],
            )
            db.add_all([rule, good_config, bad_config, good_series, bad_series])
            await db.flush()
            db.add_all(
                [
                    SeriesArrRef(
                        series_id=good_series.id,
                        service_config_id=good_config.id,
                        arr_series_id=2001,
                        tmdb_id=good_series.tmdb_id,
                    ),
                    SeriesArrRef(
                        series_id=bad_series.id,
                        service_config_id=bad_config.id,
                        arr_series_id=3001,
                        tmdb_id=bad_series.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            good_config_id = good_config.id
            bad_config_id = bad_config.id
            good_series_id = good_series.id
            bad_series_id = bad_series.id

        good_client = _SonarrTagRefreshClientFake(
            series=[SimpleNamespace(id=2001, tags=[])],
            tags=[SimpleNamespace(id=1, label="garbage")],
        )
        bad_client = _SonarrTagRefreshClientFake(fail=True)
        previous_sonarr_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {  # pyright: ignore[reportAttributeAccessIssue]
            good_config_id: good_client,
            bad_config_id: bad_client,
        }
        cleanup_tasks.service_manager._sonarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_sonarr_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            refreshed_good = (
                await db.execute(select(Series).where(Series.id == good_series_id))
            ).scalar_one()
            unchanged_bad = (
                await db.execute(select(Series).where(Series.id == bad_series_id))
            ).scalar_one()

            self.assertEqual(refreshed_good.arr_tags, ["keep"])
            self.assertEqual(unchanged_bad.arr_tags, ["keepbad", "garbage"])

    async def test_refresh_arr_tags_for_rules_preserves_failed_radarr_config_rows(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-tag-rule-failure",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="contains_any",
                value=["garbage"],
            )
            good_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-good",
                api_key="x",
                name="radarr-good",
                enabled=True,
            )
            bad_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-bad",
                api_key="x",
                name="radarr-bad",
                enabled=True,
            )
            good_movie = Movie(
                title="Good Config Movie",
                tmdb_id=92001,
                arr_tags=["keep", "garbage"],
            )
            bad_movie = Movie(
                title="Bad Config Movie",
                tmdb_id=92002,
                arr_tags=["keepbad", "garbage"],
            )
            db.add_all([rule, good_config, bad_config, good_movie, bad_movie])
            await db.flush()
            db.add_all(
                [
                    MovieArrRef(
                        movie_id=good_movie.id,
                        service_config_id=good_config.id,
                        arr_movie_id=4001,
                        tmdb_id=good_movie.tmdb_id,
                    ),
                    MovieArrRef(
                        movie_id=bad_movie.id,
                        service_config_id=bad_config.id,
                        arr_movie_id=5001,
                        tmdb_id=bad_movie.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            good_config_id = good_config.id
            bad_config_id = bad_config.id
            good_movie_id = good_movie.id
            bad_movie_id = bad_movie.id

        good_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=4001, tags=[])],
            tags=[SimpleNamespace(id=1, label="garbage")],
        )
        bad_client = _RadarrTagRefreshClientFake(fail=True)
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {  # pyright: ignore[reportAttributeAccessIssue]
            good_config_id: good_client,
            bad_config_id: bad_client,
        }
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed_good = (
                await db.execute(select(Movie).where(Movie.id == good_movie_id))
            ).scalar_one()
            unchanged_bad = (
                await db.execute(select(Movie).where(Movie.id == bad_movie_id))
            ).scalar_one()

            self.assertEqual(refreshed_good.arr_tags, ["keep"])
            self.assertEqual(unchanged_bad.arr_tags, ["keepbad", "garbage"])

    async def test_scan_syncs_leaving_soon_collections_when_enabled(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5001, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5001",
                service_item_id="plex-item-5001",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(len(fake_plex.calls), 1)
        call = fake_plex.calls[0]
        self.assertEqual(call["movie_title"], "Leaving Soon [Movies]")
        self.assertEqual(call["series_title"], "Leaving Soon [Series]")
        self.assertEqual(call["movie_item_ids"], {"plex-item-5001"})
        self.assertEqual(call["series_item_ids"], set())
        self.assertEqual(fake_plex.delete_calls, [])

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {
                    str(plex_config_id): {
                        "movies": "Leaving Soon [Movies]",
                        "series": "Leaving Soon [Series]",
                    }
                },
            )

    async def test_scan_hands_configured_posters_to_the_sync(self) -> None:
        # Plex rebuilds these collections on every run, so the poster has to
        # travel with the sync or the artwork dies with the old collection
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
            )
            settings.leaving_soon_movie_poster_path = "movies.jpg"
            settings.leaving_soon_series_poster_path = "missing.jpg"
            settings.leaving_soon_series_thumb_path = "series-thumb.jpg"
            settings.leaving_soon_visible_on_home = True
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5011, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5011",
                service_item_id="plex-item-5011",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        poster_root = TemporaryDirectory()
        self.addCleanup(poster_root.cleanup)
        poster_dir = Path(poster_root.name)
        (poster_dir / "movies.jpg").write_bytes(b"movie-poster-bytes")
        (poster_dir / "series-thumb.jpg").write_bytes(b"series-thumb-bytes")

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            with patch.object(
                cleanup_tasks.settings, "collection_posters_dir", poster_dir
            ):
                async with self._sessionmaker() as db:
                    result = await _scan_with_db(db)
                    self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(len(fake_plex.calls), 1)
        call = fake_plex.calls[0]
        self.assertEqual(call["movie_poster"], b"movie-poster-bytes")
        # a poster whose file has gone missing degrades to no artwork rather
        # than failing the sync it was about to travel with
        self.assertIsNone(call["series_poster"])
        # thumbs travel alongside the posters, each read independently
        self.assertIsNone(call["movie_thumb"])
        self.assertEqual(call["series_thumb"], b"series-thumb-bytes")
        # Plex visibility is keyed to the rebuilt collection, so it travels too
        self.assertEqual(
            call["collection_visibility"], LeavingSoonVisibility(home=True)
        )

    async def test_scan_skips_leaving_soon_sync_when_disabled(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=False,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5002, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5002",
                service_item_id="plex-item-5002",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(fake_plex.calls, [])

    async def test_scan_cleans_leaving_soon_collections_when_disabled(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=False,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
                leaving_soon_last_success_titles={Service.PLEX.value: "Leaving Soon"},
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=50021, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-50021",
                service_item_id="plex-item-50021",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(fake_plex.calls, [])
        self.assertEqual(
            fake_plex.delete_calls,
            [("Leaving Soon [Movies]", "Leaving Soon [Series]")],
        )

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            self.assertEqual(settings.leaving_soon_last_success_titles, {})

    async def test_scan_keeps_leaving_soon_titles_when_disabled_cleanup_fails(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=False,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
                leaving_soon_last_success_titles={Service.PLEX.value: "Leaving Soon"},
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=50022, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-50022",
                service_item_id="plex-item-50022",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake(
            fail_delete_titles={"Leaving Soon [Movies]"}
        )
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(fake_plex.calls, [])
        self.assertEqual(
            fake_plex.delete_calls,
            [("Leaving Soon [Movies]", "Leaving Soon [Series]")],
        )

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            # nothing changed (delete failed), so the persisted value is
            # untouched - still the legacy {service_type: title} shape seeded
            # above, not eagerly migrated to {config_id: title}.
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {Service.PLEX.value: "Leaving Soon"},
            )

    async def test_scan_maps_season_candidates_to_series_leaving_soon_items(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Leaving Soon [Movies]",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
            )
            rule = _make_rule(
                MediaType.SERIES,
                target_scope="season",
                min_size=1,
                include_never_watched=True,
            )
            series = Series(title="Series", tmdb_id=5003, size=5 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, series, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            series_ref = _make_series_ref(
                service_id="plex-series-5003",
                library_id="lib-series",
                library_name="TV",
            )
            series_ref.series_id = series.id
            db.add(series_ref)
            db.add(
                Season(
                    series_id=series.id,
                    season_number=1,
                    size=2 * 1024**3,
                    path="/media/series/Season 01",
                )
            )
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(len(fake_plex.calls), 1)
        call = fake_plex.calls[0]
        self.assertEqual(call["movie_item_ids"], set())
        self.assertEqual(call["series_item_ids"], {"plex-series-5003"})

    async def test_scan_renames_using_last_success_title(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Latest Soon [Movies]",
                leaving_soon_series_collection_title="Latest Soon [Series]",
                leaving_soon_last_success_titles={Service.PLEX.value: "Leaving Soon"},
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5004, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5004",
                service_item_id="plex-item-5004",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(len(fake_plex.calls), 1)
        self.assertEqual(fake_plex.calls[0]["movie_title"], "Latest Soon [Movies]")
        self.assertEqual(fake_plex.calls[0]["series_title"], "Latest Soon [Series]")
        self.assertEqual(
            fake_plex.delete_calls,
            [("Leaving Soon [Movies]", "Leaving Soon [Series]")],
        )

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {
                    str(plex_config_id): {
                        "movies": "Latest Soon [Movies]",
                        "series": "Latest Soon [Series]",
                    }
                },
            )

    async def test_scan_renames_only_the_half_that_changed(self) -> None:
        """Renaming one collection must not disturb the other.

        Deleting and recreating an untouched collection would drop whatever
        artwork the user set on it, so only the renamed half is cleaned up.
        """
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Expiring Films",
                leaving_soon_series_collection_title="Leaving Soon [Series]",
                leaving_soon_last_success_titles={
                    Service.PLEX.value: "Leaving Soon",
                },
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5007, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5007",
                service_item_id="plex-item-5007",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake()
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        # only the movie half carries an old title to remove
        self.assertEqual(
            fake_plex.delete_calls,
            [("Leaving Soon [Movies]", None)],
        )
        self.assertEqual(len(fake_plex.calls), 1)
        self.assertEqual(fake_plex.calls[0]["movie_title"], "Expiring Films")
        self.assertEqual(fake_plex.calls[0]["series_title"], "Leaving Soon [Series]")

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {
                    str(plex_config_id): {
                        "movies": "Expiring Films",
                        "series": "Leaving Soon [Series]",
                    }
                },
            )

    async def test_scan_keeps_last_success_title_when_old_cleanup_fails(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Latest Soon [Movies]",
                leaving_soon_series_collection_title="Latest Soon [Series]",
                leaving_soon_last_success_titles={Service.PLEX.value: "Old A"},
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5005, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5005",
                service_item_id="plex-item-5005",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake(fail_delete_titles={"Old A [Movies]"})
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(
            fake_plex.delete_calls,
            [("Old A [Movies]", "Old A [Series]")],
        )
        self.assertEqual(len(fake_plex.calls), 1)
        self.assertEqual(fake_plex.calls[0]["movie_title"], "Latest Soon [Movies]")
        self.assertEqual(fake_plex.calls[0]["series_title"], "Latest Soon [Series]")

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            # the old-title delete failed, so nothing changed and nothing was
            # written back - still the legacy {service_type: title} shape.
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {Service.PLEX.value: "Old A"},
            )

    async def test_scan_keeps_last_success_title_when_current_sync_fails(self) -> None:
        async with self._sessionmaker() as db:
            settings = GeneralSettings(
                leaving_soon_enabled=True,
                leaving_soon_movie_collection_title="Latest Soon [Movies]",
                leaving_soon_series_collection_title="Latest Soon [Series]",
                leaving_soon_last_success_titles={Service.PLEX.value: "Old A"},
            )
            rule = _make_rule(
                MediaType.MOVIE,
                min_size=1,
                include_never_watched=True,
            )
            movie = Movie(title="Movie", tmdb_id=5006, size=3 * 1024**3)
            plex_config = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex",
                api_key="key",
                name="Plex",
                enabled=True,
                is_main=True,
            )
            db.add_all([settings, rule, movie, plex_config])
            await db.flush()
            plex_config_id = plex_config.id

            version = _make_movie_version(
                service_media_id="mv-5006",
                service_item_id="plex-item-5006",
            )
            version.movie_id = movie.id
            version.service = Service.PLEX
            db.add(version)
            await db.commit()

        fake_plex = _LeavingSoonSyncServiceFake(fail_sync=True)
        previous_plex = cleanup_tasks.service_manager._plex
        previous_jellyfin = cleanup_tasks.service_manager._jellyfin
        previous_emby = cleanup_tasks.service_manager._emby
        previous_plex_clients = cleanup_tasks.service_manager._plex_clients
        cleanup_tasks.service_manager._plex = fake_plex  # type: ignore[assignment]
        cleanup_tasks.service_manager._jellyfin = None
        cleanup_tasks.service_manager._emby = None
        cleanup_tasks.service_manager._plex_clients = {plex_config_id: fake_plex}  # type: ignore[dict-item]
        try:
            async with self._sessionmaker() as db:
                result = await _scan_with_db(db)
                self.assertEqual(result, (1, 0, 0))
        finally:
            cleanup_tasks.service_manager._plex = previous_plex
            cleanup_tasks.service_manager._jellyfin = previous_jellyfin
            cleanup_tasks.service_manager._emby = previous_emby
            cleanup_tasks.service_manager._plex_clients = previous_plex_clients

        self.assertEqual(fake_plex.calls, [])
        self.assertEqual(
            fake_plex.delete_calls,
            [("Old A [Movies]", "Old A [Series]")],
        )

        async with self._sessionmaker() as db:
            settings = (await db.execute(select(GeneralSettings))).scalar_one()
            # the sync itself failed, so nothing changed and nothing was
            # written back - still the legacy {service_type: title} shape.
            self.assertEqual(
                settings.leaving_soon_last_success_titles,
                {Service.PLEX.value: "Old A"},
            )

    async def test_refresh_arr_tags_regex_rule_drops_tag_removed_in_radarr(
        self,
    ) -> None:
        """The reported defect. A regex rule got no per-scan top-up, so a tag removed
        in Radarr stayed on the row until the next full media sync."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-a",
                api_key="x",
                name="radarr-a",
                enabled=True,
            )
            movie = Movie(
                title="Formerly Stale Movie",
                tmdb_id=70001,
                arr_tags=["archive-one-stale"],
            )
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2001,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        # Radarr still knows the tag, but no longer applies it to this movie.
        fake_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=2001, tags=[])],
            tags=[SimpleNamespace(id=1, label="archive-one-stale")],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, [])

    async def test_refresh_arr_tags_substring_rule_adds_tag_added_in_radarr(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-substring-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="contains_substring",
                value=["stale"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-b",
                api_key="x",
                name="radarr-b",
                enabled=True,
            )
            movie = Movie(title="Newly Stale Movie", tmdb_id=70002, arr_tags=[])
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2002,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        fake_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=2002, tags=[7])],
            tags=[SimpleNamespace(id=7, label="archive-two-stale")],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, ["archive-two-stale"])

    async def test_refresh_arr_tags_exact_rule_preserves_unreferenced_movie_labels(
        self,
    ) -> None:
        """Exact-match rules keep the narrow behaviour: only referenced labels are
        refreshed, and labels the rules never mention survive untouched."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-exact-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="contains_any",
                value=["keep"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-c",
                api_key="x",
                name="radarr-c",
                enabled=True,
            )
            movie = Movie(
                title="Partially Tagged Movie",
                tmdb_id=70003,
                arr_tags=["keep", "unrelated-label"],
            )
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2003,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        # Radarr reports neither label on the movie. Only "keep" is rule-relevant,
        # so only "keep" should be stripped.
        fake_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=2003, tags=[])],
            tags=[
                SimpleNamespace(id=1, label="keep"),
                SimpleNamespace(id=2, label="unrelated-label"),
            ],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, ["unrelated-label"])

    async def test_refresh_arr_tags_regex_rule_preserves_failed_radarr_config_rows(
        self,
    ) -> None:
        """Widening the label set must not turn a failed fetch into data loss."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-failure-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-down",
                api_key="x",
                name="radarr-down",
                enabled=True,
            )
            movie = Movie(
                title="Unreachable Movie",
                tmdb_id=70004,
                arr_tags=["archive-three-stale", "keep"],
            )
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2004,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        fake_client = _RadarrTagRefreshClientFake(fail=True)
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            unchanged = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(unchanged.arr_tags, ["archive-three-stale", "keep"])

    async def test_refresh_arr_tags_regex_rule_clears_label_whose_tag_was_deleted(
        self,
    ) -> None:
        """A strip set built from the current catalog can't name a deleted tag's
        label, so full-refresh mode must replace the row instead of patching it."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-deleted-tag-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-e",
                api_key="x",
                name="radarr-e",
                enabled=True,
            )
            movie = Movie(
                title="Deleted Tag Movie",
                tmdb_id=70005,
                arr_tags=["archive-seven-stale"],
            )
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2005,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        # The tag itself was deleted in Radarr, so the catalog no longer contains
        # "archive-seven-stale" at all, and the movie carries no tags.
        fake_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=2005, tags=[])],
            tags=[SimpleNamespace(id=5, label="keep")],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, [])

    async def test_refresh_arr_tags_regex_rule_clears_labels_when_catalog_is_empty(
        self,
    ) -> None:
        """An empty catalog fetch must still be treated as a successful refresh,
        not silently indistinguishable from never having looked."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-empty-catalog-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            radarr_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-f",
                api_key="x",
                name="radarr-f",
                enabled=True,
            )
            movie = Movie(
                title="Empty Catalog Movie",
                tmdb_id=70006,
                arr_tags=["archive-eight-stale"],
            )
            db.add_all([rule, radarr_config, movie])
            await db.flush()
            db.add(
                MovieArrRef(
                    movie_id=movie.id,
                    service_config_id=radarr_config.id,
                    arr_movie_id=2006,
                    tmdb_id=movie.tmdb_id,
                )
            )
            await db.commit()
            config_id = radarr_config.id
            movie_id = movie.id

        fake_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=2006, tags=[])],
            tags=[],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, [])

    async def test_refresh_arr_tags_regex_rule_drops_tag_removed_in_sonarr(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="sonarr-regex-rule",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            sonarr_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-regex",
                api_key="x",
                name="sonarr-regex",
                enabled=True,
            )
            series = Series(
                title="Formerly Stale Series",
                tmdb_id=90101,
                arr_tags=["archive-four-stale"],
            )
            db.add_all([rule, sonarr_config, series])
            await db.flush()
            db.add(
                SeriesArrRef(
                    series_id=series.id,
                    service_config_id=sonarr_config.id,
                    arr_series_id=3001,
                    tmdb_id=series.tmdb_id,
                )
            )
            await db.commit()
            config_id = sonarr_config.id
            series_id = series.id

        fake_client = _SonarrTagRefreshClientFake(
            series=[SimpleNamespace(id=3001, tags=[])],
            tags=[SimpleNamespace(id=1, label="archive-four-stale")],
        )
        previous_sonarr_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_sonarr_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Series).where(Series.id == series_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, [])

    async def test_refresh_arr_tags_substring_rule_adds_tag_added_in_sonarr(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="sonarr-substring-rule",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="contains_substring",
                value=["stale"],
            )
            sonarr_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-substring",
                api_key="x",
                name="sonarr-substring",
                enabled=True,
            )
            series = Series(title="Newly Stale Series", tmdb_id=90102, arr_tags=[])
            db.add_all([rule, sonarr_config, series])
            await db.flush()
            db.add(
                SeriesArrRef(
                    series_id=series.id,
                    service_config_id=sonarr_config.id,
                    arr_series_id=3002,
                    tmdb_id=series.tmdb_id,
                )
            )
            await db.commit()
            config_id = sonarr_config.id
            series_id = series.id

        fake_client = _SonarrTagRefreshClientFake(
            series=[SimpleNamespace(id=3002, tags=[9])],
            tags=[SimpleNamespace(id=9, label="archive-five-stale")],
        )
        previous_sonarr_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_sonarr_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Series).where(Series.id == series_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, ["archive-five-stale"])

    async def test_refresh_arr_tags_regex_rule_preserves_failed_sonarr_config_rows(
        self,
    ) -> None:
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="sonarr-regex-failure-rule",
                media_type=MediaType.SERIES,
                target_scope="series",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            sonarr_config = ServiceConfig(
                service_type=Service.SONARR,
                base_url="http://sonarr-down",
                api_key="x",
                name="sonarr-down",
                enabled=True,
            )
            series = Series(
                title="Unreachable Series",
                tmdb_id=90103,
                arr_tags=["archive-six-stale", "keep"],
            )
            db.add_all([rule, sonarr_config, series])
            await db.flush()
            db.add(
                SeriesArrRef(
                    series_id=series.id,
                    service_config_id=sonarr_config.id,
                    arr_series_id=3003,
                    tmdb_id=series.tmdb_id,
                )
            )
            await db.commit()
            config_id = sonarr_config.id
            series_id = series.id

        fake_client = _SonarrTagRefreshClientFake(fail=True)
        previous_sonarr_clients = cleanup_tasks.service_manager._sonarr_clients
        previous_sonarr = cleanup_tasks.service_manager._sonarr
        cleanup_tasks.service_manager._sonarr_clients = {config_id: fake_client}  # pyright: ignore[reportAttributeAccessIssue]
        cleanup_tasks.service_manager._sonarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._sonarr_clients = previous_sonarr_clients
            cleanup_tasks.service_manager._sonarr = previous_sonarr

        async with self._sessionmaker() as db:
            unchanged = (
                await db.execute(select(Series).where(Series.id == series_id))
            ).scalar_one()
            self.assertEqual(unchanged.arr_tags, ["archive-six-stale", "keep"])

    async def test_refresh_arr_tags_regex_rule_unions_labels_across_radarr_configs(
        self,
    ) -> None:
        """Replace-mode correctness depends on label additions accumulating across
        every successful config before the write loop runs, not on a single config's
        effective_labels."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-union-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            config_one = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-union-one",
                api_key="x",
                name="radarr-union-one",
                enabled=True,
            )
            config_two = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-union-two",
                api_key="x",
                name="radarr-union-two",
                enabled=True,
            )
            movie = Movie(title="Union Label Movie", tmdb_id=70007, arr_tags=[])
            db.add_all([rule, config_one, config_two, movie])
            await db.flush()
            db.add_all(
                [
                    MovieArrRef(
                        movie_id=movie.id,
                        service_config_id=config_one.id,
                        arr_movie_id=6001,
                        tmdb_id=movie.tmdb_id,
                    ),
                    MovieArrRef(
                        movie_id=movie.id,
                        service_config_id=config_two.id,
                        arr_movie_id=6002,
                        tmdb_id=movie.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            config_one_id = config_one.id
            config_two_id = config_two.id
            movie_id = movie.id

        # Each config's fake only knows about its own arr_movie_id and only carries
        # its own tag in its catalog; the union must come from both configs together.
        client_one = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=6001, tags=[1])],
            tags=[SimpleNamespace(id=1, label="alpha")],
        )
        client_two = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=6002, tags=[2])],
            tags=[SimpleNamespace(id=2, label="beta")],
        )
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {  # pyright: ignore[reportAttributeAccessIssue]
            config_one_id: client_one,
            config_two_id: client_two,
        }
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            refreshed = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(refreshed.arr_tags, ["alpha", "beta"])

    async def test_refresh_arr_tags_regex_rule_excludes_movie_reachable_from_failed_radarr_config(
        self,
    ) -> None:
        """A row reachable from any failed config must be excluded from the replace-mode
        write entirely, even when another config for the same row succeeded."""
        async with self._sessionmaker() as db:
            rule = _make_single_condition_rule(
                name="radarr-regex-mixed-health-rule",
                media_type=MediaType.MOVIE,
                target_scope="movie_version",
                field="arr.tags",
                operator="matches_any_regex",
                value=["archive-.*-stale$"],
            )
            healthy_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-mixed-healthy",
                api_key="x",
                name="radarr-mixed-healthy",
                enabled=True,
            )
            failed_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-mixed-failed",
                api_key="x",
                name="radarr-mixed-failed",
                enabled=True,
            )
            movie = Movie(
                title="Mixed Health Movie",
                tmdb_id=70008,
                arr_tags=["archive-nine-stale"],
            )
            db.add_all([rule, healthy_config, failed_config, movie])
            await db.flush()
            db.add_all(
                [
                    MovieArrRef(
                        movie_id=movie.id,
                        service_config_id=healthy_config.id,
                        arr_movie_id=6003,
                        tmdb_id=movie.tmdb_id,
                    ),
                    MovieArrRef(
                        movie_id=movie.id,
                        service_config_id=failed_config.id,
                        arr_movie_id=6004,
                        tmdb_id=movie.tmdb_id,
                    ),
                ]
            )
            await db.commit()
            healthy_config_id = healthy_config.id
            failed_config_id = failed_config.id
            movie_id = movie.id

        healthy_client = _RadarrTagRefreshClientFake(
            movies=[SimpleNamespace(id=6003, tags=[])],
            tags=[],
        )
        failed_client = _RadarrTagRefreshClientFake(fail=True)
        previous_radarr_clients = cleanup_tasks.service_manager._radarr_clients
        previous_radarr = cleanup_tasks.service_manager._radarr
        cleanup_tasks.service_manager._radarr_clients = {  # pyright: ignore[reportAttributeAccessIssue]
            healthy_config_id: healthy_client,
            failed_config_id: failed_client,
        }
        cleanup_tasks.service_manager._radarr = None
        try:
            with patch.object(cleanup_tasks, "async_db", self._sessionmaker):
                await cleanup_tasks._refresh_arr_tags_for_rules([rule])
        finally:
            cleanup_tasks.service_manager._radarr_clients = previous_radarr_clients
            cleanup_tasks.service_manager._radarr = previous_radarr

        async with self._sessionmaker() as db:
            unchanged = (
                await db.execute(select(Movie).where(Movie.id == movie_id))
            ).scalar_one()
            self.assertEqual(unchanged.arr_tags, ["archive-nine-stale"])
