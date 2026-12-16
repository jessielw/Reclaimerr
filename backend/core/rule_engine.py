from __future__ import annotations

import math
import os
import re
import shutil
import stat
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final, TypeAlias, cast

from backend.core.diagnostic_trace import (
    bounded_value,
    capture_evaluation,
    current_scan,
)
from backend.core.playback_history_fields import (
    HISTORY_FIELD_LABELS,
    HISTORY_RULE_FIELDS,
)
from backend.core.rule_actions import ArrServiceName, get_arr_service_config_ids
from backend.core.seerr_identity import is_qualified_seerr_user_id
from backend.core.utils.filesystem import (
    mapped_path_variants,
    normalize_fpath,
    resolve_path,
)
from backend.core.utils.language import normalize_language
from backend.core.utils.misc import normalize_genre_names, normalize_name_list
from backend.database.models import (
    Episode,
    Movie,
    MovieVersion,
    ReclaimRule,
    Season,
    Series,
)
from backend.enums import MediaType, Service

TARGET_MOVIE_VERSION = "movie_version"
TARGET_SERIES = "series"
TARGET_SEASON = "season"
TARGET_EPISODE = "episode"
VALID_TARGET_SCOPES = {
    TARGET_MOVIE_VERSION,
    TARGET_SERIES,
    TARGET_SEASON,
    TARGET_EPISODE,
}
RULE_OUTCOME_CANDIDATE = "candidate"
RULE_OUTCOME_PROTECT = "protect"
# evaluated only when asked for through the API; never creates candidates or
# protections, so scans skip these rules entirely
RULE_OUTCOME_MATCH = "match"
# Air state of the target's own season, read from Sonarr's episode list for
# the whole series. Unlike the latest_season_* fields these describe whichever
# season the season or episode target belongs to.
SONARR_SEASON_HAS_FINALE_FIELD = "sonarr.season_has_finale"
SONARR_SEASON_HAS_UNAIRED_FIELD = "sonarr.season_has_unaired_episodes"
SONARR_SEASON_FINISHED_AIRING_FIELD = "sonarr.season_finished_airing"
SONARR_SEASON_DAYS_SINCE_FINALE_FIELD = "sonarr.days_since_season_finale"
SONARR_SEASON_DAYS_SINCE_LAST_AIRED_FIELD = "sonarr.days_since_season_last_aired"
SONARR_SEASON_FINALE_DOWNLOADED_FIELD = "sonarr.season_finale_downloaded"
SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD = (
    "sonarr.days_since_season_finale_imported"
)
SONARR_SEASON_AIR_RULE_FIELDS = {
    SONARR_SEASON_HAS_FINALE_FIELD,
    SONARR_SEASON_HAS_UNAIRED_FIELD,
    SONARR_SEASON_FINISHED_AIRING_FIELD,
    SONARR_SEASON_DAYS_SINCE_FINALE_FIELD,
    SONARR_SEASON_DAYS_SINCE_LAST_AIRED_FIELD,
}
SONARR_SEASON_RULE_FIELDS = {
    *SONARR_SEASON_AIR_RULE_FIELDS,
    SONARR_SEASON_FINALE_DOWNLOADED_FIELD,
    SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD,
}
SONARR_RULE_FIELDS = {
    "sonarr.series_status",
    "sonarr.latest_season_has_unaired_episodes",
    "sonarr.latest_season_has_finale",
    *SONARR_SEASON_RULE_FIELDS,
}
ARR_ID_RULE_FIELDS = {"arr.movie_ids", "arr.series_ids"}
FAVORITES_RULE_FIELDS = {
    "favorites.exists",
    "favorites.usernames",
    "favorites.user_count",
}
RANK_RULE_FIELDS = {
    "episode.position_by_air_date",
    "season.position_by_air_date",
}
COLLECTION_RULE_FIELDS = {
    "collection.latest_sibling_watched_at",
    "collection.days_since_latest_sibling_watched",
}
PLAYBACK_RULE_FIELDS = {
    "playback.has_activity",
    "playback.play_count",
    "playback.total_duration_minutes",
    "playback.longest_duration_minutes",
    "playback.unique_user_count",
    "playback.usernames",
    "playback.last_activity_at",
    "playback.days_since_last_activity",
}
ALL_PLAYBACK_RULE_FIELDS = PLAYBACK_RULE_FIELDS | HISTORY_RULE_FIELDS

# playback conditions scoped to one or more specific users, rather than the
# aggregate-across-all-users semantics of PLAYBACK_RULE_FIELDS. Kept as a
# separate set (not folded into PLAYBACK_RULE_FIELDS) because their allowed
# target scopes differ per field and their value is a compound
# {"usernames": [...], "amount": ...} object rather than a bare scalar.
USER_SCOPED_PLAYBACK_FIELDS = {
    "playback.user_watched_duration_minutes",
    "playback.user_watched_percent",
}
# Who individually finished the target, rather than who played any part of it
# (PLAYBACK_RULE_FIELDS) or how long they played for
# (USER_SCOPED_PLAYBACK_FIELDS). Served by its own resolver because completion
# comes from the per-user watch tables, not the playback aggregates.
WATCH_COMPLETION_RULE_FIELDS = {"playback.fully_watched_usernames"}
# Who is part-way through this season or an earlier regular one. Built from the
# same per-user watch tables and Sonarr inventory as WATCH_COMPLETION_RULE_FIELDS,
# but only meaningful for a season target, so it is kept out of that set (which
# every scope allows).
SEASON_PARTIAL_VIEWER_FIELDS = {"season.partial_viewer_usernames"}
# Fields whose values name playback users. One person is often recorded under
# several keys -- Plex history keys an unshared account by its number while
# Tautulli has the name -- so these compare through WatchUserAliasResolver.
PLAYBACK_USERNAME_FIELDS = {
    "playback_history.usernames",
    "playback.usernames",
    "playback.fully_watched_usernames",
    "season.partial_viewer_usernames",
}
# Episode-level watch progress rolled up to a season or a whole series. Both
# read Sonarr's canonical episode inventory, so both need the same eager-loaded
# episodes and the same "no inventory means unknown" handling.
EPISODE_WATCH_PROGRESS_FIELDS = {
    "season.fully_watched",
    "season.watched_percent",
    "series.fully_watched",
    "series.watched_percent",
}

RuleDefinition = dict[str, Any]


class UnavailableRuleValue:
    __slots__ = ()

    def __repr__(self) -> str:
        return "RULE_VALUE_UNAVAILABLE"


RULE_VALUE_UNAVAILABLE: Final[UnavailableRuleValue] = UnavailableRuleValue()
SonarrRuleValue: TypeAlias = bool | str | UnavailableRuleValue
MEDIA_SERVER_GENRE_FIELDS: dict[str, Service] = {
    "plex.genres": Service.PLEX,
    "jellyfin.genres": Service.JELLYFIN,
    "emby.genres": Service.EMBY,
}


def normalize_outcome_value(value: object) -> str:
    if value in (RULE_OUTCOME_PROTECT, RULE_OUTCOME_MATCH):
        return str(value)
    return RULE_OUTCOME_CANDIDATE


def normalize_rule_outcome(rule: ReclaimRule) -> str:
    action = rule.action if isinstance(rule.action, dict) else {}
    return normalize_outcome_value(action.get("outcome"))


FIELD_LABELS: dict[str, str] = {
    **HISTORY_FIELD_LABELS,
    "library.id": "Library",
    "media.title": "Title",
    "media.path": "Path",
    "media.file_name": "Filename",
    "media.size": "Size",
    "media.hardlink_count": "Hardlink count",
    "media.year": "Year",
    "media.container": "Container",
    "media.days_since_added": "Days since added",
    "arr.days_since_file_added": "Days since latest Arr file added",
    "arr.days_since_first_import": "Days since first Arr import",
    "watch.view_count": "View count",
    "watch.days_since_last_watched": "Days since watched",
    "watch.last_viewed_at": "Last watched",
    "tmdb.release_date": "TMDB release date",
    "tmdb.in_collection": "TMDB in collection",
    "tmdb.collection_name": "TMDB collection name",
    "tmdb.genres": "TMDB genres",
    "plex.genres": "Plex genres",
    "jellyfin.genres": "Jellyfin genres",
    "emby.genres": "Emby genres",
    "tmdb.original_language": "TMDB original language",
    "tmdb.origin_country": "TMDB origin country",
    "tmdb.runtime_minutes": "TMDB runtime (minutes)",
    "tmdb.first_air_date": "TMDB first air date",
    "tmdb.last_air_date": "TMDB last air date",
    "season.air_date": "Season air date",
    "tmdb.days_since_release": "Days since released",
    "tmdb.days_since_first_air_date": "Days since first aired",
    "tmdb.days_since_last_air_date": "Days since last aired",
    "season.days_since_air_date": "Days since season aired",
    "season.season_number": "Season number",
    "season.episode_count": "Episode count",
    "season.fully_watched": "Season fully watched",
    "season.watched_percent": "Season watched (%)",
    "season.partial_viewer_usernames": "Partial viewers in this or earlier seasons",
    "season.is_latest_season": "Is latest season",
    "season.seasons_from_latest": "Seasons from latest",
    "season.is_oldest_season": "Is oldest available season",
    "season.days_since_watched_this_or_earlier": "Days since watched in this or earlier seasons",
    "episode.number": "Episode number",
    "episode.season_number": "Episode season number",
    "episode.air_date": "Episode air date",
    "episode.days_since_air_date": "Days since episode aired",
    "watch.never_watched": "Never watched",
    "playback.has_activity": "Playback activity",
    "playback.play_count": "Playback plays",
    "playback.total_duration_minutes": "Playback duration (minutes)",
    "playback.longest_duration_minutes": "Longest playback (minutes)",
    "playback.unique_user_count": "Playback user count",
    "playback.usernames": "Playback users",
    "playback.fully_watched_usernames": "Fully watched by users",
    "playback.last_activity_at": "Last playback activity",
    "playback.days_since_last_activity": "Days since playback activity",
    "playback.user_watched_duration_minutes": "Playback duration by user (minutes)",
    "playback.user_watched_percent": "Playback watched by user (%)",
    "tmdb.popularity": "TMDB popularity",
    "tmdb.vote_average": "TMDB rating",
    "tmdb.vote_count": "TMDB votes",
    "tmdb.id": "TMDB ID",
    "imdb.id": "IMDb ID",
    "imdb.rating": "IMDb rating",
    "imdb.vote_count": "IMDb votes",
    "tvdb.id": "TVDB ID",
    "anilist.score": "AniList score",
    "anilist.popularity": "AniList popularity",
    "anilist.favourites": "AniList favourites",
    "rottentomatoes.tomato_meter": "Rotten Tomatoes Tomatometer",
    "rottentomatoes.tomato_vote_count": "Rotten Tomatoes Tomatometer votes",
    "rottentomatoes.popcorn_meter": "Rotten Tomatoes Popcornmeter",
    "rottentomatoes.popcorn_vote_count": "Rotten Tomatoes Popcornmeter votes",
    "metacritic.metascore": "Metacritic metascore",
    "metacritic.vote_count": "Metacritic critic count",
    "metacritic.user_score": "Metacritic user score",
    "metacritic.user_vote_count": "Metacritic user votes",
    "trakt.rating": "Trakt rating",
    "trakt.vote_count": "Trakt votes",
    "letterboxd.score": "Letterboxd score",
    "letterboxd.vote_count": "Letterboxd votes",
    "series.status": "Series status",
    "series.fully_watched": "Series fully watched",
    "series.watched_percent": "Series watched (%)",
    "series.tmdb_season_count": "TMDB season count",
    "series.library_season_count": "Library season count",
    "movie.version_count": "Movie version count",
    "video.codec_family": "Video codec family",
    "audio.codec_family": "Audio codec family",
    "video.hdr": "HDR",
    "video.dolby_vision": "Dolby Vision",
    "video.width": "Video width",
    "video.height": "Video height",
    "video.bitrate_kbps": "Video bitrate (kbps)",
    "video.bit_depth": "Video bit depth",
    "video.resolution": "Resolution",
    "audio.channels": "Audio channels",
    "audio.track_count": "Audio track count",
    "audio.bitrate_kbps": "Audio bitrate (kbps)",
    "audio.languages": "Audio languages",
    "subtitle.languages": "Subtitle languages",
    "subtitle.track_count": "Subtitle track count",
    "subtitle.has_forced": "Has forced subtitles",
    "video.color_space": "Video color space",
    "video.color_transfer": "Video color transfer",
    "video.color_primaries": "Video color primaries",
    "media.duration": "Duration (ms)",
    "media_server.collections": "Media server collections",
    "arr.tags": "Arr tags",
    "arr.movie_ids": "Radarr movie IDs",
    "arr.series_ids": "Sonarr series IDs",
    "arr.monitored": "Arr monitored",
    "sonarr.latest_season_has_unaired_episodes": "Latest season has unaired episodes",
    "sonarr.latest_season_has_finale": "Latest season has finale",
    "sonarr.season_has_finale": "Season has finale",
    "sonarr.season_has_unaired_episodes": "Season has unaired episodes",
    "sonarr.season_finished_airing": "Season finished airing",
    "sonarr.days_since_season_finale": "Days since season finale aired",
    "sonarr.days_since_season_last_aired": "Days since season's last episode aired",
    SONARR_SEASON_FINALE_DOWNLOADED_FIELD: "Season finale downloaded",
    SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD: "Days since season finale imported",
    "sonarr.series_status": "Sonarr series status",
    "seerr.requested": "Seerr requested",
    "seerr.requested_by_user_ids": "Seerr requester IDs",
    "seerr.requester_has_watched": "Seerr requester has watched",
    "seerr.requester_watched_after_request": (
        "Seerr requester watched after requesting"
    ),
    "seerr.last_requested_at": "Seerr latest active request",
    "seerr.days_since_last_requested": "Days since latest active Seerr request",
    "favorites.exists": "Favorited or watchlisted",
    "favorites.usernames": "Favorite/watchlist users",
    "favorites.user_count": "Favorite/watchlist user count",
    "episode.position_by_air_date": "Episode position by air date",
    "season.position_by_air_date": "Season position by air date",
    "collection.latest_sibling_watched_at": "Collection sibling last watched",
    "collection.days_since_latest_sibling_watched": (
        "Days since collection sibling watched"
    ),
    "media_server.user_rating": "Media server user rating",
    "disk.free_bytes": "Disk free",
    "disk.free_percent": "Disk free (%)",
}

OPERATOR_LABELS: dict[str, str] = {
    "equals": "is",
    "not_equals": "is not",
    "greater_than": ">",
    "greater_than_or_equal": ">=",
    "less_than": "<",
    "less_than_or_equal": "<=",
    "before": "is before",
    "on_or_before": "is on or before",
    "after": "is after",
    "on_or_after": "is on or after",
    "in": "in",
    "not_in": "not in",
    "contains_any": "matches any",
    "not_contains_any": "matches none",
    "contains_all": "matches all",
    "not_contains_all": "does not match all",
    "contains_substring": "contains",
    "not_contains_substring": "does not contain",
    "exists": "exists",
    "not_exists": "missing",
    "is_true": "is true",
    "is_false": "is false",
    "matches_any_regex": "matches regex",
    "not_matches_any_regex": "does not match regex",
}

LIST_OPERATORS = {
    "in",
    "not_in",
    "contains_any",
    "not_contains_any",
    "contains_all",
    "not_contains_all",
    "matches_any_regex",
    "not_matches_any_regex",
}
VALUELESS_OPERATORS = {"exists", "not_exists", "is_true", "is_false"}

# Fields whose true/false verdict is derived from other values rather than read
# straight off the file. A bare "is true" leaves nothing to check, so each
# verdict carries the context values it was computed from. Every companion is
# read from the same scope's context and skipped when unavailable.
BOOLEAN_REASON_COMPANIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "season.fully_watched": (
        ("season.watched_percent", "{value}% of Sonarr's episode list watched"),
    ),
    "series.fully_watched": (
        ("series.watched_percent", "{value}% of Sonarr's episode list watched"),
    ),
    "watch.never_watched": (
        ("watch.view_count", "{value} views"),
        ("watch.last_viewed_at", "last watched {value}"),
    ),
    "playback.has_activity": (
        ("playback.play_count", "{value} plays"),
        ("playback.last_activity_at", "last played {value}"),
    ),
    "favorites.exists": (("favorites.usernames", "users: {value}"),),
    "tmdb.in_collection": (("tmdb.collection_name", "collection: {value}"),),
    "seerr.requested": (
        ("seerr.requested_by_user_ids", "requester IDs: {value}"),
        ("seerr.last_requested_at", "last requested {value}"),
    ),
    "arr.monitored": (
        ("arr.movie_ids", "Radarr movie {value}"),
        ("arr.series_ids", "Sonarr series {value}"),
    ),
    "sonarr.latest_season_has_unaired_episodes": (
        ("sonarr.series_status", "Sonarr status: {value}"),
    ),
    "sonarr.latest_season_has_finale": (
        ("sonarr.series_status", "Sonarr status: {value}"),
    ),
    "season.is_latest_season": (("season.season_number", "season {value}"),),
}
NUMERIC_FIELDS = {
    "playback_history.play_count",
    "playback_history.days_since_last_activity",
    "playback_history.total_duration_minutes",
    "playback_history.longest_duration_minutes",
    "playback_history.unique_user_count",
    "playback_history.days_since_last_completed",
    "media.size",
    "media.hardlink_count",
    "media.year",
    "media.days_since_added",
    "arr.days_since_file_added",
    "arr.days_since_first_import",
    "seerr.days_since_last_requested",
    "watch.view_count",
    "watch.days_since_last_watched",
    "playback.play_count",
    "playback.total_duration_minutes",
    "playback.longest_duration_minutes",
    "playback.unique_user_count",
    "playback.days_since_last_activity",
    "favorites.user_count",
    "episode.position_by_air_date",
    "season.position_by_air_date",
    "collection.days_since_latest_sibling_watched",
    "media_server.user_rating",
    "tmdb.days_since_release",
    "tmdb.days_since_first_air_date",
    "tmdb.days_since_last_air_date",
    "season.days_since_air_date",
    "season.season_number",
    "season.episode_count",
    "season.watched_percent",
    "season.seasons_from_latest",
    "season.days_since_watched_this_or_earlier",
    "sonarr.days_since_season_finale",
    "sonarr.days_since_season_last_aired",
    SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD,
    "episode.number",
    "episode.season_number",
    "episode.days_since_air_date",
    "tmdb.popularity",
    "tmdb.vote_average",
    "tmdb.vote_count",
    "tmdb.runtime_minutes",
    "imdb.rating",
    "imdb.vote_count",
    "anilist.score",
    "anilist.popularity",
    "anilist.favourites",
    "rottentomatoes.tomato_meter",
    "rottentomatoes.tomato_vote_count",
    "rottentomatoes.popcorn_meter",
    "rottentomatoes.popcorn_vote_count",
    "metacritic.metascore",
    "metacritic.vote_count",
    "metacritic.user_score",
    "metacritic.user_vote_count",
    "trakt.rating",
    "trakt.vote_count",
    "letterboxd.score",
    "letterboxd.vote_count",
    "video.width",
    "video.height",
    "audio.channels",
    "audio.track_count",
    "audio.bitrate_kbps",
    "subtitle.track_count",
    "video.bitrate_kbps",
    "video.bit_depth",
    "movie.version_count",
    "series.tmdb_season_count",
    "series.library_season_count",
    "series.watched_percent",
    "media.duration",
    "disk.free_bytes",
    "disk.free_percent",
}

# field -> (minimum, maximum or None, integer required)
# Mirrored by NUMERIC_FIELD_BOUNDS in
# frontend/src/lib/components/settings/rules/rule-node-editor.svelte.
# tests/test_rule_engine_frontend_parity.py fails if the two drift.
FIELD_NUMERIC_BOUNDS: dict[str, tuple[float, float | None, bool]] = {
    # 0-10 scales, decimals allowed
    "tmdb.vote_average": (0, 10, False),
    "imdb.rating": (0, 10, False),
    "media_server.user_rating": (0, 10, False),
    # 0-100 scales, whole numbers only
    "rottentomatoes.tomato_meter": (0, 100, True),
    "rottentomatoes.popcorn_meter": (0, 100, True),
    "metacritic.metascore": (0, 100, True),
    "metacritic.user_score": (0, 100, True),
    "trakt.rating": (0, 100, True),
    "letterboxd.score": (0, 100, True),
    "anilist.score": (0, 100, True),
    # counts, no upper bound
    "tmdb.vote_count": (0, None, True),
    "imdb.vote_count": (0, None, True),
    "rottentomatoes.tomato_vote_count": (0, None, True),
    "rottentomatoes.popcorn_vote_count": (0, None, True),
    "metacritic.vote_count": (0, None, True),
    "metacritic.user_vote_count": (0, None, True),
    "trakt.vote_count": (0, None, True),
    "letterboxd.vote_count": (0, None, True),
    "anilist.popularity": (0, None, True),
    "anilist.favourites": (0, None, True),
    "media.hardlink_count": (1, None, True),
}

# Fields whose stored scale differs from the scale the provider publishes.
# Surfaced in validation errors so the user is not left comparing our message
# against a different number on the provider's own site.
RESCALED_FIELD_NOTES: dict[str, str] = {
    "metacritic.user_score": (
        "Metacritic publishes this as 0-10; Reclaimerr stores it as a percentage"
    ),
    "letterboxd.score": (
        "Letterboxd publishes this as 0-5; Reclaimerr stores it as a percentage"
    ),
}

TEXT_FIELDS = {
    "playback_history.usernames",
    "tmdb.id",
    "imdb.id",
    "tvdb.id",
    "tmdb.collection_name",
    "tmdb.genres",
    *MEDIA_SERVER_GENRE_FIELDS,
    "media.title",
    "tmdb.original_language",
    "tmdb.origin_country",
    "media_server.collections",
    "media.container",
    "series.status",
    "sonarr.series_status",
    "video.codec_family",
    "audio.codec_family",
    "video.resolution",
    "audio.languages",
    "subtitle.languages",
    "video.color_space",
    "video.color_transfer",
    "video.color_primaries",
    "arr.tags",
    "arr.movie_ids",
    "arr.series_ids",
    "media_server.collections",
    "favorites.usernames",
    "seerr.requested_by_user_ids",
    "playback.usernames",
    "playback.fully_watched_usernames",
    "season.partial_viewer_usernames",
}
MULTI_VALUE_TEXT_FIELDS = {
    "playback_history.usernames",
    "arr.tags",
    "arr.movie_ids",
    "arr.series_ids",
    "favorites.usernames",
    "video.codec_family",
    "audio.codec_family",
    "audio.languages",
    "subtitle.languages",
    "tmdb.original_language",
    "tmdb.origin_country",
    "playback.usernames",
    "playback.fully_watched_usernames",
    "season.partial_viewer_usernames",
    *MEDIA_SERVER_GENRE_FIELDS,
}
LANGUAGE_FIELDS = {
    "audio.languages",
    "subtitle.languages",
    "tmdb.original_language",
}
COUNTRY_FIELDS = {"tmdb.origin_country"}
FAIL_CLOSED_LIST_FIELDS = LANGUAGE_FIELDS | COUNTRY_FIELDS
LIBRARY_FIELDS = {"library.id"}
BOOLEAN_FIELDS = {
    "playback_history.has_activity",
    "playback_history.has_completed_watch",
    "tmdb.in_collection",
    "video.hdr",
    "video.dolby_vision",
    "subtitle.has_forced",
    "season.fully_watched",
    "season.is_latest_season",
    "season.is_oldest_season",
    "series.fully_watched",
    "watch.never_watched",
    "favorites.exists",
    "playback.has_activity",
    "arr.monitored",
    "sonarr.latest_season_has_unaired_episodes",
    "sonarr.latest_season_has_finale",
    "sonarr.season_has_finale",
    "sonarr.season_has_unaired_episodes",
    "sonarr.season_finished_airing",
    SONARR_SEASON_FINALE_DOWNLOADED_FIELD,
    "seerr.requested",
    "seerr.requester_has_watched",
    "seerr.requester_watched_after_request",
}
TEMPORAL_FIELDS = {
    "playback_history.last_activity_at",
    "playback_history.last_completed_at",
    "watch.last_viewed_at",
    "collection.latest_sibling_watched_at",
    "playback.last_activity_at",
    "tmdb.release_date",
    "tmdb.first_air_date",
    "tmdb.last_air_date",
    "season.air_date",
    "episode.air_date",
    "seerr.last_requested_at",
}
PATH_FIELDS = {"media.path", "media.file_name"}
NUMERIC_OPERATORS = {
    "equals",
    "not_equals",
    "greater_than",
    "greater_than_or_equal",
    "less_than",
    "less_than_or_equal",
    "exists",
    "not_exists",
}
TEXT_OPERATORS = {
    "equals",
    "not_equals",
    "in",
    "not_in",
    "contains_any",
    "not_contains_any",
    "contains_all",
    "not_contains_all",
    "exists",
    "not_exists",
}
LIBRARY_OPERATORS = {
    "in",
    "not_in",
    "contains_any",
    "not_contains_any",
    "contains_all",
    "not_contains_all",
    "exists",
    "not_exists",
}
BOOLEAN_OPERATORS = {"is_true", "is_false", "exists", "not_exists"}
SEERR_REQUESTER_FIELD = "seerr.requested_by_user_ids"
SEERR_REQUESTER_ID_OPERATORS = {
    "in",
    "not_in",
    "contains_any",
    "not_contains_any",
    "contains_all",
    "not_contains_all",
    "exists",
    "not_exists",
}
MULTI_VALUE_TEXT_OPERATORS = {
    "contains_any",
    "not_contains_any",
    "contains_all",
    "not_contains_all",
    "exists",
    "not_exists",
}
TAG_SUBSTRING_OPERATORS = {
    "contains_substring",
    "not_contains_substring",
}
REGEX_OPERATORS = {"matches_any_regex", "not_matches_any_regex"}
TEMPORAL_OPERATORS = {
    "exists",
    "not_exists",
    "before",
    "on_or_before",
    "after",
    "on_or_after",
}
# user-scoped playback fields always require a value (a compound
# {"usernames": [...], "amount": ...} object), so exists/not_exists -- which
# would otherwise be valueless -- are deliberately excluded.
USER_SCOPED_PLAYBACK_OPERATORS = {
    "equals",
    "not_equals",
    "greater_than",
    "greater_than_or_equal",
    "less_than",
    "less_than_or_equal",
}
PATH_OPERATORS = TEXT_OPERATORS | {"matches_any_regex"}
PATH_LIBRARY_INCLUSION_OPERATORS = {"contains_any", "contains_all", "in", "equals"}
PATH_LIBRARY_UNSUPPORTED_OPERATORS = {
    "not_in",
    "not_contains_any",
    "not_contains_all",
    "not_equals",
    "exists",
    "not_exists",
}
FIELD_ALLOWED_OPERATORS: dict[str, set[str]] = {
    **{field: set(NUMERIC_OPERATORS) for field in NUMERIC_FIELDS},
    **{field: set(TEXT_OPERATORS) for field in TEXT_FIELDS},
    **{field: set(LIBRARY_OPERATORS) for field in LIBRARY_FIELDS},
    **{field: set(BOOLEAN_OPERATORS) for field in BOOLEAN_FIELDS},
    **{field: set(TEMPORAL_OPERATORS) for field in TEMPORAL_FIELDS},
    **{field: set(PATH_OPERATORS) for field in PATH_FIELDS},
    "tmdb.genres": set(MULTI_VALUE_TEXT_OPERATORS),
    **{field: set(MULTI_VALUE_TEXT_OPERATORS) for field in MEDIA_SERVER_GENRE_FIELDS},
    "media_server.collections": set(MULTI_VALUE_TEXT_OPERATORS),
    "playback.usernames": set(MULTI_VALUE_TEXT_OPERATORS),
    "playback_history.usernames": set(MULTI_VALUE_TEXT_OPERATORS),
    "playback.fully_watched_usernames": set(MULTI_VALUE_TEXT_OPERATORS),
    "season.partial_viewer_usernames": set(MULTI_VALUE_TEXT_OPERATORS),
    "favorites.usernames": set(MULTI_VALUE_TEXT_OPERATORS),
    "seerr.requested_by_user_ids": set(SEERR_REQUESTER_ID_OPERATORS),
    "arr.movie_ids": set(SEERR_REQUESTER_ID_OPERATORS),
    "arr.series_ids": set(SEERR_REQUESTER_ID_OPERATORS),
    "arr.tags": set(TEXT_OPERATORS) | TAG_SUBSTRING_OPERATORS | REGEX_OPERATORS,
    "playback.user_watched_duration_minutes": set(USER_SCOPED_PLAYBACK_OPERATORS),
    "playback.user_watched_percent": set(USER_SCOPED_PLAYBACK_OPERATORS),
}

TARGET_SCOPE_ALLOWED_FIELDS: dict[str, set[str]] = {
    TARGET_MOVIE_VERSION: {
        "anilist.favourites",
        "anilist.popularity",
        "anilist.score",
        "arr.monitored",
        "arr.movie_ids",
        "arr.tags",
        "audio.channels",
        "audio.bitrate_kbps",
        "audio.codec_family",
        "audio.languages",
        "audio.track_count",
        "disk.free_bytes",
        "disk.free_percent",
        "imdb.id",
        "imdb.rating",
        "imdb.vote_count",
        "letterboxd.score",
        "letterboxd.vote_count",
        "metacritic.metascore",
        "metacritic.user_score",
        "metacritic.user_vote_count",
        "metacritic.vote_count",
        "library.id",
        "media.title",
        "media.days_since_added",
        "arr.days_since_file_added",
        "arr.days_since_first_import",
        "media.container",
        "media.duration",
        "media.file_name",
        "media.path",
        "media.size",
        "media.hardlink_count",
        "media.year",
        "media_server.collections",
        "media_server.user_rating",
        "favorites.exists",
        "favorites.usernames",
        "favorites.user_count",
        "collection.latest_sibling_watched_at",
        "collection.days_since_latest_sibling_watched",
        "seerr.requested",
        "seerr.last_requested_at",
        "seerr.days_since_last_requested",
        "seerr.requested_by_user_ids",
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
        "rottentomatoes.popcorn_meter",
        "rottentomatoes.popcorn_vote_count",
        "rottentomatoes.tomato_meter",
        "rottentomatoes.tomato_vote_count",
        "subtitle.languages",
        "subtitle.has_forced",
        "subtitle.track_count",
        "tmdb.days_since_release",
        "tmdb.id",
        "tmdb.in_collection",
        "tmdb.collection_name",
        "tmdb.genres",
        *MEDIA_SERVER_GENRE_FIELDS,
        "tmdb.original_language",
        "tmdb.origin_country",
        "tmdb.popularity",
        "tmdb.release_date",
        "tmdb.runtime_minutes",
        "tmdb.vote_average",
        "tmdb.vote_count",
        "trakt.rating",
        "trakt.vote_count",
        "video.codec_family",
        "video.bitrate_kbps",
        "video.bit_depth",
        "video.color_primaries",
        "video.color_space",
        "video.color_transfer",
        "video.dolby_vision",
        "video.hdr",
        "video.height",
        "video.resolution",
        "video.width",
        "watch.days_since_last_watched",
        "watch.last_viewed_at",
        "watch.never_watched",
        "watch.view_count",
        *PLAYBACK_RULE_FIELDS,
        *HISTORY_RULE_FIELDS,
        *USER_SCOPED_PLAYBACK_FIELDS,
        *WATCH_COMPLETION_RULE_FIELDS,
        "movie.version_count",
    },
    TARGET_SERIES: {
        "arr.days_since_first_import",
        "anilist.favourites",
        "anilist.popularity",
        "anilist.score",
        "arr.monitored",
        "arr.series_ids",
        "arr.tags",
        "audio.channels",
        "audio.codec_family",
        "disk.free_bytes",
        "disk.free_percent",
        "imdb.id",
        "imdb.rating",
        "imdb.vote_count",
        "letterboxd.score",
        "letterboxd.vote_count",
        "metacritic.metascore",
        "metacritic.user_score",
        "metacritic.user_vote_count",
        "metacritic.vote_count",
        "library.id",
        "media.title",
        "media.days_since_added",
        "arr.days_since_file_added",
        "media.file_name",
        "media.path",
        "media.size",
        "media.hardlink_count",
        "media.year",
        "media_server.collections",
        "media_server.user_rating",
        "favorites.exists",
        "favorites.usernames",
        "favorites.user_count",
        "seerr.requested",
        "seerr.last_requested_at",
        "seerr.days_since_last_requested",
        "seerr.requested_by_user_ids",
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
        "rottentomatoes.popcorn_meter",
        "rottentomatoes.popcorn_vote_count",
        "rottentomatoes.tomato_meter",
        "rottentomatoes.tomato_vote_count",
        "series.status",
        "series.fully_watched",
        "series.library_season_count",
        "series.tmdb_season_count",
        "series.watched_percent",
        "sonarr.latest_season_has_unaired_episodes",
        "sonarr.latest_season_has_finale",
        "sonarr.series_status",
        "subtitle.languages",
        "tmdb.days_since_first_air_date",
        "tmdb.days_since_last_air_date",
        "tmdb.first_air_date",
        "tmdb.last_air_date",
        "tmdb.genres",
        *MEDIA_SERVER_GENRE_FIELDS,
        "tmdb.id",
        "tmdb.original_language",
        "tmdb.origin_country",
        "tmdb.popularity",
        "tmdb.vote_average",
        "tmdb.vote_count",
        "trakt.rating",
        "trakt.vote_count",
        "tvdb.id",
        "video.codec_family",
        "video.dolby_vision",
        "video.hdr",
        "video.height",
        "video.width",
        "watch.days_since_last_watched",
        "watch.last_viewed_at",
        "watch.never_watched",
        "watch.view_count",
        *PLAYBACK_RULE_FIELDS,
        *HISTORY_RULE_FIELDS,
        "playback.user_watched_duration_minutes",
        *WATCH_COMPLETION_RULE_FIELDS,
    },
    TARGET_SEASON: {
        "anilist.favourites",
        "anilist.popularity",
        "anilist.score",
        "arr.monitored",
        "arr.series_ids",
        "arr.tags",
        "audio.channels",
        "audio.codec_family",
        "audio.languages",
        "disk.free_bytes",
        "disk.free_percent",
        "imdb.id",
        "imdb.rating",
        "imdb.vote_count",
        "letterboxd.score",
        "letterboxd.vote_count",
        "metacritic.metascore",
        "metacritic.user_score",
        "metacritic.user_vote_count",
        "metacritic.vote_count",
        "library.id",
        "media.title",
        "media.days_since_added",
        "arr.days_since_file_added",
        "media.file_name",
        "media.path",
        "media.size",
        "media.hardlink_count",
        "media.year",
        "media_server.collections",
        "media_server.user_rating",
        "favorites.exists",
        "favorites.usernames",
        "favorites.user_count",
        "season.air_date",
        "season.days_since_air_date",
        "season.episode_count",
        "season.fully_watched",
        "season.is_latest_season",
        "season.is_oldest_season",
        "season.season_number",
        "season.days_since_watched_this_or_earlier",
        "season.seasons_from_latest",
        "season.position_by_air_date",
        "season.watched_percent",
        *SEASON_PARTIAL_VIEWER_FIELDS,
        "seerr.requested",
        "seerr.last_requested_at",
        "seerr.days_since_last_requested",
        "seerr.requested_by_user_ids",
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
        "rottentomatoes.popcorn_meter",
        "rottentomatoes.popcorn_vote_count",
        "rottentomatoes.tomato_meter",
        "rottentomatoes.tomato_vote_count",
        "series.status",
        "sonarr.series_status",
        *SONARR_SEASON_RULE_FIELDS,
        "series.library_season_count",
        "series.tmdb_season_count",
        "subtitle.languages",
        "tmdb.days_since_first_air_date",
        "tmdb.days_since_last_air_date",
        "tmdb.first_air_date",
        "tmdb.last_air_date",
        "tmdb.genres",
        *MEDIA_SERVER_GENRE_FIELDS,
        "tmdb.id",
        "tmdb.original_language",
        "tmdb.origin_country",
        "tmdb.popularity",
        "tmdb.vote_average",
        "tmdb.vote_count",
        "trakt.rating",
        "trakt.vote_count",
        "tvdb.id",
        "video.codec_family",
        "video.dolby_vision",
        "video.hdr",
        "video.height",
        "video.width",
        "watch.days_since_last_watched",
        "watch.last_viewed_at",
        "watch.never_watched",
        "watch.view_count",
        *PLAYBACK_RULE_FIELDS,
        *HISTORY_RULE_FIELDS,
        "playback.user_watched_duration_minutes",
        *WATCH_COMPLETION_RULE_FIELDS,
    },
    TARGET_EPISODE: {
        "anilist.favourites",
        "anilist.popularity",
        "anilist.score",
        "arr.monitored",
        "arr.series_ids",
        "arr.tags",
        "disk.free_bytes",
        "disk.free_percent",
        "episode.air_date",
        "episode.days_since_air_date",
        "episode.number",
        "episode.position_by_air_date",
        "episode.season_number",
        "imdb.id",
        "imdb.rating",
        "imdb.vote_count",
        "letterboxd.score",
        "letterboxd.vote_count",
        "metacritic.metascore",
        "metacritic.user_score",
        "metacritic.user_vote_count",
        "metacritic.vote_count",
        "library.id",
        "media.title",
        "media.days_since_added",
        "arr.days_since_file_added",
        "media.file_name",
        "media.path",
        "media.size",
        "media.hardlink_count",
        "media.year",
        "media_server.collections",
        "media_server.user_rating",
        "favorites.exists",
        "favorites.usernames",
        "favorites.user_count",
        "season.air_date",
        "season.days_since_air_date",
        "season.episode_count",
        "season.fully_watched",
        "season.is_latest_season",
        "season.is_oldest_season",
        "season.season_number",
        "season.days_since_watched_this_or_earlier",
        "season.seasons_from_latest",
        "season.watched_percent",
        "seerr.requested",
        "seerr.last_requested_at",
        "seerr.days_since_last_requested",
        "seerr.requested_by_user_ids",
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
        "rottentomatoes.popcorn_meter",
        "rottentomatoes.popcorn_vote_count",
        "rottentomatoes.tomato_meter",
        "rottentomatoes.tomato_vote_count",
        "series.status",
        "sonarr.series_status",
        *SONARR_SEASON_AIR_RULE_FIELDS,
        "series.library_season_count",
        "series.tmdb_season_count",
        "tmdb.days_since_first_air_date",
        "tmdb.days_since_last_air_date",
        "tmdb.first_air_date",
        "tmdb.last_air_date",
        "tmdb.genres",
        *MEDIA_SERVER_GENRE_FIELDS,
        "tmdb.id",
        "tmdb.original_language",
        "tmdb.origin_country",
        "tmdb.popularity",
        "tmdb.vote_average",
        "tmdb.vote_count",
        "trakt.rating",
        "trakt.vote_count",
        "tvdb.id",
        "watch.days_since_last_watched",
        "watch.last_viewed_at",
        "watch.never_watched",
        "watch.view_count",
        *PLAYBACK_RULE_FIELDS,
        *HISTORY_RULE_FIELDS,
        *USER_SCOPED_PLAYBACK_FIELDS,
        *WATCH_COMPLETION_RULE_FIELDS,
    },
}


class DiskStatsResolver:
    """Holds pre fetched disk stats for one scan run.

    Instantiate once at scan start and call ``activate()`` to install it for
    the current async context.  All rule engine code running in the same
    asyncio Task (or its sub tasks) can then call ``DiskStatsResolver.current()``
    to obtain the active instance.

    No lock is required (each scan creates its own instance with its own
    snapshot of arr data. The instance level dict cache avoids redundant
    lookups across the hundreds of media items evaluated in a single scan).
    """

    _ctx: ContextVar[DiskStatsResolver | None] = ContextVar(
        "disk_stats_resolver", default=None
    )

    __slots__ = ("_arr_entries", "_path_mappings", "_cache")

    def __init__(
        self,
        arr_entries: list[dict[str, Any]] | None = None,
        path_mappings: list[dict[str, Any]] | None = None,
    ) -> None:
        self._arr_entries: list[dict[str, Any]] = sorted(
            arr_entries or [], key=lambda e: -len(str(e.get("path") or ""))
        )
        self._path_mappings: list[dict[str, Any]] = sorted(
            path_mappings or [], key=lambda m: -len(str(m.get("source_prefix") or ""))
        )
        self._cache: dict[
            tuple[str, str | None, str | None], tuple[int, float] | None
        ] = {}

    def activate(self) -> None:
        """Install this resolver for the current async context."""
        DiskStatsResolver._ctx.set(self)

    @classmethod
    def current(cls) -> DiskStatsResolver | None:
        """Return the resolver active in the current async context, or None."""
        return cls._ctx.get()

    def resolve(
        self,
        path: str,
        *,
        media_service_type: str | None = None,
        arr_service_type: str | None = None,
    ) -> tuple[int, float] | None:
        """Return ``(free_bytes, free_percent)`` for the filesystem containing *path*.

        Results are cached for the lifetime of this instance (one scan run).
        An accessible local or path-mapped media path is authoritative.  Pre-fetched
        Arr disk-space entries are the fallback for remote media filesystems that are
        not mounted into Reclaimerr.
        """
        normalized_path = normalize_fpath(path, strip_ending_slash=True)
        cache_key = (normalized_path, media_service_type, arr_service_type)
        if cache_key in self._cache:
            return self._cache[cache_key]

        result = self._resolve_local(
            path, media_service_type=media_service_type
        ) or self._resolve_arr(
            path,
            media_service_type=media_service_type,
            arr_service_type=arr_service_type,
        )
        self._cache[cache_key] = result
        return result

    def _resolve_local(
        self, path: str, *, media_service_type: str | None
    ) -> tuple[int, float] | None:
        """Resolve disk stats from a media path accessible to Reclaimerr."""
        local_path = resolve_path(
            path,
            self._path_mappings,
            service_type=media_service_type,
            warn_missing=False,
        )
        if local_path is None:
            return None
        try:
            usage = shutil.disk_usage(local_path)
            return usage.free, (
                usage.free / usage.total * 100.0 if usage.total else 0.0
            )
        except OSError:
            return None

    def _resolve_arr(
        self,
        path: str,
        *,
        media_service_type: str | None,
        arr_service_type: str | None,
    ) -> tuple[int, float] | None:
        """Resolve remote disk stats using the most specific mapped Arr mount."""
        media_variants = self._path_variants(
            path,
            service_type=media_service_type,
            service_config_id=None,
        )
        if not media_variants:
            return None

        requested_arr_type = (arr_service_type or "").lower()
        best_specificity = -1
        best_result: tuple[int, float] | None = None
        for entry in self._arr_entries:
            entry_service_type = str(entry.get("service_type") or "").lower()
            if (
                requested_arr_type
                and entry_service_type
                and entry_service_type != requested_arr_type
            ):
                continue

            entry_path = str(entry.get("path") or "")
            entry_config_id = entry.get("service_config_id")
            if not isinstance(entry_config_id, int):
                entry_config_id = None
            entry_variants = self._path_variants(
                entry_path,
                service_type=entry_service_type or requested_arr_type or None,
                service_config_id=entry_config_id,
            )
            for media_path in media_variants:
                for mount_path in entry_variants:
                    if not self._path_is_within_mount(media_path, mount_path):
                        continue
                    specificity = len(mount_path)
                    if specificity <= best_specificity:
                        continue
                    free = int(entry.get("free_space", 0) or 0)
                    total = int(entry.get("total_space", 0) or 0)
                    best_specificity = specificity
                    best_result = (
                        free,
                        free / total * 100.0 if total else 0.0,
                    )
        return best_result

    def _path_variants(
        self,
        path: str,
        *,
        service_type: str | None,
        service_config_id: int | None,
    ) -> set[str]:
        """Return normalized raw/mapped variants while preserving filesystem roots."""
        variants = mapped_path_variants(
            path,
            self._path_mappings,
            service_type=service_type,
            service_config_id=service_config_id,
        )
        normalized = normalize_fpath(path, strip_ending_slash=True)
        if normalized:
            variants.add(normalized)
        elif str(path).strip().replace("\\", "/") == "/":
            variants.add("/")
        return variants

    @staticmethod
    def _path_is_within_mount(path: str, mount: str) -> bool:
        if mount == "/":
            return path.startswith("/")
        return path == mount or path.startswith(mount + "/")


class HardlinkResolver:
    """Resolves local filesystem hardlink counts (st_nlink) for one scan run.

    Instantiate once at scan or preview start with the active path mappings and
    call ``activate()`` to install it for the current async context. Results are
    cached per ``(normalized_path, media_service_type)`` for the duration of the
    run. Unmounted paths, non-regular files, and filesystems that report
    ``st_ino == 0`` return ``None`` so cleanup rules fail closed.
    """

    _ctx: ContextVar[HardlinkResolver | None] = ContextVar(
        "hardlink_resolver", default=None
    )

    __slots__ = ("_path_mappings", "_episode_paths", "_cache")

    def __init__(
        self,
        path_mappings: list[dict[str, Any]] | None = None,
        *,
        episode_paths: Mapping[int, list[tuple[str | None, str]]] | None = None,
    ) -> None:
        self._path_mappings: list[dict[str, Any]] = sorted(
            path_mappings or [], key=lambda m: -len(str(m.get("source_prefix") or ""))
        )
        self._episode_paths = episode_paths or {}
        self._cache: dict[tuple[str, str | None], int | None] = {}

    def activate(self) -> None:
        """Install this resolver for the current async context."""
        HardlinkResolver._ctx.set(self)

    @classmethod
    def current(cls) -> HardlinkResolver | None:
        """Return the resolver active in the current async context, or None."""
        return cls._ctx.get()

    def resolve(
        self,
        path: str,
        *,
        media_service_type: str | None = None,
    ) -> int | None:
        """Return ``st_nlink`` for the local file at *path*, or ``None``."""
        normalized_path = normalize_fpath(path, strip_ending_slash=True)
        cache_key = (normalized_path, media_service_type)
        if cache_key in self._cache:
            return self._cache[cache_key]

        result = self._stat_nlink(path, media_service_type=media_service_type)
        self._cache[cache_key] = result
        return result

    def resolve_max(
        self,
        paths: Iterable[tuple[str | None, str | None]],
    ) -> int | None:
        """Return the maximum ``st_nlink`` across *paths*, failing closed if any is unavailable."""
        max_links: int | None = None
        for path, media_service_type in paths:
            nlink = (
                self.resolve(path, media_service_type=media_service_type)
                if path
                else None
            )
            if nlink is None:
                return None
            if max_links is None or nlink > max_links:
                max_links = nlink
        return max_links

    def resolve_episodes(
        self, episodes: Iterable[Episode], refs: Iterable[Any]
    ) -> int | None:
        """Count all known files, falling back to the primary path for legacy rows."""

        def paths() -> Iterator[tuple[str | None, str | None]]:
            for episode in episodes:
                versions = self._episode_paths.get(episode.id, [])
                yield from versions
                if not versions or (
                    episode.path and all(path != episode.path for path, _ in versions)
                ):
                    yield episode.path, _media_service_type_for_path(episode.path, refs)

        return self.resolve_max(paths())

    def _stat_nlink(self, path: str, *, media_service_type: str | None) -> int | None:
        local_path = resolve_path(
            path,
            self._path_mappings,
            service_type=media_service_type,
            warn_missing=False,
        )
        if local_path is None:
            return None
        try:
            st = os.stat(local_path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_ino == 0 or st.st_nlink < 1:
            return None
        return st.st_nlink


class ArrRuleDataResolver:
    """Holds preloaded Radarr/Sonarr IDs for rule evaluation."""

    _ctx: ContextVar[ArrRuleDataResolver | None] = ContextVar(
        "arr_rule_data_resolver", default=None
    )

    __slots__ = ("_movie_ids_by_movie_id", "_series_ids_by_series_id")

    def __init__(
        self,
        *,
        movie_ids_by_movie_id: Mapping[int, Iterable[int]] | None = None,
        series_ids_by_series_id: Mapping[int, Iterable[int]] | None = None,
    ) -> None:
        self._movie_ids_by_movie_id = {
            movie_id: sorted({str(value) for value in values})
            for movie_id, values in (movie_ids_by_movie_id or {}).items()
        }
        self._series_ids_by_series_id = {
            series_id: sorted({str(value) for value in values})
            for series_id, values in (series_ids_by_series_id or {}).items()
        }

    def activate(self) -> None:
        ArrRuleDataResolver._ctx.set(self)

    @classmethod
    def current(cls) -> ArrRuleDataResolver | None:
        return cls._ctx.get()

    def movie_ids(self, movie_id: int | None) -> list[str] | UnavailableRuleValue:
        if movie_id is None:
            return []
        return self._movie_ids_by_movie_id.get(movie_id, [])

    def series_ids(self, series_id: int | None) -> list[str] | UnavailableRuleValue:
        if series_id is None:
            return []
        return self._series_ids_by_series_id.get(series_id, [])


class FavoritesRuleDataResolver:
    """Holds preloaded favorite/watchlist users keyed by media type and TMDB ID."""

    _ctx: ContextVar[FavoritesRuleDataResolver | None] = ContextVar(
        "favorites_rule_data_resolver", default=None
    )

    __slots__ = ("_usernames_by_key",)

    def __init__(
        self,
        usernames_by_key: Mapping[tuple[MediaType, int], Iterable[str]] | None = None,
    ) -> None:
        self._usernames_by_key = {
            key: sorted(
                {normalized for value in values if (normalized := str(value).strip())},
                key=str.casefold,
            )
            for key, values in (usernames_by_key or {}).items()
        }

    def activate(self) -> None:
        FavoritesRuleDataResolver._ctx.set(self)

    @classmethod
    def current(cls) -> FavoritesRuleDataResolver | None:
        return cls._ctx.get()

    def usernames(self, media_type: MediaType, tmdb_id: int | None) -> list[str]:
        if tmdb_id is None:
            return []
        return self._usernames_by_key.get((media_type, tmdb_id), [])


class RankRuleDataResolver:
    """Holds precomputed newest-first retention ranks for seasons and episodes."""

    _ctx: ContextVar[RankRuleDataResolver | None] = ContextVar(
        "rank_rule_data_resolver", default=None
    )

    __slots__ = ("_season_rank_by_id", "_episode_rank_by_id")

    def __init__(
        self,
        *,
        season_rank_by_id: Mapping[int, int] | None = None,
        episode_rank_by_id: Mapping[int, int] | None = None,
    ) -> None:
        self._season_rank_by_id = dict(season_rank_by_id or {})
        self._episode_rank_by_id = dict(episode_rank_by_id or {})

    def activate(self) -> None:
        RankRuleDataResolver._ctx.set(self)

    @classmethod
    def current(cls) -> RankRuleDataResolver | None:
        return cls._ctx.get()

    def season_rank(self, season_id: int | None) -> int | UnavailableRuleValue:
        if season_id is None:
            return RULE_VALUE_UNAVAILABLE
        return self._season_rank_by_id.get(season_id, RULE_VALUE_UNAVAILABLE)

    def episode_rank(self, episode_id: int | None) -> int | UnavailableRuleValue:
        if episode_id is None:
            return RULE_VALUE_UNAVAILABLE
        return self._episode_rank_by_id.get(episode_id, RULE_VALUE_UNAVAILABLE)


class CollectionSiblingRuleDataResolver:
    """Holds collection sibling watch activity by movie id."""

    _ctx: ContextVar[CollectionSiblingRuleDataResolver | None] = ContextVar(
        "collection_sibling_rule_data_resolver", default=None
    )

    __slots__ = ("_latest_by_movie_id",)

    def __init__(
        self,
        latest_watched_by_movie_id: Mapping[int, datetime | None] | None = None,
    ) -> None:
        self._latest_by_movie_id = dict(latest_watched_by_movie_id or {})

    def activate(self) -> None:
        CollectionSiblingRuleDataResolver._ctx.set(self)

    @classmethod
    def current(cls) -> CollectionSiblingRuleDataResolver | None:
        return cls._ctx.get()

    def latest(self, movie_id: int | None) -> datetime | None | UnavailableRuleValue:
        if movie_id is None:
            return RULE_VALUE_UNAVAILABLE
        return self._latest_by_movie_id.get(movie_id)


class SeerrRequestResolver:
    """Holds pre fetched Seerr request state for one scan run.

    State is keyed by ``(media_type, tmdb_id)`` and values are requester id sets.
    A requester id is instance-qualified text (``"<service_config_id>:<user_id>"``)
    rather than a bare number, because a Seerr user id only identifies a person
    within the Seerr that issued it.
    """

    _ctx: ContextVar[SeerrRequestResolver | None] = ContextVar(
        "seerr_request_resolver", default=None
    )

    __slots__ = (
        "_ignore_request_date",
        "_latest_active_request_at_by_key",
        "_latest_active_request_at_by_target",
        "_requester_ids_by_key",
        "_requester_ids_by_target",
        "_requester_has_watched_by_key",
        "_requester_has_watched_by_target",
        "_requester_watched_after_request_by_key",
        "_requester_watched_after_request_by_target",
    )

    def __init__(
        self,
        requester_ids_by_key: Mapping[tuple[MediaType, int], Iterable[str]]
        | None = None,
        requester_has_watched_by_key: Mapping[tuple[MediaType, int], bool]
        | None = None,
        requester_has_watched_by_target: Mapping[
            tuple[str, int, int | None, int | None], bool
        ]
        | None = None,
        requester_watched_after_request_by_key: Mapping[tuple[MediaType, int], bool]
        | None = None,
        requester_watched_after_request_by_target: Mapping[
            tuple[str, int, int | None, int | None], bool
        ]
        | None = None,
        latest_active_request_at_by_key: Mapping[tuple[MediaType, int], datetime]
        | None = None,
        requester_ids_by_target: Mapping[tuple[str, int, int | None], Iterable[str]]
        | None = None,
        latest_active_request_at_by_target: Mapping[
            tuple[str, int, int | None], datetime
        ]
        | None = None,
        ignore_request_date: bool = False,
    ):
        self._requester_ids_by_key: dict[tuple[MediaType, int], set[str]] = {}
        for key, user_ids in (requester_ids_by_key or {}).items():
            self._requester_ids_by_key[key] = {
                text for value in user_ids if (text := str(value).strip())
            }
        self._requester_ids_by_target = {
            key: {text for value in values if (text := str(value).strip())}
            for key, values in (requester_ids_by_target or {}).items()
        }
        self._requester_has_watched_by_key: dict[tuple[MediaType, int], bool] = {
            key: bool(value)
            for key, value in (requester_has_watched_by_key or {}).items()
        }
        self._requester_has_watched_by_target = dict(
            requester_has_watched_by_target or {}
        )
        self._requester_watched_after_request_by_key: dict[
            tuple[MediaType, int], bool
        ] = {
            key: bool(value)
            for key, value in (requester_watched_after_request_by_key or {}).items()
        }
        self._requester_watched_after_request_by_target = dict(
            requester_watched_after_request_by_target or {}
        )
        self._latest_active_request_at_by_key = dict(
            latest_active_request_at_by_key or {}
        )
        self._latest_active_request_at_by_target = dict(
            latest_active_request_at_by_target or {}
        )
        self._ignore_request_date = bool(ignore_request_date)

    def activate(self) -> None:
        """Install this resolver for the current async context."""
        SeerrRequestResolver._ctx.set(self)

    @classmethod
    def current(cls) -> SeerrRequestResolver | None:
        """Return the resolver active in the current async context, or None."""
        return cls._ctx.get()

    def resolve_requester_ids(
        self,
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None = None,
        season_number: int | None = None,
    ) -> list[str] | None:
        """Return Seerr requester IDs for the given media key if known."""
        if tmdb_id is None:
            return None
        ids: set[str] | None
        if media_type is MediaType.SERIES and target_scope in {
            TARGET_SEASON,
            TARGET_EPISODE,
        }:
            target_key = (target_scope, tmdb_id, season_number)
            if target_key in self._requester_ids_by_target:
                ids = self._requester_ids_by_target[target_key]
            else:
                ids = self._requester_ids_by_key.get((media_type, tmdb_id))
        else:
            ids = self._requester_ids_by_key.get((media_type, tmdb_id))
        if ids is None:
            return None
        return sorted(ids)

    def resolve(
        self,
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None = None,
        season_number: int | None = None,
    ) -> bool | None:
        """Return Seerr requested state for the given media key if known."""
        requester_ids = self.resolve_requester_ids(
            media_type,
            tmdb_id,
            target_scope=target_scope,
            season_number=season_number,
        )
        if requester_ids is None:
            return None
        return bool(requester_ids)

    def resolve_requester_has_watched(
        self,
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None = None,
        season_number: int | None = None,
        episode_number: int | None = None,
    ) -> bool | None:
        """Return whether a requester watched this, ignoring when they asked."""
        return self._resolve_watch_state(
            self._requester_has_watched_by_key,
            self._requester_has_watched_by_target,
            media_type,
            tmdb_id,
            target_scope=target_scope,
            season_number=season_number,
            episode_number=episode_number,
        )

    def resolve_requester_watched_after_request(
        self,
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None = None,
        season_number: int | None = None,
        episode_number: int | None = None,
    ) -> bool | None:
        """Return requester watched state gated on their earliest request date.

        With the request-date gate switched off in settings this answers the
        completion half alone, which is the same value
        `resolve_requester_has_watched` returns. The gated maps are still built
        so the explain endpoint can show both halves either way.
        """
        if self._ignore_request_date:
            return self.resolve_requester_has_watched(
                media_type,
                tmdb_id,
                target_scope=target_scope,
                season_number=season_number,
                episode_number=episode_number,
            )
        return self._resolve_watch_state(
            self._requester_watched_after_request_by_key,
            self._requester_watched_after_request_by_target,
            media_type,
            tmdb_id,
            target_scope=target_scope,
            season_number=season_number,
            episode_number=episode_number,
        )

    @staticmethod
    def _resolve_watch_state(
        by_key: Mapping[tuple[MediaType, int], bool],
        by_target: Mapping[tuple[str, int, int | None, int | None], bool],
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None,
        season_number: int | None,
        episode_number: int | None,
    ) -> bool | None:
        """Look one watch answer up, keeping a missing key as unknown."""
        if tmdb_id is None:
            return None
        if media_type is MediaType.SERIES and target_scope is not None:
            value = by_target.get(
                (target_scope, tmdb_id, season_number, episode_number)
            )
        else:
            value = by_key.get((media_type, tmdb_id))
        if value is None:
            return None
        return bool(value)

    def resolve_latest_active_request_at(
        self,
        media_type: MediaType,
        tmdb_id: int | None,
        *,
        target_scope: str | None = None,
        season_number: int | None = None,
    ) -> datetime | None:
        """Return the newest pending or approved Seerr request timestamp."""
        if tmdb_id is None:
            return None
        if media_type is MediaType.SERIES and target_scope in {
            TARGET_SEASON,
            TARGET_EPISODE,
        }:
            target_key = (target_scope, tmdb_id, season_number)
            if target_key in self._requester_ids_by_target:
                return self._latest_active_request_at_by_target.get(target_key)
        return self._latest_active_request_at_by_key.get((media_type, tmdb_id))


class SonarrRuleDataResolver:
    """Holds Sonarr-derived values for one rule evaluation run."""

    _ctx: ContextVar[SonarrRuleDataResolver | None] = ContextVar(
        "sonarr_rule_data_resolver", default=None
    )

    __slots__ = ("_values_by_series_id", "_season_air_states")

    def __init__(
        self,
        values_by_series_id: Mapping[int, Mapping[str, object]] | None = None,
        season_air_states: Mapping[tuple[int, int], SonarrSeasonAirState] | None = None,
    ) -> None:
        self._values_by_series_id: dict[int, dict[str, object]] = {
            int(series_id): dict(values)
            for series_id, values in (values_by_series_id or {}).items()
        }
        self._season_air_states: dict[tuple[int, int], SonarrSeasonAirState] = dict(
            season_air_states or {}
        )

    def activate(self) -> None:
        """Install this resolver for the current async context."""
        SonarrRuleDataResolver._ctx.set(self)

    @classmethod
    def current(cls) -> SonarrRuleDataResolver | None:
        """Return the resolver active in the current async context, or None."""
        return cls._ctx.get()

    def resolve(self, series_id: int | None, field: str) -> object:
        """Return a Sonarr field value or the unavailable sentinel."""
        if series_id is None:
            return RULE_VALUE_UNAVAILABLE
        return self._values_by_series_id.get(series_id, {}).get(
            field, RULE_VALUE_UNAVAILABLE
        )

    def season_context(
        self,
        series_id: int | None,
        season_number: int,
        now: datetime,
        target_scope: str,
    ) -> dict[str, object]:
        """Return the Sonarr fields for one season."""
        state = (
            self._season_air_states.get((series_id, season_number))
            if series_id is not None
            else None
        )
        if state is None:
            return _unavailable_sonarr_season_context(target_scope)
        values: dict[str, object] = {
            SONARR_SEASON_HAS_FINALE_FIELD: state.has_finale,
            SONARR_SEASON_HAS_UNAIRED_FIELD: state.has_unaired_episodes,
            SONARR_SEASON_FINISHED_AIRING_FIELD: state.finished_airing,
            SONARR_SEASON_DAYS_SINCE_FINALE_FIELD: _days_between(
                state.finale_aired_at, now
            ),
            SONARR_SEASON_DAYS_SINCE_LAST_AIRED_FIELD: _days_between(
                state.last_aired_at, now
            ),
        }
        if target_scope == TARGET_SEASON:
            values[SONARR_SEASON_FINALE_DOWNLOADED_FIELD] = state.finale_downloaded
            values[SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD] = (
                _days_between(state.finale_imported_at, now)
                if not state.finale_import_history_unavailable
                else RULE_VALUE_UNAVAILABLE
            )
        return values


@dataclass(frozen=True, slots=True)
class SonarrSeasonAirState:
    """Air and finale file state for a season across its Sonarr instances."""

    has_finale: bool
    has_unaired_episodes: bool
    # the latest aired finale; None while the finale is still to come
    finale_aired_at: datetime | None
    last_aired_at: datetime | None
    finale_downloaded: bool = False
    finale_imported_at: datetime | None = None
    finale_import_history_unavailable: bool = False

    @property
    def finished_airing(self) -> bool:
        return self.finale_aired_at is not None and not self.has_unaired_episodes


class ArrTagRuleDataResolver:
    """Instance-specific tags fetched for the current rule evaluation run."""

    _ctx: ContextVar[ArrTagRuleDataResolver | None] = ContextVar(
        "arr_tag_rule_data_resolver", default=None
    )

    def __init__(self, *, require_fresh: bool = False) -> None:
        self.require_fresh = require_fresh
        self.unscoped_config_ids: dict[ArrServiceName, set[int]] = {}
        self.tags_by_config: dict[
            tuple[ArrServiceName, int], dict[int, set[str] | None]
        ] = {}

    def activate(self) -> None:
        self._ctx.set(self)

    @classmethod
    def resolve(
        cls, service: ArrServiceName, config_ids: list[int], media: Movie | Series
    ) -> object:
        snapshot = cls._ctx.get()
        if not config_ids and (snapshot is None or not snapshot.require_fresh):
            return media.arr_tags or []
        if snapshot is None:
            return RULE_VALUE_UNAVAILABLE

        required_configs = config_ids or snapshot.unscoped_config_ids.get(service)
        if not required_configs:
            return RULE_VALUE_UNAVAILABLE

        tags: set[str] = set()
        found_media = False
        for config_id in required_configs:
            tags_by_media = snapshot.tags_by_config.get((service, config_id))
            if tags_by_media is None:
                return RULE_VALUE_UNAVAILABLE
            if media.id in tags_by_media:
                media_tags = tags_by_media[media.id]
                if media_tags is None:
                    return RULE_VALUE_UNAVAILABLE
                found_media = True
                tags.update(media_tags)
        if snapshot.require_fresh and not found_media:
            return RULE_VALUE_UNAVAILABLE
        return sorted(tags)


class PlaybackHistoryResolver:
    """Holds provider-neutral playback aggregates for one rule evaluation run."""

    _ctx: ContextVar[PlaybackHistoryResolver | None] = ContextVar(
        "playback_history_resolver", default=None
    )

    __slots__ = ("_values_by_target",)

    def __init__(
        self,
        values_by_target: Mapping[tuple[str, int], Mapping[str, object]] | None = None,
    ) -> None:
        self._values_by_target = {
            (str(scope), int(target_id)): dict(values)
            for (scope, target_id), values in (values_by_target or {}).items()
        }

    def activate(self) -> None:
        PlaybackHistoryResolver._ctx.set(self)

    @classmethod
    def current(cls) -> PlaybackHistoryResolver | None:
        return cls._ctx.get()

    def resolve(self, target_scope: str, target_id: int | None, field: str) -> object:
        if target_id is None:
            return RULE_VALUE_UNAVAILABLE
        return self._values_by_target.get((target_scope, target_id), {}).get(
            field, RULE_VALUE_UNAVAILABLE
        )


class PlaybackUserHistoryResolver:
    """Holds per-(target, user) playback totals for one rule evaluation run.

    Computed on demand from durable events (see
    ``playback_history.load_user_playback_totals``) rather than a persisted
    aggregate, so this mostly needs to hold and look up the pre-fetched mapping
    -- no native-state merge like ``PlaybackHistoryResolver``, since there is no
    native/current-state equivalent for per-user duration.

    ``available_targets`` carries the same observability set the aggregate
    snapshot uses: a target no configured playback source can see has unknown
    per-user totals rather than zero ones. Passing ``None`` skips that check,
    for callers that only need the totals.
    """

    _ctx: ContextVar[PlaybackUserHistoryResolver | None] = ContextVar(
        "playback_user_history_resolver", default=None
    )

    __slots__ = ("_totals_by_target", "_available_targets")

    def __init__(
        self,
        totals_by_target: Mapping[tuple[str, int], Mapping[str, Mapping[str, object]]]
        | None = None,
        available_targets: Iterable[tuple[str, int]] | None = None,
    ) -> None:
        self._totals_by_target = {
            (str(scope), int(target_id)): dict(per_user)
            for (scope, target_id), per_user in (totals_by_target or {}).items()
        }
        self._available_targets = (
            None
            if available_targets is None
            else {
                (str(scope), int(target_id)) for scope, target_id in available_targets
            }
        )

    def activate(self) -> None:
        PlaybackUserHistoryResolver._ctx.set(self)

    @classmethod
    def current(cls) -> PlaybackUserHistoryResolver | None:
        return cls._ctx.get()

    def is_available(self, target_scope: str, target_id: int | None) -> bool:
        """Whether a configured playback source can observe the target at all."""
        if target_id is None:
            return False
        if self._available_targets is None:
            return True
        return (target_scope, target_id) in self._available_targets

    def resolve(
        self, target_scope: str, target_id: int | None
    ) -> Mapping[str, Mapping[str, object]] | None:
        """Return the per-normalized-username metrics dict for a target, or None."""
        if target_id is None:
            return None
        return self._totals_by_target.get((target_scope, target_id))


class WatchCompletionResolver:
    """Holds who individually finished each target for one rule evaluation run.

    Keyed by target coordinates -- ``(target_scope, tmdb_id, season_number,
    episode_number)``, with movie versions using ``(TARGET_MOVIE_VERSION,
    tmdb_id, None, None)`` -- rather than by database id, because the per-user
    watch tables record plays against exactly those coordinates. Every version of
    a multi-version movie therefore shares one answer, which is what "finished
    the movie" means.

    A missing key is unknown, never "nobody": a target whose media server cannot
    report completion is left out entirely so an ``is false``-shaped condition
    (``matches none``) cannot delete media purely because a server was
    unreadable. An observable target nobody finished is present with an empty
    set, which is a known fact and does match ``matches none``.

    ``partial_usernames_by_season`` follows the same missing-means-unknown rule,
    keyed by ``(tmdb_id, season_number)``.
    """

    _ctx: ContextVar[WatchCompletionResolver | None] = ContextVar(
        "watch_completion_resolver", default=None
    )

    __slots__ = ("_partial_usernames_by_season", "_usernames_by_target")

    def __init__(
        self,
        usernames_by_target: Mapping[
            tuple[str, int, int | None, int | None], Iterable[str]
        ]
        | None = None,
        partial_usernames_by_season: Mapping[tuple[int, int], Iterable[str]]
        | None = None,
    ) -> None:
        self._usernames_by_target: dict[
            tuple[str, int, int | None, int | None], list[str]
        ] = {
            key: sorted({text for value in names if (text := str(value).strip())})
            for key, names in (usernames_by_target or {}).items()
        }
        self._partial_usernames_by_season: dict[tuple[int, int], list[str]] = {
            key: sorted({text for value in names if (text := str(value).strip())})
            for key, names in (partial_usernames_by_season or {}).items()
        }

    def activate(self) -> None:
        WatchCompletionResolver._ctx.set(self)

    @classmethod
    def current(cls) -> WatchCompletionResolver | None:
        return cls._ctx.get()

    def resolve(
        self,
        target_scope: str,
        tmdb_id: int | None,
        *,
        season_number: int | None = None,
        episode_number: int | None = None,
    ) -> object:
        """Return the usernames who finished this target, or unavailable."""
        if tmdb_id is None:
            return RULE_VALUE_UNAVAILABLE
        key = (target_scope, int(tmdb_id), season_number, episode_number)
        usernames = self._usernames_by_target.get(key)
        if usernames is None:
            return RULE_VALUE_UNAVAILABLE
        return list(usernames)

    def resolve_partial(self, tmdb_id: int | None, season_number: int) -> object:
        """Return who is part-way through this or an earlier season, or unavailable."""
        if tmdb_id is None:
            return RULE_VALUE_UNAVAILABLE
        usernames = self._partial_usernames_by_season.get((int(tmdb_id), season_number))
        if usernames is None:
            return RULE_VALUE_UNAVAILABLE
        return list(usernames)


class WatchUserAliasResolver:
    """Expands a playback username to every name its account is recorded under.

    Built from the watch identity alias registry, so a rule that names "bob"
    also matches the plays Plex stored under Bob's account number, and a rule
    still holding that number keeps matching the plays stored under the name.
    """

    _ctx: ContextVar[WatchUserAliasResolver | None] = ContextVar(
        "watch_user_alias_resolver", default=None
    )

    __slots__ = ("_aliases_by_name",)

    def __init__(
        self, aliases_by_name: Mapping[str, Iterable[str]] | None = None
    ) -> None:
        self._aliases_by_name = {
            _normalize(name): frozenset(_normalize(alias) for alias in aliases)
            for name, aliases in (aliases_by_name or {}).items()
        }

    def activate(self) -> None:
        WatchUserAliasResolver._ctx.set(self)

    @classmethod
    def current(cls) -> WatchUserAliasResolver | None:
        return cls._ctx.get()

    def expand(self, name: object) -> set[str]:
        normalized = _normalize(name)
        return {normalized, *self._aliases_by_name.get(normalized, ())}


def _expand_playback_username(name: object) -> set[str]:
    resolver = WatchUserAliasResolver.current()
    return resolver.expand(name) if resolver else {_normalize(name)}


def _watch_completion_context(
    resolver: WatchCompletionResolver | None,
    target_scope: str,
    tmdb_id: int | None,
    *,
    season_number: int | None = None,
    episode_number: int | None = None,
) -> dict[str, object]:
    """Build the per-user completion context values for one target."""
    context: dict[str, object] = {
        "playback.fully_watched_usernames": (
            resolver.resolve(
                target_scope,
                tmdb_id,
                season_number=season_number,
                episode_number=episode_number,
            )
            if resolver
            else RULE_VALUE_UNAVAILABLE
        )
    }
    if target_scope == TARGET_SEASON and season_number is not None:
        context["season.partial_viewer_usernames"] = (
            resolver.resolve_partial(tmdb_id, season_number)
            if resolver
            else RULE_VALUE_UNAVAILABLE
        )
    return context


def _playback_context(
    resolver: PlaybackHistoryResolver | None,
    target_scope: str,
    target_id: int | None,
) -> dict[str, object]:
    return {
        field: (
            resolver.resolve(target_scope, target_id, field)
            if resolver
            else RULE_VALUE_UNAVAILABLE
        )
        for field in ALL_PLAYBACK_RULE_FIELDS
    } | {
        "_history_sources": resolver.resolve(
            target_scope, target_id, "_history_sources"
        )
        if resolver
        else []
    }


def _user_scoped_playback_context(
    resolver: PlaybackUserHistoryResolver | None,
    target_scope: str,
    target_id: int | None,
    *,
    include_percent: bool = False,
    runtime_seconds: float | None = None,
) -> dict[str, object]:
    """Build the per-user duration/percent context values for one target.

    Each value is a ``{normalized_username: number}`` dict (not a scalar) --
    condition evaluation compares one entry per selected username once it knows
    which usernames the condition selected. ``RULE_VALUE_UNAVAILABLE`` when the
    resolver was never activated (no rule in this scan needed it) or when no
    configured playback source can observe the target; an observable target with
    no recorded plays for anyone still resolves to an empty dict, since that is
    a known fact ("nobody has watched this"), not missing data.
    """
    per_user = resolver.resolve(target_scope, target_id) if resolver else None
    if resolver is None or not resolver.is_available(target_scope, target_id):
        duration_by_user: object = RULE_VALUE_UNAVAILABLE
        percent_by_user: object = RULE_VALUE_UNAVAILABLE
    else:
        duration_by_user = {
            username: round(cast(int, metrics["total_duration_seconds"]) / 60, 2)
            for username, metrics in (per_user or {}).items()
        }
        if include_percent and runtime_seconds and runtime_seconds > 0:
            percent_by_user = {
                username: round(
                    cast(int, metrics["total_duration_seconds"])
                    / runtime_seconds
                    * 100,
                    2,
                )
                for username, metrics in (per_user or {}).items()
            }
        else:
            percent_by_user = RULE_VALUE_UNAVAILABLE
    result: dict[str, object] = {
        "playback.user_watched_duration_minutes": duration_by_user,
    }
    if include_percent:
        result["playback.user_watched_percent"] = percent_by_user
    return result


def normalize_rule_target(rule: ReclaimRule) -> str:
    """Normalize the target scope of a rule, defaulting to movie version or series based on media
    type if not explicitly set or invalid."""
    if rule.target_scope in VALID_TARGET_SCOPES:
        return rule.target_scope
    return TARGET_MOVIE_VERSION if rule.media_type is MediaType.MOVIE else TARGET_SERIES


def normalize_rule_definition(rule: ReclaimRule) -> RuleDefinition | None:
    """Normalize the rule definition, ensuring it is a valid structure with a root group.
    Returns the normalized definition or None if invalid."""
    if _has_valid_definition(rule.definition):
        return rule.definition
    return None


def validate_rule_definition(
    definition: RuleDefinition | None, *, target_scope: str | None = None
) -> None:
    """Validate the structure of a rule definition, ensuring it includes a root group and valid nodes."""
    if not definition:
        raise ValueError("Rule definition is required")
    if not _has_valid_definition(definition):
        raise ValueError("Rule definition must include a root group")
    _validate_node(definition["root"])
    if not _has_enabled_condition(definition["root"]):
        raise ValueError("Rule must include at least one enabled condition")
    if target_scope is not None:
        _validate_scope_fields(definition, target_scope)


def collect_rule_conditions(
    definition: RuleDefinition | None, *, field: str | None = None
) -> list[dict[str, Any]]:
    """Collect all condition nodes from a rule definition, optionally filtering by field."""
    if not _has_valid_definition(definition):
        return []
    root = definition.get("root") if definition else None
    if not isinstance(root, dict):
        return []
    return list(_iter_condition_nodes(root, field=field))


def collect_rule_path_conditions(
    definition: RuleDefinition | None,
) -> list[dict[str, str]]:
    """Collect normalized path/filename conditions from a rule definition.

    Returns a deduplicated list of objects with ``field``, ``operator``, and ``value``.
    Valueless operators are skipped.
    """
    seen: set[tuple[str, str, str]] = set()
    conditions: list[dict[str, str]] = []
    for condition in collect_rule_conditions(definition):
        field = str(condition.get("field", ""))
        if field not in PATH_FIELDS:
            continue
        operator = str(condition.get("operator", "")).lower()
        if operator not in PATH_OPERATORS or operator in VALUELESS_OPERATORS:
            continue
        for value in _normalize_condition_values(condition.get("value")):
            key = (field, operator, value)
            if key in seen:
                continue
            seen.add(key)
            conditions.append(
                {
                    "field": field,
                    "operator": operator,
                    "value": value,
                }
            )
    return conditions


def collect_rule_path_patterns(definition: RuleDefinition | None) -> list[str]:
    """Collect all unique media.path values from a rule definition.

    This helper is kept for backward compatibility with older call sites that
    only consume path pattern strings.
    """
    patterns: list[str] = []
    seen: set[str] = set()
    for condition in collect_rule_path_conditions(definition):
        if condition["field"] != "media.path":
            continue
        value = condition["value"]
        if value in seen:
            continue
        seen.add(value)
        patterns.append(value)
    return patterns


def collect_rule_library_ids(definition: RuleDefinition | None) -> list[str]:
    """Collect all unique library ids from library.id conditions in the rule definition."""
    seen: set[str] = set()
    library_ids: list[str] = []
    for condition in collect_rule_conditions(definition, field="library.id"):
        for value in _normalize_condition_values(condition.get("value")):
            if value in seen:
                continue
            seen.add(value)
            library_ids.append(value)
    return library_ids


def collect_rule_included_library_ids(definition: RuleDefinition | None) -> set[str]:
    """Library ids a rule needs items from, i.e. those in `in`-style conditions.

    Ids in `not_in`-style conditions are left out: excluding a library that no
    longer syncs still behaves as written.
    """
    return {
        value
        for condition in collect_rule_conditions(definition, field="library.id")
        if str(condition.get("operator", "")).lower()
        in PATH_LIBRARY_INCLUSION_OPERATORS
        for value in _normalize_condition_values(condition.get("value"))
    }


def derive_path_scope_library_ids(
    definition: RuleDefinition | None,
) -> list[str] | None:
    """Derive the set of library ids that should be considered in scope for path based
    conditions in the rule definition.  Returns a list of library ids if the path conditions
    are compatible with library scoping, or None if the rule definition includes unsupported
    operators or structures that prevent reliable derivation of library scope."""
    conditions = collect_rule_conditions(definition, field="library.id")
    if not conditions:
        return None

    library_ids: list[str] = []
    seen: set[str] = set()
    for condition in conditions:
        operator = str(condition.get("operator", "")).lower()
        if operator in PATH_LIBRARY_UNSUPPORTED_OPERATORS:
            return None
        if operator not in PATH_LIBRARY_INCLUSION_OPERATORS:
            return None
        values = _normalize_condition_values(condition.get("value"))
        if not values:
            return None
        for value in values:
            if value in seen:
                continue
            seen.add(value)
            library_ids.append(value)
    return library_ids or None


def evaluate_advanced_rule(
    rule: ReclaimRule,
    *,
    target_scope: str,
    movie: Movie | None = None,
    version: MovieVersion | None = None,
    series: Series | None = None,
    season: Season | None = None,
    episode: Episode | None = None,
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    """Evaluate an advanced rule against the provided media context, returning whether it
    matches, the matched field values, and the reasons for the match or failure."""
    definition = normalize_rule_definition(rule)
    if not definition:
        return False, {}, []
    root = definition.get("root")
    if not isinstance(root, dict):
        return False, {}, []
    if not _has_enabled_condition(root):
        return False, {}, []

    compute_disk = _rule_uses_disk_fields(definition)
    context = _build_context(
        target_scope, movie, version, series, season, episode, compute_disk, rule
    )
    matched: dict[str, Any] = {}
    reasons: list[dict[str, Any]] = []
    if current_scan.get() is not None:
        context["_support_conditions"] = {}
        context["_support_definition"] = definition
    outcome = _evaluate_node(root, context, matched, reasons)
    capture_evaluation(
        rule,
        target_scope,
        {
            "movie": movie,
            "movie_version": version,
            "series": series,
            "season": season,
            "episode": episode,
        },
        context,
        outcome,
        RULE_VALUE_UNAVAILABLE,
    )
    if not outcome:
        return False, {}, []
    return True, matched, reasons


def evaluate_advanced_rule_state(
    rule: ReclaimRule,
    *,
    target_scope: str,
    movie: Movie | None = None,
    version: MovieVersion | None = None,
    series: Series | None = None,
    season: Season | None = None,
    episode: Episode | None = None,
) -> bool | None:
    """Evaluate a rule using three-valued logic for unavailable external data."""
    definition = normalize_rule_definition(rule)
    if not definition:
        return False
    root = definition.get("root")
    if not isinstance(root, dict):
        return False
    if not _has_enabled_condition(root):
        return False
    context = _build_context(
        target_scope,
        movie,
        version,
        series,
        season,
        episode,
        _rule_uses_disk_fields(definition),
        rule,
    )
    if current_scan.get() is not None:
        context["_support_conditions"] = {}
        context["_support_definition"] = definition
    outcome = _evaluate_node_state(root, context)
    capture_evaluation(
        rule,
        target_scope,
        {
            "movie": movie,
            "movie_version": version,
            "series": series,
            "season": season,
            "episode": episode,
        },
        context,
        outcome,
        RULE_VALUE_UNAVAILABLE,
    )
    return outcome


def explain_advanced_rule(
    rule: ReclaimRule,
    *,
    target_scope: str,
    movie: Movie | None = None,
    version: MovieVersion | None = None,
    series: Series | None = None,
    season: Season | None = None,
    episode: Episode | None = None,
) -> dict[str, Any]:
    """Explain every condition using the same context and operators as a scan.

    Unlike the normal boolean evaluator, explanations visit all enabled branches.
    Unknown external values remain distinct from ordinary failed comparisons.
    """
    definition = normalize_rule_definition(rule)
    validate_rule_definition(definition, target_scope=target_scope)
    assert definition is not None
    context = _build_context(
        target_scope,
        movie,
        version,
        series,
        season,
        episode,
        _rule_uses_disk_fields(definition),
        rule,
    )
    context["_support_conditions"] = {}

    def walk(node: dict[str, Any], disabled: bool = False) -> dict[str, Any]:
        disabled = disabled or _node_is_disabled(node)
        result: dict[str, Any] = {"type": node["type"], "state": "disabled"}
        if node["type"] == "group":
            children = [walk(child, disabled) for child in node.get("children", [])]
            op = str(node.get("op", "and")).lower()
            result.update(op=op, children=children)
            if not disabled:
                states = [
                    child["state"] for child in children if child["state"] != "disabled"
                ]
                if not states:
                    result["state"] = "pass"
                elif op == "and":
                    result["state"] = (
                        "fail"
                        if "fail" in states
                        else "unknown"
                        if "unknown" in states
                        else "pass"
                    )
                else:
                    result["state"] = (
                        "pass"
                        if "pass" in states
                        else "unknown"
                        if "unknown" in states
                        else "fail"
                    )
            return result
        actual: Any = None
        if not disabled:
            state = _evaluate_node_state(node, context)
            actual = context["_support_conditions"][id(node)][1]
            result["state"] = (
                "unknown" if state is None else "pass" if state else "fail"
            )
        field = str(node.get("field", ""))
        operator = str(node.get("operator", ""))
        if not disabled and field in {
            "playback.last_activity_at",
            "playback.days_since_last_activity",
        }:
            activity = context.get("playback.has_activity")
            if actual is None and activity is False:
                result["actual_label"] = "No playback activity recorded"
            elif (
                actual is None or actual is RULE_VALUE_UNAVAILABLE
            ) and activity is True:
                result["actual_label"] = "Playback date unavailable"
        # Failed per-user comparisons have no single matching total. Show every
        # selected user's total so failures have useful actual values too.
        if not disabled and field in USER_SCOPED_PLAYBACK_FIELDS:
            totals = context.get(field)
            expected = node.get("value")
            if isinstance(totals, dict) and isinstance(expected, dict):
                actual = {
                    username: max(
                        totals.get(alias, 0)
                        for alias in {username, *_expand_playback_username(username)}
                    )
                    for name in expected.get("usernames", [])
                    if (username := str(name).strip().casefold())
                }
        result.update(
            field=field,
            label=FIELD_LABELS.get(field, field),
            operator=operator,
            operator_label=OPERATOR_LABELS.get(operator, operator),
            expected=bounded_value(node.get("value")),
            actual=None if actual is RULE_VALUE_UNAVAILABLE else bounded_value(actual),
        )
        return result

    return walk(definition["root"])


def _evaluate_user_scoped_condition(
    context_value: Any,
    condition_value: Any,
    operator: str,
    *,
    field: str,
) -> tuple[bool | None, Any]:
    """Compare one user-scoped playback condition against each selected user.

    The condition matches as soon as *any* selected user's own total satisfies
    the operator, so "watched under 5 minutes by alice or bob" is true when
    either of them is under it. Reducing the per-user totals to a single number
    first would instead mean "all of them" for the less-than operators.

    Shared by both evaluation entry points (``_evaluate_condition`` and
    ``_evaluate_node_state``) so they can never drift. Returns
    ``(matched, value)``, where ``matched`` is ``None`` when the field itself is
    unavailable (see ``_user_scoped_playback_context``) or the condition's value
    is malformed -- not when a selected user simply has no recorded activity,
    which counts as 0 (a known fact, not missing data). ``value`` is the total
    belonging to the user that satisfied the operator, for match reporting.
    """
    if context_value is RULE_VALUE_UNAVAILABLE or not isinstance(context_value, dict):
        return None, RULE_VALUE_UNAVAILABLE
    if not isinstance(condition_value, dict):
        return None, RULE_VALUE_UNAVAILABLE
    raw_usernames = condition_value.get("usernames")
    if not isinstance(raw_usernames, list):
        return None, RULE_VALUE_UNAVAILABLE
    usernames = [
        str(name).strip().casefold() for name in raw_usernames if str(name).strip()
    ]
    if not usernames:
        return None, RULE_VALUE_UNAVAILABLE
    amount = condition_value.get("amount")
    for username in usernames:
        value = max(
            context_value.get(alias, 0)
            for alias in {username, *_expand_playback_username(username)}
        )
        if _matches_operator(value, operator, amount, field=field):
            return True, value
    return False, None


def _evaluate_node_state(
    node: dict[str, Any],
    context: dict[str, Any],
) -> bool | None:
    """Return True, False, or None when unavailable values affect the result."""
    if _node_is_disabled(node):
        return True
    if node.get("type") == "group":
        op = str(node.get("op", "")).lower()
        children = node.get("children")
        if (
            op not in {"and", "or"}
            or not isinstance(children, list)
            or not children
            or not all(isinstance(child, dict) for child in children)
        ):
            return False
        active_children = [child for child in children if not _node_is_disabled(child)]
        if not active_children:
            return True
        child_states = [
            _evaluate_node_state(child, context) for child in active_children
        ]
        if op == "and":
            if False in child_states:
                return False
            return None if None in child_states else True
        if True in child_states:
            return True
        return None if None in child_states else False

    if node.get("type") != "condition":
        return False
    field = str(node.get("field", ""))
    actual = context.get(field)
    operator = str(node.get("operator", ""))
    if field in USER_SCOPED_PLAYBACK_FIELDS:
        state, value = _evaluate_user_scoped_condition(
            actual, node.get("value"), operator, field=field
        )
        if "_support_conditions" in context:
            context["_support_conditions"][id(node)] = (state, value)
        return state
    if actual is RULE_VALUE_UNAVAILABLE:
        if "_support_conditions" in context:
            context["_support_conditions"][id(node)] = (None, actual)
        return None
    state = _matches_operator(
        actual,
        operator,
        node.get("value"),
        field=field,
    )
    if "_support_conditions" in context:
        context["_support_conditions"][id(node)] = (state, actual)
    return state


def _rule_uses_disk_fields(definition: RuleDefinition | None) -> bool:
    """Return True if the rule definition references any disk.* fields."""
    return bool(
        collect_rule_conditions(definition, field="disk.free_bytes")
        or collect_rule_conditions(definition, field="disk.free_percent")
    )


def rule_uses_hardlink_count(definition: RuleDefinition | None) -> bool:
    """Return True if the rule definition references media.hardlink_count."""
    return bool(collect_rule_conditions(definition, field="media.hardlink_count"))


def _collection_names_from_series_refs(refs: Iterable[Any]) -> list[str]:
    names: list[str] = []
    for ref in refs:
        names.extend(ref.media_server_collection_names or [])
    return normalize_name_list(names) or []


def _media_server_genre_context(items: Iterable[Any]) -> dict[str, Any]:
    """Return isolated provider genre values for version or service-ref rows."""
    rows = list(items)
    context: dict[str, Any] = {}
    for field, expected_service in MEDIA_SERVER_GENRE_FIELDS.items():
        matching_rows = [
            row
            for row in rows
            if getattr(
                getattr(row, "service", None),
                "value",
                getattr(row, "service", None),
            )
            == expected_service.value
        ]
        if not matching_rows:
            context[field] = RULE_VALUE_UNAVAILABLE
            continue

        names: list[str] = []
        for row in matching_rows:
            names.extend(getattr(row, "media_server_genres", None) or [])
        context[field] = normalize_name_list(names) or []
    return context


def _media_service_type_for_path(path: str | None, refs: Iterable[Any]) -> str | None:
    """Return the service whose stored series root most specifically contains *path*."""
    normalized_path = normalize_fpath(path or "", strip_ending_slash=True)
    if not normalized_path:
        return None

    best_match: tuple[int, str] | None = None
    fallback_services: list[str] = []
    for ref in refs:
        service = getattr(ref, "service", None)
        service_value = getattr(service, "value", service)
        if not service_value:
            continue
        service_name = str(service_value)
        fallback_services.append(service_name)
        root = normalize_fpath(
            str(getattr(ref, "path", "") or ""), strip_ending_slash=True
        )
        if not root or not DiskStatsResolver._path_is_within_mount(
            normalized_path, root
        ):
            continue
        candidate = (len(root), service_name)
        if best_match is None or candidate[0] > best_match[0]:
            best_match = candidate

    if best_match is not None:
        return best_match[1]
    if len(set(fallback_services)) == 1:
        return fallback_services[0]
    return None


def _has_valid_definition(definition: RuleDefinition | None) -> bool:
    """Check if the rule definition has a valid structure with a root group."""
    return isinstance(definition, dict) and isinstance(definition.get("root"), dict)


def _iter_condition_nodes(
    node: dict[str, Any], *, field: str | None = None
) -> Iterator[dict[str, Any]]:
    """Recursively iterate through the rule definition tree, yielding condition nodes
    that match the specified field if provided."""
    if _node_is_disabled(node):
        return

    if node.get("type") == "condition":
        node_field = str(node.get("field", ""))
        if field is None or node_field == field:
            yield node
        return

    children = node.get("children")
    if not isinstance(children, list):
        return
    for child in children:
        if isinstance(child, dict):
            yield from _iter_condition_nodes(child, field=field)


def _normalize_condition_values(value: Any) -> list[str]:
    """Normalize the values of a condition node, ensuring they are returned as a list of non-empty strings."""
    values = value if isinstance(value, list) else [value]
    return [
        str(item).strip() for item in values if item is not None and str(item).strip()
    ]


def _validate_scope_fields(definition: RuleDefinition, target_scope: str) -> None:
    """Validate that all condition fields are available for the selected target scope."""
    normalized_scope = str(target_scope).strip().lower()
    if normalized_scope not in VALID_TARGET_SCOPES:
        raise ValueError(f"Unsupported target_scope '{target_scope}'")

    allowed_fields = TARGET_SCOPE_ALLOWED_FIELDS.get(normalized_scope, set())
    invalid_fields: set[str] = set()
    for condition in collect_rule_conditions(definition):
        field = str(condition.get("field", ""))
        if field not in allowed_fields:
            invalid_fields.add(field)

    if invalid_fields:
        sorted_invalid = ", ".join(f"'{field}'" for field in sorted(invalid_fields))
        raise ValueError(
            "Rule field(s) not available for target_scope "
            f"'{normalized_scope}': {sorted_invalid}"
        )


def _format_bound(value: float) -> str:
    """Render a bound without a trailing .0 so messages read naturally."""
    return str(int(value)) if float(value).is_integer() else str(value)


def _numeric_expectation(field: str) -> str:
    """Build the human-readable expectation for a bounded numeric field."""
    minimum, maximum, integer_required = FIELD_NUMERIC_BOUNDS[field]
    label = FIELD_LABELS.get(field, field)
    kind = "a whole number" if integer_required else "a value"
    if maximum is None:
        expectation = f"{label} expects {kind} of {_format_bound(minimum)} or greater"
    else:
        expectation = (
            f"{label} expects {kind} between "
            f"{_format_bound(minimum)} and {_format_bound(maximum)}"
        )
    note = RESCALED_FIELD_NOTES.get(field)
    return f"{expectation} ({note})" if note else expectation


def _validate_seerr_requester_ids(value: Any) -> None:
    """Reject a bare Seerr user id, which names a different person per instance.

    A bare id would simply never match, and paired with `is false` that turns a
    protect rule into a delete rule -- so it is refused at save time rather than
    left to fail quietly.
    """
    values = value if isinstance(value, list) else [value]
    unqualified = [
        text
        for item in values
        if item is not None and (text := str(item).strip())
        if not is_qualified_seerr_user_id(text)
    ]
    if not unqualified:
        return
    raise ValueError(
        "Seerr requester IDs must name the instance they came from, written "
        f"instanceId:userId (for example 7:3). Not valid: {', '.join(unqualified)}"
    )


def _validate_numeric_bounds(field: str, operator: str, value: Any) -> None:
    """Reject values that are out of range, the wrong type, or non-finite.

    Only applies to fields listed in FIELD_NUMERIC_BOUNDS. Callers must skip
    valueless operators, which carry no value to check.
    """
    if field not in FIELD_NUMERIC_BOUNDS:
        return

    minimum, maximum, integer_required = FIELD_NUMERIC_BOUNDS[field]
    label = FIELD_LABELS.get(field, field)

    if isinstance(value, list):
        raise ValueError(
            f"{label} expects a single value, not a list. "
            "Only the first entry would be used."
        )
    # bool is a subclass of int, and float(True) is 1.0, so guard it explicitly
    if isinstance(value, bool):
        raise ValueError(_numeric_expectation(field))

    number = _number(value)
    if number is None or not math.isfinite(number):
        raise ValueError(_numeric_expectation(field))

    if number < minimum or (maximum is not None and number > maximum):
        raise ValueError(_numeric_expectation(field))
    if integer_required and not float(number).is_integer():
        raise ValueError(_numeric_expectation(field))

    operator_label = OPERATOR_LABELS.get(operator, operator)
    if maximum is not None and operator == "greater_than" and number == maximum:
        raise ValueError(
            f"{label} {operator_label} {_format_bound(number)} can never match; "
            f"{_format_bound(maximum)} is the maximum "
            f"(use {OPERATOR_LABELS['greater_than_or_equal']} to include it)"
        )
    if operator == "less_than" and number == minimum:
        raise ValueError(
            f"{label} {operator_label} {_format_bound(number)} can never match; "
            f"{_format_bound(minimum)} is the minimum "
            f"(use {OPERATOR_LABELS['less_than_or_equal']} to include it)"
        )


def _validate_user_scoped_playback_value(field: str, value: Any) -> None:
    """Validate the ``{"usernames": [...], "amount": ...}`` compound value shape.

    User-scoped playback fields never allow valueless operators (see
    USER_SCOPED_PLAYBACK_OPERATORS), so a value always reaches this check.
    Deliberately not routed through ``_validate_numeric_bounds`` /
    ``FIELD_NUMERIC_BOUNDS``, which assume a bare scalar value.
    """
    label = FIELD_LABELS.get(field, field)
    if not isinstance(value, dict):
        raise ValueError(f"{label} requires a user selection and an amount")
    usernames = value.get("usernames")
    if not isinstance(usernames, list) or not any(
        str(name).strip() for name in usernames
    ):
        raise ValueError(f"{label} requires at least one selected user")
    amount = value.get("amount")
    if isinstance(amount, bool):
        raise ValueError(f"{label} requires a numeric amount")
    number = _number(amount)
    if number is None or not math.isfinite(number) or number < 0:
        raise ValueError(f"{label} requires a numeric amount of 0 or greater")
    if field == "playback.user_watched_percent" and number > 100:
        raise ValueError(f"{label} expects a percent between 0 and 100")
    if field == "playback.user_watched_duration_minutes" and number > 100000:
        raise ValueError(f"{label} expects a value of 100000 or less")


def _validate_node(node: dict[str, Any]) -> None:
    """Validate the structure and content of a rule node."""
    node_type = node.get("type")
    if node_type not in {"group", "condition"}:
        raise ValueError("Rule node must be a group or condition")
    if _node_is_disabled(node):
        return
    if node_type == "group":
        op = str(node.get("op", "")).lower()
        if op not in {"and", "or"}:
            raise ValueError("Rule group operator must be AND or OR")
        children = node.get("children")
        if not isinstance(children, list) or not children:
            raise ValueError("Rule group must include at least one condition")
        for child in children:
            if not isinstance(child, dict):
                raise ValueError("Rule group child must be an object")
            _validate_node(child)
        return

    field = str(node.get("field", ""))
    operator = str(node.get("operator", ""))
    if field not in FIELD_LABELS:
        raise ValueError(f"Unsupported rule field: {node.get('field')}")
    if operator not in OPERATOR_LABELS:
        raise ValueError(f"Unsupported rule operator: {node.get('operator')}")
    allowed_operators = FIELD_ALLOWED_OPERATORS.get(field)
    if not allowed_operators or operator not in allowed_operators:
        raise ValueError(f"Unsupported rule operator '{operator}' for field '{field}'")
    if operator not in VALUELESS_OPERATORS and "value" not in node:
        raise ValueError("Rule condition requires a value")
    if operator not in VALUELESS_OPERATORS:
        _validate_numeric_bounds(field, operator, node.get("value"))
    if field in USER_SCOPED_PLAYBACK_FIELDS:
        _validate_user_scoped_playback_value(field, node.get("value"))
    if field == "library.id" and operator in LIST_OPERATORS:
        raw_values = node.get("value")
        values = raw_values if isinstance(raw_values, list) else [raw_values]
        normalized = [str(value).strip() for value in values if value is not None]
        if not any(normalized):
            raise ValueError("Library conditions require at least one library id")
    if field == SEERR_REQUESTER_FIELD and operator not in VALUELESS_OPERATORS:
        _validate_seerr_requester_ids(node.get("value"))


def _node_is_disabled(node: dict[str, Any]) -> bool:
    """Return True when a rule node is explicitly disabled."""
    return node.get("enabled") is False


def _has_enabled_condition(node: dict[str, Any]) -> bool:
    """Return True when the rule tree contains at least one enabled condition."""
    if _node_is_disabled(node):
        return False
    if node.get("type") == "condition":
        return True
    children = node.get("children")
    if not isinstance(children, list):
        return False
    return any(
        isinstance(child, dict) and _has_enabled_condition(child) for child in children
    )


def _arr_tags_for_rule(
    rule: ReclaimRule | None, service: ArrServiceName, media: Movie | Series
) -> object:
    config_ids = get_arr_service_config_ids(rule.action if rule else None, service)
    return ArrTagRuleDataResolver.resolve(service, config_ids, media)


def _build_context(
    target_scope: str,
    movie: Movie | None,
    version: MovieVersion | None,
    series: Series | None,
    season: Season | None,
    episode: Episode | None = None,
    compute_disk: bool = True,
    rule: ReclaimRule | None = None,
) -> dict[str, Any]:
    """Build the context dictionary for evaluating a rule against a specific target scope."""
    now = datetime.now(UTC)
    _resolver = DiskStatsResolver.current() if compute_disk else None
    _hardlink_resolver = (
        HardlinkResolver.current()
        if rule is None or rule_uses_hardlink_count(rule.definition)
        else None
    )
    _seerr_resolver = SeerrRequestResolver.current()
    _sonarr_resolver = SonarrRuleDataResolver.current()
    _playback_resolver = PlaybackHistoryResolver.current()
    _playback_user_resolver = PlaybackUserHistoryResolver.current()
    _watch_completion_resolver = WatchCompletionResolver.current()
    _arr_resolver = ArrRuleDataResolver.current()
    _favorites_resolver = FavoritesRuleDataResolver.current()
    _rank_resolver = RankRuleDataResolver.current()
    _collection_resolver = CollectionSiblingRuleDataResolver.current()
    if target_scope == TARGET_MOVIE_VERSION and movie and version:
        size = version.size if version.size and version.size > 0 else movie.size
        _disk = (
            _resolver.resolve(
                version.path,
                media_service_type=version.service.value,
                arr_service_type=Service.RADARR.value,
            )
            if (_resolver and version.path)
            else None
        )
        _added = version.added_at or movie.added_at
        _last_viewed = _effective_last_viewed(movie.last_viewed_at, _added)
        _file_name = version.file_name or _path_basename(version.path)
        _favorite_users = (
            _favorites_resolver.usernames(MediaType.MOVIE, movie.tmdb_id)
            if _favorites_resolver
            else RULE_VALUE_UNAVAILABLE
        )
        _favorite_user_count = (
            len(_favorite_users)
            if isinstance(_favorite_users, list)
            else RULE_VALUE_UNAVAILABLE
        )
        _collection_latest = (
            _collection_resolver.latest(movie.id)
            if _collection_resolver
            else RULE_VALUE_UNAVAILABLE
        )
        _collection_days_since_latest = (
            _days_between(_collection_latest, now)
            if isinstance(_collection_latest, datetime) or _collection_latest is None
            else RULE_VALUE_UNAVAILABLE
        )
        return {
            "library.id": [version.library_id],
            "media.title": movie.title,
            "media.path": [version.path] if version.path else [],
            "media.file_name": [_file_name] if _file_name else [],
            "media.size": size,
            "media.hardlink_count": (
                _hardlink_resolver.resolve(
                    version.path, media_service_type=version.service.value
                )
                if (_hardlink_resolver and version.path)
                else None
            )
            or RULE_VALUE_UNAVAILABLE,
            "media.year": movie.year,
            "media.container": version.container,
            "media_server.collections": version.media_server_collection_names or [],
            **_media_server_genre_context([version]),
            "media.days_since_added": _days_between(
                version.added_at or movie.added_at, now
            ),
            "arr.days_since_file_added": _days_between(version.arr_added_at, now),
            "arr.days_since_first_import": _days_between(
                movie.arr_first_import_at, now
            ),
            "watch.view_count": movie.view_count,
            "watch.last_viewed_at": _last_viewed,
            "watch.days_since_last_watched": _days_between(_last_viewed, now),
            "watch.never_watched": _never_watched(
                movie.view_count, movie.last_viewed_at, _added
            ),
            **_playback_context(_playback_resolver, TARGET_MOVIE_VERSION, version.id),
            **_user_scoped_playback_context(
                _playback_user_resolver,
                TARGET_MOVIE_VERSION,
                version.id,
                include_percent=True,
                runtime_seconds=(version.duration / 1000 if version.duration else None),
            ),
            **_watch_completion_context(
                _watch_completion_resolver, TARGET_MOVIE_VERSION, movie.tmdb_id
            ),
            "tmdb.release_date": movie.tmdb_release_date,
            "tmdb.in_collection": (
                movie.tmdb_collection_id is not None
                if movie.tmdb_collection_checked
                else None
            ),
            "tmdb.collection_name": movie.tmdb_collection_name,
            "tmdb.genres": normalize_genre_names(movie.genres) or [],
            "tmdb.original_language": normalize_language(movie.original_language),
            "tmdb.origin_country": _normalized_country_list(movie.origin_country),
            "tmdb.runtime_minutes": movie.runtime,
            "tmdb.days_since_release": _days_between(movie.tmdb_release_date, now),
            "tmdb.popularity": movie.popularity,
            "tmdb.vote_average": movie.vote_average,
            "tmdb.vote_count": movie.vote_count,
            "tmdb.id": str(movie.tmdb_id),
            "imdb.id": movie.imdb_id,
            "imdb.rating": movie.imdb_rating,
            "imdb.vote_count": movie.imdb_vote_count,
            "anilist.score": movie.anilist_score,
            "anilist.popularity": movie.anilist_popularity,
            "anilist.favourites": movie.anilist_favourites,
            "rottentomatoes.tomato_meter": movie.rottentomatoes_tomato_meter,
            "rottentomatoes.tomato_vote_count": (
                movie.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes.popcorn_meter": movie.rottentomatoes_popcorn_meter,
            "rottentomatoes.popcorn_vote_count": (
                movie.rottentomatoes_popcorn_vote_count
            ),
            "metacritic.metascore": movie.metacritic_metascore,
            "metacritic.vote_count": movie.metacritic_vote_count,
            "metacritic.user_score": movie.metacritic_user_score,
            "metacritic.user_vote_count": movie.metacritic_user_vote_count,
            "trakt.rating": movie.trakt_rating,
            "trakt.vote_count": movie.trakt_vote_count,
            "letterboxd.score": movie.letterboxd_score,
            "letterboxd.vote_count": movie.letterboxd_vote_count,
            "video.codec_family": version.video_codec_family,
            "audio.codec_family": version.audio_codec_family,
            "video.hdr": version.video_hdr,
            "video.dolby_vision": version.video_dolby_vision,
            "video.width": version.video_width,
            "video.height": version.video_height,
            "video.bitrate_kbps": _bitrate_kbps(version.video_bitrate, version.service),
            "video.bit_depth": version.video_bit_depth,
            "video.resolution": version.video_resolution,
            "audio.channels": version.audio_channels,
            "audio.track_count": version.audio_count,
            "audio.bitrate_kbps": _bitrate_kbps(version.audio_bitrate, version.service),
            "audio.languages": version.audio_languages,
            "subtitle.languages": version.subtitle_languages,
            "subtitle.track_count": version.subtitle_count,
            "subtitle.has_forced": version.subtitle_has_forced,
            "video.color_space": version.video_color_space,
            "video.color_transfer": version.video_color_transfer,
            "video.color_primaries": version.video_color_primaries,
            "media.duration": version.duration,
            "arr.tags": _arr_tags_for_rule(rule, "radarr", movie),
            "arr.movie_ids": (
                _arr_resolver.movie_ids(movie.id)
                if _arr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "arr.monitored": movie.is_monitored,
            "movie.version_count": len(movie.versions or []),
            "media_server.user_rating": (
                version.media_server_user_rating
                if version.media_server_user_rating is not None
                else movie.media_server_user_rating
            ),
            "favorites.exists": (
                bool(_favorite_users)
                if _favorite_users is not RULE_VALUE_UNAVAILABLE
                else RULE_VALUE_UNAVAILABLE
            ),
            "favorites.usernames": _favorite_users,
            "favorites.user_count": (_favorite_user_count),
            "collection.latest_sibling_watched_at": _collection_latest,
            "collection.days_since_latest_sibling_watched": _collection_days_since_latest,
            "seerr.requested": (
                _seerr_resolver.resolve(MediaType.MOVIE, movie.tmdb_id)
                if _seerr_resolver
                else None
            ),
            "seerr.last_requested_at": (
                _seerr_resolver.resolve_latest_active_request_at(
                    MediaType.MOVIE, movie.tmdb_id
                )
                if _seerr_resolver
                else None
            ),
            "seerr.days_since_last_requested": (
                _days_between(
                    _seerr_resolver.resolve_latest_active_request_at(
                        MediaType.MOVIE, movie.tmdb_id
                    ),
                    now,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requested_by_user_ids": (
                _seerr_resolver.resolve_requester_ids(MediaType.MOVIE, movie.tmdb_id)
                if _seerr_resolver
                else None
            ),
            "seerr.requester_has_watched": (
                _seerr_resolver.resolve_requester_has_watched(
                    MediaType.MOVIE, movie.tmdb_id
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_watched_after_request": (
                _seerr_resolver.resolve_requester_watched_after_request(
                    MediaType.MOVIE, movie.tmdb_id
                )
                if _seerr_resolver
                else None
            ),
            "disk.free_bytes": _disk[0] if _disk else None,
            "disk.free_percent": _disk[1] if _disk else None,
        }

    if target_scope == TARGET_SERIES and series:
        refs = series.service_refs or []
        _collections = _collection_names_from_series_refs(refs)
        _series_ref = next((ref for ref in refs if ref.path), None)
        _series_path = _series_ref.path if _series_ref else None
        _series_file_names = [
            file_name
            for file_name in (_path_basename(ref.path) for ref in refs)
            if file_name
        ]
        _disk = (
            _resolver.resolve(
                _series_path,
                media_service_type=_series_ref.service.value if _series_ref else None,
                arr_service_type=Service.SONARR.value,
            )
            if (_resolver and _series_path)
            else None
        )
        _last_viewed = _effective_last_viewed(series.last_viewed_at, series.added_at)
        _favorite_users = (
            _favorites_resolver.usernames(MediaType.SERIES, series.tmdb_id)
            if _favorites_resolver
            else RULE_VALUE_UNAVAILABLE
        )
        _favorite_user_count = (
            len(_favorite_users)
            if isinstance(_favorite_users, list)
            else RULE_VALUE_UNAVAILABLE
        )
        series_fully_watched, series_watched_percent = _series_watch_progress(series)
        return {
            "library.id": [ref.library_id for ref in refs if ref.library_id],
            "media.title": series.title,
            "media.path": [ref.path for ref in refs if ref.path],
            "media.file_name": _series_file_names,
            "media.size": series.size,
            "media.hardlink_count": (
                _hardlink_resolver.resolve_episodes(
                    (ep for s_item in series.seasons for ep in s_item.episodes),
                    refs,
                )
                if _hardlink_resolver
                else None
            )
            or RULE_VALUE_UNAVAILABLE,
            "media.year": series.year,
            "media_server.collections": _collections,
            **_media_server_genre_context(refs),
            "media.days_since_added": _days_between(series.added_at, now),
            "arr.days_since_file_added": _days_between(series.arr_added_at, now),
            "arr.days_since_first_import": _days_between(
                series.arr_first_import_at, now
            ),
            "watch.view_count": series.view_count,
            "watch.last_viewed_at": _last_viewed,
            "watch.days_since_last_watched": _days_between(_last_viewed, now),
            "watch.never_watched": _never_watched(
                series.view_count, series.last_viewed_at, series.added_at
            ),
            **_playback_context(_playback_resolver, TARGET_SERIES, series.id),
            **_user_scoped_playback_context(
                _playback_user_resolver, TARGET_SERIES, series.id
            ),
            **_watch_completion_context(
                _watch_completion_resolver, TARGET_SERIES, series.tmdb_id
            ),
            "tmdb.first_air_date": series.tmdb_first_air_date,
            "tmdb.last_air_date": series.tmdb_last_air_date,
            "tmdb.days_since_first_air_date": _days_between(
                series.tmdb_first_air_date, now
            ),
            "tmdb.days_since_last_air_date": _days_between(
                series.tmdb_last_air_date, now
            ),
            "tmdb.popularity": series.popularity,
            "tmdb.vote_average": series.vote_average,
            "tmdb.vote_count": series.vote_count,
            "tmdb.id": str(series.tmdb_id),
            "tmdb.genres": normalize_genre_names(series.genres) or [],
            "tmdb.original_language": normalize_language(series.original_language),
            "tmdb.origin_country": _normalized_country_list(series.origin_country),
            "imdb.id": series.imdb_id,
            "imdb.rating": series.imdb_rating,
            "imdb.vote_count": series.imdb_vote_count,
            "tvdb.id": series.tvdb_id,
            "anilist.score": series.anilist_score,
            "anilist.popularity": series.anilist_popularity,
            "anilist.favourites": series.anilist_favourites,
            "rottentomatoes.tomato_meter": series.rottentomatoes_tomato_meter,
            "rottentomatoes.tomato_vote_count": (
                series.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes.popcorn_meter": series.rottentomatoes_popcorn_meter,
            "rottentomatoes.popcorn_vote_count": (
                series.rottentomatoes_popcorn_vote_count
            ),
            "metacritic.metascore": series.metacritic_metascore,
            "metacritic.vote_count": series.metacritic_vote_count,
            "metacritic.user_score": series.metacritic_user_score,
            "metacritic.user_vote_count": series.metacritic_user_vote_count,
            "trakt.rating": series.trakt_rating,
            "trakt.vote_count": series.trakt_vote_count,
            "letterboxd.score": series.letterboxd_score,
            "letterboxd.vote_count": series.letterboxd_vote_count,
            "series.status": series.status,
            "series.tmdb_season_count": series.season_count,
            "series.library_season_count": _library_season_count(series),
            "series.fully_watched": (
                series_fully_watched
                if series_fully_watched is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "series.watched_percent": (
                series_watched_percent
                if series_watched_percent is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "video.codec_family": series.video_codec_families,
            "audio.codec_family": series.audio_codec_families,
            "video.hdr": series.has_hdr,
            "video.dolby_vision": series.has_dolby_vision,
            "video.width": series.max_video_width,
            "video.height": series.max_video_height,
            "audio.channels": series.max_audio_channels,
            "subtitle.languages": series.subtitle_languages,
            "arr.tags": _arr_tags_for_rule(rule, "sonarr", series),
            "arr.series_ids": (
                _arr_resolver.series_ids(series.id)
                if _arr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "arr.monitored": series.is_monitored,
            "media_server.user_rating": series.media_server_user_rating,
            "favorites.exists": (
                bool(_favorite_users)
                if _favorite_users is not RULE_VALUE_UNAVAILABLE
                else RULE_VALUE_UNAVAILABLE
            ),
            "favorites.usernames": _favorite_users,
            "favorites.user_count": (_favorite_user_count),
            "sonarr.latest_season_has_unaired_episodes": (
                _sonarr_resolver.resolve(
                    series.id, "sonarr.latest_season_has_unaired_episodes"
                )
                if _sonarr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "sonarr.latest_season_has_finale": (
                _sonarr_resolver.resolve(series.id, "sonarr.latest_season_has_finale")
                if _sonarr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "sonarr.series_status": (
                _sonarr_resolver.resolve(series.id, "sonarr.series_status")
                if _sonarr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "seerr.requested": (
                _seerr_resolver.resolve(MediaType.SERIES, series.tmdb_id)
                if _seerr_resolver
                else None
            ),
            "seerr.last_requested_at": (
                _seerr_resolver.resolve_latest_active_request_at(
                    MediaType.SERIES, series.tmdb_id
                )
                if _seerr_resolver
                else None
            ),
            "seerr.days_since_last_requested": (
                _days_between(
                    _seerr_resolver.resolve_latest_active_request_at(
                        MediaType.SERIES, series.tmdb_id
                    ),
                    now,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requested_by_user_ids": (
                _seerr_resolver.resolve_requester_ids(MediaType.SERIES, series.tmdb_id)
                if _seerr_resolver
                else None
            ),
            "seerr.requester_has_watched": (
                _seerr_resolver.resolve_requester_has_watched(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SERIES,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_watched_after_request": (
                _seerr_resolver.resolve_requester_watched_after_request(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SERIES,
                )
                if _seerr_resolver
                else None
            ),
            "disk.free_bytes": _disk[0] if _disk else None,
            "disk.free_percent": _disk[1] if _disk else None,
        }

    if target_scope == TARGET_SEASON and series and season:
        refs = series.service_refs or []
        _collections = _collection_names_from_series_refs(refs)
        _season_file_name = _path_basename(season.path)
        non_special_nums = sorted(
            s.season_number for s in (series.seasons or []) if s.season_number > 0
        )
        season_fully_watched, season_watched_percent = _season_watch_progress(season)
        max_season = non_special_nums[-1] if non_special_nums else 0
        if season.season_number > 0 and season.season_number in non_special_nums:
            seasons_from_latest: int | None = (
                len(non_special_nums) - 1 - non_special_nums.index(season.season_number)
            )
            is_latest_season = season.season_number == max_season
        else:
            seasons_from_latest = None
            is_latest_season = False
        is_oldest_season = (
            bool(non_special_nums) and season.season_number == non_special_nums[0]
        )
        _disk = (
            _resolver.resolve(
                season.path,
                media_service_type=_media_service_type_for_path(season.path, refs),
                arr_service_type=Service.SONARR.value,
            )
            if (_resolver and season.path)
            else None
        )
        _last_viewed = _effective_last_viewed(season.last_viewed_at, season.added_at)
        _favorite_users = (
            _favorites_resolver.usernames(MediaType.SERIES, series.tmdb_id)
            if _favorites_resolver
            else RULE_VALUE_UNAVAILABLE
        )
        _favorite_user_count = (
            len(_favorite_users)
            if isinstance(_favorite_users, list)
            else RULE_VALUE_UNAVAILABLE
        )
        return {
            "library.id": [ref.library_id for ref in refs if ref.library_id],
            "media.title": series.title,
            # The season's own folder, falling back to the series roots only
            # when the provider does not report one. A merged library holds one
            # series under two Arr roots, and the series-level paths cannot say
            # which of them this season's files are actually under.
            "media.path": (
                [season.path] if season.path else [ref.path for ref in refs if ref.path]
            ),
            "media.file_name": [_season_file_name] if _season_file_name else [],
            "media.size": season.size,
            "media.hardlink_count": (
                _hardlink_resolver.resolve_episodes(season.episodes, refs)
                if _hardlink_resolver
                else None
            )
            or RULE_VALUE_UNAVAILABLE,
            "media.year": series.year,
            "media_server.collections": _collections,
            **_media_server_genre_context(refs),
            "media.days_since_added": _days_between(season.added_at, now),
            "arr.days_since_file_added": _days_between(season.arr_added_at, now),
            "watch.view_count": season.view_count,
            "watch.last_viewed_at": _last_viewed,
            "watch.days_since_last_watched": _days_between(_last_viewed, now),
            "watch.never_watched": _never_watched(
                season.view_count, season.last_viewed_at, season.added_at
            ),
            **_playback_context(_playback_resolver, TARGET_SEASON, season.id),
            **_user_scoped_playback_context(
                _playback_user_resolver, TARGET_SEASON, season.id
            ),
            **_watch_completion_context(
                _watch_completion_resolver,
                TARGET_SEASON,
                series.tmdb_id,
                season_number=season.season_number,
            ),
            "season.air_date": season.air_date,
            "season.days_since_air_date": _days_between(season.air_date, now),
            "season.season_number": season.season_number,
            "season.episode_count": season.episode_count,
            "season.fully_watched": (
                season_fully_watched
                if season_fully_watched is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "season.watched_percent": (
                season_watched_percent
                if season_watched_percent is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "season.is_latest_season": is_latest_season,
            "season.seasons_from_latest": seasons_from_latest,
            "season.is_oldest_season": is_oldest_season,
            "season.days_since_watched_this_or_earlier": _days_since_watched_this_or_earlier(
                series, season.season_number, now
            ),
            **_sonarr_season_context(
                _sonarr_resolver, series.id, season.season_number, now, TARGET_SEASON
            ),
            "season.position_by_air_date": (
                _rank_resolver.season_rank(season.id)
                if _rank_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "tmdb.first_air_date": series.tmdb_first_air_date,
            "tmdb.last_air_date": series.tmdb_last_air_date,
            "tmdb.days_since_first_air_date": _days_between(
                series.tmdb_first_air_date, now
            ),
            "tmdb.days_since_last_air_date": _days_between(
                series.tmdb_last_air_date, now
            ),
            "tmdb.popularity": series.popularity,
            "tmdb.vote_average": series.vote_average,
            "tmdb.vote_count": series.vote_count,
            "tmdb.id": str(series.tmdb_id),
            "tmdb.genres": normalize_genre_names(series.genres) or [],
            "tmdb.original_language": normalize_language(series.original_language),
            "tmdb.origin_country": _normalized_country_list(series.origin_country),
            "imdb.id": series.imdb_id,
            "imdb.rating": series.imdb_rating,
            "imdb.vote_count": series.imdb_vote_count,
            "tvdb.id": series.tvdb_id,
            "anilist.score": series.anilist_score,
            "anilist.popularity": series.anilist_popularity,
            "anilist.favourites": series.anilist_favourites,
            "rottentomatoes.tomato_meter": series.rottentomatoes_tomato_meter,
            "rottentomatoes.tomato_vote_count": (
                series.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes.popcorn_meter": series.rottentomatoes_popcorn_meter,
            "rottentomatoes.popcorn_vote_count": (
                series.rottentomatoes_popcorn_vote_count
            ),
            "metacritic.metascore": series.metacritic_metascore,
            "metacritic.vote_count": series.metacritic_vote_count,
            "metacritic.user_score": series.metacritic_user_score,
            "metacritic.user_vote_count": series.metacritic_user_vote_count,
            "trakt.rating": series.trakt_rating,
            "trakt.vote_count": series.trakt_vote_count,
            "letterboxd.score": series.letterboxd_score,
            "letterboxd.vote_count": series.letterboxd_vote_count,
            "series.status": series.status,
            "series.tmdb_season_count": series.season_count,
            "series.library_season_count": _library_season_count(series),
            "video.codec_family": season.video_codec_families,
            "audio.codec_family": season.audio_codec_families,
            "video.hdr": season.has_hdr,
            "video.dolby_vision": season.has_dolby_vision,
            "video.width": season.max_video_width,
            "video.height": season.max_video_height,
            "audio.channels": season.max_audio_channels,
            "audio.languages": season.audio_languages,
            "subtitle.languages": season.subtitle_languages,
            "arr.tags": _arr_tags_for_rule(rule, "sonarr", series),
            "arr.series_ids": (
                _arr_resolver.series_ids(series.id)
                if _arr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "arr.monitored": season.is_monitored,
            "media_server.user_rating": (
                season.media_server_user_rating
                if season.media_server_user_rating is not None
                else series.media_server_user_rating
            ),
            "favorites.exists": (
                bool(_favorite_users)
                if _favorite_users is not RULE_VALUE_UNAVAILABLE
                else RULE_VALUE_UNAVAILABLE
            ),
            "favorites.usernames": _favorite_users,
            "favorites.user_count": (_favorite_user_count),
            "sonarr.series_status": (
                _sonarr_resolver.resolve(series.id, "sonarr.series_status")
                if _sonarr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "seerr.requested": (
                _seerr_resolver.resolve(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SEASON,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.last_requested_at": (
                _seerr_resolver.resolve_latest_active_request_at(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SEASON,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.days_since_last_requested": (
                _days_between(
                    _seerr_resolver.resolve_latest_active_request_at(
                        MediaType.SERIES,
                        series.tmdb_id,
                        target_scope=TARGET_SEASON,
                        season_number=season.season_number,
                    ),
                    now,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requested_by_user_ids": (
                _seerr_resolver.resolve_requester_ids(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SEASON,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_has_watched": (
                _seerr_resolver.resolve_requester_has_watched(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SEASON,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_watched_after_request": (
                _seerr_resolver.resolve_requester_watched_after_request(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_SEASON,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "disk.free_bytes": _disk[0] if _disk else None,
            "disk.free_percent": _disk[1] if _disk else None,
        }

    if target_scope == TARGET_EPISODE and series and season and episode:
        refs = series.service_refs or []
        _collections = _collection_names_from_series_refs(refs)
        _episode_file_name = _path_basename(episode.path)
        season_fully_watched_ep, season_watched_percent_ep = _season_watch_progress(
            season
        )
        non_special_nums_ep = sorted(
            s.season_number for s in (series.seasons or []) if s.season_number > 0
        )
        max_season_ep = non_special_nums_ep[-1] if non_special_nums_ep else 0
        if season.season_number > 0 and season.season_number in non_special_nums_ep:
            seasons_from_latest_ep: int | None = (
                len(non_special_nums_ep)
                - 1
                - non_special_nums_ep.index(season.season_number)
            )
            is_latest_season_ep = season.season_number == max_season_ep
        else:
            seasons_from_latest_ep = None
            is_latest_season_ep = False
        is_oldest_season_ep = (
            bool(non_special_nums_ep) and season.season_number == non_special_nums_ep[0]
        )
        _disk = (
            _resolver.resolve(
                episode.path,
                media_service_type=_media_service_type_for_path(episode.path, refs),
                arr_service_type=Service.SONARR.value,
            )
            if (_resolver and episode.path)
            else None
        )
        _last_viewed_ep = _effective_last_viewed(
            episode.last_viewed_at, season.added_at
        )
        _favorite_users = (
            _favorites_resolver.usernames(MediaType.SERIES, series.tmdb_id)
            if _favorites_resolver
            else RULE_VALUE_UNAVAILABLE
        )
        _favorite_user_count = (
            len(_favorite_users)
            if isinstance(_favorite_users, list)
            else RULE_VALUE_UNAVAILABLE
        )
        return {
            "library.id": [ref.library_id for ref in refs if ref.library_id],
            "media.title": series.title,
            "media.path": [episode.path] if episode.path else [],
            "media.file_name": [_episode_file_name] if _episode_file_name else [],
            "media.size": episode.size,
            "media.hardlink_count": (
                _hardlink_resolver.resolve_episodes((episode,), refs)
                if _hardlink_resolver
                else None
            )
            or RULE_VALUE_UNAVAILABLE,
            "media.year": series.year,
            "media_server.collections": _collections,
            **_media_server_genre_context(refs),
            "media.days_since_added": _days_between(season.added_at, now),
            "arr.days_since_file_added": _days_between(episode.arr_added_at, now),
            "watch.view_count": episode.view_count,
            "watch.last_viewed_at": _last_viewed_ep,
            "watch.days_since_last_watched": _days_between(_last_viewed_ep, now),
            "watch.never_watched": _never_watched(
                episode.view_count, episode.last_viewed_at, season.added_at
            ),
            **_playback_context(_playback_resolver, TARGET_EPISODE, episode.id),
            **_user_scoped_playback_context(
                _playback_user_resolver,
                TARGET_EPISODE,
                episode.id,
                include_percent=True,
                runtime_seconds=episode.runtime,
            ),
            **_watch_completion_context(
                _watch_completion_resolver,
                TARGET_EPISODE,
                series.tmdb_id,
                season_number=season.season_number,
                episode_number=episode.episode_number,
            ),
            "episode.number": episode.episode_number,
            "episode.position_by_air_date": (
                _rank_resolver.episode_rank(episode.id)
                if _rank_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "episode.season_number": season.season_number,
            "episode.air_date": episode.air_date,
            "episode.days_since_air_date": _days_between(episode.air_date, now),
            "season.season_number": season.season_number,
            "season.episode_count": season.episode_count,
            "season.fully_watched": (
                season_fully_watched_ep
                if season_fully_watched_ep is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "season.watched_percent": (
                season_watched_percent_ep
                if season_watched_percent_ep is not None
                else RULE_VALUE_UNAVAILABLE
            ),
            "season.is_latest_season": is_latest_season_ep,
            "season.seasons_from_latest": seasons_from_latest_ep,
            "season.is_oldest_season": is_oldest_season_ep,
            "season.days_since_watched_this_or_earlier": _days_since_watched_this_or_earlier(
                series, season.season_number, now
            ),
            **_sonarr_season_context(
                _sonarr_resolver, series.id, season.season_number, now, TARGET_EPISODE
            ),
            "season.position_by_air_date": (
                _rank_resolver.season_rank(season.id)
                if _rank_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "season.air_date": season.air_date,
            "season.days_since_air_date": _days_between(season.air_date, now),
            "tmdb.first_air_date": series.tmdb_first_air_date,
            "tmdb.last_air_date": series.tmdb_last_air_date,
            "tmdb.days_since_first_air_date": _days_between(
                series.tmdb_first_air_date, now
            ),
            "tmdb.days_since_last_air_date": _days_between(
                series.tmdb_last_air_date, now
            ),
            "tmdb.popularity": series.popularity,
            "tmdb.vote_average": series.vote_average,
            "tmdb.vote_count": series.vote_count,
            "tmdb.id": str(series.tmdb_id),
            "tmdb.genres": normalize_genre_names(series.genres) or [],
            "tmdb.original_language": normalize_language(series.original_language),
            "tmdb.origin_country": _normalized_country_list(series.origin_country),
            "imdb.id": series.imdb_id,
            "imdb.rating": series.imdb_rating,
            "imdb.vote_count": series.imdb_vote_count,
            "tvdb.id": series.tvdb_id,
            "anilist.score": series.anilist_score,
            "anilist.popularity": series.anilist_popularity,
            "anilist.favourites": series.anilist_favourites,
            "rottentomatoes.tomato_meter": series.rottentomatoes_tomato_meter,
            "rottentomatoes.tomato_vote_count": (
                series.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes.popcorn_meter": series.rottentomatoes_popcorn_meter,
            "rottentomatoes.popcorn_vote_count": (
                series.rottentomatoes_popcorn_vote_count
            ),
            "metacritic.metascore": series.metacritic_metascore,
            "metacritic.vote_count": series.metacritic_vote_count,
            "metacritic.user_score": series.metacritic_user_score,
            "metacritic.user_vote_count": series.metacritic_user_vote_count,
            "trakt.rating": series.trakt_rating,
            "trakt.vote_count": series.trakt_vote_count,
            "letterboxd.score": series.letterboxd_score,
            "letterboxd.vote_count": series.letterboxd_vote_count,
            "series.status": series.status,
            "series.tmdb_season_count": series.season_count,
            "series.library_season_count": _library_season_count(series),
            "arr.tags": _arr_tags_for_rule(rule, "sonarr", series),
            "arr.series_ids": (
                _arr_resolver.series_ids(series.id)
                if _arr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "arr.monitored": season.is_monitored,
            "media_server.user_rating": (
                episode.media_server_user_rating
                if episode.media_server_user_rating is not None
                else season.media_server_user_rating
                if season.media_server_user_rating is not None
                else series.media_server_user_rating
            ),
            "favorites.exists": (
                bool(_favorite_users)
                if _favorite_users is not RULE_VALUE_UNAVAILABLE
                else RULE_VALUE_UNAVAILABLE
            ),
            "favorites.usernames": _favorite_users,
            "favorites.user_count": (_favorite_user_count),
            "sonarr.series_status": (
                _sonarr_resolver.resolve(series.id, "sonarr.series_status")
                if _sonarr_resolver
                else RULE_VALUE_UNAVAILABLE
            ),
            "seerr.requested": (
                _seerr_resolver.resolve(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_EPISODE,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.last_requested_at": (
                _seerr_resolver.resolve_latest_active_request_at(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_EPISODE,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.days_since_last_requested": (
                _days_between(
                    _seerr_resolver.resolve_latest_active_request_at(
                        MediaType.SERIES,
                        series.tmdb_id,
                        target_scope=TARGET_EPISODE,
                        season_number=season.season_number,
                    ),
                    now,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requested_by_user_ids": (
                _seerr_resolver.resolve_requester_ids(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_EPISODE,
                    season_number=season.season_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_has_watched": (
                _seerr_resolver.resolve_requester_has_watched(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_EPISODE,
                    season_number=season.season_number,
                    episode_number=episode.episode_number,
                )
                if _seerr_resolver
                else None
            ),
            "seerr.requester_watched_after_request": (
                _seerr_resolver.resolve_requester_watched_after_request(
                    MediaType.SERIES,
                    series.tmdb_id,
                    target_scope=TARGET_EPISODE,
                    season_number=season.season_number,
                    episode_number=episode.episode_number,
                )
                if _seerr_resolver
                else None
            ),
            "disk.free_bytes": _disk[0] if _disk else None,
            "disk.free_percent": _disk[1] if _disk else None,
        }

    return {}


def _evaluate_node(
    node: dict[str, Any],
    context: dict[str, Any],
    matched: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Recursively evaluate a rule node against the provided context, updating the matched
    fields and reasons for the evaluation.
    """
    if _node_is_disabled(node):
        return True
    if node.get("type") == "group":
        op = str(node.get("op", "")).lower()
        if op not in {"and", "or"}:
            return False
        children = node.get("children")
        if not isinstance(children, list) or not children:
            return False
        if not all(isinstance(child, dict) for child in children):
            return False
        active_children = [child for child in children if not _node_is_disabled(child)]
        if not active_children:
            return True
        if op == "or":
            branch_matches: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
            for child in active_children:
                child_matched: dict[str, Any] = {}
                child_reasons: list[dict[str, Any]] = []
                if _evaluate_node(child, context, child_matched, child_reasons):
                    branch_matches.append((child_matched, child_reasons))
            if not branch_matches:
                return False
            for child_matched, child_reasons in branch_matches:
                matched.update(child_matched)
                reasons.extend(child_reasons)
            return True

        for child in active_children:
            if not _evaluate_node(child, context, matched, reasons):
                return False
        return True

    if node.get("type") != "condition":
        return False

    return _evaluate_condition(node, context, matched, reasons)


def _evaluate_condition(
    condition: dict[str, Any],
    context: dict[str, Any],
    matched: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Evaluate a single condition node against the provided context, updating the matched
    fields and reasons for the evaluation.
    """
    field = str(condition.get("field", ""))
    operator = str(condition.get("operator", ""))
    expected = condition.get("value")
    actual = context.get(field)
    if field in USER_SCOPED_PLAYBACK_FIELDS:
        state, actual = _evaluate_user_scoped_condition(
            actual, expected, operator, field=field
        )
        expected = expected.get("amount") if isinstance(expected, dict) else None
        if "_support_conditions" in context:
            context["_support_conditions"][id(condition)] = (state, actual)
        if not state:
            return False
    else:
        state = _matches_operator(actual, operator, expected, field=field)
        if "_support_conditions" in context:
            context["_support_conditions"][id(condition)] = (
                None if actual is RULE_VALUE_UNAVAILABLE else state,
                actual,
            )
        if not state:
            return False
    matched[field] = actual.isoformat() if isinstance(actual, datetime) else actual
    reason = _build_reason_condition(field, operator, expected, actual, context)
    if field in HISTORY_RULE_FIELDS:
        sources = context.get("_history_sources", [])
        sources = sources if isinstance(sources, list) else []
        reason["history_sources"] = sources
        if sources:
            summary = ", ".join(
                f"{source['server']} ({source['provider'].replace('_', ' ').title()})"
                for source in sources
            )
            reason["display"] = f"{reason['display']} [History: {summary}]"
    reasons.append(reason)
    return True


def _matches_operator(
    actual: Any, operator: str, expected: Any, *, field: str | None = None
) -> bool:
    """Evaluate a single condition operator against the provided actual and expected values."""
    if actual is RULE_VALUE_UNAVAILABLE:
        return False
    if operator == "exists":
        if field in LANGUAGE_FIELDS:
            return bool(_normalized_language_values(actual))
        return _exists(actual)
    if operator == "not_exists":
        if field in LANGUAGE_FIELDS:
            return not _normalized_language_values(actual)
        return not _exists(actual)
    if operator == "is_true":
        return actual is True
    if operator == "is_false":
        return actual is False
    if operator in REGEX_OPERATORS:
        matched = _matches_any_regex(_as_list(actual), _as_list(expected), field=field)
        if matched is None:  # no valid pattern: fail closed for both operators
            return False
        return matched if operator == "matches_any_regex" else not matched
    if operator in LIST_OPERATORS:
        return _matches_list_operator(actual, operator, expected, field=field)
    if operator in TAG_SUBSTRING_OPERATORS:
        needles = [_normalize(item) for item in _as_list(expected) if _exists(item)]
        if not needles:
            return False
        haystacks = [_normalize(item) for item in _as_list(actual) if _exists(item)]
        found = any(needle in haystack for haystack in haystacks for needle in needles)
        return found if operator == "contains_substring" else not found
    if (field in MULTI_VALUE_TEXT_FIELDS or field == "media.path") and operator in {
        "equals",
        "not_equals",
    }:
        # A scope can hold several paths -- one per Arr instance at series
        # scope. Testing only the first made the result depend on row order.
        list_operator = "contains_any" if operator == "equals" else "not_contains_any"
        return _matches_list_operator(actual, list_operator, expected, field=field)
    if operator in {"before", "on_or_before", "after", "on_or_after"}:
        left_date = _date_value(_first_scalar(actual))
        right_date = _date_value(_first_scalar(expected))
        if left_date is None or right_date is None:
            return False
        if operator == "before":
            return left_date < right_date
        if operator == "on_or_before":
            return left_date <= right_date
        if operator == "after":
            return left_date > right_date
        if operator == "on_or_after":
            return left_date >= right_date
        return False

    left = _first_scalar(actual)
    right = _first_scalar(expected)
    if left is None or right is None:
        return False
    if operator == "equals":
        if field == "media.path":
            return _matches_path_prefix(left, right)
        left_number = _number(left)
        right_number = _number(right)
        if left_number is not None and right_number is not None:
            return left_number == right_number
        return _normalize(left) == _normalize(right)
    if operator == "not_equals":
        if field == "media.path":
            return not _matches_path_prefix(left, right)
        left_number = _number(left)
        right_number = _number(right)
        if left_number is not None and right_number is not None:
            return left_number != right_number
        return _normalize(left) != _normalize(right)

    left_number = _number(left)
    right_number = _number(right)
    if left_number is None or right_number is None:
        return False
    if operator == "greater_than":
        return left_number > right_number
    if operator == "greater_than_or_equal":
        return left_number >= right_number
    if operator == "less_than":
        return left_number < right_number
    if operator == "less_than_or_equal":
        return left_number <= right_number
    return False


def _matches_list_operator(
    actual: Any,
    operator: str,
    expected: Any,
    *,
    field: str | None = None,
) -> bool:
    """Evaluate a list operator against the provided actual and expected values."""
    if field == "media.path":
        actual_paths = [
            normalize_fpath(value, lower=True)
            for value in _as_list(actual)
            if _exists(value)
        ]
        expected_paths = [
            normalize_fpath(value, lower=True, strip_ending_slash=True)
            for value in _as_list(expected)
            if _exists(value)
        ]
        if not expected_paths:
            return False
        has_any = any(
            _matches_path_prefix(actual_path, expected_path)
            for actual_path in actual_paths
            for expected_path in expected_paths
        )
        has_all = all(
            any(
                _matches_path_prefix(actual_path, expected_path)
                for actual_path in actual_paths
            )
            for expected_path in expected_paths
        )
        if operator in {"in", "contains_any"}:
            return has_any
        if operator in {"not_in", "not_contains_any"}:
            return not has_any
        if operator == "contains_all":
            return has_all
        if operator == "not_contains_all":
            return not has_all
        return False

    if field in PLAYBACK_USERNAME_FIELDS:
        actual_names = {
            _normalize(value) for value in _as_list(actual) if _exists(value)
        }
        expected_groups = [
            _expand_playback_username(value)
            for value in _as_list(expected)
            if _exists(value)
        ]
        if not expected_groups:
            return False
        return _list_operator_result(
            operator,
            has_any=any(group & actual_names for group in expected_groups),
            has_all=all(group & actual_names for group in expected_groups),
        )

    if field in LANGUAGE_FIELDS:
        actual_values = _normalized_language_values(actual)
        expected_values = _normalized_language_values(expected)
    elif field in COUNTRY_FIELDS:
        actual_values = _normalized_country_values(actual)
        expected_values = _normalized_country_values(expected)
    else:
        actual_values = {
            _normalize(value) for value in _as_list(actual) if _exists(value)
        }
        expected_values = {
            _normalize(value) for value in _as_list(expected) if _exists(value)
        }
    if field in FAIL_CLOSED_LIST_FIELDS and (not actual_values or not expected_values):
        return False
    if not expected_values:
        return False
    return _list_operator_result(
        operator,
        has_any=bool(actual_values & expected_values),
        has_all=expected_values.issubset(actual_values),
    )


def _list_operator_result(operator: str, *, has_any: bool, has_all: bool) -> bool:
    if operator in {"in", "contains_any"}:
        return has_any
    if operator in {"not_in", "not_contains_any"}:
        return not has_any
    if operator == "contains_all":
        return has_all
    if operator == "not_contains_all":
        return not has_all
    return False


def _normalized_language_values(value: Any) -> set[str]:
    return {
        normalized
        for item in _as_list(value)
        if (normalized := normalize_language(item)) is not None
    }


def _normalized_country_values(value: Any) -> set[str]:
    return {
        normalized
        for item in _as_list(value)
        if (normalized := str(item or "").strip().upper())
    }


def _normalized_country_list(value: Any) -> list[str]:
    return sorted(_normalized_country_values(value))


def _sonarr_season_context(
    resolver: SonarrRuleDataResolver | None,
    series_id: int | None,
    season_number: int,
    now: datetime,
    target_scope: str,
) -> dict[str, object]:
    if resolver is None:
        return _unavailable_sonarr_season_context(target_scope)
    return resolver.season_context(series_id, season_number, now, target_scope)


def _unavailable_sonarr_season_context(target_scope: str) -> dict[str, object]:
    fields = (
        SONARR_SEASON_RULE_FIELDS
        if target_scope == TARGET_SEASON
        else SONARR_SEASON_AIR_RULE_FIELDS
    )
    return dict.fromkeys(fields, RULE_VALUE_UNAVAILABLE)


def _library_season_count(series: Series) -> int:
    return sum(1 for season in (series.seasons or []) if season.season_number > 0)


def _bitrate_kbps(value: Any, service: Service) -> float | int | None:
    bitrate = _number(value)
    if bitrate is None:
        return None
    if service in {Service.JELLYFIN, Service.EMBY}:
        bitrate /= 1000
    return int(bitrate) if bitrate.is_integer() else bitrate


def _matches_path_prefix(actual: Any, expected: Any) -> bool:
    """Return True when ``actual`` is exactly ``expected`` or a child path of it."""
    actual_path = normalize_fpath(actual, lower=True)
    expected_path = normalize_fpath(expected, lower=True, strip_ending_slash=True)
    if not actual_path or not expected_path:
        return False
    return actual_path == expected_path or actual_path.startswith(f"{expected_path}/")


def _matches_any_regex(
    values: list[Any], patterns: list[Any], *, field: str | None = None
) -> bool | None:
    """Return whether any value matches any regex pattern.

    Returns ``None`` when no supplied pattern compiles, so callers can fail
    closed for both the positive and negated operators. Path fields are
    path-normalized; all other fields (e.g. ``arr.tags``) use plain string
    normalization.
    """
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        if not _exists(pattern):
            continue
        try:
            compiled.append(re.compile(str(pattern), re.IGNORECASE))
        except re.error:
            continue
    if not compiled:
        return None
    if field in PATH_FIELDS:
        normalized_values = [
            normalize_fpath(value, lower=True) for value in values if _exists(value)
        ]
    else:
        normalized_values = [_normalize(value) for value in values if _exists(value)]
    return any(regex.search(value) for regex in compiled for value in normalized_values)


def _path_basename(path: str | None) -> str | None:
    """Return the basename component of a path, normalized for slash style."""
    if not path:
        return None
    normalized = normalize_fpath(path)
    if not normalized:
        return None
    name = normalized.rsplit("/", 1)[-1].strip()
    return name or None


def _effective_last_viewed(
    last_viewed_at: datetime | None,
    added_at: datetime | None,
) -> datetime | None:
    """Return None if the item was re added after its last watch.

    When a file is deleted and re added the media server preserves the old
    watch timestamp, making days_since_last_watched appear artificially low
    for the current copy. Returning None causes the date based watch fields
    to evaluate as if the current copy was never watched, which is correct.
    """
    if last_viewed_at and added_at and added_at > last_viewed_at:
        return None
    return last_viewed_at


def _days_since_watched_this_or_earlier(
    series: Series, season_number: int, now: datetime
) -> int | None:
    """Return days since the latest watch in this or any earlier regular season.

    Seasons are ordered by number and specials are ignored. Each season's watch
    time is already merged across users and media servers, and one from before
    the season's current copy was added does not count. None means none of
    these seasons has been watched.
    """
    if season_number <= 0:
        return None
    latest = max(
        (
            last_viewed
            for s in series.seasons or []
            if 0 < s.season_number <= season_number
            and (last_viewed := _effective_last_viewed(s.last_viewed_at, s.added_at))
        ),
        default=None,
    )
    return _days_between(latest, now)


def _never_watched(
    view_count: int | None,
    last_viewed_at: datetime | None,
    added_at: datetime | None,
) -> bool:
    """Return whether neither the view count nor watch timestamp proves a watch.

    Providers can report a valid timestamp with a zero count (notably for series),
    or a positive count without a timestamp. Either is evidence that the item was
    watched. A timestamp from before the current copy was added remains stale and
    intentionally treats that copy as never watched.
    """
    effective_last_viewed = _effective_last_viewed(last_viewed_at, added_at)
    if effective_last_viewed is not None:
        return False
    if last_viewed_at is not None:
        return True
    return (view_count or 0) == 0


def _season_watch_counts(season: Season) -> tuple[int, int] | None:
    """Return (watched, expected) episode counts for a season, or None if unknown.

    Sonarr's canonical episode inventory is the denominator. This prevents a season
    with every downloaded episode watched from appearing complete while Sonarr knows
    about missing or future episodes.

    Staleness is judged per episode, since replacing one file must not discard the
    recorded watch state of the rest of the season.
    """
    expected_episode_numbers = set(season.sonarr_episode_numbers or [])
    if not expected_episode_numbers:
        return None

    episodes = season.episodes or []
    watched_episode_numbers: set[int] = set()
    for episode in episodes:
        if episode.episode_number not in expected_episode_numbers:
            continue
        # Compare against this episode's own added date. Using the season's
        # would let one upgraded episode mark every other episode in the season
        # as never watched. Fall back to the season only when unknown.
        effective_last_viewed = _effective_last_viewed(
            episode.last_viewed_at, episode.added_at or season.added_at
        )
        if effective_last_viewed is not None:
            watched_episode_numbers.add(episode.episode_number)
            continue
        if episode.last_viewed_at is None and (episode.view_count or 0) > 0:
            watched_episode_numbers.add(episode.episode_number)

    return len(watched_episode_numbers), len(expected_episode_numbers)


def _watch_progress(counts: tuple[int, int] | None) -> tuple[bool | None, float | None]:
    """Turn (watched, expected) counts into a (fully_watched, percent) pair."""
    if counts is None:
        return None, None
    watched, expected = counts
    if expected <= 0:
        return None, None
    return watched >= expected, round((watched / expected) * 100, 2)


def _season_watch_progress(season: Season) -> tuple[bool | None, float | None]:
    """Return season watch completion as (fully_watched, watched_percent)."""
    return _watch_progress(_season_watch_counts(season))


def _series_watch_progress(series: Series) -> tuple[bool | None, float | None]:
    """Return whole-series watch completion as (fully_watched, watched_percent).

    Every regular season has to be answerable for the series to be: a single
    season with no synchronized Sonarr inventory leaves the series unknown rather
    than quietly judging it on the seasons that did report. Season 0 specials are
    excluded, matching `series.library_season_count` and the requester-watch
    series rollup, so a show nobody watched the specials of can still complete.

    The percentage is episode-weighted across seasons, not an average of season
    percentages, so a long season counts for more than a short one.
    """
    regular_seasons = [
        season for season in (series.seasons or []) if season.season_number > 0
    ]
    if not regular_seasons:
        return None, None

    watched_total = 0
    expected_total = 0
    for season in regular_seasons:
        counts = _season_watch_counts(season)
        if counts is None:
            return None, None
        watched_total += counts[0]
        expected_total += counts[1]

    return _watch_progress((watched_total, expected_total))


def _days_between(value: datetime | None, now: datetime) -> int | None:
    """Calculate the number of days between the provided datetime value and now,
    returning None if the value is not a valid datetime."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return max((now - value).days, 0)


def _exists(value: Any) -> bool:
    """Check if the provided value exists (is not None, empty, or whitespace)."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_exists(item) for item in value)
    return True


def _as_list(value: Any) -> list[Any]:
    """Convert the provided value to a list, ensuring it is returned as a list of non-empty values."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _first_scalar(value: Any) -> Any:
    """Return the first scalar value from a list or the value itself if not a list."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _number(value: Any) -> float | None:
    """Convert the provided value to a float, returning None if the conversion fails."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date_value(value: Any) -> date | None:
    """Convert the provided value to a date for temporal rule comparisons."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed_datetime = value
        if value.tzinfo is None:
            parsed_datetime = value.replace(tzinfo=UTC)
        else:
            parsed_datetime = value.astimezone(UTC)
        return parsed_datetime.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            return date.fromisoformat(cleaned)
        except ValueError:
            try:
                return datetime.fromisoformat(cleaned.replace("Z", "+00:00")).date()
            except ValueError:
                return None
    return None


def _normalize(value: Any) -> str:
    """Normalize the provided value by converting it to a lowercase string and stripping whitespace."""
    return str(value).strip().lower()


# Numeric fields whose raw value is meaningless without a unit. Reason strings
# render these in human units so the labels do not have to carry a hint.
BYTE_VALUE_FIELDS = frozenset({"media.size", "disk.free_bytes"})
MILLISECOND_VALUE_FIELDS = frozenset({"media.duration"})


def format_rule_value(field: str, value: Any) -> str:
    """Render one condition value the way a person would read it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if field in BYTE_VALUE_FIELDS:
        return _format_bytes(float(value))
    if field in MILLISECOND_VALUE_FIELDS:
        return _format_milliseconds(float(value))
    return str(value)


def _format_bytes(value: float) -> str:
    negative = value < 0
    remaining = abs(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if remaining < 1024 or unit == "TiB":
            rendered = (
                f"{remaining:.0f}"
                if unit == "B"
                else f"{remaining:.2f}".rstrip("0").rstrip(".")
            )
            return f"{'-' if negative else ''}{rendered} {unit}"
        remaining /= 1024
    return str(value)


def _format_milliseconds(value: float) -> str:
    total_seconds = int(abs(value) // 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    sign = "-" if value < 0 else ""
    if hours:
        return f"{sign}{hours}h {minutes}m"
    if minutes:
        return f"{sign}{minutes}m {seconds}s"
    return f"{sign}{seconds}s"


def _format_reason(
    field: str,
    operator: str,
    expected: Any,
    actual: Any,
    details: list[str] | None = None,
) -> str:
    """Format the reason for a rule evaluation, including the field, operator, expected, and actual values."""
    label = FIELD_LABELS.get(field, field)
    op = OPERATOR_LABELS.get(operator, operator)
    if operator in VALUELESS_OPERATORS:
        return format_valueless_reason(label, op, field, operator, actual, details)
    value = ", ".join(format_rule_value(field, item) for item in _as_list(expected))
    return f"{label} {op} {value} ({_format_actual(field, actual)})"


def format_valueless_reason(
    field_label: str,
    operator_label: str,
    field: str,
    operator: str,
    actual: Any,
    details: list[str] | None,
) -> str:
    """Render a valueless-operator verdict alongside the values behind it.

    Shared with the candidate reason renderer so a stored candidate reads the
    same as the preview that produced it.
    """
    parts = valueless_reason_details(field, operator, actual, details)
    if not parts:
        return f"{field_label} {operator_label}"
    return f"{field_label} {operator_label} ({'; '.join(parts)})"


def valueless_reason_details(
    field: str, operator: str, actual: Any, details: list[str] | None
) -> list[str]:
    """Return the supporting values shown beside a valueless-operator verdict.

    `exists` already found the value it is reporting on, so it shows that.
    `not_exists` has nothing to show. A derived true/false has to borrow the
    companion values recorded when the condition was evaluated.
    """
    if operator == "exists":
        values = _as_list(actual)
        return [_format_actual(field, actual)] if values else []
    if operator == "not_exists":
        return []
    return [text for item in (details or []) if (text := str(item).strip())]


def _companion_reason_details(field: str, context: dict[str, Any]) -> list[str]:
    """Render the context values a derived boolean verdict was computed from."""
    rendered: list[str] = []
    for companion, template in BOOLEAN_REASON_COMPANIONS.get(field, ()):
        value = context.get(companion, RULE_VALUE_UNAVAILABLE)
        if value is RULE_VALUE_UNAVAILABLE or value is None:
            continue
        # Keep falsy-but-real values such as a zero view count; drop only the
        # empties that would render as "missing".
        if isinstance(value, (list, str)) and not value:
            continue
        # A rounded percent arrives as a float, and "100.0%" reads worse than
        # "100%" for the whole-number case these mostly land on.
        if (
            isinstance(value, float)
            and not isinstance(value, bool)
            and value.is_integer()
        ):
            value = int(value)
        rendered.append(template.format(value=_format_actual(companion, value)))
    return rendered


def _format_actual(field: str, actual: Any) -> str:
    """Format the actual value for a rule evaluation, returning a string representation."""
    values = _as_list(actual)
    if not values:
        return "missing"
    return ", ".join(format_rule_value(field, value) for value in values[:4])


def _build_reason_condition(
    field: str,
    operator: str,
    expected: Any,
    actual: Any,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a reason condition dictionary for a rule evaluation."""
    details = (
        _companion_reason_details(field, context)
        if context is not None and operator in {"is_true", "is_false"}
        else []
    )
    condition: dict[str, Any] = {
        "field": field,
        "field_label": FIELD_LABELS.get(field, field),
        "operator": operator,
        "operator_label": OPERATOR_LABELS.get(operator, operator),
        "expected": _json_safe(expected),
        "actual": _json_safe(actual),
        "display": _format_reason(field, operator, expected, actual, details),
    }
    if details:
        condition["details"] = details
    return condition


def _json_safe(value: Any) -> Any:
    """Convert the provided value to a JSON-safe format."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)
