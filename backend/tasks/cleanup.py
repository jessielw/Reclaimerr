import asyncio
import os
import shutil
from collections import defaultdict
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal, TypeAlias, cast
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from backend.core.auto_delete import pressure_rule_ids, resolve_auto_delete_policy
from backend.core.auto_delete_diagnostics import (
    COVERAGE_FIELDS,
    AutoDeleteRecorder,
    capture_auto_delete,
    current_auto_delete,
    revalidation_phase,
)
from backend.core.diagnostic_trace import (
    ScanRecorder,
    current_operation_id,
    current_scan,
)
from backend.core.logger import LOG
from backend.core.operation_diagnostics import (
    OperationRecorder,
    candidate_scope,
    current_candidates,
    current_group,
    current_operation_recorder,
    operation_step,
    record_outcome,
    select_candidate,
)
from backend.core.playback_history_fields import HISTORY_RULE_FIELDS
from backend.core.protection_scope import detach_movie_version_references
from backend.core.rule_actions import (
    ARR_ACTION_LIST_EXCLUSION,
    ARR_ACTION_MONITOR_NEW_SEASONS,
    ARR_ACTION_MONITOR_OR_EXCLUDE,
    MANUAL_ARR_CONFIG_IDS,
    MANUAL_ARR_FILE_INVENTORY,
    MANUAL_ARR_FINISHED_IDS,
    MANUAL_ARR_REMOVED_IDS,
    SEASON_FINALIZATION_ACTIONS,
    candidate_arr_config_ids,
    get_arr_service_config_ids,
)
from backend.core.rule_engine import (
    ALL_PLAYBACK_RULE_FIELDS,
    ARR_ID_RULE_FIELDS,
    COLLECTION_RULE_FIELDS,
    EPISODE_WATCH_PROGRESS_FIELDS,
    FAVORITES_RULE_FIELDS,
    PLAYBACK_USERNAME_FIELDS,
    RANK_RULE_FIELDS,
    REGEX_OPERATORS,
    RULE_OUTCOME_CANDIDATE,
    RULE_OUTCOME_MATCH,
    RULE_OUTCOME_PROTECT,
    RULE_VALUE_UNAVAILABLE,
    SEASON_PARTIAL_VIEWER_FIELDS,
    SONARR_RULE_FIELDS,
    SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD,
    SONARR_SEASON_RULE_FIELDS,
    TAG_SUBSTRING_OPERATORS,
    TARGET_EPISODE,
    TARGET_MOVIE_VERSION,
    TARGET_SEASON,
    TARGET_SERIES,
    USER_SCOPED_PLAYBACK_FIELDS,
    WATCH_COMPLETION_RULE_FIELDS,
    ArrRuleDataResolver,
    ArrTagRuleDataResolver,
    CollectionSiblingRuleDataResolver,
    DiskStatsResolver,
    FavoritesRuleDataResolver,
    HardlinkResolver,
    PlaybackHistoryResolver,
    PlaybackUserHistoryResolver,
    RankRuleDataResolver,
    SeerrRequestResolver,
    SonarrRuleDataResolver,
    SonarrRuleValue,
    SonarrSeasonAirState,
    WatchCompletionResolver,
    WatchUserAliasResolver,
    collect_rule_conditions,
    evaluate_advanced_rule,
    evaluate_advanced_rule_state,
    normalize_rule_outcome,
    normalize_rule_target,
    rule_uses_hardlink_count,
)
from backend.core.seerr_identity import seerr_config_id_of, seerr_user_id_of
from backend.core.service_manager import service_manager
from backend.core.settings import settings
from backend.core.task_tracking import track_task_execution
from backend.core.utils.datetime_utils import ensure_utc
from backend.core.utils.filesystem import (
    find_season_folder,
    mapped_path_variants,
    move_directory,
    move_media,
    move_season_files,
    normalize_fpath,
    paths_equivalent,
    remove_empty_directory,
    resolve_path,
    sibling_cleanup,
)
from backend.core.utils.misc import as_int
from backend.core.utils.request import describe_exception, summarize_error_message
from backend.core.utils.resolution import guesstimate_resolution
from backend.core.workflow_locks import candidate_workflow_lock
from backend.database import async_db
from backend.database.models import (
    CandidateResyncIdentity,
    DeleteRequest,
    Episode,
    EpisodeVersion,
    GeneralSettings,
    MediaFavorite,
    MediaWatchUser,
    MediaWatchUserEpisode,
    Movie,
    MovieArrRef,
    MovieVersion,
    PlaybackHistoryEvent,
    ProtectedMedia,
    ProtectionRequest,
    ReclaimCandidate,
    ReclaimHistory,
    ReclaimRule,
    ScheduledDeletion,
    Season,
    Series,
    SeriesArrRef,
    SeriesServiceRef,
    ServiceConfig,
    SupplementalMediaMatch,
)
from backend.enums import (
    LeavingSoonCollectionMembership,
    LeavingSoonCollectionSort,
    MediaType,
    NotificationType,
    ProtectionRequestStatus,
    Service,
    Task,
)
from backend.models.cleanup import (
    CandidateDeletionBlocker,
    MatchedCandidateRecord,
    RulePreviewMatchMetadata,
    RulePreviewMatchResult,
)
from backend.models.lifecycle_events import CandidateFileEvent
from backend.models.live_playback import CandidateOperationResult, PlaybackDeferred
from backend.models.media import (
    RequesterWatchEvidence,
    RequesterWatchExplainResponse,
    RequesterWatchRequesterDetail,
)
from backend.models.storage import GIB, StoragePressurePolicy
from backend.services.admin_notices import (
    clear_playback_rule_data_notice,
    clear_seerr_rule_skip_notice,
    clear_sonarr_rule_data_notice,
    set_playback_rule_data_notice,
    set_seerr_rule_skip_notice,
    set_sonarr_rule_data_notice,
)
from backend.services.arr_disk import load_arr_disk_space
from backend.services.auto_delete_evidence import record_playback_observation
from backend.services.candidate_blockers import (
    UNAVAILABLE_RULE_IDS_KEY,
    load_candidate_blockers,
)
from backend.services.candidate_lifecycle import reconcile_candidate_schedule_events
from backend.services.episode_ordering import EpisodeOrderingSnapshot
from backend.services.leaving_soon import load_scheduled_leaving_soon
from backend.services.lifecycle_webhooks import (
    dispatch_candidate_file_event,
    enqueue_event_deliveries,
)
from backend.services.media_favorites_cache import media_favorites_snapshot_cache
from backend.services.media_identity import load_media_identity_ownership
from backend.services.media_server_items import MediaItemTarget, load_media_server_items
from backend.services.media_watch_snapshot_cache import media_watch_snapshot_cache
from backend.services.notifications import (
    batch_cleanup_removal_notifications,
    build_cleanup_notification_context,
    notify_admins,
    notify_all_users,
    record_cleanup_file_removal,
)
from backend.services.playback_guard import (
    PlaybackGuard,
    PlaybackOperation,
    PlaybackTarget,
    candidate_playback_target,
    current_playback_operation,
    playback_checkpoint,
    playback_step_completed,
)
from backend.services.playback_history import (
    IMPORTED_PLAYBACK_DURATION_FIELDS,
    NATIVE_PLAYBACK_FIELDS,
    PlaybackRuleSnapshot,
    completion_evidence_event_clause,
    load_active_tracearr_sources,
    load_playback_rule_snapshot,
    load_user_playback_totals,
    log_playback_rule_coverage,
    refresh_playback_history,
)
from backend.services.radarr import RadarrClient
from backend.services.requester_warnings import warn_requesters_before_deletion
from backend.services.scheduled_deletions import (
    active_schedules,
    blocking_schedule,
    inventory_cache,
)
from backend.services.seerr_cache import SeerrRequestSnapshot, seerr_snapshot_cache
from backend.services.selected_playback_history import load_selected_history_snapshot
from backend.services.sonarr import SonarrClient
from backend.services.storage_pressure import (
    PressureDisk,
    PressureOutsideFilesystem,
    PressureRun,
    PressureTarget,
    PressureUnavailable,
    plan_pressure_target,
    pressure_policy,
    pressure_review_deadlines,
    pressure_review_selection,
    pressure_rule_revision,
    read_pressure_disk,
    supported_pressure_rule,
    track_pressure_run,
)
from backend.services.support_history import (
    error_category,
    persist_auto_delete_history,
    persist_operation_details,
    persist_scan,
    record_operations,
    target_fields,
)
from backend.services.watch_identity import (
    AliasIndex,
    aliases_by_name,
    expand_watch_keys,
    load_watch_user_alias_index,
)
from backend.user_types import MEDIA_SERVERS
from backend.utils.helpers import (
    LeavingSoonPosters,
    LeavingSoonThumbs,
    LeavingSoonTitles,
    LeavingSoonVisibility,
    normalize_leaving_soon_collection_sort,
    normalize_leaving_soon_movie_title,
    normalize_leaving_soon_series_title,
    normalize_leaving_soon_titles,
)

__all__ = [
    "scan_cleanup_candidates",
    "tag_cleanup_candidates",
    "reconcile_candidate_arr_tags",
    "drop_managed_arr_tags_for_media",
    "delete_cleanup_candidates",
    "delete_specific_candidates",
    "move_specific_candidates",
    "collect_rule_preview_matches",
    "collect_rule_preview_matches_with_metadata",
]

ArrDeleteFallback: TypeAlias = Literal["unmonitor", "unmonitor_only", "remove_if_empty"]
ArrDeleteAction: TypeAlias = Literal[
    "delete",
    "unmonitor",
    "unmonitor_only",
    "remove_if_empty",
    "change_quality_profile",
    "unmonitor_delete_monitor_new_seasons",
    "unmonitor_delete_list_exclusion",
    "unmonitor_delete_monitor_or_exclude",
]
# actions that unmonitor the arr entry rather than deleting it outright.
# "unmonitor_only" additionally skips touching the underlying files.
UNMONITOR_LIKE_ARR_ACTIONS: frozenset[str] = frozenset(
    {"unmonitor", "unmonitor_only", *SEASON_FINALIZATION_ACTIONS}
)
# Not a removal at all: the entry keeps its files and moves to another quality
# profile, so it is routed away from the delete pipeline entirely.
ARR_ACTION_CHANGE_QUALITY_PROFILE = "change_quality_profile"
SonarrProtectionPreserveKey: TypeAlias = tuple[int, int]

SONARR_UNAIRED_FIELD = "sonarr.latest_season_has_unaired_episodes"
SONARR_FINALE_FIELD = "sonarr.latest_season_has_finale"
SONARR_STATUS_FIELD = "sonarr.series_status"
SONARR_EPISODE_FETCH_CONCURRENCY = 8

# A scan that adds at least this many candidates, and more than the pool it
# started with, is treated as suspect (e.g. watch data lost to a failed media
# server fetch) and its new candidates are postponed instead of auto-deleted.
CANDIDATE_SPIKE_MIN_NEW = 25
CANDIDATE_SPIKE_POSTPONE_DAYS = 3

# Persist uncertainty alongside the saved rule snapshot, without resetting the
# candidate's clock or lifecycle controls. A verified scan replaces the snapshot
# and clears this hold. Automatic deletion must not use the stale verdict.


@dataclass(slots=True)
class _SonarrRuleDataResult:
    unavailable_series_ids: set[int]
    preserve_protection_keys: set[SonarrProtectionPreserveKey]
    error: str | None = None


@dataclass(slots=True)
class _PlaybackRuleDataResult:
    snapshot: PlaybackRuleSnapshot | None
    unavailable_count: int = 0
    error: str | None = None
    # True when provider data itself could not be verified, so playback rules
    # must not run; False when only some targets lack coverage, which the
    # evaluator already treats as unknown per target
    blocking: bool = False
    native_refresh_error_category: str | None = None


@dataclass(slots=True)
class _AutoDeleteRevalidationResult:
    candidate_ids: list[int]
    revalidated_out: int = 0
    playback_unavailable: int = 0
    authorizing_rules: dict[int, dict[int, str]] = field(default_factory=dict)
    unavailable_ids: set[int] = field(default_factory=set)


_ordinary_auto_delete_exclusions: ContextVar[frozenset[int]] = ContextVar(
    "ordinary_auto_delete_exclusions", default=frozenset()
)


@dataclass(slots=True)
class _SonarrRefRuleState:
    config_id: int
    arr_series_id: int
    latest_season_number: int | None = None
    has_unaired_episodes: SonarrRuleValue = RULE_VALUE_UNAVAILABLE
    has_finale: SonarrRuleValue = RULE_VALUE_UNAVAILABLE
    series_status: SonarrRuleValue = RULE_VALUE_UNAVAILABLE


class _SonarrSeriesSnapshot:
    """Deduplicate bulk Sonarr series requests within one rule evaluation run."""

    __slots__ = ("clients", "_series_tasks")

    def __init__(self) -> None:
        clients = service_manager.sonarr_clients()
        if not clients and service_manager.sonarr:
            clients = {0: service_manager.sonarr}
        self.clients = clients
        self._series_tasks: dict[int, asyncio.Task[list[Any]]] = {}

    async def get_all_series(self, client: Any) -> list[Any]:
        client_key = id(client)
        task = self._series_tasks.get(client_key)
        if task is None:
            task = asyncio.create_task(client.get_all_series())
            self._series_tasks[client_key] = task
        return await task


def _build_reclaim_history_attributes(
    *,
    movie_version: MovieVersion | None = None,
    season: Season | None = None,
    sonarr_monitoring: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Attributes relevant for reclaim history from the given media items."""
    resolution: str | None = None
    hdr: bool | None = None
    dolby_vision: bool | None = None

    if movie_version is not None:
        resolution = movie_version.video_resolution
        hdr = movie_version.video_hdr
        dolby_vision = movie_version.video_dolby_vision
    elif season is not None:
        resolution = guesstimate_resolution(
            season.max_video_width,
            season.max_video_height,
            None,
        )
        hdr = season.has_hdr
        dolby_vision = season.has_dolby_vision

    if resolution is None and hdr is None and dolby_vision is None:
        return dict(sonarr_monitoring) if sonarr_monitoring else None

    return {
        "resolution": resolution,
        "hdr": hdr,
        "dolby_vision": dolby_vision,
        **(sonarr_monitoring or {}),
    }


def _is_series_scope(model: Any) -> Any:
    return and_(model.season_id.is_(None), model.episode_id.is_(None))


def _is_season_scope(model: Any) -> Any:
    return and_(model.season_id.isnot(None), model.episode_id.is_(None))


def _is_episode_scope(model: Any) -> Any:
    return model.episode_id.isnot(None)


def _has_media_path(path: str | None) -> bool:
    """Return whether a synchronized item points to physical media."""
    return bool(path and path.strip())


SHARED_EPISODE_FILE_ERROR = (
    "This file contains more than one episode. Individual-episode deletion or "
    "moving would also remove other episodes; use a season or series action "
    "after checking its protections, or choose Unmonitor Only."
)


async def _episode_file_peers(
    db: AsyncSession, series_ids: Collection[int]
) -> dict[int, set[int]]:
    """Find logical episodes affected by the same physical file or item deletion."""
    if not series_ids:
        return {}
    episodes = (
        await db.scalars(
            select(Episode)
            .join(Season, Episode.season_id == Season.id)
            .where(Season.series_id.in_(series_ids))
        )
    ).all()
    groups: dict[tuple[str, ...], set[int]] = defaultdict(set)

    def add_path(episode_id: int, path: str | None) -> None:
        if path and path.strip():
            groups[("path", str(normalize_fpath(path)))].add(episode_id)

    for episode in episodes:
        add_path(episode.id, episode.path)
        for service, item_id in (
            (Service.PLEX, episode.plex_rating_key),
            (Service.JELLYFIN, episode.jellyfin_episode_id),
            (Service.EMBY, episode.emby_episode_id),
        ):
            if item_id:
                groups[("item", service.value, item_id)].add(episode.id)
    versions = (
        await db.scalars(
            select(EpisodeVersion)
            .join(Episode, EpisodeVersion.episode_id == Episode.id)
            .join(Season, Episode.season_id == Season.id)
            .where(Season.series_id.in_(series_ids))
        )
    ).all()
    for version in versions:
        add_path(version.episode_id, version.path)
        if version.service_item_id:
            groups[("item", version.service.value, version.service_item_id)].add(
                version.episode_id
            )
        if version.service_media_id:
            groups[("file", version.service.value, version.service_media_id)].add(
                version.episode_id
            )
    peers: dict[int, set[int]] = defaultdict(set)
    for ids in groups.values():
        if len(ids) > 1:
            for episode_id in ids:
                peers[episode_id].update(ids - {episode_id})
    return peers


def _season_holds_media(season: Season) -> bool:
    """Return whether a season still has something worth reclaiming.

    A folder that survives its last episode keeps a usable `path`, so the path
    check alone is not enough to tell a real season from an empty shell. An
    empty one has no space to give back and its delete can only fail, so it must
    not become a candidate. `episode_count` and `size` are both written straight
    from the media server by `_sync_seasons`, and either one being positive is
    enough - a server that reports a size but no count, or the reverse, is still
    describing media that exists.
    """
    return bool((season.episode_count or 0) > 0 or (season.size or 0) > 0)


async def _load_auto_delete_context(
    db: AsyncSession,
    matched_rule_ids: Iterable[Iterable[int] | None],
    *,
    include_pressure_rules: bool = False,
) -> tuple[dict[int, dict[str, Any] | None], int, int, GeneralSettings | None]:
    """Load everything `resolve_auto_delete_policy` needs, in bulk.

    Returns enabled-rule actions, the global delay defaults and their settings
    row so callers can resolve a deadline per candidate without extra queries.
    """
    settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
    movie_delay_days = settings_row.auto_delete_movie_delay_days if settings_row else 14
    series_delay_days = (
        settings_row.auto_delete_series_delay_days if settings_row else 7
    )
    rule_ids = {
        rule_id for rule_ids_ in matched_rule_ids for rule_id in (rule_ids_ or [])
    }
    if not include_pressure_rules:
        rule_ids -= pressure_rule_ids(settings_row)
    rule_actions_by_id = {
        rule.id: rule.action
        for rule in (
            (
                await db.execute(
                    select(ReclaimRule).where(
                        ReclaimRule.id.in_(rule_ids),
                        ReclaimRule.enabled.is_(True),
                    )
                )
            )
            .scalars()
            .all()
            if rule_ids
            else []
        )
    }
    return rule_actions_by_id, movie_delay_days, series_delay_days, settings_row


def _skip_auto_delete_candidate(
    candidate: ReclaimCandidate, blockers: list[CandidateDeletionBlocker]
) -> None:
    reasons = sorted({blocker.code for blocker in blockers})
    details = ", ".join(
        f"{blocker.code} ({blocker.scope} id={blocker.target_id})"
        if blocker.scope
        else blocker.code
        for blocker in blockers
    )
    LOG.info(f"Auto-delete skipped candidate {candidate.id} because of {details}")
    capture_auto_delete(
        candidate, "selection", "skipped", reasons[0], blocking_reasons=reasons
    )


async def _select_auto_delete_eligible_candidate_ids(
    *,
    pressure_rules: set[int] | None = None,
    only_id: int | None = None,
    media_type: MediaType | None = None,
    pressure_review: bool = False,
) -> tuple[list[int], int, int]:
    async with async_db() as db:
        query = select(ReclaimCandidate)
        if only_id is not None:
            query = query.where(ReclaimCandidate.id == only_id)
        if media_type is not None:
            query = query.where(ReclaimCandidate.media_type == media_type)
        candidates = (await db.execute(query)).scalars().all()
        if not candidates:
            return [], 0, 0

        (
            rule_actions_by_id,
            movie_delay_days,
            series_delay_days,
            _,
        ) = await _load_auto_delete_context(
            db,
            (candidate.matched_rule_ids for candidate in candidates),
            include_pressure_rules=pressure_rules is not None,
        )
        if pressure_review:
            assert pressure_rules is not None
            rule_actions_by_id = {
                rule_id: {**action, "auto_delete_delay_days": 0}
                for rule_id, action in rule_actions_by_id.items()
                if rule_id in pressure_rules and action
            }

        now = datetime.now(UTC)
        holds = await load_candidate_blockers(db, now)
        eligible_ids: list[int] = []
        blocked_count = 0
        waiting_count = 0
        manual_schedules = await active_schedules(db)
        manual_cache = await inventory_cache(db, candidates, manual_schedules)
        for candidate in candidates:
            if pressure_rules is not None and not pressure_rules.intersection(
                candidate.matched_rule_ids or []
            ):
                continue
            hold = holds.candidate_hold(candidate)
            if hold is not None:
                blocked_count += 1
                _skip_auto_delete_candidate(candidate, [hold])
                continue
            if await blocking_schedule(db, candidate, manual_schedules, manual_cache):
                waiting_count += 1
                capture_auto_delete(
                    candidate, "selection", "waiting", "manual_schedule"
                )
                continue
            blockers = holds.overlapping(candidate)
            if blockers:
                blocked_count += 1
                _skip_auto_delete_candidate(candidate, blockers)
                continue

            policy = resolve_auto_delete_policy(
                media_type=candidate.media_type,
                matched_rule_ids=candidate.matched_rule_ids,
                created_at=candidate.created_at,
                timer_started_at=candidate.auto_delete_timer_started_at,
                postponed_until=candidate.auto_delete_postponed_until,
                cancelled_at=candidate.auto_delete_cancelled_at,
                rule_actions_by_id=rule_actions_by_id,
                movie_delay_days=movie_delay_days,
                series_delay_days=series_delay_days,
                now=now,
            )
            if not policy.is_enabled:
                blocked_count += 1
                reason = (
                    "canceled" if policy.state == "canceled" else "auto_delete_disabled"
                )
                LOG.debug(
                    f"Auto-delete skipped candidate {candidate.id} because of {reason}"
                )
                capture_auto_delete(candidate, "selection", "skipped", reason)
                continue
            if policy.is_eligible:
                eligible_ids.append(candidate.id)
                capture_auto_delete(
                    candidate,
                    "selection",
                    "eligible",
                    "eligible",
                    eligible_at=policy.eligible_at.isoformat(),
                )
            else:
                waiting_count += 1
                capture_auto_delete(
                    candidate,
                    "selection",
                    "waiting",
                    "postponed" if policy.state == "postponed" else "review_period",
                    eligible_at=policy.eligible_at.isoformat(),
                )

        return eligible_ids, blocked_count, waiting_count


def _persisted_target_key(
    candidate: ReclaimCandidate | ProtectedMedia,
) -> tuple[str, int] | None:
    if candidate.media_type is MediaType.MOVIE:
        return (
            (TARGET_MOVIE_VERSION, candidate.movie_version_id)
            if candidate.movie_version_id is not None
            else None
        )
    if candidate.episode_id is not None:
        return TARGET_EPISODE, candidate.episode_id
    if candidate.season_id is not None:
        return TARGET_SEASON, candidate.season_id
    if candidate.series_id is not None:
        return TARGET_SERIES, candidate.series_id
    return None


def _record_target_key(record: MatchedCandidateRecord) -> tuple[str, int] | None:
    if record.media_type is MediaType.MOVIE:
        return (
            (TARGET_MOVIE_VERSION, record.movie_version_id)
            if record.movie_version_id is not None
            else None
        )
    if record.episode_id is not None:
        return TARGET_EPISODE, record.episode_id
    if record.season_id is not None:
        return TARGET_SEASON, record.season_id
    if record.series_id is not None:
        return TARGET_SERIES, record.series_id
    return None


def _hold_candidate_for_unavailable_rules(
    candidate: ReclaimCandidate, rule_ids: Collection[int]
) -> None:
    candidate.matched_criteria = {
        **(candidate.matched_criteria or {}),
        UNAVAILABLE_RULE_IDS_KEY: sorted(rule_ids),
    }


def _preserve_unavailable_candidates(
    candidates: Iterable[ReclaimCandidate],
    availability: RulePreviewMatchMetadata | None,
    preserve_candidate_ids: Collection[int],
) -> set[int]:
    preserved = set(preserve_candidate_ids)
    if availability is not None:
        for candidate in candidates:
            key = _persisted_target_key(candidate)
            unknown = set(candidate.matched_rule_ids or []) & (
                availability.unavailable_rule_ids_by_target.get(key, set())
                if key is not None
                else set()
            )
            if unknown:
                _hold_candidate_for_unavailable_rules(candidate, unknown)
                preserved.add(candidate.id)
    return preserved


async def _preserve_skipped_rule_candidates(
    db: AsyncSession, skipped_rule_ids: set[int]
) -> set[int]:
    if not skipped_rule_ids:
        return set()
    candidates = (
        await db.scalars(
            select(ReclaimCandidate).where(ReclaimCandidate.delete_request_id.is_(None))
        )
    ).all()
    preserved: set[int] = set()
    for candidate in candidates:
        unknown = set(candidate.matched_rule_ids or []) & skipped_rule_ids
        if unknown:
            _hold_candidate_for_unavailable_rules(candidate, unknown)
            preserved.add(candidate.id)
    return preserved


def _record_unavailable_candidate_rule(
    metadata: RulePreviewMatchMetadata | None,
    rule: ReclaimRule,
    *,
    target_scope: str,
    target_id: int,
    **context: Any,
) -> bool:
    if (
        metadata is None
        or evaluate_advanced_rule_state(rule, target_scope=target_scope, **context)
        is not None
    ):
        return False
    metadata.unavailable_rule_ids_by_target.setdefault(
        (target_scope, target_id), set()
    ).add(rule.id)
    return True


async def _revalidate_auto_delete_candidate_ids(
    candidate_ids: Sequence[int],
    *,
    pressure_rules: set[int] | None = None,
) -> _AutoDeleteRevalidationResult:
    """Re-check watch, tag, and hardlink conditions before dispatch."""

    if not candidate_ids:
        return _AutoDeleteRevalidationResult(candidate_ids=[])

    async with async_db() as db:
        excluded_rules = (
            pressure_rule_ids(await db.scalar(select(GeneralSettings).limit(1)))
            if pressure_rules is None
            else set()
        )
        candidates = list(
            (
                await db.execute(
                    select(ReclaimCandidate)
                    .where(ReclaimCandidate.delete_request_id.is_(None))
                    .where(ReclaimCandidate.id.in_(candidate_ids))
                )
            )
            .scalars()
            .all()
        )
        rule_ids = {
            rule_id
            for candidate in candidates
            for rule_id in (candidate.matched_rule_ids or [])
        } - excluded_rules
        if pressure_rules is not None:
            rule_ids &= pressure_rules
        rules = (
            list(
                (
                    await db.execute(
                        select(ReclaimRule).where(
                            ReclaimRule.id.in_(rule_ids),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if rule_ids
            else []
        )
        rules_by_id = {rule.id: rule for rule in rules}
        if pressure_rules is not None:
            rules_by_id = {
                rule.id: rule
                for rule in rules
                if rule.enabled and supported_pressure_rule(rule)
            }
        revisions = (
            {rule.id: pressure_rule_revision(rule) for rule in rules_by_id.values()}
            if pressure_rules is not None
            else {}
        )

        applicable_by_candidate: dict[int, set[int]] = {}
        required_rules_by_candidate: dict[int, set[int]] = {}
        required_rule_ids = {
            rule_id
            for rule_id, rule in rules_by_id.items()
            if _rule_uses_arr_tags(rule)
            or (rule.enabled and rule_uses_hardlink_count(rule.definition))
        }
        affected: list[ReclaimCandidate] = []
        passthrough_ids: set[int] = set()
        for candidate in candidates:
            applicable = {
                rule_id
                for rule_id in (candidate.matched_rule_ids or [])
                if (
                    (rule := rules_by_id.get(rule_id)) is not None
                    and rule.enabled
                    and isinstance(rule.action, dict)
                    and rule.action.get("auto_delete_enabled") is True
                )
            }
            applicable_by_candidate[candidate.id] = applicable
            required_rules_by_candidate[candidate.id] = (
                required_rule_ids.intersection(candidate.matched_rule_ids or [])
                if pressure_rules is None
                else set()
            )
            if pressure_rules is not None and not applicable:
                continue
            if (
                pressure_rules is not None
                or required_rules_by_candidate[candidate.id]
                or any(
                    _rule_uses_watch_sensitive_fields(rules_by_id[rule_id])
                    for rule_id in applicable
                )
            ):
                affected.append(candidate)
            else:
                passthrough_ids.add(candidate.id)
                capture_auto_delete(candidate, "dispatch", "authorized", "authorized")

        if not affected:
            existing_ids = (
                {candidate.id for candidate in candidates}
                if pressure_rules is None
                else passthrough_ids
            )
            return _AutoDeleteRevalidationResult(
                candidate_ids=[
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id in existing_ids
                ]
            )

        affected_rule_ids = {
            rule_id
            for candidate in affected
            for rule_id in (
                applicable_by_candidate[candidate.id]
                | required_rules_by_candidate[candidate.id]
            )
            if rules_by_id[rule_id].enabled
        }
        target_ids_by_scope: dict[str, set[int]] = defaultdict(set)
        for candidate in affected:
            target_key = _persisted_target_key(candidate)
            if target_key is not None:
                target_ids_by_scope[target_key[0]].add(target_key[1])

        auto_recorder = current_auto_delete.get()
        trace_token = current_scan.set(auto_recorder.scan) if auto_recorder else None
        try:
            revalidation_phase("preparing_rule_inputs")
            preview = await collect_rule_preview_matches_with_metadata(
                db,
                [rules_by_id[rule_id] for rule_id in affected_rule_ids],
                target_ids_by_scope=target_ids_by_scope,
                require_fresh=True,
            )
        except Exception as exc:
            LOG.error(
                "Auto-delete rule revalidation failed; affected candidates "
                f"will be skipped: {exc}",
                exc_info=True,
            )
            for candidate in affected:
                capture_auto_delete(
                    candidate,
                    "revalidation",
                    "skipped",
                    "revalidation_failed",
                    error_category=error_category(exc),
                )
            return _AutoDeleteRevalidationResult(
                candidate_ids=[
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id in passthrough_ids
                ],
                revalidated_out=len(affected),
                playback_unavailable=len(affected),
                unavailable_ids={candidate.id for candidate in affected},
            )
        finally:
            if trace_token is not None:
                current_scan.reset(trace_token)

        coverage = {name: getattr(preview.metadata, name) for name in COVERAGE_FIELDS}
        coverage["seerr_unavailable"] = preview.metadata.seerr_unavailable
        coverage["playback_error"] = bool(preview.metadata.playback_error)
        if preview.metadata.playback_blocking is not None:
            coverage["playback_blocking"] = preview.metadata.playback_blocking
        coverage["sonarr_error"] = bool(preview.metadata.sonarr_error)
        coverage["seerr_error"] = bool(preview.metadata.seerr_error)

        # Partial library coverage is a warning. The scoped matches below still
        # reject candidates whose required data is unknown. Refresh failures
        # and unclassified errors must continue to block the entire recheck.
        if (
            preview.metadata.playback_error
            and preview.metadata.playback_blocking is not False
        ):
            LOG.warning(
                "Auto-delete playback revalidation could not establish complete "
                f"provider coverage: {preview.metadata.playback_error}"
            )
            for candidate in affected:
                capture_auto_delete(
                    candidate,
                    "revalidation",
                    "skipped",
                    "playback_data_unavailable",
                    coverage=coverage,
                    error_category=error_category(preview.metadata.playback_error),
                )
            return _AutoDeleteRevalidationResult(
                candidate_ids=[
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id in passthrough_ids
                ],
                revalidated_out=len(affected),
                playback_unavailable=len(affected),
                unavailable_ids={candidate.id for candidate in affected},
            )

        matched_rule_ids_by_target: dict[tuple[str, int], set[int]] = defaultdict(set)
        for record in preview.matches:
            target_key = _record_target_key(record)
            if target_key is not None:
                matched_rule_ids_by_target[target_key].update(record.matched_rule_ids)

        retained_ids = set(passthrough_ids)
        authorizing_rules = {}
        unavailable_ids = set()
        revalidated_out = 0
        for candidate in affected:
            target_key = _persisted_target_key(candidate)
            matched_rule_ids = (
                matched_rule_ids_by_target.get(target_key, set())
                if target_key is not None
                else set()
            )
            applicable = applicable_by_candidate[candidate.id]
            required_rules = required_rules_by_candidate[candidate.id]
            authorized = matched_rule_ids & applicable
            # Ordinary dispatch still uses the candidate's recorded rules for
            # action and instance routing. Wait for the scan to remove stale
            # rules even when another rule could authorize deletion.
            if authorized and required_rules <= matched_rule_ids:
                retained_ids.add(candidate.id)
                if pressure_rules is not None:
                    authorizing_rules[candidate.id] = {
                        rule_id: revisions[rule_id] for rule_id in authorized
                    }
                capture_auto_delete(
                    candidate,
                    "dispatch",
                    "authorized",
                    "authorized",
                    matched_rule_ids=sorted(matched_rule_ids),
                    coverage=coverage,
                )
            else:
                revalidated_out += 1
                unavailable_rules = (
                    (applicable | required_rules)
                    & preview.metadata.unavailable_rule_ids_by_target.get(
                        target_key, set()
                    )
                    if target_key
                    else set()
                )
                if unavailable_rules:
                    unavailable_ids.add(candidate.id)
                capture_auto_delete(
                    candidate,
                    "revalidation",
                    "skipped",
                    "revalidation_data_unavailable"
                    if unavailable_rules
                    else "revalidation_not_matched",
                    unavailable_rule_ids=sorted(unavailable_rules),
                    coverage=coverage,
                )

        return _AutoDeleteRevalidationResult(
            candidate_ids=[
                candidate_id
                for candidate_id in candidate_ids
                if candidate_id in retained_ids
            ],
            revalidated_out=revalidated_out,
            playback_unavailable=min(
                preview.metadata.playback_unavailable_count,
                len(affected),
            ),
            authorizing_rules=authorizing_rules,
            unavailable_ids=unavailable_ids,
        )


def _normalize_favorites_username(value: str) -> str:
    """Normalizer for favorites usernames."""
    return value.strip().lower()


async def _load_favorites_policy(
    db: AsyncSession,
) -> tuple[bool, bool, set[str]]:
    """Load favorites protection settings."""
    row = (await db.execute(select(GeneralSettings))).scalars().first()
    if row is None:
        return False, False, set()
    usernames = {
        _normalize_favorites_username(str(raw))
        for raw in (row.favorites_usernames or [])
        if str(raw).strip()
    }
    return (
        bool(row.favorites_ignore_enabled),
        bool(row.favorites_protect_all_users),
        usernames,
    )


async def _ensure_favorites_snapshot_if_enabled(
    db: AsyncSession,
) -> tuple[bool, str | None]:
    """Ensure favorites snapshot exists/fresh when favorites protection is enabled."""
    enabled, _, _ = await _load_favorites_policy(db)
    if not enabled:
        return True, None
    ok, error = await media_favorites_snapshot_cache.ensure_fresh_snapshot()
    if not ok:
        return False, error
    return True, error


async def _load_favorite_tmdb_ids(
    db: AsyncSession,
    *,
    media_type: MediaType,
    protect_all_users: bool,
    usernames: set[str],
) -> set[int]:
    """Return protected TMDB IDs from favorites snapshot for the current policy."""
    if not protect_all_users and not usernames:
        return set()

    query = select(MediaFavorite.tmdb_id).where(MediaFavorite.media_type == media_type)
    if not protect_all_users:
        query = query.where(MediaFavorite.username_normalized.in_(usernames))
    rows = (await db.execute(query)).scalars().all()
    return {int(tmdb_id) for tmdb_id in rows if tmdb_id is not None}


async def _filter_movie_candidates_by_favorites(
    db: AsyncSession,
    candidates: Sequence[ReclaimCandidate],
    *,
    protect_all_users: bool,
    usernames: set[str],
) -> tuple[Sequence[ReclaimCandidate], int]:
    movie_ids = {candidate.movie_id for candidate in candidates if candidate.movie_id}
    if not movie_ids:
        return candidates, 0
    favorite_tmdb_ids = await _load_favorite_tmdb_ids(
        db,
        media_type=MediaType.MOVIE,
        protect_all_users=protect_all_users,
        usernames=usernames,
    )
    if not favorite_tmdb_ids:
        return candidates, 0

    rows = (
        await db.execute(select(Movie.id, Movie.tmdb_id).where(Movie.id.in_(movie_ids)))
    ).all()
    movie_tmdb_map = {movie_id: tmdb_id for movie_id, tmdb_id in rows}
    filtered = [
        candidate
        for candidate in candidates
        if candidate.movie_id is None
        or movie_tmdb_map.get(candidate.movie_id) not in favorite_tmdb_ids
    ]
    allowed = {candidate.id for candidate in filtered}
    for candidate in candidates:
        if candidate.id not in allowed:
            record_outcome(
                candidate.id,
                "skipped",
                stage="validation",
                reason="favorites_protection",
            )
    return filtered, len(candidates) - len(filtered)


async def _movie_version_config_ids(db: AsyncSession) -> dict[Service, int]:
    ownership = await load_media_identity_ownership(db)
    config_ids: dict[Service, int] = {}
    for service in MEDIA_SERVERS:
        owners = ownership.configs_owning_media_rows(service)
        if len(owners) == 1:
            config_ids[service] = next(iter(owners))
    return config_ids


async def _filter_movie_candidates_by_sibling_protection(
    db: AsyncSession,
    candidates: Sequence[ReclaimCandidate],
    path_mappings: Sequence[Mapping[str, Any]] | None,
) -> tuple[Sequence[ReclaimCandidate], list[int]]:
    """Drop version candidates whose physical file is protected through a twin.

    Protection is recorded against a MovieVersion row, but a file indexed in two
    libraries has a row per library. Protecting one twin therefore leaves the
    other deletable even though both name the same bytes, and deleting it would
    destroy media the user explicitly kept. Scope resolution matches on the
    exact id (`movie_scope_overlap_clause`), so this has to be caught here.

    Returns the surviving candidates and the ids of the ones held back.
    """
    version_candidates = [
        candidate for candidate in candidates if candidate.movie_version_id is not None
    ]
    if not version_candidates:
        return candidates, []

    movie_ids = {
        candidate.movie_id for candidate in version_candidates if candidate.movie_id
    }
    if not movie_ids:
        return candidates, []

    now = datetime.now(UTC)
    protected_version_ids = {
        row
        for row in (
            await db.execute(
                select(ProtectedMedia.movie_version_id).where(
                    ProtectedMedia.media_type == MediaType.MOVIE,
                    ProtectedMedia.movie_version_id.isnot(None),
                    ProtectedMedia.movie_id.in_(movie_ids),
                    or_(
                        ProtectedMedia.permanent.is_(True),
                        ProtectedMedia.expires_at.is_(None),
                        ProtectedMedia.expires_at > now,
                    ),
                )
            )
        )
        .scalars()
        .all()
        if row is not None
    }
    if not protected_version_ids:
        return candidates, []

    version_rows = (
        await db.execute(
            select(
                MovieVersion.movie_id,
                MovieVersion.id,
                MovieVersion.path,
                MovieVersion.service,
            ).where(MovieVersion.movie_id.in_(movie_ids))
        )
    ).all()
    info_by_movie: dict[int, dict[int, tuple[str | None, Service | None]]] = {}
    for movie_id, version_id, version_path, version_service in version_rows:
        if movie_id is not None:
            info_by_movie.setdefault(movie_id, {})[version_id] = (
                version_path,
                version_service,
            )

    # a protected row shields every row naming the same file
    version_config_ids = await _movie_version_config_ids(db)
    shielded_by_movie: dict[int, set[int]] = {}
    for movie_id, version_info in info_by_movie.items():
        movie_protected = protected_version_ids & set(version_info)
        if movie_protected:
            shielded_by_movie[movie_id] = _expand_to_physical_siblings(
                movie_protected,
                version_info,
                path_mappings,
                service_config_ids=version_config_ids,
            )

    held_back: list[int] = []
    filtered: list[ReclaimCandidate] = []
    for candidate in candidates:
        shielded = shielded_by_movie.get(candidate.movie_id or 0, set())
        if (
            candidate.movie_version_id is not None
            and candidate.movie_version_id in shielded
            and candidate.movie_version_id not in protected_version_ids
        ):
            held_back.append(candidate.id)
            record_outcome(
                candidate.id, "skipped", stage="validation", reason="sibling_protection"
            )
            continue
        filtered.append(candidate)
    return filtered, held_back


async def _filter_series_candidates_by_favorites(
    db: AsyncSession,
    candidates: Sequence[ReclaimCandidate],
    *,
    protect_all_users: bool,
    usernames: set[str],
) -> tuple[Sequence[ReclaimCandidate], int]:
    series_ids = {
        candidate.series_id for candidate in candidates if candidate.series_id
    }
    if not series_ids:
        return candidates, 0
    favorite_tmdb_ids = await _load_favorite_tmdb_ids(
        db,
        media_type=MediaType.SERIES,
        protect_all_users=protect_all_users,
        usernames=usernames,
    )
    if not favorite_tmdb_ids:
        return candidates, 0

    rows = (
        await db.execute(
            select(Series.id, Series.tmdb_id).where(Series.id.in_(series_ids))
        )
    ).all()
    series_tmdb_map = {series_id: tmdb_id for series_id, tmdb_id in rows}
    filtered = [
        candidate
        for candidate in candidates
        if candidate.series_id is None
        or series_tmdb_map.get(candidate.series_id) not in favorite_tmdb_ids
    ]
    allowed = {candidate.id for candidate in filtered}
    for candidate in candidates:
        if candidate.id not in allowed:
            record_outcome(
                candidate.id,
                "skipped",
                stage="validation",
                reason="favorites_protection",
            )
    return filtered, len(candidates) - len(filtered)


async def _drop_orphaned_candidates(
    db: AsyncSession, candidate_col: Any, media_id: int
) -> None:
    """Remove candidates left pointing at a medium that was just tombstoned.

    Every scoped delete handler joins its candidates to a live media row, so a
    candidate left behind here can never be acted on again - it just fails with
    nothing to show for it every time someone retries. The reclaim scan rebuilds
    candidates, so dropping them costs nothing, and it matches what the sync task
    already does when it tombstones a row.
    """
    result = await db.execute(
        delete(ReclaimCandidate)
        .where(ReclaimCandidate.delete_request_id.is_(None))
        .where(candidate_col == media_id)
    )
    dropped = result.rowcount or 0  # type: ignore[reportAttributeAccessIssue]
    if dropped:
        LOG.debug(
            f"Dropped {dropped} candidate(s) left over from tombstoned "
            f"{candidate_col.key} {media_id}"
        )


async def _soft_remove_movie_if_empty(
    db: AsyncSession, movie_id: int | None
) -> Movie | None:
    if movie_id is None:
        return None
    movie = (
        await db.execute(select(Movie).where(Movie.id == movie_id))
    ).scalar_one_or_none()
    if movie is None:
        return None
    remaining_version_id = (
        await db.execute(
            select(MovieVersion.id).where(MovieVersion.movie_id == movie_id).limit(1)
        )
    ).scalar_one_or_none()
    if remaining_version_id is not None:
        return movie
    movie.removed_at = datetime.now(UTC)
    movie.added_at = None
    await _drop_orphaned_candidates(db, ReclaimCandidate.movie_id, movie_id)
    return movie


async def _soft_remove_series_if_empty(
    db: AsyncSession, series_id: int | None
) -> Series | None:
    if series_id is None:
        return None
    series = (
        await db.execute(select(Series).where(Series.id == series_id))
    ).scalar_one_or_none()
    if series is None:
        return None
    remaining_season_id = (
        await db.execute(
            select(Season.id).where(Season.series_id == series_id).limit(1)
        )
    ).scalar_one_or_none()
    if remaining_season_id is not None:
        return series
    series.removed_at = datetime.now(UTC)
    series.added_at = None
    await _drop_orphaned_candidates(db, ReclaimCandidate.series_id, series_id)
    return series


async def collect_rule_preview_matches(
    db: AsyncSession,
    rules: list[ReclaimRule],
) -> list[MatchedCandidateRecord]:
    """Evaluate rules without mutating persisted candidates."""
    result = await collect_rule_preview_matches_with_metadata(db, rules)
    return result.matches


async def _activate_hardlink_resolver(
    db: AsyncSession,
    rules: Sequence[ReclaimRule],
    path_mappings: list[dict[str, Any]],
    target_ids_by_scope: Mapping[str, set[int]] | None = None,
) -> None:
    scopes = {
        normalize_rule_target(rule)
        for rule in rules
        if rule_uses_hardlink_count(rule.definition)
    }
    if not scopes:
        return

    episode_paths: dict[int, list[tuple[str | None, str]]] = defaultdict(list)
    tv_scopes = scopes - {TARGET_MOVIE_VERSION}
    if tv_scopes:
        statement = select(
            EpisodeVersion.episode_id, EpisodeVersion.path, EpisodeVersion.service
        )
        if target_ids_by_scope is not None and tv_scopes <= target_ids_by_scope.keys():
            columns = {
                TARGET_SERIES: Season.series_id,
                TARGET_SEASON: Episode.season_id,
                TARGET_EPISODE: Episode.id,
            }
            statement = (
                statement.join(Episode, Episode.id == EpisodeVersion.episode_id)
                .join(Season, Season.id == Episode.season_id)
                .where(
                    or_(
                        *(
                            columns[scope].in_(target_ids_by_scope[scope])
                            for scope in tv_scopes
                        )
                    )
                )
            )
        for episode_id, path, service in (await db.execute(statement)).all():
            episode_paths[episode_id].append((path, service.value))
    HardlinkResolver(path_mappings, episode_paths=episode_paths).activate()


async def _collect_rule_match_records(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preview_metadata: RulePreviewMatchMetadata | None = None,
    exclude_favorites: bool = True,
    exclude_protected: bool = True,
    target_ids_by_scope: Mapping[str, set[int]] | None = None,
) -> list[MatchedCandidateRecord]:
    """Collect candidates that match the given rules."""
    movie_rules = [r for r in rules if normalize_rule_target(r) == TARGET_MOVIE_VERSION]
    series_rules = [r for r in rules if normalize_rule_target(r) == TARGET_SERIES]
    season_rules = [r for r in rules if normalize_rule_target(r) == TARGET_SEASON]
    episode_rules = [r for r in rules if normalize_rule_target(r) == TARGET_EPISODE]

    matches: list[MatchedCandidateRecord] = []
    if movie_rules:
        matches.extend(
            await _collect_movie_version_candidate_records(
                db,
                movie_rules,
                preview_metadata=preview_metadata,
                exclude_favorites=exclude_favorites,
                exclude_protected=exclude_protected,
                target_ids=(target_ids_by_scope or {}).get(TARGET_MOVIE_VERSION),
            )
        )
    if series_rules:
        matches.extend(
            await _collect_series_candidate_records(
                db,
                series_rules,
                preview_metadata=preview_metadata,
                exclude_favorites=exclude_favorites,
                exclude_protected=exclude_protected,
                target_ids=(target_ids_by_scope or {}).get(TARGET_SERIES),
            )
        )
    if season_rules:
        matches.extend(
            await _collect_season_candidate_records(
                db,
                season_rules,
                preview_metadata=preview_metadata,
                exclude_favorites=exclude_favorites,
                exclude_protected=exclude_protected,
                target_ids=(target_ids_by_scope or {}).get(TARGET_SEASON),
            )
        )
    if episode_rules:
        matches.extend(
            await _collect_episode_candidate_records(
                db,
                episode_rules,
                preview_metadata=preview_metadata,
                exclude_favorites=exclude_favorites,
                exclude_protected=exclude_protected,
                target_ids=(target_ids_by_scope or {}).get(TARGET_EPISODE),
            )
        )
    ordering = EpisodeOrderingSnapshot()
    rules_by_id = {rule.id: rule for rule in rules}
    safe_matches: list[MatchedCandidateRecord] = []
    for record in matches:
        error = None
        if record.series_id and _candidate_uses_episode_numbering(record, rules_by_id):
            error = await ordering.check_series(
                db,
                record.series_id,
                _candidate_arr_config_ids(record, rules_by_id, "sonarr"),
            )
        if error:
            if preview_metadata is not None:
                preview_metadata.sonarr_unavailable_count += 1
                preview_metadata.sonarr_error = error
            LOG.debug(
                f"Cleanup ordering check skipped series {record.series_id}: {error}"
            )
        else:
            safe_matches.append(record)
    return safe_matches


async def collect_rule_preview_matches_with_metadata(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    target_ids_by_scope: Mapping[str, set[int]] | None = None,
    require_fresh: bool = False,
) -> RulePreviewMatchResult:
    """Evaluate rules without mutating persisted candidates and return counters."""
    favorites_ready, favorites_error = await _ensure_favorites_snapshot_if_enabled(db)
    if not favorites_ready and favorites_error:
        LOG.warning(
            "Proceeding with existing favorites snapshot during rule preview: "
            f"{favorites_error}"
        )
    elif favorites_error:
        LOG.debug(
            "Using stale favorites snapshot during rule preview due to refresh error: "
            f"{favorites_error}"
        )
    _path_mappings = await _load_path_mappings()
    DiskStatsResolver(
        arr_entries=await _load_arr_disk_space(),
        path_mappings=_path_mappings,
    ).activate()
    await _activate_hardlink_resolver(db, rules, _path_mappings, target_ids_by_scope)
    sonarr_series_snapshot = _SonarrSeriesSnapshot()
    await _refresh_arr_tags_for_rules(
        list(rules),
        sonarr_series_snapshot=sonarr_series_snapshot,
        require_fresh=require_fresh,
    )
    await _refresh_arr_monitoring_for_rules(
        list(rules),
        sonarr_series_snapshot=sonarr_series_snapshot,
    )
    await _activate_arr_id_rule_data_for_rules(db, list(rules))
    await _activate_favorites_rule_data_for_rules(
        db,
        list(rules),
        require_fresh=require_fresh,
    )
    await _activate_rank_rule_data_for_rules(db, list(rules))
    await _activate_collection_sibling_rule_data_for_rules(db, list(rules))
    metadata = RulePreviewMatchMetadata()
    seerr_ready, seerr_error = await _activate_seerr_request_resolver_for_rules(
        db,
        list(rules),
        require_fresh=require_fresh,
        allow_stale_on_failure=not require_fresh,
        metadata=metadata,
    )
    # Without this a Seerr outage silently evaluates every requester condition
    # as unknown and the preview looks like a normal empty result.
    metadata.seerr_unavailable = not seerr_ready
    metadata.seerr_error = seerr_error

    await _activate_watch_user_aliases_for_rules(db, list(rules))
    await _activate_watch_completion_for_rules(
        db,
        list(rules),
        require_fresh=require_fresh,
        allow_stale_on_failure=not require_fresh,
        metadata=metadata,
    )

    sonarr_result = await _activate_sonarr_rule_data_for_rules(
        db,
        list(rules),
        sonarr_series_snapshot=sonarr_series_snapshot,
    )
    metadata.sonarr_unavailable_count = len(sonarr_result.unavailable_series_ids)
    metadata.sonarr_error = sonarr_result.error
    playback_result = await _activate_playback_history_for_rules(
        db,
        list(rules),
        require_fresh=require_fresh,
    )
    if target_ids_by_scope and playback_result.snapshot is not None:
        metadata.playback_unavailable_count = _playback_unavailable_target_count(
            playback_result.snapshot, rules, target_ids_by_scope
        )
    else:
        metadata.playback_unavailable_count = playback_result.unavailable_count
    metadata.playback_error = playback_result.error
    metadata.playback_blocking = playback_result.blocking
    if (auto_recorder := current_auto_delete.get()) is not None:
        fields_by_scope: dict[str, set[str]] = defaultdict(set)
        for rule in rules:
            fields_by_scope[normalize_rule_target(rule)].update(
                field
                for field in ALL_PLAYBACK_RULE_FIELDS
                if collect_rule_conditions(rule.definition, field=field)
            )
        record_playback_observation(
            auto_recorder,
            playback_result.snapshot,
            fields_by_scope=dict(fields_by_scope),
            target_ids={
                scope: set(ids) for scope, ids in (target_ids_by_scope or {}).items()
            },
            library_unavailable_count=playback_result.unavailable_count,
            selected_unavailable_count=metadata.playback_unavailable_count,
            blocking=playback_result.blocking,
            error=playback_result.error,
            native_refresh_error_category=playback_result.native_refresh_error_category,
            require_fresh=require_fresh,
        )
    # favorites and protections only guard against deletion, so they hide items
    # from cleanup previews but not from protect or match-only rules
    has_candidate_rules = not rules or any(
        normalize_rule_outcome(rule) == RULE_OUTCOME_CANDIDATE for rule in rules
    )
    revalidation_phase("rule_evaluation")
    matches = await _collect_rule_match_records(
        db,
        rules,
        preview_metadata=metadata,
        exclude_favorites=has_candidate_rules,
        exclude_protected=has_candidate_rules,
        target_ids_by_scope=target_ids_by_scope,
    )
    metadata.matched_count = len(matches)
    return RulePreviewMatchResult(matches=matches, metadata=metadata)


ManagedProtectionKey: TypeAlias = tuple[
    int,
    MediaType,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
]


def _managed_protection_key(
    *,
    rule_id: int,
    media_type: MediaType,
    movie_id: int | None,
    movie_version_id: int | None,
    series_id: int | None,
    season_id: int | None,
    episode_id: int | None,
) -> ManagedProtectionKey:
    return (
        rule_id,
        media_type,
        movie_id,
        movie_version_id,
        series_id,
        season_id,
        episode_id,
    )


def _managed_protection_reason(
    record: MatchedCandidateRecord,
    rule_id: int,
) -> str:
    for reason in record.reason_data:
        if reason.get("rule_id") == rule_id:
            text = str(reason.get("text") or "").strip()
            if text:
                return text
    return record.reason or "Matched automated protection rule"


async def _reconcile_rule_managed_protections(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preserve_rule_ids: set[int] | None = None,
    preserve_rule_series_keys: set[SonarrProtectionPreserveKey] | None = None,
) -> tuple[int, int, int]:
    preserve_rule_ids = preserve_rule_ids or set()
    preserve_rule_series_keys = preserve_rule_series_keys or set()
    hardlink_rules = {
        rule.id for rule in rules if rule_uses_hardlink_count(rule.definition)
    }
    availability = RulePreviewMatchMetadata() if hardlink_rules else None
    records = await _collect_rule_match_records(
        db,
        rules,
        preview_metadata=availability,
        exclude_favorites=False,
        exclude_protected=False,
    )

    desired: dict[ManagedProtectionKey, tuple[MatchedCandidateRecord, int]] = {}
    active_rule_ids = {rule.id for rule in rules}
    for record in records:
        for rule_id in record.matched_rule_ids:
            if rule_id not in active_rule_ids:
                continue
            key = _managed_protection_key(
                rule_id=rule_id,
                media_type=record.media_type,
                movie_id=record.movie_id,
                movie_version_id=record.movie_version_id,
                series_id=record.series_id,
                season_id=record.season_id,
                episode_id=record.episode_id,
            )
            desired[key] = (record, rule_id)

    existing_result = await db.execute(
        select(ProtectedMedia).where(ProtectedMedia.source == "rule")
    )
    existing_rows = existing_result.scalars().all()
    existing: dict[ManagedProtectionKey, ProtectedMedia] = {}
    rows_to_delete: list[ProtectedMedia] = []
    for row in existing_rows:
        if row.source_rule_id is None:
            rows_to_delete.append(row)
            continue
        key = _managed_protection_key(
            rule_id=row.source_rule_id,
            media_type=row.media_type,
            movie_id=row.movie_id,
            movie_version_id=row.movie_version_id,
            series_id=row.series_id,
            season_id=row.season_id,
            episode_id=row.episode_id,
        )
        if key in existing:
            rows_to_delete.append(row)
        else:
            existing[key] = row

    created = 0
    updated = 0
    for key, (record, rule_id) in desired.items():
        reason = _managed_protection_reason(record, rule_id)
        existing_row = existing.pop(key) if key in existing else None
        if existing_row is None:
            db.add(
                ProtectedMedia(
                    media_type=record.media_type,
                    protected_by_user_id=None,
                    movie_id=record.movie_id,
                    movie_version_id=record.movie_version_id,
                    series_id=record.series_id,
                    season_id=record.season_id,
                    episode_id=record.episode_id,
                    source="rule",
                    source_rule_id=rule_id,
                    reason=reason,
                    permanent=True,
                    expires_at=None,
                )
            )
            created += 1
            continue

        if (
            existing_row.reason != reason
            or not existing_row.permanent
            or existing_row.expires_at is not None
            or existing_row.protected_by_user_id is not None
        ):
            existing_row.reason = reason
            existing_row.permanent = True
            existing_row.expires_at = None
            existing_row.protected_by_user_id = None
            updated += 1

    for row in existing.values():
        if row.source_rule_id in preserve_rule_ids:
            continue
        if availability is not None and row.source_rule_id in hardlink_rules:
            target = _persisted_target_key(row)
            if target and row.source_rule_id in (
                availability.unavailable_rule_ids_by_target.get(target, set())
            ):
                continue
        if (
            row.source_rule_id is not None
            and row.series_id is not None
            and (row.source_rule_id, row.series_id) in preserve_rule_series_keys
        ):
            continue
        rows_to_delete.append(row)

    for row in rows_to_delete:
        await db.delete(row)
    await db.flush()
    return created, updated, len(rows_to_delete)


async def scan_cleanup_candidates() -> None:
    """Scan media libraries and identify cleanup candidates based on configured rules."""
    LOG.info("Starting cleanup candidates scan")

    async with track_task_execution(Task.SCAN_CLEANUP_CANDIDATES):
        async with candidate_workflow_lock:
            try:
                created_ids: list[int] = []
                async with async_db() as session:
                    await _scan_with_db(session, created_candidate_ids=created_ids)
                if created_ids:
                    try:
                        context = await build_cleanup_notification_context(created_ids)
                        count = context["created_count"]
                        if count:
                            await notify_all_users(
                                notification_type=NotificationType.NEW_CLEANUP_CANDIDATES,
                                title="New Cleanup Candidates Found",
                                message=f"There are {count} new cleanup candidates",
                                context=context,
                            )
                    except Exception as e:
                        LOG.error(f"Error sending cleanup scan notification: {e}")
                try:
                    async with async_db() as session:
                        await warn_requesters_before_deletion(session)
                except Exception as e:
                    LOG.error(f"Error sending requester leaving-soon warnings: {e}")
                # candidates that dropped out of this scan must not keep their
                # managed tag until the next scheduled tag sync
                await reconcile_candidate_arr_tags("cleanup scan")
            except Exception as e:
                LOG.error(f"Error scanning cleanup candidates: {e}", exc_info=True)
                raise


# arr.tags operators that match against patterns rather than whole tag labels.
# Their condition values are needles or regexes, never tag names, so they cannot
# be resolved to specific labels before the arr's tag catalog has been fetched.
NON_EXACT_ARR_TAG_OPERATORS = REGEX_OPERATORS | TAG_SUBSTRING_OPERATORS


def _rule_uses_arr_tags(rule: ReclaimRule) -> bool:
    return bool(collect_rule_conditions(rule.definition, field="arr.tags"))


def _collect_arr_tag_labels(rules: list[ReclaimRule]) -> set[str]:
    """Return the distinct lowercase tag labels named by exact-match arr.tags conditions.

    Values belonging to non-exact operators are patterns rather than labels, so they
    are skipped here; _has_non_exact_arr_tag_condition reports their presence instead.
    """
    labels: set[str] = set()
    for rule in rules:
        for condition in collect_rule_conditions(rule.definition, field="arr.tags"):
            if condition.get("operator") in NON_EXACT_ARR_TAG_OPERATORS:
                continue
            value = condition.get("value")
            values = value if isinstance(value, list) else [value]
            for v in values:
                if v is not None and str(v).strip():
                    labels.add(str(v).strip().lower())
    return labels


def _has_non_exact_arr_tag_condition(rules: list[ReclaimRule]) -> bool:
    """Return True when any arr.tags condition matches by pattern instead of by label.

    Such a condition cannot be narrowed to specific tag names ahead of time, so the
    refresh widens to the arr's whole tag catalog rather than a filtered subset.
    """
    for rule in rules:
        for condition in collect_rule_conditions(rule.definition, field="arr.tags"):
            if condition.get("operator") in NON_EXACT_ARR_TAG_OPERATORS:
                return True
    return False


def _all_catalog_labels(tags: Sequence[Any]) -> set[str]:
    """Return every non-blank lowercase label in an arr tag catalog.

    Normalisation matches _collect_arr_tags_by_media so that the labels used for
    lookup and the labels stripped from existing rows are the same strings.
    """
    labels: set[str] = set()
    for tag in tags:
        label_raw = getattr(tag, "label", None)
        if label_raw is None:
            continue
        label = str(label_raw).strip().lower()
        if label:
            labels.add(label)
    return labels


def _coerce_int(value: Any) -> int | None:
    """Best-effort integer coercion for API payload IDs."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _collect_arr_tags_by_media(
    *,
    items: Sequence[Any],
    tags: Sequence[Any],
    arr_to_db: Mapping[int, int],
    wanted_labels: set[str] | None,
    require_fresh: bool,
) -> dict[int, set[str] | None]:
    """Resolve tag labels for each indexed item returned by one ARR instance."""
    tag_id_to_label: dict[int, str] = {}
    for tag in tags:
        tag_id = _coerce_int(getattr(tag, "id", None))
        label_raw = getattr(tag, "label", None)
        if tag_id is None or label_raw is None:
            continue
        label = str(label_raw).strip().lower()
        if not label:
            continue
        tag_id_to_label[tag_id] = label

    tags_by_media: dict[int, set[str] | None] = {}
    for item in items:
        arr_item_id = _coerce_int(getattr(item, "id", None))
        media_id = arr_to_db.get(arr_item_id) if arr_item_id is not None else None
        if media_id is None:
            continue
        labels = tags_by_media.setdefault(media_id, set())
        if labels is None:
            continue
        tag_ids = getattr(item, "tags", None) or []
        for raw_tag_id in tag_ids:
            tag_id = _coerce_int(raw_tag_id)
            resolved_label = tag_id_to_label.get(tag_id) if tag_id is not None else None
            if resolved_label is None:
                if require_fresh:
                    tags_by_media[media_id] = None
                    break
            elif wanted_labels is None or resolved_label in wanted_labels:
                labels.add(resolved_label)

    if require_fresh:
        for media_id in arr_to_db.values():
            tags_by_media.setdefault(media_id, None)
    return tags_by_media


async def _enabled_arr_config_ids(db: AsyncSession, service: Service) -> set[int]:
    return set(
        await db.scalars(
            select(ServiceConfig.id).where(
                ServiceConfig.service_type == service, ServiceConfig.enabled.is_(True)
            )
        )
    )


async def _refresh_arr_tags_for_rules(
    rules: list[ReclaimRule],
    *,
    sonarr_series_snapshot: _SonarrSeriesSnapshot | None = None,
    require_fresh: bool = False,
) -> None:
    """Refresh aggregate tags and prepare instance-specific tags for active rules.

    Steps:
    1. Collect the distinct tag labels used in arr.tags conditions across all rules.
       A pattern condition (regex/substring) cannot name its labels ahead of time, so
       its presence triggers a full refresh of the arr's whole tag catalog instead.
    2. Per arr client: fetch items + tag catalog and resolve tag IDs to labels.
    3. Map arr item IDs -> DB IDs via MovieArrRef / SeriesArrRef.
    4. Keep tags by config for rules with explicit ARR targets. Update the aggregate
       tags on Movie/Series rows in one of two modes:
       - Full refresh (a pattern condition is present): replace arr_tags outright with
         the confirmed labels, since every label the arrs report for the item is known.
       - Exact-match only: patch arr_tags, stripping just the rule-relevant labels and
         re-adding only the ones confirmed present, leaving unrelated labels alone.
    Aggregate tags are preserved for items linked to a failed config. A scoped rule
    sees unknown tags if any of its selected configs could not be refreshed.
    Fresh evaluation uses the current instance snapshots for scoped and unscoped
    rules, and leaves aggregate tags in the database untouched.
    """
    scoped_tags = ArrTagRuleDataResolver(require_fresh=require_fresh)
    scoped_tags.activate()

    tag_rules = [rule for rule in rules if _rule_uses_arr_tags(rule)]
    movie_rules = [
        rule
        for rule in tag_rules
        if normalize_rule_target(rule) == TARGET_MOVIE_VERSION
    ]
    series_rules = [
        rule
        for rule in tag_rules
        if normalize_rule_target(rule) != TARGET_MOVIE_VERSION
    ]

    movie_tag_labels = _collect_arr_tag_labels(movie_rules)
    series_tag_labels = _collect_arr_tag_labels(series_rules)
    movie_needs_full_refresh = _has_non_exact_arr_tag_condition(movie_rules)
    series_needs_full_refresh = _has_non_exact_arr_tag_condition(series_rules)
    scoped_radarr_ids = {
        config_id
        for rule in movie_rules
        for config_id in get_arr_service_config_ids(rule.action, "radarr")
    }
    scoped_sonarr_ids = {
        config_id
        for rule in series_rules
        for config_id in get_arr_service_config_ids(rule.action, "sonarr")
    }

    fresh_unscoped_radarr = require_fresh and any(
        not get_arr_service_config_ids(rule.action, "radarr") for rule in movie_rules
    )
    fresh_unscoped_sonarr = require_fresh and any(
        not get_arr_service_config_ids(rule.action, "sonarr") for rule in series_rules
    )

    #### radarr: refresh movie arr_tags for rule relevant labels ####
    if movie_rules:
        radarr_clients = service_manager.radarr_clients()
        if not radarr_clients and service_manager.radarr:
            radarr_clients = {0: service_manager.radarr}

        if radarr_clients:
            # movie_id (DB) -> set of labels to add
            movie_label_additions: dict[int, set[str]] = {}
            # Every label actually refreshed, across all configs that succeeded. Drives
            # the exact-match strip and the debug log only; full-refresh mode replaces
            # arr_tags with movie_label_additions instead.
            movie_refreshed_labels: set[str] = set()
            radarr_successful_config_ids: set[int] = set()
            radarr_failed_config_ids: set[int] = set()

            async with async_db() as db:
                if fresh_unscoped_radarr:
                    scoped_tags.unscoped_config_ids["radarr"] = (
                        await _enabled_arr_config_ids(db, Service.RADARR)
                        | radarr_clients.keys()
                    )
                    scoped_radarr_ids.update(radarr_clients)
                rows = (
                    await db.execute(
                        select(
                            MovieArrRef.arr_movie_id,
                            MovieArrRef.movie_id,
                            MovieArrRef.service_config_id,
                        )
                    )
                ).all()
            # arr_movie_id -> db movie_id, grouped by config_id
            arr_to_db_by_config: dict[int, dict[int, int]] = {}
            for arr_movie_id, db_movie_id, config_id in rows:
                arr_to_db_by_config.setdefault(config_id, {})[arr_movie_id] = (
                    db_movie_id
                )

            for config_id, client in radarr_clients.items():
                keep_scoped = config_id in scoped_radarr_ids
                if require_fresh and not keep_scoped:
                    continue
                try:
                    all_movies = await client.get_all_movies()
                    tag_list = await client.get_tags()
                except Exception as e:
                    radarr_failed_config_ids.add(config_id)
                    LOG.warning(
                        f"Failed to fetch Radarr movies/tags for config {config_id}: {e}"
                    )
                    continue

                radarr_successful_config_ids.add(config_id)
                effective_labels = (
                    _all_catalog_labels(tag_list)
                    if movie_needs_full_refresh
                    else movie_tag_labels
                )
                movie_refreshed_labels |= effective_labels
                tags_by_media = _collect_arr_tags_by_media(
                    items=all_movies,
                    tags=tag_list,
                    arr_to_db=arr_to_db_by_config.get(config_id, {}),
                    wanted_labels=None if keep_scoped else effective_labels,
                    require_fresh=require_fresh,
                )
                if keep_scoped:
                    scoped_tags.tags_by_config[("radarr", config_id)] = tags_by_media
                if require_fresh:
                    continue
                for media_id, labels in tags_by_media.items():
                    if labels:
                        movie_label_additions.setdefault(media_id, set()).update(
                            labels & effective_labels
                        )

            # apply only to refs we successfully refreshed, and never touch rows tied to a failed config.
            successful_db_movie_ids = {
                db_id
                for config_id, mapping in arr_to_db_by_config.items()
                if config_id in radarr_successful_config_ids
                for db_id in mapping.values()
            }
            failed_db_movie_ids = {
                db_id
                for config_id, mapping in arr_to_db_by_config.items()
                if config_id in radarr_failed_config_ids
                for db_id in mapping.values()
            }
            refreshable_db_movie_ids = successful_db_movie_ids - failed_db_movie_ids
            if refreshable_db_movie_ids and not require_fresh:
                async with async_db() as db:
                    result = await db.execute(
                        select(Movie).where(Movie.id.in_(refreshable_db_movie_ids))
                    )
                    for movie in result.scalars().all():
                        confirmed = movie_label_additions.get(movie.id, set())
                        if movie_needs_full_refresh:
                            # Every label the arrs report for this item is known, so the
                            # row is replaced rather than patched. This also clears a
                            # label whose tag was deleted from the catalog, which a strip
                            # set derived from that catalog cannot name.
                            movie.arr_tags = sorted(confirmed)
                            continue
                        current = set(movie.arr_tags or [])
                        current -= movie_refreshed_labels  # strip refreshed labels
                        current |= confirmed  # re-add current ones
                        movie.arr_tags = sorted(current)
                    await db.commit()
            elif radarr_failed_config_ids and not refreshable_db_movie_ids:
                LOG.warning(
                    "Radarr tag refresh failed for all relevant refs; "
                    "keeping existing movie arr_tags rows unchanged"
                )
            label_summary = (
                f"{len(movie_refreshed_labels)} catalog labels"
                if movie_needs_full_refresh
                else f"labels: {movie_refreshed_labels}"
            )
            LOG.debug(
                f"Refreshed arr_tags for {len(refreshable_db_movie_ids)} movies ({label_summary})"
            )

    #### sonarr: refresh series arr_tags for rule relevant labels ####
    if series_rules:
        sonarr_series_snapshot = sonarr_series_snapshot or _SonarrSeriesSnapshot()
        sonarr_clients = sonarr_series_snapshot.clients

        if sonarr_clients:
            series_label_additions: dict[int, set[str]] = {}
            # Every label actually refreshed, across all configs that succeeded. Drives
            # the exact-match strip and the debug log only; full-refresh mode replaces
            # arr_tags with series_label_additions instead.
            series_refreshed_labels: set[str] = set()
            sonarr_successful_config_ids: set[int] = set()
            sonarr_failed_config_ids: set[int] = set()

            async with async_db() as db:
                if fresh_unscoped_sonarr:
                    scoped_tags.unscoped_config_ids["sonarr"] = (
                        await _enabled_arr_config_ids(db, Service.SONARR)
                        | sonarr_clients.keys()
                    )
                    scoped_sonarr_ids.update(sonarr_clients)
                rows = (
                    await db.execute(
                        select(
                            SeriesArrRef.arr_series_id,
                            SeriesArrRef.series_id,
                            SeriesArrRef.service_config_id,
                        )
                    )
                ).all()
            sonarr_arr_to_db_by_config: dict[int, dict[int, int]] = {}
            for arr_series_id, db_series_id, config_id in rows:
                sonarr_arr_to_db_by_config.setdefault(config_id, {})[arr_series_id] = (
                    db_series_id
                )

            for config_id, sonarr_client in sonarr_clients.items():
                keep_scoped = config_id in scoped_sonarr_ids
                if require_fresh and not keep_scoped:
                    continue
                try:
                    all_series = await sonarr_series_snapshot.get_all_series(
                        sonarr_client
                    )
                    tag_list = await sonarr_client.get_tags()
                except Exception as e:
                    sonarr_failed_config_ids.add(config_id)
                    LOG.warning(
                        f"Failed to fetch Sonarr series/tags for config {config_id}: {e}"
                    )
                    continue

                sonarr_successful_config_ids.add(config_id)
                effective_labels = (
                    _all_catalog_labels(tag_list)
                    if series_needs_full_refresh
                    else series_tag_labels
                )
                series_refreshed_labels |= effective_labels
                tags_by_media = _collect_arr_tags_by_media(
                    items=all_series,
                    tags=tag_list,
                    arr_to_db=sonarr_arr_to_db_by_config.get(config_id, {}),
                    wanted_labels=None if keep_scoped else effective_labels,
                    require_fresh=require_fresh,
                )
                if keep_scoped:
                    scoped_tags.tags_by_config[("sonarr", config_id)] = tags_by_media
                if require_fresh:
                    continue
                for media_id, labels in tags_by_media.items():
                    if labels:
                        series_label_additions.setdefault(media_id, set()).update(
                            labels & effective_labels
                        )

            successful_db_series_ids = {
                db_id
                for config_id, mapping in sonarr_arr_to_db_by_config.items()
                if config_id in sonarr_successful_config_ids
                for db_id in mapping.values()
            }
            failed_db_series_ids = {
                db_id
                for config_id, mapping in sonarr_arr_to_db_by_config.items()
                if config_id in sonarr_failed_config_ids
                for db_id in mapping.values()
            }
            refreshable_db_series_ids = successful_db_series_ids - failed_db_series_ids
            if refreshable_db_series_ids and not require_fresh:
                async with async_db() as db:
                    result = await db.execute(
                        select(Series).where(Series.id.in_(refreshable_db_series_ids))
                    )
                    for series in result.scalars().all():
                        confirmed = series_label_additions.get(series.id, set())
                        if series_needs_full_refresh:
                            # Every label the arrs report for this item is known, so the
                            # row is replaced rather than patched. This also clears a
                            # label whose tag was deleted from the catalog, which a strip
                            # set derived from that catalog cannot name.
                            series.arr_tags = sorted(confirmed)
                            continue
                        current = set(series.arr_tags or [])
                        current -= series_refreshed_labels
                        current |= confirmed
                        series.arr_tags = sorted(current)
                    await db.commit()
            elif sonarr_failed_config_ids and not refreshable_db_series_ids:
                LOG.warning(
                    "Sonarr tag refresh failed for all relevant refs; "
                    "keeping existing series arr_tags rows unchanged"
                )
            label_summary = (
                f"{len(series_refreshed_labels)} catalog labels"
                if series_needs_full_refresh
                else f"labels: {series_refreshed_labels}"
            )
            LOG.debug(
                f"Refreshed arr_tags for {len(refreshable_db_series_ids)} series ({label_summary})"
            )


def _rules_use_monitoring_field(rules: list[ReclaimRule]) -> bool:
    """Return True if any rule condition references the arr.monitored field."""
    return _rules_use_field(rules, "arr.monitored")


def _rules_use_field(rules: list[ReclaimRule], field: str) -> bool:
    """Return True if any rule condition references the requested field."""
    return any(collect_rule_conditions(rule.definition, field=field) for rule in rules)


def _rules_use_any_field(rules: list[ReclaimRule], fields: Iterable[str]) -> bool:
    """Return True if any rule condition references one of the requested fields."""
    return any(_rules_use_field(rules, field) for field in fields)


def _rule_uses_sonarr_fields(rule: ReclaimRule) -> bool:
    return any(
        collect_rule_conditions(rule.definition, field=field)
        for field in SONARR_RULE_FIELDS
    )


async def _season_watch_inventory_rule_data(
    db: AsyncSession,
    rules: list[ReclaimRule],
) -> _SonarrRuleDataResult:
    """Report seasons whose canonical Sonarr episode inventory is unavailable."""
    watch_rules = [
        rule for rule in rules if _rule_uses_season_episode_watch_fields(rule)
    ]
    if not watch_rules:
        return _SonarrRuleDataResult(set(), set())

    rows = (
        await db.execute(
            select(Series.id, Season.sonarr_episode_numbers)
            .join(Season, Season.series_id == Series.id)
            .where(Series.removed_at.is_(None))
        )
    ).all()
    unavailable_series_ids = {
        series_id for series_id, inventory in rows if not inventory
    }
    preserve_protection_keys = {
        (rule.id, series_id)
        for rule in watch_rules
        if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT
        and isinstance(rule.id, int)
        for series_id in unavailable_series_ids
    }
    error = (
        "Run Sync Media to refresh Sonarr's season episode inventory"
        if unavailable_series_ids
        else None
    )
    return _SonarrRuleDataResult(
        unavailable_series_ids=unavailable_series_ids,
        preserve_protection_keys=preserve_protection_keys,
        error=error,
    )


def _rule_uses_playback_fields(rule: ReclaimRule) -> bool:
    return any(
        collect_rule_conditions(rule.definition, field=field)
        for field in ALL_PLAYBACK_RULE_FIELDS | USER_SCOPED_PLAYBACK_FIELDS
    )


# Fields whose answer can change between a candidate being created and its
# automatic deletion firing, simply because somebody watched the media in the
# meantime. They get the same pre-delete recheck the playback fields get.
WATCH_SENSITIVE_RULE_FIELDS = frozenset(
    {
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
        "season.fully_watched",
        "season.watched_percent",
        "season.days_since_watched_this_or_earlier",
        "series.fully_watched",
        "series.watched_percent",
        "playback.fully_watched_usernames",
        *SEASON_PARTIAL_VIEWER_FIELDS,
        "watch.view_count",
        "watch.last_viewed_at",
        "watch.days_since_last_watched",
        "watch.never_watched",
    }
)


def _rule_uses_watch_sensitive_fields(rule: ReclaimRule) -> bool:
    """Return whether a rule's verdict depends on who has watched the media."""
    return _rule_uses_playback_fields(rule) or any(
        collect_rule_conditions(rule.definition, field=field)
        for field in WATCH_SENSITIVE_RULE_FIELDS
    )


def _candidate_uses_episode_numbering(
    candidate: ReclaimCandidate | MatchedCandidateRecord,
    rules: Mapping[int, ReclaimRule],
) -> bool:
    """Protect numbered operations and whole-show decisions using episode data."""
    if not candidate.series_id:
        return False
    matched = [rules[rid] for rid in candidate.matched_rule_ids or [] if rid in rules]
    # Preserve protection outcomes even when integration metadata is unavailable.
    if matched and all(
        normalize_rule_outcome(r) == RULE_OUTCOME_PROTECT for r in matched
    ):
        return False
    if candidate.season_id is not None or candidate.episode_id is not None:
        return True
    return any(
        _rule_uses_watch_sensitive_fields(r) for r in matched
    ) or _rules_use_any_field(
        matched,
        {"arr.days_since_file_added"},
    )


def _targets_with_imported_playback(
    snapshot: PlaybackRuleSnapshot,
) -> set[tuple[str, int]]:
    """Return the targets backed by imported playback events.

    Per-user duration and percent are read from those events, so a target that
    only has native watch state behind it has unknown per-user totals rather
    than zero ones -- the same distinction the aggregate duration fields make.
    """
    return {
        key
        for key, available in snapshot.available_fields_by_target.items()
        if available & IMPORTED_PLAYBACK_DURATION_FIELDS
    }


def _playback_unavailable_target_count(
    snapshot: PlaybackRuleSnapshot,
    rules: Iterable[ReclaimRule],
    target_ids_by_scope: Mapping[str, set[int]],
) -> int:
    """Count preview targets whose playback values these rules cannot read."""
    requested_fields_by_scope: dict[str, set[str]] = defaultdict(set)
    user_scoped_scopes: set[str] = set()
    for rule in rules:
        scope = normalize_rule_target(rule)
        for field in ALL_PLAYBACK_RULE_FIELDS:
            if collect_rule_conditions(rule.definition, field=field):
                requested_fields_by_scope[scope].add(field)
        if any(
            collect_rule_conditions(rule.definition, field=field)
            for field in USER_SCOPED_PLAYBACK_FIELDS
        ):
            user_scoped_scopes.add(scope)
    imported_targets = (
        _targets_with_imported_playback(snapshot) if user_scoped_scopes else set()
    )

    def _unavailable(scope: str, target_id: int) -> bool:
        requested = requested_fields_by_scope.get(scope)
        if requested and not requested.issubset(
            snapshot.available_fields_by_target.get((scope, target_id), set())
        ):
            return True
        # per-user totals are not tracked per field in the snapshot; they come
        # from the same imported events the aggregate duration fields do
        return (
            scope in user_scoped_scopes and (scope, target_id) not in imported_targets
        )

    return sum(
        1
        for scope, target_ids in target_ids_by_scope.items()
        for target_id in target_ids
        if _unavailable(scope, target_id)
    )


async def _activate_playback_history_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    require_fresh: bool = False,
) -> _PlaybackRuleDataResult:
    playback_rules = [rule for rule in rules if _rule_uses_playback_fields(rule)]
    if not playback_rules:
        PlaybackHistoryResolver({}).activate()
        PlaybackUserHistoryResolver({}, available_targets=set()).activate()
        return _PlaybackRuleDataResult(snapshot=None)

    scopes = {normalize_rule_target(rule) for rule in playback_rules}
    # aggregate fields only: the snapshot tracks availability per field for
    # these, while the user-scoped fields are tracked per target instead (see
    # user_scoped_fields below), so mixing them here would compare a field name
    # against a set that can never contain it.
    fields = {
        field
        for rule in playback_rules
        for field in ALL_PLAYBACK_RULE_FIELDS
        if collect_rule_conditions(rule.definition, field=field)
    }
    user_scoped_fields = {
        field
        for rule in playback_rules
        for field in USER_SCOPED_PLAYBACK_FIELDS
        if collect_rule_conditions(rule.definition, field=field)
    }

    # Provider refreshes use their own sessions. Release this evaluator's read
    # transaction before they update persisted snapshots.
    await db.commit()
    native_error: str | None = None
    if fields & NATIVE_PLAYBACK_FIELDS:
        revalidation_phase("native_playback_refresh")
        (
            native_ok,
            native_error,
        ) = await media_watch_snapshot_cache.ensure_fresh_snapshot(
            force=require_fresh,
            allow_stale_on_failure=not require_fresh,
        )
        if not native_ok and native_error:
            LOG.warning(
                "Native playback snapshot refresh failed; affected rule values "
                f"will remain unknown: {native_error}"
            )
        elif native_error:
            LOG.debug(
                "Using stale native playback snapshot during rule preview: "
                f"{native_error}"
            )

    revalidation_phase("history_refresh")
    refresh_result = await refresh_playback_history(force=require_fresh)
    revalidation_phase("playback_snapshot")
    if fields and fields.issubset(HISTORY_RULE_FIELDS) and not user_scoped_fields:
        snapshot = await load_selected_history_snapshot(db, refresh_result, fields)
    else:
        snapshot = await load_playback_rule_snapshot(db, refresh_result)
        if fields & HISTORY_RULE_FIELDS:
            history_snapshot = await load_selected_history_snapshot(
                db, refresh_result, fields & HISTORY_RULE_FIELDS
            )
            snapshot.errors = list(
                dict.fromkeys([*snapshot.errors, *history_snapshot.errors])
            )
            snapshot.available_targets.update(history_snapshot.available_targets)
            for key, values in history_snapshot.values_by_target.items():
                snapshot.values_by_target.setdefault(key, {}).update(values)
                snapshot.available_fields_by_target.setdefault(key, set()).update(
                    history_snapshot.available_fields_by_target[key]
                )
            for scope, reasons in history_snapshot.unavailable_reasons.items():
                snapshot.unavailable_reasons.setdefault(scope, {}).update(reasons)
    PlaybackHistoryResolver(snapshot.values_by_target).activate()
    if user_scoped_fields:
        PlaybackUserHistoryResolver(
            await load_user_playback_totals(db),
            available_targets=_targets_with_imported_playback(snapshot),
        ).activate()
    else:
        # no rule reads per-user totals, so skip the query entirely; an empty
        # observability set keeps the unread resolver from reporting targets as
        # watched by nobody
        PlaybackUserHistoryResolver({}, available_targets=set()).activate()
    log_playback_rule_coverage(snapshot, scopes, fields)
    unavailable_count = snapshot.unavailable_count(scopes, fields)
    if unavailable_count == 0 and not (
        require_fresh and (snapshot.errors or native_error)
    ):
        return _PlaybackRuleDataResult(snapshot=snapshot)

    errors = [*snapshot.errors]
    if native_error and native_error not in errors:
        errors.append(native_error)
    blocking = bool(errors) or not snapshot.has_configured_provider
    if errors:
        error = "; ".join(errors)
    elif not snapshot.has_configured_provider:
        error = "No playback source is configured"
    elif fields & HISTORY_RULE_FIELDS:
        reasons = sorted(
            {
                reason
                for scope_reasons in snapshot.unavailable_reasons.values()
                for reason in scope_reasons
            }
        )
        error = (
            "; ".join(reasons)
            or "Some selected-provider history fields are unavailable"
        )
    elif fields & IMPORTED_PLAYBACK_DURATION_FIELDS:
        error = (
            "Playback duration fields require imported Playback Reporting or "
            "Tautulli history for the media source"
        )
    else:
        error = (
            "Some media targets are not observable by the configured playback sources"
        )
    return _PlaybackRuleDataResult(
        snapshot=snapshot,
        unavailable_count=unavailable_count,
        error=error,
        blocking=blocking,
        native_refresh_error_category=error_category(native_error),
    )


async def _activate_arr_id_rule_data_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
) -> None:
    if not _rules_use_any_field(rules, ARR_ID_RULE_FIELDS):
        ArrRuleDataResolver().activate()
        return

    movie_ids_by_movie_id: dict[int, set[int]] = {}
    series_ids_by_series_id: dict[int, set[int]] = {}
    if _rules_use_field(rules, "arr.movie_ids"):
        rows = (
            await db.execute(
                select(MovieArrRef.movie_id, MovieArrRef.arr_movie_id).where(
                    MovieArrRef.arr_movie_id.is_not(None)
                )
            )
        ).all()
        for movie_id, arr_movie_id in rows:
            movie_ids_by_movie_id.setdefault(movie_id, set()).add(arr_movie_id)
    if _rules_use_field(rules, "arr.series_ids"):
        rows = (
            await db.execute(
                select(SeriesArrRef.series_id, SeriesArrRef.arr_series_id).where(
                    SeriesArrRef.arr_series_id.is_not(None)
                )
            )
        ).all()
        for series_id, arr_series_id in rows:
            series_ids_by_series_id.setdefault(series_id, set()).add(arr_series_id)

    ArrRuleDataResolver(
        movie_ids_by_movie_id=movie_ids_by_movie_id,
        series_ids_by_series_id=series_ids_by_series_id,
    ).activate()


async def _activate_favorites_rule_data_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    require_fresh: bool = False,
) -> None:
    if not _rules_use_any_field(rules, FAVORITES_RULE_FIELDS):
        FavoritesRuleDataResolver({}).activate()
        return

    ok, error = await media_favorites_snapshot_cache.ensure_fresh_snapshot(
        force=require_fresh
    )
    if not ok and error:
        LOG.warning(
            "Favorites/watchlist rule data refresh failed; using existing snapshot: "
            f"{error}"
        )
    elif error:
        LOG.debug(
            f"Using stale favorites/watchlist rule data due to refresh error: {error}"
        )

    rows = (
        await db.execute(
            select(
                MediaFavorite.media_type,
                MediaFavorite.tmdb_id,
                MediaFavorite.username,
            )
        )
    ).all()
    usernames_by_key: dict[tuple[MediaType, int], set[str]] = {}
    for media_type, tmdb_id, username in rows:
        if not tmdb_id or not username:
            continue
        usernames_by_key.setdefault((media_type, int(tmdb_id)), set()).add(
            str(username)
        )
    FavoritesRuleDataResolver(usernames_by_key).activate()


async def _activate_rank_rule_data_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
) -> None:
    if not _rules_use_any_field(rules, RANK_RULE_FIELDS):
        RankRuleDataResolver().activate()
        return

    season_rank_by_id: dict[int, int] = {}
    episode_rank_by_id: dict[int, int] = {}

    if _rules_use_field(rules, "season.position_by_air_date"):
        season_rows = (
            await db.execute(
                select(
                    Season.id,
                    Season.series_id,
                    Season.season_number,
                    Season.air_date,
                    Season.arr_added_at,
                ).where(Season.season_number > 0)
            )
        ).all()
        seasons_by_series: dict[int, list[tuple[int, datetime, int]]] = {}
        for (
            season_id,
            series_id,
            season_number,
            air_date,
            arr_added_at,
        ) in season_rows:
            rank_date = air_date or arr_added_at
            if rank_date is None:
                continue
            seasons_by_series.setdefault(series_id, []).append(
                (season_id, ensure_utc(rank_date), int(season_number))
            )
        for ranked_seasons in seasons_by_series.values():
            ranked_seasons.sort(key=lambda item: (item[1], item[2]), reverse=True)
            for index, (season_id, _rank_date, _season_number) in enumerate(
                ranked_seasons, start=1
            ):
                season_rank_by_id[season_id] = index

    if _rules_use_field(rules, "episode.position_by_air_date"):
        episode_rows = (
            await db.execute(
                select(
                    Episode.id,
                    Season.series_id,
                    Season.season_number,
                    Episode.episode_number,
                    Episode.air_date,
                    Episode.arr_added_at,
                )
                .join(Season, Episode.season_id == Season.id)
                .where(Season.season_number > 0)
            )
        ).all()
        episodes_by_series: dict[int, list[tuple[int, datetime, int, int]]] = {}
        for (
            episode_id,
            series_id,
            season_number,
            episode_number,
            air_date,
            arr_added_at,
        ) in episode_rows:
            rank_date = air_date or arr_added_at
            if rank_date is None:
                continue
            episodes_by_series.setdefault(series_id, []).append(
                (
                    episode_id,
                    ensure_utc(rank_date),
                    int(season_number),
                    int(episode_number),
                )
            )
        for ranked_episodes in episodes_by_series.values():
            ranked_episodes.sort(
                key=lambda item: (item[1], item[2], item[3]), reverse=True
            )
            for index, (
                episode_id,
                _rank_date,
                _season_number,
                _episode_number,
            ) in enumerate(ranked_episodes, start=1):
                episode_rank_by_id[episode_id] = index

    RankRuleDataResolver(
        season_rank_by_id=season_rank_by_id,
        episode_rank_by_id=episode_rank_by_id,
    ).activate()


def _normalized_rule_collection_name(value: str | None) -> str | None:
    if not value:
        return None
    normalized = str(value).strip()
    return normalized.casefold() if normalized else None


async def _managed_collection_names(db: AsyncSession) -> set[str]:
    """Normalized names of the collections Reclaimerr manages itself.

    Collection-sibling rule data must not treat Reclaimerr's own Leaving Soon
    collections as a user-curated collection. The titles are configurable, so
    they are read from settings rather than assumed.
    """
    settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
    titles = LeavingSoonTitles(
        movies=normalize_leaving_soon_movie_title(
            getattr(settings_row, "leaving_soon_movie_collection_title", None)
        ),
        series=normalize_leaving_soon_series_title(
            getattr(settings_row, "leaving_soon_series_collection_title", None)
        ),
    )
    return {
        normalized
        for title in (titles.movies, titles.series)
        if (normalized := _normalized_rule_collection_name(title))
    }


async def _activate_collection_sibling_rule_data_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
) -> None:
    if not _rules_use_any_field(rules, COLLECTION_RULE_FIELDS):
        CollectionSiblingRuleDataResolver({}).activate()
        return

    rows = (
        await db.execute(
            select(
                Movie.id,
                Movie.last_viewed_at,
                MovieVersion.media_server_collection_names,
            )
            .join(MovieVersion, MovieVersion.movie_id == Movie.id)
            .where(Movie.removed_at.is_(None))
        )
    ).all()

    movie_collections: dict[int, set[str]] = {}
    collection_watch_dates: dict[str, list[tuple[int, datetime]]] = {}
    managed_names = await _managed_collection_names(db)
    for movie_id, last_viewed_at, collection_names in rows:
        normalized_names = {
            normalized
            for name in (collection_names or [])
            if (normalized := _normalized_rule_collection_name(str(name)))
            and normalized not in managed_names
        }
        if not normalized_names:
            continue
        movie_collections.setdefault(movie_id, set()).update(normalized_names)
        if last_viewed_at is None:
            continue
        watched_at = ensure_utc(last_viewed_at)
        for name in normalized_names:
            collection_watch_dates.setdefault(name, []).append((movie_id, watched_at))

    latest_by_movie_id: dict[int, datetime | None] = {}
    for movie_id, collection_names in movie_collections.items():
        candidates = [
            watched_at
            for collection_name in collection_names
            for sibling_id, watched_at in collection_watch_dates.get(
                collection_name, []
            )
            if sibling_id != movie_id
        ]
        latest_by_movie_id[movie_id] = max(candidates) if candidates else None

    CollectionSiblingRuleDataResolver(latest_by_movie_id).activate()


def _parse_sonarr_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return ensure_utc(parsed)


def _sonarr_episode_season_number(episode: Mapping[str, object]) -> int | None:
    value = episode.get("seasonNumber")
    if not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_sonarr_finale(episode: Mapping[str, object]) -> bool:
    return str(episode.get("finaleType") or "").strip().lower() in {"season", "series"}


def _sonarr_season_air_states(
    episodes_by_ref: Iterable[
        tuple[list[dict[str, object]], Mapping[int, datetime] | None]
    ],
    now: datetime,
) -> dict[int, SonarrSeasonAirState]:
    """Summarize each season's air and finale file state.

    Episodes from every Sonarr instance holding the series are passed together,
    so one instance still waiting on an episode keeps the season unfinished.
    An episode without an air date is counted as unaired: Sonarr lists announced
    episodes before they are scheduled.
    """
    by_season: dict[
        int, list[tuple[Mapping[str, object], Mapping[int, datetime] | None]]
    ] = {}
    for episodes, import_dates in episodes_by_ref:
        for episode in episodes:
            season_number = _sonarr_episode_season_number(episode)
            if season_number is not None:
                by_season.setdefault(season_number, []).append((episode, import_dates))

    states: dict[int, SonarrSeasonAirState] = {}
    for season_number, season_episodes in by_season.items():
        has_finale = False
        has_unaired = False
        finale_downloaded = False
        finale_import_history_unavailable = False
        finale_import_dates: list[datetime] = []
        aired_finales: list[datetime] = []
        aired: list[datetime] = []
        for episode, import_dates in season_episodes:
            air_date = _parse_sonarr_datetime(episode.get("airDateUtc"))
            is_finale = _is_sonarr_finale(episode)
            has_finale = has_finale or is_finale
            if is_finale and episode.get("hasFile") is True:
                finale_downloaded = True
                if import_dates is None:
                    finale_import_history_unavailable = True
                else:
                    episode_id = as_int(episode.get("id"))
                    imported_at = import_dates.get(episode_id) if episode_id else None
                    episode_file = episode.get("episodeFile")
                    if imported_at is None and isinstance(episode_file, Mapping):
                        imported_at = _parse_sonarr_datetime(
                            episode_file.get("dateAdded")
                        )
                    if imported_at is not None:
                        finale_import_dates.append(ensure_utc(imported_at))
            if air_date is None or air_date > now:
                has_unaired = True
                continue
            aired.append(air_date)
            if is_finale:
                aired_finales.append(air_date)
        states[season_number] = SonarrSeasonAirState(
            has_finale=has_finale,
            has_unaired_episodes=has_unaired,
            finale_aired_at=max(aired_finales) if aired_finales else None,
            last_aired_at=max(aired) if aired else None,
            finale_downloaded=finale_downloaded,
            finale_imported_at=min(finale_import_dates, default=None),
            finale_import_history_unavailable=finale_import_history_unavailable,
        )
    return states


def _aggregate_sonarr_ref_field(
    states: Sequence[_SonarrRefRuleState],
    field: str,
) -> SonarrRuleValue:
    values = [getattr(state, field) for state in states]
    if any(value is True for value in values):
        return True
    if values and all(value is False for value in values):
        return False
    return RULE_VALUE_UNAVAILABLE


def _aggregate_sonarr_status(
    states: Sequence[_SonarrRefRuleState],
) -> SonarrRuleValue:
    if not states:
        return RULE_VALUE_UNAVAILABLE
    statuses = [state.series_status for state in states]
    if any(status is RULE_VALUE_UNAVAILABLE for status in statuses):
        return RULE_VALUE_UNAVAILABLE
    normalized = {str(status).strip().lower() for status in statuses if status}
    if len(normalized) != 1:
        return RULE_VALUE_UNAVAILABLE
    return normalized.pop()


def _sonarr_values_by_series(
    series_ids: Iterable[int],
    states_by_series_id: Mapping[int, Sequence[_SonarrRefRuleState]],
) -> dict[int, dict[str, SonarrRuleValue]]:
    return {
        series_id: {
            SONARR_UNAIRED_FIELD: _aggregate_sonarr_ref_field(
                states_by_series_id.get(series_id, []),
                "has_unaired_episodes",
            ),
            SONARR_FINALE_FIELD: _aggregate_sonarr_ref_field(
                states_by_series_id.get(series_id, []),
                "has_finale",
            ),
            SONARR_STATUS_FIELD: _aggregate_sonarr_status(
                states_by_series_id.get(series_id, [])
            ),
        }
        for series_id in series_ids
    }


async def _activate_sonarr_rule_data_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    sonarr_series_snapshot: _SonarrSeriesSnapshot | None = None,
) -> _SonarrRuleDataResult:
    """Load Sonarr-derived values needed by active TV rules."""
    watch_inventory_result = await _season_watch_inventory_rule_data(db, rules)
    sonarr_rules = [
        rule
        for rule in rules
        if normalize_rule_target(rule) in {TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE}
        and _rule_uses_sonarr_fields(rule)
    ]
    if not sonarr_rules:
        SonarrRuleDataResolver({}).activate()
        return _SonarrRuleDataResult(
            unavailable_series_ids=set(),
            preserve_protection_keys=(watch_inventory_result.preserve_protection_keys),
        )

    episode_state_rules = [
        rule
        for rule in sonarr_rules
        if normalize_rule_target(rule) == TARGET_SERIES
        and any(
            collect_rule_conditions(rule.definition, field=field)
            for field in (SONARR_UNAIRED_FIELD, SONARR_FINALE_FIELD)
        )
    ]
    status_rules = [
        rule
        for rule in sonarr_rules
        if collect_rule_conditions(rule.definition, field=SONARR_STATUS_FIELD)
    ]
    season_air_rules = [
        rule
        for rule in sonarr_rules
        if normalize_rule_target(rule) in {TARGET_SEASON, TARGET_EPISODE}
        and any(
            collect_rule_conditions(rule.definition, field=field)
            for field in SONARR_SEASON_RULE_FIELDS
        )
    ]
    finale_import_rules = [
        rule
        for rule in season_air_rules
        if collect_rule_conditions(
            rule.definition, field=SONARR_SEASON_DAYS_SINCE_FINALE_IMPORTED_FIELD
        )
    ]

    query_options = [selectinload(Series.service_refs)]
    if _rules_use_field(sonarr_rules, "series.library_season_count"):
        query_options.append(selectinload(Series.seasons))
    series_rows = (
        (
            await db.execute(
                select(Series)
                .where(Series.removed_at.is_(None))
                .options(*query_options)
            )
        )
        .scalars()
        .all()
    )
    series_by_id = {series.id: series for series in series_rows}
    series_ids = set(series_by_id)

    ref_rows = (
        await db.execute(
            select(
                SeriesArrRef.series_id,
                SeriesArrRef.service_config_id,
                SeriesArrRef.arr_series_id,
            ).where(SeriesArrRef.series_id.in_(series_ids))
        )
    ).all()
    refs_by_series_id: dict[int, list[tuple[int, int]]] = {}
    config_ids: set[int] = set()
    for series_id, config_id, arr_series_id in ref_rows:
        refs_by_series_id.setdefault(series_id, []).append((config_id, arr_series_id))
        config_ids.add(config_id)

    sonarr_series_snapshot = sonarr_series_snapshot or _SonarrSeriesSnapshot()
    clients = sonarr_series_snapshot.clients
    if set(clients) == {0}:
        clients = {config_id: clients[0] for config_id in config_ids}

    errors: list[str] = []
    sonarr_series_by_config: dict[int, dict[int, Any]] = {}

    async def load_series(config_id: int, client: Any) -> None:
        try:
            items = await sonarr_series_snapshot.get_all_series(client)
        except Exception as exc:
            errors.append(
                f"config {config_id} series list: {summarize_error_message(str(exc))}"
            )
            return
        sonarr_series_by_config[config_id] = {
            item.id: item for item in items if getattr(item, "id", None) is not None
        }

    await asyncio.gather(
        *(load_series(config_id, client) for config_id, client in clients.items())
    )

    now = datetime.now(UTC)
    states_by_series_id: dict[int, list[_SonarrRefRuleState]] = {}
    for series_id, refs in refs_by_series_id.items():
        states: list[_SonarrRefRuleState] = []
        for config_id, arr_series_id in refs:
            state = _SonarrRefRuleState(
                config_id=config_id,
                arr_series_id=arr_series_id,
            )
            states.append(state)
            sonarr_series = sonarr_series_by_config.get(config_id, {}).get(
                arr_series_id
            )
            if sonarr_series is None:
                continue
            raw_status = str(getattr(sonarr_series, "status", "") or "").strip()
            if raw_status:
                state.series_status = raw_status.lower()
            regular_seasons = [
                season
                for season in getattr(sonarr_series, "seasons", [])
                if getattr(season, "season_number", 0) > 0
            ]
            if not regular_seasons:
                continue
            latest_season = max(
                regular_seasons,
                key=lambda season: season.season_number,
            )
            state.latest_season_number = latest_season.season_number
            statistics = getattr(latest_season, "statistics", None)
            next_airing = (
                _parse_sonarr_datetime(statistics.get("nextAiring"))
                if isinstance(statistics, Mapping)
                else None
            )
            if next_airing is not None and next_airing > now:
                state.has_unaired_episodes = True
        states_by_series_id[series_id] = states

    partial_values = _sonarr_values_by_series(series_ids, states_by_series_id)
    SonarrRuleDataResolver(partial_values).activate()

    needed_series_ids: set[int] = set()
    for series_id, series in series_by_id.items():
        if any(
            evaluate_advanced_rule_state(
                rule,
                target_scope=TARGET_SERIES,
                series=series,
            )
            is None
            for rule in episode_state_rules
        ):
            needed_series_ids.add(series_id)

    semaphores: dict[int, asyncio.Semaphore] = {}

    async def load_latest_season(
        series_id: int,
        state: _SonarrRefRuleState,
    ) -> None:
        if state.latest_season_number is None:
            return
        client = clients.get(state.config_id)
        if client is None:
            return
        semaphore = semaphores.setdefault(
            id(client), asyncio.Semaphore(SONARR_EPISODE_FETCH_CONCURRENCY)
        )
        try:
            async with semaphore:
                episodes = await client.get_episodes(
                    state.arr_series_id,
                    season_number=state.latest_season_number,
                )
        except Exception as exc:
            errors.append(
                "config "
                f"{state.config_id} series {state.arr_series_id} season "
                f"{state.latest_season_number}: {summarize_error_message(str(exc))}"
            )
            return

        latest_episodes = [
            episode
            for episode in episodes
            if _sonarr_episode_season_number(episode) == state.latest_season_number
            and state.latest_season_number > 0
        ]
        if not latest_episodes:
            return
        state.has_unaired_episodes = any(
            (air_date := _parse_sonarr_datetime(episode.get("airDateUtc"))) is not None
            and air_date > now
            for episode in latest_episodes
        )
        state.has_finale = any(
            _is_sonarr_finale(episode) for episode in latest_episodes
        )

    await asyncio.gather(
        *(
            load_latest_season(series_id, state)
            for series_id in needed_series_ids
            for state in states_by_series_id.get(series_id, [])
        )
    )

    season_air_states: dict[tuple[int, int], SonarrSeasonAirState] = {}
    season_air_failed_series_ids: set[int] = set()
    finale_import_failed_series_ids: set[int] = set()
    history_tasks: dict[int, asyncio.Task[dict[int, datetime] | None]] = {}

    async def load_series_episodes(
        state: _SonarrRefRuleState,
    ) -> list[dict[str, object]] | None:
        client = clients.get(state.config_id)
        if client is None:
            return None
        semaphore = semaphores.setdefault(
            id(client), asyncio.Semaphore(SONARR_EPISODE_FETCH_CONCURRENCY)
        )
        try:
            async with semaphore:
                if finale_import_rules:
                    return await client.get_episodes(
                        state.arr_series_id, include_episode_file=True
                    )
                return await client.get_episodes(state.arr_series_id)
        except Exception as exc:
            errors.append(
                f"config {state.config_id} series {state.arr_series_id} episodes: "
                f"{summarize_error_message(str(exc))}"
            )
            return None

    async def load_import_history(
        client: SonarrClient, config_id: int
    ) -> dict[int, datetime] | None:
        try:
            return await client.get_episode_first_import_dates()
        except Exception as exc:
            errors.append(
                f"config {config_id} episode import history: "
                f"{summarize_error_message(str(exc))}"
            )
            return None

    async def load_finale_import_dates(
        state: _SonarrRefRuleState, episodes: list[dict[str, object]]
    ) -> Mapping[int, datetime] | None:
        if not finale_import_rules or not any(
            _is_sonarr_finale(episode) and episode.get("hasFile") is True
            for episode in episodes
        ):
            return {}
        client = clients[state.config_id]
        key = id(client)
        task = history_tasks.get(key)
        if task is None:
            task = asyncio.create_task(load_import_history(client, state.config_id))
            history_tasks[key] = task
        return await task

    async def load_season_air_states(series_id: int) -> None:
        states = states_by_series_id.get(series_id, [])
        results = await asyncio.gather(
            *(load_series_episodes(state) for state in states)
        )
        if not results or any(episodes is None for episodes in results):
            season_air_failed_series_ids.add(series_id)
            return
        refs = [
            (state, episodes) for state, episodes in zip(states, results) if episodes
        ]
        import_dates = await asyncio.gather(
            *(load_finale_import_dates(state, episodes) for state, episodes in refs)
        )
        if any(dates is None for dates in import_dates):
            finale_import_failed_series_ids.add(series_id)
        merged = _sonarr_season_air_states(
            ((episodes, dates) for (_, episodes), dates in zip(refs, import_dates)), now
        )
        for season_number, season_state in merged.items():
            season_air_states[(series_id, season_number)] = season_state

    if season_air_rules:
        await asyncio.gather(
            *(load_season_air_states(series_id) for series_id in states_by_series_id)
        )

    final_values = _sonarr_values_by_series(series_ids, states_by_series_id)
    SonarrRuleDataResolver(final_values, season_air_states).activate()

    unavailable_series_ids: set[int] = set()
    preserve_protection_keys: set[SonarrProtectionPreserveKey] = set()
    for failed_series_ids, affected_rules in (
        (season_air_failed_series_ids, season_air_rules),
        (finale_import_failed_series_ids, finale_import_rules),
    ):
        unavailable_series_ids.update(failed_series_ids)
        for series_id in failed_series_ids:
            for rule in affected_rules:
                if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT and isinstance(
                    rule.id, int
                ):
                    preserve_protection_keys.add((rule.id, series_id))
    for series_id, series in series_by_id.items():
        for rule in episode_state_rules:
            if (
                evaluate_advanced_rule_state(
                    rule,
                    target_scope=TARGET_SERIES,
                    series=series,
                )
                is not None
            ):
                continue
            unavailable_series_ids.add(series_id)
            if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT and isinstance(
                rule.id, int
            ):
                preserve_protection_keys.add((rule.id, series_id))

        if (
            status_rules
            and final_values[series_id][SONARR_STATUS_FIELD] is RULE_VALUE_UNAVAILABLE
        ):
            unavailable_series_ids.add(series_id)
            for rule in status_rules:
                if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT and isinstance(
                    rule.id, int
                ):
                    preserve_protection_keys.add((rule.id, series_id))

    error: str | None = None
    if unavailable_series_ids:
        if errors:
            details = "; ".join(errors[:3])
            suffix = f"; and {len(errors) - 3} more" if len(errors) > 3 else ""
            error = f"{details}{suffix}"
        elif not clients:
            error = "Sonarr is not configured"
        else:
            error = (
                "Sonarr returned no usable or consistent rule data for "
                f"{len(unavailable_series_ids)} series"
            )
        LOG.warning(
            "Sonarr rules have unavailable data for "
            f"{len(unavailable_series_ids)} series: {error}"
        )
    else:
        LOG.debug(
            "Activated Sonarr rule data for "
            f"{len(series_ids)} series; fetched episodes for "
            f"{len(needed_series_ids)} series"
        )

    preserve_protection_keys.update(watch_inventory_result.preserve_protection_keys)
    return _SonarrRuleDataResult(
        unavailable_series_ids=unavailable_series_ids,
        preserve_protection_keys=preserve_protection_keys,
        error=error,
    )


async def _refresh_arr_monitoring_for_rules(
    rules: list[ReclaimRule],
    *,
    sonarr_series_snapshot: _SonarrSeriesSnapshot | None = None,
) -> None:
    """Sync arr monitoring status (series + season for Sonarr, movie for Radarr) into the DB.

    Only runs if at least one active rule uses arr.monitored.
    Multi arr semantics: OR across instances - monitored=True wins.
    """
    if not _rules_use_monitoring_field(rules):
        return

    movie_rules = [r for r in rules if normalize_rule_target(r) == TARGET_MOVIE_VERSION]
    series_rules = [
        r
        for r in rules
        if normalize_rule_target(r) in {TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE}
    ]

    #### radarr: refresh movie monitoring ####
    if movie_rules:
        radarr_clients = service_manager.radarr_clients()
        if not radarr_clients and service_manager.radarr:
            radarr_clients = {0: service_manager.radarr}

        if radarr_clients:
            async with async_db() as db:
                rows = (
                    await db.execute(
                        select(
                            MovieArrRef.arr_movie_id,
                            MovieArrRef.movie_id,
                            MovieArrRef.service_config_id,
                        )
                    )
                ).all()

            arr_to_db_by_config: dict[int, dict[int, int]] = {}
            for arr_movie_id, db_movie_id, config_id in rows:
                arr_to_db_by_config.setdefault(config_id, {})[arr_movie_id] = (
                    db_movie_id
                )

            # OR (accumulate monitoring across all instances)
            movie_monitored: dict[int, bool] = {}
            for config_id, client in radarr_clients.items():
                try:
                    all_movies = await client.get_all_movies()
                except Exception as e:
                    LOG.warning(
                        f"Failed to fetch Radarr movies for monitoring (config {config_id}): {e}"
                    )
                    continue

                arr_to_db = arr_to_db_by_config.get(config_id, {})
                for radarr_movie in all_movies:
                    db_id = arr_to_db.get(radarr_movie.id)
                    if db_id is not None:
                        movie_monitored[db_id] = (
                            movie_monitored.get(db_id, False) or radarr_movie.monitored
                        )

            if movie_monitored:
                async with async_db() as db:
                    result = await db.execute(
                        select(Movie).where(Movie.id.in_(movie_monitored.keys()))
                    )
                    for movie in result.scalars().all():
                        movie.is_monitored = movie_monitored[movie.id]
                    await db.commit()
                LOG.debug(f"Refreshed arr monitoring for {len(movie_monitored)} movies")

    #### sonarr: refresh series + season monitoring ####
    if series_rules:
        sonarr_series_snapshot = sonarr_series_snapshot or _SonarrSeriesSnapshot()
        sonarr_clients = sonarr_series_snapshot.clients

        if sonarr_clients:
            async with async_db() as db:
                rows = (
                    await db.execute(
                        select(
                            SeriesArrRef.arr_series_id,
                            SeriesArrRef.series_id,
                            SeriesArrRef.service_config_id,
                        )
                    )
                ).all()

            sonarr_arr_to_db_by_config: dict[int, dict[int, int]] = {}
            for arr_series_id, db_series_id, config_id in rows:
                sonarr_arr_to_db_by_config.setdefault(config_id, {})[arr_series_id] = (
                    db_series_id
                )

            # OR (accumulate series monitoring and per-season monitoring across instances)
            series_monitored: dict[int, bool] = {}
            # (db_series_id, season_number) -> monitored
            season_monitored: dict[tuple[int, int], bool] = {}

            for config_id, sonarr_client in sonarr_clients.items():
                try:
                    all_sonarr_series = await sonarr_series_snapshot.get_all_series(
                        sonarr_client
                    )
                except Exception as e:
                    LOG.warning(
                        f"Failed to fetch Sonarr series for monitoring (config {config_id}): {e}"
                    )
                    continue

                arr_to_db = sonarr_arr_to_db_by_config.get(config_id, {})
                for sonarr_series in all_sonarr_series:
                    db_id = arr_to_db.get(sonarr_series.id)
                    if db_id is None:
                        continue
                    series_monitored[db_id] = (
                        series_monitored.get(db_id, False) or sonarr_series.monitored
                    )
                    for sonarr_season in sonarr_series.seasons:
                        key = (db_id, sonarr_season.season_number)
                        season_monitored[key] = (
                            season_monitored.get(key, False) or sonarr_season.monitored
                        )

            if series_monitored:
                async with async_db() as db:
                    # update series monitoring
                    series_result = await db.execute(
                        select(Series).where(Series.id.in_(series_monitored.keys()))
                    )
                    for series in series_result.scalars().all():
                        series.is_monitored = series_monitored[series.id]

                    # update season monitoring (load all seasons for tracked series)
                    if season_monitored:
                        season_result = await db.execute(
                            select(Season).where(
                                Season.series_id.in_(series_monitored.keys())
                            )
                        )
                        for season in season_result.scalars().all():
                            key = (season.series_id, season.season_number)
                            if key in season_monitored:
                                season.is_monitored = season_monitored[key]

                    await db.commit()
                LOG.debug(
                    f"Refreshed arr monitoring for {len(series_monitored)} series "
                    f"and {len(season_monitored)} season entries"
                )


def _rule_uses_seerr_fields(rule: ReclaimRule) -> bool:
    """Return True if the rule conditions reference any Seerr request state fields."""
    for _ in collect_rule_conditions(rule.definition, field="seerr.requested"):
        return True
    for _ in collect_rule_conditions(
        rule.definition, field="seerr.requested_by_user_ids"
    ):
        return True
    for field in (
        "seerr.requester_has_watched",
        "seerr.requester_watched_after_request",
    ):
        for _ in collect_rule_conditions(rule.definition, field=field):
            return True
    for field in ("seerr.last_requested_at", "seerr.days_since_last_requested"):
        for _ in collect_rule_conditions(rule.definition, field=field):
            return True
    return False


def _rule_uses_season_episode_watch_fields(rule: ReclaimRule) -> bool:
    """Return True if the rule references episode-level watch progress fields.

    Covers the whole-series roll-up as well as the season fields: both are
    computed from Sonarr's episode inventory and the locally stored episodes, so
    both need the episodes eager-loaded and the same missing-inventory handling.
    """
    return any(
        collect_rule_conditions(rule.definition, field=field)
        for field in EPISODE_WATCH_PROGRESS_FIELDS
    )


def _rules_use_season_episode_watch_fields(rules: list[ReclaimRule]) -> bool:
    """Return True if any rule references episode-level watch progress fields."""
    return any(_rule_uses_season_episode_watch_fields(r) for r in rules)


def _rules_use_seerr_fields(rules: list[ReclaimRule]) -> bool:
    """Return True if any of the rules reference Seerr request state fields."""
    return any(_rule_uses_seerr_fields(r) for r in rules)


def _normalize_watch_key(value: str | None) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized or None


async def _seerr_instance_names(
    db: AsyncSession, config_ids: Collection[int]
) -> dict[int, str]:
    """Display names for Seerr configs, so a report can say which one is down."""
    if not config_ids:
        return {}
    rows = (
        await db.execute(
            select(ServiceConfig.id, ServiceConfig.name).where(
                ServiceConfig.id.in_(set(config_ids))
            )
        )
    ).all()
    names = {config_id: (name or f"Seerr #{config_id}") for config_id, name in rows}
    return {
        config_id: names.get(config_id, f"Seerr #{config_id}")
        for config_id in config_ids
    }


def _seerr_error_summary(
    errors_by_config_id: Mapping[int, str], names: Mapping[int, str]
) -> str | None:
    """Join per-instance failures, naming each Seerr the way the user named it."""
    if not errors_by_config_id:
        return None
    return "; ".join(
        f"{names.get(config_id, f'Seerr #{config_id}')}: {error}"
        for config_id, error in sorted(errors_by_config_id.items())
    )


def _bare_requester_identity_keys(requester_key: str) -> set[str]:
    """Last-resort identity for a requester Seerr gave no name for.

    Playback providers record the id Seerr itself issued, never Reclaimerr's
    instance-qualified form, so matching on the qualified key would find nothing
    and quietly report "did not watch" for every such requester.
    """
    bare_id = seerr_user_id_of(requester_key)
    return {str(bare_id)} if bare_id is not None else set()


def _extract_requester_mapping_identity(
    requester_key: str,
    requester_identity_keys: set[str],
    mapping: dict[str, Any],
) -> bool:
    """Whether one saved mapping describes this requester.

    A mapping may name a Seerr instance or leave it unset. Unset means "the
    named user on any instance", which is what someone who exists on both Seerrs
    under the same name wants; naming one confines the mapping to that
    instance's user.

    Note which half of "named user" does the work when no instance is given: the
    username, not the user id. A user id only identifies a person inside the
    Seerr that issued it, so spreading one across instances would match a
    different person on each -- the exact confusion the qualified requester
    format exists to prevent. An unscoped mapping therefore matches by name
    whenever it has one, and only falls back to the bare id when it has no name
    at all, which is the shape a single-Seerr install wrote before instances
    were recorded.
    """
    mapped_config_id = mapping.get("seerr_service_config_id")
    scoped_to_instance = mapped_config_id is not None
    if scoped_to_instance:
        try:
            if int(mapped_config_id) != seerr_config_id_of(requester_key):
                return False
        except (TypeError, ValueError):
            return False

    raw_name = _normalize_watch_key(mapping.get("seerr_username"))
    if not scoped_to_instance and raw_name:
        return raw_name in requester_identity_keys

    raw_id = mapping.get("seerr_user_id")
    if raw_id is not None:
        try:
            return int(raw_id) == seerr_user_id_of(requester_key)
        except (TypeError, ValueError):
            return False
    return bool(raw_name and raw_name in requester_identity_keys)


def _extract_mapping_service(mapping: dict[str, Any]) -> Service | None:
    raw_service = mapping.get("service_type")
    if raw_service is None:
        return None
    try:
        if isinstance(raw_service, Service):
            return raw_service
        return Service(str(raw_service))
    except Exception:
        return None


def _build_watch_keys_for_requester(
    *,
    requester_key: str,
    requester_identity_keys: set[str],
    target_service: Service,
    mappings: list[dict[str, Any]],
    alias_index: AliasIndex | None = None,
) -> set[str]:
    keys: set[str] = set()
    for mapping in mappings:
        if not _extract_requester_mapping_identity(
            requester_key, requester_identity_keys, mapping
        ):
            continue
        service_scope = _extract_mapping_service(mapping)
        if service_scope is not None and service_scope is not target_service:
            continue
        media_user_key = _normalize_watch_key(mapping.get("media_user_key"))
        if media_user_key:
            keys.add(media_user_key)

    # fallback by direct normalized identity keys
    keys.update(requester_identity_keys)
    if alias_index is None:
        return keys
    # One known name is enough: the registry supplies the rest of the names the
    # same provider account answers to, which is how a Seerr display name
    # reaches a Plex history key or a Tracearr username.
    return expand_watch_keys(keys, alias_index, target_service)


# (target_scope, tmdb_id, season_number, episode_number) -> watched
RequesterWatchTargets = dict[tuple[str, int, int | None, int | None], bool]


def _requested_seasons_for_requester(
    *,
    snapshot: SeerrRequestSnapshot,
    tmdb_id: int,
    requester_key: str,
    series_requested_at: datetime,
    season_numbers: Iterable[int],
) -> dict[int, datetime]:
    """Return the earliest request date this requester has per season.

    Older Seerr responses do not identify requested seasons at all; those fall
    back to the series request date so the season is still judged rather than
    silently skipped.
    """
    requested_seasons = {
        season_number: by_user[requester_key]
        for (series_tmdb_id, season_number), by_user in (
            snapshot.first_request_at_by_series_season_user.items()
        )
        if series_tmdb_id == tmdb_id and requester_key in by_user
    }
    if not requested_seasons:
        requested_seasons = {
            season_number: series_requested_at for season_number in season_numbers
        }
    return requested_seasons


def _requester_watched_at_by_coordinate(
    *,
    requester_key: str,
    requester_identity_keys: set[str],
    watch_by_service_and_user: Mapping[
        Service, Mapping[str, Mapping[tuple[int, int], datetime]]
    ],
    mappings: list[dict[str, Any]],
    alias_index: AliasIndex | None,
) -> dict[tuple[int, int], datetime]:
    """Latest completed play per episode for one requester, across every source.

    One person can be recorded under several names on the same server, so the
    keys are expanded first and the newest play per episode wins.
    """
    watched_at_by_coordinate: dict[tuple[int, int], datetime] = {}
    for watch_service, watch_by_user in watch_by_service_and_user.items():
        candidate_keys = _build_watch_keys_for_requester(
            requester_key=requester_key,
            requester_identity_keys=requester_identity_keys,
            target_service=watch_service,
            mappings=mappings,
            alias_index=alias_index,
        )
        for watch_key in candidate_keys:
            for coordinate, watched_at in watch_by_user.get(watch_key, {}).items():
                watched_at_utc = ensure_utc(watched_at)
                existing = watched_at_by_coordinate.get(coordinate)
                if existing is None or watched_at_utc > existing:
                    watched_at_by_coordinate[coordinate] = watched_at_utc
    return watched_at_by_coordinate


def _requester_movie_watched_at(
    *,
    requester_key: str,
    requester_identity_keys: set[str],
    watch_by_service_and_user: Mapping[Service, Mapping[str, datetime]],
    mappings: list[dict[str, Any]],
    alias_index: AliasIndex | None,
) -> datetime | None:
    """Latest completed movie play for one requester, across every source."""
    latest_watched_at: datetime | None = None
    for watch_service, watch_by_user in watch_by_service_and_user.items():
        candidate_keys = _build_watch_keys_for_requester(
            requester_key=requester_key,
            requester_identity_keys=requester_identity_keys,
            target_service=watch_service,
            mappings=mappings,
            alias_index=alias_index,
        )
        for watch_key in candidate_keys:
            watched_at = watch_by_user.get(watch_key)
            if watched_at is None:
                continue
            watched_at_utc = ensure_utc(watched_at)
            if latest_watched_at is None or watched_at_utc > latest_watched_at:
                latest_watched_at = watched_at_utc
    return latest_watched_at


def _compute_requester_has_watched_for_key(
    *,
    media_key: tuple[MediaType, int],
    snapshot: SeerrRequestSnapshot,
    watch_by_service_and_user: Mapping[
        tuple[MediaType, int], Mapping[Service, Mapping[str, datetime]]
    ],
    mappings: list[dict[str, Any]],
    alias_index: AliasIndex | None = None,
) -> tuple[bool, bool]:
    """Return (a requester watched it, a requester watched it after requesting).

    Both answers come from one pass because they share the expensive half --
    expanding each requester's identities into the keys providers actually
    recorded plays under.
    """
    watches_for_key = watch_by_service_and_user.get(media_key)
    if not watches_for_key:
        return False, False
    requester_times = snapshot.first_request_at_by_key_user.get(media_key, {})
    if not requester_times:
        return False, False

    watched_ever = False
    for requester_key, requested_at in requester_times.items():
        requested_at_utc = ensure_utc(requested_at)
        requester_identity_keys = snapshot.requester_identity_keys_by_user_id.get(
            requester_key, set()
        )
        if not requester_identity_keys:
            # retain user-id path if username/display_name wasn't present in
            # request payload. It has to be the Seerr-native id, not the
            # qualified key: providers record the id Seerr itself issued, and a
            # key that can never match would turn "unknown" into "not watched".
            requester_identity_keys = _bare_requester_identity_keys(requester_key)
        watched_at = _requester_movie_watched_at(
            requester_key=requester_key,
            requester_identity_keys=requester_identity_keys,
            watch_by_service_and_user=watches_for_key,
            mappings=mappings,
            alias_index=alias_index,
        )
        if watched_at is None:
            continue
        watched_ever = True
        if watched_at > requested_at_utc:
            # Nothing found later can improve either answer.
            return True, True
    return watched_ever, False


def _compute_requester_tv_watch_targets_for_key(
    *,
    media_key: tuple[MediaType, int],
    snapshot: SeerrRequestSnapshot,
    watch_by_service_and_user: Mapping[
        Service, Mapping[str, Mapping[tuple[int, int], datetime]]
    ],
    mappings: list[dict[str, Any]],
    expected_episodes: set[tuple[int, int]],
    alias_index: AliasIndex | None = None,
) -> tuple[RequesterWatchTargets, RequesterWatchTargets]:
    """Compute requester-specific episode and completion state for one series.

    Returns two target maps: watched-ever, which asks only whether one requester
    watched every required episode, and watched-after-request, which also
    requires each play to postdate that requester's earliest request for the
    season. They are computed together because the costly half -- expanding
    identities into provider watch keys -- is shared.
    """
    tmdb_id = media_key[1]
    expected_by_season: dict[int, set[tuple[int, int]]] = {}
    for coordinate in expected_episodes:
        expected_by_season.setdefault(coordinate[0], set()).add(coordinate)

    def _blank() -> RequesterWatchTargets:
        blank: RequesterWatchTargets = {
            (TARGET_EPISODE, tmdb_id, season_number, episode_number): False
            for season_number, episode_number in expected_episodes
        }
        for season_number in expected_by_season:
            blank[(TARGET_SEASON, tmdb_id, season_number, None)] = False
        blank[(TARGET_SERIES, tmdb_id, None, None)] = False
        return blank

    def _apply(
        result: RequesterWatchTargets,
        watched: set[tuple[int, int]],
        requested_seasons: Mapping[int, datetime] | None,
    ) -> None:
        """Roll one requester's watched episodes up to season and series targets.

        A ``requested_seasons`` of None means "do not require a request record
        for the season", which is what separates membership from the gated
        answer.
        """
        for season_number, episode_number in watched & expected_episodes:
            result[(TARGET_EPISODE, tmdb_id, season_number, episode_number)] = True
        for season_number, season_episodes in expected_by_season.items():
            if requested_seasons is not None and season_number not in requested_seasons:
                continue
            if season_episodes and season_episodes.issubset(watched):
                result[(TARGET_SEASON, tmdb_id, season_number, None)] = True
        regular_episodes = {
            coordinate
            for coordinate in expected_episodes
            if coordinate[0] > 0
            and (requested_seasons is None or coordinate[0] in requested_seasons)
        }
        if regular_episodes and regular_episodes.issubset(watched):
            result[(TARGET_SERIES, tmdb_id, None, None)] = True

    ever = _blank()
    after = _blank()

    requester_times = snapshot.first_request_at_by_key_user.get(media_key, {})
    for requester_key, series_requested_at in requester_times.items():
        requested_seasons = _requested_seasons_for_requester(
            snapshot=snapshot,
            tmdb_id=tmdb_id,
            requester_key=requester_key,
            series_requested_at=series_requested_at,
            season_numbers=expected_by_season,
        )
        requester_identity_keys = snapshot.requester_identity_keys_by_user_id.get(
            requester_key, set()
        ) or _bare_requester_identity_keys(requester_key)
        watched_at_by_coordinate = _requester_watched_at_by_coordinate(
            requester_key=requester_key,
            requester_identity_keys=requester_identity_keys,
            watch_by_service_and_user=watch_by_service_and_user,
            mappings=mappings,
            alias_index=alias_index,
        )

        watched_after: set[tuple[int, int]] = set()
        for coordinate, watched_at in watched_at_by_coordinate.items():
            requested_at = requested_seasons.get(coordinate[0])
            if requested_at is not None and watched_at > ensure_utc(requested_at):
                watched_after.add(coordinate)

        _apply(ever, set(watched_at_by_coordinate), None)
        _apply(after, watched_after, requested_seasons)

    return ever, after


async def _unobservable_requester_watch_keys(
    db: AsyncSession,
    *,
    movie_tmdb_ids: set[int],
    series_tmdb_ids: set[int],
    durable_completion_services: set[Service],
) -> set[tuple[MediaType, int]]:
    """Return media whose requester watch state cannot honestly be answered.

    "Nobody watched this" and "we could not read the server that would know"
    used to be the same False, and an ``is false`` rule deletes on both. An item
    stops being answerable when a media server known to hold it cannot report
    completion, from either its own watch snapshot or retained durable history.
    """
    (
        configured,
        observable,
    ) = await media_watch_snapshot_cache.load_observable_watch_services(db)
    trusted = observable | durable_completion_services
    if not trusted:
        # Nothing anywhere can report completion, so no answer is honest.
        return {(MediaType.MOVIE, tmdb_id) for tmdb_id in movie_tmdb_ids} | {
            (MediaType.SERIES, tmdb_id) for tmdb_id in series_tmdb_ids
        }

    unobservable_services = configured - trusted
    if not unobservable_services:
        return set()

    services_by_key: dict[tuple[MediaType, int], set[Service]] = {}
    if movie_tmdb_ids:
        rows = (
            await db.execute(
                select(Movie.tmdb_id, MovieVersion.service)
                .join(MovieVersion, MovieVersion.movie_id == Movie.id)
                .where(Movie.tmdb_id.in_(movie_tmdb_ids))
            )
        ).all()
        for tmdb_id, service in rows:
            if tmdb_id is not None:
                services_by_key.setdefault((MediaType.MOVIE, int(tmdb_id)), set()).add(
                    service
                )
    if series_tmdb_ids:
        rows = (
            await db.execute(
                select(Series.tmdb_id, SeriesServiceRef.service)
                .join(SeriesServiceRef, SeriesServiceRef.series_id == Series.id)
                .where(Series.tmdb_id.in_(series_tmdb_ids))
            )
        ).all()
        for tmdb_id, service in rows:
            if tmdb_id is not None:
                services_by_key.setdefault((MediaType.SERIES, int(tmdb_id)), set()).add(
                    service
                )

    unobservable: set[tuple[MediaType, int]] = set()
    for media_type, tmdb_ids in (
        (MediaType.MOVIE, movie_tmdb_ids),
        (MediaType.SERIES, series_tmdb_ids),
    ):
        for tmdb_id in tmdb_ids:
            key = (media_type, int(tmdb_id))
            holding = services_by_key.get(key)
            # An item with no recorded server still has the trusted sources
            # above to answer for it; only a server we know holds it and cannot
            # read makes the answer untrustworthy.
            if holding and holding & unobservable_services:
                unobservable.add(key)
    if unobservable:
        LOG.debug(
            f"Requester watch state is unknown for {len(unobservable)} item(s); "
            f"unobservable services: "
            f"{sorted(service.value for service in unobservable_services) or 'none'}"
        )
    return unobservable


def _episode_label(season_number: int, episode_number: int) -> str:
    return f"S{season_number:02d}E{episode_number:02d}"


async def explain_requester_watch(
    db: AsyncSession,
    *,
    media_type: MediaType,
    tmdb_id: int,
    target_scope: str | None = None,
    season_number: int | None = None,
    episode_number: int | None = None,
) -> RequesterWatchExplainResponse:
    """Explain how `Seerr requester has watched` resolves for one item.

    Every failure in this area renders as a bare true/false/unknown, which makes
    reports unanswerable without a screenshot exchange. This reports the whole
    chain -- who requested it, which names were tried, what completion evidence
    exists, and which server could not be read -- so a mismatch is visible.

    The verdict comes from the same helpers the scan uses, so it cannot disagree
    with what a rule would actually do.
    """
    is_series = media_type is MediaType.SERIES
    scope = target_scope or (TARGET_SERIES if is_series else TARGET_MOVIE_VERSION)
    media_key = (media_type, int(tmdb_id))

    title: str | None = None
    if is_series:
        title = await db.scalar(select(Series.title).where(Series.tmdb_id == tmdb_id))
    else:
        title = await db.scalar(select(Movie.title).where(Movie.tmdb_id == tmdb_id))

    if not service_manager.has_seerr:
        return RequesterWatchExplainResponse(
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=title,
            target_scope=scope,
            season_number=season_number,
            episode_number=episode_number,
            result=None,
            reason="Seerr is not configured, so requester conditions never match.",
        )

    snapshot, snapshot_error = await seerr_snapshot_cache.get_request_snapshot(
        require_fresh=False,
        allow_stale_on_failure=True,
    )
    if snapshot is None:
        return RequesterWatchExplainResponse(
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=title,
            target_scope=scope,
            season_number=season_number,
            episode_number=episode_number,
            result=None,
            reason=(
                "Seerr request data could not be loaded: "
                f"{snapshot_error or 'unknown error'}"
            ),
        )

    settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
    raw_mappings = (
        settings_row.requester_watch_user_mappings if settings_row is not None else []
    )
    mappings = [m for m in raw_mappings if isinstance(m, dict)]
    ignore_request_date = bool(
        settings_row.requester_watch_ignore_request_date
        if settings_row is not None
        else False
    )
    alias_index = await load_watch_user_alias_index(db)
    active_tracearr_sources = await load_active_tracearr_sources(db)

    # Native per-user watch state.
    watch_by_service_and_user: dict[
        tuple[MediaType, int], dict[Service, dict[str, datetime]]
    ] = {}
    episode_watches: dict[Service, dict[str, dict[tuple[int, int], datetime]]] = {}
    if is_series:
        rows = (
            await db.execute(
                select(
                    MediaWatchUserEpisode.source_service,
                    MediaWatchUserEpisode.watch_user_key_normalized,
                    MediaWatchUserEpisode.season_number,
                    MediaWatchUserEpisode.episode_number,
                    MediaWatchUserEpisode.last_watched_at,
                ).where(MediaWatchUserEpisode.series_tmdb_id == tmdb_id)
            )
        ).all()
        for source_service, user_key, season_no, episode_no, watched_at in rows:
            key = _normalize_watch_key(user_key)
            if key is None or watched_at is None:
                continue
            episode_watches.setdefault(source_service, {}).setdefault(key, {})[
                (int(season_no), int(episode_no))
            ] = ensure_utc(watched_at)
    else:
        rows = (
            await db.execute(
                select(
                    MediaWatchUser.source_service,
                    MediaWatchUser.watch_user_key_normalized,
                    MediaWatchUser.last_watched_at,
                ).where(
                    MediaWatchUser.media_type == media_type,
                    MediaWatchUser.tmdb_id == tmdb_id,
                )
            )
        ).all()
        for source_service, user_key, watched_at in rows:
            key = _normalize_watch_key(user_key)
            if key is None or watched_at is None:
                continue
            by_user = watch_by_service_and_user.setdefault(media_key, {}).setdefault(
                source_service, {}
            )
            existing = by_user.get(key)
            watched_at_utc = ensure_utc(watched_at)
            if existing is None or watched_at_utc > existing:
                by_user[key] = watched_at_utc

    # Durable completion evidence.
    durable_completion_services: set[Service] = set()
    durable_rows = (
        await db.execute(
            select(
                PlaybackHistoryEvent.source_service,
                PlaybackHistoryEvent.observed_service,
                PlaybackHistoryEvent.provider_media_type,
                PlaybackHistoryEvent.season_number,
                PlaybackHistoryEvent.episode_number,
                PlaybackHistoryEvent.source_username,
                PlaybackHistoryEvent.source_user_id,
                PlaybackHistoryEvent.played_at,
            ).where(
                PlaybackHistoryEvent.completed.is_(True),
                PlaybackHistoryEvent.tmdb_id == tmdb_id,
                PlaybackHistoryEvent.provider_media_type.in_(("movie", "episode")),
                completion_evidence_event_clause(active_tracearr_sources),
            )
        )
    ).all()
    for (
        source_service,
        observed_service,
        provider_media_type,
        season_no,
        episode_no,
        source_username,
        source_user_id,
        played_at,
    ) in durable_rows:
        key = _normalize_watch_key(source_username or source_user_id)
        if key is None or played_at is None:
            continue
        watch_service = observed_service or (
            Service.PLEX if source_service is Service.TAUTULLI else source_service
        )
        durable_completion_services.add(watch_service)
        watched_at_utc = ensure_utc(played_at)
        if provider_media_type == "movie" and not is_series:
            by_user = watch_by_service_and_user.setdefault(media_key, {}).setdefault(
                watch_service, {}
            )
            existing = by_user.get(key)
            if existing is None or watched_at_utc > existing:
                by_user[key] = watched_at_utc
        elif is_series and season_no is not None and episode_no is not None:
            coordinates = episode_watches.setdefault(watch_service, {}).setdefault(
                key, {}
            )
            coordinate = (int(season_no), int(episode_no))
            existing = coordinates.get(coordinate)
            if existing is None or watched_at_utc > existing:
                coordinates[coordinate] = watched_at_utc

    expected_episodes: set[tuple[int, int]] = set()
    if is_series:
        rows = (
            await db.execute(
                select(Season.season_number, Episode.episode_number)
                .join(Season, Episode.season_id == Season.id)
                .join(Series, Season.series_id == Series.id)
                .where(Series.tmdb_id == tmdb_id)
            )
        ).all()
        expected_episodes = {
            (int(season_no), int(episode_no)) for season_no, episode_no in rows
        }

    # The verdict needs the whole series (a series target rolls every season
    # up), but "required" as reported to a person means the episodes this
    # particular target depends on -- a season target listing another season's
    # episodes reads as a bug.
    if not is_series:
        target_episodes: set[tuple[int, int]] = set()
    elif scope == TARGET_EPISODE and season_number is not None:
        target_episodes = {
            coordinate
            for coordinate in expected_episodes
            if coordinate == (season_number, episode_number)
        }
    elif scope == TARGET_SEASON and season_number is not None:
        target_episodes = {
            coordinate
            for coordinate in expected_episodes
            if coordinate[0] == season_number
        }
    else:
        # Season 0 never counts toward series completion.
        target_episodes = {
            coordinate for coordinate in expected_episodes if coordinate[0] > 0
        }

    unobservable_keys = await _unobservable_requester_watch_keys(
        db,
        movie_tmdb_ids=set() if is_series else {int(tmdb_id)},
        series_tmdb_ids={int(tmdb_id)} if is_series else set(),
        durable_completion_services=durable_completion_services,
    )

    holding_services: set[Service] = set()
    if is_series:
        holding_services = {
            service
            for (service,) in (
                await db.execute(
                    select(SeriesServiceRef.service)
                    .join(Series, SeriesServiceRef.series_id == Series.id)
                    .where(Series.tmdb_id == tmdb_id)
                )
            ).all()
        }
    else:
        holding_services = {
            service
            for (service,) in (
                await db.execute(
                    select(MovieVersion.service)
                    .join(Movie, MovieVersion.movie_id == Movie.id)
                    .where(Movie.tmdb_id == tmdb_id)
                )
            ).all()
        }
    (
        configured,
        observable,
    ) = await media_watch_snapshot_cache.load_observable_watch_services(db)
    unobservable_services = configured - (observable | durable_completion_services)

    # Per-requester detail, using the same key expansion the scan performs.
    requester_times = snapshot.first_request_at_by_key_user.get(media_key, {})
    evidence_services = set(episode_watches) | set(
        watch_by_service_and_user.get(media_key, {})
    )
    requesters: list[RequesterWatchRequesterDetail] = []
    keys_by_requester: dict[str, set[str]] = {}
    seerr_names = await _seerr_instance_names(
        db,
        {
            config_id
            for key in requester_times
            if (config_id := seerr_config_id_of(key)) is not None
        },
    )
    for requester_key, requested_at in sorted(requester_times.items()):
        identity_keys = snapshot.requester_identity_keys_by_user_id.get(
            requester_key, set()
        ) or _bare_requester_identity_keys(requester_key)
        candidate_keys: dict[str, list[str]] = {}
        all_keys: set[str] = set()
        for service in sorted(evidence_services or {Service.PLEX}, key=str):
            keys = _build_watch_keys_for_requester(
                requester_key=requester_key,
                requester_identity_keys=set(identity_keys),
                target_service=service,
                mappings=mappings,
                alias_index=alias_index,
            )
            candidate_keys[str(service.value)] = sorted(keys)
            all_keys |= keys
        keys_by_requester[requester_key] = all_keys
        user = snapshot.requester_users_by_id.get(requester_key)

        missing: list[str] = []
        too_early: list[str] = []
        movie_watched_at: datetime | None = None
        movie_watched_before_request = False
        if is_series and target_episodes:
            requested_seasons = _requested_seasons_for_requester(
                snapshot=snapshot,
                tmdb_id=int(tmdb_id),
                requester_key=requester_key,
                series_requested_at=requested_at,
                season_numbers={coordinate[0] for coordinate in expected_episodes},
            )
            watched_at_by_coordinate = _requester_watched_at_by_coordinate(
                requester_key=requester_key,
                requester_identity_keys=set(identity_keys),
                watch_by_service_and_user=episode_watches,
                mappings=mappings,
                alias_index=alias_index,
            )
            for coordinate in sorted(target_episodes):
                watched_at = watched_at_by_coordinate.get(coordinate)
                if watched_at is None:
                    missing.append(_episode_label(*coordinate))
                    continue
                season_requested_at = requested_seasons.get(coordinate[0])
                if season_requested_at is None or watched_at <= ensure_utc(
                    season_requested_at
                ):
                    too_early.append(_episode_label(*coordinate))
        elif not is_series:
            movie_watched_at = _requester_movie_watched_at(
                requester_key=requester_key,
                requester_identity_keys=set(identity_keys),
                watch_by_service_and_user=watch_by_service_and_user.get(media_key, {}),
                mappings=mappings,
                alias_index=alias_index,
            )
            movie_watched_before_request = (
                movie_watched_at is not None
                and movie_watched_at <= ensure_utc(requested_at)
            )

        requesters.append(
            RequesterWatchRequesterDetail(
                seerr_requester_key=requester_key,
                seerr_user_id=seerr_user_id_of(requester_key) or 0,
                service_config_id=seerr_config_id_of(requester_key),
                service_name=seerr_names.get(seerr_config_id_of(requester_key) or -1),
                display_name=(user.display_name or user.username) if user else None,
                identity_keys=sorted(identity_keys),
                requested_at=ensure_utc(requested_at),
                requested_seasons={
                    season_no: ensure_utc(by_user[requester_key])
                    for (series_tmdb_id, season_no), by_user in (
                        snapshot.first_request_at_by_series_season_user.items()
                    )
                    if series_tmdb_id == tmdb_id and requester_key in by_user
                },
                candidate_watch_keys=candidate_keys,
                missing_episodes=missing,
                episodes_watched_before_request=too_early,
                movie_watched_at=movie_watched_at,
                movie_watched_before_request=movie_watched_before_request,
            )
        )

    def matched_requesters(watch_key: str) -> list[str]:
        return sorted(
            requester_key
            for requester_key, keys in keys_by_requester.items()
            if watch_key in keys
        )

    evidence: list[RequesterWatchEvidence] = []
    for service, by_user in sorted(episode_watches.items(), key=lambda item: str(item)):
        for watch_key, coordinates in sorted(by_user.items()):
            evidence.append(
                RequesterWatchEvidence(
                    source_service=service,
                    watch_user_key=watch_key,
                    matched_requester_ids=matched_requesters(watch_key),
                    watched_at=max(coordinates.values(), default=None),
                    episodes=sorted(
                        _episode_label(*coordinate) for coordinate in coordinates
                    ),
                )
            )
    for service, by_user in sorted(
        watch_by_service_and_user.get(media_key, {}).items(), key=lambda item: str(item)
    ):
        for watch_key, watched_at in sorted(by_user.items()):
            evidence.append(
                RequesterWatchEvidence(
                    source_service=service,
                    watch_user_key=watch_key,
                    matched_requester_ids=matched_requesters(watch_key),
                    watched_at=watched_at,
                )
            )

    # Both verdicts, from the same helpers a scan uses, so an explanation can
    # never disagree with what a rule would actually do.
    result: bool | None
    result_after_request: bool | None
    if media_key in unobservable_keys:
        result = None
        result_after_request = None
        reason = (
            "Unknown: no media server holding this item can report completion "
            f"({', '.join(sorted(s.value for s in unobservable_services)) or 'none'} "
            "unreadable)."
        )
    elif is_series:
        target_key = (scope, tmdb_id, season_number, episode_number)
        ever_targets, after_targets = _compute_requester_tv_watch_targets_for_key(
            media_key=media_key,
            snapshot=snapshot,
            watch_by_service_and_user=episode_watches,
            mappings=mappings,
            expected_episodes=expected_episodes,
            alias_index=alias_index,
        )
        result = ever_targets.get(target_key)
        result_after_request = after_targets.get(target_key)
        if not requester_times:
            reason = "No active Seerr request records a requester for this item."
        elif result is None:
            reason = (
                "Unknown: this target has no locally known episodes to judge "
                "completion against."
            )
        elif result and ignore_request_date:
            reason = (
                "A requester watched every required episode. Request dates are "
                "ignored in User Signals, so plays from before the request "
                "still count."
            )
        elif result and result_after_request:
            reason = "A requester watched every required episode after requesting it."
        elif result:
            reason = (
                "A requester watched every required episode, but not all of it "
                "after their earliest request for the season."
            )
        else:
            reason = (
                "No single requester has a completed watch for every required episode."
            )
    else:
        if not requester_times:
            result = False
            result_after_request = False
            reason = "No active Seerr request records a requester for this item."
        else:
            result, result_after_request = _compute_requester_has_watched_for_key(
                media_key=media_key,
                snapshot=snapshot,
                watch_by_service_and_user=watch_by_service_and_user,
                mappings=mappings,
                alias_index=alias_index,
            )
            if result and ignore_request_date:
                reason = (
                    "A requester has a completed watch. Request dates are "
                    "ignored in User Signals, so a play from before the request "
                    "still counts."
                )
            elif result and result_after_request:
                reason = "A requester has a completed watch after requesting it."
            elif result:
                reason = (
                    "A requester has a completed watch, but only from before "
                    "their earliest request."
                )
            else:
                reason = "No requester has a completed watch for this item."

    if ignore_request_date and result is not None:
        result_after_request = result

    return RequesterWatchExplainResponse(
        media_type=media_type,
        tmdb_id=tmdb_id,
        title=title,
        target_scope=scope,
        season_number=season_number,
        episode_number=episode_number,
        result=result,
        result_after_request=result_after_request,
        request_date_gate_ignored=ignore_request_date,
        reason=reason,
        holding_services=sorted(holding_services, key=str),
        unobservable_services=sorted(unobservable_services, key=str),
        requesters=requesters,
        expected_episodes=sorted(
            _episode_label(*coordinate) for coordinate in target_episodes
        ),
        evidence=evidence,
    )


async def _activate_seerr_request_resolver_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    require_fresh: bool,
    allow_stale_on_failure: bool,
    metadata: RulePreviewMatchMetadata | None = None,
) -> tuple[bool, str | None]:
    """Activate scan local Seerr request state for rules that reference Seerr fields."""
    if not _rules_use_seerr_fields(rules):
        return True, None

    if not service_manager.has_seerr:
        LOG.warning(
            "Rule uses Seerr fields but no Seerr instance is configured; "
            "Seerr rule conditions will not match"
        )
        SeerrRequestResolver({}, requester_has_watched_by_key={}).activate()
        return False, "Seerr service is not configured"

    if any(
        collect_rule_conditions(rule.definition, field=field)
        for rule in rules
        for field in (
            "seerr.requester_has_watched",
            "seerr.requester_watched_after_request",
        )
    ):
        # Requester watch state is read straight out of the persisted watch
        # tables, so without this it silently reflects whenever Sync Media last
        # ran. Match the playback path: refresh if stale for previews, require
        # current data for scans.
        await db.commit()
        watch_ok, watch_error = await media_watch_snapshot_cache.ensure_fresh_snapshot(
            force=require_fresh,
            allow_stale_on_failure=allow_stale_on_failure,
        )
        if not watch_ok and watch_error:
            LOG.warning(
                "Watch snapshot refresh failed; requester watch conditions may "
                f"be evaluated against stale data: {watch_error}"
            )
        elif watch_error:
            LOG.debug(f"Using stale watch snapshot for requester rules: {watch_error}")

    movie_targets = any(normalize_rule_target(r) == TARGET_MOVIE_VERSION for r in rules)
    series_targets = any(
        normalize_rule_target(r) in {TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE}
        for r in rules
    )

    movie_tmdb_ids: set[int] = set()
    series_tmdb_ids: set[int] = set()

    if movie_targets:
        rows = (
            await db.execute(select(Movie.tmdb_id).where(Movie.removed_at.is_(None)))
        ).all()
        movie_tmdb_ids = {tmdb_id for (tmdb_id,) in rows if tmdb_id is not None}

    if series_targets:
        rows = (
            await db.execute(select(Series.tmdb_id).where(Series.removed_at.is_(None)))
        ).all()
        series_tmdb_ids = {tmdb_id for (tmdb_id,) in rows if tmdb_id is not None}

    # Every configured instance has to answer. Evaluating on the ones that did
    # would report "nobody requested this" for titles a silent Seerr still holds
    # active requests for, and for a cleanup rule that reads as a delete.
    snapshot_state = await seerr_snapshot_cache.get_request_snapshot_state(
        require_fresh=require_fresh,
        allow_stale_on_failure=allow_stale_on_failure,
    )
    snapshot = snapshot_state.merged
    names = await _seerr_instance_names(
        db,
        snapshot_state.unavailable_config_ids | set(snapshot_state.errors_by_config_id),
    )
    snapshot_error = _seerr_error_summary(snapshot_state.errors_by_config_id, names)
    if metadata is not None:
        metadata.seerr_unavailable_instances = sorted(
            names[config_id]
            for config_id in snapshot_state.unavailable_config_ids
            if config_id in names
        )
    if snapshot is None:
        SeerrRequestResolver({}, requester_has_watched_by_key={}).activate()
        return False, snapshot_error or "Failed to load Seerr request snapshot"

    requester_ids_by_key: dict[tuple[MediaType, int], set[str]] = {
        (MediaType.MOVIE, tmdb_id): set() for tmdb_id in movie_tmdb_ids
    }
    requester_ids_by_key.update(
        {(MediaType.SERIES, tmdb_id): set() for tmdb_id in series_tmdb_ids}
    )
    for key, user_ids in snapshot.requester_ids_by_key.items():
        media_type, tmdb_id = key
        if media_type is MediaType.MOVIE and tmdb_id not in movie_tmdb_ids:
            continue
        if media_type is MediaType.SERIES and tmdb_id not in series_tmdb_ids:
            continue
        if key not in requester_ids_by_key:
            continue
        requester_ids_by_key[key].update(user_ids)

    latest_active_request_at_by_key = {
        key: requested_at
        for key, requested_at in snapshot.latest_active_request_at_by_key.items()
        if key in requester_ids_by_key
    }

    relevant_keys = set(requester_ids_by_key.keys())
    watch_rows = (
        await db.execute(
            select(
                MediaWatchUser.media_type,
                MediaWatchUser.tmdb_id,
                MediaWatchUser.source_service,
                MediaWatchUser.watch_user_key_normalized,
                MediaWatchUser.last_watched_at,
            ).where(
                or_(
                    and_(
                        MediaWatchUser.media_type == MediaType.MOVIE,
                        MediaWatchUser.tmdb_id.in_(movie_tmdb_ids),
                    ),
                    and_(
                        MediaWatchUser.media_type == MediaType.SERIES,
                        MediaWatchUser.tmdb_id.in_(series_tmdb_ids),
                    ),
                )
            )
        )
    ).all()
    watch_by_service_and_user: dict[
        tuple[MediaType, int], dict[Service, dict[str, datetime]]
    ] = {}
    for media_type, tmdb_id, source_service, user_key, last_watched_at in watch_rows:
        key = (media_type, int(tmdb_id))
        if key not in relevant_keys:
            continue
        normalized_key = _normalize_watch_key(user_key)
        if not normalized_key or last_watched_at is None:
            continue
        last_watched_at_utc = ensure_utc(last_watched_at)
        by_service = watch_by_service_and_user.setdefault(key, {})
        by_user = by_service.setdefault(source_service, {})
        existing = by_user.get(normalized_key)
        if existing is None or last_watched_at_utc > existing:
            by_user[normalized_key] = last_watched_at_utc

    settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
    raw_mappings = (
        settings_row.requester_watch_user_mappings if settings_row is not None else []
    )
    mappings = [m for m in raw_mappings if isinstance(m, dict)]
    ignore_request_date = bool(
        settings_row.requester_watch_ignore_request_date
        if settings_row is not None
        else False
    )
    alias_index = await load_watch_user_alias_index(db)

    active_tracearr_sources = await load_active_tracearr_sources(db)
    durable_rows = (
        await db.execute(
            select(
                PlaybackHistoryEvent.source_service,
                PlaybackHistoryEvent.observed_service,
                PlaybackHistoryEvent.provider_media_type,
                PlaybackHistoryEvent.tmdb_id,
                PlaybackHistoryEvent.season_number,
                PlaybackHistoryEvent.episode_number,
                PlaybackHistoryEvent.source_username,
                PlaybackHistoryEvent.source_user_id,
                PlaybackHistoryEvent.played_at,
            ).where(
                PlaybackHistoryEvent.completed.is_(True),
                PlaybackHistoryEvent.tmdb_id.is_not(None),
                PlaybackHistoryEvent.provider_media_type.in_(("movie", "episode")),
                completion_evidence_event_clause(active_tracearr_sources),
            )
        )
    ).all()
    durable_episode_watches: dict[
        int, dict[Service, dict[str, dict[tuple[int, int], datetime]]]
    ] = {}
    durable_event_count = 0
    # Media servers whose completion state reached us through durable history.
    durable_completion_services: set[Service] = set()
    for (
        source_service,
        observed_service,
        provider_media_type,
        tmdb_id,
        season_number,
        episode_number,
        source_username,
        source_user_id,
        played_at,
    ) in durable_rows:
        watch_key = _normalize_watch_key(source_username or source_user_id)
        if not watch_key or played_at is None or tmdb_id is None:
            continue
        watch_service = observed_service or (
            Service.PLEX if source_service is Service.TAUTULLI else source_service
        )
        watched_at = ensure_utc(played_at)
        durable_event_count += 1
        durable_completion_services.add(watch_service)
        if provider_media_type == "movie":
            media_key = (MediaType.MOVIE, int(tmdb_id))
            if media_key not in relevant_keys:
                continue
            by_user = watch_by_service_and_user.setdefault(media_key, {}).setdefault(
                watch_service, {}
            )
            existing = by_user.get(watch_key)
            if existing is None or watched_at > existing:
                by_user[watch_key] = watched_at
            continue
        if season_number is None or episode_number is None:
            continue
        coordinate = (int(season_number), int(episode_number))
        by_coordinate = (
            durable_episode_watches.setdefault(int(tmdb_id), {})
            .setdefault(watch_service, {})
            .setdefault(watch_key, {})
        )
        existing = by_coordinate.get(coordinate)
        if existing is None or watched_at > existing:
            by_coordinate[coordinate] = watched_at

    unobservable_keys = await _unobservable_requester_watch_keys(
        db,
        movie_tmdb_ids=movie_tmdb_ids,
        series_tmdb_ids=series_tmdb_ids,
        durable_completion_services=durable_completion_services,
    )
    if metadata is not None:
        metadata.requester_watch_unavailable_count = len(unobservable_keys)

    requester_has_watched_by_key: dict[tuple[MediaType, int], bool] = {}
    requester_watched_after_request_by_key: dict[tuple[MediaType, int], bool] = {}
    for key in relevant_keys:
        if key[0] is not MediaType.MOVIE:
            continue
        if key in unobservable_keys:
            # Leaving the key out makes the field unknown. Reporting False here
            # would let an "is false" cleanup rule delete media purely because
            # its media server could not be read.
            continue
        if not requester_ids_by_key.get(key):
            # Nobody requested it, so there is no requester to have watched it.
            # Unknown keeps an "is false" rule off titles Seerr never saw.
            continue
        watched_ever, watched_after = _compute_requester_has_watched_for_key(
            media_key=key,
            snapshot=snapshot,
            watch_by_service_and_user=watch_by_service_and_user,
            mappings=mappings,
            alias_index=alias_index,
        )
        requester_has_watched_by_key[key] = watched_ever
        requester_watched_after_request_by_key[key] = watched_after

    # Deliberately the locally present episodes, not Sonarr's full inventory
    # (which `season.fully_watched` uses). A requester can only watch what
    # exists, and widening this to unaired or missing episodes would make
    # "requester has watched" false for seasons they did finish -- which an
    # `is false` cleanup rule turns into a deletion.
    expected_episode_rows = (
        await db.execute(
            select(
                Series.tmdb_id,
                Season.season_number,
                Episode.episode_number,
            )
            .join(Season, Episode.season_id == Season.id)
            .join(Series, Season.series_id == Series.id)
            .where(Series.tmdb_id.in_(series_tmdb_ids))
        )
    ).all()
    expected_by_series: dict[int, set[tuple[int, int]]] = {}
    for tmdb_id, season_number, episode_number in expected_episode_rows:
        if tmdb_id is not None:
            expected_by_series.setdefault(int(tmdb_id), set()).add(
                (int(season_number), int(episode_number))
            )

    requester_ids_by_target: dict[tuple[str, int, int | None], set[str]] = {}
    latest_active_request_at_by_target: dict[tuple[str, int, int | None], datetime] = {}
    for tmdb_id in series_tmdb_ids:
        season_numbers = {
            season_number
            for season_number, _episode_number in expected_by_series.get(tmdb_id, set())
        }
        has_season_request_data = any(
            series_tmdb_id == tmdb_id
            for series_tmdb_id, _season_number in (
                snapshot.requester_ids_by_series_season
            )
        )
        for season_number in season_numbers:
            season_key = (tmdb_id, season_number)
            user_ids = (
                snapshot.requester_ids_by_series_season.get(season_key, set())
                if has_season_request_data
                else requester_ids_by_key.get((MediaType.SERIES, tmdb_id), set())
            )
            for target_scope in (TARGET_SEASON, TARGET_EPISODE):
                target_key = (target_scope, tmdb_id, season_number)
                requester_ids_by_target[target_key] = set(user_ids)
                active_at = snapshot.latest_active_request_at_by_series_season.get(
                    season_key
                )
                if active_at is None and not has_season_request_data:
                    active_at = latest_active_request_at_by_key.get(
                        (MediaType.SERIES, tmdb_id)
                    )
                if active_at is not None:
                    latest_active_request_at_by_target[target_key] = active_at

    episode_watch_rows = (
        await db.execute(
            select(
                MediaWatchUserEpisode.series_tmdb_id,
                MediaWatchUserEpisode.source_service,
                MediaWatchUserEpisode.watch_user_key_normalized,
                MediaWatchUserEpisode.season_number,
                MediaWatchUserEpisode.episode_number,
                MediaWatchUserEpisode.last_watched_at,
            ).where(MediaWatchUserEpisode.series_tmdb_id.in_(series_tmdb_ids))
        )
    ).all()
    episode_watches: dict[
        int, dict[Service, dict[str, dict[tuple[int, int], datetime]]]
    ] = {}
    for (
        tmdb_id,
        source_service,
        user_key,
        season_number,
        episode_number,
        watched_at,
    ) in episode_watch_rows:
        normalized_user_key = _normalize_watch_key(user_key)
        if watched_at is None or normalized_user_key is None:
            continue
        coordinate = (int(season_number), int(episode_number))
        by_coordinate = (
            episode_watches.setdefault(int(tmdb_id), {})
            .setdefault(source_service, {})
            .setdefault(normalized_user_key, {})
        )
        watched_at_utc = ensure_utc(watched_at)
        existing = by_coordinate.get(coordinate)
        if existing is None or watched_at_utc > existing:
            by_coordinate[coordinate] = watched_at_utc

    for tmdb_id, durable_by_service in durable_episode_watches.items():
        for source_service, durable_by_user in durable_by_service.items():
            for user_key, by_coordinate in durable_by_user.items():
                target_coordinates = (
                    episode_watches.setdefault(tmdb_id, {})
                    .setdefault(source_service, {})
                    .setdefault(user_key, {})
                )
                for coordinate, watched_at in by_coordinate.items():
                    existing = target_coordinates.get(coordinate)
                    if existing is None or watched_at > existing:
                        target_coordinates[coordinate] = watched_at

    requester_has_watched_by_target: RequesterWatchTargets = {}
    requester_watched_after_request_by_target: RequesterWatchTargets = {}
    for tmdb_id in series_tmdb_ids:
        if (MediaType.SERIES, tmdb_id) in unobservable_keys:
            continue
        if not requester_ids_by_key.get((MediaType.SERIES, tmdb_id)):
            continue
        watched_ever_targets, watched_after_targets = (
            _compute_requester_tv_watch_targets_for_key(
                media_key=(MediaType.SERIES, tmdb_id),
                snapshot=snapshot,
                watch_by_service_and_user=episode_watches.get(tmdb_id, {}),
                mappings=mappings,
                expected_episodes=expected_by_series.get(tmdb_id, set()),
                alias_index=alias_index,
            )
        )
        requester_has_watched_by_target.update(watched_ever_targets)
        requester_watched_after_request_by_target.update(watched_after_targets)

    SeerrRequestResolver(
        requester_ids_by_key,
        requester_has_watched_by_key=requester_has_watched_by_key,
        requester_has_watched_by_target=requester_has_watched_by_target,
        requester_watched_after_request_by_key=requester_watched_after_request_by_key,
        requester_watched_after_request_by_target=(
            requester_watched_after_request_by_target
        ),
        latest_active_request_at_by_key=latest_active_request_at_by_key,
        requester_ids_by_target=requester_ids_by_target,
        latest_active_request_at_by_target=latest_active_request_at_by_target,
        ignore_request_date=ignore_request_date,
    ).activate()
    LOG.debug(
        f"Activated Seerr request resolver for {len(movie_tmdb_ids)} movie keys and "
        f"{len(series_tmdb_ids)} series keys"
    )
    LOG.debug(
        "Requester-watch resolver merged "
        f"{durable_event_count} completed durable playback event(s)"
    )
    if snapshot_error:
        LOG.debug(
            "Activated Seerr request resolver from stale snapshot due to refresh error: "
            f"{snapshot_error}"
        )
    return True, snapshot_error


# One person as one media server knows them: every name that account answers to.
WatchPerson = frozenset[str]


def _watch_person(
    alias_index: AliasIndex, service: Service, watch_key: str
) -> WatchPerson:
    """Group one recorded watch key with the other names that account uses.

    Only within a single observed service. A Plex server, the Tautulli beside it
    and a Plex-bound Tracearr all describe the same accounts, so their names have
    to merge or a play recorded under a Plex title would never satisfy a rule
    naming the Tautulli username. Across servers it stays split, for the same
    reason provider ids never bridge providers: two accounts sharing a name on
    two different servers are not evidence of one person.
    """
    aliases = alias_index.get(service, {}).get(watch_key)
    return frozenset(aliases) if aliases else frozenset({watch_key})


def _completed_watchers(
    watched_by_person: Mapping[WatchPerson, set[tuple[int, int]]],
    expected: set[tuple[int, int]],
) -> set[str]:
    """Names of everyone whose own plays cover every expected episode."""
    if not expected:
        return set()
    return {
        name
        for person, watched in watched_by_person.items()
        if expected <= watched
        for name in person
    }


def _partial_watchers(
    watched_by_person: Mapping[WatchPerson, set[tuple[int, int]]],
    expected: set[tuple[int, int]],
) -> set[str]:
    """Names of everyone who finished some, but not all, expected episodes.

    Never starting a season is not partial: it says nothing about whether that
    person is still working through the show.
    """
    return {
        name
        for person, watched in watched_by_person.items()
        if 0 < len(expected & watched) < len(expected)
        for name in person
    }


async def _activate_watch_user_aliases_for_rules(
    db: AsyncSession, rules: list[ReclaimRule]
) -> None:
    """Let playback username conditions match every name a person is stored under.

    Loaded once per evaluation run; the per-item comparison only reads it.
    """
    if not _rules_use_any_field(
        rules, PLAYBACK_USERNAME_FIELDS | USER_SCOPED_PLAYBACK_FIELDS
    ):
        WatchUserAliasResolver({}).activate()
        return
    alias_index = await load_watch_user_alias_index(db)
    WatchUserAliasResolver(aliases_by_name(alias_index)).activate()


async def _activate_watch_completion_for_rules(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    require_fresh: bool,
    allow_stale_on_failure: bool,
    metadata: RulePreviewMatchMetadata | None = None,
) -> None:
    """Activate per-user completion state for rules using `Fully watched by users`.

    Answers "which people individually finished this", which no existing field
    does: `season.fully_watched` reads the media server's own aggregate, which
    unions every viewer together, and `playback.usernames` only asks who pressed
    play. Completion is measured against Sonarr's episode inventory, the same
    denominator `season.fully_watched` and `series.fully_watched` use, so a
    season still carrying unaired episode numbers cannot read as finished just
    because somebody caught up with what has downloaded so far.

    The same per-person episode sets also answer `Partial viewers in this or
    earlier seasons`, so a season can be reclaimed once someone finished it
    without pulling it from a viewer still working towards it.
    """
    if not _rules_use_any_field(
        rules, WATCH_COMPLETION_RULE_FIELDS | SEASON_PARTIAL_VIEWER_FIELDS
    ):
        WatchCompletionResolver({}).activate()
        return

    # Completion is read straight out of the persisted watch tables, so without
    # this it silently reflects whenever Sync Media last ran. Match the playback
    # path: refresh if stale for previews, require current data for scans.
    await db.commit()
    watch_ok, watch_error = await media_watch_snapshot_cache.ensure_fresh_snapshot(
        force=require_fresh,
        allow_stale_on_failure=allow_stale_on_failure,
    )
    if not watch_ok and watch_error:
        LOG.warning(
            "Watch snapshot refresh failed; completion conditions may be "
            f"evaluated against stale data: {watch_error}"
        )
    elif watch_error:
        LOG.debug(f"Using stale watch snapshot for completion rules: {watch_error}")

    movie_targets = any(normalize_rule_target(r) == TARGET_MOVIE_VERSION for r in rules)
    series_targets = any(
        normalize_rule_target(r) in {TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE}
        for r in rules
    )

    movie_tmdb_ids: set[int] = set()
    series_tmdb_ids: set[int] = set()
    if movie_targets:
        rows = (
            await db.execute(select(Movie.tmdb_id).where(Movie.removed_at.is_(None)))
        ).all()
        movie_tmdb_ids = {tmdb_id for (tmdb_id,) in rows if tmdb_id is not None}
    if series_targets:
        rows = (
            await db.execute(select(Series.tmdb_id).where(Series.removed_at.is_(None)))
        ).all()
        series_tmdb_ids = {tmdb_id for (tmdb_id,) in rows if tmdb_id is not None}

    # tmdb id -> service -> watch keys that completed the movie
    movie_watchers: dict[int, dict[Service, set[str]]] = {}
    if movie_tmdb_ids:
        movie_rows = (
            await db.execute(
                select(
                    MediaWatchUser.tmdb_id,
                    MediaWatchUser.source_service,
                    MediaWatchUser.watch_user_key_normalized,
                ).where(
                    MediaWatchUser.media_type == MediaType.MOVIE,
                    MediaWatchUser.tmdb_id.in_(movie_tmdb_ids),
                )
            )
        ).all()
        for tmdb_id, source_service, user_key in movie_rows:
            watch_key = _normalize_watch_key(user_key)
            if not watch_key:
                continue
            movie_watchers.setdefault(int(tmdb_id), {}).setdefault(
                source_service, set()
            ).add(watch_key)

    # tmdb id -> service -> watch key -> completed (season, episode) coordinates
    episode_watchers: dict[int, dict[Service, dict[str, set[tuple[int, int]]]]] = {}
    if series_tmdb_ids:
        episode_rows = (
            await db.execute(
                select(
                    MediaWatchUserEpisode.series_tmdb_id,
                    MediaWatchUserEpisode.source_service,
                    MediaWatchUserEpisode.watch_user_key_normalized,
                    MediaWatchUserEpisode.season_number,
                    MediaWatchUserEpisode.episode_number,
                ).where(MediaWatchUserEpisode.series_tmdb_id.in_(series_tmdb_ids))
            )
        ).all()
        for (
            tmdb_id,
            source_service,
            user_key,
            season_number,
            episode_number,
        ) in episode_rows:
            watch_key = _normalize_watch_key(user_key)
            if not watch_key:
                continue
            episode_watchers.setdefault(int(tmdb_id), {}).setdefault(
                source_service, {}
            ).setdefault(watch_key, set()).add(
                (int(season_number), int(episode_number))
            )

    # Durable history carries completed plays the current native snapshot no
    # longer describes, including ones that predate the copy on disk. Same
    # evidence rule the requester-watch fields use.
    active_tracearr_sources = await load_active_tracearr_sources(db)
    durable_rows = (
        await db.execute(
            select(
                PlaybackHistoryEvent.source_service,
                PlaybackHistoryEvent.observed_service,
                PlaybackHistoryEvent.provider_media_type,
                PlaybackHistoryEvent.tmdb_id,
                PlaybackHistoryEvent.season_number,
                PlaybackHistoryEvent.episode_number,
                PlaybackHistoryEvent.source_username,
                PlaybackHistoryEvent.source_user_id,
            ).where(
                PlaybackHistoryEvent.completed.is_(True),
                PlaybackHistoryEvent.tmdb_id.is_not(None),
                PlaybackHistoryEvent.provider_media_type.in_(("movie", "episode")),
                completion_evidence_event_clause(active_tracearr_sources),
            )
        )
    ).all()
    durable_completion_services: set[Service] = set()
    for (
        source_service,
        observed_service,
        provider_media_type,
        tmdb_id,
        season_number,
        episode_number,
        source_username,
        source_user_id,
    ) in durable_rows:
        watch_key = _normalize_watch_key(source_username or source_user_id)
        if not watch_key or tmdb_id is None:
            continue
        watch_service = observed_service or (
            Service.PLEX if source_service is Service.TAUTULLI else source_service
        )
        durable_completion_services.add(watch_service)
        if provider_media_type == "movie":
            if int(tmdb_id) in movie_tmdb_ids:
                movie_watchers.setdefault(int(tmdb_id), {}).setdefault(
                    watch_service, set()
                ).add(watch_key)
            continue
        if season_number is None or episode_number is None:
            continue
        if int(tmdb_id) not in series_tmdb_ids:
            continue
        episode_watchers.setdefault(int(tmdb_id), {}).setdefault(
            watch_service, {}
        ).setdefault(watch_key, set()).add((int(season_number), int(episode_number)))

    unobservable_keys = await _unobservable_requester_watch_keys(
        db,
        movie_tmdb_ids=movie_tmdb_ids,
        series_tmdb_ids=series_tmdb_ids,
        durable_completion_services=durable_completion_services,
    )
    if metadata is not None:
        metadata.watch_completion_unavailable_count = len(unobservable_keys)

    alias_index = await load_watch_user_alias_index(db)

    # Sonarr's canonical inventory is the denominator, exactly as it is for
    # `season.fully_watched`. A season it cannot answer for is left out below so
    # the field reads unknown rather than "nobody finished it".
    expected_by_series: dict[int, dict[int, set[tuple[int, int]]]] = {}
    seasons_without_inventory: dict[int, set[int]] = {}
    local_episodes_by_series: dict[int, set[tuple[int, int]]] = {}
    if series_tmdb_ids:
        inventory_rows = (
            await db.execute(
                select(
                    Series.tmdb_id,
                    Season.season_number,
                    Season.sonarr_episode_numbers,
                )
                .join(Season, Season.series_id == Series.id)
                .where(Series.tmdb_id.in_(series_tmdb_ids))
            )
        ).all()
        for tmdb_id, season_number, inventory in inventory_rows:
            if tmdb_id is None:
                continue
            if not inventory:
                seasons_without_inventory.setdefault(int(tmdb_id), set()).add(
                    int(season_number)
                )
                continue
            expected_by_series.setdefault(int(tmdb_id), {})[int(season_number)] = {
                (int(season_number), int(number)) for number in inventory
            }
        local_rows = (
            await db.execute(
                select(
                    Series.tmdb_id,
                    Season.season_number,
                    Episode.episode_number,
                )
                .join(Season, Season.series_id == Series.id)
                .join(Episode, Episode.season_id == Season.id)
                .where(Series.tmdb_id.in_(series_tmdb_ids))
            )
        ).all()
        for tmdb_id, season_number, episode_number in local_rows:
            if tmdb_id is None:
                continue
            local_episodes_by_series.setdefault(int(tmdb_id), set()).add(
                (int(season_number), int(episode_number))
            )

    usernames_by_target: dict[tuple[str, int, int | None, int | None], set[str]] = {}
    partial_by_season: dict[tuple[int, int], set[str]] = {}

    for tmdb_id in movie_tmdb_ids:
        if (MediaType.MOVIE, tmdb_id) in unobservable_keys:
            continue
        names: set[str] = set()
        for service, watch_keys in movie_watchers.get(tmdb_id, {}).items():
            for watch_key in watch_keys:
                names |= _watch_person(alias_index, service, watch_key)
        usernames_by_target[(TARGET_MOVIE_VERSION, tmdb_id, None, None)] = names

    for tmdb_id in series_tmdb_ids:
        if (MediaType.SERIES, tmdb_id) in unobservable_keys:
            continue
        watched_by_person: dict[WatchPerson, set[tuple[int, int]]] = {}
        for service, by_key in episode_watchers.get(tmdb_id, {}).items():
            for watch_key, coordinates in by_key.items():
                person = _watch_person(alias_index, service, watch_key)
                watched_by_person.setdefault(person, set()).update(coordinates)

        for coordinate in local_episodes_by_series.get(tmdb_id, set()):
            usernames_by_target[
                (TARGET_EPISODE, tmdb_id, coordinate[0], coordinate[1])
            ] = {
                name
                for person, watched in watched_by_person.items()
                if coordinate in watched
                for name in person
            }

        expected_by_season = expected_by_series.get(tmdb_id, {})
        for season_number, expected in expected_by_season.items():
            usernames_by_target[(TARGET_SEASON, tmdb_id, season_number, None)] = (
                _completed_watchers(watched_by_person, expected)
            )

        # A season is checked together with every regular season before it, so
        # someone part-way through season 1 holds season 2 back. Specials only
        # check themselves. A season no longer in the library has no inventory
        # left to judge and is skipped; one Sonarr cannot answer for leaves the
        # answer unknown.
        without_inventory = seasons_without_inventory.get(tmdb_id, set())
        library_seasons = expected_by_season.keys() | without_inventory
        for season_number in library_seasons:
            checked = {
                number for number in library_seasons if 0 < number <= season_number
            } | {season_number}
            if checked & without_inventory:
                continue
            partial_by_season[(tmdb_id, season_number)] = {
                name
                for number in checked
                for name in _partial_watchers(
                    watched_by_person, expected_by_season[number]
                )
            }

        # Season 0 specials never count towards the series, matching
        # `series.fully_watched` and the requester-watch series rollup. One
        # regular season Sonarr cannot answer for leaves the whole series
        # unknown rather than judging it on the seasons that did report.
        regular_seasons = {
            season_number for season_number in expected_by_season if season_number > 0
        }
        missing_regular = {
            season_number
            for season_number in seasons_without_inventory.get(tmdb_id, set())
            if season_number > 0
        }
        if not regular_seasons or missing_regular:
            continue
        series_expected = {
            coordinate
            for season_number in regular_seasons
            for coordinate in expected_by_season[season_number]
        }
        usernames_by_target[(TARGET_SERIES, tmdb_id, None, None)] = _completed_watchers(
            watched_by_person, series_expected
        )

    WatchCompletionResolver(usernames_by_target, partial_by_season).activate()
    LOG.debug(
        f"Activated watch completion resolver for {len(usernames_by_target)} target(s) "
        f"across {len(movie_tmdb_ids)} movie and {len(series_tmdb_ids)} series key(s)"
    )


LEAVING_SOON_MEDIA_SERVICES = {
    Service.PLEX,
    Service.JELLYFIN,
    Service.EMBY,
    Service.SILO,
}


async def normalize_leaving_soon_last_success_titles(
    db: AsyncSession,
    raw_titles: object,
) -> dict[int, LeavingSoonTitles]:
    """Normalize the persisted last-success map to `{service_config_id: titles}`.

    Tolerates two older shapes on read so an upgrade loses no in-flight state:
    a key that isn't a valid config id is resolved to whichever ServiceConfig
    currently has that service_type (pre-multi-instance), and a plain-string
    value is expanded into the `<base> [Movies]` / `<base> [Series]` pair the
    media server clients used to build themselves (pre-split-titles).
    Callers should always write the new shape back.
    """
    if not isinstance(raw_titles, Mapping):
        return {}
    normalized_titles: dict[int, LeavingSoonTitles] = {}
    legacy_type_titles: dict[Service, LeavingSoonTitles] = {}
    for raw_key, raw_value in raw_titles.items():
        titles = normalize_leaving_soon_titles(raw_value)
        try:
            normalized_titles[int(raw_key)] = titles
            continue
        except (TypeError, ValueError):
            pass
        try:
            service = Service(str(raw_key))
        except Exception:
            continue
        if service in LEAVING_SOON_MEDIA_SERVICES:
            legacy_type_titles[service] = titles

    if legacy_type_titles:
        rows = (
            await db.execute(
                select(ServiceConfig.id, ServiceConfig.service_type).where(
                    ServiceConfig.service_type.in_(legacy_type_titles.keys())
                )
            )
        ).all()
        config_id_by_type: dict[Service, int] = {}
        for config_id, service_type in rows:
            # first match wins - pre-multi-instance installs have at most one
            config_id_by_type.setdefault(service_type, config_id)
        for service, titles in legacy_type_titles.items():
            config_id = config_id_by_type.get(service)
            if config_id is not None and config_id not in normalized_titles:
                normalized_titles[config_id] = titles

    return normalized_titles


def serialize_leaving_soon_last_success_titles(
    titles_by_config: Mapping[int, LeavingSoonTitles],
) -> dict[str, dict[str, str]]:
    return {
        str(config_id): titles.as_dict()
        for config_id, titles in titles_by_config.items()
    }


def read_leaving_soon_poster(filename: object) -> bytes | None:
    """Read a stored collection poster off disk.

    Returns None for an unset column and for a filename whose file has gone
    missing, so artwork deleted out from under Reclaimerr degrades to "no custom
    poster" instead of failing the sync that was about to push it.
    """
    if not (name := str(filename or "").strip()):
        return None
    # the column holds a bare filename; anything else is not ours to read
    if Path(name).name != name:
        LOG.warning(f"Ignoring unexpected Leaving Soon poster path {name!r}")
        return None
    poster_path = settings.collection_posters_dir / name
    try:
        return poster_path.read_bytes()
    except FileNotFoundError:
        LOG.warning(f"Leaving Soon poster {name!r} is missing from disk")
        return None
    except Exception as e:
        LOG.warning(f"Failed reading Leaving Soon poster {name!r}: {e}")
        return None


def load_leaving_soon_posters(settings_row: GeneralSettings) -> LeavingSoonPosters:
    """Read both configured posters once, for reuse across every server."""
    return LeavingSoonPosters(
        movies=read_leaving_soon_poster(settings_row.leaving_soon_movie_poster_path),
        series=read_leaving_soon_poster(settings_row.leaving_soon_series_poster_path),
    )


def load_leaving_soon_thumbs(settings_row: GeneralSettings) -> LeavingSoonThumbs:
    """Read both configured thumbs once; they live alongside the posters."""
    return LeavingSoonThumbs(
        movies=read_leaving_soon_poster(settings_row.leaving_soon_movie_thumb_path),
        series=read_leaving_soon_poster(settings_row.leaving_soon_series_thumb_path),
    )


async def _load_leaving_soon_collection_settings(
    db: AsyncSession,
) -> tuple[
    GeneralSettings | None,
    bool,
    LeavingSoonTitles,
    dict[int, LeavingSoonTitles],
    LeavingSoonCollectionSort,
    LeavingSoonPosters,
    LeavingSoonThumbs,
    LeavingSoonVisibility,
]:
    settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
    default_titles = LeavingSoonTitles(
        movies=normalize_leaving_soon_movie_title(None),
        series=normalize_leaving_soon_series_title(None),
    )
    if settings_row is None:
        return (
            None,
            False,
            default_titles,
            {},
            LeavingSoonCollectionSort.DEFAULT,
            LeavingSoonPosters(),
            LeavingSoonThumbs(),
            LeavingSoonVisibility(),
        )
    collection_titles = LeavingSoonTitles(
        movies=normalize_leaving_soon_movie_title(
            settings_row.leaving_soon_movie_collection_title
        ),
        series=normalize_leaving_soon_series_title(
            settings_row.leaving_soon_series_collection_title
        ),
    )
    last_success_titles = await normalize_leaving_soon_last_success_titles(
        db, settings_row.leaving_soon_last_success_titles
    )
    return (
        settings_row,
        bool(settings_row.leaving_soon_enabled),
        collection_titles,
        last_success_titles,
        normalize_leaving_soon_collection_sort(
            settings_row.leaving_soon_collection_sort
        ),
        load_leaving_soon_posters(settings_row),
        load_leaving_soon_thumbs(settings_row),
        LeavingSoonVisibility(
            recommended=bool(settings_row.leaving_soon_visible_on_recommended),
            home=bool(settings_row.leaving_soon_visible_on_home),
            emby_home=bool(
                getattr(settings_row, "leaving_soon_emby_home_enabled", False)
            ),
        ),
    )


async def _get_enabled_leaving_soon_configs(db: AsyncSession) -> list[ServiceConfig]:
    """Return enabled media-server ServiceConfig rows Leaving Soon can target."""
    rows = (
        await db.execute(
            select(ServiceConfig).where(
                ServiceConfig.service_type.in_(LEAVING_SOON_MEDIA_SERVICES),
                ServiceConfig.enabled.is_(True),
            )
        )
    ).scalars()
    return list(rows)


def _append_config_item_id(
    expected_items_by_config: dict[int, set[str]],
    *,
    config_id: int | None,
    item_id: str | None,
) -> None:
    if config_id is None:
        return
    normalized_item_id = str(item_id or "").strip()
    if not normalized_item_id:
        return
    expected_items_by_config.setdefault(config_id, set()).add(normalized_item_id)


def _leaving_soon_config_id_resolver(
    configs: list[ServiceConfig],
) -> Callable[[Service], int | None]:
    """Build a `service_type -> config_id` resolver for tables with no
    config_id column of their own (MovieVersion, SeriesServiceRef).

    Those tables are written by the main config only, so a row whose service
    matches the CURRENT main server's type is unambiguously attributed to it.
    A row whose service matches some other (non-main) type is legacy/stale
    data - from before a main-server swap, or from before this table had a
    single-writer invariant - and is attributed to whichever enabled config of
    that type comes first; this can't be perfectly precise if two configs
    share that non-main type, but it never misattributes to the wrong TYPE,
    and it never affects the main config's own item set.
    """
    main_config = next((config for config in configs if config.is_main), None)
    config_id_by_type: dict[Service, int] = {}
    for config in configs:
        config_id_by_type.setdefault(config.service_type, config.id)

    def _resolve(service: Service) -> int | None:
        if main_config is not None and service == main_config.service_type:
            return main_config.id
        return config_id_by_type.get(service)

    return _resolve


def _record_item_deadline(
    deadlines_by_config: dict[int, dict[str, datetime]],
    *,
    config_id: int | None,
    item_id: str | None,
    deadline: datetime | None,
) -> None:
    """Track the soonest deletion deadline seen for a server item.

    One server item can back several candidates - a series with both a
    season-scoped and an episode-scoped candidate resolves to the same rating
    key - so the earliest deadline wins.
    """
    if config_id is None or deadline is None:
        return
    normalized_item_id = str(item_id or "").strip()
    if not normalized_item_id:
        return
    config_deadlines = deadlines_by_config.setdefault(config_id, {})
    current = config_deadlines.get(normalized_item_id)
    if current is None or deadline < current:
        config_deadlines[normalized_item_id] = deadline


async def _build_scheduled_leaving_soon_item_ids(
    db: AsyncSession,
    configs: list[ServiceConfig],
) -> tuple[dict[int, set[str]], dict[int, set[str]], dict[int, dict[str, datetime]]]:
    movies: dict[int, set[str]] = {}
    series: dict[int, set[str]] = {}
    deadlines: dict[int, dict[str, datetime]] = {}
    if not configs:
        return movies, series, deadlines

    config_ids = {config.id for config in configs}
    target_deadlines: dict[MediaItemTarget, datetime] = {}
    for item in await load_scheduled_leaving_soon(db):
        # Series collections contain shows, even for season or episode schedules.
        target = MediaItemTarget(
            item.media_type,
            item.media_id,
            "series" if item.media_type is MediaType.SERIES else item.scope,
            movie_version_id=item.movie_version_id,
        )
        target_deadlines.setdefault(target, item.delete_at)

    for target, items in (await load_media_server_items(db, target_deadlines)).items():
        expected = movies if target.media_type is MediaType.MOVIE else series
        for item in items:
            config_id = item.source_service_config_id
            if config_id not in config_ids:
                continue
            _append_config_item_id(
                expected, config_id=config_id, item_id=item.source_item_id
            )
            _record_item_deadline(
                deadlines,
                config_id=config_id,
                item_id=item.source_item_id,
                deadline=target_deadlines[target],
            )
    return movies, series, deadlines


async def _build_leaving_soon_expected_item_ids(
    db: AsyncSession,
    configs: list[ServiceConfig],
    *,
    membership: str = LeavingSoonCollectionMembership.ALL_CANDIDATES.value,
) -> tuple[dict[int, set[str]], dict[int, set[str]], dict[int, dict[str, datetime]]]:
    """Resolve expected Leaving Soon item IDs, keyed by service_config_id.

    MovieVersion/SeriesServiceRef have no config_id column of their own, so
    their rows are attributed via `_leaving_soon_config_id_resolver`.
    SupplementalMediaMatch rows (from linked servers) already carry their own
    source_service_config_id.

    The third return value maps each item ID to its auto-delete deadline, which
    is what the `leaving_soonest` collection sort orders by. It is populated
    unconditionally - it costs one extra rule query and no per-candidate work -
    so callers that don't sort simply ignore it.
    """
    if membership == LeavingSoonCollectionMembership.SCHEDULED_ONLY:
        return await _build_scheduled_leaving_soon_item_ids(db, configs)

    resolve_config_id = _leaving_soon_config_id_resolver(configs)
    movie_expected_by_config: dict[int, set[str]] = {}
    series_expected_by_config: dict[int, set[str]] = {}
    deadlines_by_config: dict[int, dict[str, datetime]] = {}

    candidate_rows = (
        await db.execute(
            select(
                ReclaimCandidate.id,
                ReclaimCandidate.media_type,
                ReclaimCandidate.movie_id,
                ReclaimCandidate.movie_version_id,
                ReclaimCandidate.series_id,
                ReclaimCandidate.matched_rule_ids,
                ReclaimCandidate.created_at,
                ReclaimCandidate.auto_delete_timer_started_at,
                ReclaimCandidate.auto_delete_postponed_until,
                ReclaimCandidate.auto_delete_cancelled_at,
            )
        )
    ).all()

    # a manual schedule keeps its media in the collection, with its own date,
    # even after a rescan removed the candidate row that first flagged it
    manual_by_movie: dict[int, datetime] = {}
    manual_by_version: dict[int, datetime] = {}
    manual_by_series: dict[int, datetime] = {}
    for schedule in await active_schedules(db):
        if schedule.state not in ("scheduled", "running"):
            continue
        target = schedule.target
        when = ensure_utc(schedule.scheduled_at)
        if target["media_type"] == MediaType.SERIES.value:
            bucket, key = manual_by_series, target["media_id"]
        elif target["scope"] == "version" and target.get("movie_version_id"):
            bucket, key = manual_by_version, target["movie_version_id"]
        else:
            bucket, key = manual_by_movie, target["media_id"]
        bucket[int(key)] = min(when, bucket.get(int(key), when))
    if not candidate_rows and not (
        manual_by_movie or manual_by_version or manual_by_series
    ):
        return movie_expected_by_config, series_expected_by_config, deadlines_by_config

    (
        rule_actions_by_id,
        movie_delay_days,
        series_delay_days,
        settings_row,
    ) = await _load_auto_delete_context(
        db, (row.matched_rule_ids for row in candidate_rows)
    )
    pressure_rules = pressure_rule_ids(settings_row)
    reviewed_deadlines = await pressure_review_deadlines(db, settings_row)

    movie_candidate_version_ids: set[int] = set()
    movie_candidate_ids: set[int] = set()
    series_candidate_ids: set[int] = set()
    # media db id -> soonest deadline across every candidate touching it
    deadline_by_movie_id: dict[int, datetime] = {}
    deadline_by_version_id: dict[int, datetime] = {}
    deadline_by_series_id: dict[int, datetime] = {}

    def _keep_soonest(target: dict[int, datetime], key: int, value: datetime) -> None:
        current = target.get(key)
        if current is None or value < current:
            target[key] = value

    for row in candidate_rows:
        media_type = row.media_type
        # `eligible_at` stays meaningful when auto-delete is not configured for
        # the candidate: it degrades to created_at + the global delay, which
        # still orders oldest-candidate-first rather than arbitrarily.
        policy = resolve_auto_delete_policy(
            media_type=media_type,
            matched_rule_ids=row.matched_rule_ids or [],
            created_at=row.created_at,
            timer_started_at=row.auto_delete_timer_started_at,
            postponed_until=row.auto_delete_postponed_until,
            cancelled_at=row.auto_delete_cancelled_at,
            rule_actions_by_id=rule_actions_by_id,
            movie_delay_days=movie_delay_days,
            series_delay_days=series_delay_days,
        )
        reviewed_deadline = reviewed_deadlines.get(row.id)
        if (
            pressure_rules.intersection(row.matched_rule_ids or [])
            and not policy.is_configured
        ):
            if reviewed_deadline is None:
                continue
            deadline = reviewed_deadline
        elif reviewed_deadline is not None and policy.is_enabled:
            deadline = min(policy.eligible_at, reviewed_deadline)
        else:
            deadline = policy.eligible_at
        if media_type == MediaType.MOVIE:
            if row.movie_id is not None:
                movie_candidate_ids.add(int(row.movie_id))
                _keep_soonest(deadline_by_movie_id, int(row.movie_id), deadline)
            if row.movie_version_id is not None:
                movie_candidate_version_ids.add(int(row.movie_version_id))
                _keep_soonest(
                    deadline_by_version_id, int(row.movie_version_id), deadline
                )
            continue
        if media_type == MediaType.SERIES and row.series_id is not None:
            series_candidate_ids.add(int(row.series_id))
            _keep_soonest(deadline_by_series_id, int(row.series_id), deadline)

    # the manual date replaces the automatic one: it is when the item really goes
    movie_candidate_ids.update(manual_by_movie)
    deadline_by_movie_id.update(manual_by_movie)
    movie_candidate_version_ids.update(manual_by_version)
    deadline_by_version_id.update(manual_by_version)
    series_candidate_ids.update(manual_by_series)
    deadline_by_series_id.update(manual_by_series)

    if movie_candidate_version_ids:
        version_rows = (
            await db.execute(
                select(
                    MovieVersion.service,
                    MovieVersion.service_item_id,
                    MovieVersion.movie_id,
                    MovieVersion.id,
                ).where(MovieVersion.id.in_(movie_candidate_version_ids))
            )
        ).all()
        for service, service_item_id, movie_id, version_id in version_rows:
            config_id = resolve_config_id(service)
            _append_config_item_id(
                movie_expected_by_config,
                config_id=config_id,
                item_id=service_item_id,
            )
            _record_item_deadline(
                deadlines_by_config,
                config_id=config_id,
                item_id=service_item_id,
                deadline=deadline_by_version_id.get(int(version_id)),
            )
            movie_candidate_ids.add(int(movie_id))
            # a version-scoped candidate pulls in its whole movie below, so its
            # deadline has to reach the movie too or those siblings sort last
            if (
                version_deadline := deadline_by_version_id.get(int(version_id))
            ) is not None:
                _keep_soonest(deadline_by_movie_id, int(movie_id), version_deadline)

    if movie_candidate_ids:
        movie_version_rows = (
            await db.execute(
                select(
                    MovieVersion.service,
                    MovieVersion.service_item_id,
                    MovieVersion.movie_id,
                ).where(MovieVersion.movie_id.in_(movie_candidate_ids))
            )
        ).all()
        for service, service_item_id, movie_id in movie_version_rows:
            config_id = resolve_config_id(service)
            _append_config_item_id(
                movie_expected_by_config,
                config_id=config_id,
                item_id=service_item_id,
            )
            _record_item_deadline(
                deadlines_by_config,
                config_id=config_id,
                item_id=service_item_id,
                deadline=deadline_by_movie_id.get(int(movie_id)),
            )

        supplemental_movie_rows = (
            await db.execute(
                select(
                    SupplementalMediaMatch.source_service_config_id,
                    SupplementalMediaMatch.source_item_id,
                    SupplementalMediaMatch.movie_id,
                ).where(
                    SupplementalMediaMatch.media_type == MediaType.MOVIE,
                    SupplementalMediaMatch.movie_id.in_(movie_candidate_ids),
                )
            )
        ).all()
        for (
            source_service_config_id,
            source_item_id,
            movie_id,
        ) in supplemental_movie_rows:
            _append_config_item_id(
                movie_expected_by_config,
                config_id=source_service_config_id,
                item_id=source_item_id,
            )
            _record_item_deadline(
                deadlines_by_config,
                config_id=source_service_config_id,
                item_id=source_item_id,
                deadline=(
                    deadline_by_movie_id.get(int(movie_id))
                    if movie_id is not None
                    else None
                ),
            )

    if series_candidate_ids:
        series_ref_rows = (
            await db.execute(
                select(
                    SeriesServiceRef.service,
                    SeriesServiceRef.service_id,
                    SeriesServiceRef.series_id,
                ).where(SeriesServiceRef.series_id.in_(series_candidate_ids))
            )
        ).all()
        for service, service_id, series_id in series_ref_rows:
            config_id = resolve_config_id(service)
            _append_config_item_id(
                series_expected_by_config,
                config_id=config_id,
                item_id=service_id,
            )
            _record_item_deadline(
                deadlines_by_config,
                config_id=config_id,
                item_id=service_id,
                deadline=deadline_by_series_id.get(int(series_id)),
            )

        supplemental_series_rows = (
            await db.execute(
                select(
                    SupplementalMediaMatch.source_service_config_id,
                    SupplementalMediaMatch.source_item_id,
                    SupplementalMediaMatch.series_id,
                ).where(
                    SupplementalMediaMatch.media_type == MediaType.SERIES,
                    SupplementalMediaMatch.series_id.in_(series_candidate_ids),
                )
            )
        ).all()
        for (
            source_service_config_id,
            source_item_id,
            series_id,
        ) in supplemental_series_rows:
            _append_config_item_id(
                series_expected_by_config,
                config_id=source_service_config_id,
                item_id=source_item_id,
            )
            _record_item_deadline(
                deadlines_by_config,
                config_id=source_service_config_id,
                item_id=source_item_id,
                deadline=(
                    deadline_by_series_id.get(int(series_id))
                    if series_id is not None
                    else None
                ),
            )

    return movie_expected_by_config, series_expected_by_config, deadlines_by_config


async def _cleanup_disabled_leaving_soon_collections(
    db: AsyncSession,
    *,
    settings_row: GeneralSettings | None,
    last_success_titles_by_config: Mapping[int, LeavingSoonTitles],
) -> None:
    if settings_row is None or not last_success_titles_by_config:
        return

    updated_last_success_titles = dict(last_success_titles_by_config)
    last_success_changed = False
    configs_by_id = {
        config.id: config for config in await _get_enabled_leaving_soon_configs(db)
    }

    for config_id, previous_titles in list(updated_last_success_titles.items()):
        if (config := configs_by_id.get(config_id)) is None:
            # keep titles for retry while the config is unavailable/removed
            continue
        if (
            service_client := service_manager.get_media_server(
                config.service_type, config.id
            )
        ) is None:
            # keep titles for retry while the config is unavailable/removed
            continue

        delete_method = getattr(service_client, "delete_leaving_soon_collections", None)
        if not callable(delete_method):
            LOG.warning(
                "Leaving Soon cleanup method missing for "
                f"{config.service_type.value} (config {config_id}); cannot remove "
                f"titles {previous_titles.movies!r} / {previous_titles.series!r} "
                "while Leaving Soon is disabled"
            )
            continue
        delete_func = cast(Callable[..., Awaitable[Any]], delete_method)
        try:
            await delete_func(
                movie_title=previous_titles.movies,
                series_title=previous_titles.series,
            )
        except Exception as e:
            LOG.warning(
                "Failed cleaning Leaving Soon collections for "
                f"{config.service_type.value} (config {config_id}) while disabled "
                f"(titles {previous_titles.movies!r} / "
                f"{previous_titles.series!r}): {e}"
            )
            continue

        del updated_last_success_titles[config_id]
        last_success_changed = True

    if not last_success_changed:
        return

    settings_row.leaving_soon_last_success_titles = (
        serialize_leaving_soon_last_success_titles(updated_last_success_titles)
    )
    db.add(settings_row)
    await db.commit()


async def _sync_leaving_soon_collections(db: AsyncSession) -> None:
    (
        settings_row,
        enabled,
        collection_titles,
        last_success_titles_by_config,
        collection_sort,
        collection_posters,
        collection_thumbs,
        collection_visibility,
    ) = await _load_leaving_soon_collection_settings(db)
    if not enabled or settings_row is None:
        await _cleanup_disabled_leaving_soon_collections(
            db,
            settings_row=settings_row,
            last_success_titles_by_config=last_success_titles_by_config,
        )
        return

    configs = await _get_enabled_leaving_soon_configs(db)
    (
        movie_expected_by_config,
        series_expected_by_config,
        deadlines_by_config,
    ) = await _build_leaving_soon_expected_item_ids(
        db, configs, membership=settings_row.leaving_soon_collection_membership
    )
    updated_last_success_titles = dict(last_success_titles_by_config)
    last_success_changed = False

    for config in configs:
        service_client = service_manager.get_media_server(
            config.service_type, config.id
        )
        if service_client is None:
            continue
        service_label = f"{config.service_type.value} (config {config.id})"
        previous_titles = updated_last_success_titles.get(config.id)
        service_success = True

        # if this config last synced under different titles, clean those first.
        # only the halves that actually changed are removed, so renaming the
        # movie collection leaves the series collection (and its artwork) alone.
        stale_movie_title = (
            previous_titles.movies
            if previous_titles is not None
            and previous_titles.movies != collection_titles.movies
            else None
        )
        stale_series_title = (
            previous_titles.series
            if previous_titles is not None
            and previous_titles.series != collection_titles.series
            else None
        )
        if stale_movie_title or stale_series_title:
            delete_method = getattr(
                service_client, "delete_leaving_soon_collections", None
            )
            if not callable(delete_method):
                service_success = False
                LOG.warning(
                    f"Leaving Soon cleanup method missing for {service_label}; "
                    "cannot remove previous titles "
                    f"{stale_movie_title!r} / {stale_series_title!r}"
                )
            else:
                delete_func = cast(Callable[..., Awaitable[Any]], delete_method)
                try:
                    await delete_func(
                        movie_title=stale_movie_title,
                        series_title=stale_series_title,
                    )
                except Exception as e:
                    service_success = False
                    LOG.warning(
                        "Failed cleaning previous Leaving Soon collections for "
                        f"{service_label} (titles {stale_movie_title!r} / "
                        f"{stale_series_title!r}): {e}"
                    )

        sync_method = getattr(service_client, "sync_leaving_soon_collections", None)
        if not callable(sync_method):
            LOG.warning(
                f"Leaving Soon sync method missing for {service_label}; "
                "skipping config sync"
            )
            continue
        sync_func = cast(Callable[..., Awaitable[Any]], sync_method)
        movie_item_ids = movie_expected_by_config.get(config.id, set())
        series_item_ids = series_expected_by_config.get(config.id, set())
        try:
            await sync_func(
                movie_title=collection_titles.movies,
                series_title=collection_titles.series,
                movie_item_ids=movie_item_ids,
                series_item_ids=series_item_ids,
                collection_sort=collection_sort,
                item_deadlines=deadlines_by_config.get(config.id, {}),
                movie_poster=collection_posters.movies,
                series_poster=collection_posters.series,
                movie_thumb=collection_thumbs.movies,
                series_thumb=collection_thumbs.series,
                collection_visibility=collection_visibility,
            )
        except Exception as e:
            service_success = False
            LOG.warning(
                f"Failed syncing Leaving Soon collections for {service_label}: {e}"
            )

        if not service_success:
            continue
        if previous_titles == collection_titles:
            continue

        updated_last_success_titles[config.id] = collection_titles
        last_success_changed = True

    if not last_success_changed:
        return

    settings_row.leaving_soon_last_success_titles = (
        serialize_leaving_soon_last_success_titles(updated_last_success_titles)
    )
    db.add(settings_row)
    await db.commit()


async def push_leaving_soon_posters(db: AsyncSession) -> None:
    """Push the configured posters onto every managed collection that exists.

    The immediate write behind a poster upload, so artwork shows up without
    waiting for the next scan. Membership is untouched - a collection that does
    not exist yet simply gets its poster when the sync creates it.

    Best-effort throughout: this runs inside an admin's settings request, and a
    media server being unreachable is not a reason to reject the upload that
    already succeeded.
    """
    (
        settings_row,
        enabled,
        collection_titles,
        _last_success_titles,
        _collection_sort,
        collection_posters,
        _collection_thumbs,
        _collection_visibility,
    ) = await _load_leaving_soon_collection_settings(db)
    if settings_row is None or not enabled or not collection_posters:
        return

    for config in await _get_enabled_leaving_soon_configs(db):
        service_client = service_manager.get_media_server(
            config.service_type, config.id
        )
        if service_client is None:
            continue
        apply_method = getattr(
            service_client, "apply_leaving_soon_collection_posters", None
        )
        if not callable(apply_method):
            continue
        apply_func = cast(Callable[..., Awaitable[Any]], apply_method)
        try:
            await apply_func(
                movie_title=collection_titles.movies,
                series_title=collection_titles.series,
                movie_poster=collection_posters.movies,
                series_poster=collection_posters.series,
            )
        except Exception as e:
            LOG.warning(
                "Failed pushing Leaving Soon collection posters to "
                f"{config.service_type.value} (config {config.id}): {e}"
            )


async def push_leaving_soon_thumbs(db: AsyncSession) -> None:
    """Push the configured thumbs onto every managed collection that exists.

    The thumb counterpart of `push_leaving_soon_posters`, with the same
    best-effort behaviour. Servers without an
    `apply_leaving_soon_collection_thumbs` method (Plex, whose collection thumb
    is its poster) are skipped.
    """
    (
        settings_row,
        enabled,
        collection_titles,
        _last_success_titles,
        _collection_sort,
        _collection_posters,
        collection_thumbs,
        _collection_visibility,
    ) = await _load_leaving_soon_collection_settings(db)
    if settings_row is None or not enabled or not collection_thumbs:
        return

    for config in await _get_enabled_leaving_soon_configs(db):
        service_client = service_manager.get_media_server(
            config.service_type, config.id
        )
        if service_client is None:
            continue
        apply_method = getattr(
            service_client, "apply_leaving_soon_collection_thumbs", None
        )
        if not callable(apply_method):
            continue
        apply_func = cast(Callable[..., Awaitable[Any]], apply_method)
        try:
            await apply_func(
                movie_title=collection_titles.movies,
                series_title=collection_titles.series,
                movie_thumb=collection_thumbs.movies,
                series_thumb=collection_thumbs.series,
            )
        except Exception as e:
            LOG.warning(
                "Failed pushing Leaving Soon collection thumbs to "
                f"{config.service_type.value} (config {config.id}): {e}"
            )


async def _build_leaving_soon_prune_item_ids(
    db: AsyncSession,
    candidate_ids: Iterable[int],
    configs: list[ServiceConfig],
) -> tuple[dict[int, set[str]], dict[int, set[str]]]:
    """Resolve media-server collection item IDs affected by candidate actions.

    Keyed by service_config_id - see _build_leaving_soon_expected_item_ids for
    how MovieVersion/SeriesServiceRef rows (which have no config_id column of
    their own) are attributed.
    """
    resolve_config_id = _leaving_soon_config_id_resolver(configs)
    normalized_candidate_ids = {int(candidate_id) for candidate_id in candidate_ids}
    movie_item_ids: dict[int, set[str]] = {}
    series_item_ids: dict[int, set[str]] = {}
    if not normalized_candidate_ids:
        return movie_item_ids, series_item_ids

    candidates = (
        (
            await db.execute(
                select(ReclaimCandidate)
                .where(ReclaimCandidate.delete_request_id.is_(None))
                .where(ReclaimCandidate.id.in_(normalized_candidate_ids))
            )
        )
        .scalars()
        .all()
    )
    movie_ids = {
        int(candidate.movie_id)
        for candidate in candidates
        if candidate.media_type == MediaType.MOVIE and candidate.movie_id is not None
    }
    movie_version_ids = {
        int(candidate.movie_version_id)
        for candidate in candidates
        if candidate.media_type == MediaType.MOVIE
        and candidate.movie_version_id is not None
    }
    series_ids = {
        int(candidate.series_id)
        for candidate in candidates
        if candidate.media_type == MediaType.SERIES and candidate.series_id is not None
    }

    if movie_version_ids:
        version_rows = (
            await db.execute(
                select(MovieVersion.service, MovieVersion.service_item_id).where(
                    MovieVersion.id.in_(movie_version_ids)
                )
            )
        ).all()
        for service, service_item_id in version_rows:
            _append_config_item_id(
                movie_item_ids,
                config_id=resolve_config_id(service),
                item_id=service_item_id,
            )

    if movie_ids:
        version_rows = (
            await db.execute(
                select(MovieVersion.service, MovieVersion.service_item_id).where(
                    MovieVersion.movie_id.in_(movie_ids)
                )
            )
        ).all()
        for service, service_item_id in version_rows:
            _append_config_item_id(
                movie_item_ids,
                config_id=resolve_config_id(service),
                item_id=service_item_id,
            )

    if movie_ids:
        supplemental_rows = (
            await db.execute(
                select(
                    SupplementalMediaMatch.source_service_config_id,
                    SupplementalMediaMatch.source_item_id,
                ).where(
                    SupplementalMediaMatch.media_type == MediaType.MOVIE,
                    SupplementalMediaMatch.movie_id.in_(movie_ids),
                )
            )
        ).all()
        for source_service_config_id, service_item_id in supplemental_rows:
            _append_config_item_id(
                movie_item_ids,
                config_id=source_service_config_id,
                item_id=service_item_id,
            )

    if series_ids:
        series_ref_rows = (
            await db.execute(
                select(SeriesServiceRef.service, SeriesServiceRef.service_id).where(
                    SeriesServiceRef.series_id.in_(series_ids)
                )
            )
        ).all()
        for service, service_item_id in series_ref_rows:
            _append_config_item_id(
                series_item_ids,
                config_id=resolve_config_id(service),
                item_id=service_item_id,
            )

        supplemental_rows = (
            await db.execute(
                select(
                    SupplementalMediaMatch.source_service_config_id,
                    SupplementalMediaMatch.source_item_id,
                ).where(
                    SupplementalMediaMatch.media_type == MediaType.SERIES,
                    SupplementalMediaMatch.series_id.in_(series_ids),
                )
            )
        ).all()
        for source_service_config_id, service_item_id in supplemental_rows:
            _append_config_item_id(
                series_item_ids,
                config_id=source_service_config_id,
                item_id=service_item_id,
            )

    return movie_item_ids, series_item_ids


async def _prune_leaving_soon_before_candidate_actions(
    candidate_ids: Iterable[int],
) -> None:
    """Remove affected items from managed collections before destructive actions."""
    normalized_candidate_ids = {int(candidate_id) for candidate_id in candidate_ids}
    if not normalized_candidate_ids:
        return

    async with async_db() as db:
        (
            _settings_row,
            enabled,
            collection_titles,
            last_success_titles,
            collection_sort,
            collection_posters,
            _collection_thumbs,
            collection_visibility,
        ) = await _load_leaving_soon_collection_settings(db)
        if not enabled:
            return
        configs = await _get_enabled_leaving_soon_configs(db)
        movie_item_ids, series_item_ids = await _build_leaving_soon_prune_item_ids(
            db,
            normalized_candidate_ids,
            configs,
        )

    for config in configs:
        service_movie_ids = movie_item_ids.get(config.id, set())
        service_series_ids = series_item_ids.get(config.id, set())
        if not service_movie_ids and not service_series_ids:
            continue

        service_label = f"{config.service_type.value} (config {config.id})"
        # prune under the configured titles and under whatever this config last
        # synced as, so a rename that has not been re-synced yet still gets its
        # doomed items pulled out before the media action runs.
        title_pairs = {
            collection_titles,
            *(
                [last_success_titles[config.id]]
                if config.id in last_success_titles
                else []
            ),
        }
        service_client = service_manager.get_media_server(
            config.service_type, config.id
        )
        if service_client is None:
            if config.id in last_success_titles:
                raise RuntimeError(
                    f"{service_label} is unavailable; cannot safely prune "
                    "its Leaving Soon collection"
                )
            continue

        prune_method = getattr(service_client, "prune_leaving_soon_items", None)
        if not callable(prune_method):
            raise RuntimeError(
                f"{service_label} Leaving Soon prune method is unavailable"
            )
        prune_func = cast(Callable[..., Awaitable[Any]], prune_method)
        for titles in title_pairs:
            try:
                # no deadline map here: pruning only needs to re-apply the sort
                # preference to whatever it rebuilds. The reconcile that runs
                # straight after the media action restores the exact order.
                await prune_func(
                    movie_title=titles.movies,
                    series_title=titles.series,
                    movie_item_ids=service_movie_ids,
                    series_item_ids=service_series_ids,
                    collection_sort=collection_sort,
                    movie_poster=collection_posters.movies,
                    series_poster=collection_posters.series,
                    collection_visibility=collection_visibility,
                )
            except Exception as e:
                raise RuntimeError(
                    f"Failed pruning {service_label} Leaving Soon collections "
                    f"{titles.movies!r} / {titles.series!r}: {e}"
                ) from e


async def _reconcile_leaving_soon_after_candidate_actions() -> None:
    """Best-effort reconciliation after candidate deletion or move attempts."""
    try:
        async with async_db() as db:
            await _sync_leaving_soon_collections(db)
    except Exception as e:
        LOG.warning(f"Leaving Soon post-action reconciliation failed: {e}")


# Schedule changes can arrive in bursts (bulk scheduling, quick edits) and a
# collection sync talks to every media server, so changes are coalesced.
LEAVING_SOON_SYNC_DELAY_SECONDS = 60
_leaving_soon_sync_task: asyncio.Task[None] | None = None
_leaving_soon_sync_started = False
_leaving_soon_sync_dirty = False


async def _debounced_leaving_soon_sync() -> None:
    global _leaving_soon_sync_started, _leaving_soon_sync_dirty
    await asyncio.sleep(LEAVING_SOON_SYNC_DELAY_SECONDS)
    _leaving_soon_sync_started = True
    try:
        while True:
            _leaving_soon_sync_dirty = False
            await _reconcile_leaving_soon_after_candidate_actions()
            if not _leaving_soon_sync_dirty:
                return
    finally:
        _leaving_soon_sync_started = False


def request_leaving_soon_sync() -> None:
    """Sync the Leaving Soon collections soon, at most once per delay window.

    Many calls inside the window share one sync. A call made while a sync is
    already running schedules one more pass, so no change is missed.
    """
    global _leaving_soon_sync_task, _leaving_soon_sync_dirty
    if _leaving_soon_sync_task is not None and not _leaving_soon_sync_task.done():
        if _leaving_soon_sync_started:
            _leaving_soon_sync_dirty = True
        return
    _leaving_soon_sync_task = asyncio.create_task(_debounced_leaving_soon_sync())


def _is_candidate_spike(created: int, existing: int) -> bool:
    """Return True when a scan added far more candidates than it started with."""
    return created >= CANDIDATE_SPIKE_MIN_NEW and created > existing


async def _postpone_candidate_spike(
    db: AsyncSession, existing_candidate_ids: set[int], created: int
) -> int:
    """Postpone auto-delete for this scan's new candidates when they spike.

    A sudden jump is far more often bad input (a partial watch-history fetch,
    an unreachable service) than a real change in the library, and the next
    sync usually corrects it. Postponing gives that sync and an admin time to
    act; a genuine spike such as a newly added rule is only delayed.
    Returns the number of candidates postponed.
    """
    if not _is_candidate_spike(created, len(existing_candidate_ids)):
        return 0
    await db.flush()
    new_ids = [
        candidate_id
        for candidate_id in (await db.scalars(select(ReclaimCandidate.id))).all()
        if candidate_id not in existing_candidate_ids
    ]
    if not new_ids:
        return 0
    now = datetime.now(UTC)
    await db.execute(
        update(ReclaimCandidate)
        .where(ReclaimCandidate.id.in_(new_ids))
        .values(
            auto_delete_postponed_until=now
            + timedelta(days=CANDIDATE_SPIKE_POSTPONE_DAYS),
            lifecycle_reason=(
                f"Scan added {created} candidates from a pool of "
                f"{len(existing_candidate_ids)}; auto-delete postponed "
                f"{CANDIDATE_SPIKE_POSTPONE_DAYS} days as a precaution"
            ),
            lifecycle_updated_at=now,
        )
    )
    LOG.warning(
        f"Cleanup scan added {created} candidates from a pool of "
        f"{len(existing_candidate_ids)}; postponed auto-delete for "
        f"{len(new_ids)} new candidate(s) by {CANDIDATE_SPIKE_POSTPONE_DAYS} days"
    )
    return len(new_ids)


async def _scan_with_db(
    db: AsyncSession, *, created_candidate_ids: list[int] | None = None
) -> tuple[int, int, int] | None:
    recorder = ScanRecorder()
    token = current_scan.set(recorder)
    LOG.info("Support scan started")
    try:
        result = await _scan_with_db_impl(
            db, created_candidate_ids=created_candidate_ids
        )
        recorder.context["status"] = "completed"
        await persist_scan(db, recorder)
        LOG.info("Support scan completed")
        return result
    except Exception:
        recorder.context["status"] = "failed"
        await persist_scan(db, recorder)
        raise
    finally:
        current_scan.reset(token)


async def _scan_with_db_impl(
    db: AsyncSession, *, created_candidate_ids: list[int] | None = None
) -> tuple[int, int, int] | None:
    """Internal method to perform scan with database session.

    Returns (created_count, updated_count, removed_count) or None if no rules found."""
    try:
        # load all enabled cleanup rules
        result = await db.execute(
            select(ReclaimRule).where(ReclaimRule.enabled == True)
        )
        # match-only rules are evaluated on demand through the API, so they
        # take no part in scans and must not trigger provider refreshes
        rules = [
            rule
            for rule in result.scalars().all()
            if normalize_rule_outcome(rule) != RULE_OUTCOME_MATCH
        ]

        recorder = current_scan.get()
        if recorder:
            recorder.context["enabled_rule_ids"] = [rule.id for rule in rules][:1000]
        if not rules:
            LOG.info(
                "No enabled cleanup rules found, clearing candidates and "
                "rule-managed protections"
            )
            await _reconcile_rule_managed_protections(db, [])
            await db.execute(
                delete(ReclaimCandidate).where(
                    ReclaimCandidate.delete_request_id.is_(None)
                )
            )
            await clear_playback_rule_data_notice(db)
            await clear_sonarr_rule_data_notice(db)
            await db.commit()
            try:
                await _sync_leaving_soon_collections(db)
            except Exception as e:
                LOG.warning(f"Leaving Soon collection sync failed: {e}")
            return None

        LOG.info(f"Found {len(rules)} enabled cleanup rules")
        existing_candidates = (
            await db.execute(
                select(
                    ReclaimCandidate.id,
                    ReclaimCandidate.movie_id,
                    ReclaimCandidate.series_id,
                    ReclaimCandidate.season_id,
                    ReclaimCandidate.episode_id,
                    ReclaimCandidate.delete_request_id,
                )
            )
        ).all()
        existing_candidate_ids = {row.id for row in existing_candidates}
        # Movie versions share a title in the alert. A newly matched version
        # should not announce a movie that was already a cleanup candidate.
        existing_notification_targets = {
            (row.movie_id, row.series_id, row.season_id, row.episode_id)
            for row in existing_candidates
            if row.delete_request_id is None
        }

        favorites_ready, favorites_error = await _ensure_favorites_snapshot_if_enabled(
            db
        )
        if not favorites_ready and favorites_error:
            LOG.warning(
                "Favorites snapshot refresh failed for this cleanup scan: "
                f"{favorites_error}"
            )
        elif favorites_error:
            LOG.debug(
                "Using stale favorites snapshot for this cleanup scan due to refresh error: "
                f"{favorites_error}"
            )

        # refresh arr data from Radarr/Sonarr for any labels/fields referenced in active rules
        # (fetches full item lists + tag catalog per client, then resolves item tag IDs -> labels)
        _path_mappings = await _load_path_mappings()
        DiskStatsResolver(
            arr_entries=await _load_arr_disk_space(),
            path_mappings=_path_mappings,
        ).activate()
        await _activate_hardlink_resolver(db, rules, _path_mappings)
        sonarr_series_snapshot = _SonarrSeriesSnapshot()
        await _refresh_arr_tags_for_rules(
            list(rules),
            sonarr_series_snapshot=sonarr_series_snapshot,
        )
        await _refresh_arr_monitoring_for_rules(
            list(rules),
            sonarr_series_snapshot=sonarr_series_snapshot,
        )
        await _activate_arr_id_rule_data_for_rules(db, list(rules))
        await _activate_favorites_rule_data_for_rules(
            db,
            list(rules),
            require_fresh=True,
        )
        await _activate_rank_rule_data_for_rules(db, list(rules))
        await _activate_collection_sibling_rule_data_for_rules(db, list(rules))

        preserved_protection_rule_ids: set[int] = set()
        skipped_candidate_rule_ids: set[int] = set()
        seerr_skipped_rules = 0
        seerr_skip_reason: str | None = None
        seerr_ready, seerr_error = await _activate_seerr_request_resolver_for_rules(
            db,
            list(rules),
            require_fresh=True,
            allow_stale_on_failure=False,
        )
        if not seerr_ready:
            seerr_dependent_rules = [r for r in rules if _rule_uses_seerr_fields(r)]
            if seerr_dependent_rules:
                skipped_candidate_rule_ids.update(
                    rule.id
                    for rule in seerr_dependent_rules
                    if normalize_rule_outcome(rule) == RULE_OUTCOME_CANDIDATE
                )
                preserved_protection_rule_ids = {
                    rule.id
                    for rule in seerr_dependent_rules
                    if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT
                }
                rules = [r for r in rules if not _rule_uses_seerr_fields(r)]
                seerr_skipped_rules = len(seerr_dependent_rules)
                seerr_skip_reason = (
                    seerr_error or "Failed to refresh Seerr request snapshot"
                )
                LOG.warning(
                    f"Skipping {seerr_skipped_rules} Seerr dependent cleanup rule(s) "
                    f"this run: {seerr_skip_reason}"
                )

        await _activate_watch_user_aliases_for_rules(db, list(rules))
        await _activate_watch_completion_for_rules(
            db,
            list(rules),
            require_fresh=True,
            allow_stale_on_failure=False,
        )

        sonarr_rule_result = await _activate_sonarr_rule_data_for_rules(
            db,
            list(rules),
            sonarr_series_snapshot=sonarr_series_snapshot,
        )

        # Provider refreshes use their own sessions. End this session's read
        # transaction before they write, and defer all notice/candidate writes
        # until those refreshes are complete.
        await db.commit()

        playback_rule_result = await _activate_playback_history_for_rules(
            db, list(rules), require_fresh=True
        )

        playback_dependent_rules = [
            rule for rule in rules if _rule_uses_playback_fields(rule)
        ]
        # partial coverage is not a reason to skip: targets without playback
        # data resolve as unknown, so they fail playback conditions on their
        # own while other branches of the rule still evaluate normally
        if playback_rule_result.blocking:
            skipped_candidate_rule_ids.update(
                rule.id
                for rule in playback_dependent_rules
                if normalize_rule_outcome(rule) == RULE_OUTCOME_CANDIDATE
            )
            preserved_protection_rule_ids.update(
                rule.id
                for rule in playback_dependent_rules
                if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT
            )
            rules = [rule for rule in rules if not _rule_uses_playback_fields(rule)]
            LOG.warning(
                f"Skipping {len(playback_dependent_rules)} playback-dependent "
                "cleanup rule(s) because current provider data could not be "
                f"verified: {playback_rule_result.error}"
            )

        if seerr_skipped_rules:
            await set_seerr_rule_skip_notice(
                db,
                skipped_rules=seerr_skipped_rules,
                reason=seerr_skip_reason or "Failed to refresh Seerr request snapshot",
            )
        else:
            await clear_seerr_rule_skip_notice(db)

        if sonarr_rule_result.unavailable_series_ids:
            await set_sonarr_rule_data_notice(
                db,
                unavailable_series=len(sonarr_rule_result.unavailable_series_ids),
                reason=sonarr_rule_result.error or "unknown Sonarr data error",
            )
        else:
            await clear_sonarr_rule_data_notice(db)

        if playback_rule_result.unavailable_count or playback_rule_result.error:
            playback_dependent_protection_rules = {
                rule.id
                for rule in playback_dependent_rules
                if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT
            }
            preserved_protection_rule_ids.update(playback_dependent_protection_rules)
            await set_playback_rule_data_notice(
                db,
                unavailable_targets=max(1, playback_rule_result.unavailable_count),
                reason=playback_rule_result.error
                or "unknown playback history provider error",
            )
        else:
            await clear_playback_rule_data_notice(db)

        if recorder:
            recorder.context.update(
                {
                    "skipped_rule_ids": sorted(
                        set(recorder.context["enabled_rule_ids"])
                        - {rule.id for rule in rules}
                    ),
                    "favorites_refresh_available": favorites_ready,
                    "seerr_refresh_available": seerr_ready,
                    "playback_blocking": playback_rule_result.blocking,
                    "playback_unavailable_targets": playback_rule_result.unavailable_count,
                    "sonarr_unavailable_series": len(
                        sonarr_rule_result.unavailable_series_ids
                    ),
                }
            )
        protection_rules = [
            rule
            for rule in rules
            if normalize_rule_outcome(rule) == RULE_OUTCOME_PROTECT
        ]
        candidate_rules = [
            rule
            for rule in rules
            if normalize_rule_outcome(rule) == RULE_OUTCOME_CANDIDATE
        ]
        (
            protected_created,
            protected_updated,
            protected_removed,
        ) = await _reconcile_rule_managed_protections(
            db,
            protection_rules,
            preserve_rule_ids=preserved_protection_rule_ids,
            preserve_rule_series_keys=(sonarr_rule_result.preserve_protection_keys),
        )
        LOG.info(
            "Automated protection reconciliation completed: "
            f"{protected_created} created, {protected_updated} updated, "
            f"{protected_removed} removed"
        )

        preserve_candidate_ids = await _preserve_skipped_rule_candidates(
            db, skipped_candidate_rule_ids
        )

        # Separate candidate rules by explicit advanced target. Rules without a
        # valid advanced definition are skipped by the evaluator and will not match.
        movie_rules = [
            r
            for r in candidate_rules
            if normalize_rule_target(r) == TARGET_MOVIE_VERSION
        ]
        series_rules = [
            r for r in candidate_rules if normalize_rule_target(r) == TARGET_SERIES
        ]
        season_rules = [
            r for r in candidate_rules if normalize_rule_target(r) == TARGET_SEASON
        ]
        episode_rules = [
            r for r in candidate_rules if normalize_rule_target(r) == TARGET_EPISODE
        ]

        candidates_created = 0
        candidates_updated = 0
        candidates_removed = 0
        created_candidates: list[ReclaimCandidate] | None = (
            [] if created_candidate_ids is not None else None
        )

        # process movies
        if movie_rules:
            created, updated, removed = await _process_media(
                db,
                movie_rules,
                MediaType.MOVIE,
                commit=False,
                preserve_candidate_ids=preserve_candidate_ids,
                created_candidates=created_candidates,
            )
            candidates_created += created
            candidates_updated += updated
            candidates_removed += removed
        else:
            # no movie rules active - remove stale movie candidates
            del_result = cast(
                CursorResult[Any],
                await db.execute(
                    delete(ReclaimCandidate)
                    .where(ReclaimCandidate.delete_request_id.is_(None))
                    .where(ReclaimCandidate.media_type == MediaType.MOVIE)
                    .where(ReclaimCandidate.id.notin_(preserve_candidate_ids))
                ),
            )
            candidates_removed += del_result.rowcount or 0

        # process series
        if series_rules:
            created, updated, removed = await _process_media(
                db,
                series_rules,
                MediaType.SERIES,
                commit=False,
                preserve_candidate_ids=preserve_candidate_ids,
                created_candidates=created_candidates,
            )
            candidates_created += created
            candidates_updated += updated
            candidates_removed += removed
        else:
            del_result = cast(
                CursorResult[Any],
                await db.execute(
                    delete(ReclaimCandidate)
                    .where(ReclaimCandidate.delete_request_id.is_(None))
                    .where(
                        ReclaimCandidate.media_type == MediaType.SERIES,
                        _is_series_scope(ReclaimCandidate),
                    )
                    .where(ReclaimCandidate.id.notin_(preserve_candidate_ids))
                ),
            )
            candidates_removed += del_result.rowcount or 0

        if season_rules:
            s_cr, s_up, s_rm = await _process_series_seasons(
                db,
                season_rules,
                commit=False,
                preserve_candidate_ids=preserve_candidate_ids,
                created_candidates=created_candidates,
            )
            candidates_created += s_cr
            candidates_updated += s_up
            candidates_removed += s_rm
        else:
            del_result = cast(
                CursorResult[Any],
                await db.execute(
                    delete(ReclaimCandidate)
                    .where(ReclaimCandidate.delete_request_id.is_(None))
                    .where(
                        ReclaimCandidate.media_type == MediaType.SERIES,
                        _is_season_scope(ReclaimCandidate),
                    )
                    .where(ReclaimCandidate.id.notin_(preserve_candidate_ids))
                ),
            )
            candidates_removed += del_result.rowcount or 0

        if episode_rules:
            e_cr, e_up, e_rm = await _process_series_episodes(
                db,
                episode_rules,
                commit=False,
                preserve_candidate_ids=preserve_candidate_ids,
                created_candidates=created_candidates,
            )
            candidates_created += e_cr
            candidates_updated += e_up
            candidates_removed += e_rm
        else:
            del_result = cast(
                CursorResult[Any],
                await db.execute(
                    delete(ReclaimCandidate)
                    .where(ReclaimCandidate.delete_request_id.is_(None))
                    .where(
                        ReclaimCandidate.media_type == MediaType.SERIES,
                        _is_episode_scope(ReclaimCandidate),
                    )
                    .where(ReclaimCandidate.id.notin_(preserve_candidate_ids))
                ),
            )
            candidates_removed += del_result.rowcount or 0

        spike_postponed = await _postpone_candidate_spike(
            db, existing_candidate_ids, candidates_created
        )
        lifecycle_event_ids = await reconcile_candidate_schedule_events(db)
        if created_candidate_ids is not None and created_candidates:
            created_candidate_ids.extend(
                candidate.id
                for candidate in created_candidates
                if (
                    candidate.movie_id,
                    candidate.series_id,
                    candidate.season_id,
                    candidate.episode_id,
                )
                not in existing_notification_targets
            )
        await db.commit()
        for lifecycle_event_id in lifecycle_event_ids:
            await enqueue_event_deliveries(lifecycle_event_id)

        if spike_postponed:
            try:
                await notify_admins(
                    notification_type=NotificationType.ADMIN_MESSAGE,
                    title="Unusual number of new cleanup candidates",
                    message=(
                        f"The cleanup scan added {candidates_created} candidates "
                        f"(there were {len(existing_candidate_ids)} before). "
                        f"Auto-delete for the new ones is postponed "
                        f"{CANDIDATE_SPIKE_POSTPONE_DAYS} days. Check that watch "
                        "data synced correctly before they become eligible."
                    ),
                    context={
                        "created": candidates_created,
                        "existing": len(existing_candidate_ids),
                        "postponed": spike_postponed,
                    },
                )
            except Exception as notify_error:
                LOG.error(
                    f"Failed to notify admins about candidate spike: {notify_error}"
                )

        if seerr_skipped_rules:
            try:
                await notify_admins(
                    notification_type=NotificationType.ADMIN_MESSAGE,
                    title="Seerr rules skipped during cleanup scan",
                    message=(
                        f"Skipped {seerr_skipped_rules} Seerr dependent rule(s) for "
                        "this cleanup run because Seerr request data could not be "
                        "refreshed."
                    ),
                    context={"reason": seerr_skip_reason},
                )
            except Exception as notify_error:
                LOG.error(
                    f"Failed to notify admins about skipped Seerr rules: {notify_error}"
                )

        try:
            await _sync_leaving_soon_collections(db)
        except Exception as e:
            LOG.warning(f"Leaving Soon collection sync failed: {e}")

        LOG.info(
            f"Cleanup scan completed: {candidates_created} new candidates, "
            f"{candidates_updated} updated, {candidates_removed} removed"
        )

        return candidates_created, candidates_updated, candidates_removed
    except Exception:
        await db.rollback()
        raise


async def _process_media(
    db: AsyncSession,
    rules: list[ReclaimRule],
    media_type: MediaType,
    *,
    commit: bool = True,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """
    Process movies or series against cleanup rules.

    Returns (created_count, updated_count, removed_count)
    """
    if media_type is MediaType.MOVIE:
        return await _process_movie_versions(
            db,
            rules,
            commit=commit,
            preserve_candidate_ids=preserve_candidate_ids,
            created_candidates=created_candidates,
        )

    availability = RulePreviewMatchMetadata()
    records = await _collect_series_candidate_records(
        db, rules, preview_metadata=availability
    )
    return await _sync_series_candidates(
        db,
        records,
        commit=commit,
        availability=availability,
        preserve_candidate_ids=preserve_candidate_ids,
        created_candidates=created_candidates,
    )


async def _collect_series_candidate_records(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preview_metadata: RulePreviewMatchMetadata | None = None,
    exclude_favorites: bool = True,
    exclude_protected: bool = True,
    target_ids: set[int] | None = None,
) -> list[MatchedCandidateRecord]:
    """Evaluate whole series rules without mutating persisted candidates."""
    (
        favorites_enabled,
        favorites_all_users,
        favorites_usernames,
    ) = await _load_favorites_policy(db)
    favorite_tmdb_ids = (
        await _load_favorite_tmdb_ids(
            db,
            media_type=MediaType.SERIES,
            protect_all_users=favorites_all_users,
            usernames=favorites_usernames,
        )
        if favorites_enabled and exclude_favorites
        else set()
    )

    # get all media items
    query_options = [selectinload(Series.service_refs)]
    needs_episodes = _rules_use_season_episode_watch_fields(rules)
    if needs_episodes or _rules_use_field(rules, "series.library_season_count"):
        season_loader = selectinload(Series.seasons)
        if needs_episodes:
            # `series.fully_watched` counts episodes, and the relationships are
            # lazy="noload", so without this the seasons look empty rather than
            # raising and every series would read as unknown.
            season_loader = season_loader.selectinload(Season.episodes)
        query_options.append(season_loader)
    query = (
        select(Series)
        .where(
            Series.removed_at.is_(None),
            # A series only qualifies on the strength of a season that still
            # holds media. A folder outlives its last episode, so requiring a
            # path alone would keep flagging an emptied show that has no space
            # left to reclaim. Mirrors _season_holds_media.
            Series.seasons.any(
                and_(
                    Season.path.is_not(None),
                    func.trim(Season.path) != "",
                    or_(
                        Season.episode_count > 0,
                        Season.size > 0,
                    ),
                )
            ),
        )
        .options(*query_options)
    )
    if target_ids is not None:
        if not target_ids:
            return []
        query = query.where(Series.id.in_(target_ids))
    result = await db.execute(query)
    media_items = result.scalars().all()
    if preview_metadata is not None:
        preview_metadata.source_media_count += len(media_items)

    LOG.info(f"Processing {len(media_items)} {MediaType.SERIES.value} items")

    # fetch all protected items for this media type to skip them
    protected_ids: set[int | None] = set()
    if exclude_protected:
        now = datetime.now(UTC)
        protected_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                ProtectedMedia.series_id.isnot(None),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_ids = {b.series_id for b in protected_result.scalars().all()}

    LOG.info(
        f"Found {len(protected_ids)} protected {MediaType.SERIES.value} items to skip"
    )

    records: list[MatchedCandidateRecord] = []

    for item in media_items:
        if favorite_tmdb_ids and item.tmdb_id in favorite_tmdb_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_favorites_count += 1
            LOG.info(
                f"Skipping favorite series: {item.title} (TMDB ID: {item.tmdb_id})"
            )
            continue
        # skip protected items
        if item.id in protected_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_protected_count += 1
            continue

        # evaluate all rules against this item
        matched_rules: list[int] = []
        matched_criteria: dict[str, Any] = {}
        reasons: list[dict[str, Any]] = []

        for rule in rules:
            if _evaluate_movie_rule(item, rule, matched_criteria, reasons):
                matched_rules.append(rule.id)
                continue
            unknown = _record_unavailable_candidate_rule(
                preview_metadata,
                rule,
                target_scope=TARGET_SERIES,
                target_id=item.id,
                series=item,
            )
            if (
                unknown
                and preview_metadata is not None
                and _rule_uses_season_episode_watch_fields(rule)
            ):
                _record_unavailable_series_inventory(preview_metadata, item)

        if not matched_rules:
            continue

        records.append(
            MatchedCandidateRecord(
                media_type=MediaType.SERIES,
                series_id=item.id,
                matched_rule_ids=matched_rules,
                matched_criteria=matched_criteria,
                reason=_rule_reason_text(reasons),
                reason_data=reasons,
                estimated_space_bytes=item.size if item.size else None,
            )
        )

    return records


REFLAG_LOOKBACK_DAYS = 14


async def _warn_on_reflagged_media(
    db: AsyncSession,
    media_type: MediaType,
    media_ids: Collection[int],
) -> None:
    """Log targets that came straight back after Reclaimerr acted on them.

    A target re-flagged days after a reclaim action is normally a delete the
    media server never learned about: it keeps serving the item, the next sync
    re-imports it, and the scan flags it again - as a *new* candidate row, so
    its review period restarts from zero and automatic deletion never fires.
    Nothing here changes behavior; it just makes that loop visible in the log.
    """
    if not media_ids:
        return
    model = Movie if media_type is MediaType.MOVIE else Series
    media_rows = (
        await db.execute(
            select(model.id, model.title, model.tmdb_id).where(
                model.id.in_(list(media_ids))
            )
        )
    ).all()
    tmdb_ids = {tmdb_id for _id, _title, tmdb_id in media_rows if tmdb_id is not None}
    if not tmdb_ids:
        return

    now = datetime.now(UTC)
    # ReclaimHistory.created_at is stored naive UTC
    cutoff = now.replace(tzinfo=None) - timedelta(days=REFLAG_LOOKBACK_DAYS)
    history_rows = (
        await db.execute(
            select(
                ReclaimHistory.tmdb_id,
                ReclaimHistory.name,
                ReclaimHistory.action,
                ReclaimHistory.created_at,
            )
            .where(
                ReclaimHistory.media_type == media_type,
                ReclaimHistory.tmdb_id.in_(list(tmdb_ids)),
                ReclaimHistory.created_at.is_not(None),
                ReclaimHistory.created_at >= cutoff,
            )
            .order_by(ReclaimHistory.created_at.desc())
        )
    ).all()
    if not history_rows:
        return

    latest: dict[int, tuple[str | None, str, datetime]] = {}
    for tmdb_id, name, action, acted_at in history_rows:
        if tmdb_id is not None and tmdb_id not in latest:
            latest[tmdb_id] = (name, action, acted_at)

    for _id, title, tmdb_id in media_rows:
        entry = latest.get(tmdb_id) if tmdb_id is not None else None
        if entry is None:
            continue
        name, action, acted_at = entry
        hours = max(0, int((now - ensure_utc(acted_at)).total_seconds() // 3600))
        LOG.warning(
            f"Re-flagged '{title}' {hours}h after Reclaimerr "
            f"{action or 'deleted'} '{name or title}' - this is a new candidate, "
            "so its review period restarts from now. The media server most "
            "likely still lists media Reclaimerr already removed."
        )


def _add_scan_candidate(
    db: AsyncSession,
    record: MatchedCandidateRecord,
    created_candidates: list[ReclaimCandidate] | None,
) -> None:
    candidate = ReclaimCandidate(
        media_type=record.media_type,
        movie_id=record.movie_id,
        movie_version_id=record.movie_version_id,
        series_id=record.series_id,
        season_id=record.season_id,
        episode_id=record.episode_id,
        matched_rule_ids=record.matched_rule_ids,
        matched_criteria=record.matched_criteria,
        reason=record.reason,
        reason_data=record.reason_data,
        estimated_space_bytes=record.estimated_space_bytes,
    )
    db.add(candidate)
    if created_candidates is not None:
        created_candidates.append(candidate)


async def _sync_series_candidates(
    db: AsyncSession,
    records: list[MatchedCandidateRecord],
    *,
    commit: bool = True,
    availability: RulePreviewMatchMetadata | None = None,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Synchronize series candidates with the database."""
    result = await db.execute(
        select(ReclaimCandidate)
        .where(ReclaimCandidate.delete_request_id.is_(None))
        .where(
            ReclaimCandidate.media_type == MediaType.SERIES,
            _is_series_scope(ReclaimCandidate),
        )
    )
    existing_candidates = result.scalars().all()
    preserved = _preserve_unavailable_candidates(
        existing_candidates, availability, preserve_candidate_ids
    )
    candidate_lookup = {
        candidate.series_id: candidate
        for candidate in existing_candidates
        if candidate.series_id is not None
    }
    matched_item_ids = {
        record.series_id for record in records if record.series_id is not None
    }

    candidates_created = 0
    candidates_updated = 0
    created_media_ids: set[int] = set()
    for record in records:
        if record.series_id is None:
            continue
        existing = candidate_lookup.get(record.series_id)
        if existing and existing.id in preserved:
            continue
        if existing:
            existing.matched_rule_ids = record.matched_rule_ids
            existing.matched_criteria = record.matched_criteria
            existing.reason = record.reason
            existing.reason_data = record.reason_data
            existing.estimated_space_bytes = record.estimated_space_bytes
            existing.updated_at = datetime.now(UTC)
            candidates_updated += 1
        else:
            _add_scan_candidate(db, record, created_candidates)
            candidates_created += 1
            if record.series_id is not None:
                created_media_ids.add(record.series_id)

    stale_candidates = [
        candidate
        for series_id, candidate in candidate_lookup.items()
        if series_id not in matched_item_ids and candidate.id not in preserved
    ]
    candidates_removed = len(stale_candidates)
    for candidate in stale_candidates:
        await db.delete(candidate)

    if (
        candidates_created > 0
        or candidates_updated > 0
        or candidates_removed > 0
        or preserved
    ):
        if commit:
            await db.commit()
        else:
            await db.flush()

    await _warn_on_reflagged_media(db, MediaType.SERIES, created_media_ids)

    return candidates_created, candidates_updated, candidates_removed


async def _process_movie_versions(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    commit: bool = True,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Evaluate movie rules at movie-version granularity."""
    availability = RulePreviewMatchMetadata()
    records = await _collect_movie_version_candidate_records(
        db, rules, preview_metadata=availability
    )
    return await _sync_movie_version_candidates(
        db,
        records,
        commit=commit,
        availability=availability,
        preserve_candidate_ids=preserve_candidate_ids,
        created_candidates=created_candidates,
    )


async def _collect_movie_version_candidate_records(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preview_metadata: RulePreviewMatchMetadata | None = None,
    exclude_favorites: bool = True,
    exclude_protected: bool = True,
    target_ids: set[int] | None = None,
) -> list[MatchedCandidateRecord]:
    """Evaluate movie-version rules without mutating persisted candidates."""
    (
        favorites_enabled,
        favorites_all_users,
        favorites_usernames,
    ) = await _load_favorites_policy(db)
    favorite_tmdb_ids = (
        await _load_favorite_tmdb_ids(
            db,
            media_type=MediaType.MOVIE,
            protect_all_users=favorites_all_users,
            usernames=favorites_usernames,
        )
        if favorites_enabled and exclude_favorites
        else set()
    )
    query = (
        select(Movie)
        .where(Movie.removed_at.is_(None))
        .options(selectinload(Movie.versions))
    )
    if target_ids is not None:
        if not target_ids:
            return []
        query = query.where(
            Movie.id.in_(
                select(MovieVersion.movie_id).where(MovieVersion.id.in_(target_ids))
            )
        )
    result = await db.execute(query)
    movies = result.scalars().all()
    if preview_metadata is not None:
        preview_metadata.source_media_count += len(movies)
    LOG.info(f"Processing {len(movies)} movie items at version granularity")

    protected_rows: list[ProtectedMedia] = []
    if exclude_protected:
        now = datetime.now(UTC)
        protected_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.MOVIE,
                ProtectedMedia.movie_id.isnot(None),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_rows = list(protected_result.scalars().all())
    protected_movie_ids = {
        p.movie_id
        for p in protected_rows
        if p.movie_id is not None and p.movie_version_id is None
    }
    protected_version_ids = {
        p.movie_version_id for p in protected_rows if p.movie_version_id is not None
    }
    LOG.info(
        f"Found {len(protected_movie_ids)} protected movies and "
        f"{len(protected_version_ids)} protected movie versions to skip"
    )

    records: list[MatchedCandidateRecord] = []

    for movie in movies:
        if favorite_tmdb_ids and movie.tmdb_id in favorite_tmdb_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_favorites_count += 1
            LOG.info(
                f"Skipping favorite movie: {movie.title} (TMDB ID: {movie.tmdb_id})"
            )
            continue
        if movie.id in protected_movie_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_protected_count += 1
            continue
        if not movie.versions:
            continue

        for version in movie.versions:
            if target_ids is not None and version.id not in target_ids:
                continue
            if version.id in protected_version_ids:
                continue

            matched_rules: list[int] = []
            matched_criteria: dict[str, Any] = {}
            reasons: list[dict[str, Any]] = []

            for rule in rules:
                if _evaluate_movie_version_rule(
                    movie, version, rule, matched_criteria, reasons
                ):
                    matched_rules.append(rule.id)
                elif version.size or movie.size:
                    _record_unavailable_candidate_rule(
                        preview_metadata,
                        rule,
                        target_scope=TARGET_MOVIE_VERSION,
                        target_id=version.id,
                        movie=movie,
                        version=version,
                    )

            if not matched_rules:
                continue

            candidate_size = (
                version.size if version.size and version.size > 0 else movie.size
            )
            records.append(
                MatchedCandidateRecord(
                    media_type=MediaType.MOVIE,
                    movie_id=movie.id,
                    movie_version_id=version.id,
                    matched_rule_ids=matched_rules,
                    matched_criteria=matched_criteria,
                    reason=_rule_reason_text(reasons),
                    reason_data=reasons,
                    estimated_space_bytes=candidate_size if candidate_size else None,
                )
            )

    return records


async def _sync_movie_version_candidates(
    db: AsyncSession,
    records: list[MatchedCandidateRecord],
    *,
    commit: bool = True,
    availability: RulePreviewMatchMetadata | None = None,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Synchronize movie version candidates with the database."""
    pending = (await db.scalars(select(CandidateResyncIdentity))).all()
    pending_movie_ids = {identity.movie_id for identity in pending}
    records = [record for record in records if record.movie_id not in pending_movie_ids]
    existing_result = await db.execute(
        select(ReclaimCandidate)
        .where(ReclaimCandidate.delete_request_id.is_(None))
        .where(ReclaimCandidate.media_type == MediaType.MOVIE)
        .where(
            ReclaimCandidate.id.notin_(identity.candidate_id for identity in pending)
        )
    )
    existing_candidates = existing_result.scalars().all()
    preserved = _preserve_unavailable_candidates(
        existing_candidates, availability, preserve_candidate_ids
    )
    version_candidate_lookup: dict[int, ReclaimCandidate] = {
        candidate.movie_version_id: candidate
        for candidate in existing_candidates
        if candidate.movie_version_id is not None
    }
    legacy_movie_candidates = [
        candidate
        for candidate in existing_candidates
        if candidate.movie_version_id is None and candidate.id not in preserved
    ]

    matched_version_ids = {
        record.movie_version_id
        for record in records
        if record.movie_version_id is not None
    }

    candidates_created = 0
    candidates_updated = 0
    created_media_ids: set[int] = set()
    for record in records:
        if record.movie_version_id is None or record.movie_id is None:
            continue
        existing = version_candidate_lookup.get(record.movie_version_id)
        if existing and existing.id in preserved:
            continue
        if existing:
            existing.matched_rule_ids = record.matched_rule_ids
            existing.matched_criteria = record.matched_criteria
            existing.reason = record.reason
            existing.reason_data = record.reason_data
            existing.estimated_space_bytes = record.estimated_space_bytes
            existing.movie_id = record.movie_id
            existing.updated_at = datetime.now(UTC)
            candidates_updated += 1
        else:
            _add_scan_candidate(db, record, created_candidates)
            candidates_created += 1
            if record.movie_id is not None:
                created_media_ids.add(record.movie_id)

    stale_version_candidates = [
        candidate
        for version_id, candidate in version_candidate_lookup.items()
        if version_id not in matched_version_ids and candidate.id not in preserved
    ]
    candidates_removed = len(stale_version_candidates) + len(legacy_movie_candidates)
    for candidate in stale_version_candidates:
        await db.delete(candidate)
    for candidate in legacy_movie_candidates:
        await db.delete(candidate)

    if (
        candidates_created > 0
        or candidates_updated > 0
        or candidates_removed > 0
        or preserved
    ):
        if commit:
            await db.commit()
        else:
            await db.flush()

    await _warn_on_reflagged_media(db, MediaType.MOVIE, created_media_ids)

    return candidates_created, candidates_updated, candidates_removed


async def _process_series_seasons(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    commit: bool = True,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Evaluate each series' seasons against rules and create/update season-level candidates.

    Returns (created_count, updated_count, removed_count).
    """
    availability = RulePreviewMatchMetadata()
    records = await _collect_season_candidate_records(
        db, rules, preview_metadata=availability
    )
    return await _sync_season_candidates(
        db,
        records,
        commit=commit,
        availability=availability,
        preserve_candidate_ids=preserve_candidate_ids,
        created_candidates=created_candidates,
    )


async def _process_series_episodes(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    commit: bool = True,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Evaluate each series' episodes against rules and create/update episode-level candidates.

    Returns (created_count, updated_count, removed_count).
    """
    availability = RulePreviewMatchMetadata()
    records = await _collect_episode_candidate_records(
        db, rules, preview_metadata=availability
    )
    return await _sync_episode_candidates(
        db,
        records,
        commit=commit,
        availability=availability,
        preserve_candidate_ids=preserve_candidate_ids,
        created_candidates=created_candidates,
    )


async def _collect_season_candidate_records(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preview_metadata: RulePreviewMatchMetadata | None = None,
    exclude_favorites: bool = True,
    exclude_protected: bool = True,
    target_ids: set[int] | None = None,
) -> list[MatchedCandidateRecord]:
    """Evaluate season rules without mutating persisted candidates."""
    include_episodes = _rules_use_season_episode_watch_fields(rules)
    (
        favorites_enabled,
        favorites_all_users,
        favorites_usernames,
    ) = await _load_favorites_policy(db)
    favorite_tmdb_ids = (
        await _load_favorite_tmdb_ids(
            db,
            media_type=MediaType.SERIES,
            protect_all_users=favorites_all_users,
            usernames=favorites_usernames,
        )
        if favorites_enabled and exclude_favorites
        else set()
    )

    # load all non-deleted series with their seasons and service refs
    season_loader = selectinload(Series.seasons)
    if include_episodes:
        season_loader = season_loader.selectinload(Season.episodes)
    query = (
        select(Series)
        .where(Series.removed_at.is_(None))
        .options(selectinload(Series.service_refs), season_loader)
    )
    if target_ids is not None:
        if not target_ids:
            return []
        query = query.where(
            Series.id.in_(select(Season.series_id).where(Season.id.in_(target_ids)))
        )
    result = await db.execute(query)
    all_series = result.scalars().all()
    if preview_metadata is not None:
        preview_metadata.source_media_count += len(all_series)

    if not all_series:
        return []

    # whole-series protection also covers every season of that series
    protected_series_ids: set[int | None] = set()
    protected_season_ids: set[int | None] = set()
    if exclude_protected:
        now = datetime.now(UTC)
        protected_series_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                ProtectedMedia.series_id.isnot(None),
                _is_series_scope(ProtectedMedia),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_series_ids = {
            b.series_id for b in protected_series_result.scalars().all()
        }

        protected_season_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                _is_season_scope(ProtectedMedia),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_season_ids = {
            b.season_id for b in protected_season_result.scalars().all()
        }

    matches: list[tuple[Series, Season, MatchedCandidateRecord]] = []

    for series in all_series:
        if favorite_tmdb_ids and series.tmdb_id in favorite_tmdb_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_favorites_count += 1
            LOG.info(
                f"Skipping favorite series: {series.title} (TMDB ID: {series.tmdb_id})"
            )
            continue
        if not series.seasons:
            continue
        if series.id in protected_series_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_protected_count += 1
            continue

        for season in series.seasons:
            if target_ids is not None and season.id not in target_ids:
                continue
            if not _has_media_path(season.path):
                continue
            if not _season_holds_media(season):
                continue
            if season.id in protected_season_ids:
                continue

            matched_rules: list[int] = []
            matched_criteria: dict[str, Any] = {}
            reasons: list[dict[str, Any]] = []

            for rule in rules:
                if _evaluate_rule_for_season(
                    series, season, rule, matched_criteria, reasons
                ):
                    matched_rules.append(rule.id)
                    continue
                unknown = bool(season.size) and _record_unavailable_candidate_rule(
                    preview_metadata,
                    rule,
                    target_scope=TARGET_SEASON,
                    target_id=season.id,
                    series=series,
                    season=season,
                )
                if (
                    unknown
                    and preview_metadata is not None
                    and _rule_uses_season_episode_watch_fields(rule)
                ):
                    _record_unavailable_season_inventory(
                        preview_metadata, series, season
                    )

            if not matched_rules:
                continue

            matches.append(
                (
                    series,
                    season,
                    MatchedCandidateRecord(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        season_id=season.id,
                        matched_rule_ids=matched_rules,
                        matched_criteria=matched_criteria,
                        reason=_rule_reason_text(reasons),
                        reason_data=reasons,
                        estimated_space_bytes=season.size if season.size else None,
                    ),
                )
            )

    return await _filter_removed_season_copies(db, matches, rules)


async def _filter_removed_season_copies(
    db: AsyncSession,
    matches: list[tuple[Series, Season, MatchedCandidateRecord]],
    rules: list[ReclaimRule],
) -> list[MatchedCandidateRecord]:
    """Use prior season removals to limit which matches need a live inventory check."""
    history_keys = {
        season.id: (series.tmdb_id, f"{series.title} S{season.season_number:02d}")
        for series, season, _ in matches
        if series.tmdb_id is not None
    }
    if not history_keys:
        return [record for _, _, record in matches]

    history = await db.execute(
        select(ReclaimHistory.tmdb_id, ReclaimHistory.name)
        .where(
            ReclaimHistory.media_type == MediaType.SERIES,
            ReclaimHistory.action.in_(("deleted", "unmonitored")),
            ReclaimHistory.tmdb_id.in_({key[0] for key in history_keys.values()}),
            ReclaimHistory.name.in_({key[1] for key in history_keys.values()}),
        )
        .distinct()
    )
    removed = set(history.tuples())
    series_ids = {
        series.id
        for series, season, _ in matches
        if history_keys.get(season.id) in removed
    }
    if not series_ids:
        return [record for _, _, record in matches]

    path_mappings = (
        await db.scalars(select(GeneralSettings.path_mappings).limit(1))
    ).first() or []
    refs_by_series: dict[int, list[SeriesArrRef]] = defaultdict(list)
    for ref in await db.scalars(
        select(SeriesArrRef).where(SeriesArrRef.series_id.in_(series_ids))
    ):
        refs_by_series[ref.series_id].append(ref)

    rules_by_id = {rule.id: rule for rule in rules}
    records: list[MatchedCandidateRecord] = []
    for series, season, record in matches:
        if history_keys.get(season.id) in removed and await _season_targets_are_missing(
            season, record, rules_by_id, refs_by_series[series.id], path_mappings
        ):
            LOG.debug(
                f"Skipping '{series.title}' S{season.season_number:02d}: "
                "previously removed season has no files in the targeted copies"
            )
        else:
            records.append(record)
    return records


async def _sync_season_candidates(
    db: AsyncSession,
    records: list[MatchedCandidateRecord],
    *,
    commit: bool = True,
    availability: RulePreviewMatchMetadata | None = None,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Synchronize season candidates with the database."""
    existing_result = await db.execute(
        select(ReclaimCandidate)
        .where(ReclaimCandidate.delete_request_id.is_(None))
        .where(
            ReclaimCandidate.media_type == MediaType.SERIES,
            _is_season_scope(ReclaimCandidate),
        )
    )
    existing_candidates = existing_result.scalars().all()
    preserved = _preserve_unavailable_candidates(
        existing_candidates, availability, preserve_candidate_ids
    )
    season_candidate_lookup: dict[int, ReclaimCandidate] = {
        candidate.season_id: candidate
        for candidate in existing_candidates
        if candidate.season_id is not None
    }

    matched_season_ids = {
        record.season_id for record in records if record.season_id is not None
    }

    candidates_created = 0
    candidates_updated = 0
    created_media_ids: set[int] = set()
    for record in records:
        if record.season_id is None or record.series_id is None:
            continue
        existing = season_candidate_lookup.get(record.season_id)
        if existing and existing.id in preserved:
            continue

        if existing:
            existing.matched_rule_ids = record.matched_rule_ids
            existing.matched_criteria = record.matched_criteria
            existing.reason = record.reason
            existing.reason_data = record.reason_data
            existing.estimated_space_bytes = record.estimated_space_bytes
            existing.updated_at = datetime.now(UTC)
            candidates_updated += 1
        else:
            _add_scan_candidate(db, record, created_candidates)
            candidates_created += 1
            if record.series_id is not None:
                created_media_ids.add(record.series_id)

    stale_candidates = [
        candidate
        for season_id, candidate in season_candidate_lookup.items()
        if season_id not in matched_season_ids and candidate.id not in preserved
    ]
    candidates_removed = len(stale_candidates)
    for candidate in stale_candidates:
        await db.delete(candidate)

    if (
        candidates_created > 0
        or candidates_updated > 0
        or candidates_removed > 0
        or preserved
    ):
        if commit:
            await db.commit()
        else:
            await db.flush()

    await _warn_on_reflagged_media(db, MediaType.SERIES, created_media_ids)

    return candidates_created, candidates_updated, candidates_removed


async def _collect_episode_candidate_records(
    db: AsyncSession,
    rules: list[ReclaimRule],
    *,
    preview_metadata: RulePreviewMatchMetadata | None = None,
    exclude_favorites: bool = True,
    exclude_protected: bool = True,
    target_ids: set[int] | None = None,
) -> list[MatchedCandidateRecord]:
    """Evaluate episode rules without mutating persisted candidates."""
    (
        favorites_enabled,
        favorites_all_users,
        favorites_usernames,
    ) = await _load_favorites_policy(db)
    favorite_tmdb_ids = (
        await _load_favorite_tmdb_ids(
            db,
            media_type=MediaType.SERIES,
            protect_all_users=favorites_all_users,
            usernames=favorites_usernames,
        )
        if favorites_enabled and exclude_favorites
        else set()
    )

    query = (
        select(Series)
        .where(Series.removed_at.is_(None))
        .options(
            selectinload(Series.service_refs),
            selectinload(Series.seasons).selectinload(Season.episodes),
        )
    )
    if target_ids is not None:
        if not target_ids:
            return []
        query = query.where(
            Series.id.in_(
                select(Season.series_id)
                .join(Episode, Episode.season_id == Season.id)
                .where(Episode.id.in_(target_ids))
            )
        )
    result = await db.execute(query)
    all_series = result.scalars().all()
    if preview_metadata is not None:
        preview_metadata.source_media_count += len(all_series)

    if not all_series:
        return []

    protected_series_ids: set[int | None] = set()
    protected_season_ids: set[int | None] = set()
    protected_episode_ids: set[int | None] = set()
    if exclude_protected:
        now = datetime.now(UTC)
        protected_series_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                ProtectedMedia.series_id.isnot(None),
                _is_series_scope(ProtectedMedia),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_series_ids = {
            b.series_id for b in protected_series_result.scalars().all()
        }

        protected_season_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                _is_season_scope(ProtectedMedia),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_season_ids = {
            b.season_id for b in protected_season_result.scalars().all()
        }

        protected_episode_result = await db.execute(
            select(ProtectedMedia).where(
                ProtectedMedia.media_type == MediaType.SERIES,
                _is_episode_scope(ProtectedMedia),
                or_(
                    ProtectedMedia.permanent.is_(True),
                    ProtectedMedia.expires_at.is_(None),
                    ProtectedMedia.expires_at > now,
                ),
            )
        )
        protected_episode_ids = {
            b.episode_id for b in protected_episode_result.scalars().all()
        }
        file_peers = await _episode_file_peers(db, [s.id for s in all_series])
        protected_episode_ids.update(
            peer
            for episode_id in list(protected_episode_ids)
            if episode_id is not None
            for peer in file_peers.get(episode_id, set())
        )

    records: list[MatchedCandidateRecord] = []

    for series in all_series:
        if favorite_tmdb_ids and series.tmdb_id in favorite_tmdb_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_favorites_count += 1
            LOG.info(
                f"Skipping favorite series: {series.title} (TMDB ID: {series.tmdb_id})"
            )
            continue
        if not series.seasons:
            continue
        if series.id in protected_series_ids:
            if preview_metadata is not None:
                preview_metadata.skipped_protected_count += 1
            continue

        for season in series.seasons:
            if season.id in protected_season_ids:
                continue
            if not season.episodes:
                continue

            for episode in season.episodes:
                if target_ids is not None and episode.id not in target_ids:
                    continue
                if not _has_media_path(episode.path):
                    continue
                if episode.id in protected_episode_ids:
                    continue

                matched_rules: list[int] = []
                matched_criteria: dict[str, Any] = {}
                reasons: list[dict[str, Any]] = []

                for rule in rules:
                    if _evaluate_rule_for_episode(
                        series, season, episode, rule, matched_criteria, reasons
                    ):
                        matched_rules.append(rule.id)
                        continue
                    unknown = _record_unavailable_candidate_rule(
                        preview_metadata,
                        rule,
                        target_scope=TARGET_EPISODE,
                        target_id=episode.id,
                        series=series,
                        season=season,
                        episode=episode,
                    )
                    if (
                        unknown
                        and preview_metadata is not None
                        and _rule_uses_season_episode_watch_fields(rule)
                    ):
                        _record_unavailable_season_inventory(
                            preview_metadata, series, season
                        )

                if not matched_rules:
                    continue

                records.append(
                    MatchedCandidateRecord(
                        media_type=MediaType.SERIES,
                        series_id=series.id,
                        season_id=season.id,
                        episode_id=episode.id,
                        matched_rule_ids=matched_rules,
                        matched_criteria=matched_criteria,
                        reason=_rule_reason_text(reasons),
                        reason_data=reasons,
                        estimated_space_bytes=episode.size if episode.size else None,
                    )
                )

    return records


async def _sync_episode_candidates(
    db: AsyncSession,
    records: list[MatchedCandidateRecord],
    *,
    commit: bool = True,
    availability: RulePreviewMatchMetadata | None = None,
    preserve_candidate_ids: Collection[int] = (),
    created_candidates: list[ReclaimCandidate] | None = None,
) -> tuple[int, int, int]:
    """Synchronize episode candidates with the database."""
    existing_result = await db.execute(
        select(ReclaimCandidate)
        .where(ReclaimCandidate.delete_request_id.is_(None))
        .where(
            ReclaimCandidate.media_type == MediaType.SERIES,
            _is_episode_scope(ReclaimCandidate),
        )
    )
    existing_candidates = existing_result.scalars().all()
    preserved = _preserve_unavailable_candidates(
        existing_candidates, availability, preserve_candidate_ids
    )
    episode_candidate_lookup: dict[int, ReclaimCandidate] = {
        candidate.episode_id: candidate
        for candidate in existing_candidates
        if candidate.episode_id is not None
    }

    matched_episode_ids = {
        record.episode_id for record in records if record.episode_id is not None
    }

    candidates_created = 0
    candidates_updated = 0
    created_media_ids: set[int] = set()
    for record in records:
        if record.episode_id is None or record.series_id is None:
            continue
        existing = episode_candidate_lookup.get(record.episode_id)
        if existing and existing.id in preserved:
            continue

        if existing:
            existing.matched_rule_ids = record.matched_rule_ids
            existing.matched_criteria = record.matched_criteria
            existing.reason = record.reason
            existing.reason_data = record.reason_data
            existing.estimated_space_bytes = record.estimated_space_bytes
            existing.updated_at = datetime.now(UTC)
            candidates_updated += 1
        else:
            _add_scan_candidate(db, record, created_candidates)
            candidates_created += 1
            if record.series_id is not None:
                created_media_ids.add(record.series_id)

    stale_candidates = [
        candidate
        for episode_id, candidate in episode_candidate_lookup.items()
        if episode_id not in matched_episode_ids and candidate.id not in preserved
    ]
    candidates_removed = len(stale_candidates)
    for candidate in stale_candidates:
        await db.delete(candidate)

    if (
        candidates_created > 0
        or candidates_updated > 0
        or candidates_removed > 0
        or preserved
    ):
        if commit:
            await db.commit()
        else:
            await db.flush()

    await _warn_on_reflagged_media(db, MediaType.SERIES, created_media_ids)

    return candidates_created, candidates_updated, candidates_removed


def _append_rule_reason(
    reasons: list[dict[str, Any]],
    *,
    rule: ReclaimRule,
    target_scope: str,
    conditions: list[dict[str, Any]],
    season_label: str | None = None,
) -> None:
    """Append normalized reason data for a matched rule."""
    if not conditions:
        return

    label = rule.name if not season_label else f"{rule.name} ({season_label})"
    summary = ", ".join(
        str(condition.get("display", "")).strip()
        for condition in conditions
        if isinstance(condition, dict) and str(condition.get("display", "")).strip()
    )
    text = f"{label}: {summary}" if summary else label
    reasons.append(
        {
            "rule_id": rule.id,
            "rule_name": rule.name,
            "target_scope": target_scope,
            "season_label": season_label,
            "conditions": conditions,
            "text": text,
        }
    )


def _rule_reason_text(reasons: list[dict[str, Any]]) -> str:
    """Generate a human-readable text summary of rule reasons."""
    tokens = [
        str(part.get("text", "")).strip() for part in reasons if isinstance(part, dict)
    ]
    tokens = [token for token in tokens if token]
    return " | ".join(tokens) if tokens else "Matched cleanup rule"


def _evaluate_movie_rule(
    item: Movie | Series,
    rule: ReclaimRule,
    matched_criteria: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Evaluate a whole-series rule, or any movie version for direct tests."""
    if isinstance(item, Movie):
        if normalize_rule_target(rule) != TARGET_MOVIE_VERSION:
            return False
        for version in item.versions:
            if _evaluate_movie_version_rule(
                item, version, rule, matched_criteria, reasons
            ):
                return True
        return False

    if normalize_rule_target(rule) != TARGET_SERIES:
        return False

    matched, criteria, rule_reasons = evaluate_advanced_rule(
        rule, target_scope=TARGET_SERIES, series=item
    )
    if not matched:
        return False
    matched_criteria.update(criteria)
    _append_rule_reason(
        reasons,
        rule=rule,
        target_scope=TARGET_SERIES,
        conditions=rule_reasons,
    )
    return True


def _evaluate_movie_version_rule(
    movie: Movie,
    version: MovieVersion,
    rule: ReclaimRule,
    matched_criteria: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Evaluate a movie rule against a single movie version candidate."""
    if normalize_rule_target(rule) != TARGET_MOVIE_VERSION:
        return False

    effective_size = version.size if version.size and version.size > 0 else movie.size
    if not effective_size or effective_size == 0:
        return False

    matched, criteria, rule_reasons = evaluate_advanced_rule(
        rule, target_scope=TARGET_MOVIE_VERSION, movie=movie, version=version
    )
    if not matched:
        return False
    matched_criteria.update(criteria)
    matched_criteria["media_version_id"] = version.id
    matched_criteria["movie_id"] = movie.id
    _append_rule_reason(
        reasons,
        rule=rule,
        target_scope=TARGET_MOVIE_VERSION,
        conditions=rule_reasons,
    )
    return True


def _evaluate_rule_for_season(
    series: Series,
    season: Season,
    rule: ReclaimRule,
    matched_criteria: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Evaluate a rule against a specific season of a series."""
    if normalize_rule_target(rule) != TARGET_SEASON:
        return False

    if not season.size or season.size == 0:
        return False

    label = f"S{season.season_number:02d}"
    matched, criteria, rule_reasons = evaluate_advanced_rule(
        rule, target_scope=TARGET_SEASON, series=series, season=season
    )
    if not matched:
        return False
    matched_criteria.update(criteria)
    _append_rule_reason(
        reasons,
        rule=rule,
        target_scope=TARGET_SEASON,
        conditions=rule_reasons,
        season_label=label,
    )
    return True


def _record_unavailable_season_inventory(
    metadata: RulePreviewMatchMetadata,
    series: Series,
    season: Season,
) -> None:
    """Record one preview-scoped season with unavailable Sonarr inventory."""
    key = (series.id, season.id)
    if key in metadata.season_inventory_unavailable_keys:
        return
    metadata.season_inventory_unavailable_keys.add(key)
    metadata.season_inventory_unavailable_count = len(
        metadata.season_inventory_unavailable_keys
    )
    if len(metadata.season_inventory_unavailable_examples) < 5:
        metadata.season_inventory_unavailable_examples.append(
            f"{series.title} S{season.season_number:02d}"
        )


def _record_unavailable_series_inventory(
    metadata: RulePreviewMatchMetadata,
    series: Series,
) -> None:
    """Record one preview-scoped series with unavailable Sonarr inventory.

    Shares the season counters because it is the same missing data and the same
    fix, and the example strings stay distinguishable: a season reads
    "Title S01" while a whole series is just "Title". Season ids start at 1, so
    0 cannot collide with a season key.
    """
    key = (series.id, 0)
    if key in metadata.season_inventory_unavailable_keys:
        return
    metadata.season_inventory_unavailable_keys.add(key)
    metadata.season_inventory_unavailable_count = len(
        metadata.season_inventory_unavailable_keys
    )
    if len(metadata.season_inventory_unavailable_examples) < 5:
        metadata.season_inventory_unavailable_examples.append(series.title)


def _evaluate_rule_for_episode(
    series: Series,
    season: Season,
    episode: Episode,
    rule: ReclaimRule,
    matched_criteria: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> bool:
    """Evaluate a rule against a specific episode of a series."""
    if normalize_rule_target(rule) != TARGET_EPISODE:
        return False

    label = f"S{season.season_number:02d}E{episode.episode_number:02d}"
    matched, criteria, rule_reasons = evaluate_advanced_rule(
        rule,
        target_scope=TARGET_EPISODE,
        series=series,
        season=season,
        episode=episode,
    )
    if not matched:
        return False
    matched_criteria.update(criteria)
    _append_rule_reason(
        reasons,
        rule=rule,
        target_scope=TARGET_EPISODE,
        conditions=rule_reasons,
        season_label=label,
    )
    return True


async def tag_cleanup_candidates() -> None:
    """Serialize tag reconciliation with other candidate workflows."""
    async with candidate_workflow_lock:
        await _tag_cleanup_candidates_unlocked()


async def _tag_cleanup_candidates_unlocked() -> None:
    """Sync rule scoped rec-* tags for cleanup candidates in Radarr/Sonarr."""
    # check if services are configured before doing any work
    if not service_manager.radarr and not service_manager.sonarr:
        LOG.debug("Neither Radarr nor Sonarr configured, skipping tag sync")
        return

    LOG.info("Starting rule scoped cleanup candidate tagging")

    async with track_task_execution(Task.TAG_CLEANUP_CANDIDATES):
        try:
            movies_tagged, movies_untagged = await _sync_rule_radarr_tags()
            series_tagged, series_untagged = await _sync_rule_sonarr_tags()

            LOG.info(
                f"Tag sync completed: Movies ({movies_tagged} tagged, {movies_untagged} untagged), "
                f"Series ({series_tagged} tagged, {series_untagged} untagged)"
            )

        except Exception as e:
            LOG.error(f"Error syncing cleanup tags: {e}", exc_info=True)
            raise


async def reconcile_candidate_arr_tags(context: str) -> None:
    """Re-sync rule scoped rec-* tags after the candidate set changed.

    Managed tags mirror current candidacy, so an item that stops being a
    candidate has to lose its tag right away instead of keeping it until the
    next scheduled tag sync. Best effort: a tagging failure never fails the
    work that triggered the reconciliation.
    """
    if not service_manager.radarr and not service_manager.sonarr:
        return

    try:
        movies_tagged, movies_untagged = await _sync_rule_radarr_tags()
        series_tagged, series_untagged = await _sync_rule_sonarr_tags()
    except Exception as e:
        LOG.warning(f"Tag reconciliation after {context} failed: {e}")
        return

    message = (
        f"Tag reconciliation after {context}: "
        f"Movies ({movies_tagged} tagged, {movies_untagged} untagged), "
        f"Series ({series_tagged} tagged, {series_untagged} untagged)"
    )
    if movies_tagged or movies_untagged or series_tagged or series_untagged:
        LOG.info(message)
    else:
        LOG.debug(message)


# tag labels Reclaimerr writes itself. "rec-" is what rules produce today,
# "reclaimerr" covers tags left by older releases.
MANAGED_ARR_TAG_PREFIXES = ("rec-", "reclaimerr")


def _is_managed_arr_tag(label: str) -> bool:
    """Whether an arr tag belongs to Reclaimerr rather than to the user."""
    lowered = label.lower()
    return any(lowered.startswith(prefix) for prefix in MANAGED_ARR_TAG_PREFIXES)


async def drop_managed_arr_tags_for_media(
    db: AsyncSession,
    *,
    media_type: MediaType,
    movie_id: int | None = None,
    series_id: int | None = None,
) -> None:
    """Strip managed tags one item no longer earns, without a full tag sync.

    ``reconcile_candidate_arr_tags`` walks every item in every arr, which is far
    too much work to do inside a request. Protecting a single title still has to
    take its tag away immediately, so this asks the arr about that one item and
    removes only the managed tags no remaining candidate for it still expects.

    Must be called after the candidate rows have been committed, since what the
    item still expects is read back from them. Best effort: an arr that cannot
    be reached is logged and leaves the tag for the next full reconciliation.
    """
    if not service_manager.radarr and not service_manager.sonarr:
        return

    if media_type is MediaType.MOVIE:
        if movie_id is None:
            return
        service: Literal["radarr", "sonarr"] = "radarr"
        clients = service_manager.radarr_clients()
        if not clients and service_manager.radarr:
            clients = {0: service_manager.radarr}
        ref_rows = (
            await db.scalars(
                select(MovieArrRef).where(MovieArrRef.movie_id == movie_id)
            )
        ).all()
        matched_rule_id_rows = (
            await db.execute(
                select(ReclaimCandidate.matched_rule_ids).where(
                    ReclaimCandidate.media_type == MediaType.MOVIE,
                    ReclaimCandidate.movie_id == movie_id,
                )
            )
        ).scalars()
    else:
        if series_id is None:
            return
        service = "sonarr"
        clients = service_manager.sonarr_clients()
        if not clients and service_manager.sonarr:
            clients = {0: service_manager.sonarr}
        ref_rows = (
            await db.scalars(
                select(SeriesArrRef).where(SeriesArrRef.series_id == series_id)
            )
        ).all()
        matched_rule_id_rows = (
            await db.execute(
                select(ReclaimCandidate.matched_rule_ids).where(
                    ReclaimCandidate.media_type == MediaType.SERIES,
                    ReclaimCandidate.series_id == series_id,
                )
            )
        ).scalars()

    if not clients or not ref_rows:
        return

    rules = (
        (await db.execute(select(ReclaimRule).where(ReclaimRule.enabled == True)))
        .scalars()
        .all()
    )
    rules_by_id = {rule.id: rule for rule in rules}

    # a candidate under another scope (another season, another movie version)
    # can still earn the same tag, so keep what any survivor expects
    expected_by_config: dict[int, set[str]] = {}
    for matched_rule_ids in matched_rule_id_rows:
        for rule_id in matched_rule_ids or []:
            rule = rules_by_id.get(rule_id)
            if rule is None:
                continue
            tag = _managed_tag_for_rule(rule)
            if not tag:
                continue
            for config_id in _rule_arr_config_ids(rule, service):
                expected_by_config.setdefault(config_id, set()).add(tag)

    tags_changed = False
    for ref in ref_rows:
        config_id = ref.service_config_id
        arr_item_id = (
            ref.arr_movie_id if isinstance(ref, MovieArrRef) else ref.arr_series_id
        )
        client = clients.get(config_id)
        if client is None or arr_item_id is None:
            continue
        expected = expected_by_config.get(config_id, set())
        try:
            # ``clients`` only ever holds the one service's clients, so the
            # branch already picked by ``media_type`` names the right type
            if media_type is MediaType.MOVIE:
                item = await cast(RadarrClient, client).get_movie(arr_item_id)
            else:
                item = await cast(SonarrClient, client).get_series(arr_item_id)
            item_tag_ids = set(getattr(item, "tags", None) or [])
            labels_by_id = (
                {tag.id: tag.label for tag in await client.get_tags()}
                if item_tag_ids
                else {}
            )
            stale = [
                (tag_id, label)
                for tag_id in item_tag_ids
                if (label := labels_by_id.get(tag_id)) is not None
                and _is_managed_arr_tag(label)
                and label.lower() not in expected
            ]
            for tag_id, label in stale:
                if media_type is MediaType.MOVIE:
                    await cast(RadarrClient, client).remove_tag_from_movies(
                        [arr_item_id], tag_id
                    )
                else:
                    await cast(SonarrClient, client).remove_tag_from_series(
                        [arr_item_id], tag_id
                    )
                item_tag_ids.discard(tag_id)
                LOG.info(
                    f"Removed tag '{label}' from {service} item {arr_item_id} "
                    "that is no longer a cleanup candidate"
                )
            tags = sorted(
                {
                    labels_by_id[tag_id]
                    for tag_id in item_tag_ids
                    if tag_id in labels_by_id
                }
            )
            if ref.arr_tags != tags:
                ref.arr_tags = tags
                tags_changed = True
        except Exception as e:
            LOG.warning(
                f"Could not drop managed tags for {service} item {arr_item_id} "
                f"on config {config_id}: {e}"
            )
    if tags_changed:
        await db.commit()


def _rule_action(rule: ReclaimRule) -> dict[str, Any]:
    """Get the action dictionary for a rule, or an empty dictionary if none."""
    return rule.action or {}


def _rule_arr_config_ids(
    rule: ReclaimRule, service: Literal["radarr", "sonarr"]
) -> set[int]:
    """Return the explicitly selected ARR configs for one rule."""
    return set(get_arr_service_config_ids(_rule_action(rule), service))


def _candidate_arr_config_ids(
    candidate: ReclaimCandidate | MatchedCandidateRecord,
    rules: Mapping[int, ReclaimRule],
    service: Literal["radarr", "sonarr"],
) -> set[int] | None:
    """Return configs eligible for a candidate, or None for automatic routing.

    Empty/unset targets preserve the historical behavior of routing to any
    matching active instance. When all matched rules explicitly select targets,
    their selections are combined.
    """
    excluded = _ordinary_auto_delete_exclusions.get()
    return candidate_arr_config_ids(
        (
            rules[rule_id].action
            for rule_id in candidate.matched_rule_ids or []
            if rule_id in rules and rule_id not in excluded
        ),
        candidate.matched_criteria,
        service,
    )


def _coerce_arr_delete_fallback(value: str | None) -> ArrDeleteFallback:
    if value == "remove_if_empty":
        return "remove_if_empty"
    if value == "unmonitor_only":
        return "unmonitor_only"
    return "unmonitor"


def _get_arr_action(
    candidate: "ReclaimCandidate",
    rules: dict[int, ReclaimRule],
    default_behavior: ArrDeleteFallback = "unmonitor",
) -> ArrDeleteAction:
    """Resolve ARR behavior for a candidate.

    Matched rules remain authoritative: profile changes and keeping files win,
    followed by ordinary unmonitor, monitoring, combined monitoring/exclusion,
    exclusion, and delete.
    Synthetic/no-rule candidates fall back to the global delete behavior.
    """
    matched_rules = [
        (rule_id, rules[rule_id])
        for rule_id in candidate.matched_rule_ids or []
        if rule_id in rules and rule_id not in _ordinary_auto_delete_exclusions.get()
    ]
    matched_rule_ids = [rule_id for rule_id, _rule in matched_rules]
    matched_arr_actions = {
        _rule_action(rule).get("arr_action") for _rule_id, rule in matched_rules
    }
    if ARR_ACTION_CHANGE_QUALITY_PROFILE in matched_arr_actions:
        resolved_action: ArrDeleteAction = ARR_ACTION_CHANGE_QUALITY_PROFILE
    elif "unmonitor_only" in matched_arr_actions:
        resolved_action = "unmonitor_only"
    elif "unmonitor" in matched_arr_actions:
        resolved_action = "unmonitor"
    elif ARR_ACTION_MONITOR_NEW_SEASONS in matched_arr_actions:
        resolved_action = ARR_ACTION_MONITOR_NEW_SEASONS
    elif ARR_ACTION_MONITOR_OR_EXCLUDE in matched_arr_actions:
        resolved_action = ARR_ACTION_MONITOR_OR_EXCLUDE
    elif ARR_ACTION_LIST_EXCLUSION in matched_arr_actions:
        resolved_action = ARR_ACTION_LIST_EXCLUSION
    else:
        resolved_action = "delete" if matched_rule_ids else default_behavior

    source = "matched_rule" if matched_rule_ids else "global_fallback"
    LOG.debug(
        f"Resolved ARR action for candidate {candidate.id}: {resolved_action} "
        f"(source={source}, matched_rule_ids={matched_rule_ids}, "
        f"configured_fallback={default_behavior})"
    )
    return resolved_action


def _quality_profile_target(
    matched_rule_ids: Sequence[int],
    rules: dict[int, ReclaimRule],
) -> tuple[int, bool] | None:
    """Return (profile id, trigger search) when a matched rule asks for a swap.

    When several matched rules ask for a profile change, the lowest rule id
    wins, so the outcome does not depend on dictionary ordering.
    """
    for rule_id in sorted(
        set(matched_rule_ids) - _ordinary_auto_delete_exclusions.get()
    ):
        rule = rules.get(rule_id)
        if rule is None:
            continue
        action = _rule_action(rule)
        if action.get("arr_action") != ARR_ACTION_CHANGE_QUALITY_PROFILE:
            continue
        profile_id = action.get("quality_profile_id")
        if not isinstance(profile_id, int) or isinstance(profile_id, bool):
            continue
        if profile_id <= 0:
            continue
        return profile_id, action.get("trigger_search") is not False
    return None


def _matched_rule_ids_should_move_instead_of_delete(
    matched_rule_ids: Sequence[int],
    rules: dict[int, ReclaimRule],
) -> bool:
    """Return True when any matched rule ID chooses move over delete."""
    for rule_id in matched_rule_ids:
        if rule_id in _ordinary_auto_delete_exclusions.get():
            continue
        rule = rules.get(rule_id)
        if (
            rule is not None
            and _rule_action(rule).get("move_instead_of_delete") is True
        ):
            return True
    return False


def _managed_tag_for_rule(rule: ReclaimRule) -> str | None:
    """Determine the rec-* tag to manage for a given rule, or None if no tagging."""
    action = _rule_action(rule)
    if action.get("tag_enabled", True) is False:
        return None
    tag = str(action.get("arr_tag") or "").strip().lower()
    if not tag:
        return None
    return tag if tag.startswith("rec-") else f"rec-{tag}"


def _merge_arr_action(
    current: ArrDeleteAction | None,
    candidate_action: ArrDeleteAction,
) -> ArrDeleteAction:
    """Merge multiple candidate actions for the same parent media.

    Precedence is strict, most conservative (files kept) to least:
    1. ``change_quality_profile`` wins - nothing is removed or unmonitored
    2. ``unmonitor_only`` wins - files are never touched
    3. ``unmonitor`` wins over conditional new-season monitoring
    4. monitoring wins over combined monitoring/exclusion, then exclusion
    5. exclusions retain the entry and win over delete
    6. explicit rule ``delete`` beats fallback ``remove_if_empty``
    """
    if (
        current == ARR_ACTION_CHANGE_QUALITY_PROFILE
        or candidate_action == ARR_ACTION_CHANGE_QUALITY_PROFILE
    ):
        return ARR_ACTION_CHANGE_QUALITY_PROFILE
    if current == "unmonitor_only" or candidate_action == "unmonitor_only":
        return "unmonitor_only"
    if current == "unmonitor" or candidate_action == "unmonitor":
        return "unmonitor"
    if ARR_ACTION_MONITOR_NEW_SEASONS in (current, candidate_action):
        return ARR_ACTION_MONITOR_NEW_SEASONS
    for action in (ARR_ACTION_MONITOR_OR_EXCLUDE, ARR_ACTION_LIST_EXCLUSION):
        if action in (current, candidate_action):
            return action
    if current == "delete" or candidate_action == "delete":
        return "delete"
    return "remove_if_empty"


async def _sync_rule_radarr_tags() -> tuple[int, int]:
    """Synchronize Radarr tags for cleanup candidates."""
    if not service_manager.radarr:
        return 0, 0

    clients = service_manager.radarr_clients()
    if not clients and service_manager.radarr:
        clients = {0: service_manager.radarr}

    async with async_db() as db:
        rules = {
            rule.id: rule
            for rule in (
                await db.execute(select(ReclaimRule).where(ReclaimRule.enabled == True))
            )
            .scalars()
            .all()
        }
        candidate_rows = (
            await db.execute(
                select(
                    ReclaimCandidate,
                    Movie.id,
                    MovieArrRef.service_config_id,
                    MovieArrRef.arr_movie_id,
                    Movie.tmdb_id,
                )
                .join(Movie, Movie.id == ReclaimCandidate.movie_id)
                .outerjoin(MovieArrRef, MovieArrRef.movie_id == Movie.id)
                .where(ReclaimCandidate.media_type == MediaType.MOVIE)
            )
        ).all()

    by_config: dict[int, dict[str, set[int]]] = {}
    fallback_tmdb: dict[int, set[tuple[str, int]]] = {}
    for candidate, _movie_id, ref_config_id, arr_movie_id, tmdb_id in candidate_rows:
        for rule_id in candidate.matched_rule_ids or []:
            rule = rules.get(rule_id)
            if not rule:
                continue
            tag = _managed_tag_for_rule(rule)
            config_ids = _rule_arr_config_ids(rule, "radarr")
            if not tag or not config_ids:
                continue
            for config_id in config_ids:
                if ref_config_id == config_id and arr_movie_id is not None:
                    by_config.setdefault(config_id, {}).setdefault(tag, set()).add(
                        arr_movie_id
                    )
                elif tmdb_id:
                    fallback_tmdb.setdefault(config_id, set()).add((tag, tmdb_id))

    total_tagged = 0
    total_untagged = 0
    reconciled_tags = {}
    for config_id, client in clients.items():
        expected = by_config.get(config_id, {})
        all_movies = await client.get_all_movies()
        tmdb_to_id = {movie.tmdb_id: movie.id for movie in all_movies if movie.tmdb_id}
        for tag, tmdb_id in fallback_tmdb.get(config_id, set()):
            resolved = tmdb_to_id.get(tmdb_id)
            if resolved is not None:
                expected.setdefault(tag, set()).add(resolved)
        tagged, untagged, tags_by_arr_id = await _sync_expected_arr_tags(
            client=client,
            items_by_id={movie.id: movie for movie in all_movies},
            expected_by_tag=expected,
            add_tag=client.add_tag_to_movies,
            remove_tag=client.remove_tag_from_movies,
            label="Radarr",
        )
        total_tagged += tagged
        total_untagged += untagged
        reconciled_tags[config_id] = (tmdb_to_id, tags_by_arr_id)
    await _cache_reconciled_arr_tags(Movie, Service.RADARR, reconciled_tags)
    return total_tagged, total_untagged


async def _sync_rule_sonarr_tags() -> tuple[int, int]:
    """Synchronize Sonarr tags for cleanup candidates."""
    if not service_manager.sonarr:
        return 0, 0

    clients = service_manager.sonarr_clients()
    if not clients and service_manager.sonarr:
        clients = {0: service_manager.sonarr}

    async with async_db() as db:
        rules = {
            rule.id: rule
            for rule in (
                await db.execute(select(ReclaimRule).where(ReclaimRule.enabled == True))
            )
            .scalars()
            .all()
        }
        candidate_rows = (
            await db.execute(
                select(
                    ReclaimCandidate,
                    Series.id,
                    SeriesArrRef.service_config_id,
                    SeriesArrRef.arr_series_id,
                    Series.tmdb_id,
                )
                .join(Series, Series.id == ReclaimCandidate.series_id)
                .outerjoin(SeriesArrRef, SeriesArrRef.series_id == Series.id)
                .where(ReclaimCandidate.media_type == MediaType.SERIES)
            )
        ).all()

    by_config: dict[int, dict[str, set[int]]] = {}
    fallback_tmdb: dict[int, set[tuple[str, int]]] = {}
    for candidate, _series_id, ref_config_id, arr_series_id, tmdb_id in candidate_rows:
        for rule_id in candidate.matched_rule_ids or []:
            rule = rules.get(rule_id)
            if not rule:
                continue
            tag = _managed_tag_for_rule(rule)
            config_ids = _rule_arr_config_ids(rule, "sonarr")
            if not tag or not config_ids:
                continue
            for config_id in config_ids:
                if ref_config_id == config_id and arr_series_id is not None:
                    by_config.setdefault(config_id, {}).setdefault(tag, set()).add(
                        arr_series_id
                    )
                elif tmdb_id:
                    fallback_tmdb.setdefault(config_id, set()).add((tag, int(tmdb_id)))

    total_tagged = 0
    total_untagged = 0
    reconciled_tags = {}
    for config_id, client in clients.items():
        expected = by_config.get(config_id, {})
        all_series = await client.get_all_series()
        tmdb_to_id = {
            series.tmdb_id: series.id for series in all_series if series.tmdb_id
        }
        for tag, tmdb_id in fallback_tmdb.get(config_id, set()):
            resolved = tmdb_to_id.get(tmdb_id)
            if resolved is not None:
                expected.setdefault(tag, set()).add(resolved)
        tagged, untagged, tags_by_arr_id = await _sync_expected_arr_tags(
            client=client,
            items_by_id={series.id: series for series in all_series},
            expected_by_tag=expected,
            add_tag=client.add_tag_to_series,
            remove_tag=client.remove_tag_from_series,
            label="Sonarr",
        )
        total_tagged += tagged
        total_untagged += untagged
        reconciled_tags[config_id] = (tmdb_to_id, tags_by_arr_id)
    await _cache_reconciled_arr_tags(Series, Service.SONARR, reconciled_tags)
    return total_tagged, total_untagged


async def _cache_reconciled_arr_tags(
    model: type[Movie] | type[Series],
    service: Service,
    snapshots: Mapping[int, tuple[dict[int, int], dict[int, set[str]]]],
) -> None:
    """Cache per-instance tags and mirror managed tags on the media rows."""
    tags_by_tmdb: dict[int, set[str]] = {}
    for tmdb_to_id, tags_by_arr_id in snapshots.values():
        for tmdb_id, arr_id in tmdb_to_id.items():
            tags_by_tmdb.setdefault(tmdb_id, set()).update(
                tag.lower()
                for tag in tags_by_arr_id.get(arr_id, ())
                if _is_managed_arr_tag(tag)
            )

    if not snapshots:
        return

    async with async_db() as db:
        ref_model = MovieArrRef if service is Service.RADARR else SeriesArrRef
        refs = await db.stream_scalars(
            select(ref_model)
            .where(ref_model.service_config_id.in_(snapshots))
            .execution_options(yield_per=1000)
        )
        async for ref in refs:
            arr_id = (
                ref.arr_movie_id if isinstance(ref, MovieArrRef) else ref.arr_series_id
            )
            tags = sorted(snapshots[ref.service_config_id][1].get(arr_id, ()))
            if ref.arr_tags != tags:
                ref.arr_tags = tags

        # A configured instance may have failed to initialize. Its tags still
        # contribute to the cached union, so refresh only from a complete set.
        missing_config = await db.scalar(
            select(ServiceConfig.id)
            .where(
                ServiceConfig.enabled.is_(True),
                ServiceConfig.service_type == service,
                ServiceConfig.id.notin_(snapshots),
            )
            .limit(1)
        )
        if missing_config is not None or not tags_by_tmdb:
            await db.commit()
            return

        items = await db.stream_scalars(
            select(model)
            .where(model.removed_at.is_(None))
            .options(load_only(model.tmdb_id, model.arr_tags))
            .execution_options(yield_per=1000)
        )
        async for item in items:
            managed_tags = tags_by_tmdb.get(item.tmdb_id)
            if managed_tags is None:
                continue
            current = set(item.arr_tags or [])
            reconciled = {tag for tag in current if not _is_managed_arr_tag(tag)}
            reconciled.update(managed_tags)
            if current != reconciled:
                item.arr_tags = sorted(reconciled)
        await db.commit()


async def _sync_expected_arr_tags(
    *,
    client: Any,
    items_by_id: dict[int, object],
    expected_by_tag: dict[str, set[int]],
    add_tag: Callable[[list[int], int], Awaitable[Any]],
    remove_tag: Callable[[list[int], int], Awaitable[Any]],
    label: str,
) -> tuple[int, int, dict[int, set[str]]]:
    """Reconcile managed tags and return counts and the resulting tag labels."""
    tags = await client.get_tags()
    labels_by_id = {tag.id: tag.label for tag in tags}
    tags_by_arr_id = {
        item_id: {
            labels_by_id[tag_id]
            for tag_id in getattr(item, "tags", None) or []
            if tag_id in labels_by_id
        }
        for item_id, item in items_by_id.items()
    }
    active_labels = set(expected_by_tag)
    tag_by_label = {tag.label.lower(): tag for tag in tags}
    managed_stale_tags = [
        tag
        for tag in tags
        if _is_managed_arr_tag(tag.label) and tag.label.lower() not in active_labels
    ]

    tagged_count = 0
    untagged_count = 0

    for tag_label, expected_ids in expected_by_tag.items():
        tag = tag_by_label.get(tag_label) or await client.get_or_create_tag(tag_label)
        tag_by_label[tag_label] = tag
        to_add = [
            item_id
            for item_id in expected_ids
            if item_id in items_by_id
            and tag.id not in getattr(items_by_id[item_id], "tags", [])
        ]
        if to_add:
            await add_tag(to_add, tag.id)
            for item_id in to_add:
                tags_by_arr_id[item_id].add(tag.label)
            tagged_count += len(to_add)
            LOG.info(f"Tagged {len(to_add)} {label} item(s) with {tag_label}")

    for stale_tag in managed_stale_tags:
        to_remove = [
            item_id
            for item_id, item in items_by_id.items()
            if stale_tag.id in getattr(item, "tags", [])
        ]
        if to_remove:
            await remove_tag(to_remove, stale_tag.id)
            for item_id in to_remove:
                tags_by_arr_id[item_id].discard(stale_tag.label)
            untagged_count += len(to_remove)
            LOG.info(
                f"Removed stale managed tag '{stale_tag.label}' from {len(to_remove)} {label} item(s)"
            )

    for tag_label, tag in tag_by_label.items():
        if not _is_managed_arr_tag(tag_label) or tag_label not in active_labels:
            continue
        expected_ids = expected_by_tag.get(tag_label, set())
        to_remove = [
            item_id
            for item_id, item in items_by_id.items()
            if item_id not in expected_ids and tag.id in getattr(item, "tags", [])
        ]
        if to_remove:
            await remove_tag(to_remove, tag.id)
            for item_id in to_remove:
                tags_by_arr_id[item_id].discard(tag.label)
            untagged_count += len(to_remove)
            LOG.info(
                f"Removed tag '{tag.label}' from {len(to_remove)} non-candidate {label} item(s)"
            )

    return tagged_count, untagged_count, tags_by_arr_id


# NOT USING THIS YET BUT RE-WRITE IT WHEN WE AUTOMATE FULL DELETIONS IF NEEDED
# async def delete_cleanup_candidates() -> None:
#     """Deletes all cleanup candidates from their respective services.

#     Deletion is based purely on ReclaimCandidate records in the database.
#     Tags are optional visual indicators only and do not affect deletion.

#     Deletion priority:
#     1. Use Radarr (movies) or Sonarr (series) if item has radarr_id/sonarr_id
#     2. Fall back to Media Server deletion (Jellyfin/Emby/Plex) if no radarr_id/sonarr_id but media_refs
#     exist for that service

#     After deletion, resets the request in Seerr and marks item as removed in database.
#     """
#     LOG.info("Starting cleanup candidate deletion")

#     async with track_task_execution(Task.DELETE_CLEANUP_CANDIDATES):
#         try:
#             movies_deleted = 0
#             series_deleted = 0
#             season_deleted = 0

#             # process movies
#             if (
#                 service_manager.radarr
#                 or service_manager.jellyfin
#                 or service_manager.emby
#                 or service_manager.plex
#             ):
#                 movies_deleted = await _delete_movie_candidates()

#             # process series
#             if (
#                 service_manager.sonarr
#                 or service_manager.jellyfin
#                 or service_manager.emby
#                 or service_manager.plex
#             ):
#                 series_deleted = await _delete_series_candidates()
#                 season_deleted = await _delete_season_candidates()

#             LOG.info(
#                 f"Deletion completed: {movies_deleted} movies, "
#                 f"{series_deleted} whole series, {season_deleted} season(s) removed"
#             )

#         except Exception as e:
#             LOG.error(f"Error deleting cleanup candidates: {e}", exc_info=True)
#             raise


@dataclass
class _PressureDispatch:
    policy: StoragePressurePolicy
    initial_disk: PressureDisk
    target: PressureTarget
    authorizing_rules: dict[int, str]
    run: PressureRun | None = None
    before_delete: PressureDisk | None = None


_current_pressure_dispatch: ContextVar[_PressureDispatch | None] = ContextVar(
    "storage_pressure_dispatch", default=None
)


class _PressureTargetReached(Exception):
    def __init__(self, disk: PressureDisk) -> None:
        self.disk = disk


class _PressureTargetIneligible(Exception):
    """A hold or review period changed after the target was selected."""


class _PressureDispatchAborted(Exception):
    def __init__(self, reason: Literal["stopped_by_admin", "rule_changed"]) -> None:
        super().__init__(reason)
        self.reason = reason


async def _prepare_pressure_target(
    db: AsyncSession,
    candidate_id: int,
    policy: StoragePressurePolicy,
    disk: PressureDisk,
    authorizing_rules: Collection[int],
) -> PressureTarget | None:
    candidate = await db.get(ReclaimCandidate, candidate_id)
    if candidate is None or candidate.delete_request_id is not None:
        return None
    favorites_enabled, all_users, usernames = await _load_favorites_policy(db)
    if favorites_enabled:
        ready, _ = await _ensure_favorites_snapshot_if_enabled(db)
        if not ready:
            raise PressureUnavailable("Favorite protections could not be refreshed")
        filter_favorites = (
            _filter_movie_candidates_by_favorites
            if candidate.media_type is MediaType.MOVIE
            else _filter_series_candidates_by_favorites
        )
        allowed, _ = await filter_favorites(
            db, [candidate], protect_all_users=all_users, usernames=usernames
        )
        if not allowed:
            return None
    rules = {
        rule.id: rule
        for rule in (
            await db.scalars(
                select(ReclaimRule).where(
                    ReclaimRule.id.in_(candidate.matched_rule_ids or [])
                )
            )
        ).all()
    }
    authorizing = {
        rule_id: rule
        for rule_id, rule in rules.items()
        if rule_id in authorizing_rules
        and rule.enabled
        and supported_pressure_rule(rule)
    }
    if not authorizing:
        return None
    if _get_arr_action(
        candidate, rules
    ) != "delete" or _matched_rule_ids_should_move_instead_of_delete(
        candidate.matched_rule_ids, rules
    ):
        return None
    service: Literal["radarr", "sonarr"] = (
        "radarr" if candidate.media_type is MediaType.MOVIE else "sonarr"
    )
    settings_row = await db.scalar(select(GeneralSettings).limit(1))
    return await plan_pressure_target(
        db,
        candidate,
        policy,
        disk,
        _candidate_arr_config_ids(candidate, authorizing, service),
        list(settings_row.path_mappings or []) if settings_row else [],
    )


async def _storage_pressure_order(
    policy: StoragePressurePolicy, disk: PressureDisk, *, run: PressureRun | None = None
) -> tuple[list[PressureTarget], int]:
    rule_ids = set(policy.rule_ids)
    media_type = {
        "radarr": MediaType.MOVIE,
        "sonarr": MediaType.SERIES,
    }.get(policy.source.service_type)
    eligible_ids, _, _ = await _select_auto_delete_eligible_candidate_ids(
        pressure_rules=rule_ids,
        media_type=media_type,
        pressure_review=policy.review_days > 0,
    )
    revalidation = await _revalidate_auto_delete_candidate_ids(
        eligible_ids, pressure_rules=rule_ids
    )
    unavailable = 0
    targets = []
    async with async_db() as db:
        guard = await PlaybackGuard.load(db)
        for candidate_id in [
            *revalidation.candidate_ids,
            *sorted(revalidation.unavailable_ids),
        ]:
            if run is not None and run.stop_requested:
                break
            try:
                missing_rule_data = candidate_id in revalidation.unavailable_ids
                target = await _prepare_pressure_target(
                    db,
                    candidate_id,
                    policy,
                    disk,
                    rule_ids
                    if missing_rule_data
                    else revalidation.authorizing_rules[candidate_id],
                )
                if target is None:
                    continue
                if missing_rule_data:
                    unavailable += 1
                    continue
                candidate = await db.get(ReclaimCandidate, candidate_id)
                if candidate is None:
                    continue
                playback_target = await candidate_playback_target(db, candidate)
                guard.expand_local_target(playback_target, moving=False)
                await guard.check(playback_target)
                targets.append(target)
            except PlaybackDeferred as exc:
                unavailable += int(exc.detail.code == "playback_unavailable")
            except PressureOutsideFilesystem:
                continue
            except Exception as exc:
                unavailable += 1
                LOG.debug(
                    f"Storage pressure candidate {candidate_id} could not be verified: {exc}"
                )
    targets.sort(key=lambda target: (target.imported_at, target.candidate_id))
    return targets, unavailable


async def preview_storage_pressure(policy: StoragePressurePolicy) -> dict[str, Any]:
    async with candidate_workflow_lock:
        disk = await read_pressure_disk(policy.source)
        targets, unavailable = await _storage_pressure_order(policy, disk)
    return {
        "free_bytes": disk.free,
        "total_bytes": disk.total,
        "below_start_threshold": disk.value(policy.unit) < policy.start,
        "estimated_bytes": sum(
            file.size for target in targets for file in target.files
        ),
        "unverified": unavailable,
        "candidates": [target.preview() for target in targets],
    }


async def _measure_pressure_disk(
    policy: StoragePressurePolicy, initial: PressureDisk
) -> PressureDisk:
    try:
        disk = await read_pressure_disk(policy.source)
    except Exception as exc:
        raise PressureUnavailable(
            "The selected filesystem could not be measured"
        ) from exc
    if not initial.same_filesystem(disk):
        raise PressureUnavailable("The selected filesystem changed during cleanup")
    return disk


async def _run_storage_pressure(
    policy: StoragePressurePolicy, control: PressureRun | None = None
) -> dict[str, Any]:
    run: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "before_free_bytes": None,
        "after_free_bytes": None,
        "deleted": 0,
        "unverified": 0,
    }
    try:
        initial = await read_pressure_disk(policy.source)
    except Exception as exc:
        LOG.warning(f"Storage pressure cleanup could not measure its filesystem: {exc}")
        if policy.review_days:
            await _save_pressure_review(policy)
        return {**run, "reason": "disk_unavailable"}
    run.update(before_free_bytes=initial.free, after_free_bytes=initial.free)
    if policy.unit == "gib" and policy.target > initial.total / GIB:
        if policy.review_days:
            await _save_pressure_review(policy)
        return {**run, "reason": "target_exceeds_capacity"}
    if initial.value(policy.unit) >= policy.start:
        if policy.review_days:
            await _save_pressure_review(policy)
        return {**run, "reason": "above_start_threshold"}

    if control is not None and control.stop_requested:
        return {**run, "reason": "stopped_by_admin"}
    targets, run["unverified"] = await _storage_pressure_order(
        policy, initial, run=control
    )
    if control is not None and control.stop_requested:
        return {**run, "reason": "stopped_by_admin"}
    if run["unverified"]:
        if policy.review_days:
            await _save_pressure_review(policy)
        return {**run, "reason": "queue_unverified"}
    review = (
        await _save_pressure_review(policy, initial, targets)
        if policy.review_days
        else {}
    )
    for index, target in enumerate(targets):
        if control is not None and control.stop_requested:
            return {**run, "reason": "stopped_by_admin"}
        if policy.review_days:
            entry = review.get(str(target.candidate_id))
            if entry is None:
                continue
            if ensure_utc(datetime.fromisoformat(entry["delete_at"])) > datetime.now(
                UTC
            ):
                return {**run, "reason": "waiting_for_review"}
        eligible, _, _ = await _select_auto_delete_eligible_candidate_ids(
            pressure_rules=set(policy.rule_ids),
            only_id=target.candidate_id,
            pressure_review=policy.review_days > 0,
        )
        if not eligible:
            continue
        revalidation = await _revalidate_auto_delete_candidate_ids(
            eligible,
            pressure_rules=set(policy.rule_ids),
        )
        if not revalidation.candidate_ids:
            if revalidation.playback_unavailable or revalidation.unavailable_ids:
                return {**run, "reason": "eligibility_unavailable"}
            continue
        try:
            before = await _measure_pressure_disk(policy, initial)
        except PressureUnavailable:
            return {**run, "reason": "disk_unavailable", "after_free_bytes": None}
        run["after_free_bytes"] = before.free
        if before.value(policy.unit) >= policy.target:
            if policy.review_days:
                await _save_pressure_review(policy)
            return {**run, "reason": "target_reached"}
        dispatch = _PressureDispatch(
            policy,
            initial,
            target,
            revalidation.authorizing_rules[target.candidate_id],
            control,
        )
        token = _current_pressure_dispatch.set(dispatch)
        try:
            result = await delete_specific_candidates(
                [target.candidate_id], approved_by="system:storage-pressure"
            )
        except _PressureTargetReached as exc:
            if policy.review_days:
                await _save_pressure_review(policy)
            return {
                **run,
                "reason": "target_reached",
                "after_free_bytes": exc.disk.free,
            }
        except _PressureTargetIneligible:
            continue
        except _PressureDispatchAborted as exc:
            try:
                after = await _measure_pressure_disk(policy, initial)
            except PressureUnavailable:
                after = None
            return {
                **run,
                "reason": exc.reason,
                "after_free_bytes": after.free if after is not None else None,
            }
        except PressureUnavailable as exc:
            LOG.warning(f"Storage pressure cleanup stopped: {exc}")
            return {**run, "reason": "verification_failed", "after_free_bytes": None}
        except Exception as exc:
            LOG.warning(
                f"Storage pressure deletion outcome could not be verified: {exc}"
            )
            return {**run, "reason": "deletion_unverified", "after_free_bytes": None}
        finally:
            _current_pressure_dispatch.reset(token)
        if target.candidate_id in result.deferrals:
            detail = result.deferrals[target.candidate_id]
            if (
                detail.get("completed_steps")
                or detail.get("code") == "playback_unavailable"
            ):
                return {**run, "reason": "deletion_deferred", "after_free_bytes": None}
            continue
        if result.succeeded != 1 or result.failed:
            return {**run, "reason": "deletion_unverified", "after_free_bytes": None}
        run["deleted"] += 1
        before = dispatch.before_delete or before

        # Give delayed frees a bounded chance to show up before doing more work.
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(1)
            try:
                after = await _measure_pressure_disk(policy, initial)
            except PressureUnavailable:
                return {**run, "reason": "disk_unavailable", "after_free_bytes": None}
            run["after_free_bytes"] = after.free
            if after.value(policy.unit) >= policy.target:
                if policy.review_days:
                    await _save_pressure_review(policy)
                return {**run, "reason": "target_reached"}
            if control is not None and control.stop_requested:
                return {**run, "reason": "stopped_by_admin"}
            if after.free > before.free:
                if policy.review_days:
                    review = await _save_pressure_review(
                        policy, after, targets[index + 1 :]
                    )
                break
        else:
            return {**run, "reason": "no_space_reclaimed"}
    if control is not None and control.stop_requested:
        return {**run, "reason": "stopped_by_admin"}
    try:
        after = await _measure_pressure_disk(policy, initial)
    except PressureUnavailable:
        return {**run, "reason": "disk_unavailable", "after_free_bytes": None}
    if policy.review_days and after.value(policy.unit) >= policy.target:
        await _save_pressure_review(policy)
    reason = (
        "target_reached"
        if after.value(policy.unit) >= policy.target
        else "eligible_targets_exhausted"
    )
    return {**run, "reason": reason, "after_free_bytes": after.free}


async def _save_pressure_review(
    policy: StoragePressurePolicy,
    disk: PressureDisk | None = None,
    targets: Sequence[PressureTarget] = (),
) -> dict[str, Any]:
    async with async_db() as db:
        settings_row = await db.scalar(select(GeneralSettings).limit(1))
        if settings_row is None or pressure_policy(settings_row) != policy:
            raise PressureUnavailable(
                "The storage pressure policy changed during cleanup"
            )
        previous = settings_row.storage_pressure_review or {}
        selection = (
            pressure_review_selection(
                policy, disk, targets, previous, datetime.now(UTC)
            )
            if disk
            else {}
        )
        if selection != previous:
            settings_row.storage_pressure_review = selection or None
            await db.commit()
    return selection


async def _run_storage_pressure_if_enabled() -> None:
    async with async_db() as db:
        settings_row = await db.scalar(select(GeneralSettings).limit(1))
        try:
            policy = pressure_policy(settings_row)
        except PressureUnavailable as exc:
            LOG.warning(f"Storage pressure cleanup skipped: {exc}")
            return
    if policy is None or not policy.enabled:
        return
    with track_pressure_run() as run:
        try:
            result = await _run_storage_pressure(policy, run)
        except Exception as exc:
            LOG.error(f"Storage pressure cleanup failed: {exc}", exc_info=True)
            result = {
                "started_at": datetime.now(UTC).isoformat(),
                "reason": "cleanup_failed",
            }
        async with async_db() as db:
            settings_row = await db.scalar(select(GeneralSettings).limit(1))
            if settings_row:
                settings_row.storage_pressure_last_run = result
                if policy.review_days and result["reason"] in {
                    "cleanup_failed",
                    "disk_unavailable",
                    "eligibility_unavailable",
                    "verification_failed",
                    "rule_changed",
                    "deletion_unverified",
                }:
                    settings_row.storage_pressure_review = None
                await db.commit()
    if policy.review_days:
        await _reconcile_leaving_soon_after_candidate_actions()
        try:
            async with async_db() as db:
                await warn_requesters_before_deletion(db)
        except Exception as exc:
            LOG.error(f"Error sending disk-pressure review warnings: {exc}")
    LOG.info(f"Storage pressure cleanup completed: {result}")
    if result.get("deleted"):
        await reconcile_candidate_arr_tags("storage pressure cleanup")


async def delete_cleanup_candidates() -> dict[str, int]:
    """Serialize automatic deletion with other candidate workflows."""
    async with batch_cleanup_removal_notifications(), candidate_workflow_lock:
        recorder = AutoDeleteRecorder()
        token = current_auto_delete.set(recorder)
        try:
            result = await _delete_cleanup_candidates_unlocked()
            recorder.scan.context.update(status="completed", summary=result)
            return result
        except Exception as exc:
            recorder.scan.context.update(
                status="failed", error_category=error_category(exc)
            )
            raise
        finally:
            try:
                await persist_auto_delete_history(recorder, session_factory=async_db)
            finally:
                current_auto_delete.reset(token)


async def _delete_cleanup_candidates_unlocked() -> dict[str, int]:
    """Run ordinary retention before measuring pressure on the selected disk."""
    LOG.info("Starting automatic cleanup candidate deletion")

    async with track_task_execution(Task.DELETE_CLEANUP_CANDIDATES):
        async with async_db() as session:
            silo_main = await session.scalar(
                select(ServiceConfig.id)
                .where(
                    ServiceConfig.service_type == Service.SILO,
                    ServiceConfig.is_main.is_(True),
                    ServiceConfig.enabled.is_(True),
                )
                .limit(1)
            )
        if silo_main is not None:
            LOG.info(
                "Automatic cleanup deferred because Silo lacks full household watch state"
            )
            return {
                "eligible": 0,
                "waiting": 0,
                "skipped": 0,
                "revalidated_out": 0,
                "playback_unavailable": 0,
                "deleted": 0,
                "failed": 0,
            }
        summary = await _delete_ordinary_cleanup_candidates()
        await _run_storage_pressure_if_enabled()
        return summary


async def _delete_ordinary_cleanup_candidates() -> dict[str, int]:
    (
        eligible_ids,
        skipped_count,
        waiting_count,
    ) = await _select_auto_delete_eligible_candidate_ids()
    if not eligible_ids:
        LOG.info(
            "Automatic cleanup deletion found no eligible candidates "
            f"(waiting={waiting_count}, skipped={skipped_count})"
        )
        return {
            "eligible": 0,
            "waiting": waiting_count,
            "skipped": skipped_count,
            "revalidated_out": 0,
            "playback_unavailable": 0,
            "deleted": 0,
            "failed": 0,
            "deferred": 0,
        }

    revalidation = await _revalidate_auto_delete_candidate_ids(eligible_ids)
    eligible_ids = revalidation.candidate_ids
    skipped_count += revalidation.revalidated_out
    if revalidation.revalidated_out:
        LOG.info(
            "Auto-delete revalidation skipped "
            f"{revalidation.revalidated_out} candidate(s) whose current "
            "rule data could not authorize deletion"
        )
    if revalidation.playback_unavailable:
        LOG.warning(
            "Auto-delete revalidation found unavailable playback data for "
            f"{revalidation.playback_unavailable} target(s); affected "
            "playback rules did not authorize deletion"
        )
    if not eligible_ids:
        return {
            "eligible": 0,
            "waiting": waiting_count,
            "skipped": skipped_count,
            "revalidated_out": revalidation.revalidated_out,
            "playback_unavailable": revalidation.playback_unavailable,
            "deleted": 0,
            "failed": 0,
            "deferred": 0,
        }

    async with async_db() as db:
        exclusions = pressure_rule_ids(
            await db.scalar(select(GeneralSettings).limit(1))
        )
    token = _ordinary_auto_delete_exclusions.set(frozenset(exclusions))
    try:
        operation_result = await delete_specific_candidates(
            eligible_ids,
            approved_by="system:auto-delete",
        )
    finally:
        _ordinary_auto_delete_exclusions.reset(token)
    deleted_count, failed_count = operation_result
    deferred_count = getattr(operation_result, "deferred", 0)
    # unmonitor-only and move actions leave the item in the arr, so drop the
    # managed tag now that it is no longer a candidate
    if deleted_count:
        await reconcile_candidate_arr_tags("automatic candidate deletion")
    summary = {
        "eligible": len(eligible_ids),
        "waiting": waiting_count,
        "skipped": skipped_count,
        "revalidated_out": revalidation.revalidated_out,
        "playback_unavailable": revalidation.playback_unavailable,
        "deleted": deleted_count,
        "failed": failed_count,
        "deferred": deferred_count,
    }
    LOG.info(
        "Automatic cleanup deletion completed: "
        f"eligible={summary['eligible']}, "
        f"waiting={summary['waiting']}, "
        f"skipped={summary['skipped']}, "
        f"revalidated_out={summary['revalidated_out']}, "
        f"playback_unavailable={summary['playback_unavailable']}, "
        f"deleted={summary['deleted']}, "
        f"failed={summary['failed']}, "
        f"deferred={summary['deferred']}"
    )
    return summary


async def _drop_season_record(db: AsyncSession, season: Season) -> None:
    """Remove a season whose files are gone, with everything that points at it."""
    await db.execute(
        delete(ReclaimCandidate).where(ReclaimCandidate.season_id == season.id)
    )
    await db.execute(
        delete(ProtectionRequest).where(
            ProtectionRequest.season_id == season.id,
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    await db.execute(
        update(ProtectionRequest)
        .where(
            ProtectionRequest.season_id == season.id,
            ProtectionRequest.status != ProtectionRequestStatus.PENDING,
        )
        .values(season_id=None, episode_id=None)
    )
    await db.execute(
        delete(DeleteRequest).where(
            DeleteRequest.season_id == season.id,
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    await db.execute(
        update(DeleteRequest)
        .where(
            DeleteRequest.season_id == season.id,
            DeleteRequest.status != ProtectionRequestStatus.PENDING,
        )
        .values(season_id=None, episode_id=None)
    )
    await db.execute(
        delete(ProtectedMedia).where(ProtectedMedia.season_id == season.id)
    )
    await db.delete(season)
    await db.flush()
    await _soft_remove_series_if_empty(db, season.series_id)


async def _drop_episode_record(db: AsyncSession, episode: Episode) -> None:
    """Remove an episode whose file is gone, with everything that points at it."""
    await db.execute(
        delete(ProtectedMedia).where(ProtectedMedia.episode_id == episode.id)
    )
    await db.execute(
        delete(ProtectionRequest).where(
            ProtectionRequest.episode_id == episode.id,
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    await db.execute(
        update(ProtectionRequest)
        .where(
            ProtectionRequest.episode_id == episode.id,
            ProtectionRequest.status != ProtectionRequestStatus.PENDING,
        )
        .values(episode_id=None)
    )
    await db.execute(
        delete(DeleteRequest).where(
            DeleteRequest.episode_id == episode.id,
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    await db.execute(
        update(DeleteRequest)
        .where(
            DeleteRequest.episode_id == episode.id,
            DeleteRequest.status != ProtectionRequestStatus.PENDING,
        )
        .values(episode_id=None)
    )
    await db.delete(episode)


async def _mark_candidate_delete_failure(
    candidate_id: int, error: str, *, diagnostic_fallback: bool = False
) -> None:
    """Persist delete failure details for a candidate."""
    record_outcome(candidate_id, "failed", error=error, fallback=diagnostic_fallback)
    async with async_db() as db:
        result = await db.execute(
            select(ReclaimCandidate).where(ReclaimCandidate.id == candidate_id)
        )
        candidate = result.scalar_one_or_none()
        if candidate is None:
            return
        candidate.delete_attempts = (candidate.delete_attempts or 0) + 1
        candidate.last_delete_attempt_at = datetime.now(UTC)
        candidate.last_delete_error = (
            summarize_error_message(error, max_chars=500) or "Deletion failed"
        )
        await db.commit()


async def _add_candidate_delete_failure(candidate_id: int, error: str) -> None:
    """Record a failure without discarding one already recorded this attempt.

    A Radarr/Sonarr failure is followed by a media-server fallback; when that fails
    too, both reasons are needed to tell what went wrong. Errors are cleared at
    the start of each attempt, so an existing one belongs to this attempt and
    the attempt is not counted twice.
    """
    record_outcome(candidate_id, "failed", error=error)
    async with async_db() as db:
        candidate = await db.get(ReclaimCandidate, candidate_id)
        if candidate is None:
            return
        if not candidate.last_delete_error:
            candidate.delete_attempts = (candidate.delete_attempts or 0) + 1
            candidate.last_delete_attempt_at = datetime.now(UTC)
            combined = error
        else:
            combined = f"{candidate.last_delete_error} | then: {error}"
        candidate.last_delete_error = (
            summarize_error_message(combined, max_chars=500) or "Deletion failed"
        )
        await db.commit()


def _after_sonarr_error(sonarr_error: str | None, error: str) -> str:
    """Prefix a fallback failure with the Sonarr failure that led to it."""
    return f"Sonarr: {sonarr_error} | then: {error}" if sonarr_error else error


async def _mark_candidate_delete_failures(
    candidate_ids: Iterable[int | None], error: str
) -> None:
    """Persist the same delete failure on multiple remaining candidates."""
    unique_ids = {candidate_id for candidate_id in candidate_ids if candidate_id}
    for candidate_id in unique_ids:
        await _mark_candidate_delete_failure(candidate_id, error)


async def _mark_unexplained_delete_failures(
    candidate_ids: Iterable[int], error: str
) -> None:
    """Mark remaining candidates that did not receive a more specific error."""
    unique_ids = {candidate_id for candidate_id in candidate_ids if candidate_id}
    if not unique_ids:
        return

    async with async_db() as db:
        result = await db.execute(
            select(ReclaimCandidate.id)
            .where(ReclaimCandidate.id.in_(unique_ids))
            .where(ReclaimCandidate.last_delete_error.is_(None))
        )
        remaining_ids = [row[0] for row in result.all()]

    await _mark_candidate_delete_failures(remaining_ids, error)


async def _reset_candidate_delete_errors(candidate_ids: Iterable[int]) -> None:
    """Clear the previous attempt's error so this attempt reports its own reason.

    Without this a candidate that already failed once keeps that error forever,
    and every diagnosis that only fills in a blank error stays silent on retries.
    """
    unique_ids = {candidate_id for candidate_id in candidate_ids if candidate_id}
    if not unique_ids:
        return

    async with async_db() as db:
        await db.execute(
            update(ReclaimCandidate)
            .where(ReclaimCandidate.id.in_(unique_ids))
            .where(ReclaimCandidate.last_delete_error.isnot(None))
            .values(last_delete_error=None)
        )
        await db.commit()


async def _diagnose_unhandled_delete_failures(candidate_ids: Iterable[int]) -> None:
    """Explain, per candidate, why no scoped delete handler could act on it.

    Every scoped handler joins the candidate to its media row and skips rows the
    join drops, so a candidate pointing at a missing or tombstoned medium falls
    straight through the dispatch without any handler ever seeing it. That used
    to surface as a bare "0 processed, 1 failed" with nothing in the log, so the
    reason is resolved here and written to both the log and the candidate.
    """
    unique_ids = {candidate_id for candidate_id in candidate_ids if candidate_id}
    if not unique_ids:
        return

    generic = (
        "Candidate delete failed before a scoped handler could complete. "
        "The candidate may be stale, have an invalid scope, lack an active "
        "Arr/media-server route, or have failed in a branch without a more "
        "specific error."
    )

    async with async_db() as db:
        # only candidates with no specific error yet still need a diagnosis
        remaining_ids = [
            row[0]
            for row in (
                await db.execute(
                    select(ReclaimCandidate.id)
                    .where(ReclaimCandidate.id.in_(unique_ids))
                    .where(ReclaimCandidate.last_delete_error.is_(None))
                )
            ).all()
        ]
        if not remaining_ids:
            return

        rows = (
            await db.execute(
                select(
                    ReclaimCandidate.id,
                    ReclaimCandidate.media_type,
                    ReclaimCandidate.movie_id,
                    ReclaimCandidate.series_id,
                    ReclaimCandidate.season_id,
                    ReclaimCandidate.episode_id,
                    Movie.id,
                    Movie.title,
                    Movie.removed_at,
                    Series.id,
                    Series.title,
                    Series.removed_at,
                )
                .outerjoin(Movie, ReclaimCandidate.movie_id == Movie.id)
                .outerjoin(Series, ReclaimCandidate.series_id == Series.id)
                .where(ReclaimCandidate.id.in_(remaining_ids))
            )
        ).all()

    diagnosed: dict[int, str] = {}
    for (
        candidate_id,
        media_type,
        movie_id,
        series_id,
        season_id,
        episode_id,
        movie_row_id,
        movie_title,
        movie_removed_at,
        series_row_id,
        series_title,
        series_removed_at,
    ) in rows:
        if media_type is MediaType.MOVIE:
            label = f"movie '{movie_title or 'unknown'}'"
            if movie_id is None:
                reason = (
                    "Stale candidate: it is not linked to a movie. Re-run the "
                    "reclaim scan to rebuild candidates."
                )
            elif movie_row_id is None:
                reason = (
                    f"Stale candidate: movie id {movie_id} no longer exists in "
                    "Reclaimerr. Re-run the reclaim scan to rebuild candidates."
                )
            elif movie_removed_at is not None:
                reason = (
                    f"Stale candidate: {label} is tombstoned in Reclaimerr "
                    f"(removed_at {movie_removed_at}), so no delete handler will "
                    "touch it. Re-run a library sync and reclaim scan to clear it."
                )
            else:
                reason = generic
        else:
            scope = (
                "episode"
                if episode_id is not None
                else "season"
                if season_id is not None
                else "series"
            )
            label = f"series '{series_title or 'unknown'}' ({scope} scope)"
            if series_id is None:
                reason = (
                    "Stale candidate: it is not linked to a series. Re-run the "
                    "reclaim scan to rebuild candidates."
                )
            elif series_row_id is None:
                reason = (
                    f"Stale candidate: series id {series_id} no longer exists in "
                    "Reclaimerr. Re-run the reclaim scan to rebuild candidates."
                )
            elif series_removed_at is not None:
                reason = (
                    f"Stale candidate: {label} is tombstoned in Reclaimerr "
                    f"(removed_at {series_removed_at}), so no delete handler will "
                    "touch it. Re-run a library sync and reclaim scan to clear it."
                )
            else:
                reason = generic

        diagnosed[candidate_id] = reason
        LOG.warning(f"Candidate {candidate_id} ({label}) not deleted: {reason}")

    for candidate_id in remaining_ids:
        if candidate_id not in diagnosed:
            LOG.warning(f"Candidate {candidate_id} not deleted: {generic}")
            diagnosed[candidate_id] = generic

    for candidate_id, reason in diagnosed.items():
        await _mark_candidate_delete_failure(
            candidate_id, reason, diagnostic_fallback=True
        )


def _has_delete_route(media_type: MediaType) -> bool:
    """Whether a client capable of carrying out this delete is loaded."""
    arr = (
        service_manager.radarr
        if media_type is MediaType.MOVIE
        else service_manager.sonarr
    )
    return bool(arr or service_manager.main_media_server)


async def _mark_no_delete_route(
    candidate_ids: Iterable[int], media_type: MediaType
) -> None:
    """Record (and log) that no service is available to carry out the deletion.

    Reaching this means every client that could remove the media is missing from
    the service manager, so the delete has nowhere to go. Usually the service
    failed to initialize at startup (see the bootstrap errors in the log) or the
    config was disabled/removed since the candidate was found.
    """
    unique_ids = {candidate_id for candidate_id in candidate_ids if candidate_id}
    if not unique_ids:
        return

    arr_name = "Radarr" if media_type is MediaType.MOVIE else "Sonarr"
    error = (
        f"No delete route available: no {arr_name} instance and no main media "
        "server are initialized. Check that the service configs are enabled and "
        "look for service initialization errors in the startup log."
    )
    LOG.error(f"{error} Affected {media_type.value} candidate(s): {sorted(unique_ids)}")
    await _mark_candidate_delete_failures(unique_ids, error)


async def _load_path_mappings() -> list[dict[str, Any]]:
    """Load path mappings from GeneralSettings (returns empty list if unset)."""
    async with async_db() as db:
        result = await db.execute(select(GeneralSettings.path_mappings))
        path_mappings = result.scalars().first()
        if path_mappings:
            p_mappings: list[dict[str, Any]] = path_mappings
            return p_mappings
    return []


def _main_media_server_type() -> Service | None:
    """Return the configured main media server type based on the active client."""
    return service_manager.main_media_server_type


def _season_media_server_id(season: Season, service_type: Service | None) -> str | None:
    if service_type is Service.JELLYFIN:
        return season.jellyfin_season_id
    if service_type is Service.EMBY:
        return season.emby_season_id
    if service_type is Service.PLEX:
        return season.plex_season_rating_key
    return None


def _episode_media_server_id(
    episode: Episode, service_type: Service | None
) -> str | None:
    if service_type is Service.JELLYFIN:
        return episode.jellyfin_episode_id
    if service_type is Service.EMBY:
        return episode.emby_episode_id
    if service_type is Service.PLEX:
        return episode.plex_rating_key
    return None


def _path_is_inside_folder(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def _path_matches_arr_folder(
    path: str | None,
    arr_folder: str | None,
    path_mappings: Sequence[Mapping[str, Any]] | None,
    *,
    path_service_type: str | None = None,
    path_service_config_id: int | None = None,
    arr_service_type: str | None = None,
    arr_service_config_id: int | None = None,
) -> bool:
    path_variants = mapped_path_variants(
        path,
        path_mappings,
        service_type=path_service_type,
        service_config_id=path_service_config_id,
    )
    arr_variants = mapped_path_variants(
        arr_folder,
        path_mappings,
        service_type=arr_service_type,
        service_config_id=arr_service_config_id,
    )
    return any(
        _path_is_inside_folder(path_variant, arr_variant)
        for path_variant in path_variants
        for arr_variant in arr_variants
    )


def _expand_to_physical_siblings(
    version_ids: Iterable[int],
    version_info: Mapping[int, tuple[str | None, Service | None]],
    path_mappings: Sequence[Mapping[str, Any]] | None,
    *,
    service_config_ids: Mapping[Service, int] | None = None,
) -> set[int]:
    """Add every version row that describes the same physical file as a selected one.

    One file indexed in two media-server libraries becomes two MovieVersion rows:
    Plex hands out a separate ratingKey and Media.id per section, so only the
    service ids differ and the path is identical. A rule scoped to one library
    can therefore only ever select one of the twins, even though deleting the
    file removes both.

    Anything reasoning about *files* rather than rows has to account for that -
    the "does this delete only what was selected" proof, which would otherwise
    read the twin as collateral and refuse, and the set of rows a completed
    delete has to retire, which would otherwise leave a phantom behind. Versions
    with no path cannot be proven to be anyone's twin, so they are left alone.

    Only originally-selected versions are used as seeds. Path mapping makes
    equivalence non-transitive at the edges, and not chaining through a
    newly-added row keeps the result conservative: under-expanding makes the
    proof refuse and leaves a stale row for the next sync, while over-expanding
    would delete a file nobody selected.
    """
    selected = set(version_ids)
    seeds = [
        version_info[version_id]
        for version_id in selected
        if version_info.get(version_id) and version_info[version_id][0]
    ]
    if not seeds:
        return selected

    for other_id, (other_path, other_service) in version_info.items():
        if other_id in selected or not other_path:
            continue
        for seed_path, seed_service in seeds:
            if paths_equivalent(
                seed_path,
                other_path,
                path_mappings,
                left_service_type=seed_service.value if seed_service else None,
                left_service_config_id=(service_config_ids or {}).get(seed_service)
                if seed_service
                else None,
                right_service_type=other_service.value if other_service else None,
                right_service_config_id=(service_config_ids or {}).get(other_service)
                if other_service
                else None,
            ):
                selected.add(other_id)
                break
    return selected


def _order_series_arr_refs(
    refs: Sequence[SeriesArrRef],
    candidate_paths: Sequence[str | None],
    path_mappings: Sequence[Mapping[str, Any]] | None,
    *,
    media_service_type: Service | None,
) -> tuple[list[SeriesArrRef], set[int]]:
    """Order the Sonarr refs best-match first, and say which were proven by path.

    The proven set is what lets a caller tell "this instance owns these files"
    from "this instance was simply listed first". Acting on an unproven guess
    is how an HD/UHD pair loses the wrong copy, so callers refuse instead.
    """

    def ref_score(ref: SeriesArrRef) -> tuple[int, int]:
        if any(
            _path_matches_arr_folder(
                path,
                ref.arr_series_path,
                path_mappings,
                path_service_type=media_service_type.value
                if media_service_type
                else None,
                arr_service_type=Service.SONARR.value,
                arr_service_config_id=ref.service_config_id,
            )
            for path in candidate_paths
            if path
        ):
            return (0, ref.id or 0)
        if ref.arr_series_path:
            return (1, ref.id or 0)
        return (2, ref.id or 0)

    ordered = sorted(refs, key=ref_score)
    proven_ref_ids = {
        ref.id for ref in ordered if ref.id is not None and ref_score(ref)[0] == 0
    }
    if len(ordered) > 1 and not proven_ref_ids:
        # Nothing proved which instance owns these files. A single-instance
        # setup can still act on the only ref there is, but with more than one
        # the caller has to refuse rather than guess.
        LOG.warning(
            "No Sonarr instance could be matched to "
            f"{[p for p in candidate_paths if p]} by path across "
            f"{len(ordered)} refs. Add a path mapping, or target a Sonarr "
            "instance on the rule, to make this unambiguous."
        )
    return ordered, proven_ref_ids


def _local_sonarr_series_dir(
    ref: SeriesArrRef,
    path_mappings: list[dict[str, Any]],
) -> Path | None:
    if not ref.arr_series_path:
        return None
    series_path = Path(ref.arr_series_path)
    if series_path.is_dir():
        return series_path
    resolved = resolve_path(
        ref.arr_series_path,
        path_mappings,
        service_type=Service.SONARR.value,
        service_config_id=ref.service_config_id,
        warn_missing=False,
    )
    return resolved if resolved is not None and resolved.is_dir() else None


def _season_folder_on_disk(
    ref: SeriesArrRef,
    season_number: int,
    path_mappings: list[dict[str, Any]],
) -> bool:
    """True when this Sonarr copy's season folder still holds anything on disk."""
    series_path = _local_sonarr_series_dir(ref, path_mappings)
    if series_path is None:
        return False
    folder = find_season_folder(series_path, season_number)
    return bool(folder and folder.is_dir() and any(folder.iterdir()))


def _season_copy_is_missing_on_disk(
    ref: SeriesArrRef,
    season: Season,
    path_mappings: list[dict[str, Any]],
    media_service_type: Service | None,
) -> bool:
    """Check an accessible Sonarr directory and known media paths inside it."""
    try:
        series_path = _local_sonarr_series_dir(ref, path_mappings)
        if series_path is None:
            return False
        folder = find_season_folder(series_path, season.season_number)
        if folder is not None and any(folder.iterdir()):
            return False
        root = normalize_fpath(series_path, strip_ending_slash=True)
        for path in [season.path, *(season.episode_paths or [])]:
            for variant in mapped_path_variants(
                path,
                path_mappings,
                service_type=media_service_type.value if media_service_type else None,
            ):
                if not variant.startswith(root + "/"):
                    continue
                local_path = Path(variant)
                if local_path.is_dir():
                    if any(local_path.iterdir()):
                        return False
                elif local_path.exists():
                    return False
    except OSError:
        return False
    return True


async def _season_targets_are_missing(
    season: Season,
    record: MatchedCandidateRecord,
    rules: dict[int, ReclaimRule],
    refs: Sequence[SeriesArrRef],
    path_mappings: list[dict[str, Any]],
) -> bool:
    if any(
        _rule_action(rules[rule_id]).get("arr_action")
        in {"unmonitor_only", ARR_ACTION_CHANGE_QUALITY_PROFILE}
        for rule_id in record.matched_rule_ids
    ):
        return False

    media_service_type = _main_media_server_type()
    ordered, proven = _order_series_arr_refs(
        refs,
        [season.path, *(season.episode_paths or [])],
        path_mappings,
        media_service_type=media_service_type,
    )
    if not proven:
        return False
    allowed = _candidate_arr_config_ids(record, rules, "sonarr")
    if allowed is None:
        targets = [ref for ref in ordered if ref.id in proven]
    else:
        # The shared season can now point at the surviving copy. The rule's
        # selected Sonarr instances still determine which files it targets.
        targets = [ref for ref in ordered if ref.service_config_id in allowed]
        if {ref.service_config_id for ref in targets} != allowed:
            return False

    for ref in targets:
        client = service_manager.get_sonarr(ref.service_config_id)
        if client is None or not await asyncio.to_thread(
            _season_copy_is_missing_on_disk,
            ref,
            season,
            path_mappings,
            media_service_type,
        ):
            return False
        try:
            episodes = await client.get_episodes(
                ref.arr_series_id, season.season_number
            )
        except Exception as exc:
            LOG.debug(
                f"Could not verify season {season.season_number} on Sonarr "
                f"config {ref.service_config_id}: {type(exc).__name__}"
            )
            return False
        for episode in episodes:
            season_number = _sonarr_episode_season_number(episode)
            if season_number is None:
                return False
            if season_number != season.season_number:
                continue
            file_id = _coerce_int(episode.get("episodeFileId"))
            has_file = episode.get("hasFile")
            if has_file is False and file_id in (None, 0):
                continue
            if has_file is None and file_id == 0:
                continue
            return False
    return True


async def _season_held_by_another_sonarr(
    refs: Sequence[SeriesArrRef],
    acted_config_id: int | None,
    season_number: int,
    *,
    preserve_unavailable: bool = False,
) -> bool:
    """True when a Sonarr instance other than the one just acted on still has files.

    Two physical copies of a series - an HD and a UHD library, each with its own
    Sonarr - share a single Season row, because seasons are keyed by series and
    number with nothing to tell the copies apart. Dropping that row once one
    instance's files are gone would throw away the surviving copy's data along
    with the season's protections, and the next sync would rebuild it as a brand
    new row with a fresh added date - restarting the review period and flagging
    the survivor all over again.

    Best effort, and deliberately biased towards keeping the row: an instance
    that cannot be reached is treated as still holding files, because the cost
    of a stale row is one sync, while the cost of a wrong delete is the
    protections that went with it.
    """
    for ref in refs:
        if ref.service_config_id == acted_config_id or ref.arr_series_id is None:
            continue
        client = service_manager.get_sonarr(ref.service_config_id)
        if client is None:
            if preserve_unavailable:
                return True
            continue
        try:
            episodes = await client.get_episodes(ref.arr_series_id, season_number)
        except Exception as e:
            LOG.warning(
                f"Could not check Sonarr config {ref.service_config_id} for "
                f"remaining season {season_number} files: {e} - keeping the "
                "season record"
            )
            return True
        if any(
            isinstance(episode, Mapping) and bool(episode.get("hasFile"))
            for episode in episodes
        ):
            return True
    return False


async def _removed_season_copy_resolution(
    db: AsyncSession,
    season_id: int,
    arr_series_path: str,
    sonarr_config_id: int | None,
    path_mappings: list[dict[str, Any]],
) -> str | None:
    """Use the file inventory for the acted-on Sonarr root to label the removal."""
    versions = await db.execute(
        select(
            EpisodeVersion.path,
            EpisodeVersion.service,
            EpisodeVersion.video_resolution,
            EpisodeVersion.video_width,
            EpisodeVersion.video_height,
        )
        .join(Episode, Episode.id == EpisodeVersion.episode_id)
        .where(Episode.season_id == season_id)
    )
    resolutions = {
        resolution or guesstimate_resolution(width, height, None)
        for path, service, resolution, width, height in versions.tuples()
        if _path_matches_arr_folder(
            path,
            arr_series_path,
            path_mappings,
            path_service_type=service.value,
            arr_service_type=Service.SONARR.value,
            arr_service_config_id=sonarr_config_id,
        )
    }
    return next(iter(resolutions)) if len(resolutions) == 1 else None


def _unprovable_series_arr_route(
    ordered_refs: Sequence[SeriesArrRef],
    proven_ref_ids: set[int],
) -> bool:
    """True when more than one Sonarr instance could own these files.

    Called after the rule's own instance targeting has been applied, so a rule
    that names its instance has already narrowed this to one ref and passes.
    """
    if len(ordered_refs) <= 1:
        return False
    return not any(ref.id in proven_ref_ids for ref in ordered_refs)


async def _load_arr_disk_space() -> list[dict[str, Any]]:
    """Mount entries from every reachable Arr, for the rule engine's disk fields."""
    return (await load_arr_disk_space()).entries


async def _best_effort_radarr_rescan(
    movie_ids_by_config: dict[int, set[int]],
    *,
    context: str,
) -> None:
    """Best effort Radarr refresh for affected movies, grouped by config."""
    if not movie_ids_by_config:
        return
    radarr_clients = service_manager.radarr_clients()
    if not radarr_clients and service_manager.radarr:
        radarr_clients = {0: service_manager.radarr}
    for config_id, movie_ids in movie_ids_by_config.items():
        client = radarr_clients.get(config_id)
        if not client or not movie_ids:
            continue
        try:
            ids = sorted(movie_ids)
            await client.rescan_movies(ids)
            LOG.debug(
                f"{context}: triggered Radarr refresh for {len(ids)} movie(s) "
                f"(config {config_id})"
            )
        except Exception as e:
            LOG.warning(f"{context}: Radarr refresh failed for config {config_id}: {e}")


async def _prepare_new_season_move(
    candidate: ReclaimCandidate,
    rules: dict[int, ReclaimRule],
    season_number: int,
    source_path: Path,
    path_mappings: Sequence[Mapping[str, Any]] | None,
) -> tuple[SonarrClient, SeriesArrRef, list[SeriesArrRef]]:
    """Prove which Sonarr owns the local files before a season move starts."""
    async with async_db() as db:
        refs = list(
            (
                await db.execute(
                    select(SeriesArrRef).where(
                        SeriesArrRef.series_id == candidate.series_id
                    )
                )
            )
            .scalars()
            .all()
        )
    ordered, proven = _order_series_arr_refs(
        refs,
        [str(source_path)],
        path_mappings,
        media_service_type=_main_media_server_type(),
    )
    allowed = _candidate_arr_config_ids(candidate, rules, "sonarr")
    matching = [
        ref
        for ref in ordered
        if ref.id in proven and (allowed is None or ref.service_config_id in allowed)
    ]
    if not matching:
        raise ValueError(
            "Could not match the season move source to a selected Sonarr instance; check path mappings"
        )
    ref = matching[0]
    client = service_manager.get_sonarr(ref.service_config_id)
    if client is None or ref.arr_series_id is None:
        raise ValueError("Sonarr is unavailable; season files left untouched")
    await client.prepare_season_removal(ref.arr_series_id, season_number)
    return client, ref, refs


async def _finalize_new_season_monitoring(
    client: SonarrClient,
    series_id: int,
    season_number: int,
    config_id: int | None,
    *,
    action: ArrDeleteAction = ARR_ACTION_MONITOR_NEW_SEASONS,
) -> dict[str, str]:
    """Record finalization separately: files have already been removed."""
    if action in {ARR_ACTION_LIST_EXCLUSION, ARR_ACTION_MONITOR_OR_EXCLUDE}:
        try:
            excluded = await client.exclude_ended_series_if_latest(
                series_id, season_number
            )
            if excluded or action == ARR_ACTION_LIST_EXCLUSION:
                return {"arr_list_exclusion": "added" if excluded else "skipped"}
        except Exception as exc:
            LOG.warning(f"Files removed; Sonarr list exclusion failed: {exc}")
            return {
                "arr_list_exclusion": "failed",
                "arr_list_exclusion_error": summarize_error_message(str(exc))
                or "List exclusion failed",
            }
    try:
        enabled = await client.enable_new_seasons_if_latest(series_id, season_number)
        return {"sonarr_monitor_new_seasons": "enabled" if enabled else "skipped"}
    except Exception as exc:
        error = (
            f"Sonarr config {config_id}, series {series_id}, season {season_number}: "
            f"{summarize_error_message(str(exc))}"
        )
        LOG.warning(
            f"Files removed; new-season monitoring could not be enabled: {error}"
        )
        return {
            "sonarr_monitor_new_seasons": "failed",
            "sonarr_monitor_new_seasons_error": error,
        }


async def _best_effort_sonarr_refresh(
    series_ids_by_config: dict[int, set[int]],
    *,
    context: str,
) -> None:
    """Best effort Sonarr refresh for affected series, grouped by config."""
    if not series_ids_by_config:
        return
    sonarr_clients = service_manager.sonarr_clients()
    if not sonarr_clients and service_manager.sonarr:
        sonarr_clients = {0: service_manager.sonarr}
    for config_id, series_ids in series_ids_by_config.items():
        client = sonarr_clients.get(config_id)
        if not client or not series_ids:
            continue
        try:
            ids = sorted(series_ids)
            await client.refresh_series(ids)
            LOG.debug(
                f"{context}: triggered Sonarr refresh for {len(ids)} series "
                f"(config {config_id})"
            )
        except Exception as e:
            LOG.warning(f"{context}: Sonarr refresh failed for config {config_id}: {e}")


async def _reconcile_media_server_after_delete(
    *,
    item_id: str | None,
    paths: Iterable[str | None],
    allow_delete_item: bool,
    context: str,
    require_removal: bool = False,
) -> None:
    """Keep the media server's library in step with files we already removed.

    Once file removal succeeds, only request a path scan. A second native
    deletion could remove another copy or fail its playback path lookup after
    the original files are gone. ``scan_item_path`` only asks the
    server to re-check a path it already indexed, so it runs either way -
    without it the server keeps serving an entry whose files are gone, the next
    sync re-imports the item, and the scan re-flags it with a fresh review
    period. If local removal could not be confirmed, ``require_removal`` makes
    the native deletion mandatory before finalizing the candidate, subject to
    the "Allow Media Server Fallback Deletion" setting.

    Secondary media servers only ever get the path scan, so libraries that share
    the main server's paths catch up too.
    """
    scan_paths = list(dict.fromkeys(path for path in paths if path))
    main_service = service_manager.main_media_server
    if main_service is None:
        if require_removal:
            raise ValueError(
                "File removal could not be confirmed and no media server is available"
            )
    elif require_removal and allow_delete_item and item_id:
        try:
            await main_service.delete_item(item_id)
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.warning(f"{context}: media server delete_item failed: {e}")
            if require_removal:
                raise
    elif require_removal:
        raise ValueError(
            "File removal could not be confirmed; media-server fallback deletion "
            "is disabled or the media-server item is unavailable"
        )
    else:
        for path in scan_paths:
            try:
                await main_service.scan_item_path(path)
            except Exception as e:
                LOG.warning(
                    f"{context}: media server path scan failed for '{path}': {e}"
                )

    await _scan_secondary_media_servers(scan_paths, context=context)


async def _scan_secondary_media_servers(
    paths: Iterable[str | None], *, context: str
) -> None:
    """Best effort path scan on every media server except the main one.

    Only servers whose libraries contain the exact path pick it up; the rest
    ignore it, so no path translation is attempted.
    """
    scan_paths = list(dict.fromkeys(path for path in paths if path))
    if not scan_paths:
        return
    for service in service_manager.secondary_media_servers():
        for path in scan_paths:
            try:
                await service.scan_item_path(path, warn_unmatched=False)
            except Exception as e:
                LOG.warning(
                    f"{context}: secondary media server path scan failed for "
                    f"'{path}': {e}"
                )


def _cleanup_moved_source_directories(
    paths: Iterable[Path],
    *,
    context: str,
) -> None:
    """Remove exact moved source directories when empty, deepest paths first."""
    unique_paths = set(paths)
    for path in sorted(unique_paths, key=lambda item: len(item.parts), reverse=True):
        if not path.exists():
            LOG.debug(f"{context}: verified source directory was removed: {path}")
            continue
        remove_empty_directory(
            path,
            log_context=context,
            log_remaining=True,
        )


def _service_value(service: Service | str | None) -> str | None:
    if service is None:
        return None
    return service.value if isinstance(service, Service) else str(service)


def _path_text(path: Path | None) -> str | None:
    return str(path) if path is not None else None


async def _resolve_event_local_path(
    path: str | None,
    service_type: Service | str | None = None,
    service_config_id: int | None = None,
) -> str | None:
    if not path:
        return None
    mappings = await _load_path_mappings()
    return _path_text(
        resolve_path(
            path,
            mappings,
            service_type=_service_value(service_type),
            service_config_id=service_config_id,
        )
    )


async def _dispatch_reclaim_event(
    *,
    action: str,
    media_type: MediaType,
    title: str | None = None,
    tmdb_id: int | None = None,
    candidate_id: int | None = None,
    path: str | None = None,
    destination_path: str | None = None,
    service_type: Service | str | None = None,
    service_config_id: int | None = None,
    movie_version_id: int | None = None,
    season_id: int | None = None,
    season_number: int | None = None,
    episode_id: int | None = None,
    episode_number: int | None = None,
    local_path: str | None = None,
    reclaimed_bytes: int | None = None,
) -> None:
    record_outcome(
        candidate_id,
        "succeeded",
        stage="completed",
        path=local_path or path,
        destination=destination_path,
        action="move" if action == "moved" else "delete",
    )
    event = CandidateFileEvent(
        action=action,
        media_type=media_type,
        title=title,
        tmdb_id=tmdb_id,
        candidate_id=candidate_id,
        path=path,
        local_path=local_path,
        destination_path=destination_path,
        service_type=service_type,
        service_config_id=service_config_id,
        movie_version_id=movie_version_id,
        season_id=season_id,
        season_number=season_number,
        episode_id=episode_id,
        episode_number=episode_number,
    )
    record_cleanup_file_removal(event, reclaimed_bytes=reclaimed_bytes)
    try:
        if event.local_path is None:
            event.local_path = await _resolve_event_local_path(
                path, service_type=service_type, service_config_id=service_config_id
            )
        await dispatch_candidate_file_event(event)
    except Exception as e:
        LOG.warning(f"Post-action webhook dispatch failed: {e}")


@candidate_scope
async def _delete_movie_version_candidates(
    version_candidates: list[ReclaimCandidate],
    approved_by: str = "system",
    media_server_fallback_enabled: bool = True,
    add_arr_import_exclusions_on_delete: bool = True,
    rules: dict[int, ReclaimRule] | None = None,
    default_arr_delete_behavior: ArrDeleteFallback = "unmonitor",
    demotion_reasons: Mapping[int, str] | None = None,
) -> int:
    """Deletes movie version candidates using service aware targeted deletion.

    These are version scoped deletions (e.g. delete 1080p but keep 4K) or
    candidates that could not be safely promoted to a full Radarr movie delete.
    Radarr cannot delete individual quality versions, so the media server is the
    only authority here.  When *media_server_fallback_enabled* is False the
    deletion is skipped and a warning is logged instead.
    """
    if not version_candidates:
        return 0

    if not media_server_fallback_enabled:
        for candidate in version_candidates:
            select_candidate(candidate.id)
            async with async_db() as db:
                result = await db.execute(
                    select(MovieVersion)
                    .where(MovieVersion.id == candidate.movie_version_id)
                    .options(selectinload(MovieVersion.movie))
                )
                version = result.scalars().first()
                title = version.movie.title if version and version.movie else "unknown"
            demotion_reason = (demotion_reasons or {}).get(candidate.id)
            await _mark_candidate_delete_failure(
                candidate.id,
                "Partial movie-version delete requires media server fallback, "
                "or a Radarr delete that covers the full Radarr movie entry"
                + (f" ({demotion_reason})" if demotion_reason else ""),
            )
            LOG.warning(
                f"Media server fallback disabled - skipping movie-version deletion "
                f"for '{title}'. Enable 'Allow Media Server Fallback Deletion' in "
                f"General Settings to delete individual quality versions or "
                f"non-promotable version candidates."
                + (f" Reason: {demotion_reason}" if demotion_reason else "")
            )
        return 0

    main_service = service_manager.main_media_server
    if not main_service:
        for candidate in version_candidates:
            select_candidate(candidate.id)
            await _mark_candidate_delete_failure(
                candidate.id, "No main media server configured"
            )
        return 0

    main_service_type = service_manager.main_media_server_type or Service.PLEX

    async with async_db() as db:
        version_config_ids = await _movie_version_config_ids(db)
        version_ids = [
            c.movie_version_id for c in version_candidates if c.movie_version_id
        ]
        result = await db.execute(
            select(MovieVersion)
            .where(MovieVersion.id.in_(version_ids))
            .options(selectinload(MovieVersion.movie).selectinload(Movie.versions))
        )
        versions = {v.id: v for v in result.scalars().all()}

    deleted_count = 0
    for candidate in version_candidates:
        select_candidate(candidate.id)
        if candidate.movie_version_id is None:
            continue
        cand_arr_action = _get_arr_action(
            candidate, rules or {}, default_arr_delete_behavior
        )
        if cand_arr_action == "unmonitor_only":
            # Radarr can't isolate a single quality version to unmonitor, and
            # this fallback path only runs when no Radarr instance could be
            # routed for the whole movie either - there's nothing to unmonitor,
            # so the file is left untouched by design rather than deleted.
            await _mark_candidate_delete_failure(
                candidate.id,
                "Unmonitor Only: no Radarr instance covers this quality version, "
                "so nothing could be unmonitored; the file was left untouched by "
                "design",
            )
            continue
        version = versions.get(candidate.movie_version_id)
        if version is None:
            await _mark_candidate_delete_failure(
                candidate.id, "Movie version missing from database"
            )
            continue
        movie = version.movie
        if movie is None:
            await _mark_candidate_delete_failure(
                candidate.id, "Movie missing for candidate version"
            )
            continue
        if version.service != main_service_type:
            await _mark_candidate_delete_failure(
                candidate.id,
                f"Version belongs to {version.service.value}, main media server is {main_service_type.value}",
            )
            continue

        # the file may be indexed in more than one library, which gives it a row
        # and a media-server item per library. All of them describe the one file
        # being removed, so all of them have to go with it.
        path_mappings = await _load_path_mappings()
        sibling_ids = _expand_to_physical_siblings(
            {version.id},
            {v.id: (v.path, v.service) for v in movie.versions},
            path_mappings,
            service_config_ids=version_config_ids,
        )
        sibling_versions = [v for v in movie.versions if v.id in sibling_ids]

        same_item_versions = [
            v
            for v in movie.versions
            if v.service == main_service_type
            and v.service_item_id == version.service_item_id
            and v.id not in sibling_ids
        ]
        if main_service_type in {Service.JELLYFIN, Service.EMBY}:
            if same_item_versions:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    "Exact version delete unsupported: multiple versions share one Emby/Jellyfin item id",
                )
                continue

        try:
            handled_items: set[tuple[str, str]] = set()
            for sibling in sibling_versions:
                if sibling.service != main_service_type:
                    continue
                item_key = (sibling.service_item_id, sibling.service_media_id)
                if item_key in handled_items:
                    continue
                handled_items.add(item_key)
                await main_service.delete_movie_version(*item_key)

            # attempt filesystem sibling cleanup (subtitle/nfo files + empty dirs)
            local_path = resolve_path(
                version.path, path_mappings, service_type=main_service_type.value
            )
            if local_path:
                try:
                    await playback_checkpoint(
                        path=str(local_path), directory=False, siblings=True
                    )
                    sibling_cleanup(local_path)
                    playback_step_completed(
                        "Cleaned up matching files at " + str(local_path)
                    )
                except PlaybackDeferred:
                    raise
                except Exception as fs_err:
                    LOG.warning(
                        f"sibling_cleanup failed for '{version.path}': {fs_err}"
                    )

            async with async_db() as db:
                remove_arr_refs: list[tuple[int, int]] = []
                cand_result = await db.execute(
                    select(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
                cand = cand_result.scalar_one_or_none()
                if cand:
                    await db.delete(cand)

                ver_rows = (
                    (
                        await db.execute(
                            select(MovieVersion).where(MovieVersion.id.in_(sibling_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
                ver_db = next((row for row in ver_rows if row.id == version.id), None)
                if ver_db:
                    # one file was removed however many libraries indexed it, so
                    # its size comes off the movie once
                    deleted_size = ver_db.size or 0
                    movie_result = await db.execute(
                        select(Movie).where(Movie.id == ver_db.movie_id)
                    )
                    movie_db = movie_result.scalar_one_or_none()
                    if movie_db and movie_db.size:
                        movie_db.size = max(0, movie_db.size - deleted_size)
                    await detach_movie_version_references(
                        db, [row.id for row in ver_rows]
                    )
                    for row in ver_rows:
                        await db.delete(row)
                    await db.flush()
                    movie_db = await _soft_remove_movie_if_empty(db, ver_db.movie_id)
                    if (
                        cand_arr_action in {"delete", "remove_if_empty"}
                        and movie_db is not None
                        and movie_db.removed_at is not None
                    ):
                        arr_ref_rows = (
                            await db.execute(
                                select(
                                    MovieArrRef.service_config_id,
                                    MovieArrRef.arr_movie_id,
                                ).where(MovieArrRef.movie_id == ver_db.movie_id)
                            )
                        ).all()
                        eligible_config_ids = _candidate_arr_config_ids(
                            candidate, rules or {}, "radarr"
                        )
                        remove_arr_refs = [
                            (config_id, arr_movie_id)
                            for config_id, arr_movie_id in arr_ref_rows
                            if eligible_config_ids is None
                            or config_id in eligible_config_ids
                        ]

                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.MOVIE,
                        tmdb_id=movie.tmdb_id,
                        name=movie.title,
                        path=version.path,
                        size=version.size,
                        attributes=_build_reclaim_history_attributes(
                            movie_version=version
                        ),
                    )
                )

                await db.commit()

            if remove_arr_refs:
                radarr_clients = service_manager.radarr_clients()
                if not radarr_clients and service_manager.radarr:
                    radarr_clients = {0: service_manager.radarr}
                for config_id, arr_movie_id in remove_arr_refs:
                    client = radarr_clients.get(config_id)
                    if not client:
                        continue
                    try:
                        await client.delete_movies(
                            [arr_movie_id],
                            delete_files=False,
                            add_import_exclusion=add_arr_import_exclusions_on_delete,
                        )
                        LOG.info(
                            f"Removed '{movie.title}' from Radarr entirely "
                            f"(no files remaining, config_id={config_id}, "
                            f"arr_id={arr_movie_id}, resolved_action={cand_arr_action}, "
                            f"matched_rule_ids={candidate.matched_rule_ids or []}, "
                            f"configured_fallback={default_arr_delete_behavior})"
                        )
                    except PlaybackDeferred:
                        raise
                    except Exception as arr_err:
                        LOG.warning(
                            f"Could not remove empty movie '{movie.title}' from Radarr: {arr_err}"
                        )

            deleted_count += 1
            LOG.info(
                f"Deleted movie version {version.id} for '{movie.title}' via {main_service_type.value}"
            )
            await _dispatch_reclaim_event(
                action="deleted",
                media_type=MediaType.MOVIE,
                title=movie.title,
                tmdb_id=movie.tmdb_id,
                candidate_id=candidate.id,
                path=version.path,
                local_path=_path_text(local_path),
                service_type=main_service_type,
                movie_version_id=version.id,
                reclaimed_bytes=version.size or None,
            )
        except PlaybackDeferred:
            raise
        except Exception as e:
            detail = describe_exception(e)
            await _mark_candidate_delete_failure(
                candidate.id,
                f"Version delete failed via {main_service_type.value}: {detail}",
            )
            LOG.error(
                f"Version delete failed for '{movie.title}' via "
                f"{main_service_type.value}: {detail}",
                exc_info=True,
            )

    return deleted_count


async def _delete_movie_version_files_via_radarr(
    movie_id: int,
    candidate_ids: list[int],
    version_ids: set[int],
    file_ids_by_ref: dict[tuple[int, int], list[int]],
    *,
    approved_by: str,
    radarr_clients: dict[int, RadarrClient],
    remove_empty_arr_entry: bool = False,
    add_import_exclusion: bool = False,
    before_delete: Callable[[], Awaitable[None]] | None = None,
    verify_removed: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Delete selected Radarr files and optionally remove a verified empty entry."""
    async with async_db() as db:
        movie = (
            await db.execute(select(Movie).where(Movie.id == movie_id))
        ).scalar_one_or_none()
        if movie is None:
            await _mark_candidate_delete_failures(
                candidate_ids, "Movie missing for candidate version"
            )
            return 0
        version_rows = (
            (
                await db.execute(
                    select(MovieVersion).where(MovieVersion.id.in_(version_ids))
                )
            )
            .scalars()
            .all()
        )
        title = movie.title
        tmdb_id = movie.tmdb_id
        version_details = [
            (
                row.id,
                row.path,
                row.size or 0,
                _build_reclaim_history_attributes(movie_version=row),
            )
            for row in version_rows
        ]

    for (config_id, arr_movie_id), file_ids in file_ids_by_ref.items():
        client = radarr_clients.get(config_id)
        if client is None:
            await _mark_candidate_delete_failures(
                candidate_ids,
                f"Radarr instance {config_id} is no longer available",
            )
            return 0
        try:
            if before_delete is None:
                await client.delete_movie_files(file_ids)
            else:
                await client.delete_movie_files(file_ids, before_delete=before_delete)
            LOG.info(
                f"Deleted {len(file_ids)} file(s) for '{title}' via Radarr "
                f"(config_id={config_id}, arr_id={arr_movie_id}, "
                f"file_ids={file_ids})"
            )
        except (PlaybackDeferred, _PressureDispatchAborted):
            raise
        except Exception as e:
            detail = describe_exception(e)
            await _mark_candidate_delete_failures(
                candidate_ids,
                f"Radarr movie-file delete failed for config {config_id}: {detail}",
            )
            LOG.error(
                f"Radarr movie-file delete failed for '{movie.title}' "
                f"(config {config_id}): {detail}",
                exc_info=True,
            )
            return 0

    if verify_removed is not None:
        await verify_removed()

    # size comes off once per physical file, not once per row naming it
    counted_paths: set[str] = set()
    removed_size = 0
    for _version_id, version_path, version_size, _attrs in version_details:
        if version_path:
            if version_path in counted_paths:
                continue
            counted_paths.add(version_path)
        removed_size += version_size

    async with async_db() as db:
        await db.execute(
            delete(ReclaimCandidate).where(ReclaimCandidate.id.in_(candidate_ids))
        )
        movie_db = (
            await db.execute(select(Movie).where(Movie.id == movie_id))
        ).scalar_one_or_none()
        if movie_db and movie_db.size:
            movie_db.size = max(0, movie_db.size - removed_size)
        await detach_movie_version_references(db, version_ids)
        await db.execute(delete(MovieVersion).where(MovieVersion.id.in_(version_ids)))
        await db.flush()
        await _soft_remove_movie_if_empty(db, movie_id)
        for _version_id, version_path, version_size, attrs in version_details:
            db.add(
                ReclaimHistory(
                    approved_by=approved_by,
                    media_type=MediaType.MOVIE,
                    tmdb_id=tmdb_id,
                    name=title,
                    path=version_path,
                    size=version_size,
                    attributes=attrs,
                )
            )
        await db.commit()

    # Radarr removed the files, so the media server only has to re-check the
    # paths. Never a media-server delete: the movie still exists there.
    await _reconcile_media_server_after_delete(
        item_id=None,
        paths=[version_path for _v, version_path, _s, _a in version_details],
        allow_delete_item=False,
        context=f"movie version delete '{title}'",
    )
    rescan_by_config: dict[int, set[int]] = {}
    for config_id, arr_movie_id in file_ids_by_ref:
        if remove_empty_arr_entry:
            client = radarr_clients[config_id]
            try:
                if not await client.get_movie_files(arr_movie_id):
                    await client.delete_movies(
                        [arr_movie_id],
                        delete_files=False,
                        add_import_exclusion=add_import_exclusion,
                    )
                    LOG.info(
                        f"Removed empty Radarr entry for '{title}' "
                        f"(config_id={config_id}, arr_id={arr_movie_id})"
                    )
                    continue
            except Exception as exc:
                # The files are already removed and recorded. A failed check or
                # entry removal must not turn that into a failed file deletion.
                LOG.warning(
                    f"Could not check or remove empty Radarr entry for '{title}' "
                    f"(config_id={config_id}, arr_id={arr_movie_id}): "
                    f"{describe_exception(exc)}"
                )
        rescan_by_config.setdefault(config_id, set()).add(arr_movie_id)
    await _best_effort_radarr_rescan(
        rescan_by_config,
        context="movie version delete",
    )

    primary_candidate_id = candidate_ids[0] if candidate_ids else None
    for version_id, version_path, version_size, _attrs in version_details:
        await _dispatch_reclaim_event(
            action="deleted",
            media_type=MediaType.MOVIE,
            title=title,
            tmdb_id=tmdb_id,
            candidate_id=primary_candidate_id,
            path=version_path,
            service_type=Service.RADARR,
            movie_version_id=version_id,
            reclaimed_bytes=version_size or None,
        )
    return 1


async def _delete_movie_candidates(
    restrict_to_ids: frozenset[int] | None = None,
    approved_by: str = "system",
) -> int:
    """Delete movie candidates. Returns count of deleted candidates."""
    deleted_count = 0

    # load fallback toggle + move settings from settings
    async with async_db() as db:
        settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
        media_server_fallback_enabled = (
            settings_row.media_server_fallback_enabled if settings_row else True
        )
        default_arr_delete_behavior = _coerce_arr_delete_fallback(
            settings_row.default_arr_delete_behavior if settings_row else None
        )
        add_arr_import_exclusions_on_delete = (
            settings_row.add_arr_import_exclusions_on_delete if settings_row else True
        )
        favorites_ignore_enabled = (
            bool(settings_row.favorites_ignore_enabled) if settings_row else False
        )
        favorites_protect_all_users = (
            bool(settings_row.favorites_protect_all_users) if settings_row else False
        )
        favorites_usernames = {
            _normalize_favorites_username(str(raw))
            for raw in (
                (settings_row.favorites_usernames or []) if settings_row else []
            )
            if str(raw).strip()
        }
        move_path_mappings: list[dict[str, Any]] = (
            settings_row.path_mappings or [] if settings_row else []
        )

    # get all movie candidates from database
    async with async_db() as db:
        query = (
            select(ReclaimCandidate)
            .join(Movie, ReclaimCandidate.movie_id == Movie.id)
            .where(ReclaimCandidate.media_type == MediaType.MOVIE)
            .where(Movie.removed_at.is_(None))
        )
        if restrict_to_ids:
            query = query.where(ReclaimCandidate.id.in_(restrict_to_ids))
        candidates = (await db.execute(query)).scalars().all()

        if not candidates:
            LOG.debug("No movie candidates to delete")
            return 0

        if favorites_ignore_enabled:
            (
                candidates,
                skipped_for_favorites,
            ) = await _filter_movie_candidates_by_favorites(
                db,
                candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            if skipped_for_favorites:
                LOG.info(
                    f"Skipped {skipped_for_favorites} movie candidate(s) due to favorites protection"
                )
            if not candidates:
                LOG.info("All movie candidates skipped due to favorites protection")
                return 0

        (
            candidates,
            protected_by_sibling,
        ) = await _filter_movie_candidates_by_sibling_protection(
            db, candidates, move_path_mappings
        )

        LOG.info(f"Found {len(candidates)} movie candidates to evaluate for deletion")

    # marked outside the read session above - each failure opens its own
    if protected_by_sibling:
        await _mark_candidate_delete_failures(
            protected_by_sibling,
            "Another version of this movie protects the same physical file - "
            "the file is indexed in more than one library, so deleting this "
            "copy would remove the protected one too",
        )
        LOG.warning(
            f"Skipped {len(protected_by_sibling)} movie version candidate(s) "
            "whose file is protected through another library's copy"
        )
    if not candidates:
        return 0

    # load rules for arr_action resolution
    all_rule_ids = {rid for c in candidates for rid in (c.matched_rule_ids or [])}
    async with async_db() as db:
        rules_by_id: dict[int, ReclaimRule] = {}
        if all_rule_ids:
            rules_by_id = {
                r.id: r
                for r in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(all_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    # determine per-movie action ("delete" or "unmonitor")
    movie_arr_action: dict[int, ArrDeleteAction] = {}
    for cand in candidates:
        if cand.movie_id:
            action = _get_arr_action(cand, rules_by_id, default_arr_delete_behavior)
            movie_arr_action[cand.movie_id] = _merge_arr_action(
                movie_arr_action.get(cand.movie_id),
                action,
            )

    # track which specific version IDs should have files cleaned up per movie.
    # None in the set means a whole-movie candidate exists (clean up all versions).
    candidate_version_ids_by_movie: dict[int, set[int | None]] = {}
    for cand in candidates:
        if cand.movie_id is not None:
            candidate_version_ids_by_movie.setdefault(cand.movie_id, set()).add(
                cand.movie_version_id
            )

    whole_movie_candidates = [c for c in candidates if c.movie_version_id is None]
    version_candidates = [c for c in candidates if c.movie_version_id is not None]

    radarr_clients = service_manager.radarr_clients()
    if not radarr_clients and service_manager.radarr:
        radarr_clients = {0: service_manager.radarr}

    # Load movie data + all arr refs (with stored arr_movie_path for path-first routing).
    # Path-first routing: match the media-server file path (MovieVersion.path) against
    # the Radarr folder path (MovieArrRef.arr_movie_path) to find the correct Radarr
    # instance for each version.  Falls back to service_config_id membership when
    # arr_movie_path is not yet populated (e.g. before first sync after upgrade).
    all_movie_ids = {c.movie_id for c in candidates if c.movie_id}
    async with async_db() as db:
        version_config_ids = await _movie_version_config_ids(db)
        radarr_config_rows = (
            await db.execute(
                select(ServiceConfig.id, ServiceConfig.enabled).where(
                    ServiceConfig.service_type == Service.RADARR
                )
            )
        ).all()
        rows = (
            await db.execute(
                select(
                    Movie.id,
                    Movie.title,
                    Movie.tmdb_id,
                    MovieArrRef.service_config_id,
                    MovieArrRef.arr_movie_id,
                    MovieArrRef.arr_movie_path,
                )
                .outerjoin(MovieArrRef, MovieArrRef.movie_id == Movie.id)
                .where(Movie.id.in_(all_movie_ids))
                .where(Movie.removed_at.is_(None))
            )
        ).all()
        movie_data: dict[int, dict[str, Any]] = {}
        for movie_id, title, tmdb_id, config_id, arr_movie_id, arr_movie_path in rows:
            info = movie_data.setdefault(
                movie_id,
                {"title": title, "tmdb_id": tmdb_id, "refs": []},
            )
            if config_id is not None and arr_movie_id is not None:
                info["refs"].append((config_id, arr_movie_id, arr_movie_path))

        # load version paths needed for path-based routing and safety checks
        version_ids = [
            c.movie_version_id for c in version_candidates if c.movie_version_id
        ]
        version_path_by_id: dict[int, str | None] = {}
        version_service_by_id: dict[int, Service | None] = {}
        if version_ids:
            ver_rows = (
                await db.execute(
                    select(
                        MovieVersion.id,
                        MovieVersion.path,
                        MovieVersion.service,
                    ).where(MovieVersion.id.in_(version_ids))
                )
            ).all()
            version_path_by_id = {
                ver_id: ver_path for ver_id, ver_path, _service in ver_rows
            }
            version_service_by_id = {
                ver_id: service for ver_id, _ver_path, service in ver_rows
            }

        all_version_rows = (
            await db.execute(
                select(
                    MovieVersion.movie_id,
                    MovieVersion.id,
                    MovieVersion.path,
                    MovieVersion.service,
                ).where(MovieVersion.movie_id.in_(all_movie_ids))
            )
        ).all()
        version_info_by_movie: dict[
            int, dict[int, tuple[str | None, Service | None]]
        ] = {}
        for movie_id, version_id, version_path, version_service in all_version_rows:
            if movie_id is not None:
                version_info_by_movie.setdefault(movie_id, {})[version_id] = (
                    version_path,
                    version_service,
                )

    def _match_version_to_arr(
        version_path: str | None,
        version_service: Service | None,
        refs: list[tuple[Any, ...]],
        allowed_config_ids: set[int] | None,
    ) -> set[tuple[int, int]]:
        """Return (config_id, arr_movie_id) pairs whose folder path contains this version.

        Path prefix matching is tried first.  If there is only one active Radarr
        ref and no path proof is available, route to that one ref.  Multi Radarr
        cases without a path proof fail closed and use media-server fallback.
        """
        active_refs = [
            (config_id, arr_movie_id, arr_movie_path)
            for config_id, arr_movie_id, arr_movie_path in refs
            if config_id in radarr_clients
            and (allowed_config_ids is None or config_id in allowed_config_ids)
        ]
        if not active_refs:
            return set()
        matched: set[tuple[int, int]] = set()
        for config_id, arr_movie_id, arr_movie_path in active_refs:
            if _path_matches_arr_folder(
                version_path,
                arr_movie_path,
                move_path_mappings,
                path_service_type=version_service.value if version_service else None,
                path_service_config_id=version_config_ids.get(version_service)
                if version_service
                else None,
                arr_service_type=Service.RADARR.value,
                arr_service_config_id=config_id,
            ):
                matched.add((config_id, arr_movie_id))
        if not matched:
            if len(active_refs) == 1:
                config_id, arr_movie_id, arr_movie_path = active_refs[0]
                # Preserve the legacy automatic single-instance fallback. For
                # explicitly targeted rules, a known non-matching folder is
                # negative proof and must not be overridden by selection.
                if allowed_config_ids is None or not version_path or not arr_movie_path:
                    matched.add((config_id, arr_movie_id))
        return matched

    def _candidate_covers_full_radarr_entry(
        movie_id: int,
        selected_version_ids: set[int],
        matched_refs: set[tuple[int, int]],
        refs: list[tuple[int, int, str | None]],
    ) -> bool:
        """Return True only when Radarr delete cannot remove unselected versions.

        The question is about files, not rows. A movie indexed in two libraries
        has two rows per file, and a library-scoped rule can only select one of
        them, so the selection is widened to its physical siblings first -
        otherwise the twin reads as an unselected version that the delete would
        destroy, and a delete that is in fact safe gets refused.
        """
        if not selected_version_ids or not matched_refs:
            return False

        version_info = version_info_by_movie.get(movie_id, {})
        if not version_info:
            return False

        covered_version_ids = _expand_to_physical_siblings(
            selected_version_ids,
            version_info,
            move_path_mappings,
            service_config_ids=version_config_ids,
        )

        refs_by_pair = {
            (config_id, arr_movie_id): arr_movie_path
            for config_id, arr_movie_id, arr_movie_path in refs
        }
        all_version_ids = set(version_info)

        for pair in matched_refs:
            arr_movie_path = refs_by_pair.get(pair)
            if arr_movie_path:
                ref_version_ids = {
                    version_id
                    for version_id, (
                        version_path,
                        version_service,
                    ) in version_info.items()
                    if _path_matches_arr_folder(
                        version_path,
                        arr_movie_path,
                        move_path_mappings,
                        path_service_type=version_service.value
                        if version_service
                        else None,
                        path_service_config_id=version_config_ids.get(version_service)
                        if version_service
                        else None,
                        arr_service_type=Service.RADARR.value,
                        arr_service_config_id=pair[0],
                    )
                }
                if not ref_version_ids:
                    if len(refs) == 1 and covered_version_ids == all_version_ids:
                        continue
                    return False
                if not ref_version_ids.issubset(covered_version_ids):
                    return False
                continue

            # without an arr path, only a single ref movie with all known versions
            # selected is provably safe to delete through Radarr.
            if len(refs) != 1 or covered_version_ids != all_version_ids:
                return False

        return True

    async def _resolve_radarr_file_ids(
        movie_id: int,
        selected_version_ids: set[int],
        matched_refs: set[tuple[int, int]],
        *,
        require_unique_matches: bool = False,
    ) -> tuple[dict[tuple[int, int], list[int]], set[int]] | None:
        """Line the selected versions up against Radarr's own movie-file records.

        Returns the file ids to delete per ref and the version rows they
        account for, or None when the mapping cannot be proven.

        Fails closed on every ambiguity. A Radarr file is only deletable when
        every version describing it is selected, and every selected version has
        to be accounted for by some Radarr file - otherwise the delete would
        either take a file nobody chose or silently do less than the candidate
        asked for. A Radarr file that no version describes is left alone rather
        than treated as an error: Radarr simply knows about something the media
        server has not indexed.

        With `require_unique_matches`, each selected physical file must map to
        exactly one Radarr file record.
        """
        version_info = version_info_by_movie.get(movie_id, {})
        if not version_info:
            return None
        covered = _expand_to_physical_siblings(
            selected_version_ids,
            version_info,
            move_path_mappings,
            service_config_ids=version_config_ids,
        )
        if not covered:
            return None

        file_ids_by_ref: dict[tuple[int, int], list[int]] = {}
        accounted_versions: set[int] = set()
        for config_id, arr_movie_id in matched_refs:
            client = radarr_clients.get(config_id)
            if client is None:
                return None
            try:
                arr_files = await client.get_movie_files(arr_movie_id)
            except PlaybackDeferred:
                raise
            except Exception as e:
                LOG.warning(
                    f"Could not read Radarr movie files for arr_id={arr_movie_id} "
                    f"(config {config_id}): {e}"
                )
                return None

            ref_file_ids: list[int] = []
            seen_file_ids: set[int] = set()
            for entry in arr_files:
                raw_id = entry.get("id")
                entry_id = _coerce_int(raw_id)
                entry_path = entry.get("path")
                if entry_id is None or not isinstance(entry_path, str):
                    return None
                if require_unique_matches and (
                    type(raw_id) is not int
                    or entry_id <= 0
                    or not entry_path.strip()
                    or entry_id in seen_file_ids
                ):
                    return None
                seen_file_ids.add(entry_id)
                owners = {
                    version_id
                    for version_id, (version_path, version_service) in (
                        version_info.items()
                    )
                    if version_path
                    and paths_equivalent(
                        version_path,
                        entry_path,
                        move_path_mappings,
                        left_service_type=version_service.value
                        if version_service
                        else None,
                        left_service_config_id=version_config_ids.get(version_service)
                        if version_service
                        else None,
                        right_service_type=Service.RADARR.value,
                        right_service_config_id=config_id,
                    )
                }
                if not owners:
                    continue
                if owners <= covered:
                    if require_unique_matches and accounted_versions & owners:
                        return None
                    ref_file_ids.append(entry_id)
                    accounted_versions |= owners
                elif require_unique_matches and owners & covered:
                    return None
            if ref_file_ids:
                file_ids_by_ref[(config_id, arr_movie_id)] = sorted(set(ref_file_ids))

        if not file_ids_by_ref or accounted_versions != covered:
            return None
        return file_ids_by_ref, covered

    # Route each candidate to the correct arr instance(s).
    # movie_id -> set of (config_id, arr_movie_id)
    movie_arr_routing: dict[int, set[tuple[int, int]]] = {}
    # movie_id -> all candidate IDs that belong to it (for DB cleanup after deletion)
    all_cand_ids_by_movie: dict[int, list[int]] = {}
    # version candidates that could not be routed to any arr instance
    unmatched_version_candidates: list[ReclaimCandidate] = []
    # candidate id -> why a Radarr movie delete could not be used for it
    demotion_reasons: dict[int, str] = {}

    def record_unmatched_radarr_candidate(candidate: ReclaimCandidate) -> None:
        info = movie_data.get(candidate.movie_id or 0, {})
        refs = info.get("refs", [])
        allowed = _candidate_arr_config_ids(candidate, rules_by_id, "radarr")
        active_refs = [ref for ref in refs if ref[0] in radarr_clients]
        eligible = [ref for ref in active_refs if allowed is None or ref[0] in allowed]
        initialized = sorted(radarr_clients)
        if not initialized:
            enabled_ids = sorted(row.id for row in radarr_config_rows if row.enabled)
            if enabled_ids:
                reason = (
                    f"Enabled Radarr configs {enabled_ids} have no initialized runtime "
                    "client. Check service initialization errors and re-save the "
                    "Radarr settings to reconnect; Test only checks connectivity"
                )
            else:
                reason = "No enabled Radarr configuration is available"
        elif not refs:
            reason = (
                f"No synced Radarr movie link for TMDB {info.get('tmdb_id')}; "
                f"initialized Radarr configs={initialized}. Run Sync Media and "
                "verify that Radarr and the media server identify the same movie"
            )
        elif not active_refs:
            reason = (
                f"Synced movie links refer to unavailable Radarr configs "
                f"{sorted({ref[0] for ref in refs})}; initialized configs={initialized}. "
                "Check that the linked configs are enabled and initialized, then run Sync Media"
            )
        elif not eligible:
            reason = (
                f"The rule's selected Radarr configs {sorted(allowed or [])} "
                f"exclude this movie's initialized links {sorted({ref[0] for ref in active_refs})}. "
                "Review the rule's Radarr targets"
            )
        else:
            path = version_path_by_id.get(candidate.movie_version_id or 0)
            folders = [(ref[0], ref[2]) for ref in eligible]
            reason = (
                f"No unambiguous Radarr path match after path mappings: "
                f"movie file={path!r}; linked Radarr folders={folders}. "
                "Review Settings > General > Path Mappings and the rule's Radarr targets"
            )
        demotion_reasons[candidate.id] = reason
        LOG.warning(
            f"No Radarr deletion route for candidate {candidate.id} "
            f"('{info.get('title', 'unknown')}'): {reason}. "
            f"Media-server fallback is {'enabled' if media_server_fallback_enabled else 'disabled'}"
        )

    # movie_id -> per-file Radarr delete plan for a partial version selection
    movie_file_routing: dict[
        int, tuple[dict[tuple[int, int], list[int]], set[int]]
    ] = {}
    file_cand_ids_by_movie: dict[int, list[int]] = {}
    # movies already checked for a per-file route, so Radarr is asked once
    file_route_checked: set[int] = set()
    remove_if_empty_candidates: dict[
        int, dict[tuple[int, int], list[ReclaimCandidate]]
    ] = {}

    if radarr_clients:
        for cand in version_candidates:
            if not cand.movie_id or not cand.movie_version_id:
                unmatched_version_candidates.append(cand)
                continue
            movie_info = movie_data.get(cand.movie_id)
            if not movie_info or not movie_info["refs"]:
                record_unmatched_radarr_candidate(cand)
                unmatched_version_candidates.append(cand)
                continue
            ver_path = version_path_by_id.get(cand.movie_version_id)
            ver_service = version_service_by_id.get(cand.movie_version_id)
            allowed_config_ids = _candidate_arr_config_ids(cand, rules_by_id, "radarr")
            # Same filter _match_version_to_arr applies internally: a ref whose
            # Radarr is disabled or failed to load is not a route, and counting
            # it here used to defeat the single-ref promotion checks below.
            eligible_refs = [
                ref
                for ref in movie_info["refs"]
                if ref[0] in radarr_clients
                and (allowed_config_ids is None or ref[0] in allowed_config_ids)
            ]
            matched = _match_version_to_arr(
                ver_path,
                ver_service,
                eligible_refs,
                allowed_config_ids,
            )
            cand_action = movie_arr_action.get(cand.movie_id, "delete")
            if (
                matched
                and cand_action == "remove_if_empty"
                and None not in candidate_version_ids_by_movie[cand.movie_id]
            ):
                if len(matched) == 1:
                    ref = next(iter(matched))
                    remove_if_empty_candidates.setdefault(cand.movie_id, {}).setdefault(
                        ref, []
                    ).append(cand)
                else:
                    await _mark_candidate_delete_failure(
                        cand.id,
                        "Multiple Radarr entries match the selected movie version",
                    )
                continue
            if matched and cand_action in UNMONITOR_LIKE_ARR_ACTIONS:
                # version-level unmonitor: Radarr un-monitors the whole movie;
                # file deletion (if any - "unmonitor_only" skips it) is scoped
                # to just this version in the unmonitor block
                movie_arr_routing.setdefault(cand.movie_id, set()).update(matched)
                all_cand_ids_by_movie.setdefault(cand.movie_id, []).append(cand.id)
            elif matched and cand_action == "delete":
                selected_version_ids = {
                    version_id
                    for version_id in candidate_version_ids_by_movie.get(
                        cand.movie_id, set()
                    )
                    if version_id is not None
                }
                if _candidate_covers_full_radarr_entry(
                    cand.movie_id,
                    selected_version_ids,
                    matched,
                    eligible_refs,
                ):
                    movie_arr_routing.setdefault(cand.movie_id, set()).update(matched)
                    all_cand_ids_by_movie.setdefault(cand.movie_id, []).append(cand.id)
                else:
                    # A whole-movie delete would take unselected versions with
                    # it, but Radarr can delete the selected files on their own.
                    if cand.movie_id not in file_route_checked:
                        file_route_checked.add(cand.movie_id)
                        resolved = await _resolve_radarr_file_ids(
                            cand.movie_id,
                            selected_version_ids,
                            matched,
                        )
                        if resolved is not None:
                            movie_file_routing[cand.movie_id] = resolved
                    if cand.movie_id in movie_file_routing:
                        file_cand_ids_by_movie.setdefault(cand.movie_id, []).append(
                            cand.id
                        )
                        continue

                    # nothing provable through Radarr; use the media-server
                    # version delete if fallback is enabled.
                    all_version_ids = set(version_info_by_movie.get(cand.movie_id, {}))
                    reason = (
                        "Radarr delete could not be proven to cover only the "
                        f"selected version(s): selected={sorted(selected_version_ids)}, "
                        f"all known versions={sorted(all_version_ids)}, "
                        f"eligible Radarr refs={[(r[0], r[2]) for r in eligible_refs]}, "
                        f"version path={ver_path!r}"
                    )
                    demotion_reasons[cand.id] = reason
                    LOG.warning(
                        f"Not promoting version delete to a Radarr movie delete for "
                        f"'{movie_info['title']}' - {reason}"
                    )
                    unmatched_version_candidates.append(cand)
            else:
                record_unmatched_radarr_candidate(cand)
                unmatched_version_candidates.append(cand)

        for cand in whole_movie_candidates:
            if not cand.movie_id:
                continue
            movie_info = movie_data.get(cand.movie_id)
            if not movie_info:
                continue
            # whole-movie candidates go to ALL arr instances that know this movie
            allowed_config_ids = _candidate_arr_config_ids(cand, rules_by_id, "radarr")
            for config_id, arr_movie_id, _ in movie_info["refs"]:
                if config_id in radarr_clients and (
                    allowed_config_ids is None or config_id in allowed_config_ids
                ):
                    movie_arr_routing.setdefault(cand.movie_id, set()).add(
                        (config_id, arr_movie_id)
                    )
            all_cand_ids_by_movie.setdefault(cand.movie_id, []).append(cand.id)
            if cand.movie_id not in movie_arr_routing:
                record_unmatched_radarr_candidate(cand)
    else:
        unmatched_version_candidates = list(version_candidates)
        for candidate in candidates:
            record_unmatched_radarr_candidate(candidate)

    for movie_id, candidates_by_ref in remove_if_empty_candidates.items():
        plans: list[tuple[list[int], dict[tuple[int, int], list[int]], set[int]]] = []
        planned_versions: set[int] = set()
        for ref, scoped_candidates in candidates_by_ref.items():
            candidate_ids = [candidate.id for candidate in scoped_candidates]
            selected = {
                candidate.movie_version_id
                for candidate in scoped_candidates
                if candidate.movie_version_id is not None
            }
            resolved = await _resolve_radarr_file_ids(
                movie_id, selected, {ref}, require_unique_matches=True
            )
            if resolved is None:
                config_id, arr_movie_id = ref
                await _mark_candidate_delete_failures(
                    candidate_ids,
                    "Could not verify the selected movie file(s) in Radarr "
                    f"(config_id={config_id}, arr_id={arr_movie_id})",
                )
                continue
            file_ids_by_ref, file_version_ids = resolved
            if planned_versions & file_version_ids:
                await _mark_candidate_delete_failures(
                    (
                        candidate.id
                        for group in candidates_by_ref.values()
                        for candidate in group
                    ),
                    "Multiple Radarr entries match the same selected movie file",
                )
                break
            planned_versions.update(file_version_ids)
            plans.append((candidate_ids, file_ids_by_ref, file_version_ids))
        else:
            for candidate_ids, file_ids_by_ref, file_version_ids in plans:
                if await _delete_movie_version_files_via_radarr(
                    movie_id,
                    candidate_ids,
                    file_version_ids,
                    file_ids_by_ref,
                    approved_by=approved_by,
                    radarr_clients=radarr_clients,
                    remove_empty_arr_entry=True,
                    add_import_exclusion=add_arr_import_exclusions_on_delete,
                ):
                    deleted_count += len(candidate_ids)

    # Partial version selections Radarr can satisfy file by file, without
    # touching the movie entry or needing the media server.
    for file_movie_id, (
        file_ids_by_ref,
        file_version_ids,
    ) in movie_file_routing.items():
        file_candidate_ids = file_cand_ids_by_movie.get(file_movie_id, [])
        if not file_candidate_ids:
            continue
        deleted_count += await _delete_movie_version_files_via_radarr(
            file_movie_id,
            file_candidate_ids,
            file_version_ids,
            file_ids_by_ref,
            approved_by=approved_by,
            radarr_clients=radarr_clients,
        )

    # Handle version candidates not routable to any arr instance via media server
    if unmatched_version_candidates:
        deleted_count += await _delete_movie_version_candidates(
            unmatched_version_candidates,
            approved_by,
            media_server_fallback_enabled,
            add_arr_import_exclusions_on_delete,
            rules_by_id,
            default_arr_delete_behavior,
            demotion_reasons,
        )

    if not movie_arr_routing:
        # No arr deletions - route remaining whole-movie candidates to media server
        if whole_movie_candidates:
            if media_server_fallback_enabled:
                deleted_count += await _delete_movies_via_media_server(
                    whole_movie_candidates, [], approved_by
                )
            else:
                for cand in whole_movie_candidates:
                    title = movie_data.get(cand.movie_id or 0, {}).get(
                        "title", "unknown"
                    )
                    await _mark_unexplained_delete_failures(
                        [cand.id],
                        (
                            "Media server fallback disabled and movie was not found "
                            "in any active Radarr instance"
                            + (
                                f" ({demotion_reasons[cand.id]})"
                                if cand.id in demotion_reasons
                                else ""
                            )
                        ),
                    )
                    LOG.warning(
                        f"Media server fallback disabled - skipping deletion for "
                        f"'{title}' (not found in any Radarr instance)"
                    )
        return deleted_count

    # build per-config deletion / unmonitor batches
    movies_to_delete_by_config: dict[int, list[dict[str, Any]]] = {}
    movies_to_unmonitor_by_config: dict[int, list[dict[str, Any]]] = {}
    for movie_id, config_arr_set in movie_arr_routing.items():
        movie_info = movie_data.get(movie_id, {})
        all_cand_ids = all_cand_ids_by_movie.get(movie_id, [])
        target = (
            movies_to_unmonitor_by_config
            if movie_arr_action.get(movie_id) in UNMONITOR_LIKE_ARR_ACTIONS
            else movies_to_delete_by_config
        )
        for config_id, arr_movie_id in config_arr_set:
            target.setdefault(config_id, []).append(
                {
                    "candidate_id": all_cand_ids[0] if all_cand_ids else None,
                    "all_candidate_ids": all_cand_ids,
                    "movie_id": movie_id,
                    "radarr_id": arr_movie_id,
                    "config_id": config_id,
                    "title": movie_info.get("title", ""),
                    "method": "radarr",
                    "tmdb_id": movie_info.get("tmdb_id"),
                    "target_version_ids": candidate_version_ids_by_movie.get(
                        movie_id, set()
                    ),
                }
            )

    movies_to_delete: list[dict[str, Any]] = []
    radarr_refresh_after_delete: dict[int, set[int]] = {}
    for config_id, batch in movies_to_delete_by_config.items():
        client = radarr_clients.get(config_id)
        if not client:
            continue
        LOG.info(f"Deleting {len(batch)} movies via Radarr config {config_id}")
        radarr_ids = [m["radarr_id"] for m in batch]
        try:
            await client.delete_movies(
                radarr_ids,
                add_import_exclusion=add_arr_import_exclusions_on_delete,
            )
            movies_to_delete.extend(batch)
            radarr_refresh_after_delete.setdefault(config_id, set()).update(radarr_ids)
        except PlaybackDeferred:
            raise
        except Exception as e:
            failed_candidate_ids = [
                cand_id
                for movie_info in batch
                for cand_id in movie_info.get("all_candidate_ids", [])
            ]
            detail = describe_exception(e)
            await _mark_candidate_delete_failures(
                failed_candidate_ids,
                f"Radarr delete failed for config {config_id}: {detail}",
            )
            LOG.error(
                f"Error deleting movies via Radarr config {config_id}: {detail}",
                exc_info=True,
            )

    if movies_to_delete:
        movie_events: list[dict[str, Any]] = []
        try:
            async with async_db() as db:
                # use seen_movie_ids to avoid double writes when a movie appears in
                # multiple arr configs (both Radarr_1080p and Radarr4K)
                seen_movie_ids: set[int] = set()
                for movie_info in movies_to_delete:
                    movie_id = movie_info["movie_id"]
                    already_processed = movie_id in seen_movie_ids
                    seen_movie_ids.add(movie_id)

                    result = await db.execute(
                        select(Movie)
                        .where(Movie.id == movie_id)
                        .options(selectinload(Movie.versions))
                    )
                    movie = result.scalar_one_or_none()

                    if not already_processed:
                        history_size = None
                        history_attributes = None
                        if movie:
                            delete_target_version_ids: set[int | None] = (
                                movie_info.get("target_version_ids") or set()
                            )
                            is_whole_movie = (
                                not delete_target_version_ids
                                or None in delete_target_version_ids
                            )
                            concrete_delete_target_version_ids = {
                                version_id
                                for version_id in delete_target_version_ids
                                if version_id is not None
                            }
                            # Radarr removed files, not rows. A file indexed in
                            # two libraries has a row per library, and leaving
                            # the twin behind would strand a row pointing at
                            # nothing and stop the movie from being soft-removed
                            # once its last file is gone.
                            if concrete_delete_target_version_ids:
                                concrete_delete_target_version_ids = (
                                    _expand_to_physical_siblings(
                                        concrete_delete_target_version_ids,
                                        version_info_by_movie.get(movie.id, {}),
                                        move_path_mappings,
                                        service_config_ids=version_config_ids,
                                    )
                                )
                            if is_whole_movie:
                                event_versions: list[MovieVersion | None] = [
                                    v for v in movie.versions if v.path
                                ] or [None]
                                movie.removed_at = datetime.now(UTC)
                                movie.added_at = None
                                history_size = movie.size
                                history_attributes = None
                            else:
                                target_versions = [
                                    v
                                    for v in movie.versions
                                    if v.id in concrete_delete_target_version_ids
                                ]
                                event_versions = [
                                    v for v in target_versions if v.path
                                ] or [None]
                                history_size = sum(v.size or 0 for v in target_versions)
                                history_attributes = (
                                    _build_reclaim_history_attributes(
                                        movie_version=target_versions[0]
                                    )
                                    if len(target_versions) == 1
                                    else None
                                )
                                if history_size and movie.size is not None:
                                    movie.size = max(0, movie.size - history_size)
                                if concrete_delete_target_version_ids:
                                    await detach_movie_version_references(
                                        db, concrete_delete_target_version_ids
                                    )
                                    await db.execute(
                                        delete(MovieVersion).where(
                                            MovieVersion.id.in_(
                                                concrete_delete_target_version_ids
                                            )
                                        )
                                    )
                                    await db.flush()
                                    await _soft_remove_movie_if_empty(db, movie.id)

                            for version in event_versions:
                                movie_events.append(
                                    {
                                        "title": movie.title,
                                        "tmdb_id": movie.tmdb_id,
                                        "candidate_id": movie_info["candidate_id"],
                                        "path": version.path if version else None,
                                        "service_type": version.service
                                        if version
                                        else Service.RADARR,
                                        "movie_version_id": version.id
                                        if version
                                        else None,
                                        "reclaimed_bytes": (version.size or None)
                                        if version
                                        else history_size or None,
                                    }
                                )

                        for cand_id in movie_info["all_candidate_ids"]:
                            result = await db.execute(
                                select(ReclaimCandidate).where(
                                    ReclaimCandidate.id == cand_id
                                )
                            )
                            reclaim_candidate = result.scalar_one_or_none()
                            if reclaim_candidate:
                                await db.delete(reclaim_candidate)

                        db.add(
                            ReclaimHistory(
                                approved_by=approved_by,
                                media_type=MediaType.MOVIE,
                                tmdb_id=movie_info.get("tmdb_id"),
                                name=movie_info.get("title"),
                                size=history_size if movie else None,
                                attributes=history_attributes if movie else None,
                            )
                        )

                await db.commit()

            unique_deleted = len({m["movie_id"] for m in movies_to_delete})
            deleted_count += unique_deleted
            LOG.info(f"Successfully deleted {unique_deleted} movies via Radarr")
            for event in movie_events:
                await _dispatch_reclaim_event(
                    action="deleted",
                    media_type=MediaType.MOVIE,
                    **event,
                )
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.error(f"Error finalizing movie deletion state: {e}", exc_info=True)
        # Radarr already removed the files, so the media server only needs to be
        # told to re-check the paths.  Without this it keeps serving an entry
        # whose files are gone and the next sync re-imports the movie.
        await _reconcile_media_server_after_delete(
            item_id=None,
            paths=[event.get("path") for event in movie_events],
            allow_delete_item=False,
            context="movie delete cleanup",
        )
        await _best_effort_radarr_rescan(
            radarr_refresh_after_delete,
            context="movie delete cleanup",
        )

    # process unmonitor batches: mark unmonitored in Radarr, then delete files + media server
    movies_to_unmonitor: list[dict[str, Any]] = []
    radarr_refresh_after_unmonitor: dict[int, set[int]] = {}
    for config_id, batch in movies_to_unmonitor_by_config.items():
        client = radarr_clients.get(config_id)
        if not client:
            continue
        LOG.info(f"Unmonitoring {len(batch)} movies via Radarr config {config_id}")
        radarr_ids = [m["radarr_id"] for m in batch]
        try:
            await client.unmonitor_movies(radarr_ids)
            movies_to_unmonitor.extend(batch)
            radarr_refresh_after_unmonitor.setdefault(config_id, set()).update(
                radarr_ids
            )
        except PlaybackDeferred:
            raise
        except Exception as e:
            failed_candidate_ids = [
                cand_id
                for movie_info in batch
                for cand_id in movie_info.get("all_candidate_ids", [])
            ]
            detail = describe_exception(e)
            await _mark_candidate_delete_failures(
                failed_candidate_ids,
                f"Radarr unmonitor failed for config {config_id}: {detail}",
            )
            LOG.error(
                f"Error unmonitoring movies via Radarr config {config_id}: {detail}",
                exc_info=True,
            )

    if movies_to_unmonitor:
        unmonitor_events: list[dict[str, Any]] = []
        path_mappings = await _load_path_mappings()
        unmonitor_service_type: Service | None = service_manager.main_media_server_type
        try:
            async with async_db() as db:
                seen_unmonitor_ids: set[int] = set()
                for movie_info in movies_to_unmonitor:
                    movie_id = movie_info["movie_id"]
                    already_processed = movie_id in seen_unmonitor_ids
                    seen_unmonitor_ids.add(movie_id)
                    keep_files = movie_arr_action.get(movie_id) == "unmonitor_only"
                    exclusion_attributes: dict[str, str] = {}

                    result = await db.execute(
                        select(Movie)
                        .where(Movie.id == movie_id)
                        .options(selectinload(Movie.versions))
                    )
                    movie = result.scalar_one_or_none()

                    if not already_processed:
                        if movie:
                            # determine whether this is a whole-movie or version specific operation
                            unmonitor_target_version_ids: set[int | None] = (
                                movie_info.get("target_version_ids") or set()
                            )
                            is_whole_movie = (
                                not unmonitor_target_version_ids
                                or None in unmonitor_target_version_ids
                            )
                            concrete_unmonitor_target_version_ids: set[int] = {
                                ver_id
                                for ver_id in unmonitor_target_version_ids
                                if ver_id is not None
                            }

                            if not keep_files:
                                locally_removed_version_ids: set[int] = set()
                                # why files were not removed, for the error
                                removal_notes: list[str] = []
                                # Capture existing paths before removal: resolve_path only
                                # returns paths that still exist.
                                exclusion_source_paths = (
                                    [
                                        resolve_path(
                                            v.path,
                                            path_mappings,
                                            service_type=v.service.value,
                                            service_config_id=version_config_ids.get(
                                                v.service
                                            ),
                                        )
                                        for v in movie.versions
                                        if is_whole_movie
                                        or v.id in unmonitor_target_version_ids
                                    ]
                                    if movie_arr_action.get(movie_id)
                                    == ARR_ACTION_LIST_EXCLUSION
                                    else []
                                )
                                # delete files from disk (only for candidate version(s)).
                                # sibling_cleanup matches by file stem so it naturally scopes
                                # to subtitles/nfo files belonging to that specific version.
                                for ver in movie.versions:
                                    if (
                                        not is_whole_movie
                                        and ver.id not in unmonitor_target_version_ids
                                    ):
                                        continue  # preserve non candidate version files
                                    if not ver.path:
                                        removal_notes.append(
                                            f"no file path is recorded for the "
                                            f"{ver.service.value.title()} version"
                                        )
                                        continue
                                    local_path = resolve_path(
                                        ver.path,
                                        path_mappings,
                                        service_type=ver.service.value,
                                        service_config_id=version_config_ids.get(
                                            ver.service
                                        ),
                                    )
                                    if not local_path:
                                        removal_notes.append(
                                            f"{ver.service.value.title()} file "
                                            f"'{ver.path}' "
                                            "was not found by Reclaimerr, as-is or "
                                            "through a path mapping"
                                        )
                                        continue
                                    try:
                                        await playback_checkpoint(
                                            path=str(local_path),
                                            directory=False,
                                            siblings=True,
                                        )
                                        sibling_cleanup(local_path)
                                        if not local_path.exists():
                                            locally_removed_version_ids.add(ver.id)
                                        else:
                                            removal_notes.append(
                                                f"'{local_path}' still exists after "
                                                "removal"
                                            )
                                        playback_step_completed(
                                            "Cleaned up matching files at "
                                            + str(local_path)
                                        )
                                    except PlaybackDeferred:
                                        raise
                                    except Exception as fs_err:
                                        removal_notes.append(
                                            f"could not remove '{local_path}': "
                                            f"{describe_exception(fs_err)}"
                                        )
                                        LOG.warning(
                                            f"sibling_cleanup failed for '{ver.path}': {fs_err}"
                                        )
                                removal_reason = "Movie files not removed: " + (
                                    "; ".join(dict.fromkeys(removal_notes))
                                    or "no file is recorded for this movie"
                                )

                                # keep the media server library in sync with the
                                # files we just removed
                                service_versions: list[MovieVersion] = []
                                if unmonitor_service_type is not None:
                                    if is_whole_movie:
                                        service_versions = [
                                            v
                                            for v in movie.versions
                                            if v.service == unmonitor_service_type
                                        ]
                                    else:
                                        # version only (only include candidate versions)
                                        service_versions = [
                                            v
                                            for v in movie.versions
                                            if v.service == unmonitor_service_type
                                            and v.id in unmonitor_target_version_ids
                                        ]
                                    handled_item_ids: set[str] = set()
                                    for ver in service_versions:
                                        if ver.service_item_id in handled_item_ids:
                                            continue
                                        handled_item_ids.add(ver.service_item_id)
                                        item_files_removed = all(
                                            v.id in locally_removed_version_ids
                                            for v in service_versions
                                            if v.service_item_id == ver.service_item_id
                                        )
                                        # a kept version sharing this media server
                                        # item (e.g. a multi version Plex entry on
                                        # one ratingKey) must never be deleted with
                                        # it - a path scan still refreshes it safely
                                        shares_item_with_kept_version = (
                                            not is_whole_movie
                                            and any(
                                                v.service_item_id == ver.service_item_id
                                                for v in movie.versions
                                                if v.service == unmonitor_service_type
                                                and v.id
                                                not in unmonitor_target_version_ids
                                            )
                                        )
                                        try:
                                            await _reconcile_media_server_after_delete(
                                                item_id=ver.service_item_id,
                                                paths=[ver.path],
                                                allow_delete_item=(
                                                    media_server_fallback_enabled
                                                    and not shares_item_with_kept_version
                                                    and not item_files_removed
                                                ),
                                                context=f"movie cleanup '{movie.title}'",
                                                require_removal=not item_files_removed,
                                            )
                                        except PlaybackDeferred:
                                            raise
                                        except Exception as e:
                                            # only raised when files were not removed
                                            raise ValueError(
                                                f"{removal_reason} | then: "
                                                f"{describe_exception(e)}"
                                            ) from e

                                if (
                                    unmonitor_service_type is None
                                    or not service_versions
                                ):
                                    target_versions = [
                                        v
                                        for v in movie.versions
                                        if is_whole_movie
                                        or v.id in unmonitor_target_version_ids
                                    ]
                                    if not target_versions or any(
                                        v.id not in locally_removed_version_ids
                                        for v in target_versions
                                    ):
                                        raise ValueError(
                                            f"{removal_reason} | then: no main media "
                                            "server item is linked to delete it "
                                            "through instead"
                                        )

                                if (
                                    movie_arr_action.get(movie_id)
                                    == ARR_ACTION_LIST_EXCLUSION
                                ):
                                    try:
                                        local_targets = exclusion_source_paths
                                        if not local_targets or any(
                                            p is None or p.exists()
                                            for p in local_targets
                                        ):
                                            raise ValueError(
                                                "Could not confirm movie files were removed; exclusion not added"
                                            )
                                        for info in movies_to_unmonitor:
                                            if info["movie_id"] == movie_id:
                                                await radarr_clients[
                                                    info["config_id"]
                                                ].add_import_exclusion(
                                                    info["radarr_id"]
                                                )
                                        exclusion_attributes = {
                                            "arr_list_exclusion": "added"
                                        }
                                    except Exception as exc:
                                        LOG.warning(
                                            f"Radarr list exclusion failed: {exc}"
                                        )
                                        exclusion_attributes = {
                                            "arr_list_exclusion": "failed",
                                            "arr_list_exclusion_error": summarize_error_message(
                                                str(exc)
                                            )
                                            or "List exclusion failed",
                                        }

                                # only soft delete the movie record when all versions are removed
                                if is_whole_movie:
                                    movie.removed_at = datetime.now(UTC)
                                    movie.added_at = None
                                elif concrete_unmonitor_target_version_ids:
                                    target_versions = [
                                        v
                                        for v in movie.versions
                                        if v.id in concrete_unmonitor_target_version_ids
                                    ]
                                    deleted_size = sum(
                                        v.size or 0 for v in target_versions
                                    )
                                    if deleted_size and movie.size is not None:
                                        movie.size = max(0, movie.size - deleted_size)
                                    await detach_movie_version_references(
                                        db, concrete_unmonitor_target_version_ids
                                    )
                                    await db.execute(
                                        delete(MovieVersion).where(
                                            MovieVersion.id.in_(
                                                concrete_unmonitor_target_version_ids
                                            )
                                        )
                                    )
                                    await db.flush()
                                    await _soft_remove_movie_if_empty(db, movie.id)
                            # "unmonitor_only" leaves the movie/version records and
                            # files exactly as-is - only the Radarr entry (unmonitored
                            # above) changes.
                            event_versions = [
                                v
                                for v in movie.versions
                                if v.path
                                and (
                                    is_whole_movie
                                    or v.id in concrete_unmonitor_target_version_ids
                                )
                            ] or [None]
                            for version in event_versions:
                                unmonitor_events.append(
                                    {
                                        "action": "unmonitored_only"
                                        if keep_files
                                        else "unmonitored",
                                        "title": movie.title,
                                        "tmdb_id": movie.tmdb_id,
                                        "candidate_id": movie_info["candidate_id"],
                                        "path": version.path if version else None,
                                        "service_type": version.service
                                        if version
                                        else Service.RADARR,
                                        "movie_version_id": version.id
                                        if version
                                        else None,
                                        "reclaimed_bytes": (
                                            version.size
                                            if version
                                            else movie.size
                                            if is_whole_movie
                                            else None
                                        )
                                        or None,
                                    }
                                )

                        for cand_id in movie_info["all_candidate_ids"]:
                            result = await db.execute(
                                select(ReclaimCandidate).where(
                                    ReclaimCandidate.id == cand_id
                                )
                            )
                            reclaim_candidate = result.scalar_one_or_none()
                            if reclaim_candidate:
                                await db.delete(reclaim_candidate)

                        db.add(
                            ReclaimHistory(
                                approved_by=approved_by,
                                media_type=MediaType.MOVIE,
                                tmdb_id=movie_info.get("tmdb_id"),
                                name=movie_info.get("title"),
                                size=movie.size if movie else None,
                                attributes=exclusion_attributes or None,
                                action="unmonitored_only"
                                if keep_files
                                else "unmonitored",
                            )
                        )

                await db.commit()

            unique_unmonitored = len(seen_unmonitor_ids)
            deleted_count += unique_unmonitored
            LOG.info(f"Successfully unmonitored {unique_unmonitored} movies via Radarr")
            for event in unmonitor_events:
                await _dispatch_reclaim_event(
                    media_type=MediaType.MOVIE,
                    **event,
                )
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.error(f"Error finalizing movie unmonitor state: {e}", exc_info=True)
            await _mark_candidate_delete_failures(
                [
                    cid
                    for info in movies_to_unmonitor
                    for cid in info["all_candidate_ids"]
                ],
                f"Movie removal could not be completed: {describe_exception(e)}",
            )
        await _best_effort_radarr_rescan(
            radarr_refresh_after_unmonitor,
            context="movie unmonitor cleanup",
        )

    # fallback to media server for whole-movie candidates not handled by any arr instance
    if whole_movie_candidates:
        movies_handled_ids = {
            m["movie_id"] for m in movies_to_delete + movies_to_unmonitor
        }
        unhandled = [
            c for c in whole_movie_candidates if c.movie_id not in movies_handled_ids
        ]
        # "unmonitor_only" never deletes files, including via the media server
        # fallback - if no Radarr instance could be found to unmonitor, there
        # is nothing safe to do, so leave the file untouched.
        unmonitor_only_unhandled = [
            c
            for c in unhandled
            if movie_arr_action.get(c.movie_id or 0) == "unmonitor_only"
        ]
        for cand in unmonitor_only_unhandled:
            title = movie_data.get(cand.movie_id or 0, {}).get("title", "unknown")
            await _mark_unexplained_delete_failures(
                [cand.id],
                (
                    "Unmonitor Only: no active Radarr instance is tracking this "
                    "movie, so there is nothing to unmonitor; the file was left "
                    "untouched by design"
                ),
            )
            LOG.info(
                f"Unmonitor Only - skipping '{title}' (not tracked by any Radarr "
                f"instance, file left untouched)"
            )
        media_fallback_candidates = [
            c for c in unhandled if c not in unmonitor_only_unhandled
        ]
        if media_fallback_candidates:
            if media_server_fallback_enabled:
                deleted_count += await _delete_movies_via_media_server(
                    media_fallback_candidates, [], approved_by
                )
            else:
                for cand in media_fallback_candidates:
                    title = movie_data.get(cand.movie_id or 0, {}).get(
                        "title", "unknown"
                    )
                    await _mark_unexplained_delete_failures(
                        [cand.id],
                        (
                            "Media server fallback disabled and movie was not handled "
                            "by any active Radarr instance"
                        ),
                    )
                    LOG.warning(
                        f"Media server fallback disabled - skipping deletion for "
                        f"'{title}' (not handled by any Radarr instance)"
                    )

    return deleted_count


async def _delete_series_candidates(
    restrict_to_ids: frozenset[int] | None = None,
    approved_by: str = "system",
    *,
    pressure_dispatch: _PressureDispatch | None = None,
) -> int:
    """Delete series candidates. Returns count of deleted series."""
    deleted_count = 0
    pressure_target = pressure_dispatch.target if pressure_dispatch else None

    # load fallback toggle + move settings from settings
    async with async_db() as db:
        settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
        media_server_fallback_enabled = (
            settings_row.media_server_fallback_enabled if settings_row else True
        )
        default_arr_delete_behavior = _coerce_arr_delete_fallback(
            settings_row.default_arr_delete_behavior if settings_row else None
        )
        add_arr_import_exclusions_on_delete = (
            settings_row.add_arr_import_exclusions_on_delete if settings_row else True
        )
        favorites_ignore_enabled = (
            bool(settings_row.favorites_ignore_enabled) if settings_row else False
        )
        favorites_protect_all_users = (
            bool(settings_row.favorites_protect_all_users) if settings_row else False
        )
        favorites_usernames = {
            _normalize_favorites_username(str(raw))
            for raw in (
                (settings_row.favorites_usernames or []) if settings_row else []
            )
            if str(raw).strip()
        }
    # get all series candidates from database
    async with async_db() as db:
        query = (
            select(ReclaimCandidate)
            .join(Series, ReclaimCandidate.series_id == Series.id)
            .where(ReclaimCandidate.media_type == MediaType.SERIES)
            .where(_is_series_scope(ReclaimCandidate))
            .where(Series.removed_at.is_(None))
        )
        if restrict_to_ids:
            query = query.where(ReclaimCandidate.id.in_(restrict_to_ids))
        candidates = (await db.execute(query)).scalars().all()

        if not candidates:
            LOG.debug("No series candidates to delete")
            return 0

        if favorites_ignore_enabled:
            (
                candidates,
                skipped_for_favorites,
            ) = await _filter_series_candidates_by_favorites(
                db,
                candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            if skipped_for_favorites:
                LOG.info(
                    f"Skipped {skipped_for_favorites} series candidate(s) due to favorites protection"
                )
            if not candidates:
                LOG.info("All series candidates skipped due to favorites protection")
                return 0

        LOG.info(f"Found {len(candidates)} series candidates to evaluate for deletion")

    # load rules for arr_action resolution
    series_rule_ids = {rid for c in candidates for rid in (c.matched_rule_ids or [])}
    async with async_db() as db:
        series_rules_by_id: dict[int, ReclaimRule] = {}
        if series_rule_ids:
            series_rules_by_id = {
                r.id: r
                for r in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(series_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    # determine per-series action ("delete" or "unmonitor")
    series_arr_action: dict[int, ArrDeleteAction] = {}
    for cand in candidates:
        if cand.series_id:
            action = _get_arr_action(
                cand, series_rules_by_id, default_arr_delete_behavior
            )
            series_arr_action[cand.series_id] = _merge_arr_action(
                series_arr_action.get(cand.series_id),
                action,
            )

    async with async_db() as db:
        # load series data + all arr refs (with stored arr_series_path for path routing)
        result = await db.execute(
            select(
                Series.id,
                Series.title,
                Series.tmdb_id,
                SeriesArrRef.service_config_id,
                SeriesArrRef.arr_series_id,
                SeriesArrRef.arr_series_path,
            )
            .join(ReclaimCandidate, Series.id == ReclaimCandidate.series_id)
            .outerjoin(SeriesArrRef, SeriesArrRef.series_id == Series.id)
            .where(ReclaimCandidate.media_type == MediaType.SERIES)
            .where(Series.removed_at.is_(None))
        )
        rows = result.all()
        series_data: dict[int, dict[str, Any]] = {}
        for (
            series_id,
            title,
            tmdb_id,
            config_id,
            arr_series_id,
            arr_series_path,
        ) in rows:
            info = series_data.setdefault(
                series_id,
                {"title": title, "tmdb_id": tmdb_id, "refs": []},
            )
            if config_id is not None and arr_series_id is not None:
                info["refs"].append((config_id, arr_series_id, arr_series_path))

    sonarr_clients = service_manager.sonarr_clients()
    if not sonarr_clients and service_manager.sonarr:
        sonarr_clients = {0: service_manager.sonarr}

    # Route each candidate to ALL matching Sonarr instances.
    # Series-level candidates don't have a per-version path, so we route to every
    # Sonarr instance that tracks this series (arr_series_path used when available
    # for disambiguation in multi-Sonarr setups; falls back to config_id membership).
    # series_id -> set of (config_id, arr_series_id)
    series_arr_routing: dict[int, set[tuple[int, int]]] = {}

    if sonarr_clients:
        for candidate in candidates:
            if candidate.series_id is None:
                continue
            series_info = series_data.get(candidate.series_id)
            if not series_info:
                continue
            allowed_config_ids = (
                {pressure_target.config_id}
                if pressure_target is not None
                else _candidate_arr_config_ids(candidate, series_rules_by_id, "sonarr")
            )
            for config_id, arr_series_id, _ in series_info["refs"]:
                if config_id in sonarr_clients and (
                    allowed_config_ids is None or config_id in allowed_config_ids
                ):
                    series_arr_routing.setdefault(candidate.series_id, set()).add(
                        (config_id, arr_series_id)
                    )

    if pressure_target is not None and (
        series_arr_routing
        != {
            pressure_target.media_id: {
                (pressure_target.config_id, pressure_target.arr_id)
            }
        }
        or series_arr_action.get(pressure_target.media_id) != "delete"
    ):
        raise PressureUnavailable("The Sonarr route or action changed before deletion")

    series_to_delete_by_config: dict[int, list[dict[str, Any]]] = {}
    series_to_unmonitor_by_config: dict[int, list[dict[str, Any]]] = {}
    for series_id, config_arr_set in series_arr_routing.items():
        series_info = series_data.get(series_id, {})
        candidate_id = next(
            (c.id for c in candidates if c.series_id == series_id), None
        )
        target = (
            series_to_unmonitor_by_config
            if series_arr_action.get(series_id) in UNMONITOR_LIKE_ARR_ACTIONS
            else series_to_delete_by_config
        )
        for config_id, arr_series_id in config_arr_set:
            target.setdefault(config_id, []).append(
                {
                    "candidate_id": candidate_id,
                    "series_id": series_id,
                    "sonarr_id": arr_series_id,
                    "title": series_info.get("title", ""),
                    "method": "sonarr",
                    "tmdb_id": series_info.get("tmdb_id"),
                }
            )

    series_to_delete: list[dict[str, Any]] = []
    confirmed_series_routes: dict[int, set[tuple[int, int]]] = {}
    sonarr_refresh_after_delete: dict[int, set[int]] = {}
    for config_id, batch in series_to_delete_by_config.items():
        client = sonarr_clients.get(config_id)
        if not client:
            continue
        LOG.info(f"Deleting {len(batch)} series via Sonarr config {config_id}")
        for series_info in batch:
            # one failure must not mark the rest of the batch, nor hide which
            # series failed, nor drop series Sonarr already removed
            try:
                if pressure_target is None:
                    await client.delete_series(
                        series_info["sonarr_id"],
                        delete_files=True,
                        add_import_exclusion=add_arr_import_exclusions_on_delete,
                    )
                else:
                    if (
                        pressure_target.client is not client
                        or pressure_target.config_id != config_id
                        or pressure_target.arr_id != series_info["sonarr_id"]
                        or pressure_target.candidate_id != series_info["candidate_id"]
                    ):
                        raise PressureUnavailable(
                            "The Sonarr route changed before deletion"
                        )
                    assert pressure_dispatch is not None
                    for index, file in enumerate(pressure_target.files):
                        await client.delete_episode_file(
                            file.id,
                            before_delete=partial(
                                _verify_pressure_dispatch,
                                pressure_dispatch,
                                allow_stop=index == 0,
                            ),
                        )
                    await pressure_target.verify_removed()
                    if await pressure_target.arr_files():
                        raise PressureUnavailable(
                            "New files appeared under the Sonarr entry"
                        )
                    await client.delete_series(
                        pressure_target.arr_id,
                        delete_files=False,
                        add_import_exclusion=add_arr_import_exclusions_on_delete,
                    )
            except (PlaybackDeferred, _PressureDispatchAborted):
                raise
            except Exception as e:
                detail = describe_exception(e)
                await _mark_candidate_delete_failures(
                    [series_info.get("candidate_id")],
                    f"Sonarr (config {config_id}) could not delete "
                    f"'{series_info['title']}': {detail}",
                )
                LOG.error(
                    f"Error deleting series '{series_info['title']}' "
                    f"(sonarr_id={series_info['sonarr_id']}) via Sonarr config "
                    f"{config_id}: {detail}",
                    exc_info=True,
                )
                continue
            series_to_delete.append(series_info)
            confirmed_series_routes.setdefault(series_info["series_id"], set()).add(
                (config_id, series_info["sonarr_id"])
            )
            sonarr_refresh_after_delete.setdefault(config_id, set()).add(
                int(series_info["sonarr_id"])
            )

    if series_to_delete:
        series_events: list[dict[str, Any]] = []
        try:
            async with async_db() as db:
                # deduplicate: a series may appear in multiple Sonarr instances
                seen_series_ids: set[int] = set()
                for series_info in series_to_delete:
                    series_id = series_info["series_id"]
                    already_processed = series_id in seen_series_ids
                    seen_series_ids.add(series_id)

                    if already_processed:
                        continue

                    result = await db.execute(
                        select(Series)
                        .where(Series.id == series_id)
                        .options(selectinload(Series.service_refs))
                    )
                    series = result.scalar_one_or_none()
                    if series:
                        series.removed_at = datetime.now(UTC)
                        series.added_at = None
                        reclaimed_bytes = None
                        if pressure_target is not None:
                            reclaimed_bytes = sum(
                                file.size for file in pressure_target.files
                            )
                        elif all(
                            (config_id, arr_id) in confirmed_series_routes[series_id]
                            for config_id, arr_id, _ in series_data[series_id]["refs"]
                        ):
                            reclaimed_bytes = series.size or None
                        event_refs = [r for r in series.service_refs if r.path] or [
                            None
                        ]
                        for ref in event_refs:
                            series_events.append(
                                {
                                    "title": series.title,
                                    "tmdb_id": series.tmdb_id,
                                    "candidate_id": series_info["candidate_id"],
                                    "path": ref.path if ref else None,
                                    "service_type": ref.service
                                    if ref
                                    else Service.SONARR,
                                    "reclaimed_bytes": reclaimed_bytes,
                                }
                            )

                    result = await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.id == series_info["candidate_id"]
                        )
                    )
                    reclaim_candidate = result.scalar_one_or_none()
                    if reclaim_candidate:
                        await db.delete(reclaim_candidate)

                    series_tmdb_id = series_info.get("tmdb_id")
                    if service_manager.has_seerr and series and series_tmdb_id:
                        try:
                            await _reset_seerr_tv_requests(series_tmdb_id)
                        except PlaybackDeferred:
                            raise
                        except Exception as e:
                            LOG.warning(
                                f"Failed to reset Seerr request for {series_info['title']}: {e}"
                            )

                    db.add(
                        ReclaimHistory(
                            approved_by=approved_by,
                            media_type=MediaType.SERIES,
                            tmdb_id=series_info.get("tmdb_id"),
                            name=series_info.get("title"),
                            size=series.size if series else None,
                        )
                    )

                await db.commit()

            unique_deleted = len({s["series_id"] for s in series_to_delete})
            deleted_count += unique_deleted
            LOG.info(f"Successfully deleted {unique_deleted} series via Sonarr")
            for event in series_events:
                await _dispatch_reclaim_event(
                    action="deleted",
                    media_type=MediaType.SERIES,
                    **event,
                )
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.error(f"Error finalizing series deletion state: {e}", exc_info=True)
        # Sonarr already removed the files, so the media server only needs to be
        # told to re-check the paths.
        await _reconcile_media_server_after_delete(
            item_id=None,
            paths=[event.get("path") for event in series_events],
            allow_delete_item=False,
            context="series delete cleanup",
        )
        await _best_effort_sonarr_refresh(
            sonarr_refresh_after_delete,
            context="series delete cleanup",
        )

    if pressure_target is not None:
        return deleted_count

    # process unmonitor batches: mark unmonitored in Sonarr, then delete files + media server
    series_to_unmonitor: list[dict[str, Any]] = []
    sonarr_refresh_after_unmonitor: dict[int, set[int]] = {}
    for config_id, batch in series_to_unmonitor_by_config.items():
        client = sonarr_clients.get(config_id)
        if not client:
            continue
        LOG.info(f"Unmonitoring {len(batch)} series via Sonarr config {config_id}")
        sonarr_ids = [s["sonarr_id"] for s in batch]
        try:
            await client.unmonitor_series(sonarr_ids)
            series_to_unmonitor.extend(batch)
            sonarr_refresh_after_unmonitor.setdefault(config_id, set()).update(
                sonarr_ids
            )
        except PlaybackDeferred:
            raise
        except Exception as e:
            await _mark_candidate_delete_failures(
                [series_info.get("candidate_id") for series_info in batch],
                f"Sonarr unmonitor failed for config {config_id}: "
                f"{describe_exception(e)}",
            )
            LOG.error(
                f"Error unmonitoring series via Sonarr config {config_id}: {e}",
                exc_info=True,
            )

    if series_to_unmonitor:
        unmonitor_series_events: list[dict[str, Any]] = []
        path_mappings_series = await _load_path_mappings()
        unmonitor_svc_type: Service | None = service_manager.main_media_server_type
        try:
            async with async_db() as db:
                seen_series_unmonitor: set[int] = set()
                for series_info in series_to_unmonitor:
                    series_id = series_info["series_id"]
                    if series_id in seen_series_unmonitor:
                        continue
                    seen_series_unmonitor.add(series_id)
                    keep_files = series_arr_action.get(series_id) == "unmonitor_only"

                    result = await db.execute(
                        select(Series)
                        .where(Series.id == series_id)
                        .options(selectinload(Series.service_refs))
                    )
                    series = result.scalar_one_or_none()

                    if series:
                        if not keep_files:
                            locally_removed = False
                            # why the folder was not removed, for the error
                            removal_notes: list[str] = []
                            # delete series folder from disk using arr_series_path
                            s_refs = series_data.get(series_id, {}).get("refs", [])
                            for ref_config_id, _, arr_series_path in s_refs:
                                if not arr_series_path:
                                    continue
                                initial_path = Path(arr_series_path)
                                local_path: Path | None = initial_path
                                if not initial_path.exists():
                                    local_path = resolve_path(
                                        arr_series_path,
                                        path_mappings_series,
                                        service_type="sonarr",
                                        service_config_id=ref_config_id,
                                    )
                                if not (local_path and local_path.exists()):
                                    removal_notes.append(
                                        f"Sonarr folder '{arr_series_path}' was not "
                                        "found by Reclaimerr, as-is or through a "
                                        "path mapping"
                                    )
                                    continue
                                try:
                                    await playback_checkpoint(
                                        path=str(local_path), directory=True
                                    )
                                    with operation_step(
                                        "filesystem_cleanup",
                                        path=local_path,
                                        subject="directory",
                                    ):
                                        shutil.rmtree(str(local_path))
                                    locally_removed = not local_path.exists()
                                    playback_step_completed(
                                        "Removed folder " + str(local_path)
                                    )
                                    LOG.info(f"Removed series folder: {local_path}")
                                    if not locally_removed:
                                        removal_notes.append(
                                            f"'{local_path}' still exists after removal"
                                        )
                                except PlaybackDeferred:
                                    raise
                                except Exception as fs_err:
                                    removal_notes.append(
                                        f"could not remove '{local_path}': "
                                        f"{describe_exception(fs_err)}"
                                    )
                                    LOG.warning(
                                        f"shutil.rmtree failed for series '{series.title}' "
                                        f"at '{local_path}': {fs_err}"
                                    )
                                break  # only delete the matched folder once
                            removal_reason = "Series folder not removed: " + (
                                "; ".join(removal_notes)
                                or "Sonarr reported no folder path for it"
                            )

                            # keep the media server library in sync with the
                            # folder we just removed
                            media_ref = next(
                                (
                                    r
                                    for r in series.service_refs
                                    if r.service == unmonitor_svc_type
                                ),
                                None,
                            )
                            if media_ref is not None:
                                try:
                                    await _reconcile_media_server_after_delete(
                                        item_id=media_ref.service_id,
                                        paths=[media_ref.path],
                                        allow_delete_item=media_server_fallback_enabled
                                        and not locally_removed,
                                        context=f"series cleanup '{series.title}'",
                                        require_removal=not locally_removed,
                                    )
                                except PlaybackDeferred:
                                    raise
                                except Exception as e:
                                    # only raised when the folder was not removed
                                    raise ValueError(
                                        f"{removal_reason} | then: "
                                        f"{describe_exception(e)}"
                                    ) from e
                            elif not locally_removed:
                                raise ValueError(
                                    f"{removal_reason} | then: no main media server "
                                    "item is linked to delete it through instead"
                                )

                            series.removed_at = datetime.now(UTC)
                            series.added_at = None
                        # "unmonitor_only" leaves the series record and its files
                        # exactly as-is - only the Sonarr entry (unmonitored above)
                        # changes.
                        for ref in series.service_refs:
                            if ref.path:
                                unmonitor_series_events.append(
                                    {
                                        "action": "unmonitored_only"
                                        if keep_files
                                        else "unmonitored",
                                        "title": series.title,
                                        "tmdb_id": series.tmdb_id,
                                        "candidate_id": series_info["candidate_id"],
                                        "path": ref.path,
                                        "service_type": ref.service,
                                        "reclaimed_bytes": series.size or None,
                                    }
                                )

                    result = await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.id == series_info["candidate_id"]
                        )
                    )
                    reclaim_candidate = result.scalar_one_or_none()
                    if reclaim_candidate:
                        await db.delete(reclaim_candidate)

                    series_tmdb_id = series_info.get("tmdb_id")
                    if service_manager.has_seerr and series and series_tmdb_id:
                        try:
                            await _reset_seerr_tv_requests(series_tmdb_id)
                        except PlaybackDeferred:
                            raise
                        except Exception as e:
                            LOG.warning(
                                f"Failed to reset Seerr request for {series_info['title']}: {e}"
                            )

                    db.add(
                        ReclaimHistory(
                            approved_by=approved_by,
                            media_type=MediaType.SERIES,
                            tmdb_id=series_info.get("tmdb_id"),
                            name=series_info.get("title"),
                            size=series.size if series else None,
                            action="unmonitored_only" if keep_files else "unmonitored",
                        )
                    )

                await db.commit()

            unique_unmonitored_series = len(seen_series_unmonitor)
            deleted_count += unique_unmonitored_series
            LOG.info(
                f"Successfully unmonitored {unique_unmonitored_series} series via Sonarr"
            )
            for event in unmonitor_series_events:
                await _dispatch_reclaim_event(
                    media_type=MediaType.SERIES,
                    **event,
                )
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.error(f"Error finalizing series unmonitor state: {e}", exc_info=True)
            await _mark_candidate_delete_failures(
                [info["candidate_id"] for info in series_to_unmonitor],
                f"Series removal could not be completed: {describe_exception(e)}",
            )
        await _best_effort_sonarr_refresh(
            sonarr_refresh_after_unmonitor,
            context="series unmonitor cleanup",
        )

    # fallback to media server deletion for candidates not handled by any Sonarr instance
    series_handled_ids = {
        s["series_id"] for s in series_to_delete + series_to_unmonitor
    }
    unhandled = [c for c in candidates if c.series_id not in series_handled_ids]
    # "unmonitor_only" never deletes files, including via the media server
    # fallback - if no Sonarr instance could be found to unmonitor, there is
    # nothing safe to do, so leave the file untouched.
    unmonitor_only_unhandled = [
        c
        for c in unhandled
        if series_arr_action.get(c.series_id or 0) == "unmonitor_only"
    ]
    for cand in unmonitor_only_unhandled:
        title = series_data.get(cand.series_id or 0, {}).get("title", "unknown")
        await _mark_unexplained_delete_failures(
            [cand.id],
            (
                "Unmonitor Only: no active Sonarr instance is tracking this "
                "series, so there is nothing to unmonitor; the files were left "
                "untouched by design"
            ),
        )
        LOG.info(
            f"Unmonitor Only - skipping '{title}' (not tracked by any Sonarr "
            f"instance, files left untouched)"
        )
    media_fallback_candidates = [
        c for c in unhandled if c not in unmonitor_only_unhandled
    ]
    if media_fallback_candidates:
        if media_server_fallback_enabled:
            deleted_count += await _delete_series_via_media_server(
                media_fallback_candidates, [], approved_by
            )
        else:
            for cand in media_fallback_candidates:
                title = series_data.get(cand.series_id or 0, {}).get("title", "unknown")
                await _mark_unexplained_delete_failures(
                    [cand.id],
                    (
                        "Media server fallback disabled and series was not handled "
                        "by any active Sonarr instance"
                    ),
                )
                LOG.warning(
                    f"Media server fallback disabled - skipping deletion for "
                    f"'{title}' (not handled by any Sonarr instance)"
                )

    return deleted_count


@candidate_scope
async def _delete_season_candidates(
    restrict_to_ids: frozenset[int] | None = None,
    approved_by: str = "system",
    *,
    pressure_dispatch: _PressureDispatch | None = None,
) -> int:
    """Delete season-level candidates.  Tries Sonarr first; falls back to media server.

    Returns count of seasons successfully deleted.
    """
    deleted_count = 0

    # load fallback toggle from settings
    async with async_db() as db:
        settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
        media_server_fallback_enabled = (
            settings_row.media_server_fallback_enabled if settings_row else True
        )
        default_arr_delete_behavior = _coerce_arr_delete_fallback(
            settings_row.default_arr_delete_behavior if settings_row else None
        )
        add_arr_import_exclusions_on_delete = (
            settings_row.add_arr_import_exclusions_on_delete if settings_row else True
        )
        favorites_ignore_enabled = (
            bool(settings_row.favorites_ignore_enabled) if settings_row else False
        )
        favorites_protect_all_users = (
            bool(settings_row.favorites_protect_all_users) if settings_row else False
        )
        favorites_usernames = {
            _normalize_favorites_username(str(raw))
            for raw in (
                (settings_row.favorites_usernames or []) if settings_row else []
            )
            if str(raw).strip()
        }
        path_mappings: list[dict[str, Any]] = (
            settings_row.path_mappings or [] if settings_row else []
        )

    async with async_db() as db:
        query = (
            select(ReclaimCandidate)
            .join(Season, ReclaimCandidate.season_id == Season.id)
            .join(Series, ReclaimCandidate.series_id == Series.id)
            .where(ReclaimCandidate.media_type == MediaType.SERIES)
            .where(_is_season_scope(ReclaimCandidate))
            .where(Series.removed_at.is_(None))
        )
        if restrict_to_ids:
            query = query.where(ReclaimCandidate.id.in_(restrict_to_ids))
        candidates = (await db.execute(query)).scalars().all()
        if favorites_ignore_enabled and candidates:
            (
                candidates,
                skipped_for_favorites,
            ) = await _filter_series_candidates_by_favorites(
                db,
                candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            if skipped_for_favorites:
                LOG.info(
                    f"Skipped {skipped_for_favorites} season candidate(s) due to favorites protection"
                )

    if not candidates:
        LOG.debug("No season candidates to delete")
        return 0

    LOG.info(f"Found {len(candidates)} season candidates to evaluate for deletion")
    sonarr_refresh_after_season_ops: dict[int, set[int]] = {}

    # load rules for arr_action resolution
    season_rule_ids = {rid for c in candidates for rid in (c.matched_rule_ids or [])}
    async with async_db() as db:
        season_rules_by_id: dict[int, ReclaimRule] = {}
        if season_rule_ids:
            season_rules_by_id = {
                r.id: r
                for r in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(season_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    # bulk-load seasons and series needed for deletion
    async with async_db() as db:
        season_ids = [c.season_id for c in candidates if c.season_id]
        series_ids = list({c.series_id for c in candidates if c.series_id})

        seasons_result = await db.execute(
            select(Season).where(Season.id.in_(season_ids))
        )
        seasons: dict[int, Season] = {s.id: s for s in seasons_result.scalars().all()}

        series_result = await db.execute(
            select(Series)
            .where(Series.id.in_(series_ids))
            .options(selectinload(Series.service_refs))
        )
        series_map: dict[int, Series] = {s.id: s for s in series_result.scalars().all()}

    for candidate in candidates:
        select_candidate(candidate.id)
        if not candidate.season_id or not candidate.series_id:
            continue
        season = seasons.get(candidate.season_id)
        series_obj = series_map.get(candidate.series_id)
        if not season or not series_obj:
            continue

        season_number = season.season_number
        deleted_via_sonarr = False
        sonarr_season_size: int | None = None

        # determine arr_action for this candidate
        cand_arr_action = _get_arr_action(
            candidate, season_rules_by_id, default_arr_delete_behavior
        )

        if pressure_dispatch is not None and cand_arr_action != "delete":
            raise PressureUnavailable("Pressure cleanup only deletes files")
        finalize_season_action = cand_arr_action in SEASON_FINALIZATION_ACTIONS
        monitoring_attributes: dict[str, str] = {}

        # try Sonarr first, preferring refs whose Sonarr path matches the media path
        sonarr_ref_id: int | None = None
        sonarr_ref_config_id: int | None = None
        arr_series_path: str | None = None
        sonarr_client = None
        async with async_db() as db:
            refs = (
                (
                    await db.execute(
                        select(SeriesArrRef)
                        .where(SeriesArrRef.series_id == series_obj.id)
                        .order_by(SeriesArrRef.id.asc())
                    )
                )
                .scalars()
                .all()
            )
        ordered_refs, proven_ref_ids = _order_series_arr_refs(
            refs,
            [season.path, *(season.episode_paths or [])],
            path_mappings,
            media_service_type=_main_media_server_type(),
        )
        allowed_config_ids = _candidate_arr_config_ids(
            candidate, season_rules_by_id, "sonarr"
        )
        if allowed_config_ids is not None:
            ordered_refs = [
                ref
                for ref in ordered_refs
                if ref.service_config_id in allowed_config_ids
            ]
        if _unprovable_series_arr_route(ordered_refs, proven_ref_ids):
            await _mark_candidate_delete_failure(
                candidate.id,
                "Could not tell which Sonarr instance holds this season - the "
                "series exists in more than one and no path matched. Add a path "
                "mapping, or set the rule's Sonarr instance, so the right copy "
                "is removed",
            )
            continue
        # When the files were matched to one copy by path, never fall through
        # to another: if the matched copy has nothing left, deleting a sibling
        # copy's files (e.g. HD when UHD was targeted) would be the wrong copy.
        if proven_ref_ids:
            ordered_refs = [ref for ref in ordered_refs if ref.id in proven_ref_ids]
        if pressure_dispatch is not None:
            ordered_refs = _pressure_target_refs(ordered_refs, pressure_dispatch)
        last_sonarr_error: str | None = None
        # Tracks whether Sonarr positively confirmed there is nothing left to
        # remove. Any ref we could not ask, or that errored, voids the proof.
        empty_ref: SeriesArrRef | None = None
        season_state_unverified = False

        for ref in ordered_refs:
            ref_client = service_manager.get_sonarr(ref.service_config_id)
            if ref_client is None and not finalize_season_action:
                ref_client = service_manager.sonarr
            if ref_client is None or ref.arr_series_id is None:
                season_state_unverified = True
                continue

            try:
                sonarr_episodes = await ref_client.get_episodes(ref.arr_series_id)
            except PlaybackDeferred:
                raise
            except Exception as e:
                if pressure_dispatch is not None:
                    raise
                season_state_unverified = True
                last_sonarr_error = describe_exception(e)
                LOG.warning(
                    f"Failed to fetch episodes from Sonarr for "
                    f"'{series_obj.title}' S{season_number:02d} "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id}): {e}"
                )
                continue

            season_file_ids = {
                file_id
                for ep in sonarr_episodes
                if ep.get("seasonNumber") == season_number
                and isinstance(file_id := ep.get("episodeFileId"), int)
                and file_id > 0
            }
            if not season_file_ids:
                empty_ref = empty_ref or ref
                last_sonarr_error = (
                    f"No Sonarr episode files found for S{season_number:02d}"
                )
                LOG.warning(
                    f"No Sonarr episode files found for '{series_obj.title}' "
                    f"S{season_number:02d} "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id})"
                )
                continue

            try:
                if pressure_dispatch is not None:
                    # check before unmonitoring, not just before the first delete
                    await _verify_pressure_dispatch(pressure_dispatch)
                if finalize_season_action:
                    await ref_client.prepare_season_removal(
                        ref.arr_series_id, season_number
                    )
                else:
                    await ref_client.update_season_monitoring(
                        ref.arr_series_id, season_number, monitored=False
                    )
                LOG.debug(
                    f"Unmonitored '{series_obj.title}' S{season_number:02d} in Sonarr"
                )
            except (PlaybackDeferred, _PressureDispatchAborted):
                raise
            except Exception as e:
                if pressure_dispatch is not None:
                    raise
                season_state_unverified = True
                last_sonarr_error = describe_exception(e)
                LOG.warning(
                    f"Failed to unmonitor '{series_obj.title}' S{season_number:02d} "
                    f"in Sonarr "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id}): {e}"
                )
                continue

            sonarr_ref_id = ref.arr_series_id
            sonarr_ref_config_id = ref.service_config_id
            arr_series_path = ref.arr_series_path
            sonarr_client = ref_client

            if cand_arr_action == "unmonitor_only":
                # Sonarr side is done - the season is unmonitored above. Files
                # are left untouched by design, so there's nothing else to do
                # for this ref.
                deleted_via_sonarr = True
                break

            sonarr_season_size = None
            if len(refs) > 1 or not season.size:
                # The shared Season row can include files from other Sonarr copies.
                # Capture the selected instance's file sizes before deleting them.
                try:
                    files = await ref_client.get_episode_files(ref.arr_series_id)
                    sizes_by_id = {
                        _coerce_int(file.get("id")): size
                        for file in files
                        if (size := _coerce_int(file.get("size"))) and size > 0
                    }
                    if season_file_ids <= sizes_by_id.keys():
                        sonarr_season_size = sum(
                            sizes_by_id[file_id] for file_id in season_file_ids
                        )
                except PlaybackDeferred:
                    raise
                except Exception as exc:
                    LOG.debug(
                        f"Could not estimate size of '{series_obj.title}' "
                        f"S{season_number:02d} on Sonarr config "
                        f"{ref.service_config_id}: {exc}"
                    )

            season_folder: Path | None = None
            if cand_arr_action == "unmonitor":
                if arr_series_path:
                    initial_series_path = Path(arr_series_path)
                    local_series_path: Path | None = initial_series_path
                    if not initial_series_path.is_dir():
                        local_series_path = resolve_path(
                            arr_series_path,
                            path_mappings,
                            service_type=Service.SONARR.value,
                            service_config_id=sonarr_ref_config_id,
                        )
                    if local_series_path and local_series_path.is_dir():
                        season_folder = find_season_folder(
                            local_series_path, season_number
                        )
                if season_folder and season_folder.is_dir():
                    try:
                        await playback_checkpoint(
                            path=str(season_folder), directory=True
                        )
                        with operation_step(
                            "filesystem_cleanup",
                            path=season_folder,
                            subject="directory",
                        ):
                            shutil.rmtree(str(season_folder))
                        playback_step_completed("Removed folder " + str(season_folder))
                        LOG.info(
                            f"Removed '{series_obj.title}' S{season_number:02d} "
                            f"folder: {season_folder}"
                        )
                        deleted_via_sonarr = True
                    except PlaybackDeferred:
                        raise
                    except Exception as fs_err:
                        last_sonarr_error = describe_exception(fs_err)
                        LOG.warning(
                            f"shutil.rmtree failed for '{series_obj.title}' "
                            f"S{season_number:02d} at '{season_folder}': {fs_err} "
                            f"- will attempt media server fallback"
                        )
                else:
                    # Flat layouts have no season directory. Let Sonarr remove
                    # only this season's episode files, with per-file playback
                    # checks; the shared series directory must stay intact.
                    LOG.info(
                        f"Could not locate season folder for '{series_obj.title}' "
                        f"S{season_number:02d} (arr_series_path={arr_series_path!r}) "
                        "- deleting season episode files via Sonarr"
                    )
            if cand_arr_action != "unmonitor" or season_folder is None:
                try:
                    if pressure_dispatch is not None:
                        await _delete_pressure_episode_files(
                            pressure_dispatch,
                            ref_client,
                            ref.service_config_id,
                            ref.arr_series_id,
                        )
                    else:
                        await ref_client.delete_season_files(
                            ref.arr_series_id, season_number
                        )
                    deleted_via_sonarr = True
                    LOG.info(
                        f"Deleted '{series_obj.title}' S{season_number:02d} "
                        f"via Sonarr (sonarr_id={ref.arr_series_id})"
                    )
                except PlaybackDeferred:
                    raise
                except Exception as e:
                    if pressure_dispatch is not None:
                        raise
                    last_sonarr_error = describe_exception(e)
                    LOG.warning(
                        f"Sonarr file deletion failed for '{series_obj.title}' "
                        f"S{season_number:02d}: {e} - will attempt media server fallback"
                    )

            if deleted_via_sonarr or finalize_season_action:
                # Once removal starts, never switch to a different physical copy.
                break

        if pressure_dispatch is not None and not deleted_via_sonarr:
            raise PressureUnavailable(
                last_sonarr_error or "Sonarr could not delete the season's files"
            )

        # The files were already removed (an earlier run, or by hand) and the
        # media server still lists the season, so the scan re-flagged it. There
        # is nothing left to delete; retrying would fail forever. Only when
        # Sonarr said so for every instance asked and no season folder remains.
        season_already_removed = False
        if (
            not deleted_via_sonarr
            and sonarr_client is None
            and empty_ref is not None
            and not season_state_unverified
            and cand_arr_action != "unmonitor_only"
            and not finalize_season_action
            and not _season_folder_on_disk(empty_ref, season_number, path_mappings)
        ):
            season_already_removed = True
            deleted_via_sonarr = True
            sonarr_ref_config_id = empty_ref.service_config_id
            LOG.info(
                f"'{series_obj.title}' S{season_number:02d} has no files left in "
                "Sonarr or on disk - treating it as already removed and asking "
                "the media server to rescan it."
            )

        # A surviving copy in another Sonarr changes what is safe to do next:
        # the media-server item and the season record are both shared between
        # the copies, so neither may be removed on the strength of one delete.
        season_kept_by_other_copy = False
        if deleted_via_sonarr and cand_arr_action != "unmonitor_only":
            season_kept_by_other_copy = await _season_held_by_another_sonarr(
                refs,
                sonarr_ref_config_id,
                season_number,
                preserve_unavailable=finalize_season_action,
            )
            if season_kept_by_other_copy:
                LOG.info(
                    f"Kept the season record for '{series_obj.title}' "
                    f"S{season_number:02d} - another Sonarr instance still has "
                    "files for it. The next sync will refresh its size and paths."
                )

        if deleted_via_sonarr and cand_arr_action != "unmonitor_only":
            season_paths = (
                [season.path] if season.path else list(season.episode_paths or [])
            )
            await _reconcile_media_server_after_delete(
                item_id=_season_media_server_id(season, _main_media_server_type()),
                paths=season_paths,
                # The stored item id belongs to whichever copy won the sync, so
                # with another copy still on disk a media-server delete could
                # take the wrong one - and on Plex that removes its files too.
                # A path re-scan is read-only and corrects the library either way.
                allow_delete_item=(
                    media_server_fallback_enabled and not season_kept_by_other_copy
                ),
                context=f"season cleanup '{series_obj.title}' S{season_number:02d}",
            )

        # if no files remain across all seasons (delete path only), remove series
        if (
            deleted_via_sonarr
            and cand_arr_action not in UNMONITOR_LIKE_ARR_ACTIONS
            and sonarr_client is not None
            and sonarr_ref_id is not None
        ):
            try:
                fresh_series = await sonarr_client.get_series(sonarr_ref_id)
                all_empty = all(
                    (s.statistics or {}).get("episodeFileCount", 0) == 0
                    for s in fresh_series.seasons
                )
                if all_empty:
                    await sonarr_client.delete_series(
                        sonarr_ref_id,
                        delete_files=False,
                        add_import_exclusion=add_arr_import_exclusions_on_delete,
                    )
                    LOG.info(
                        f"Removed '{series_obj.title}' from Sonarr entirely "
                        f"(no files remaining, sonarr_id={sonarr_ref_id}, "
                        f"resolved_action={cand_arr_action}, "
                        f"matched_rule_ids={candidate.matched_rule_ids or []}, "
                        f"configured_fallback={default_arr_delete_behavior})"
                    )
            except PlaybackDeferred:
                raise
            except Exception as e:
                LOG.warning(
                    f"Could not check/remove empty series '{series_obj.title}' "
                    f"from Sonarr: {e}"
                )

        # fall back to media server if Sonarr failed or unavailable
        if not deleted_via_sonarr:
            if finalize_season_action and sonarr_client is None:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error
                    or "No Sonarr instance could prepare this season for removal; files left untouched",
                )
                continue
            if cand_arr_action == "unmonitor_only":
                # never delete files for "unmonitor_only" - no Sonarr instance
                # could unmonitor this season, so there's nothing safe to do.
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error
                    or (
                        "Unmonitor Only: no active Sonarr instance is tracking "
                        "this season, so there is nothing to unmonitor; the "
                        "files were left untouched by design"
                    ),
                )
                LOG.info(
                    f"Unmonitor Only - skipping '{series_obj.title}' "
                    f"S{season_number:02d} (not tracked by any Sonarr instance, "
                    f"files left untouched)"
                )
                continue
            if not media_server_fallback_enabled:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error
                    or "Media server fallback disabled for season deletion",
                )
                LOG.warning(
                    f"Media server fallback disabled - skipping season deletion for "
                    f"'{series_obj.title}' S{season_number:02d}. Enable 'Allow Media "
                    f"Server Fallback Deletion' in General Settings."
                )
                continue
            media_service = service_manager.main_media_server
            season_service_id = _season_media_server_id(
                season, _main_media_server_type()
            )
            if finalize_season_action and await _season_held_by_another_sonarr(
                refs, sonarr_ref_config_id, season_number, preserve_unavailable=True
            ):
                await _mark_candidate_delete_failure(
                    candidate.id,
                    "Sonarr removal failed; media-server fallback would risk another season copy",
                )
                continue
            if media_service and season_service_id:
                try:
                    await media_service.delete_item(season_service_id)
                    LOG.info(
                        f"Deleted '{series_obj.title}' S{season_number:02d} via media server"
                    )
                except PlaybackDeferred:
                    raise
                except Exception as e:
                    detail = describe_exception(e)
                    await _mark_candidate_delete_failure(
                        candidate.id,
                        _after_sonarr_error(
                            last_sonarr_error,
                            f"Media server season deletion failed: {detail}",
                        ),
                    )
                    LOG.error(
                        f"Media server deletion failed for '{series_obj.title}' "
                        f"S{season_number:02d}: {detail} - skipping",
                        exc_info=True,
                    )
                    continue
            else:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    _after_sonarr_error(
                        last_sonarr_error,
                        "No deletion method available for season: "
                        + (
                            "no main media server is set"
                            if media_service is None
                            else "it is not linked to an item on the main media "
                            "server (run a media server sync)"
                        ),
                    ),
                )
                LOG.warning(
                    f"No deletion method available for '{series_obj.title}' "
                    f"S{season_number:02d} - skipping"
                )
                continue

        if (
            finalize_season_action
            and sonarr_client is not None
            and sonarr_ref_id is not None
        ):
            monitoring_attributes = await _finalize_new_season_monitoring(
                sonarr_client,
                sonarr_ref_id,
                season_number,
                sonarr_ref_config_id,
                action=cand_arr_action,
            )

        reclaimed_bytes = sonarr_season_size if deleted_via_sonarr else None
        if (
            reclaimed_bytes is None
            and not season_kept_by_other_copy
            and (not deleted_via_sonarr or len(refs) == 1)
        ):
            reclaimed_bytes = season.size or None

        # remove candidate and update series size in DB
        async with async_db() as db:
            if cand_arr_action == "unmonitor_only":
                # "unmonitor_only" leaves the season/series records and files
                # exactly as-is - only the Sonarr entry (unmonitored above)
                # changes. Just clear the candidate(s) queued for this season.
                await db.execute(
                    delete(ReclaimCandidate).where(
                        ReclaimCandidate.season_id == candidate.season_id
                    )
                )
            else:
                result = await db.execute(
                    select(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
                cand = result.scalar_one_or_none()
                if cand:
                    await db.delete(cand)

                # reduce series stored size by the season's size
                if season.size and not (
                    finalize_season_action and season_kept_by_other_copy
                ):
                    series_result = await db.execute(
                        select(Series).where(Series.id == candidate.series_id)
                    )
                    series_db = series_result.scalar_one_or_none()
                    if series_db and series_db.size:
                        series_db.size = max(0, series_db.size - season.size)

                # delete the season row so it doesn't show stale data, unless a
                # second copy of this series still has files - the row is shared
                # between them, so dropping it would discard the survivor's data
                # and its protections.
                result = await db.execute(
                    select(Season).where(Season.id == candidate.season_id)
                )
                season_db = result.scalar_one_or_none()
                if season_db and season_kept_by_other_copy:
                    season_db = None
                if season_db:
                    await _drop_season_record(db, season_db)

            if not season_already_removed:
                attributes = _build_reclaim_history_attributes(
                    season=season, sonarr_monitoring=monitoring_attributes
                )
                if season_kept_by_other_copy and arr_series_path:
                    resolution = await _removed_season_copy_resolution(
                        db,
                        season.id,
                        arr_series_path,
                        sonarr_ref_config_id,
                        path_mappings,
                    )
                    if resolution:
                        attributes = {
                            **(attributes or {}),
                            "removed_copy_resolution": resolution,
                        }
                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.SERIES,
                        tmdb_id=series_obj.tmdb_id,
                        name=f"{series_obj.title} S{season_number:02d}",
                        size=season.size
                        if cand_arr_action == "unmonitor_only"
                        else reclaimed_bytes,
                        attributes=attributes,
                        action="unmonitored_only"
                        if cand_arr_action == "unmonitor_only"
                        else "unmonitored"
                        if cand_arr_action in UNMONITOR_LIKE_ARR_ACTIONS
                        else "deleted",
                    )
                )
            await db.commit()

        if season_already_removed:
            # Already reported when the files were actually removed.
            continue

        deleted_count += 1
        event_service_type: Service | None = service_manager.main_media_server_type
        await _dispatch_reclaim_event(
            action="unmonitored_only"
            if cand_arr_action == "unmonitor_only"
            else "unmonitored"
            if cand_arr_action in UNMONITOR_LIKE_ARR_ACTIONS
            else "deleted",
            media_type=MediaType.SERIES,
            title=series_obj.title,
            tmdb_id=series_obj.tmdb_id,
            candidate_id=candidate.id,
            path=season.path,
            service_type=event_service_type,
            season_id=season.id,
            season_number=season_number,
            reclaimed_bytes=reclaimed_bytes,
        )
        if sonarr_ref_config_id is not None and sonarr_ref_id is not None:
            sonarr_refresh_after_season_ops.setdefault(sonarr_ref_config_id, set()).add(
                sonarr_ref_id
            )

    await _best_effort_sonarr_refresh(
        sonarr_refresh_after_season_ops,
        context="season cleanup",
    )
    return deleted_count


@candidate_scope
async def _delete_episode_candidates(
    restrict_to_ids: frozenset[int] | None = None,
    approved_by: str = "system",
    *,
    pressure_dispatch: _PressureDispatch | None = None,
) -> int:
    """Delete episode level candidates via Sonarr (delete_episode_file / unmonitor_episode).

    Returns count of episodes successfully processed.
    """
    deleted_count = 0
    default_arr_delete_behavior: ArrDeleteFallback = "unmonitor"

    async with async_db() as db:
        settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
        media_server_fallback_enabled = (
            settings_row.media_server_fallback_enabled if settings_row else True
        )
        default_arr_delete_behavior = _coerce_arr_delete_fallback(
            settings_row.default_arr_delete_behavior if settings_row else None
        )
        add_arr_import_exclusions_on_delete = (
            settings_row.add_arr_import_exclusions_on_delete if settings_row else True
        )
        favorites_ignore_enabled = (
            bool(settings_row.favorites_ignore_enabled) if settings_row else False
        )
        favorites_protect_all_users = (
            bool(settings_row.favorites_protect_all_users) if settings_row else False
        )
        favorites_usernames = {
            _normalize_favorites_username(str(raw))
            for raw in (
                (settings_row.favorites_usernames or []) if settings_row else []
            )
            if str(raw).strip()
        }
        path_mappings: list[dict[str, Any]] = (
            settings_row.path_mappings or [] if settings_row else []
        )

    async with async_db() as db:
        query = (
            select(ReclaimCandidate)
            .join(Episode, ReclaimCandidate.episode_id == Episode.id)
            .join(Season, ReclaimCandidate.season_id == Season.id)
            .join(Series, ReclaimCandidate.series_id == Series.id)
            .where(ReclaimCandidate.media_type == MediaType.SERIES)
            .where(_is_episode_scope(ReclaimCandidate))
            .where(Series.removed_at.is_(None))
        )
        if restrict_to_ids:
            query = query.where(ReclaimCandidate.id.in_(restrict_to_ids))
        candidates = (await db.execute(query)).scalars().all()
        if favorites_ignore_enabled and candidates:
            (
                candidates,
                skipped_for_favorites,
            ) = await _filter_series_candidates_by_favorites(
                db,
                candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            if skipped_for_favorites:
                LOG.info(
                    f"Skipped {skipped_for_favorites} episode candidate(s) due to favorites protection"
                )

    if not candidates:
        LOG.debug("No episode candidates to delete")
        return 0

    LOG.info(f"Found {len(candidates)} episode candidates to evaluate for deletion")
    sonarr_refresh_after_episode_ops: dict[int, set[int]] = {}

    episode_rule_ids = {rid for c in candidates for rid in (c.matched_rule_ids or [])}
    async with async_db() as db:
        episode_rules_by_id: dict[int, ReclaimRule] = {}
        if episode_rule_ids:
            episode_rules_by_id = {
                r.id: r
                for r in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(episode_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    async with async_db() as db:
        episode_ids = [c.episode_id for c in candidates if c.episode_id]
        season_ids_needed = list({c.season_id for c in candidates if c.season_id})
        series_ids_needed = list({c.series_id for c in candidates if c.series_id})

        eps_result = await db.execute(
            select(Episode).where(Episode.id.in_(episode_ids))
        )
        episodes_map: dict[int, Episode] = {e.id: e for e in eps_result.scalars().all()}

        seasons_result = await db.execute(
            select(Season).where(Season.id.in_(season_ids_needed))
        )
        seasons_map: dict[int, Season] = {
            s.id: s for s in seasons_result.scalars().all()
        }

        series_result = await db.execute(
            select(Series)
            .where(Series.id.in_(series_ids_needed))
            .options(selectinload(Series.service_refs))
        )
        series_map: dict[int, Series] = {s.id: s for s in series_result.scalars().all()}

    for candidate in candidates:
        select_candidate(candidate.id)
        if (
            not candidate.episode_id
            or not candidate.season_id
            or not candidate.series_id
        ):
            continue
        episode = episodes_map.get(candidate.episode_id)
        season = seasons_map.get(candidate.season_id)
        series_obj = series_map.get(candidate.series_id)
        if not episode or not season or not series_obj:
            continue

        cand_arr_action = _get_arr_action(
            candidate, episode_rules_by_id, default_arr_delete_behavior
        )
        if pressure_dispatch is not None and cand_arr_action != "delete":
            raise PressureUnavailable("Pressure cleanup only deletes files")
        if cand_arr_action != "unmonitor_only":
            async with async_db() as db:
                file_peers = await _episode_file_peers(db, [series_obj.id])
            if episode.id in file_peers:
                await _mark_candidate_delete_failure(
                    candidate.id, SHARED_EPISODE_FILE_ERROR
                )
                continue
        ep_label = f"S{season.season_number:02d}E{episode.episode_number:02d}"

        sonarr_ref_id: int | None = None
        sonarr_ref_config_id: int | None = None
        sonarr_client = None
        deleted_via_sonarr = False
        last_sonarr_error: str | None = None
        # Set when Sonarr positively confirms the episode has no file left; any
        # ref we could not ask, or that errored, voids that proof.
        episode_state_unverified = False
        episode_file_gone = False
        async with async_db() as db:
            refs = (
                (
                    await db.execute(
                        select(SeriesArrRef)
                        .where(SeriesArrRef.series_id == series_obj.id)
                        .order_by(SeriesArrRef.id.asc())
                    )
                )
                .scalars()
                .all()
            )
        ordered_refs, proven_ref_ids = _order_series_arr_refs(
            refs,
            [episode.path, season.path, *(season.episode_paths or [])],
            path_mappings,
            media_service_type=_main_media_server_type(),
        )
        allowed_config_ids = _candidate_arr_config_ids(
            candidate, episode_rules_by_id, "sonarr"
        )
        if allowed_config_ids is not None:
            ordered_refs = [
                ref
                for ref in ordered_refs
                if ref.service_config_id in allowed_config_ids
            ]
        if _unprovable_series_arr_route(ordered_refs, proven_ref_ids):
            await _mark_candidate_delete_failure(
                candidate.id,
                "Could not tell which Sonarr instance holds this episode - the "
                "series exists in more than one and no path matched. Add a path "
                "mapping, or set the rule's Sonarr instance, so the right copy "
                "is removed",
            )
            continue

        # Matched to one copy by path: never fall through to a sibling copy
        # (e.g. HD when UHD was targeted) if the matched one has nothing left.
        if proven_ref_ids:
            ordered_refs = [ref for ref in ordered_refs if ref.id in proven_ref_ids]
        if pressure_dispatch is not None:
            ordered_refs = _pressure_target_refs(ordered_refs, pressure_dispatch)

        for ref in ordered_refs:
            ref_client = service_manager.get_sonarr(ref.service_config_id)
            if ref_client is None:
                ref_client = service_manager.sonarr
            if ref_client is None or ref.arr_series_id is None:
                episode_state_unverified = True
                continue
            try:
                sonarr_episodes = await ref_client.get_episodes(ref.arr_series_id)
            except PlaybackDeferred:
                raise
            except Exception as e:
                if pressure_dispatch is not None:
                    raise
                episode_state_unverified = True
                last_sonarr_error = describe_exception(e)
                LOG.warning(
                    f"Failed to fetch episodes from Sonarr for "
                    f"'{series_obj.title}' {ep_label} "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id}): {e}"
                )
                continue

            matching = [
                ep
                for ep in sonarr_episodes
                if ep.get("seasonNumber") == season.season_number
                and ep.get("episodeNumber") == episode.episode_number
            ]
            if not matching:
                episode_state_unverified = True
                last_sonarr_error = f"No Sonarr episode found for {ep_label}"
                LOG.warning(
                    f"No Sonarr episode found for '{series_obj.title}' {ep_label} "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id})"
                )
                continue

            sonarr_ep = matching[0]
            sonarr_ep_id = _coerce_int(sonarr_ep.get("id"))
            sonarr_ep_file_id = _coerce_int(sonarr_ep.get("episodeFileId"))

            # Sonarr may know a combined file before the media inventory does.
            if (
                cand_arr_action != "unmonitor_only"
                and sonarr_ep_file_id
                and any(
                    _coerce_int(ep.get("episodeFileId")) == sonarr_ep_file_id
                    and (ep.get("seasonNumber"), ep.get("episodeNumber"))
                    != (season.season_number, episode.episode_number)
                    for ep in sonarr_episodes
                )
            ):
                last_sonarr_error = SHARED_EPISODE_FILE_ERROR
                break

            if not sonarr_ep_file_id:
                episode_file_gone = True
                last_sonarr_error = f"No episode file in Sonarr for {ep_label}"
                LOG.debug(
                    f"No episode file in Sonarr for '{series_obj.title}' {ep_label} "
                    f"(config_id={ref.service_config_id}, sonarr_id={ref.arr_series_id})"
                )
                continue

            try:
                if cand_arr_action in UNMONITOR_LIKE_ARR_ACTIONS and sonarr_ep_id:
                    await ref_client.unmonitor_episode(sonarr_ep_id)
                    LOG.debug(f"Unmonitored '{series_obj.title}' {ep_label} in Sonarr")
                if pressure_dispatch is not None:
                    if [file.id for file in pressure_dispatch.target.files] != [
                        sonarr_ep_file_id
                    ]:
                        raise PressureUnavailable(
                            "The episode's Sonarr file changed before deletion"
                        )
                    # unmonitor like a season target so Sonarr does not grab it
                    # again; check before unmonitoring, not just before the delete
                    await _verify_pressure_dispatch(pressure_dispatch)
                    if sonarr_ep_id:
                        await ref_client.unmonitor_episode(sonarr_ep_id)
                    await _delete_pressure_episode_files(
                        pressure_dispatch,
                        ref_client,
                        ref.service_config_id,
                        ref.arr_series_id,
                    )
                elif cand_arr_action != "unmonitor_only":
                    await ref_client.delete_episode_file(sonarr_ep_file_id)
                deleted_via_sonarr = True
                sonarr_ref_id = ref.arr_series_id
                sonarr_ref_config_id = ref.service_config_id
                sonarr_client = ref_client
                if cand_arr_action == "unmonitor_only":
                    LOG.info(
                        f"Unmonitored '{series_obj.title}' {ep_label} via Sonarr "
                        f"(file left untouched)"
                    )
                else:
                    LOG.info(
                        f"Deleted '{series_obj.title}' {ep_label} via Sonarr"
                        f" (file_id={sonarr_ep_file_id})"
                    )
                break
            except (PlaybackDeferred, _PressureDispatchAborted):
                raise
            except Exception as e:
                if pressure_dispatch is not None:
                    raise
                episode_state_unverified = True
                last_sonarr_error = describe_exception(e)
                LOG.warning(
                    f"Sonarr episode file deletion failed for "
                    f"'{series_obj.title}' {ep_label}: {e}"
                )

        if pressure_dispatch is not None and not deleted_via_sonarr:
            raise PressureUnavailable(
                last_sonarr_error or "Sonarr could not delete the episode's file"
            )
        if last_sonarr_error == SHARED_EPISODE_FILE_ERROR:
            await _mark_candidate_delete_failure(candidate.id, last_sonarr_error)
            continue

        # The file was already removed (an earlier run, or by hand) and the
        # media server still lists the episode, so the scan re-flagged it.
        # Retrying would fail forever. Only when Sonarr said so for every
        # instance asked and the file is gone from disk too. The episode row
        # is left for the next sync, since it may be shared with another copy.
        main_server_type = _main_media_server_type()
        if (
            not deleted_via_sonarr
            and episode_file_gone
            and not episode_state_unverified
            and cand_arr_action != "unmonitor_only"
            and not resolve_path(
                episode.path,
                path_mappings,
                service_type=(main_server_type.value if main_server_type else None),
                warn_missing=False,
            )
        ):
            LOG.info(
                f"'{series_obj.title}' {ep_label} has no file left in Sonarr or "
                "on disk - treating it as already removed and asking the media "
                "server to rescan it."
            )
            await _reconcile_media_server_after_delete(
                item_id=None,
                paths=[episode.path],
                allow_delete_item=False,
                context=f"episode cleanup '{series_obj.title}' {ep_label}",
            )
            async with async_db() as db:
                await db.execute(
                    delete(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
                await db.commit()
            continue

        if deleted_via_sonarr and cand_arr_action != "unmonitor_only":
            # keep the media server library in sync with the file we removed
            await _reconcile_media_server_after_delete(
                item_id=_episode_media_server_id(episode, _main_media_server_type()),
                paths=[episode.path],
                allow_delete_item=media_server_fallback_enabled,
                context=f"episode cleanup '{series_obj.title}' {ep_label}",
            )
            if (
                cand_arr_action == "remove_if_empty"
                and sonarr_client is not None
                and sonarr_ref_id is not None
            ):
                try:
                    fresh_series = await sonarr_client.get_series(sonarr_ref_id)
                    all_empty = all(
                        (s.statistics or {}).get("episodeFileCount", 0) == 0
                        for s in fresh_series.seasons
                    )
                    if all_empty:
                        await sonarr_client.delete_series(
                            sonarr_ref_id,
                            delete_files=False,
                            add_import_exclusion=add_arr_import_exclusions_on_delete,
                        )
                        LOG.info(
                            f"Removed '{series_obj.title}' from Sonarr entirely "
                            f"(no files remaining, sonarr_id={sonarr_ref_id}, "
                            f"resolved_action={cand_arr_action}, "
                            f"matched_rule_ids={candidate.matched_rule_ids or []}, "
                            f"configured_fallback={default_arr_delete_behavior})"
                        )
                except PlaybackDeferred:
                    raise
                except Exception as e:
                    LOG.warning(
                        f"Could not check/remove empty series '{series_obj.title}' "
                        f"from Sonarr after episode delete: {e}"
                    )

        if not deleted_via_sonarr:
            if cand_arr_action == "unmonitor_only":
                # never delete files for "unmonitor_only" - no Sonarr instance
                # could unmonitor this episode, so there's nothing safe to do.
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error
                    or (
                        "Unmonitor Only: no active Sonarr instance is tracking "
                        "this episode, so there is nothing to unmonitor; the "
                        "file was left untouched by design"
                    ),
                )
                LOG.info(
                    f"Unmonitor Only - skipping '{series_obj.title}' {ep_label} "
                    f"(not tracked by any Sonarr instance, file left untouched)"
                )
                continue
            if not media_server_fallback_enabled:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error
                    or "Media server fallback disabled for episode deletion",
                )
                LOG.warning(
                    f"Media server fallback disabled - skipping episode deletion for "
                    f"'{series_obj.title}' {ep_label}. Enable 'Allow Media Server "
                    f"Fallback Deletion' in General Settings."
                )
                continue
            media_svc = service_manager.main_media_server
            ep_svc_id = _episode_media_server_id(episode, _main_media_server_type())
            if media_svc is not None and ep_svc_id:
                try:
                    await media_svc.delete_item(ep_svc_id)
                    LOG.info(
                        f"Deleted '{series_obj.title}' {ep_label} via media server"
                    )
                except PlaybackDeferred:
                    raise
                except Exception as e:
                    detail = describe_exception(e)
                    await _mark_candidate_delete_failure(
                        candidate.id,
                        _after_sonarr_error(
                            last_sonarr_error,
                            f"Media server episode deletion failed: {detail}",
                        ),
                    )
                    LOG.error(
                        f"Media server deletion failed for '{series_obj.title}' "
                        f"{ep_label}: {detail} - skipping",
                        exc_info=True,
                    )
                    continue
            else:
                await _mark_candidate_delete_failure(
                    candidate.id,
                    last_sonarr_error or "No deletion method available for episode",
                )
                LOG.warning(
                    f"No deletion method available for '{series_obj.title}' "
                    f"{ep_label} - skipping"
                )
                continue

        async with async_db() as db:
            cand_obj = (
                await db.execute(
                    select(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
            ).scalar_one_or_none()
            if cand_obj:
                await db.delete(cand_obj)

            if cand_arr_action == "unmonitor_only":
                # "unmonitor_only" leaves the episode/season/series records and
                # files exactly as-is - only the Sonarr entry (unmonitored
                # above) changes.
                deleted_episode_size = None
            else:
                episode_db = (
                    await db.execute(
                        select(Episode).where(Episode.id == candidate.episode_id)
                    )
                ).scalar_one_or_none()
                season_db = (
                    await db.execute(
                        select(Season).where(Season.id == candidate.season_id)
                    )
                ).scalar_one_or_none()
                series_db = (
                    await db.execute(
                        select(Series).where(Series.id == candidate.series_id)
                    )
                ).scalar_one_or_none()

                deleted_episode_size = (
                    episode_db.size
                    if episode_db and episode_db.size is not None
                    else episode.size
                )

                if episode_db:
                    await _drop_episode_record(db, episode_db)

                if (
                    deleted_episode_size is not None
                    and season_db is not None
                    and season_db.size is not None
                ):
                    season_db.size = max(0, season_db.size - deleted_episode_size)
                if season_db is not None and season_db.episode_count is not None:
                    season_db.episode_count = max(0, season_db.episode_count - 1)
                if (
                    deleted_episode_size is not None
                    and series_db is not None
                    and series_db.size is not None
                ):
                    series_db.size = max(0, series_db.size - deleted_episode_size)

                await db.flush()

                if season_db is not None:
                    remaining_episode = (
                        await db.execute(
                            select(Episode.id)
                            .where(Episode.season_id == season_db.id)
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if remaining_episode is None:
                        await _drop_season_record(db, season_db)

            db.add(
                ReclaimHistory(
                    approved_by=approved_by,
                    media_type=MediaType.SERIES,
                    tmdb_id=series_obj.tmdb_id,
                    name=f"{series_obj.title} {ep_label}",
                    size=deleted_episode_size,
                    attributes=_build_reclaim_history_attributes(season=season),
                    action="unmonitored_only"
                    if cand_arr_action == "unmonitor_only"
                    else "unmonitored"
                    if cand_arr_action == "unmonitor"
                    else "deleted",
                )
            )
            await db.commit()

        deleted_count += 1
        if cand_arr_action != "unmonitor_only":
            record_cleanup_file_removal(
                CandidateFileEvent(
                    action="deleted",
                    media_type=MediaType.SERIES,
                    title=series_obj.title,
                    tmdb_id=series_obj.tmdb_id,
                    candidate_id=candidate.id,
                    path=episode.path,
                    season_number=season.season_number,
                    episode_number=episode.episode_number,
                ),
                reclaimed_bytes=deleted_episode_size or None,
            )
        if sonarr_ref_config_id is not None and sonarr_ref_id is not None:
            sonarr_refresh_after_episode_ops.setdefault(
                sonarr_ref_config_id, set()
            ).add(sonarr_ref_id)

    await _best_effort_sonarr_refresh(
        sonarr_refresh_after_episode_ops,
        context="episode cleanup",
    )
    return deleted_count


@dataclass(slots=True)
class _SelectedSonarrCopy:
    """A Sonarr copy a schedule named, verified against the live instance."""

    config_id: int
    series_id: int
    client: SonarrClient
    # the series folder as Sonarr reports it
    folder: str
    # every episode Sonarr holds, and those inside the scheduled scope
    episodes: list[dict[str, object]]
    scoped: list[dict[str, object]]
    file_ids: list[int]
    size: int
    # Sonarr's paths of the files in scope
    files: list[str]
    # file ID -> (path, size) of those files, as verified for this run
    inventory: dict[str, tuple[str, int]] = field(default_factory=dict)
    # Retried deletions may only remove files recorded by the first run.
    retrying: bool = False
    # local directory to remove, when the action deletes folders itself
    local_folder: Path | None = None
    # progress, so an interrupted run still records what it did
    applied: bool = False
    entry_removed: bool = False

    @property
    def label(self) -> str:
        return f"Sonarr config {self.config_id}"


def _recorded_file_inventory(raw: object) -> dict[str, tuple[str, int]] | None:
    """A copy's files as an earlier run saw them; None when it never recorded.

    A malformed entry is dropped, so the file it described counts as new.
    """
    if not isinstance(raw, dict):
        return None
    recorded: dict[str, tuple[str, int]] = {}
    for key, entry in cast(dict[object, object], raw).items():
        if isinstance(entry, list | tuple) and len(entry) == 2:
            path, size = cast(Sequence[object], entry)
            recorded[str(key)] = (str(path), _coerce_int(size) or 0)
    return recorded


def _is_copy_limited(candidate: ReclaimCandidate) -> bool:
    """A manual schedule naming Sonarr instances; rule candidates route by rule."""
    return not candidate.matched_rule_ids and bool(
        (candidate.matched_criteria or {}).get(MANUAL_ARR_CONFIG_IDS)
    )


def _sonarr_episodes_in_scope(
    episodes: Sequence[dict[str, object]],
    season_number: int | None,
    episode_number: int | None,
) -> list[dict[str, object]]:
    return [
        item
        for item in episodes
        if (season_number is None or item.get("seasonNumber") == season_number)
        and (episode_number is None or item.get("episodeNumber") == episode_number)
    ]


def _local_sonarr_folder(
    folder: str, config_id: int, path_mappings: list[dict[str, Any]]
) -> Path | None:
    """The directory a Sonarr path means to Reclaimerr.

    A mapping that applies is authoritative: the unmapped path can be another
    instance's copy, so it is never tried when the mapped one is missing.
    """
    local = resolve_path(
        folder,
        path_mappings,
        service_type=Service.SONARR.value,
        service_config_id=config_id,
        warn_missing=False,
    )
    return local if local is not None and local.is_dir() else None


def _folders_overlap(first: str, second: str) -> bool:
    """Same directory or one inside the other, seeing through links and casing."""
    paths = [
        os.path.realpath(path) if os.path.exists(path) else path
        for path in (first, second)
    ]
    for inner, outer in (paths, paths[::-1]):
        if _path_is_inside_folder(
            normalize_fpath(inner, strip_ending_slash=True),
            normalize_fpath(outer, strip_ending_slash=True),
        ):
            return True
        if os.path.exists(outer) and any(
            os.path.exists(parent) and os.path.samefile(parent, outer)
            for parent in (Path(inner), *Path(inner).parents)
        ):
            return True
    return False


def _verify_sonarr_location(
    path: str,
    config_id: int,
    path_mappings: list[dict[str, Any]],
    *,
    directory: bool = False,
) -> str:
    """Resolve live paths against actual storage before comparing copies."""
    local = resolve_path(
        path,
        path_mappings,
        service_type=Service.SONARR.value,
        service_config_id=config_id,
        warn_missing=False,
    )
    if local is None or not (local.is_dir() if directory else local.is_file()):
        raise ValueError(
            f"Sonarr config {config_id}: cannot verify '{path}' on disk to show "
            "the copies are separate; check the mount and path mapping"
        )
    return str(local.resolve(strict=True))


# how many directory entries one folder may hold before the link scan gives up
LINK_SCAN_LIMIT = 50_000


class _LinkScanLimitError(Exception):
    pass


def _link_reaching(folder: str, targets: Iterable[str]) -> str | None:
    """A link inside `folder` that resolves into or around one of `targets`.

    Links are inspected, never followed. Raises _LinkScanLimitError past
    LINK_SCAN_LIMIT entries and OSError when a directory cannot be read, so a
    folder that was not fully looked at never passes.
    """
    wanted = list(targets)
    visited = 0

    def unreadable(error: OSError) -> None:
        raise error

    for dirpath, dirnames, filenames in os.walk(
        folder, followlinks=False, onerror=unreadable
    ):
        for name in (*dirnames, *filenames):
            visited += 1
            if visited > LINK_SCAN_LIMIT:
                raise _LinkScanLimitError
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                target = os.path.realpath(path)
                if any(_folders_overlap(target, other) for other in wanted):
                    return path
    return None


def _require_no_link_between(
    copy: _SelectedSonarrCopy,
    other_id: int,
    folder: str,
    targets: Iterable[str],
) -> None:
    """Raise if `folder` holds a link reaching `targets`, or cannot be scanned."""
    try:
        link = _link_reaching(folder, targets)
    except _LinkScanLimitError:
        raise ValueError(
            f"{copy.label}: '{folder}' holds more than {LINK_SCAN_LIMIT} entries, "
            f"so it cannot be checked for links between this copy and Sonarr "
            f"config {other_id}, which was not selected"
        ) from None
    except OSError as e:
        raise ValueError(
            f"{copy.label}: '{folder}' could not be checked for links between this "
            f"copy and Sonarr config {other_id}, which was not selected ({e})"
        ) from None
    if link:
        raise ValueError(
            f"{copy.label} shares its folder with Sonarr config {other_id}, which "
            f"was not selected ('{link}' is a link between the two copies)"
        )


async def _require_separate_folders(
    copy: _SelectedSonarrCopy,
    refs: Sequence[SeriesArrRef],
    selected_ids: set[int],
    path_mappings: list[dict[str, Any]],
    *,
    whole_series: bool,
) -> None:
    """Raise unless nothing this run removes can be inside an unselected copy.

    Removing a whole series is judged by its folder. A season or episode is
    judged by the files that will be deleted, resolved one by one: a folder
    inside the series root can be a link into another copy's tree.

    The other direction is checked too: every file an unselected copy's
    instance lists (all of them, whatever the scope) is resolved, and must not
    be, or be inside, anything this run removes. For a whole series, both
    folders are also scanned for links between them, since a link need not
    lead to a file Sonarr lists.
    """
    others = [ref for ref in refs if ref.service_config_id not in selected_ids]
    if not others or not (whole_series or copy.files):
        return
    # location -> the Sonarr path it stands for, None for the series folder
    mine: dict[str, str | None] = {
        _verify_sonarr_location(path, copy.config_id, path_mappings): path
        for path in copy.files
    }
    if whole_series:
        mine[
            _verify_sonarr_location(
                copy.folder, copy.config_id, path_mappings, directory=True
            )
        ] = None
    for other in others:
        # The synced path can be stale: ask the instance where it keeps the
        # series now, and compare against the synced path as well.
        client = service_manager.get_sonarr(other.service_config_id)
        live_path: str | None = None
        if client is not None:
            try:
                live_path = (await client.get_series(other.arr_series_id)).path
            except PlaybackDeferred:
                raise
            except Exception as e:
                LOG.warning(
                    f"Could not read Sonarr config {other.service_config_id}: {e}"
                )
        if not live_path:
            raise ValueError(
                f"{copy.label}: cannot confirm where Sonarr config "
                f"{other.service_config_id}, which was not selected, keeps its "
                "copy now, so the folders cannot be shown to be separate"
            )
        theirs = {
            _verify_sonarr_location(
                live_path, other.service_config_id, path_mappings, directory=True
            )
        }
        if other.arr_series_path and other.arr_series_path != live_path:
            if cached := _local_sonarr_folder(
                other.arr_series_path, other.service_config_id, path_mappings
            ):
                theirs.add(str(cached.resolve(strict=True)))
        for location, path in mine.items():
            if any(_folders_overlap(location, folder) for folder in theirs):
                raise ValueError(
                    f"{copy.label} shares its folder with Sonarr config "
                    f"{other.service_config_id}, which was not selected"
                    + (f" ('{path}' is inside it)" if path else "")
                    + " (instances reporting the same path need their own path "
                    "mappings)"
                )

        # Their side: a file of theirs can be, through a link, one this run
        # removes. Every file is checked, not just the scheduled scope's.
        their_files: list[dict[str, Any]] | None = None
        if client is not None:
            try:
                their_files = list(await client.get_episode_files(other.arr_series_id))
            except PlaybackDeferred:
                raise
            except Exception as e:
                LOG.warning(
                    f"Could not list files of Sonarr config "
                    f"{other.service_config_id}: {e}"
                )
        if their_files is None:
            raise ValueError(
                f"{copy.label}: cannot list the files of Sonarr config "
                f"{other.service_config_id}, which was not selected, so they "
                "cannot be shown to be separate from this copy"
            )
        for record in their_files:
            their_path = str(record.get("path") or "")
            if not their_path:
                raise ValueError(
                    f"{copy.label}: Sonarr config {other.service_config_id}, which "
                    "was not selected, did not report a path for episode file "
                    f"{record.get('id')}, so it cannot be shown to be separate"
                )
            location = _verify_sonarr_location(
                their_path, other.service_config_id, path_mappings
            )
            if any(_folders_overlap(location, removed) for removed in mine):
                raise ValueError(
                    f"{copy.label} shares its folder with Sonarr config "
                    f"{other.service_config_id}, which was not selected "
                    f"(its file '{their_path}' is, or is inside, what this run "
                    "would remove)"
                )

        if whole_series:
            for location in theirs:
                _require_no_link_between(copy, other.service_config_id, location, mine)
            for location in mine:
                if os.path.isdir(location):
                    _require_no_link_between(
                        copy, other.service_config_id, location, theirs
                    )


async def _verify_selected_sonarr_copy(
    series: Series,
    config_id: int,
    refs: Sequence[SeriesArrRef],
    selected_ids: set[int],
    *,
    season_number: int | None,
    episode_number: int | None,
    action: ArrDeleteAction,
    path_mappings: list[dict[str, Any]],
    recorded: dict[str, tuple[str, int]] | None,
    retry_remedy: str = "cancel and schedule it again",
) -> _SelectedSonarrCopy:
    """Prove a named instance still holds this series. Raises ValueError otherwise.

    Never substitutes the default client: a series ID means a different entry
    on every instance. `recorded` is what an earlier run of the schedule saw
    on this instance; a retry deletes nothing that differs from it.
    """
    label = f"Sonarr config {config_id}"
    ref = next((r for r in refs if r.service_config_id == config_id), None)
    if ref is None:
        raise ValueError(f"{label} is no longer linked to this series")
    client = service_manager.get_sonarr(config_id)
    if client is None:
        raise ValueError(f"{label} is not available")

    live = await client.get_series(ref.arr_series_id)
    same_id = bool(
        (series.tvdb_id and str(live.tvdb_id) == str(series.tvdb_id))
        or (live.tmdb_id and live.tmdb_id == series.tmdb_id)
    )
    folder = normalize_fpath(live.path or "", strip_ending_slash=True)
    saved = normalize_fpath(ref.arr_series_path or "", strip_ending_slash=True)
    if not same_id or not folder or (saved and saved != folder):
        raise ValueError(
            f"{label} entry {ref.arr_series_id} no longer matches this series; "
            "run a sync and schedule again"
        )

    episodes = await client.get_episodes(ref.arr_series_id)
    scoped = _sonarr_episodes_in_scope(episodes, season_number, episode_number)
    if season_number is not None and not scoped:
        raise ValueError(f"{label} does not list the scheduled season or episode")
    file_ids = list(
        dict.fromkeys(
            file_id
            for item in scoped
            if (file_id := _coerce_int(item.get("episodeFileId")))
        )
    )

    if action != "unmonitor_only":
        if any(
            _coerce_int(item.get("episodeFileId")) in file_ids
            for item in episodes
            if item not in scoped
        ):
            raise ValueError(f"{label}: {SHARED_EPISODE_FILE_ERROR}")

    records = {
        _coerce_int(item.get("id")): item
        for item in await client.get_episode_files(ref.arr_series_id)
    }
    in_scope = [records[file_id] for file_id in file_ids if file_id in records]
    if action != "unmonitor_only":
        unlisted = [
            file_id
            for file_id in file_ids
            if file_id not in records or not records[file_id].get("path")
        ]
        if unlisted:
            raise ValueError(
                f"{label} did not report a path for episode files {unlisted}, "
                "so they cannot be checked before deletion"
            )
    copy = _SelectedSonarrCopy(
        config_id=config_id,
        series_id=ref.arr_series_id,
        client=client,
        folder=folder,
        episodes=episodes,
        scoped=scoped,
        file_ids=file_ids,
        size=sum(_coerce_int(item.get("size")) or 0 for item in in_scope),
        files=[str(item["path"]) for item in in_scope if item.get("path")],
        inventory={
            str(_coerce_int(item.get("id"))): (
                str(item.get("path") or ""),
                _coerce_int(item.get("size")) or 0,
            )
            for item in in_scope
        },
        retrying=recorded is not None,
    )
    if recorded is not None and action != "unmonitor_only":
        # A retry: Sonarr may have replaced a file since the first run, and
        # the library may not have indexed the new one yet.
        changed = sorted(
            path
            for key, (path, size) in copy.inventory.items()
            if recorded.get(key) != (path, size)
        )
        if changed:
            raise ValueError(
                f"{label} lists files that were not there when this deletion was "
                f"first run ({', '.join(changed)}); {retry_remedy}"
            )

    if action == "unmonitor" and season_number is None and not copy.retrying:
        root = _local_sonarr_folder(folder, config_id, path_mappings)
        if root:
            copy.local_folder = root
        elif file_ids:
            raise ValueError(
                f"{label} folder '{folder}' was not found by Reclaimerr (through "
                "its path mapping, when one applies)"
            )
    if action != "unmonitor_only":
        await _require_separate_folders(
            copy,
            refs,
            selected_ids,
            path_mappings,
            whole_series=(
                season_number is None
                and not copy.retrying
                and (action != "unmonitor" or copy.local_folder is not None)
            ),
        )
    return copy


async def _remove_selected_sonarr_copy(
    copy: _SelectedSonarrCopy,
    *,
    season_number: int | None,
    episode_number: int | None,
    action: ArrDeleteAction,
    add_import_exclusion: bool,
) -> None:
    """Apply the scheduled action to one verified copy, touching nothing else."""
    client = copy.client
    keep_files = action == "unmonitor_only"

    if season_number is None:
        if action in UNMONITOR_LIKE_ARR_ACTIONS:
            await client.unmonitor_series([copy.series_id])
        else:
            if copy.retrying and copy.file_ids:
                await client.delete_episode_files(copy.file_ids)
            await client.delete_series(
                copy.series_id,
                delete_files=not copy.retrying,
                add_import_exclusion=add_import_exclusion,
            )
            copy.applied = copy.entry_removed = True
            return
    elif episode_number is None:
        await client.update_season_monitoring(
            copy.series_id, season_number, monitored=False
        )
    elif action in UNMONITOR_LIKE_ARR_ACTIONS:
        for item in copy.scoped:
            if episode_id := _coerce_int(item.get("id")):
                await client.unmonitor_episode(episode_id)
    if keep_files:
        copy.applied = True
        return

    if copy.local_folder is not None:
        await playback_checkpoint(path=str(copy.local_folder), directory=True)
        with operation_step(
            "filesystem_cleanup", path=copy.local_folder, subject="directory"
        ):
            shutil.rmtree(str(copy.local_folder))
        playback_step_completed("Removed folder " + str(copy.local_folder))
        if copy.local_folder.exists():
            raise ValueError(f"'{copy.local_folder}' still exists after removal")
    elif copy.file_ids:
        # exactly the files that were verified, never a folder or a listing
        # Sonarr builds for itself
        await client.delete_episode_files(copy.file_ids)
    copy.applied = True

    if action == "remove_if_empty" and season_number is not None:
        try:
            fresh = await client.get_series(copy.series_id)
            if all(
                (s.statistics or {}).get("episodeFileCount", 0) == 0
                for s in fresh.seasons
            ):
                await client.delete_series(
                    copy.series_id,
                    delete_files=False,
                    add_import_exclusion=add_import_exclusion,
                )
                copy.entry_removed = True
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.warning(f"Could not check/remove empty series on {copy.label}: {e}")


async def _unselected_sonarr_copy_remains(
    refs: Sequence[SeriesArrRef],
    selected_ids: set[int],
    season_number: int | None,
    episode_number: int | None,
) -> bool:
    """True unless every other instance confirms it has nothing in this scope."""
    for ref in refs:
        if ref.service_config_id in selected_ids:
            continue
        client = service_manager.get_sonarr(ref.service_config_id)
        if client is None:
            return True
        try:
            episodes = await client.get_episodes(ref.arr_series_id)
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.warning(
                f"Could not check Sonarr config {ref.service_config_id} for a "
                f"remaining copy: {e} - keeping the library records"
            )
            return True
        if any(
            item.get("hasFile") or _coerce_int(item.get("episodeFileId"))
            for item in _sonarr_episodes_in_scope(
                episodes, season_number, episode_number
            )
        ):
            return True
    return False


@candidate_scope
async def _delete_copy_limited_candidates(
    candidate_ids: frozenset[int],
    approved_by: str = "system",
) -> int:
    """Run manual schedules that name the Sonarr copies they may remove.

    Every named copy is verified before any is touched, there is no default
    client or media server fallback, and the candidate only completes once all
    of them are done. Returns the number completed.
    """
    completed = 0
    async with async_db() as db:
        settings_row = (await db.execute(select(GeneralSettings))).scalars().first()
        candidates: Sequence[ReclaimCandidate] = (
            await db.scalars(
                select(ReclaimCandidate)
                .join(Series, ReclaimCandidate.series_id == Series.id)
                .where(ReclaimCandidate.id.in_(candidate_ids))
                .where(Series.removed_at.is_(None))
            )
        ).all()
        if settings_row and settings_row.favorites_ignore_enabled and candidates:
            candidates, _ = await _filter_series_candidates_by_favorites(
                db,
                candidates,
                protect_all_users=bool(settings_row.favorites_protect_all_users),
                usernames={
                    _normalize_favorites_username(str(raw))
                    for raw in settings_row.favorites_usernames or []
                    if str(raw).strip()
                },
            )
    action: ArrDeleteAction = _coerce_arr_delete_fallback(
        settings_row.default_arr_delete_behavior if settings_row else None
    )
    add_import_exclusion = (
        settings_row.add_arr_import_exclusions_on_delete if settings_row else True
    )
    path_mappings: list[dict[str, Any]] = (
        settings_row.path_mappings or [] if settings_row else []
    )

    for candidate in candidates:
        select_candidate(candidate.id)
        async with async_db() as db:
            series = await db.get(Series, candidate.series_id)
            season = (
                await db.get(Season, candidate.season_id)
                if candidate.season_id
                else None
            )
            episode = (
                await db.get(Episode, candidate.episode_id)
                if candidate.episode_id
                else None
            )
            refs = (
                await db.scalars(
                    select(SeriesArrRef)
                    .where(SeriesArrRef.series_id == candidate.series_id)
                    .order_by(SeriesArrRef.service_config_id)
                )
            ).all()
        if (
            series is None
            or (candidate.season_id and season is None)
            or (candidate.episode_id and episode is None)
        ):
            continue
        season_number = season.season_number if season else None
        episode_number = episode.episode_number if episode else None
        label = series.title
        if season_number is not None:
            label += f" S{season_number:02d}"
        if episode_number is not None:
            label += f"E{episode_number:02d}"
        criteria = candidate.matched_criteria or {}
        selected_ids = set(criteria[MANUAL_ARR_CONFIG_IDS])
        removed_before = set(criteria.get(MANUAL_ARR_REMOVED_IDS) or [])
        finished_before = set(criteria.get(MANUAL_ARR_FINISHED_IDS) or [])
        recorded_raw = criteria.get(MANUAL_ARR_FILE_INVENTORY)
        recorded_files: dict[str, object] = (
            dict(recorded_raw) if isinstance(recorded_raw, dict) else {}
        )
        schedule_id = criteria.get("scheduled_deletion_id")

        # Canceling is final for a deletion request (#529), so its schedule
        # cannot be made again; the checks stay the same either way.
        retry_remedy = (
            "a deletion request cannot be scheduled again, so an administrator "
            "must review this copy in Sonarr directly"
            if candidate.delete_request_id is not None
            else "cancel and schedule it again"
        )
        copies: list[_SelectedSonarrCopy] = []
        errors: list[str] = []
        # a copy an earlier run finished is not looked at or touched again
        for config_id in sorted(selected_ids - removed_before - finished_before):
            recorded = _recorded_file_inventory(recorded_files.get(str(config_id)))
            if (
                recorded is None
                and (removed_before or finished_before)
                and action != "unmonitor_only"
            ):
                # every copy is recorded before the first one is touched
                errors.append(
                    f"Sonarr config {config_id} has no record of the files it held "
                    f"when this deletion was first run; {retry_remedy}"
                )
                continue
            try:
                copies.append(
                    await _verify_selected_sonarr_copy(
                        series,
                        config_id,
                        refs,
                        selected_ids,
                        season_number=season_number,
                        episode_number=episode_number,
                        action=action,
                        path_mappings=path_mappings,
                        recorded=recorded,
                        retry_remedy=retry_remedy,
                    )
                )
            except PlaybackDeferred:
                raise
            except ValueError as e:
                errors.append(str(e))
            except Exception as e:
                errors.append(
                    f"Sonarr config {config_id} could not be checked: "
                    f"{describe_exception(e)}"
                )
        if errors:
            await _mark_candidate_delete_failure(
                candidate.id,
                f"Nothing was removed from '{label}' by this run: {'; '.join(errors)}",
            )
            continue

        fresh = {
            str(copy.config_id): {
                key: [path, size] for key, (path, size) in copy.inventory.items()
            }
            for copy in copies
            if action != "unmonitor_only"
            and _recorded_file_inventory(recorded_files.get(str(copy.config_id)))
            is None
        }
        if fresh and schedule_id:
            # What each copy held before anything was removed: a retry deletes
            # only these files, whatever the library shows by then.
            async with async_db() as db:
                schedule = await db.get(ScheduledDeletion, schedule_id)
                if schedule:
                    schedule.target = {
                        **schedule.target,
                        "arr_file_inventory": {
                            **(schedule.target.get("arr_file_inventory") or {}),
                            **fresh,
                        },
                    }
                    await db.commit()

        done: list[_SelectedSonarrCopy] = []
        deferred: PlaybackDeferred | None = None
        for copy in copies:
            try:
                await _remove_selected_sonarr_copy(
                    copy,
                    season_number=season_number,
                    episode_number=episode_number,
                    action=action,
                    add_import_exclusion=add_import_exclusion,
                )
                done.append(copy)
                playback_step_completed(f"Finished {copy.label}")
            except PlaybackDeferred as exc:
                # record what was already done before passing it on
                deferred = exc
                break
            except Exception as e:
                errors.append(f"{copy.label}: {describe_exception(e)}")
                LOG.error(f"Could not remove '{label}' from {copy.label}: {e}")

        keep_files = action == "unmonitor_only"
        history_action = (
            "unmonitored_only"
            if keep_files
            else "unmonitored"
            if action == "unmonitor"
            else "deleted"
        )
        copy_remains = (
            keep_files
            or bool(errors)
            or deferred is not None
            or await _unselected_sonarr_copy_remains(
                refs, selected_ids, season_number, episode_number
            )
        )
        applied = [copy for copy in copies if copy.applied]
        # a copy with no files in scope removed nothing worth recording
        changed = [copy for copy in applied if keep_files or copy.file_ids]
        entries_removed = {copy.config_id for copy in copies if copy.entry_removed}

        async with async_db() as db:
            for copy in changed:
                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.SERIES,
                        tmdb_id=series.tmdb_id,
                        name=label,
                        size=copy.size or None,
                        action=history_action,
                    )
                )
            # A rescheduled run must not look for entries this one deleted.
            if (done or entries_removed) and schedule_id:
                schedule = await db.get(ScheduledDeletion, schedule_id)
                if schedule:
                    schedule.target = {
                        **schedule.target,
                        "removed_arr_config_ids": sorted(
                            removed_before | entries_removed
                        ),
                        "finished_arr_config_ids": sorted(
                            finished_before | {copy.config_id for copy in done}
                        ),
                    }
            if not errors and deferred is None:
                await db.execute(
                    delete(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
            # The series, season and episode rows are shared by all copies, so
            # they only go once no copy is left.
            if not copy_remains:
                series_db = await db.get(Series, series.id)
                if episode is not None and season is not None:
                    episode_db = await db.get(Episode, episode.id)
                    season_db = await db.get(Season, season.id)
                    size = episode_db.size or 0 if episode_db else 0
                    if episode_db:
                        await _drop_episode_record(db, episode_db)
                    if season_db:
                        season_db.size = max(0, (season_db.size or 0) - size)
                        if season_db.episode_count:
                            season_db.episode_count -= 1
                    if series_db and series_db.size:
                        series_db.size = max(0, series_db.size - size)
                    await db.flush()
                    if season_db and not await db.scalar(
                        select(Episode.id)
                        .where(Episode.season_id == season.id)
                        .limit(1)
                    ):
                        await _drop_season_record(db, season_db)
                elif season is not None:
                    season_db = await db.get(Season, season.id)
                    if series_db and series_db.size:
                        series_db.size = max(0, series_db.size - (season.size or 0))
                    if season_db:
                        await _drop_season_record(db, season_db)
                elif series_db:
                    series_db.removed_at = datetime.now(UTC)
                    series_db.added_at = None
            await db.commit()

        if (
            not copy_remains
            and season is None
            and service_manager.has_seerr
            and series.tmdb_id
        ):
            await _reset_seerr_tv_requests(series.tmdb_id)

        for copy in changed:
            # the narrowest path that covers what was removed
            event_path = copy.folder
            local_path = copy.local_folder
            if episode_number is not None and copy.files:
                event_path = copy.files[0]
            elif season_number is not None:
                if local_path:
                    event_path = f"{copy.folder}/{local_path.name}"
                elif copy.files:
                    event_path = normalize_fpath(copy.files[0]).rsplit("/", 1)[0]
            await _dispatch_reclaim_event(
                action=history_action,
                media_type=MediaType.SERIES,
                title=series.title,
                tmdb_id=series.tmdb_id,
                candidate_id=candidate.id,
                path=event_path,
                local_path=str(local_path) if local_path else None,
                service_type=Service.SONARR,
                service_config_id=copy.config_id,
                season_id=candidate.season_id,
                season_number=season_number,
                episode_id=candidate.episode_id,
                episode_number=episode_number,
                reclaimed_bytes=None if keep_files else copy.size or None,
            )
        if applied and not keep_files:
            # Path scans only: a shared media server item may be another copy.
            await _reconcile_media_server_after_delete(
                item_id=None,
                paths=[copy.folder for copy in applied],
                allow_delete_item=False,
                context=f"copy cleanup '{label}'",
            )
        await _best_effort_sonarr_refresh(
            {
                copy.config_id: {copy.series_id}
                for copy in applied
                if not copy.entry_removed
            },
            context="copy cleanup",
        )

        if deferred is not None:
            raise deferred
        if errors:
            removed = ", ".join(copy.label for copy in done) or "none"
            await _mark_candidate_delete_failure(
                candidate.id,
                f"Not every selected copy of '{label}' was removed (done: "
                f"{removed}): {'; '.join(errors)}",
            )
        else:
            completed += 1

    return completed


@candidate_scope
async def _delete_movies_via_media_server(
    candidates: Sequence[ReclaimCandidate],
    already_deleted: list[dict[str, Any]],
    approved_by: str = "system",
) -> int:
    """Deletes movies via the main media server as fallback when not in Radarr.

    Uses whichever Plex/Jellyfin/Emby server is designated as main.  If no main is
    set, falls back to whichever of Jellyfin/Emby/Plex is initialized (Jellyfin
    first).

    Returns count of movies deleted.
    """
    already_deleted_ids = {m["movie_id"] for m in already_deleted}
    remaining_candidates = [
        c for c in candidates if c.movie_id and c.movie_id not in already_deleted_ids
    ]

    if not remaining_candidates:
        return 0

    LOG.info(
        f"Attempting to delete {len(remaining_candidates)} movies via media server"
    )

    main_service = service_manager.main_media_server
    if not main_service:
        LOG.warning("No main media server available for movie deletion fallback")
        for candidate in remaining_candidates:
            select_candidate(candidate.id)
            await _add_candidate_delete_failure(
                candidate.id,
                "Media server fallback unavailable: no main media server is set",
            )
        return 0

    main_service_type = service_manager.main_media_server_type or Service.PLEX

    # load movies with their versions
    async with async_db() as db:
        movie_ids = [c.movie_id for c in remaining_candidates]
        result = await db.execute(
            select(Movie)
            .where(Movie.id.in_(movie_ids))
            .options(selectinload(Movie.versions))
        )
        movies = {m.id: m for m in result.scalars().all()}

    deleted_count = 0

    for candidate in remaining_candidates:
        select_candidate(candidate.id)
        if candidate.movie_id is None:
            continue
        movie = movies.get(candidate.movie_id)
        if not movie or not movie.tmdb_id:
            if movie:
                await _add_candidate_delete_failure(
                    candidate.id,
                    f"Media server fallback skipped: '{movie.title}' has no TMDB ID",
                )
            continue

        service_versions = [v for v in movie.versions if v.service == main_service_type]
        if not service_versions:
            reason = (
                f"Media server fallback skipped: '{movie.title}' is not linked "
                "to an item on the main media server "
                f"({main_service_type.value.title()}). Run a media server sync, "
                "then retry"
            )
            await _add_candidate_delete_failure(candidate.id, reason)
            LOG.warning(reason)
            continue

        try:
            # delete each unique item (same movie may appear in multiple libraries)
            deleted_item_ids: set[str] = set()
            for ver in service_versions:
                if ver.service_item_id not in deleted_item_ids:
                    await main_service.delete_item(ver.service_item_id)
                    deleted_item_ids.add(ver.service_item_id)

            # attempt filesystem sibling cleanup for each deleted version
            path_mappings = await _load_path_mappings()
            for ver in service_versions:
                local_path = resolve_path(
                    ver.path, path_mappings, service_type=main_service_type.value
                )
                if local_path:
                    try:
                        await playback_checkpoint(
                            path=str(local_path), directory=False, siblings=True
                        )
                        sibling_cleanup(local_path)
                        playback_step_completed(
                            "Cleaned up matching files at " + str(local_path)
                        )
                    except PlaybackDeferred:
                        raise
                    except Exception as fs_err:
                        LOG.warning(
                            f"sibling_cleanup failed for '{ver.path}': {fs_err}"
                        )

            # mark as removed and delete candidate
            async with async_db() as db:
                result = await db.execute(
                    select(Movie).where(Movie.id == candidate.movie_id)
                )
                movie_obj = result.scalar_one_or_none()
                if movie_obj:
                    movie_obj.removed_at = datetime.now(UTC)
                    movie_obj.added_at = None

                result = await db.execute(
                    select(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
                cand = result.scalar_one_or_none()
                if cand:
                    await db.delete(cand)

                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.MOVIE,
                        tmdb_id=movie.tmdb_id,
                        name=movie.title,
                        size=movie.size,
                    )
                )

                await db.commit()

            deleted_count += 1
            LOG.info(f"Deleted movie '{movie.title}' via {main_service_type}")
            for ver in service_versions:
                await _dispatch_reclaim_event(
                    action="deleted",
                    media_type=MediaType.MOVIE,
                    title=movie.title,
                    tmdb_id=movie.tmdb_id,
                    candidate_id=candidate.id,
                    path=ver.path,
                    service_type=main_service_type,
                    movie_version_id=ver.id,
                    reclaimed_bytes=ver.size or None,
                )

        except PlaybackDeferred:
            raise
        except Exception as e:
            detail = describe_exception(e)
            await _add_candidate_delete_failure(
                candidate.id,
                f"Media server ({main_service_type.value.title()}) could not delete "
                f"'{movie.title}': {detail}",
            )
            LOG.error(
                f"Failed to delete movie '{movie.title}' via "
                f"{main_service_type}: {detail}",
                exc_info=True,
            )

    return deleted_count


@candidate_scope
async def _delete_series_via_media_server(
    candidates: Sequence[ReclaimCandidate],
    already_deleted: list[dict[str, Any]],
    approved_by: str = "system",
) -> int:
    """Deletes series via Jellyfin or Plex as fallback when not in Sonarr.

    Args:
        candidates: All series candidates
        already_deleted: List of series already deleted via Sonarr

    Returns:
        Count of series deleted via media servers
    """
    already_deleted_ids = {s["series_id"] for s in already_deleted}
    remaining_candidates = [
        c for c in candidates if c.series_id and c.series_id not in already_deleted_ids
    ]

    if not remaining_candidates:
        return 0

    LOG.info(
        f"Attempting to delete {len(remaining_candidates)} series via media server (not in Sonarr)"
    )
    deleted_count = 0

    main_service = service_manager.main_media_server
    if not main_service:
        LOG.warning("No main media server available for series deletion fallback")
        for candidate in remaining_candidates:
            select_candidate(candidate.id)
            await _add_candidate_delete_failure(
                candidate.id,
                "Media server fallback unavailable: no main media server is set",
            )
        return 0

    main_service_type = service_manager.main_media_server_type or Service.PLEX

    # get series from database to access service refs
    async with async_db() as db:
        series_ids = [c.series_id for c in remaining_candidates]
        result = await db.execute(
            select(Series)
            .where(Series.id.in_(series_ids))
            .options(selectinload(Series.service_refs))
        )
        series = {s.id: s for s in result.scalars().all()}

    for candidate in remaining_candidates:
        select_candidate(candidate.id)
        if candidate.series_id is None:
            continue
        series_obj = series.get(candidate.series_id)
        if not series_obj or not series_obj.tmdb_id:
            if series_obj:
                await _add_candidate_delete_failure(
                    candidate.id,
                    f"Media server fallback skipped: '{series_obj.title}' has no "
                    "TMDB ID",
                )
            continue

        ref = next(
            (r for r in series_obj.service_refs if r.service == main_service_type),
            None,
        )
        if not ref:
            reason = (
                f"Media server fallback skipped: '{series_obj.title}' is not linked "
                "to an item on the main media server "
                f"({main_service_type.value.title()}). Run a media server sync, "
                "then retry"
            )
            await _add_candidate_delete_failure(candidate.id, reason)
            LOG.warning(reason)
            continue

        try:
            await main_service.delete_item(ref.service_id)

            async with async_db() as db:
                result = await db.execute(
                    select(Series).where(Series.id == candidate.series_id)
                )
                series_db = result.scalar_one_or_none()
                if series_db:
                    series_db.removed_at = datetime.now(UTC)
                    series_db.added_at = None

                result = await db.execute(
                    select(ReclaimCandidate).where(ReclaimCandidate.id == candidate.id)
                )
                cand = result.scalar_one_or_none()
                if cand:
                    await db.delete(cand)

                if service_manager.has_seerr and series_obj.tmdb_id:
                    try:
                        await _reset_seerr_tv_requests(series_obj.tmdb_id)
                    except PlaybackDeferred:
                        raise
                    except Exception as e:
                        LOG.warning(
                            f"Failed to reset Seerr request for {series_obj.title}: {e}"
                        )

                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.SERIES,
                        tmdb_id=series_obj.tmdb_id,
                        name=series_obj.title,
                        size=series_db.size if series_db else None,
                    )
                )

                await db.commit()

            deleted_count += 1
            LOG.info(f"Deleted series '{series_obj.title}' via {main_service_type}")
            await _dispatch_reclaim_event(
                action="deleted",
                media_type=MediaType.SERIES,
                title=series_obj.title,
                tmdb_id=series_obj.tmdb_id,
                candidate_id=candidate.id,
                path=ref.path,
                service_type=main_service_type,
                reclaimed_bytes=series_obj.size or None,
            )

        except PlaybackDeferred:
            raise
        except Exception as e:
            detail = describe_exception(e)
            await _add_candidate_delete_failure(
                candidate.id,
                f"Media server ({main_service_type.value.title()}) could not delete "
                f"'{series_obj.title}': {detail}",
            )
            LOG.error(
                f"Failed to delete series '{series_obj.title}' via "
                f"{main_service_type}: {detail}",
                exc_info=True,
            )

    return deleted_count


async def _reset_seerr_tv_requests(tmdb_id: int) -> None:
    """Remove a series and its requests from each configured Seerr instance.

    Movie cleanup leaves availability to Seerr's per-quality sync because a
    title-wide reset would also erase requests for a surviving quality.
    """
    for config_id, client in service_manager.seerr_clients().items():
        try:
            await client.delete_tv_requests(tmdb_id)
            LOG.debug(
                f"Deleted Seerr TV requests for TMDB ID {tmdb_id} on config {config_id}"
            )
            await client.delete_tv_media(tmdb_id)
            LOG.debug(
                f"Deleted Seerr TV media for TMDB ID {tmdb_id} on config {config_id}"
            )
        except PermissionError as e:
            LOG.warning(
                f"Seerr permission error for TMDB {tmdb_id} on config {config_id}: {e}"
            )
        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.warning(
                f"Failed to delete Seerr data for TMDB {tmdb_id} "
                f"on config {config_id}: {e}"
            )


async def _delete_candidates_prepared(
    candidate_ids: list[int], approved_by: str = "system"
) -> tuple[int, int]:
    """Safely delete candidates after pruning managed Leaving Soon collections."""
    unique_candidate_ids = list(dict.fromkeys(candidate_ids))
    if not unique_candidate_ids:
        return 0, 0

    try:
        await _prune_leaving_soon_before_candidate_actions(unique_candidate_ids)
    except PlaybackDeferred:
        raise
    except Exception as e:
        error = f"Deletion blocked by Leaving Soon collection cleanup: {e}"
        LOG.error(error)
        await _mark_candidate_delete_failures(unique_candidate_ids, error)
        await _reconcile_leaving_soon_after_candidate_actions()
        return 0, len(unique_candidate_ids)

    try:
        return await _delete_specific_candidates_impl(
            unique_candidate_ids,
            approved_by=approved_by,
        )
    finally:
        await _reconcile_leaving_soon_after_candidate_actions()


async def _verify_pressure_dispatch(
    dispatch: _PressureDispatch, *, allow_stop: bool = True
) -> None:
    if allow_stop and dispatch.run is not None and dispatch.run.stop_requested:
        raise _PressureDispatchAborted("stopped_by_admin")
    async with async_db() as db:
        rules = (
            await db.scalars(
                select(ReclaimRule).where(
                    ReclaimRule.id.in_(dispatch.authorizing_rules)
                )
            )
        ).all()
        current = {rule.id: pressure_rule_revision(rule) for rule in rules}
    if current != dispatch.authorizing_rules:
        raise _PressureDispatchAborted("rule_changed")
    if allow_stop and dispatch.run is not None and dispatch.run.stop_requested:
        raise _PressureDispatchAborted("stopped_by_admin")


async def _delete_verified_pressure_target(
    dispatch: _PressureDispatch, candidate_ids: list[int], approved_by: str
) -> tuple[int, int]:
    target = dispatch.target
    if candidate_ids != [target.candidate_id]:
        raise PressureUnavailable("Pressure cleanup requires exactly one candidate")
    policy = dispatch.policy
    disk = await _measure_pressure_disk(policy, dispatch.initial_disk)
    async with async_db() as db:
        fresh = await _prepare_pressure_target(
            db, target.candidate_id, policy, disk, dispatch.authorizing_rules
        )
        settings_row = await db.scalar(select(GeneralSettings).limit(1))
        add_import_exclusion = (
            settings_row.add_arr_import_exclusions_on_delete if settings_row else True
        )
    if fresh != target:
        await _verify_pressure_dispatch(dispatch)
        raise PressureUnavailable(
            "The selected target or its files changed before deletion"
        )
    eligible, _, _ = await _select_auto_delete_eligible_candidate_ids(
        pressure_rules=set(dispatch.authorizing_rules),
        only_id=target.candidate_id,
        pressure_review=policy.review_days > 0,
    )
    if not eligible:
        raise _PressureTargetIneligible
    disk = await _measure_pressure_disk(policy, disk)
    if disk.value(policy.unit) >= policy.target:
        raise _PressureTargetReached(disk)
    dispatch.before_delete = disk
    await _reset_candidate_delete_errors(candidate_ids)
    if target.movie_version_id is not None:
        assert isinstance(target.client, RadarrClient)
        deleted = await _delete_movie_version_files_via_radarr(
            target.media_id,
            candidate_ids,
            {target.movie_version_id},
            {(target.config_id, target.arr_id): [target.files[0].id]},
            approved_by=approved_by,
            radarr_clients={target.config_id: target.client},
            remove_empty_arr_entry=True,
            add_import_exclusion=add_import_exclusion,
            before_delete=partial(_verify_pressure_dispatch, dispatch),
            verify_removed=target.verify_removed,
        )
    elif target.episode_id is not None:
        deleted = await _delete_episode_candidates(
            frozenset(candidate_ids),
            approved_by=approved_by,
            pressure_dispatch=dispatch,
        )
    elif target.season_id is not None:
        deleted = await _delete_season_candidates(
            frozenset(candidate_ids),
            approved_by=approved_by,
            pressure_dispatch=dispatch,
        )
    else:
        deleted = await _delete_series_candidates(
            frozenset(candidate_ids),
            approved_by=approved_by,
            pressure_dispatch=dispatch,
        )
    return deleted, 1 - deleted


def _pressure_target_refs(
    refs: Sequence[SeriesArrRef], dispatch: _PressureDispatch
) -> list[SeriesArrRef]:
    """Keep only the Sonarr entry the pressure target was planned against."""
    route = (dispatch.target.config_id, dispatch.target.arr_id)
    matching = [
        ref for ref in refs if (ref.service_config_id, ref.arr_series_id) == route
    ]
    if not matching:
        raise PressureUnavailable("The Sonarr route changed before deletion")
    return matching


async def _delete_pressure_episode_files(
    dispatch: _PressureDispatch,
    client: SonarrClient,
    config_id: int,
    arr_series_id: int,
) -> None:
    """Delete exactly the files a pressure season/episode target was planned with."""
    target = dispatch.target
    if (
        target.client is not client
        or target.config_id != config_id
        or target.arr_id != arr_series_id
    ):
        raise PressureUnavailable("The Sonarr route changed before deletion")
    for index, file in enumerate(target.files):
        await client.delete_episode_file(
            file.id,
            before_delete=partial(
                _verify_pressure_dispatch, dispatch, allow_stop=index == 0
            ),
        )
    await target.verify_removed()


async def _delete_specific_candidates_impl(
    candidate_ids: list[int], approved_by: str = "system"
) -> tuple[int, int]:
    """Deletes specific reclaim candidates by their IDs.

    Uses the same deletion priority as delete_cleanup_candidates:
    Radarr/Sonarr first, then Jellyfin/Emby/Plex (main server first) fallback.

    Returns (deleted_count, failed_count).
    """
    if not candidate_ids:
        return 0, 0

    if (pressure := _current_pressure_dispatch.get()) is not None:
        return await _delete_verified_pressure_target(
            pressure, candidate_ids, approved_by
        )

    restrict = frozenset(candidate_ids)

    # look up which types/actions we're dealing with so we only invoke relevant paths
    async with async_db() as db:
        result = await db.execute(
            select(
                ReclaimCandidate.id,
                ReclaimCandidate.media_type,
                ReclaimCandidate.matched_rule_ids,
            ).where(ReclaimCandidate.id.in_(restrict))
        )
        rows = result.all()
        copy_limited_ids = frozenset(
            candidate.id
            for candidate in await db.scalars(
                select(ReclaimCandidate).where(
                    ReclaimCandidate.id.in_(restrict),
                    ReclaimCandidate.media_type == MediaType.SERIES,
                )
            )
            if _is_copy_limited(candidate)
        )

    found_ids = {r[0] for r in rows}
    all_rule_ids = {
        rule_id for _id, _type, rule_ids in rows for rule_id in (rule_ids or [])
    }
    rules_by_id: dict[int, ReclaimRule] = {}
    if all_rule_ids:
        async with async_db() as db:
            rules_by_id = {
                rule.id: rule
                for rule in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(all_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    # A profile change removes nothing, so it is routed out before the
    # move/delete split rather than being treated as a gentler delete.
    profile_ids = {
        candidate_id
        for candidate_id, _media_type, rule_ids in rows
        if _quality_profile_target(rule_ids or [], rules_by_id) is not None
    }
    move_ids = {
        candidate_id
        for candidate_id, _media_type, rule_ids in rows
        if candidate_id not in profile_ids
        and _matched_rule_ids_should_move_instead_of_delete(rule_ids or [], rules_by_id)
    }
    delete_ids = found_ids - move_ids - profile_ids
    delete_restrict = frozenset(delete_ids)
    delete_ids_by_type: dict[MediaType, set[int]] = {}
    for candidate_id, media_type, _rule_ids in rows:
        if candidate_id in delete_ids:
            delete_ids_by_type.setdefault(media_type, set()).add(candidate_id)
    types = set(delete_ids_by_type)

    LOG.info(
        f"Manual deletion of {len(found_ids)} candidate(s) requested "
        f"({len(move_ids)} move-routed, {len(profile_ids)} profile-routed, "
        f"{len(delete_ids)} delete-routed, "
        f"movies={MediaType.MOVIE in types}, series={MediaType.SERIES in types})"
    )

    # a leftover error from an earlier attempt would suppress this attempt's
    # diagnosis, so every candidate starts this run with a blank error
    await _reset_candidate_delete_errors(delete_ids | profile_ids)

    profile_changed = 0
    profile_failed = 0
    if profile_ids:
        profile_changed, profile_failed = await _change_quality_profile_candidates(
            list(profile_ids), rules_by_id, approved_by=approved_by
        )

    moved = 0
    move_failed = 0
    if move_ids:
        moved, move_failed = await _move_specific_candidates_impl(
            list(move_ids), approved_by=approved_by
        )

    delete_deleted = 0
    if MediaType.MOVIE in types:
        if _has_delete_route(MediaType.MOVIE):
            delete_deleted += await _delete_movie_candidates(
                restrict_to_ids=delete_restrict, approved_by=approved_by
            )
        else:
            await _mark_no_delete_route(
                delete_ids_by_type[MediaType.MOVIE], MediaType.MOVIE
            )

    if copy_limited_ids:
        delete_deleted += await _delete_copy_limited_candidates(
            copy_limited_ids, approved_by=approved_by
        )

    # An empty restriction would mean every candidate to the functions below.
    series_ids = frozenset(
        delete_ids_by_type.get(MediaType.SERIES, set()) - copy_limited_ids
    )
    if series_ids:
        if _has_delete_route(MediaType.SERIES):
            delete_deleted += await _delete_series_candidates(
                restrict_to_ids=series_ids, approved_by=approved_by
            )
            delete_deleted += await _delete_season_candidates(
                restrict_to_ids=series_ids, approved_by=approved_by
            )
            delete_deleted += await _delete_episode_candidates(
                restrict_to_ids=series_ids, approved_by=approved_by
            )
        else:
            await _mark_no_delete_route(series_ids, MediaType.SERIES)

    delete_failed = max(0, len(delete_ids) - delete_deleted)
    failed = move_failed + delete_failed + profile_failed
    if delete_failed:
        await _diagnose_unhandled_delete_failures(delete_ids)
    processed = moved + delete_deleted + profile_changed
    LOG.info(f"Manual deletion complete: {processed} processed, {failed} failed")
    return processed, failed


def _current_quality_profile_id(raw: Mapping[str, Any] | None) -> int | None:
    """Read qualityProfileId off an Arr record, if it carried one."""
    if not raw:
        return None
    value = raw.get("qualityProfileId")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


async def _change_quality_profile_candidates(
    candidate_ids: list[int],
    rules_by_id: dict[int, ReclaimRule],
    *,
    approved_by: str = "system",
) -> tuple[int, int]:
    """Move matching media onto another quality profile instead of removing it.

    Nothing is deleted, unmonitored or relocated: the Arr entry keeps its files
    and is pointed at a different profile, optionally with a search queued so a
    replacement release can be grabbed.

    An entry already sitting on the target profile is resolved without another
    write or search. Without that the item would keep matching its rule, be
    re-flagged on the next scan, and be searched again on every pass.

    Returns (changed_count, failed_count).
    """
    if not candidate_ids:
        return 0, 0

    async with async_db() as db:
        rows = (
            await db.execute(
                select(
                    ReclaimCandidate,
                    Movie.title.label("movie_title"),
                    Movie.tmdb_id.label("movie_tmdb_id"),
                    Movie.size.label("movie_size"),
                    Series.title.label("series_title"),
                    Series.tmdb_id.label("series_tmdb_id"),
                    Series.size.label("series_size"),
                )
                .outerjoin(Movie, ReclaimCandidate.movie_id == Movie.id)
                .outerjoin(Series, ReclaimCandidate.series_id == Series.id)
                .where(ReclaimCandidate.id.in_(candidate_ids))
            )
        ).all()

        movie_ids = [
            row.ReclaimCandidate.movie_id
            for row in rows
            if row.ReclaimCandidate.movie_id is not None
        ]
        series_ids = [
            row.ReclaimCandidate.series_id
            for row in rows
            if row.ReclaimCandidate.series_id is not None
        ]
        movie_refs: dict[int, list[tuple[int, int]]] = {}
        if movie_ids:
            for media_id, config_id, arr_id in (
                await db.execute(
                    select(
                        MovieArrRef.movie_id,
                        MovieArrRef.service_config_id,
                        MovieArrRef.arr_movie_id,
                    ).where(MovieArrRef.movie_id.in_(movie_ids))
                )
            ).all():
                movie_refs.setdefault(media_id, []).append((config_id, arr_id))
        series_refs: dict[int, list[tuple[int, int]]] = {}
        if series_ids:
            for media_id, config_id, arr_id in (
                await db.execute(
                    select(
                        SeriesArrRef.series_id,
                        SeriesArrRef.service_config_id,
                        SeriesArrRef.arr_series_id,
                    ).where(SeriesArrRef.series_id.in_(series_ids))
                )
            ).all():
                series_refs.setdefault(media_id, []).append((config_id, arr_id))

    radarr_clients = service_manager.radarr_clients()
    if not radarr_clients and service_manager.radarr:
        radarr_clients = {0: service_manager.radarr}
    sonarr_clients = service_manager.sonarr_clients()
    if not sonarr_clients and service_manager.sonarr:
        sonarr_clients = {0: service_manager.sonarr}

    # one listing per instance, reused by every candidate it covers
    radarr_profiles_by_config: dict[int, dict[int, int | None]] = {}
    sonarr_profiles_by_config: dict[int, dict[int, int | None]] = {}

    async def _radarr_current(config_id: int) -> dict[int, int | None]:
        cached = radarr_profiles_by_config.get(config_id)
        if cached is None:
            cached = {
                movie.id: _current_quality_profile_id(movie.raw)
                for movie in await radarr_clients[config_id].get_all_movies()
            }
            radarr_profiles_by_config[config_id] = cached
        return cached

    async def _sonarr_current(config_id: int) -> dict[int, int | None]:
        cached = sonarr_profiles_by_config.get(config_id)
        if cached is None:
            cached = {
                series.id: _current_quality_profile_id(series.raw)
                for series in await sonarr_clients[config_id].get_all_series()
            }
            sonarr_profiles_by_config[config_id] = cached
        return cached

    changed = 0
    failed = 0
    resolved_ids: list[int] = []
    history_rows: list[ReclaimHistory] = []
    events: list[dict[str, Any]] = []

    for row in rows:
        candidate = row.ReclaimCandidate
        target = _quality_profile_target(candidate.matched_rule_ids or [], rules_by_id)
        if target is None:
            failed += 1
            await _mark_candidate_delete_failure(
                candidate.id, "No matched rule names a quality profile to switch to"
            )
            continue
        profile_id, trigger_search = target

        is_movie = candidate.media_type is MediaType.MOVIE
        arr_label = "Radarr" if is_movie else "Sonarr"
        title = row.movie_title if is_movie else row.series_title
        tmdb_id = row.movie_tmdb_id if is_movie else row.series_tmdb_id
        size = row.movie_size if is_movie else row.series_size
        media_id = candidate.movie_id if is_movie else candidate.series_id
        clients = radarr_clients if is_movie else sonarr_clients

        refs = (movie_refs if is_movie else series_refs).get(media_id or 0, [])
        # None means automatic routing: any instance holding the item is fine
        allowed = _candidate_arr_config_ids(
            candidate, rules_by_id, "radarr" if is_movie else "sonarr"
        )
        if allowed:
            refs = [ref for ref in refs if ref[0] in allowed]
        refs = [ref for ref in refs if ref[0] in clients]

        if not refs:
            failed += 1
            await _mark_candidate_delete_failure(
                candidate.id,
                f"No reachable {arr_label} instance holds this item, so its "
                "quality profile cannot be changed",
            )
            continue

        applied = False
        try:
            for config_id, arr_id in refs:
                current = await (
                    _radarr_current(config_id)
                    if is_movie
                    else _sonarr_current(config_id)
                )
                if current.get(arr_id) == profile_id:
                    continue
                if is_movie:
                    await radarr_clients[config_id].set_movies_quality_profile(
                        [arr_id], profile_id
                    )
                    if trigger_search:
                        await radarr_clients[config_id].search_movies([arr_id])
                else:
                    await sonarr_clients[config_id].set_series_quality_profile(
                        [arr_id], profile_id
                    )
                    if trigger_search:
                        await sonarr_clients[config_id].search_series([arr_id])
                # keep the cache truthful for any sibling candidate in this run
                current[arr_id] = profile_id
                applied = True
        except PlaybackDeferred:
            raise
        except Exception as exc:
            failed += 1
            await _mark_candidate_delete_failure(
                candidate.id, f"Quality profile change failed: {exc}"
            )
            continue

        changed += 1
        resolved_ids.append(candidate.id)
        if applied:
            search_note = "search queued" if trigger_search else "no search"
            LOG.info(
                f"Moved '{title}' onto {arr_label} quality profile "
                f"{profile_id} ({search_note})"
            )
        else:
            LOG.info(
                f"'{title}' already sits on {arr_label} quality profile "
                f"{profile_id}; resolving the candidate without another search"
            )
        history_rows.append(
            ReclaimHistory(
                approved_by=approved_by,
                media_type=candidate.media_type,
                tmdb_id=tmdb_id,
                name=title,
                size=size,
                action="profile_changed",
            )
        )
        events.append(
            {
                "action": "profile_changed",
                "media_type": candidate.media_type,
                "title": title,
                "tmdb_id": tmdb_id,
                "candidate_id": candidate.id,
                "service_type": Service.RADARR if is_movie else Service.SONARR,
            }
        )

    if resolved_ids:
        async with async_db() as db:
            for resolved in (
                (
                    await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.id.in_(resolved_ids)
                        )
                    )
                )
                .scalars()
                .all()
            ):
                await db.delete(resolved)
            for history_row in history_rows:
                db.add(history_row)
            await db.commit()

    for event in events:
        await _dispatch_reclaim_event(**event)

    return changed, failed


async def _move_candidates_prepared(
    candidate_ids: list[int], approved_by: str = "system"
) -> tuple[int, int]:
    """Safely move candidates after pruning managed Leaving Soon collections."""
    unique_candidate_ids = list(dict.fromkeys(candidate_ids))
    if not unique_candidate_ids:
        return 0, 0

    try:
        await _prune_leaving_soon_before_candidate_actions(unique_candidate_ids)
    except PlaybackDeferred:
        raise
    except Exception as e:
        error = f"Move blocked by Leaving Soon collection cleanup: {e}"
        LOG.error(error)
        await _mark_candidate_delete_failures(unique_candidate_ids, error)
        await _reconcile_leaving_soon_after_candidate_actions()
        return 0, len(unique_candidate_ids)

    try:
        return await _move_specific_candidates_impl(
            unique_candidate_ids,
            approved_by=approved_by,
        )
    finally:
        await _reconcile_leaving_soon_after_candidate_actions()


@candidate_scope(action="move")
async def _move_specific_candidates_impl(
    candidate_ids: list[int], approved_by: str = "system"
) -> tuple[int, int]:
    """Move specific reclaim candidates to the configured destination root.

    Resolves each candidate's file path using configured path mappings, moves the
    file (and same stem siblings) to ``move_destination_root``, then removes the
    item from the arr/media-server without deleting the original (since it was
    already moved).

    Returns (moved_count, failed_count).
    """
    if not candidate_ids:
        return 0, 0

    # load move destinations + path mappings from DB
    async with async_db() as db:
        result = await db.execute(select(GeneralSettings))
        gen_settings = result.scalars().first()

    destination_movies_str = (
        gen_settings.move_destination_movies if gen_settings else None
    ) or ""
    destination_series_str = (
        gen_settings.move_destination_series if gen_settings else None
    ) or ""
    path_mappings = (gen_settings.path_mappings if gen_settings else None) or []
    default_arr_delete_behavior = _coerce_arr_delete_fallback(
        gen_settings.default_arr_delete_behavior if gen_settings else None
    )
    add_arr_import_exclusions_on_delete = bool(
        gen_settings.add_arr_import_exclusions_on_delete if gen_settings else True
    )
    favorites_ignore_enabled = bool(
        gen_settings.favorites_ignore_enabled if gen_settings else False
    )
    favorites_protect_all_users = bool(
        gen_settings.favorites_protect_all_users if gen_settings else False
    )
    favorites_usernames = {
        _normalize_favorites_username(str(raw))
        for raw in ((gen_settings.favorites_usernames or []) if gen_settings else [])
        if str(raw).strip()
    }

    # load candidates with their version/movie data
    async with async_db() as db:
        query = select(ReclaimCandidate).where(ReclaimCandidate.id.in_(candidate_ids))
        candidate_result = await db.execute(query)
        candidates: Sequence[ReclaimCandidate] = candidate_result.scalars().all()
        if favorites_ignore_enabled and candidates:
            movie_candidates = [
                candidate
                for candidate in candidates
                if candidate.media_type == MediaType.MOVIE
            ]
            series_candidates = [
                candidate
                for candidate in candidates
                if candidate.media_type == MediaType.SERIES
            ]
            (
                filtered_movie_candidates,
                skipped_movies,
            ) = await _filter_movie_candidates_by_favorites(
                db,
                movie_candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            (
                filtered_series_candidates,
                skipped_series,
            ) = await _filter_series_candidates_by_favorites(
                db,
                series_candidates,
                protect_all_users=favorites_protect_all_users,
                usernames=favorites_usernames,
            )
            allowed_ids = {
                candidate.id
                for candidate in [
                    *filtered_movie_candidates,
                    *filtered_series_candidates,
                ]
            }
            candidates = [
                candidate for candidate in candidates if candidate.id in allowed_ids
            ]
            skipped_total = skipped_movies + skipped_series
            if skipped_total:
                LOG.info(
                    f"Skipped {skipped_total} move candidate(s) due to favorites protection"
                )

        candidate_version_ids = [
            c.movie_version_id for c in candidates if c.movie_version_id
        ]
        ver_result = await db.execute(
            select(MovieVersion)
            .where(MovieVersion.id.in_(candidate_version_ids))
            .options(selectinload(MovieVersion.movie))
        )
        versions_by_id: dict[int, MovieVersion] = {
            v.id: v for v in ver_result.scalars().all()
        }

        all_rule_ids = {
            rule_id
            for candidate in candidates
            for rule_id in (candidate.matched_rule_ids or [])
        }
        rules_by_id: dict[int, ReclaimRule] = {}
        if all_rule_ids:
            rules_by_id = {
                rule.id: rule
                for rule in (
                    await db.execute(
                        select(ReclaimRule).where(ReclaimRule.id.in_(all_rule_ids))
                    )
                )
                .scalars()
                .all()
            }

    movie_arr_actions: dict[int, ArrDeleteAction] = {}
    series_arr_actions: dict[int, ArrDeleteAction] = {}
    for candidate in candidates:
        select_candidate(candidate.id)
        action = _get_arr_action(
            candidate,
            rules_by_id,
            default_arr_delete_behavior,
        )
        if candidate.movie_id is not None:
            movie_arr_actions[candidate.movie_id] = _merge_arr_action(
                movie_arr_actions.get(candidate.movie_id),
                action,
            )
        if candidate.series_id is not None:
            series_arr_actions[candidate.series_id] = _merge_arr_action(
                series_arr_actions.get(candidate.series_id),
                action,
            )

    moved = 0
    failed = 0
    move_radarr_refresh: dict[int, set[int]] = {}
    finalized_radarr_refs: set[tuple[int, int]] = set()

    #### movie candidates ####
    movie_candidates = [c for c in candidates if c.media_type == MediaType.MOVIE]
    for candidate in movie_candidates:
        select_candidate(candidate.id)
        exclusion_attributes: dict[str, str] = {}
        try:
            version = (
                versions_by_id.get(candidate.movie_version_id)
                if candidate.movie_version_id
                else None
            )
            if version is None:
                LOG.warning(
                    f"move_specific_candidates: candidate {candidate.id} has no movie version"
                )
                record_outcome(candidate.id, "failed", stage="validation")
                failed += 1
                continue

            movie = version.movie
            if movie is None:
                record_outcome(candidate.id, "failed", stage="validation")
                failed += 1
                continue

            # pick destination root based on media type
            dest_str = (
                destination_series_str
                if candidate.media_type == MediaType.SERIES
                else destination_movies_str
            )
            if not dest_str.strip():
                LOG.warning(
                    f"move_specific_candidates: destination not configured for "
                    f"{candidate.media_type} (candidate {candidate.id})"
                )
                record_outcome(candidate.id, "failed", stage="validation")
                failed += 1
                continue
            destination_root = Path(dest_str)

            local_path = resolve_path(
                version.path, path_mappings, service_type=version.service.value
            )
            if local_path is None:
                LOG.warning(
                    f"move_specific_candidates: cannot resolve path for '{version.path}' "
                    f"(candidate {candidate.id})"
                )
                record_outcome(candidate.id, "failed", stage="validation")
                failed += 1
                continue

            source_movie_folder = local_path.parent

            # move the file + same stem siblings to destination
            await playback_checkpoint(path=str(local_path), media_move=True)
            dest = move_media(
                local_path,
                destination_root,
                path_mappings,
                service_type=version.service.value,
            )
            playback_step_completed("Moved media from " + str(local_path))
            _cleanup_moved_source_directories(
                {source_movie_folder},
                context="move local cleanup",
            )
            source_movie_folder_cleared = not source_movie_folder.exists()

            # Honor the configured Arr action after the files are safely moved.
            # A Radarr entry is only removable when its complete source folder
            # is gone; otherwise deleting the entry could affect another version.
            radarr_clients = service_manager.radarr_clients()
            if not radarr_clients and service_manager.radarr:
                radarr_clients = {0: service_manager.radarr}
            if radarr_clients and movie.id:
                try:
                    async with async_db() as db:
                        arr_refs = (
                            await db.execute(
                                select(
                                    MovieArrRef.service_config_id,
                                    MovieArrRef.arr_movie_id,
                                    MovieArrRef.arr_movie_path,
                                ).where(MovieArrRef.movie_id == movie.id)
                            )
                        ).all()
                    arr_action = movie_arr_actions.get(movie.id, "unmonitor")
                    allowed_config_ids = _candidate_arr_config_ids(
                        candidate, rules_by_id, "radarr"
                    )
                    for config_id, arr_movie_id, arr_movie_path in arr_refs:
                        if config_id not in radarr_clients or arr_movie_id is None:
                            continue
                        if (
                            allowed_config_ids is not None
                            and config_id not in allowed_config_ids
                        ):
                            continue
                        if (
                            version.path
                            and arr_movie_path
                            and not _path_matches_arr_folder(
                                version.path,
                                arr_movie_path,
                                path_mappings,
                                path_service_type=version.service.value,
                                arr_service_type=Service.RADARR.value,
                                arr_service_config_id=config_id,
                            )
                        ):
                            continue
                        pair = (config_id, arr_movie_id)
                        if pair in finalized_radarr_refs:
                            continue
                        finalized_radarr_refs.add(pair)
                        if (
                            arr_action in {"delete", "remove_if_empty"}
                            and source_movie_folder_cleared
                        ):
                            await radarr_clients[config_id].delete_movies(
                                [arr_movie_id],
                                delete_files=False,
                                add_import_exclusion=(
                                    add_arr_import_exclusions_on_delete
                                ),
                            )
                            LOG.info(
                                f"move: removed '{movie.title}' from Radarr without "
                                f"deleting moved files (config_id={config_id}, "
                                f"arr_id={arr_movie_id})"
                            )
                        else:
                            if arr_action not in UNMONITOR_LIKE_ARR_ACTIONS:
                                LOG.info(
                                    f"move: retained '{movie.title}' in Radarr because "
                                    "the source folder still contains other content; "
                                    "falling back to unmonitor"
                                )
                            await radarr_clients[config_id].unmonitor_movies(
                                [arr_movie_id]
                            )
                            if arr_action == ARR_ACTION_LIST_EXCLUSION:
                                try:
                                    await radarr_clients[
                                        config_id
                                    ].add_import_exclusion(arr_movie_id)
                                    exclusion_attributes = {
                                        "arr_list_exclusion": "added"
                                    }
                                except Exception as exc:
                                    exclusion_attributes = {
                                        "arr_list_exclusion": "failed",
                                        "arr_list_exclusion_error": summarize_error_message(
                                            str(exc)
                                        )
                                        or "List exclusion failed",
                                    }
                                    raise
                            LOG.info(
                                f"move: unmonitored '{movie.title}' in Radarr "
                                f"(config_id={config_id}, arr_id={arr_movie_id})"
                            )
                            move_radarr_refresh.setdefault(config_id, set()).add(
                                arr_movie_id
                            )
                except PlaybackDeferred:
                    raise
                except Exception as arr_err:
                    LOG.warning(
                        f"move_specific_candidates: Radarr finalization failed for "
                        f"'{movie.title}' after files were moved; no delete fallback "
                        f"will be attempted: {arr_err}"
                    )

            # Remove the item from the media server after the local files have
            # already been moved. This is intentionally best-effort and never
            # falls back to the normal destructive delete path.
            try:
                main_service = service_manager.main_media_server
                if main_service:
                    await main_service.delete_movie_version(
                        version.service_item_id, version.service_media_id
                    )
            except PlaybackDeferred:
                raise
            except Exception as svc_err:
                LOG.warning(
                    f"move_specific_candidates: media-server metadata removal failed "
                    f"for '{movie.title}' after files were moved; no delete fallback "
                    f"will be attempted: {svc_err}"
                )
            await _scan_secondary_media_servers(
                [version.path], context=f"move '{movie.title}'"
            )

            # update DB
            async with async_db() as db:
                # bulk-delete all candidates and delete-requests referencing this
                # version before removing the version row (no ondelete on their FKs)
                await db.execute(
                    delete(ReclaimCandidate).where(
                        ReclaimCandidate.movie_version_id == version.id
                    )
                )
                await db.execute(
                    delete(DeleteRequest).where(
                        DeleteRequest.movie_version_id == version.id
                    )
                )

                ver_result = await db.execute(
                    select(MovieVersion).where(MovieVersion.id == version.id)
                )
                ver_db = ver_result.scalar_one_or_none()
                if ver_db:
                    deleted_size = ver_db.size or 0
                    movie_result = await db.execute(
                        select(Movie).where(Movie.id == ver_db.movie_id)
                    )
                    movie_db = movie_result.scalar_one_or_none()
                    if movie_db and movie_db.size:
                        movie_db.size = max(0, movie_db.size - deleted_size)
                    await detach_movie_version_references(db, [ver_db.id])
                    await db.delete(ver_db)
                    await db.flush()
                    await _soft_remove_movie_if_empty(db, ver_db.movie_id)

                db.add(
                    ReclaimHistory(
                        approved_by=approved_by,
                        media_type=MediaType.MOVIE,
                        tmdb_id=movie.tmdb_id,
                        name=movie.title,
                        path=version.path,
                        size=version.size,
                        attributes=_build_reclaim_history_attributes(
                            movie_version=version,
                            sonarr_monitoring=exclusion_attributes,
                        ),
                        action="moved",
                        destination_path=str(dest),
                    )
                )
                await db.commit()

            moved += 1
            LOG.info(f"Moved '{movie.title}' version {version.id} to {dest}")
            await _dispatch_reclaim_event(
                action="moved",
                media_type=MediaType.MOVIE,
                title=movie.title,
                tmdb_id=movie.tmdb_id,
                candidate_id=candidate.id,
                path=version.path,
                local_path=str(local_path),
                destination_path=str(dest),
                service_type=version.service,
                movie_version_id=version.id,
            )

        except PlaybackDeferred:
            raise
        except Exception as e:
            LOG.error(
                f"move_specific_candidates: failed for candidate {candidate.id}: {e}",
                exc_info=True,
            )
            record_outcome(candidate.id, "failed", error=e)
            failed += 1

    await _best_effort_radarr_rescan(
        move_radarr_refresh,
        context="move cleanup",
    )

    series_moved, series_failed = await _move_series_candidates(
        candidates,
        destination_series_str=destination_series_str,
        path_mappings=path_mappings,
        rules_by_id=rules_by_id,
        series_arr_actions=series_arr_actions,
        default_arr_delete_behavior=default_arr_delete_behavior,
        add_arr_import_exclusions_on_delete=add_arr_import_exclusions_on_delete,
        approved_by=approved_by,
    )
    return moved + series_moved, failed + series_failed


@candidate_scope(action="move")
async def _move_series_candidates(
    candidates: Sequence[ReclaimCandidate],
    *,
    destination_series_str: str,
    path_mappings: list[dict[str, Any]],
    rules_by_id: dict[int, ReclaimRule],
    series_arr_actions: dict[int, ArrDeleteAction],
    default_arr_delete_behavior: ArrDeleteFallback,
    add_arr_import_exclusions_on_delete: bool,
    approved_by: str,
) -> tuple[int, int]:
    moved = 0
    failed = 0
    move_sonarr_refresh: dict[int, set[int]] = {}
    finalized_sonarr_refs: set[tuple[int, int]] = set()
    #### series / season candidates ####
    series_candidates = [c for c in candidates if c.media_type == MediaType.SERIES]
    if series_candidates:
        series_ids = list({c.series_id for c in series_candidates if c.series_id})
        season_ids = [c.season_id for c in series_candidates if c.season_id]
        episode_ids = [c.episode_id for c in series_candidates if c.episode_id]

        async with async_db() as db:
            series_result = await db.execute(
                select(Series)
                .where(Series.id.in_(series_ids))
                .options(selectinload(Series.service_refs))
            )
            series_map: dict[int, Series] = {
                s.id: s for s in series_result.scalars().all()
            }

            seasons_map: dict[int, Season] = {}
            if season_ids:
                seasons_result = await db.execute(
                    select(Season).where(Season.id.in_(season_ids))
                )
                seasons_map = {s.id: s for s in seasons_result.scalars().all()}

            episodes_map: dict[int, Episode] = {}
            if episode_ids:
                episodes_result = await db.execute(
                    select(Episode).where(Episode.id.in_(episode_ids))
                )
                episodes_map = {e.id: e for e in episodes_result.scalars().all()}

            # load arr refs for Sonarr unmonitor routing
            arr_refs_result = await db.execute(
                select(
                    SeriesArrRef.series_id,
                    SeriesArrRef.service_config_id,
                    SeriesArrRef.arr_series_id,
                    SeriesArrRef.arr_series_path,
                ).where(SeriesArrRef.series_id.in_(series_ids))
            )
            # series_id -> list of (config_id, arr_series_id, arr_series_path)
            series_arr_refs: dict[int, list[tuple[Any, ...]]] = {}
            for s_id, config_id, arr_s_id, arr_s_path in arr_refs_result.all():
                series_arr_refs.setdefault(s_id, []).append(
                    (config_id, arr_s_id, arr_s_path)
                )

        for candidate in series_candidates:
            select_candidate(candidate.id)
            monitoring_attributes: dict[str, str] = {}
            new_season_move: (
                tuple[SonarrClient, SeriesArrRef, list[SeriesArrRef]] | None
            ) = None
            season_move_source_files: list[Path] = []
            season_kept_by_other_copy = False
            try:
                if candidate.episode_id is not None and candidate.series_id is not None:
                    async with async_db() as db:
                        file_peers = await _episode_file_peers(
                            db, [candidate.series_id]
                        )
                    if candidate.episode_id in file_peers:
                        await _mark_candidate_delete_failure(
                            candidate.id, SHARED_EPISODE_FILE_ERROR
                        )
                        failed += 1
                        continue
                series_obj = (
                    series_map.get(candidate.series_id) if candidate.series_id else None
                )
                if not series_obj:
                    LOG.warning(
                        f"move_specific_candidates: no series for candidate {candidate.id}"
                    )
                    record_outcome(candidate.id, "failed", stage="validation")
                    failed += 1
                    continue

                if not destination_series_str.strip():
                    LOG.warning(
                        f"move_specific_candidates: series destination not configured "
                        f"(candidate {candidate.id})"
                    )
                    record_outcome(candidate.id, "failed", stage="validation")
                    failed += 1
                    continue
                destination_root = Path(destination_series_str)

                # pick the primary service ref that has a path
                series_ref = next((r for r in series_obj.service_refs if r.path), None)
                if not series_ref or not series_ref.path:
                    LOG.warning(
                        f"move_specific_candidates: no path on service ref for "
                        f"'{series_obj.title}' (candidate {candidate.id})"
                    )
                    record_outcome(candidate.id, "failed", stage="validation")
                    failed += 1
                    continue

                local_series_path = resolve_path(
                    series_ref.path,
                    path_mappings,
                    service_type=series_ref.service.value,
                )
                if local_series_path is None:
                    LOG.warning(
                        f"move_specific_candidates: cannot resolve path for "
                        f"'{series_obj.title}' (candidate {candidate.id})"
                    )
                    record_outcome(candidate.id, "failed", stage="validation")
                    failed += 1
                    continue

                is_episode = candidate.episode_id is not None
                is_season = candidate.season_id is not None and not is_episode
                episode = (
                    episodes_map.get(candidate.episode_id)
                    if is_episode and candidate.episode_id
                    else None
                )
                season = (
                    seasons_map.get(candidate.season_id)
                    if (is_season or is_episode) and candidate.season_id
                    else None
                )
                season_folder: Path | None = None
                candidate_source_paths: set[Path] = set()

                local_episode_path = None
                if is_episode:
                    if episode is None or not episode.path:
                        LOG.warning(
                            f"move_specific_candidates: episode path missing "
                            f"(candidate {candidate.id})"
                        )
                        record_outcome(candidate.id, "failed", stage="validation")
                        failed += 1
                        continue
                    local_episode_path = resolve_path(
                        episode.path,
                        path_mappings,
                        service_type=series_ref.service.value,
                    )
                    if local_episode_path is None:
                        LOG.warning(
                            f"move_specific_candidates: cannot resolve episode path "
                            f"for '{series_obj.title}' (candidate {candidate.id})"
                        )
                        record_outcome(candidate.id, "failed", stage="validation")
                        failed += 1
                        continue
                    await playback_checkpoint(
                        path=str(local_episode_path), media_move=True
                    )
                    dest = move_media(
                        local_episode_path,
                        destination_root,
                        path_mappings,
                        service_type=series_ref.service.value,
                    )
                    playback_step_completed(
                        "Moved media from " + str(local_episode_path)
                    )
                    candidate_source_paths.add(local_episode_path.parent)

                elif is_season:
                    if season is None:
                        LOG.warning(
                            f"move_specific_candidates: season record missing "
                            f"(candidate {candidate.id})"
                        )
                        record_outcome(candidate.id, "failed", stage="validation")
                        failed += 1
                        continue
                    resolved_season_path = (
                        resolve_path(
                            season.path,
                            path_mappings,
                            service_type=series_ref.service.value,
                        )
                        if season.path
                        else None
                    )
                    season_folder = resolved_season_path or find_season_folder(
                        local_series_path, season.season_number
                    )
                    if season_folder is None:
                        LOG.warning(
                            f"move_specific_candidates: cannot find season folder "
                            f"S{season.season_number:02d} inside '{local_series_path}' "
                            f"(candidate {candidate.id})"
                        )
                        record_outcome(candidate.id, "failed", stage="validation")
                        failed += 1
                        continue

                    if (
                        _get_arr_action(
                            candidate, rules_by_id, default_arr_delete_behavior
                        )
                        in SEASON_FINALIZATION_ACTIONS
                    ):
                        try:
                            season_move_source_files = [
                                resolve_path(
                                    path,
                                    path_mappings,
                                    service_type=series_ref.service.value,
                                )
                                or season_folder / Path(path).name
                                for path in season.episode_paths or []
                            ]
                            if not any(
                                path.is_file() for path in season_move_source_files
                            ):
                                raise ValueError(
                                    "No season episode files found at the move source; monitoring left unchanged"
                                )
                            if season_folder != local_series_path:
                                await playback_checkpoint(
                                    path=str(season_folder), directory=True
                                )
                            new_season_move = await _prepare_new_season_move(
                                candidate,
                                rules_by_id,
                                season.season_number,
                                season_folder,
                                path_mappings,
                            )
                        except PlaybackDeferred:
                            raise
                        except Exception as exc:
                            await _mark_candidate_delete_failure(candidate.id, str(exc))
                            raise

                    # flat series: episodes live directly in the series root with
                    # no season sub folders (move only this season's files so
                    # other seasons are left intact)
                    if season_folder == local_series_path:
                        await playback_checkpoint(
                            path=str(local_series_path), directory=False
                        )
                        dest = move_season_files(
                            local_series_path,
                            destination_root,
                            episode_paths=season.episode_paths or [],
                            path_mappings=path_mappings,
                            service_type=series_ref.service.value,
                        )
                        playback_step_completed(
                            "Moved season files from " + str(local_series_path)
                        )
                        candidate_source_paths.add(local_series_path)
                    else:
                        await playback_checkpoint(
                            path=str(season_folder), directory=True
                        )
                        dest = move_directory(
                            season_folder,
                            destination_root,
                            path_mappings,
                            service_type=series_ref.service.value,
                            cleanup_empty_parent=True,
                        )
                        playback_step_completed(
                            "Moved folder from " + str(season_folder)
                        )
                        candidate_source_paths.update(
                            {season_folder, local_series_path}
                        )
                else:
                    await playback_checkpoint(
                        path=str(local_series_path), directory=True
                    )
                    dest = move_directory(
                        local_series_path,
                        destination_root,
                        path_mappings,
                        service_type=series_ref.service.value,
                    )
                    playback_step_completed(
                        "Moved folder from " + str(local_series_path)
                    )
                    candidate_source_paths.add(local_series_path)

                if new_season_move is not None and any(
                    path.exists() for path in season_move_source_files
                ):
                    await _mark_candidate_delete_failure(
                        candidate.id,
                        "Season move was incomplete; some episode files remain at the source. New-season monitoring was not enabled",
                    )
                    failed += 1
                    continue

                _cleanup_moved_source_directories(
                    candidate_source_paths,
                    context="move local cleanup",
                )
                whole_series_source_cleared = not local_series_path.exists()

                # Whole-series moves honor Delete versus Unmonitor. Partial TV
                # scopes remain in Sonarr and only adjust their monitoring/file state.
                sonarr_clients = service_manager.sonarr_clients()
                if not sonarr_clients and service_manager.sonarr:
                    sonarr_clients = {0: service_manager.sonarr}
                if sonarr_clients and candidate.series_id:
                    try:
                        refs = series_arr_refs.get(candidate.series_id, [])
                        allowed_config_ids = _candidate_arr_config_ids(
                            candidate, rules_by_id, "sonarr"
                        )
                        for config_id, arr_s_id, _arr_s_path in refs:
                            if new_season_move is not None:
                                # Prepared before moving; finalize only that physical copy below.
                                continue
                            if config_id not in sonarr_clients or arr_s_id is None:
                                continue
                            if (
                                allowed_config_ids is not None
                                and config_id not in allowed_config_ids
                            ):
                                continue
                            if is_episode:
                                move_sonarr_refresh.setdefault(config_id, set()).add(
                                    arr_s_id
                                )
                                continue
                            if is_season and season:
                                await sonarr_clients[
                                    config_id
                                ].update_season_monitoring(
                                    arr_s_id, season.season_number, False
                                )
                                LOG.info(
                                    f"move: unmonitored '{series_obj.title}' "
                                    f"S{season.season_number:02d} in Sonarr "
                                    f"(config_id={config_id}, arr_id={arr_s_id})"
                                )
                                move_sonarr_refresh.setdefault(config_id, set()).add(
                                    arr_s_id
                                )
                            else:
                                pair = (config_id, arr_s_id)
                                if pair in finalized_sonarr_refs:
                                    continue
                                finalized_sonarr_refs.add(pair)
                                arr_action = series_arr_actions.get(
                                    candidate.series_id, "unmonitor"
                                )
                                if (
                                    arr_action in {"delete", "remove_if_empty"}
                                    and whole_series_source_cleared
                                ):
                                    await sonarr_clients[config_id].delete_series(
                                        arr_s_id,
                                        delete_files=False,
                                        add_import_exclusion=(
                                            add_arr_import_exclusions_on_delete
                                        ),
                                    )
                                    LOG.info(
                                        f"move: removed '{series_obj.title}' from "
                                        "Sonarr without deleting moved files "
                                        f"(config_id={config_id}, arr_id={arr_s_id})"
                                    )
                                else:
                                    if arr_action not in UNMONITOR_LIKE_ARR_ACTIONS:
                                        LOG.info(
                                            f"move: retained '{series_obj.title}' in "
                                            "Sonarr because its source folder still "
                                            "contains other content; falling back to "
                                            "unmonitor"
                                        )
                                    await sonarr_clients[config_id].unmonitor_series(
                                        [arr_s_id]
                                    )
                                    LOG.info(
                                        f"move: unmonitored '{series_obj.title}' in "
                                        f"Sonarr (config_id={config_id}, "
                                        f"arr_id={arr_s_id})"
                                    )
                                    move_sonarr_refresh.setdefault(
                                        config_id, set()
                                    ).add(arr_s_id)
                    except PlaybackDeferred:
                        raise
                    except Exception as arr_err:
                        LOG.warning(
                            f"move_specific_candidates: Sonarr finalization failed for "
                            f"'{series_obj.title}' after files were moved; no delete "
                            f"fallback will be attempted: {arr_err}"
                        )

                if new_season_move is not None and season is not None:
                    prepared_client, prepared_ref, all_refs = new_season_move
                    assert prepared_ref.arr_series_id is not None
                    monitoring_attributes = await _finalize_new_season_monitoring(
                        prepared_client,
                        prepared_ref.arr_series_id,
                        season.season_number,
                        prepared_ref.service_config_id,
                        action=_get_arr_action(
                            candidate, rules_by_id, default_arr_delete_behavior
                        ),
                    )
                    move_sonarr_refresh.setdefault(
                        prepared_ref.service_config_id, set()
                    ).add(prepared_ref.arr_series_id)
                    season_kept_by_other_copy = await _season_held_by_another_sonarr(
                        all_refs,
                        prepared_ref.service_config_id,
                        season.season_number,
                        preserve_unavailable=True,
                    )

                # Media-server paths, not the locally mapped ones: the servers
                # only recognise paths as they reported them.
                if is_episode and episode:
                    media_server_scan_path = episode.path
                elif is_season and season:
                    media_server_scan_path = season.path or series_ref.path
                else:
                    media_server_scan_path = series_ref.path

                # Remove from the media server after the local files have
                # already been moved. This is intentionally best-effort and
                # never falls back to the normal destructive delete path.
                try:
                    main_service = service_manager.main_media_server
                    main_service_type = service_manager.main_media_server_type
                    if main_service and series_ref:
                        if season_kept_by_other_copy:
                            if media_server_scan_path:
                                await main_service.scan_item_path(
                                    media_server_scan_path
                                )
                        elif is_episode and episode:
                            if main_service_type is Service.JELLYFIN:
                                episode_service_id = episode.jellyfin_episode_id
                            elif main_service_type is Service.EMBY:
                                episode_service_id = episode.emby_episode_id
                            else:
                                episode_service_id = episode.plex_rating_key
                            if episode_service_id:
                                await main_service.delete_item(episode_service_id)
                        elif is_season and season:
                            # delete the season item from the media server
                            if main_service_type is Service.JELLYFIN:
                                season_service_id = season.jellyfin_season_id
                            elif main_service_type is Service.EMBY:
                                season_service_id = season.emby_season_id
                            else:
                                season_service_id = season.plex_season_rating_key
                            if season_service_id:
                                await main_service.delete_item(season_service_id)
                        else:
                            await main_service.delete_item(series_ref.service_id)
                except PlaybackDeferred:
                    raise
                except Exception as svc_err:
                    LOG.warning(
                        f"move_specific_candidates: media-server metadata removal "
                        f"failed for '{series_obj.title}' after files were moved; "
                        f"no delete fallback will be attempted: {svc_err}"
                    )
                await _scan_secondary_media_servers(
                    [media_server_scan_path], context=f"move '{series_obj.title}'"
                )

                # update DB
                async with async_db() as db:
                    cand_result = await db.execute(
                        select(ReclaimCandidate).where(
                            ReclaimCandidate.id == candidate.id
                        )
                    )
                    cand = cand_result.scalar_one_or_none()
                    if cand:
                        await db.delete(cand)

                    if is_episode and episode:
                        series_db = (
                            await db.execute(
                                select(Series).where(Series.id == candidate.series_id)
                            )
                        ).scalar_one_or_none()
                        season_db = (
                            await db.execute(
                                select(Season).where(Season.id == candidate.season_id)
                            )
                        ).scalar_one_or_none()
                        if series_db and series_db.size and episode.size:
                            series_db.size = max(0, series_db.size - episode.size)
                        if season_db and season_db.size and episode.size:
                            season_db.size = max(0, season_db.size - episode.size)

                        episode_db = (
                            await db.execute(
                                select(Episode).where(
                                    Episode.id == candidate.episode_id
                                )
                            )
                        ).scalar_one_or_none()
                        if episode_db:
                            await db.execute(
                                delete(ReclaimCandidate).where(
                                    ReclaimCandidate.episode_id == episode_db.id
                                )
                            )
                            await db.execute(
                                delete(DeleteRequest).where(
                                    DeleteRequest.episode_id == episode_db.id
                                )
                            )
                            await db.execute(
                                update(ProtectionRequest)
                                .where(ProtectionRequest.episode_id == episode_db.id)
                                .values(episode_id=None)
                            )
                            await db.delete(episode_db)
                            await db.flush()
                            await _soft_remove_series_if_empty(db, candidate.series_id)

                        ep_label = (
                            f"S{season.season_number:02d}E{episode.episode_number:02d}"
                            if season
                            else f"E{episode.episode_number:02d}"
                        )
                        history_name = f"{series_obj.title} {ep_label}"
                        history_size = episode.size
                    elif is_season and season:
                        # reduce series size and remove season row
                        series_db = (
                            await db.execute(
                                select(Series).where(Series.id == candidate.series_id)
                            )
                        ).scalar_one_or_none()
                        if (
                            series_db
                            and series_db.size
                            and season.size
                            and not season_kept_by_other_copy
                        ):
                            series_db.size = max(0, series_db.size - season.size)

                        season_db = (
                            await db.execute(
                                select(Season).where(Season.id == candidate.season_id)
                            )
                        ).scalar_one_or_none()
                        if season_db and not season_kept_by_other_copy:
                            await db.execute(
                                delete(ReclaimCandidate).where(
                                    ReclaimCandidate.season_id == season_db.id
                                )
                            )
                            await db.execute(
                                delete(ProtectionRequest).where(
                                    ProtectionRequest.season_id == season_db.id,
                                    ProtectionRequest.status
                                    == ProtectionRequestStatus.PENDING,
                                )
                            )
                            await db.execute(
                                update(ProtectionRequest)
                                .where(
                                    ProtectionRequest.season_id == season_db.id,
                                    ProtectionRequest.status
                                    != ProtectionRequestStatus.PENDING,
                                )
                                .values(season_id=None, episode_id=None)
                            )
                            await db.execute(
                                delete(DeleteRequest).where(
                                    DeleteRequest.season_id == season_db.id,
                                    DeleteRequest.status
                                    == ProtectionRequestStatus.PENDING,
                                )
                            )
                            await db.execute(
                                update(DeleteRequest)
                                .where(
                                    DeleteRequest.season_id == season_db.id,
                                    DeleteRequest.status
                                    != ProtectionRequestStatus.PENDING,
                                )
                                .values(season_id=None, episode_id=None)
                            )
                            await db.execute(
                                delete(ProtectedMedia).where(
                                    ProtectedMedia.season_id == season_db.id
                                )
                            )
                            await db.delete(season_db)
                            await db.flush()
                            await _soft_remove_series_if_empty(db, candidate.series_id)

                        history_name = f"{series_obj.title} S{season.season_number:02d}"
                        history_size = season.size
                    else:
                        # mark entire series as removed
                        series_db = (
                            await db.execute(
                                select(Series).where(Series.id == candidate.series_id)
                            )
                        ).scalar_one_or_none()
                        if series_db:
                            series_db.removed_at = datetime.now(UTC)
                            series_db.added_at = None

                        history_name = series_obj.title
                        history_size = series_obj.size

                    db.add(
                        ReclaimHistory(
                            approved_by=approved_by,
                            media_type=MediaType.SERIES,
                            tmdb_id=series_obj.tmdb_id,
                            name=history_name,
                            path=episode.path
                            if is_episode and episode
                            else series_ref.path,
                            size=history_size,
                            attributes=_build_reclaim_history_attributes(
                                season=season if is_season else None,
                                sonarr_monitoring=monitoring_attributes,
                            ),
                            action="moved",
                            destination_path=str(dest),
                        )
                    )
                    await db.commit()

                moved += 1
                LOG.info(f"Moved '{series_obj.title}' to {dest}")
                event_local_path = (
                    local_episode_path
                    if is_episode and episode
                    else season_folder
                    if is_season and season
                    else local_series_path
                )
                await _dispatch_reclaim_event(
                    action="moved",
                    media_type=MediaType.SERIES,
                    title=series_obj.title,
                    tmdb_id=series_obj.tmdb_id,
                    candidate_id=candidate.id,
                    path=episode.path
                    if is_episode and episode
                    else season.path
                    if is_season and season
                    else series_ref.path,
                    local_path=str(event_local_path),
                    destination_path=str(dest),
                    service_type=series_ref.service,
                    season_id=season.id
                    if (is_season or is_episode) and season
                    else None,
                    season_number=season.season_number
                    if (is_season or is_episode) and season
                    else None,
                    episode_id=episode.id if is_episode and episode else None,
                    episode_number=episode.episode_number
                    if is_episode and episode
                    else None,
                )

            except PlaybackDeferred:
                raise
            except Exception as e:
                LOG.error(
                    f"move_specific_candidates: failed for series candidate "
                    f"{candidate.id}: {e}",
                    exc_info=True,
                )
                record_outcome(candidate.id, "failed", error=e)
                failed += 1

    await _best_effort_sonarr_refresh(
        move_sonarr_refresh,
        context="move cleanup",
    )
    LOG.info(f"Move complete: {moved} moved, {failed} failed")
    return moved, failed


async def _run_playback_guarded_candidates(
    candidate_ids: list[int],
    *,
    approved_by: str,
    moving: bool,
    playback_guard: PlaybackGuard | None = None,
) -> CandidateOperationResult:
    correlation = str(uuid4())
    token = current_operation_id.set(correlation)
    recorder = OperationRecorder(action="move" if moving else "delete")
    recorder_token = current_operation_recorder.set(recorder)
    candidate_token = current_candidates.set(())
    group_token = current_group.set(())
    snapshots = []
    try:
        try:
            async with async_db() as db:
                rows = (
                    await db.scalars(
                        select(ReclaimCandidate)
                        .where(ReclaimCandidate.id.in_(candidate_ids[:1000]))
                        .limit(1000)
                    )
                ).all()
                snapshots = [fields for row in rows if (fields := target_fields(row))]
        except Exception:
            LOG.warning("Support operation targets could not be captured")
        operation = "move" if moving else "delete"
        await record_operations(snapshots, correlation, operation + "_started")
        LOG.info("Support file operation started")
        try:
            result = await _run_playback_guarded_candidates_impl(
                candidate_ids,
                approved_by=approved_by,
                moving=moving,
                playback_guard=playback_guard,
            )
        except Exception as exc:
            await record_operations(snapshots, correlation, operation + "_failed", exc)
            raise
        # The operation returns aggregate counts, so do not claim per-item success.
        event = operation + (
            "_batch_partial"
            if result.failed or result.deferrals
            else "_batch_completed"
        )
        await record_operations(snapshots, correlation, event)
        for candidate_id, detail in result.deferrals.items():
            code = detail.get("code")
            record_outcome(
                candidate_id,
                "deferred",
                deferral_code=code,
                stage="validation"
                if code in ("resync_pending", "manual_deletion_scheduled")
                else "playback_guard",
            )
        LOG.info("Support file operation finished")
        return result
    finally:
        try:
            for snapshot in snapshots:
                if snapshot["candidate_id"] not in recorder.outcomes:
                    record_outcome(snapshot["candidate_id"], "unknown")
            await persist_operation_details(snapshots, correlation, recorder)
        finally:
            current_group.reset(group_token)
            current_candidates.reset(candidate_token)
            current_operation_recorder.reset(recorder_token)
            current_operation_id.reset(token)


async def _run_playback_guarded_candidates_impl(
    candidate_ids: list[int],
    *,
    approved_by: str,
    moving: bool,
    playback_guard: PlaybackGuard | None = None,
) -> CandidateOperationResult:
    """Prepare each media group, preserving multi-version routing within it."""
    result = CandidateOperationResult()
    if not candidate_ids:
        return result
    async with async_db() as db:
        guard = playback_guard or await PlaybackGuard.load(db)
        candidates = (
            await db.scalars(
                select(ReclaimCandidate).where(
                    ReclaimCandidate.id.in_(set(candidate_ids))
                )
            )
        ).all()
        pending_ids = set(
            (
                await db.scalars(
                    select(CandidateResyncIdentity.candidate_id).where(
                        CandidateResyncIdentity.candidate_id.in_(candidate_ids)
                    )
                )
            ).all()
        )
        for candidate_id in pending_ids:
            result.deferrals[candidate_id] = {
                "code": "resync_pending",
                "message": "Deferred: waiting for media resync",
                "checked_at": datetime.now(UTC).isoformat(),
                "server_config_ids": [],
                "completed_steps": [],
            }
        candidates = [c for c in candidates if c.id not in pending_ids]
        schedules = await active_schedules(db)
        allowed_candidates = []
        for candidate in candidates:
            if await blocking_schedule(db, candidate, schedules):
                result.deferrals[candidate.id] = {
                    "code": "manual_deletion_scheduled",
                    "message": "Deferred: this media has a manual deletion schedule; cancel it before another delete or move",
                    "checked_at": datetime.now(UTC).isoformat(),
                    "server_config_ids": [],
                    "completed_steps": [],
                }
            else:
                allowed_candidates.append(candidate)
        candidates = allowed_candidates
        rule_ids = {rid for c in candidates for rid in c.matched_rule_ids or []}
        rules = {
            r.id: r
            for r in (
                await db.scalars(
                    select(ReclaimRule).where(ReclaimRule.id.in_(rule_ids))
                )
            ).all()
        }
        settings_row = (await db.scalars(select(GeneralSettings).limit(1))).first()
        fallback = _coerce_arr_delete_fallback(
            settings_row.default_arr_delete_behavior if settings_row else None
        )
        targets = {c.id: await candidate_playback_target(db, c) for c in candidates}
    groups: dict[tuple[str, int | None, bool], list[ReclaimCandidate]] = {}
    for candidate in candidates:
        file_free = not moving and (
            _quality_profile_target(candidate.matched_rule_ids or [], rules) is not None
            or (
                not _matched_rule_ids_should_move_instead_of_delete(
                    candidate.matched_rule_ids or [], rules
                )
                and _get_arr_action(candidate, rules, fallback) == "unmonitor_only"
            )
        )
        groups.setdefault(
            (
                candidate.media_type.value,
                candidate.movie_id or candidate.series_id,
                file_free,
            ),
            [],
        ).append(candidate)
    run = _move_candidates_prepared if moving else _delete_candidates_prepared
    ordering = EpisodeOrderingSnapshot()
    for (_, _, file_free), group in groups.items():
        allowed: list[int] = []
        target = PlaybackTarget()
        for candidate in group:
            if candidate.series_id and _candidate_uses_episode_numbering(
                candidate, rules
            ):
                async with async_db() as db:
                    error = await ordering.check_series(
                        db,
                        candidate.series_id,
                        _candidate_arr_config_ids(candidate, rules, "sonarr"),
                    )
                if error:
                    await _mark_candidate_delete_failure(candidate.id, error)
                    result.failed += 1
                    continue
            try:
                if not file_free:
                    guard.expand_local_target(
                        targets[candidate.id],
                        moving=moving
                        or _matched_rule_ids_should_move_instead_of_delete(
                            candidate.matched_rule_ids or [], rules
                        ),
                    )
                    await guard.check(targets[candidate.id])
                allowed.append(candidate.id)
                target.extend(targets[candidate.id])
            except PlaybackDeferred as exc:
                result.deferrals[candidate.id] = exc.detail.as_dict()
        if not allowed:
            continue
        async with async_db() as db:
            await db.execute(
                update(ReclaimCandidate)
                .where(ReclaimCandidate.id.in_(allowed))
                .values(playback_deferral=None)
            )
            await db.commit()
        token = current_playback_operation.set(
            None if file_free else PlaybackOperation(guard, target)
        )
        support_group_token = current_group.set(tuple(allowed[:1000]))
        support_candidate_token = current_candidates.set(tuple(allowed[:1000]))
        try:
            succeeded, failed = await run(allowed, approved_by=approved_by)
            result.succeeded += succeeded
            result.failed += failed
        except PlaybackDeferred as exc:
            # A later checkpoint may follow completed work; only retain remaining candidates.
            async with async_db() as db:
                remaining = set(
                    (
                        await db.scalars(
                            select(ReclaimCandidate.id).where(
                                ReclaimCandidate.id.in_(allowed)
                            )
                        )
                    ).all()
                )
            result.succeeded += len(set(allowed) - remaining)
            result.deferrals.update({cid: exc.detail.as_dict() for cid in remaining})
        finally:
            current_candidates.reset(support_candidate_token)
            current_group.reset(support_group_token)
            current_playback_operation.reset(token)
    if result.deferrals:
        async with async_db() as db:
            for cid, detail in result.deferrals.items():
                await db.execute(
                    update(ReclaimCandidate)
                    .where(ReclaimCandidate.id == cid)
                    .values(playback_deferral=detail)
                )
            await db.commit()
    return result


async def delete_specific_candidates(
    candidate_ids: list[int],
    approved_by: str = "system",
    *,
    playback_guard: PlaybackGuard | None = None,
) -> CandidateOperationResult:
    async with batch_cleanup_removal_notifications():
        return await _run_playback_guarded_candidates(
            candidate_ids,
            approved_by=approved_by,
            moving=False,
            playback_guard=playback_guard,
        )


async def move_specific_candidates(
    candidate_ids: list[int],
    approved_by: str = "system",
    *,
    playback_guard: PlaybackGuard | None = None,
) -> CandidateOperationResult:
    return await _run_playback_guarded_candidates(
        candidate_ids,
        approved_by=approved_by,
        moving=True,
        playback_guard=playback_guard,
    )
