from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.api.candidate_filters import candidate_matches_rule_clause
from backend.api.candidate_views import normalize_reason_parts, reason_tokens
from backend.core.auth import (
    get_current_user,
    has_permission,
    require_page_access,
    require_permission,
)
from backend.core.auto_delete import resolve_auto_delete_policy
from backend.core.logger import LOG
from backend.core.rule_actions import candidate_arr_config_ids
from backend.core.rule_engine import RULE_OUTCOME_CANDIDATE, normalize_rule_outcome
from backend.core.utils.csv_export import csv_datetime, csv_gigabytes, csv_response
from backend.core.utils.datetime_utils import ensure_utc, to_utc_isoformat
from backend.core.utils.misc import normalize_genre_names
from backend.core.utils.resolution import guesstimate_resolution
from backend.database import get_db
from backend.database.models import (
    DeleteRequest,
    Episode,
    GeneralSettings,
    Movie,
    MovieVersion,
    ProtectedMedia,
    ProtectionRequest,
    ReclaimCandidate,
    ReclaimHistory,
    ReclaimRule,
    Season,
    Series,
    SeriesServiceRef,
    User,
)
from backend.enums import (
    CandidateFileOpOperation,
    MediaType,
    PageAccess,
    Permission,
    ProtectionRequestStatus,
    Task,
    UserRole,
)
from backend.jobs.candidate_file_ops import queue_candidate_file_op_job
from backend.models.jobs import CandidateFileOpJobItem
from backend.models.media import (
    CandidateDisplayGroup,
    CandidateEntry,
    CandidateLibraryRef,
    CandidateOperationQueuedResponse,
    CandidatePlaybackWatcher,
    CandidatePlaybackWatchers,
    CandidateRuleFilterOption,
    CandidatesPresenceResponse,
    DeleteCandidatesRequest,
    EpisodeWithStatus,
    MediaStatusInfo,
    MoveCandidatesRequest,
    MovieVersionResponse,
    MovieWithStatus,
    PaginatedCandidatesResponse,
    PaginatedMediaResponse,
    PaginatedReclaimHistoryResponse,
    ReAddOptions,
    ReAddRequest,
    ReAddResponse,
    ReclaimHistoryAttributes,
    ReclaimHistoryEntry,
    SeasonWithStatus,
    SeriesServiceRefResponse,
    SeriesWithStatus,
)
from backend.services.arr_readd import ReAddError, get_readd_options, readd_title
from backend.services.media_origins import (
    load_library_origins,
    load_media_origin_lookup,
)
from backend.services.playback_history import (
    PlaybackTargetKey,
    PlaybackWatchers,
    load_playback_watchers,
)

router = APIRouter(prefix="/api/media", tags=["media"])


def extract_genre_names(genres: Any) -> list[str] | None:
    """
    Extract genre names from TMDB genre objects.

    Comes in format [{'id': 16, 'name': 'Animation'}, ...] but we only want the names.
    """
    return normalize_genre_names(genres)


def _whole_series_scope_clause(model: Any) -> Any:
    """Clause to filter for entries that apply to a whole series (not season or episode specific)."""
    return and_(model.season_id.is_(None), model.episode_id.is_(None))


def _season_only_scope_clause(model: Any) -> Any:
    """Clause to filter for entries that apply to a season only (not whole series or episode specific)."""
    return and_(model.season_id.isnot(None), model.episode_id.is_(None))


def _episode_scope_clause(model: Any) -> Any:
    """Clause to filter for entries that apply to an episode (not whole series or season specific)."""
    return model.episode_id.isnot(None)


def _candidate_row_sort_key(
    row: Any,
) -> tuple[int, int, int, str]:
    """Keep whole-series rows first, then seasons, then episodes within each series."""
    if row.ReclaimCandidate.episode_id is not None:
        scope_rank = 2
    elif row.ReclaimCandidate.season_id is not None:
        scope_rank = 1
    else:
        scope_rank = 0
    return (
        scope_rank,
        row.season_number or 0,
        row.episode_number or 0,
        to_utc_isoformat(row.ReclaimCandidate.created_at) or "",
    )


def _candidate_effective_size_expr() -> Any:
    return func.coalesce(
        ReclaimCandidate.estimated_space_bytes,
        MovieVersion.size,
        Episode.size,
        Season.size,
        Movie.size,
        Series.size,
        0,
    )


def _candidate_delete_operation(
    matched_rule_ids: list[int] | None,
    rule_actions_by_id: dict[int, dict[str, Any] | None],
) -> Literal["delete", "move"]:
    for rule_id in matched_rule_ids or []:
        action = rule_actions_by_id.get(rule_id) or {}
        if action.get("move_instead_of_delete") is True:
            return "move"
    return "delete"


def _apply_candidate_filters(
    query: Any,
    media_type: MediaType | None,
    search: str | None,
    rule_id: int | None = None,
) -> Any:
    if media_type is not None:
        query = query.where(ReclaimCandidate.media_type == media_type)

    if search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                Movie.title.ilike(search_term),
                Series.title.ilike(search_term),
                ReclaimCandidate.reason.ilike(search_term),
            )
        )

    if rule_id is not None:
        query = query.where(candidate_matches_rule_clause(rule_id))

    return query


def _title_with_year(title: str, year: int | None) -> str:
    return f"{title} ({year})" if year is not None else title


def _quality_suffix(
    resolution: str | None,
    hdr: bool | None,
    dolby_vision: bool | None,
) -> str:
    parts: list[str] = []
    if resolution:
        parts.append(resolution)
    if hdr:
        parts.append("HDR")
    if dolby_vision:
        parts.append("DV")
    return f" - {' '.join(parts)}" if parts else ""


def _candidate_job_item_from_row(row: Any) -> CandidateFileOpJobItem | None:
    if row.media_type is MediaType.MOVIE:
        if not row.movie_title:
            return None
        resolution = (
            row.version_video_resolution if row.movie_version_id is not None else None
        )
        hdr = row.version_video_hdr if row.movie_version_id is not None else None
        dolby_vision = (
            row.version_video_dolby_vision if row.movie_version_id is not None else None
        )
        title = _title_with_year(row.movie_title, row.movie_year)
        movie_scope: Literal["movie", "version"] = (
            "version" if row.movie_version_id is not None else "movie"
        )
        return CandidateFileOpJobItem(
            candidate_id=row.candidate_id,
            media_type=MediaType.MOVIE,
            scope=movie_scope,
            title=row.movie_title,
            year=row.movie_year,
            tmdb_id=row.movie_tmdb_id,
            resolution=resolution,
            hdr=hdr,
            dolby_vision=dolby_vision,
            display_label=f"{title}{_quality_suffix(resolution, hdr, dolby_vision)}",
        )

    if not row.series_title:
        return None

    title = _title_with_year(row.series_title, row.series_year)
    resolution = guesstimate_resolution(
        row.season_max_video_width,
        row.season_max_video_height,
        None,
    )
    hdr = row.season_has_hdr
    dolby_vision = row.season_has_dolby_vision

    if row.episode_id is not None and row.episode_number is not None:
        episode_tag = (
            f"S{int(row.season_number or 0):02d}E{int(row.episode_number):02d}"
        )
        if row.episode_name:
            title = f"{title} - {episode_tag} - {row.episode_name}"
        else:
            title = f"{title} - {episode_tag}"
        scope: Literal["series", "season", "episode"] = "episode"
    elif row.season_id is not None and row.season_number is not None:
        title = f"{title} - Season {int(row.season_number)}"
        scope = "season"
    else:
        scope = "series"
        resolution = None
        hdr = None
        dolby_vision = None

    return CandidateFileOpJobItem(
        candidate_id=row.candidate_id,
        media_type=MediaType.SERIES,
        scope=scope,
        title=row.series_title,
        year=row.series_year,
        tmdb_id=row.series_tmdb_id,
        season_number=row.season_number,
        episode_number=row.episode_number,
        episode_name=row.episode_name,
        resolution=resolution,
        hdr=hdr,
        dolby_vision=dolby_vision,
        display_label=f"{title}{_quality_suffix(resolution, hdr, dolby_vision)}",
    )


async def _get_candidate_job_labels(
    db: AsyncSession,
    candidate_ids: list[int],
    *,
    limit: int = 5,
) -> tuple[list[str], list[CandidateFileOpJobItem], int]:
    if not candidate_ids:
        return [], [], 0

    result = await db.execute(
        select(
            ReclaimCandidate.id.label("candidate_id"),
            ReclaimCandidate.media_type.label("media_type"),
            ReclaimCandidate.movie_version_id.label("movie_version_id"),
            ReclaimCandidate.season_id.label("season_id"),
            ReclaimCandidate.episode_id.label("episode_id"),
            Movie.title.label("movie_title"),
            Movie.year.label("movie_year"),
            Movie.tmdb_id.label("movie_tmdb_id"),
            MovieVersion.video_resolution.label("version_video_resolution"),
            MovieVersion.video_hdr.label("version_video_hdr"),
            MovieVersion.video_dolby_vision.label("version_video_dolby_vision"),
            Series.title.label("series_title"),
            Series.year.label("series_year"),
            Series.tmdb_id.label("series_tmdb_id"),
            Season.season_number.label("season_number"),
            Season.has_hdr.label("season_has_hdr"),
            Season.has_dolby_vision.label("season_has_dolby_vision"),
            Season.max_video_width.label("season_max_video_width"),
            Season.max_video_height.label("season_max_video_height"),
            Episode.episode_number.label("episode_number"),
            Episode.name.label("episode_name"),
        )
        .outerjoin(Movie, ReclaimCandidate.movie_id == Movie.id)
        .outerjoin(MovieVersion, ReclaimCandidate.movie_version_id == MovieVersion.id)
        .outerjoin(Series, ReclaimCandidate.series_id == Series.id)
        .outerjoin(Season, ReclaimCandidate.season_id == Season.id)
        .outerjoin(Episode, ReclaimCandidate.episode_id == Episode.id)
        .where(ReclaimCandidate.id.in_(candidate_ids))
    )
    details = [
        detail
        for detail in (_candidate_job_item_from_row(row) for row in result.all())
        if detail is not None
    ]
    preview_details = details[:limit]
    labels = [detail.display_label for detail in preview_details]
    return labels, details, len(details)


# Never-watched sorts as the oldest possible view, so it leads "oldest first".
_NEVER_VIEWED = datetime.min.replace(tzinfo=UTC)

# Sort keys whose value can be missing; those groups always sort last.
_CANDIDATE_OPTIONAL_SORT_KEYS: dict[str, Callable[[CandidateDisplayGroup], Any]] = {
    "tmdb_rating": lambda group: group.sort_tmdb_rating,
    "imdb_rating": lambda group: group.sort_imdb_rating,
    "year": lambda group: group.sort_year,
    "added_at": lambda group: group.sort_added_at,
}


def _candidate_row_watch_fields(
    row: Any, *, whole_series: bool
) -> tuple[datetime | None, datetime, int]:
    """(added_at, last_viewed_at, view_count) for a candidate descriptor row.

    Mirrors the scope the candidate card shows, except a grouped series uses the
    series totals so its seasons and episodes are not compared piecemeal.
    """
    if row.media_type is MediaType.MOVIE:
        added_at = (
            row.version_added_at
            if row.movie_version_id is not None
            else row.movie_added_at
        )
        last_viewed_at, view_count = row.movie_last_viewed_at, row.movie_view_count
    elif whole_series or (row.season_id is None and row.episode_id is None):
        added_at = row.series_added_at
        last_viewed_at, view_count = row.series_last_viewed_at, row.series_view_count
    elif row.episode_id is not None:
        added_at = row.episode_arr_added_at
        last_viewed_at, view_count = (
            row.episode_last_viewed_at,
            row.episode_view_count,
        )
    else:
        added_at = row.season_added_at
        last_viewed_at, view_count = row.season_last_viewed_at, row.season_view_count
    return (
        ensure_utc(added_at) if added_at is not None else None,
        ensure_utc(last_viewed_at) if last_viewed_at is not None else _NEVER_VIEWED,
        view_count or 0,
    )


def _sort_groups_missing_last(
    groups: list[CandidateDisplayGroup],
    value: Callable[[CandidateDisplayGroup], Any],
    *,
    descending: bool,
) -> list[CandidateDisplayGroup]:
    present = [group for group in groups if value(group) is not None]
    missing = [group for group in groups if value(group) is None]
    present.sort(
        key=lambda group: (
            value(group),
            group.sort_title.lower(),
            group.media_id or group.candidate_ids[0],
        ),
        reverse=descending,
    )
    missing.sort(
        key=lambda group: (
            group.sort_title.lower(),
            group.media_id or group.candidate_ids[0],
        )
    )
    return present + missing


async def _get_candidate_page_groups(
    db: AsyncSession,
    *,
    media_type: MediaType | None,
    search: str | None,
    rule_id: int | None,
    sort_by: str,
    sort_order: str,
    page: int,
    per_page: int,
) -> tuple[int, list[CandidateDisplayGroup]]:
    descriptor_query = (
        select(
            ReclaimCandidate.id.label("candidate_id"),
            ReclaimCandidate.media_type.label("media_type"),
            ReclaimCandidate.movie_id.label("movie_id"),
            ReclaimCandidate.movie_version_id.label("movie_version_id"),
            ReclaimCandidate.series_id.label("series_id"),
            ReclaimCandidate.season_id.label("season_id"),
            ReclaimCandidate.episode_id.label("episode_id"),
            ReclaimCandidate.created_at.label("created_at"),
            ReclaimCandidate.matched_rule_ids.label("matched_rule_ids"),
            ReclaimCandidate.auto_delete_cancelled_at.label("auto_delete_cancelled_at"),
            ReclaimCandidate.auto_delete_timer_started_at.label(
                "auto_delete_timer_started_at"
            ),
            ReclaimCandidate.auto_delete_postponed_until.label(
                "auto_delete_postponed_until"
            ),
            _candidate_effective_size_expr().label("effective_size_bytes"),
            Movie.title.label("movie_title"),
            Series.title.label("series_title"),
            Movie.vote_average.label("movie_vote_average"),
            Series.vote_average.label("series_vote_average"),
            Movie.imdb_rating.label("movie_imdb_rating"),
            Series.imdb_rating.label("series_imdb_rating"),
            Movie.year.label("movie_year"),
            Series.year.label("series_year"),
            Movie.added_at.label("movie_added_at"),
            Movie.last_viewed_at.label("movie_last_viewed_at"),
            Movie.view_count.label("movie_view_count"),
            MovieVersion.added_at.label("version_added_at"),
            Series.added_at.label("series_added_at"),
            Series.last_viewed_at.label("series_last_viewed_at"),
            Series.view_count.label("series_view_count"),
            Season.added_at.label("season_added_at"),
            Season.last_viewed_at.label("season_last_viewed_at"),
            Season.view_count.label("season_view_count"),
            Episode.arr_added_at.label("episode_arr_added_at"),
            Episode.last_viewed_at.label("episode_last_viewed_at"),
            Episode.view_count.label("episode_view_count"),
        )
        .outerjoin(Movie, ReclaimCandidate.movie_id == Movie.id)
        .outerjoin(MovieVersion, ReclaimCandidate.movie_version_id == MovieVersion.id)
        .outerjoin(Series, ReclaimCandidate.series_id == Series.id)
        .outerjoin(Season, ReclaimCandidate.season_id == Season.id)
        .outerjoin(Episode, ReclaimCandidate.episode_id == Episode.id)
    )
    descriptor_query = _apply_candidate_filters(
        descriptor_query, media_type, search, rule_id
    )
    descriptor_rows = (await db.execute(descriptor_query)).all()

    deletion_movie_delay_days = 14
    deletion_series_delay_days = 7
    deletion_settings = None
    deletion_rule_actions: dict[int, dict[str, Any] | None] = {}
    if sort_by == "auto_delete_eligible_at":
        deletion_settings = (
            (await db.execute(select(GeneralSettings))).scalars().first()
        )
        if deletion_settings is not None:
            deletion_movie_delay_days = deletion_settings.auto_delete_movie_delay_days
            deletion_series_delay_days = deletion_settings.auto_delete_series_delay_days
        rule_ids = {
            rule_id
            for row in descriptor_rows
            for rule_id in (row.matched_rule_ids or [])
        }
        if rule_ids:
            deletion_rule_actions = {
                rule.id: rule.action
                for rule in (
                    await db.execute(
                        select(ReclaimRule).where(
                            ReclaimRule.id.in_(rule_ids), ReclaimRule.enabled.is_(True)
                        )
                    )
                )
                .scalars()
                .all()
            }

    series_with_nested_scope = {
        row.series_id
        for row in descriptor_rows
        if row.series_id is not None
        and (row.season_id is not None or row.episode_id is not None)
    }

    groups_by_key: dict[tuple[str, int], CandidateDisplayGroup] = {}
    for row in descriptor_rows:
        if (
            row.media_type is MediaType.MOVIE
            and row.movie_version_id is not None
            and row.movie_id is not None
        ):
            key = ("movie_versions", row.movie_id)
            media_id = row.movie_id
        elif (
            row.media_type is MediaType.SERIES
            and row.series_id is not None
            and row.series_id in series_with_nested_scope
        ):
            key = ("series_seasons", row.series_id)
            media_id = row.series_id
        else:
            key = ("flat", row.candidate_id)
            media_id = (
                row.movie_id if row.media_type is MediaType.MOVIE else row.series_id
            )

        title = (
            row.movie_title if row.media_type is MediaType.MOVIE else row.series_title
        )
        size_bytes = int(row.effective_size_bytes or 0)
        created_at = row.created_at or datetime.min
        deletion_policy = resolve_auto_delete_policy(
            media_type=row.media_type,
            matched_rule_ids=row.matched_rule_ids or [],
            created_at=created_at,
            timer_started_at=row.auto_delete_timer_started_at,
            postponed_until=row.auto_delete_postponed_until,
            cancelled_at=row.auto_delete_cancelled_at,
            rule_actions_by_id=deletion_rule_actions,
            movie_delay_days=deletion_movie_delay_days,
            series_delay_days=deletion_series_delay_days,
            storage_pressure_settings=deletion_settings,
        )
        deletion_at = (
            deletion_policy.eligible_at
            if deletion_policy.is_enabled
            else datetime.max.replace(tzinfo=UTC)
        )
        is_movie = row.media_type is MediaType.MOVIE
        added_at, last_viewed_at, view_count = _candidate_row_watch_fields(
            row, whole_series=key[0] == "series_seasons"
        )
        group = groups_by_key.get(key)
        if group is None:
            groups_by_key[key] = CandidateDisplayGroup(
                group_kind=key[0],
                media_id=media_id,
                sort_title=title or "",
                sort_created_at=created_at,
                sort_deletion_at=deletion_at,
                sort_deletion_active=deletion_policy.is_enabled,
                sort_size=size_bytes,
                candidate_ids=[row.candidate_id],
                # TMDB reports 0 for titles nobody has voted on yet.
                sort_tmdb_rating=(
                    row.movie_vote_average if is_movie else row.series_vote_average
                )
                or None,
                sort_imdb_rating=(
                    row.movie_imdb_rating if is_movie else row.series_imdb_rating
                ),
                sort_year=row.movie_year if is_movie else row.series_year,
                sort_added_at=added_at,
                sort_last_viewed_at=last_viewed_at,
                sort_view_count=view_count,
            )
            continue

        group.candidate_ids.append(row.candidate_id)
        group.sort_created_at = max(group.sort_created_at, created_at)
        group.sort_deletion_at = min(group.sort_deletion_at, deletion_at)
        group.sort_deletion_active = (
            group.sort_deletion_active or deletion_policy.is_enabled
        )
        group.sort_size += size_bytes
        if added_at is not None:
            group.sort_added_at = min(group.sort_added_at or added_at, added_at)
        group.sort_last_viewed_at = max(group.sort_last_viewed_at, last_viewed_at)
        group.sort_view_count = max(group.sort_view_count, view_count)

    groups = list(groups_by_key.values())
    if sort_by == "auto_delete_eligible_at":
        active_groups = [group for group in groups if group.sort_deletion_active]
        inactive_groups = [group for group in groups if not group.sort_deletion_active]
        active_groups.sort(
            key=lambda group: (
                group.sort_deletion_at,
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )
        inactive_groups.sort(
            key=lambda group: (
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            )
        )
        groups = active_groups + inactive_groups
    elif sort_by == "media_title":
        groups.sort(
            key=lambda group: (
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )
    elif sort_by == "estimated_space_bytes":
        groups.sort(
            key=lambda group: (
                group.sort_size,
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )
    elif sort_by == "last_viewed_at":
        groups.sort(
            key=lambda group: (
                group.sort_last_viewed_at,
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )
    elif sort_by == "view_count":
        groups.sort(
            key=lambda group: (
                group.sort_view_count,
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )
    elif sort_by in _CANDIDATE_OPTIONAL_SORT_KEYS:
        groups = _sort_groups_missing_last(
            groups,
            _CANDIDATE_OPTIONAL_SORT_KEYS[sort_by],
            descending=sort_order == "desc",
        )
    else:
        groups.sort(
            key=lambda group: (
                group.sort_created_at,
                group.sort_title.lower(),
                group.media_id or group.candidate_ids[0],
            ),
            reverse=sort_order == "desc",
        )

    total = len(groups)
    offset = (page - 1) * per_page
    return total, groups[offset : offset + per_page]


@router.get("/movies", response_model=PaginatedMediaResponse)
async def get_movies(
    _user: Annotated[User, Depends(require_page_access(PageAccess.MOVIES))],
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    sort_by: str = Query(
        "title", pattern="^(title|added_at|arr_added_at|size|vote_average|year)$"
    ),
    sort_order: str = Query("asc", pattern="^(asc|desc)$"),
    search: str | None = Query(None, max_length=200),
    candidates_only: bool = Query(False),
) -> PaginatedMediaResponse:
    """
    Get all movies with status information.

    Includes whether each movie is:
    - A deletion candidate
    - Protected
    - Has pending exception request
    """
    # build base query
    query = (
        select(Movie)
        .where(Movie.removed_at.is_(None))
        .options(selectinload(Movie.versions))
    )
    count_query = (
        select(func.count()).select_from(Movie).where(Movie.removed_at.is_(None))
    )

    # apply search filter
    if search:
        search_term = f"%{search}%"
        query = query.where(Movie.title.ilike(search_term))
        count_query = count_query.where(Movie.title.ilike(search_term))

    # apply candidates filter
    # Note: use distinct() to guard against row multiplication if a movie ever ends up
    # with more than one ReclaimCandidate row (this should really not ever happen)
    if candidates_only:
        query = query.join(
            ReclaimCandidate, ReclaimCandidate.movie_id == Movie.id
        ).distinct()
        count_query = count_query.join(
            ReclaimCandidate, ReclaimCandidate.movie_id == Movie.id
        ).distinct()

    # apply sorting
    order_column = getattr(Movie, sort_by)
    if sort_order == "desc":
        query = query.order_by(order_column.desc())
    else:
        query = query.order_by(order_column.asc())

    # get total count
    total = (await db.execute(count_query)).scalar_one()

    # apply pagination
    offset = (page - 1) * per_page
    query = query.offset(offset).limit(per_page)

    # execute query
    result = await db.execute(query)
    movies = result.scalars().all()

    # fetch status information for all movies
    movie_ids = [m.id for m in movies]
    origin_lookup = await load_media_origin_lookup(db, movie_ids=movie_ids)
    library_origins = await load_library_origins(db)

    # get candidates
    candidates_result = await db.execute(
        select(ReclaimCandidate).where(ReclaimCandidate.movie_id.in_(movie_ids))
    )
    candidates = {c.movie_id: c for c in candidates_result.scalars().all()}

    # get protected entries
    now = datetime.now(UTC)
    protected_result = await db.execute(
        select(ProtectedMedia).where(
            ProtectedMedia.movie_id.in_(movie_ids),
            or_(
                ProtectedMedia.permanent.is_(True),
                ProtectedMedia.expires_at.is_(None),
                ProtectedMedia.expires_at > now,
            ),
        )
    )
    protected = {b.movie_id: b for b in protected_result.scalars().all()}

    # get exception requests
    requests_result = await db.execute(
        select(ProtectionRequest).where(
            ProtectionRequest.movie_id.in_(movie_ids),
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    requests = {r.movie_id: r for r in requests_result.scalars().all()}

    delete_requests_result = await db.execute(
        select(DeleteRequest).where(
            DeleteRequest.movie_id.in_(movie_ids),
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    delete_requests = {r.movie_id: r for r in delete_requests_result.scalars().all()}

    # build response with status
    items: list[MovieWithStatus | SeriesWithStatus] = []
    for movie in movies:
        candidate = candidates.get(movie.id)
        protection_entry = protected.get(movie.id)
        request = requests.get(movie.id)
        delete_request = delete_requests.get(movie.id)

        status = MediaStatusInfo(
            is_candidate=candidate is not None,
            candidate_id=candidate.id if candidate else None,
            candidate_reason=candidate.reason if candidate else None,
            candidate_space_bytes=candidate.estimated_space_bytes
            if candidate
            else None,
            is_protected=protection_entry is not None,
            protected_reason=protection_entry.reason if protection_entry else None,
            protected_permanent=protection_entry.permanent
            if protection_entry
            else True,
            has_pending_request=request is not None,
            request_id=request.id if request else None,
            request_status=request.status if request else None,
            request_reason=request.reason if request else None,
            has_pending_delete_request=delete_request is not None,
            delete_request_id=delete_request.id if delete_request else None,
            delete_request_status=delete_request.status if delete_request else None,
            delete_request_reason=delete_request.reason if delete_request else None,
        )

        movie_dict: dict[str, Any] = {
            "id": movie.id,
            "title": movie.title,
            "year": movie.year,
            "tmdb_id": movie.tmdb_id,
            "size": movie.size,
            "versions": [
                MovieVersionResponse(
                    id=v.id,
                    service=v.service.value,
                    service_item_id=v.service_item_id,
                    service_media_id=v.service_media_id,
                    library_id=v.library_id,
                    library_name=v.library_name,
                    service_config_id=library_origins.config_id_for(v.library_id),
                    service_name=library_origins.name_for(v.library_id),
                    path=v.path,
                    size=v.size,
                    added_at=to_utc_isoformat(v.added_at),
                    arr_added_at=to_utc_isoformat(v.arr_added_at),
                    file_name=v.file_name,
                    container=v.container,
                    duration=v.duration,
                    video_track_count=v.video_track_count,
                    video_codec=v.video_codec,
                    video_codec_family=v.video_codec_family,
                    video_hdr=v.video_hdr,
                    video_dolby_vision=v.video_dolby_vision,
                    video_dolby_vision_profile=v.video_dolby_vision_profile,
                    video_bitrate=v.video_bitrate,
                    video_bit_depth=v.video_bit_depth,
                    video_width=v.video_width,
                    video_height=v.video_height,
                    video_resolution=v.video_resolution,
                    video_color_primaries=v.video_color_primaries,
                    video_color_space=v.video_color_space,
                    video_color_transfer=v.video_color_transfer,
                    video_fps=v.video_fps,
                    audio_count=v.audio_count,
                    audio_languages=v.audio_languages,
                    audio_codec=v.audio_codec,
                    audio_codec_family=v.audio_codec_family,
                    audio_title=v.audio_title,
                    audio_language=v.audio_language,
                    audio_channels=v.audio_channels,
                    audio_channel_layout=v.audio_channel_layout,
                    audio_bitrate=v.audio_bitrate,
                    audio_sample_rate=v.audio_sample_rate,
                    subtitle_count=v.subtitle_count,
                    subtitle_has_forced=v.subtitle_has_forced,
                    subtitle_languages=v.subtitle_languages,
                    has_chapters=v.has_chapters,
                )
                for v in movie.versions
            ],
            "arr_refs": origin_lookup.arr_refs(MediaType.MOVIE, movie.id),
            "arr_tags": origin_lookup.arr_tags(MediaType.MOVIE, movie.id),
            "seerr_links": origin_lookup.seerr_links(MediaType.MOVIE, movie.tmdb_id),
            "seerr_requesters": origin_lookup.seerr_requesters(
                MediaType.MOVIE, movie.tmdb_id
            ),
            "imdb_id": movie.imdb_id,
            "imdb_rating": movie.imdb_rating,
            "imdb_vote_count": movie.imdb_vote_count,
            "imdb_ratings_refreshed_at": to_utc_isoformat(
                movie.imdb_ratings_refreshed_at
            ),
            "anilist_id": movie.anilist_id,
            "anilist_score": movie.anilist_score,
            "anilist_popularity": movie.anilist_popularity,
            "anilist_favourites": movie.anilist_favourites,
            "anilist_refreshed_at": to_utc_isoformat(movie.anilist_refreshed_at),
            "rottentomatoes_tomato_meter": movie.rottentomatoes_tomato_meter,
            "rottentomatoes_tomato_vote_count": (
                movie.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes_popcorn_meter": movie.rottentomatoes_popcorn_meter,
            "rottentomatoes_popcorn_vote_count": (
                movie.rottentomatoes_popcorn_vote_count
            ),
            "metacritic_metascore": movie.metacritic_metascore,
            "metacritic_vote_count": movie.metacritic_vote_count,
            "metacritic_user_score": movie.metacritic_user_score,
            "metacritic_user_vote_count": movie.metacritic_user_vote_count,
            "trakt_rating": movie.trakt_rating,
            "trakt_vote_count": movie.trakt_vote_count,
            "letterboxd_score": movie.letterboxd_score,
            "letterboxd_vote_count": movie.letterboxd_vote_count,
            "external_ratings_source": movie.external_ratings_source,
            "external_ratings_refreshed_at": to_utc_isoformat(
                movie.external_ratings_refreshed_at
            ),
            "tmdb_title": movie.tmdb_title,
            "original_title": movie.original_title,
            "tmdb_release_date": to_utc_isoformat(movie.tmdb_release_date),
            "tmdb_collection_id": movie.tmdb_collection_id,
            "tmdb_collection_name": movie.tmdb_collection_name,
            "tmdb_in_collection": (
                movie.tmdb_collection_id is not None
                if movie.tmdb_collection_checked
                else None
            ),
            "original_language": movie.original_language,
            "poster_url": movie.poster_url,
            "backdrop_url": movie.backdrop_url,
            "overview": movie.overview,
            "genres": extract_genre_names(movie.genres),
            "popularity": movie.popularity,
            "vote_average": movie.vote_average,
            "vote_count": movie.vote_count,
            "runtime": movie.runtime,
            "tagline": movie.tagline,
            "last_viewed_at": to_utc_isoformat(movie.last_viewed_at),
            "view_count": movie.view_count,
            "status": status,
            "added_at": to_utc_isoformat(movie.added_at),
            "arr_added_at": to_utc_isoformat(movie.arr_added_at),
        }
        items.append(MovieWithStatus(**movie_dict))

    total_pages = (total + per_page - 1) // per_page

    return PaginatedMediaResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get("/series", response_model=PaginatedMediaResponse)
async def get_series(
    _user: Annotated[User, Depends(require_page_access(PageAccess.SERIES))],
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    sort_by: str = Query(
        "title", pattern="^(title|added_at|arr_added_at|size|vote_average|year)$"
    ),
    sort_order: str = Query("asc", pattern="^(asc|desc)$"),
    search: str | None = Query(None, max_length=200),
    candidates_only: bool = Query(False),
) -> PaginatedMediaResponse:
    """
    Get all series with status information.

    Includes whether each series is:
    - A deletion candidate
    - Protected
    - Has pending exception request
    """
    # build base query
    query = (
        select(Series)
        .where(Series.removed_at.is_(None))
        .options(selectinload(Series.service_refs))
    )
    count_query = (
        select(func.count()).select_from(Series).where(Series.removed_at.is_(None))
    )

    # apply search filter
    if search:
        search_term = f"%{search}%"
        query = query.where(Series.title.ilike(search_term))
        count_query = count_query.where(Series.title.ilike(search_term))

    # apply candidates filter
    # Note: we're using distinct() to avoid row multiplication when a series has multiple
    # season level candidates (each shares the same series_id)
    if candidates_only:
        query = query.join(
            ReclaimCandidate, ReclaimCandidate.series_id == Series.id
        ).distinct()
        count_query = count_query.join(
            ReclaimCandidate, ReclaimCandidate.series_id == Series.id
        ).distinct()

    # apply sorting
    order_column = getattr(Series, sort_by)
    if sort_order == "desc":
        query = query.order_by(order_column.desc())
    else:
        query = query.order_by(order_column.asc())

    # get total count
    total = (await db.execute(count_query)).scalar_one()

    # apply pagination
    offset = (page - 1) * per_page
    query = query.offset(offset).limit(per_page)

    # execute query
    result = await db.execute(query)
    series_list = result.scalars().all()

    # fetch status information for all series
    series_ids = [s.id for s in series_list]
    origin_lookup = await load_media_origin_lookup(db, series_ids=series_ids)
    library_origins = await load_library_origins(db)

    # count library seasons per series (one GROUP BY query for the whole page)
    season_counts_result = await db.execute(
        select(Season.series_id, func.count(Season.id))
        .where(Season.series_id.in_(series_ids))
        .group_by(Season.series_id)
    )
    season_counts: dict[int, int] = {
        int(k): int(v) for k, v in season_counts_result.all()
    }
    episode_counts_result = await db.execute(
        select(Season.series_id, func.coalesce(func.sum(Season.episode_count), 0))
        .where(Season.series_id.in_(series_ids))
        .group_by(Season.series_id)
    )
    episode_counts: dict[int, int] = {
        int(k): int(v) for k, v in episode_counts_result.all()
    }

    # get series level candidates (no season)
    candidates_result = await db.execute(
        select(ReclaimCandidate).where(
            ReclaimCandidate.series_id.in_(series_ids),
            ReclaimCandidate.season_id.is_(None),
        )
    )
    candidates = {c.series_id: c for c in candidates_result.scalars().all()}

    # collect series_ids that have at least one season level candidate
    season_cands_result = await db.execute(
        select(ReclaimCandidate.series_id).where(
            ReclaimCandidate.series_id.in_(series_ids),
            _season_only_scope_clause(ReclaimCandidate),
        )
    )
    series_with_season_cands: set[int] = {
        row[0] for row in season_cands_result.all() if row[0] is not None
    }

    # get protected entries
    now = datetime.now(UTC)
    protected_result = await db.execute(
        select(ProtectedMedia).where(
            ProtectedMedia.series_id.in_(series_ids),
            _whole_series_scope_clause(ProtectedMedia),
            or_(
                ProtectedMedia.permanent.is_(True),
                ProtectedMedia.expires_at.is_(None),
                ProtectedMedia.expires_at > now,
            ),
        )
    )
    protected = {b.series_id: b for b in protected_result.scalars().all()}

    # get exception requests
    requests_result = await db.execute(
        select(ProtectionRequest).where(
            ProtectionRequest.series_id.in_(series_ids),
            _whole_series_scope_clause(ProtectionRequest),
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    requests = {r.series_id: r for r in requests_result.scalars().all()}

    delete_requests_result = await db.execute(
        select(DeleteRequest).where(
            DeleteRequest.series_id.in_(series_ids),
            _whole_series_scope_clause(DeleteRequest),
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    delete_requests = {r.series_id: r for r in delete_requests_result.scalars().all()}

    # build response with status
    items: list[MovieWithStatus | SeriesWithStatus] = []
    for series in series_list:
        candidate = candidates.get(series.id)
        protection_entry = protected.get(series.id)
        request = requests.get(series.id)
        delete_request = delete_requests.get(series.id)

        status = MediaStatusInfo(
            is_candidate=candidate is not None,
            candidate_id=candidate.id if candidate else None,
            candidate_reason=candidate.reason if candidate else None,
            candidate_space_bytes=candidate.estimated_space_bytes
            if candidate
            else None,
            is_protected=protection_entry is not None,
            protected_reason=protection_entry.reason if protection_entry else None,
            protected_permanent=protection_entry.permanent
            if protection_entry
            else True,
            has_pending_request=request is not None,
            request_id=request.id if request else None,
            request_status=request.status if request else None,
            request_reason=request.reason if request else None,
            has_pending_delete_request=delete_request is not None,
            delete_request_id=delete_request.id if delete_request else None,
            delete_request_status=delete_request.status if delete_request else None,
            delete_request_reason=delete_request.reason if delete_request else None,
        )

        series_dict: dict[str, Any] = {
            "id": series.id,
            "title": series.title,
            "year": series.year,
            "tmdb_id": series.tmdb_id,
            "size": series.size,
            "service_refs": [
                SeriesServiceRefResponse(
                    service=ref.service.value,
                    service_id=ref.service_id,
                    library_id=ref.library_id,
                    library_name=ref.library_name,
                    service_config_id=library_origins.config_id_for(ref.library_id),
                    service_name=library_origins.name_for(ref.library_id),
                    path=ref.path,
                )
                for ref in series.service_refs
            ],
            "arr_refs": origin_lookup.arr_refs(MediaType.SERIES, series.id),
            "arr_tags": origin_lookup.arr_tags(MediaType.SERIES, series.id),
            "seerr_links": origin_lookup.seerr_links(MediaType.SERIES, series.tmdb_id),
            "seerr_requesters": origin_lookup.seerr_requesters(
                MediaType.SERIES, series.tmdb_id
            ),
            "imdb_id": series.imdb_id,
            "imdb_rating": series.imdb_rating,
            "imdb_vote_count": series.imdb_vote_count,
            "imdb_ratings_refreshed_at": to_utc_isoformat(
                series.imdb_ratings_refreshed_at
            ),
            "anilist_id": series.anilist_id,
            "anilist_score": series.anilist_score,
            "anilist_popularity": series.anilist_popularity,
            "anilist_favourites": series.anilist_favourites,
            "anilist_refreshed_at": to_utc_isoformat(series.anilist_refreshed_at),
            "rottentomatoes_tomato_meter": series.rottentomatoes_tomato_meter,
            "rottentomatoes_tomato_vote_count": (
                series.rottentomatoes_tomato_vote_count
            ),
            "rottentomatoes_popcorn_meter": series.rottentomatoes_popcorn_meter,
            "rottentomatoes_popcorn_vote_count": (
                series.rottentomatoes_popcorn_vote_count
            ),
            "metacritic_metascore": series.metacritic_metascore,
            "metacritic_vote_count": series.metacritic_vote_count,
            "metacritic_user_score": series.metacritic_user_score,
            "metacritic_user_vote_count": series.metacritic_user_vote_count,
            "trakt_rating": series.trakt_rating,
            "trakt_vote_count": series.trakt_vote_count,
            "letterboxd_score": series.letterboxd_score,
            "letterboxd_vote_count": series.letterboxd_vote_count,
            "external_ratings_source": series.external_ratings_source,
            "external_ratings_refreshed_at": to_utc_isoformat(
                series.external_ratings_refreshed_at
            ),
            "tvdb_id": series.tvdb_id,
            "tmdb_title": series.tmdb_title,
            "original_title": series.original_title,
            "tmdb_first_air_date": to_utc_isoformat(series.tmdb_first_air_date),
            "tmdb_last_air_date": to_utc_isoformat(series.tmdb_last_air_date),
            "original_language": series.original_language,
            "poster_url": series.poster_url,
            "backdrop_url": series.backdrop_url,
            "overview": series.overview,
            "genres": extract_genre_names(series.genres),
            "popularity": series.popularity,
            "vote_average": series.vote_average,
            "vote_count": series.vote_count,
            "season_count": series.season_count,
            "tagline": series.tagline,
            "last_viewed_at": to_utc_isoformat(series.last_viewed_at),
            "view_count": series.view_count,
            "has_hdr": series.has_hdr,
            "has_dolby_vision": series.has_dolby_vision,
            "max_video_width": series.max_video_width,
            "max_video_height": series.max_video_height,
            "video_codec_families": series.video_codec_families,
            "audio_codec_families": series.audio_codec_families,
            "max_audio_channels": series.max_audio_channels,
            "subtitle_languages": series.subtitle_languages,
            "status": status,
            "has_season_candidates": series.id in series_with_season_cands
            and candidate is None,
            "library_season_count": season_counts.get(series.id, 0),
            "library_episode_count": episode_counts.get(series.id, 0),
            "added_at": to_utc_isoformat(series.added_at),
            "arr_added_at": to_utc_isoformat(series.arr_added_at),
        }
        items.append(SeriesWithStatus(**series_dict))

    total_pages = (total + per_page - 1) // per_page

    return PaginatedMediaResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get("/series/{series_id}/seasons", response_model=list[SeasonWithStatus])
async def get_series_seasons(
    series_id: int,
    _user: Annotated[User, Depends(require_page_access(PageAccess.SERIES))],
    db: AsyncSession = Depends(get_db),
) -> list[SeasonWithStatus]:
    """Get per-season status for a series."""
    series_result = await db.execute(
        select(Series).where(Series.id == series_id, Series.removed_at.is_(None))
    )
    if series_result.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Series not found"
        )

    seasons_result = await db.execute(
        select(Season)
        .where(Season.series_id == series_id)
        .order_by(Season.season_number)
    )
    seasons = seasons_result.scalars().all()

    season_ids = [s.id for s in seasons]
    if not season_ids:
        return []

    # season level reclaim candidates
    cand_result = await db.execute(
        select(ReclaimCandidate).where(
            ReclaimCandidate.season_id.in_(season_ids),
            ReclaimCandidate.episode_id.is_(None),
        )
    )
    season_candidates = {c.season_id: c for c in cand_result.scalars().all()}

    # season level protection entries
    now = datetime.now(UTC)
    prot_result = await db.execute(
        select(ProtectedMedia).where(
            ProtectedMedia.series_id == series_id,
            or_(
                ProtectedMedia.permanent.is_(True),
                ProtectedMedia.expires_at.is_(None),
                ProtectedMedia.expires_at > now,
            ),
        )
    )
    protected_entries = prot_result.scalars().all()
    whole_series_protected = next(
        (p for p in protected_entries if p.season_id is None and p.episode_id is None),
        None,
    )
    season_protected = {
        p.season_id: p
        for p in protected_entries
        if p.season_id is not None and p.episode_id is None
    }
    request_result = await db.execute(
        select(ProtectionRequest).where(
            ProtectionRequest.series_id == series_id,
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    pending_requests = request_result.scalars().all()
    whole_series_request = next(
        (r for r in pending_requests if r.season_id is None and r.episode_id is None),
        None,
    )
    season_requests = {
        r.season_id: r
        for r in pending_requests
        if r.season_id is not None and r.episode_id is None
    }
    delete_req_result = await db.execute(
        select(DeleteRequest).where(
            DeleteRequest.series_id == series_id,
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    pending_delete_requests = delete_req_result.scalars().all()
    whole_series_delete_request = next(
        (
            r
            for r in pending_delete_requests
            if r.season_id is None and r.episode_id is None
        ),
        None,
    )
    season_delete_requests = {
        r.season_id: r
        for r in pending_delete_requests
        if r.season_id is not None and r.episode_id is None
    }

    items: list[SeasonWithStatus] = []
    for season in seasons:
        cand = season_candidates.get(season.id)
        prot = season_protected.get(season.id) or whole_series_protected
        req = season_requests.get(season.id) or whole_series_request
        delete_req = (
            season_delete_requests.get(season.id) or whole_series_delete_request
        )
        season_status = MediaStatusInfo(
            is_candidate=cand is not None,
            candidate_id=cand.id if cand else None,
            candidate_reason=cand.reason if cand else None,
            candidate_space_bytes=cand.estimated_space_bytes if cand else None,
            is_protected=prot is not None,
            protected_reason=prot.reason if prot else None,
            protected_permanent=prot.permanent if prot else True,
            has_pending_request=req is not None,
            request_id=req.id if req else None,
            request_status=req.status if req else None,
            request_reason=req.reason if req else None,
            has_pending_delete_request=delete_req is not None,
            delete_request_id=delete_req.id if delete_req else None,
            delete_request_status=delete_req.status if delete_req else None,
            delete_request_reason=delete_req.reason if delete_req else None,
        )
        items.append(
            SeasonWithStatus(
                id=season.id,
                season_number=season.season_number,
                episode_count=season.episode_count,
                size=season.size,
                view_count=season.view_count or 0,
                added_at=to_utc_isoformat(season.added_at),
                arr_added_at=to_utc_isoformat(season.arr_added_at),
                last_viewed_at=to_utc_isoformat(season.last_viewed_at),
                air_date=to_utc_isoformat(season.air_date),
                has_hdr=season.has_hdr,
                has_dolby_vision=season.has_dolby_vision,
                max_video_width=season.max_video_width,
                max_video_height=season.max_video_height,
                video_codec_families=season.video_codec_families,
                audio_codec_families=season.audio_codec_families,
                audio_languages=season.audio_languages,
                max_audio_channels=season.max_audio_channels,
                subtitle_languages=season.subtitle_languages,
                status=season_status,
            )
        )

    return items


@router.get("/series/{series_id}/episodes", response_model=list[EpisodeWithStatus])
async def get_series_episodes(
    series_id: int,
    _user: Annotated[User, Depends(require_page_access(PageAccess.SERIES))],
    db: AsyncSession = Depends(get_db),
) -> list[EpisodeWithStatus]:
    """Get per episode status for a series."""
    series_result = await db.execute(
        select(Series).where(Series.id == series_id, Series.removed_at.is_(None))
    )
    if series_result.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Series not found"
        )

    episodes_result = await db.execute(
        select(Episode, Season)
        .join(Season, Episode.season_id == Season.id)
        .where(Season.series_id == series_id)
        .order_by(Season.season_number, Episode.episode_number)
    )
    rows = episodes_result.all()
    if not rows:
        return []

    episode_ids = [row.Episode.id for row in rows]

    cand_result = await db.execute(
        select(ReclaimCandidate).where(ReclaimCandidate.episode_id.in_(episode_ids))
    )
    episode_candidates = {c.episode_id: c for c in cand_result.scalars().all()}

    now = datetime.now(UTC)
    prot_result = await db.execute(
        select(ProtectedMedia).where(
            ProtectedMedia.series_id == series_id,
            or_(
                ProtectedMedia.permanent.is_(True),
                ProtectedMedia.expires_at.is_(None),
                ProtectedMedia.expires_at > now,
            ),
        )
    )
    protected_entries = prot_result.scalars().all()
    whole_series_protected = next(
        (p for p in protected_entries if p.season_id is None and p.episode_id is None),
        None,
    )
    season_protected = {
        p.season_id: p
        for p in protected_entries
        if p.season_id is not None and p.episode_id is None
    }
    episode_protected = {
        p.episode_id: p for p in protected_entries if p.episode_id is not None
    }

    request_result = await db.execute(
        select(ProtectionRequest).where(
            ProtectionRequest.series_id == series_id,
            ProtectionRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    pending_requests = request_result.scalars().all()
    whole_series_request = next(
        (r for r in pending_requests if r.season_id is None and r.episode_id is None),
        None,
    )
    season_requests = {
        r.season_id: r
        for r in pending_requests
        if r.season_id is not None and r.episode_id is None
    }
    episode_requests = {
        r.episode_id: r for r in pending_requests if r.episode_id is not None
    }

    delete_req_result = await db.execute(
        select(DeleteRequest).where(
            DeleteRequest.series_id == series_id,
            DeleteRequest.status == ProtectionRequestStatus.PENDING,
        )
    )
    pending_delete_requests = delete_req_result.scalars().all()
    whole_series_delete_request = next(
        (
            r
            for r in pending_delete_requests
            if r.season_id is None and r.episode_id is None
        ),
        None,
    )
    season_delete_requests = {
        r.season_id: r
        for r in pending_delete_requests
        if r.season_id is not None and r.episode_id is None
    }
    episode_delete_requests = {
        r.episode_id: r for r in pending_delete_requests if r.episode_id is not None
    }

    items: list[EpisodeWithStatus] = []
    for row in rows:
        episode = row.Episode
        season = row.Season
        cand = episode_candidates.get(episode.id)
        prot = (
            episode_protected.get(episode.id)
            or season_protected.get(season.id)
            or whole_series_protected
        )
        req = (
            episode_requests.get(episode.id)
            or season_requests.get(season.id)
            or whole_series_request
        )
        delete_req = (
            episode_delete_requests.get(episode.id)
            or season_delete_requests.get(season.id)
            or whole_series_delete_request
        )
        items.append(
            EpisodeWithStatus(
                id=episode.id,
                season_id=season.id,
                season_number=season.season_number,
                episode_number=episode.episode_number,
                name=episode.name,
                size=episode.size,
                view_count=episode.view_count,
                air_date=to_utc_isoformat(episode.air_date),
                arr_added_at=to_utc_isoformat(episode.arr_added_at),
                last_viewed_at=to_utc_isoformat(episode.last_viewed_at),
                status=MediaStatusInfo(
                    is_candidate=cand is not None,
                    candidate_id=cand.id if cand else None,
                    candidate_reason=cand.reason if cand else None,
                    candidate_space_bytes=cand.estimated_space_bytes if cand else None,
                    is_protected=prot is not None,
                    protected_reason=prot.reason if prot else None,
                    protected_permanent=prot.permanent if prot else True,
                    has_pending_request=req is not None,
                    request_id=req.id if req else None,
                    request_status=req.status if req else None,
                    request_reason=req.reason if req else None,
                    has_pending_delete_request=delete_req is not None,
                    delete_request_id=delete_req.id if delete_req else None,
                    delete_request_status=delete_req.status if delete_req else None,
                    delete_request_reason=delete_req.reason if delete_req else None,
                ),
            )
        )

    return items


_CANDIDATE_SORT_PATTERN = (
    "^(created_at|auto_delete_eligible_at|media_title|estimated_space_bytes"
    "|tmdb_rating|imdb_rating|year|added_at|last_viewed_at|view_count)$"
)


@router.get("/candidates", response_model=PaginatedCandidatesResponse)
async def get_candidates(
    _user: Annotated[User, Depends(require_page_access(PageAccess.CANDIDATES))],
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=200),
    sort_by: str = Query("created_at", pattern=_CANDIDATE_SORT_PATTERN),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    search: str | None = Query(None, max_length=200),
    media_type: MediaType | None = Query(None),
    rule_id: Annotated[int | None, Query(ge=1)] = None,
) -> PaginatedCandidatesResponse:
    """Get reclaim candidates paginated by display group, with media info and request status."""
    base_query = (
        select(
            ReclaimCandidate,
            #### movies ####
            Movie.title.label("movie_title"),
            Movie.year.label("movie_year"),
            Movie.size.label("movie_size"),
            # movie tmdb data
            Movie.tmdb_id.label("movie_tmdb_id"),
            Movie.tmdb_collection_id.label("movie_tmdb_collection_id"),
            Movie.tmdb_collection_name.label("movie_tmdb_collection_name"),
            Movie.tmdb_collection_checked.label("movie_tmdb_collection_checked"),
            Movie.imdb_id.label("movie_imdb_id"),
            Movie.imdb_rating.label("movie_imdb_rating"),
            Movie.imdb_vote_count.label("movie_imdb_vote_count"),
            Movie.anilist_id.label("movie_anilist_id"),
            Movie.anilist_score.label("movie_anilist_score"),
            Movie.anilist_popularity.label("movie_anilist_popularity"),
            Movie.anilist_favourites.label("movie_anilist_favourites"),
            Movie.rottentomatoes_tomato_meter.label(
                "movie_rottentomatoes_tomato_meter"
            ),
            Movie.rottentomatoes_tomato_vote_count.label(
                "movie_rottentomatoes_tomato_vote_count"
            ),
            Movie.rottentomatoes_popcorn_meter.label(
                "movie_rottentomatoes_popcorn_meter"
            ),
            Movie.rottentomatoes_popcorn_vote_count.label(
                "movie_rottentomatoes_popcorn_vote_count"
            ),
            Movie.metacritic_metascore.label("movie_metacritic_metascore"),
            Movie.metacritic_vote_count.label("movie_metacritic_vote_count"),
            Movie.metacritic_user_score.label("movie_metacritic_user_score"),
            Movie.metacritic_user_vote_count.label("movie_metacritic_user_vote_count"),
            Movie.trakt_rating.label("movie_trakt_rating"),
            Movie.trakt_vote_count.label("movie_trakt_vote_count"),
            Movie.letterboxd_score.label("movie_letterboxd_score"),
            Movie.letterboxd_vote_count.label("movie_letterboxd_vote_count"),
            Movie.external_ratings_source.label("movie_external_ratings_source"),
            Movie.external_ratings_refreshed_at.label(
                "movie_external_ratings_refreshed_at"
            ),
            Movie.poster_url.label("movie_poster_url"),
            Movie.genres.label("movie_genres"),
            Movie.popularity.label("movie_popularity"),
            Movie.vote_average.label("movie_vote_average"),
            Movie.vote_count.label("movie_vote_count"),
            Movie.status.label("movie_status"),
            Movie.added_at.label("movie_added_at"),
            Movie.arr_added_at.label("movie_arr_added_at"),
            Movie.last_viewed_at.label("movie_last_viewed_at"),
            Movie.view_count.label("movie_view_count"),
            # movie version
            MovieVersion.service.label("version_service"),
            MovieVersion.library_id.label("version_library_id"),
            MovieVersion.library_name.label("version_library_name"),
            MovieVersion.added_at.label("version_added_at"),
            MovieVersion.arr_added_at.label("version_arr_added_at"),
            MovieVersion.video_codec_family.label("version_video_codec_family"),
            MovieVersion.audio_codec_family.label("version_audio_codec_family"),
            MovieVersion.video_width.label("version_video_width"),
            MovieVersion.video_height.label("version_video_height"),
            MovieVersion.video_resolution.label("version_video_resolution"),
            MovieVersion.video_hdr.label("version_video_hdr"),
            MovieVersion.video_dolby_vision.label("version_video_dolby_vision"),
            MovieVersion.audio_channels.label("version_audio_channels"),
            MovieVersion.audio_languages.label("version_audio_languages"),
            MovieVersion.size.label("version_size"),
            MovieVersion.path.label("version_path"),
            MovieVersion.file_name.label("version_file_name"),
            MovieVersion.subtitle_languages.label("version_subtitle_languages"),
            #### series ####
            Series.title.label("series_title"),
            Series.year.label("series_year"),
            Series.size.label("series_size"),
            Series.poster_url.label("series_poster_url"),
            Season.season_number.label("season_number"),
            Season.size.label("season_size"),
            Season.has_hdr.label("season_has_hdr"),
            Season.has_dolby_vision.label("season_has_dolby_vision"),
            Season.max_video_width.label("season_max_video_width"),
            Season.max_video_height.label("season_max_video_height"),
            Season.video_codec_families.label("season_video_codec_families"),
            Season.audio_codec_families.label("season_audio_codec_families"),
            Season.audio_languages.label("season_audio_languages"),
            Season.subtitle_languages.label("season_subtitle_languages"),
            # series tmdb data
            Series.tmdb_id.label("series_tmdb_id"),
            Series.imdb_id.label("series_imdb_id"),
            Series.imdb_rating.label("series_imdb_rating"),
            Series.imdb_vote_count.label("series_imdb_vote_count"),
            Series.anilist_id.label("series_anilist_id"),
            Series.anilist_score.label("series_anilist_score"),
            Series.anilist_popularity.label("series_anilist_popularity"),
            Series.anilist_favourites.label("series_anilist_favourites"),
            Series.rottentomatoes_tomato_meter.label(
                "series_rottentomatoes_tomato_meter"
            ),
            Series.rottentomatoes_tomato_vote_count.label(
                "series_rottentomatoes_tomato_vote_count"
            ),
            Series.rottentomatoes_popcorn_meter.label(
                "series_rottentomatoes_popcorn_meter"
            ),
            Series.rottentomatoes_popcorn_vote_count.label(
                "series_rottentomatoes_popcorn_vote_count"
            ),
            Series.metacritic_metascore.label("series_metacritic_metascore"),
            Series.metacritic_vote_count.label("series_metacritic_vote_count"),
            Series.metacritic_user_score.label("series_metacritic_user_score"),
            Series.metacritic_user_vote_count.label(
                "series_metacritic_user_vote_count"
            ),
            Series.trakt_rating.label("series_trakt_rating"),
            Series.trakt_vote_count.label("series_trakt_vote_count"),
            Series.letterboxd_score.label("series_letterboxd_score"),
            Series.letterboxd_vote_count.label("series_letterboxd_vote_count"),
            Series.external_ratings_source.label("series_external_ratings_source"),
            Series.external_ratings_refreshed_at.label(
                "series_external_ratings_refreshed_at"
            ),
            Series.genres.label("series_genres"),
            Series.popularity.label("series_popularity"),
            Series.vote_average.label("series_vote_average"),
            Series.vote_count.label("series_vote_count"),
            Series.status.label("series_status"),
            Series.added_at.label("series_added_at"),
            Series.arr_added_at.label("series_arr_added_at"),
            Series.last_viewed_at.label("series_last_viewed_at"),
            Series.view_count.label("series_view_count"),
            Season.added_at.label("season_added_at"),
            Season.arr_added_at.label("season_arr_added_at"),
            Season.view_count.label("season_view_count"),
            Season.last_viewed_at.label("season_last_viewed_at"),
            # episode
            Episode.size.label("episode_size"),
            Episode.episode_number.label("episode_number"),
            Episode.name.label("episode_name"),
            Episode.arr_added_at.label("episode_arr_added_at"),
            Episode.view_count.label("episode_view_count"),
            Episode.last_viewed_at.label("episode_last_viewed_at"),
        )
        .outerjoin(Movie, ReclaimCandidate.movie_id == Movie.id)
        .outerjoin(MovieVersion, ReclaimCandidate.movie_version_id == MovieVersion.id)
        .outerjoin(Series, ReclaimCandidate.series_id == Series.id)
        .outerjoin(Season, ReclaimCandidate.season_id == Season.id)
        .outerjoin(Episode, ReclaimCandidate.episode_id == Episode.id)
    )
    base_query = _apply_candidate_filters(base_query, media_type, search, rule_id)

    total, page_groups = await _get_candidate_page_groups(
        db,
        media_type=media_type,
        search=search,
        rule_id=rule_id,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        per_page=per_page,
    )

    if not page_groups:
        rows = []
    else:
        candidate_ids = [
            candidate_id
            for group in page_groups
            for candidate_id in group.candidate_ids
        ]
        candidate_group_position = {
            candidate_id: idx
            for idx, group in enumerate(page_groups)
            for candidate_id in group.candidate_ids
        }
        result = await db.execute(
            base_query.where(ReclaimCandidate.id.in_(candidate_ids))
        )
        rows = sorted(
            result.all(),
            key=lambda row: (
                candidate_group_position.get(row.ReclaimCandidate.id, -1),
                *_candidate_row_sort_key(row),
                row.ReclaimCandidate.id,
            ),
        )

    auto_delete_settings = (await db.execute(select(GeneralSettings))).scalars().first()
    auto_delete_movie_delay_days = (
        auto_delete_settings.auto_delete_movie_delay_days
        if auto_delete_settings is not None
        else 14
    )
    auto_delete_series_delay_days = (
        auto_delete_settings.auto_delete_series_delay_days
        if auto_delete_settings is not None
        else 7
    )
    candidate_rule_ids = {
        rule_id
        for row in rows
        for rule_id in (row.ReclaimCandidate.matched_rule_ids or [])
    }
    candidate_rule_actions_by_id: dict[int, dict[str, Any] | None] = {}
    auto_delete_actions_by_id: dict[int, dict[str, Any] | None] = {}
    candidate_rule_descriptions_by_id: dict[int, str | None] = {}
    if candidate_rule_ids:
        candidate_rules = (
            (
                await db.execute(
                    select(ReclaimRule).where(ReclaimRule.id.in_(candidate_rule_ids))
                )
            )
            .scalars()
            .all()
        )
        candidate_rule_actions_by_id = {
            rule.id: rule.action for rule in candidate_rules
        }
        auto_delete_actions_by_id = {
            rule.id: rule.action for rule in candidate_rules if rule.enabled
        }
        candidate_rule_descriptions_by_id = {
            rule.id: rule.description for rule in candidate_rules
        }
    candidate_policy_now = datetime.now(UTC)

    # collect IDs to check for pending exception requests in one query each
    movie_ids = [
        r.ReclaimCandidate.movie_id
        for r in rows
        if r.ReclaimCandidate.media_type is MediaType.MOVIE
        and r.ReclaimCandidate.movie_id
    ]
    series_ids = [
        r.ReclaimCandidate.series_id for r in rows if r.ReclaimCandidate.series_id
    ]
    origin_lookup = await load_media_origin_lookup(
        db, movie_ids=movie_ids, series_ids=series_ids
    )

    pending_movies_whole: set[int] = set()
    pending_movie_versions: set[tuple[int, int]] = set()
    pending_series: set[int] = set()
    pending_seasons: set[tuple[int, int]] = set()
    pending_episodes: set[tuple[int, int]] = set()

    if movie_ids:
        req_result = await db.execute(
            select(
                ProtectionRequest.movie_id, ProtectionRequest.movie_version_id
            ).where(
                ProtectionRequest.movie_id.in_(movie_ids),
                ProtectionRequest.status == ProtectionRequestStatus.PENDING,
            )
        )
        for movie_id, movie_version_id in req_result.all():
            if movie_id is None:
                continue
            if movie_version_id is None:
                pending_movies_whole.add(movie_id)
            else:
                pending_movie_versions.add((movie_id, movie_version_id))

    if series_ids:
        req_result = await db.execute(
            select(
                ProtectionRequest.series_id,
                ProtectionRequest.season_id,
                ProtectionRequest.episode_id,
            ).where(
                ProtectionRequest.series_id.in_(series_ids),
                ProtectionRequest.status == ProtectionRequestStatus.PENDING,
            )
        )
        for series_id, season_id, episode_id in req_result.all():
            if series_id is None:
                continue
            if episode_id is not None:
                pending_episodes.add((series_id, episode_id))
            elif season_id is not None:
                pending_seasons.add((series_id, season_id))
            else:
                pending_series.add(series_id)

    library_origins = await load_library_origins(db)
    global_library_name_by_id: dict[str, str] = {
        library_id: origin.label(qualify=library_origins.qualify)
        for library_id, origin in library_origins.origins.items()
    }

    # Deduped by library id, not by name: two servers can both call a library
    # "Movies", and collapsing them would hide one of them entirely.
    movie_libraries_by_id: dict[int, list[CandidateLibraryRef]] = {}
    version_ids_by_movie: dict[int, list[int]] = {}
    if movie_ids:
        movie_versions_result = await db.execute(
            select(
                MovieVersion.id,
                MovieVersion.movie_id,
                MovieVersion.library_id,
                MovieVersion.library_name,
                MovieVersion.service,
            ).where(MovieVersion.movie_id.in_(movie_ids))
        )
        for (
            version_id,
            movie_id,
            library_id,
            library_name,
            service,
        ) in movie_versions_result.all():
            if movie_id is None:
                continue
            version_ids_by_movie.setdefault(movie_id, []).append(version_id)
            if not library_id or not library_name:
                continue
            refs = movie_libraries_by_id.setdefault(movie_id, [])
            if any(ref.library_id == library_id for ref in refs):
                continue
            origin = library_origins.get(library_id)
            refs.append(
                CandidateLibraryRef(
                    library_id=library_id,
                    library_name=library_name,
                    service=service.value if service is not None else None,
                    service_config_id=origin.service_config_id if origin else None,
                    service_name=library_origins.name_for(library_id),
                )
            )

    series_library_refs_by_id: dict[int, list[CandidateLibraryRef]] = {}
    if series_ids:
        refs_result = await db.execute(
            select(
                SeriesServiceRef.series_id,
                SeriesServiceRef.service,
                SeriesServiceRef.library_id,
                SeriesServiceRef.library_name,
            ).where(SeriesServiceRef.series_id.in_(series_ids))
        )
        for series_id, service, library_id, library_name in refs_result.all():
            if series_id is None or not library_id or not library_name:
                continue
            refs = series_library_refs_by_id.setdefault(series_id, [])
            if any(ref.library_id == library_id for ref in refs):
                continue
            origin = library_origins.get(library_id)
            refs.append(
                CandidateLibraryRef(
                    library_id=library_id,
                    library_name=library_name,
                    service=service.value if service is not None else None,
                    service_config_id=origin.service_config_id if origin else None,
                    service_name=library_origins.name_for(library_id),
                )
            )

    # A whole-movie candidate covers every version, so it reads all of their
    # playback targets; everything else maps to exactly one target.
    playback_targets_by_candidate: dict[int, list[PlaybackTargetKey]] = {}
    for row in rows:
        c = row.ReclaimCandidate
        if c.media_type is MediaType.MOVIE:
            if c.movie_version_id is not None:
                keys = [("movie_version", c.movie_version_id)]
            else:
                keys = [
                    ("movie_version", version_id)
                    for version_id in version_ids_by_movie.get(c.movie_id or -1, [])
                ]
        elif c.episode_id is not None:
            keys = [("episode", c.episode_id)]
        elif c.season_id is not None:
            keys = [("season", c.season_id)]
        elif c.series_id is not None:
            keys = [("series", c.series_id)]
        else:
            keys = []
        playback_targets_by_candidate[c.id] = keys
    watchers_by_target = await load_playback_watchers(
        db,
        (key for keys in playback_targets_by_candidate.values() for key in keys),
    )

    def _candidate_watchers(candidate_id: int) -> CandidatePlaybackWatchers | None:
        merged = PlaybackWatchers()
        for key in playback_targets_by_candidate.get(candidate_id, []):
            target_watchers = watchers_by_target.get(key)
            if target_watchers is not None:
                merged.merge_watchers(target_watchers)
        if merged.user_count < 1:
            return None
        return CandidatePlaybackWatchers(
            user_count=merged.user_count,
            users=[
                CandidatePlaybackWatcher(
                    name=user.name,
                    play_count=user.play_count,
                    last_activity_at=to_utc_isoformat(user.last_activity_at),
                )
                for user in merged.sorted_users()
            ],
            play_count=merged.play_count,
            last_activity_at=to_utc_isoformat(merged.last_activity_at),
        )

    from backend.services.scheduled_deletions import (
        active_schedules,
        blocking_schedule,
        inventory_cache,
    )

    manual_schedules = await active_schedules(db)
    manual_cache = await inventory_cache(
        db, [r.ReclaimCandidate for r in rows], manual_schedules
    )
    items_out: list[CandidateEntry] = []
    for row in rows:
        c = row.ReclaimCandidate
        auto_delete_policy = resolve_auto_delete_policy(
            media_type=cast(MediaType, c.media_type),
            matched_rule_ids=cast(list[int], c.matched_rule_ids),
            created_at=cast(datetime, c.created_at),
            timer_started_at=c.auto_delete_timer_started_at,
            postponed_until=c.auto_delete_postponed_until,
            cancelled_at=c.auto_delete_cancelled_at,
            rule_actions_by_id=auto_delete_actions_by_id,
            movie_delay_days=auto_delete_movie_delay_days,
            series_delay_days=auto_delete_series_delay_days,
            now=candidate_policy_now,
            storage_pressure_settings=auto_delete_settings,
        )
        is_movie = c.media_type is MediaType.MOVIE
        media_id = c.movie_id if is_movie else c.series_id
        media_title = row.movie_title if is_movie else row.series_title
        media_year = row.movie_year if is_movie else row.series_year
        poster_url = row.movie_poster_url if is_movie else row.series_poster_url
        tmdb_id = row.movie_tmdb_id if is_movie else row.series_tmdb_id
        tmdb_collection_id = row.movie_tmdb_collection_id if is_movie else None
        tmdb_collection_name = row.movie_tmdb_collection_name if is_movie else None
        tmdb_collection_checked = (
            bool(row.movie_tmdb_collection_checked) if is_movie else False
        )
        tmdb_in_collection = (
            tmdb_collection_id is not None if tmdb_collection_checked else None
        )
        imdb_id = row.movie_imdb_id if is_movie else row.series_imdb_id
        imdb_rating = row.movie_imdb_rating if is_movie else row.series_imdb_rating
        imdb_vote_count = (
            row.movie_imdb_vote_count if is_movie else row.series_imdb_vote_count
        )
        anilist_id = row.movie_anilist_id if is_movie else row.series_anilist_id
        anilist_score = (
            row.movie_anilist_score if is_movie else row.series_anilist_score
        )
        anilist_popularity = (
            row.movie_anilist_popularity if is_movie else row.series_anilist_popularity
        )
        anilist_favourites = (
            row.movie_anilist_favourites if is_movie else row.series_anilist_favourites
        )
        rottentomatoes_tomato_meter = (
            row.movie_rottentomatoes_tomato_meter
            if is_movie
            else row.series_rottentomatoes_tomato_meter
        )
        rottentomatoes_tomato_vote_count = (
            row.movie_rottentomatoes_tomato_vote_count
            if is_movie
            else row.series_rottentomatoes_tomato_vote_count
        )
        rottentomatoes_popcorn_meter = (
            row.movie_rottentomatoes_popcorn_meter
            if is_movie
            else row.series_rottentomatoes_popcorn_meter
        )
        rottentomatoes_popcorn_vote_count = (
            row.movie_rottentomatoes_popcorn_vote_count
            if is_movie
            else row.series_rottentomatoes_popcorn_vote_count
        )
        metacritic_metascore = (
            row.movie_metacritic_metascore
            if is_movie
            else row.series_metacritic_metascore
        )
        metacritic_vote_count = (
            row.movie_metacritic_vote_count
            if is_movie
            else row.series_metacritic_vote_count
        )
        metacritic_user_score = (
            row.movie_metacritic_user_score
            if is_movie
            else row.series_metacritic_user_score
        )
        metacritic_user_vote_count = (
            row.movie_metacritic_user_vote_count
            if is_movie
            else row.series_metacritic_user_vote_count
        )
        trakt_rating = row.movie_trakt_rating if is_movie else row.series_trakt_rating
        trakt_vote_count = (
            row.movie_trakt_vote_count if is_movie else row.series_trakt_vote_count
        )
        letterboxd_score = (
            row.movie_letterboxd_score if is_movie else row.series_letterboxd_score
        )
        letterboxd_vote_count = (
            row.movie_letterboxd_vote_count
            if is_movie
            else row.series_letterboxd_vote_count
        )
        external_ratings_source = (
            row.movie_external_ratings_source
            if is_movie
            else row.series_external_ratings_source
        )
        external_ratings_refreshed_at = (
            row.movie_external_ratings_refreshed_at
            if is_movie
            else row.series_external_ratings_refreshed_at
        )
        genres = extract_genre_names(
            row.movie_genres if is_movie else row.series_genres
        )
        popularity = row.movie_popularity if is_movie else row.series_popularity
        vote_average = row.movie_vote_average if is_movie else row.series_vote_average
        vote_count = row.movie_vote_count if is_movie else row.series_vote_count
        tmdb_status = row.movie_status if is_movie else row.series_status
        if is_movie:
            media_libraries = (
                [
                    CandidateLibraryRef(
                        library_id=row.version_library_id or "",
                        library_name=row.version_library_name,
                        service=(
                            row.version_service.value
                            if row.version_service is not None
                            else None
                        ),
                        service_config_id=library_origins.config_id_for(
                            row.version_library_id
                        ),
                        service_name=library_origins.name_for(row.version_library_id),
                    )
                ]
                if row.version_library_name
                else movie_libraries_by_id.get(c.movie_id or -1)
            )
            media_added_at = (
                row.version_added_at
                if c.movie_version_id is not None
                else row.movie_added_at
            )
            media_arr_added_at = (
                row.version_arr_added_at
                if c.movie_version_id is not None
                else row.movie_arr_added_at
            )
            media_last_viewed_at = row.movie_last_viewed_at
            media_view_count = row.movie_view_count
        else:
            media_libraries = (
                list(series_library_refs_by_id.get(c.series_id or -1, [])) or None
            )
            if c.episode_id is not None:
                media_added_at = None
                media_arr_added_at = row.episode_arr_added_at
                media_last_viewed_at = row.episode_last_viewed_at
                media_view_count = row.episode_view_count
            elif c.season_id is not None:
                media_added_at = row.season_added_at
                media_arr_added_at = row.season_arr_added_at
                media_last_viewed_at = row.season_last_viewed_at
                media_view_count = row.season_view_count
            else:
                media_added_at = row.series_added_at
                media_arr_added_at = row.series_arr_added_at
                media_last_viewed_at = row.series_last_viewed_at
                media_view_count = row.series_view_count
        library_name_by_id = dict(global_library_name_by_id)
        if row.version_library_id and row.version_library_name:
            library_name_by_id[row.version_library_id] = row.version_library_name
        for ref in series_library_refs_by_id.get(c.series_id or -1, []):
            library_name_by_id[ref.library_id] = ref.library_name
        reason_parts = normalize_reason_parts(
            c.reason_data,
            library_name_by_id,
            candidate_rule_descriptions_by_id,
        )

        has_pending = (
            (
                (c.movie_id in pending_movies_whole)
                or (
                    c.movie_id is not None
                    and c.movie_version_id is not None
                    and (c.movie_id, c.movie_version_id) in pending_movie_versions
                )
            )
            if is_movie
            else (
                c.series_id in pending_series
                or (
                    c.series_id is not None
                    and c.episode_id is None
                    and c.season_id is not None
                    and (c.series_id, c.season_id) in pending_seasons
                )
                or (
                    c.series_id is not None
                    and c.episode_id is not None
                    and (
                        (c.series_id, c.season_id or -1) in pending_seasons
                        or (c.series_id, c.episode_id) in pending_episodes
                    )
                )
            )
        )

        if media_id is None or media_title is None:
            continue

        estimated_space_bytes = (
            c.estimated_space_bytes
            if c.estimated_space_bytes is not None
            else row.version_size
            if row.version_size is not None
            else row.episode_size
            if row.episode_size is not None
            else row.season_size
            if row.season_size is not None
            else row.movie_size
            if is_movie and row.movie_size is not None
            else row.series_size
            if (not is_movie and row.series_size is not None)
            else None
        )

        manual_schedule = await blocking_schedule(db, c, manual_schedules, manual_cache)
        items_out.append(
            CandidateEntry(
                id=c.id,
                scheduled_deletion_id=manual_schedule.id if manual_schedule else None,
                scheduled_deletion_at=to_utc_isoformat(manual_schedule.scheduled_at)
                if manual_schedule
                else None,
                matched_rule_ids=list(c.matched_rule_ids or []),
                reason=c.reason,
                media_type=c.media_type.value,
                media_id=media_id,
                media_title=media_title,
                media_year=media_year,
                tmdb_id=tmdb_id,
                tmdb_collection_id=tmdb_collection_id,
                tmdb_collection_name=tmdb_collection_name,
                tmdb_in_collection=tmdb_in_collection,
                imdb_id=imdb_id,
                imdb_rating=imdb_rating,
                imdb_vote_count=imdb_vote_count,
                anilist_id=anilist_id,
                anilist_score=anilist_score,
                anilist_popularity=anilist_popularity,
                anilist_favourites=anilist_favourites,
                rottentomatoes_tomato_meter=rottentomatoes_tomato_meter,
                rottentomatoes_tomato_vote_count=(rottentomatoes_tomato_vote_count),
                rottentomatoes_popcorn_meter=rottentomatoes_popcorn_meter,
                rottentomatoes_popcorn_vote_count=(rottentomatoes_popcorn_vote_count),
                metacritic_metascore=metacritic_metascore,
                metacritic_vote_count=metacritic_vote_count,
                metacritic_user_score=metacritic_user_score,
                metacritic_user_vote_count=metacritic_user_vote_count,
                trakt_rating=trakt_rating,
                trakt_vote_count=trakt_vote_count,
                letterboxd_score=letterboxd_score,
                letterboxd_vote_count=letterboxd_vote_count,
                external_ratings_source=external_ratings_source,
                external_ratings_refreshed_at=to_utc_isoformat(
                    external_ratings_refreshed_at
                ),
                poster_url=poster_url,
                genres=genres,
                popularity=popularity,
                vote_average=vote_average,
                vote_count=vote_count,
                tmdb_status=tmdb_status,
                media_libraries=media_libraries,
                media_added_at=to_utc_isoformat(media_added_at),
                media_arr_added_at=to_utc_isoformat(media_arr_added_at),
                media_last_viewed_at=to_utc_isoformat(media_last_viewed_at),
                media_view_count=media_view_count,
                playback_watchers=_candidate_watchers(c.id),
                arr_refs=origin_lookup.arr_refs(c.media_type, media_id),
                arr_tags=origin_lookup.arr_tags(
                    c.media_type,
                    media_id,
                    candidate_arr_config_ids(
                        (
                            candidate_rule_actions_by_id[rule_id]
                            for rule_id in c.matched_rule_ids or []
                            if rule_id in candidate_rule_actions_by_id
                        ),
                        c.matched_criteria,
                        "radarr" if is_movie else "sonarr",
                    ),
                ),
                seerr_links=origin_lookup.seerr_links(c.media_type, tmdb_id),
                seerr_requesters=origin_lookup.seerr_requesters(
                    c.media_type,
                    tmdb_id,
                    season_number=(
                        row.season_number
                        if c.media_type is MediaType.SERIES
                        and (c.season_id is not None or c.episode_id is not None)
                        else None
                    ),
                ),
                movie_version_id=c.movie_version_id,
                version_service=row.version_service
                if row.version_service is not None
                else None,
                version_library_id=row.version_library_id,
                version_library_name=row.version_library_name,
                version_service_config_id=library_origins.config_id_for(
                    row.version_library_id
                ),
                version_service_name=library_origins.name_for(row.version_library_id),
                version_video_codec_family=row.version_video_codec_family,
                version_audio_codec_family=row.version_audio_codec_family,
                version_video_width=row.version_video_width,
                version_video_height=row.version_video_height,
                version_video_resolution=row.version_video_resolution,
                version_video_hdr=row.version_video_hdr,
                version_video_dolby_vision=row.version_video_dolby_vision,
                version_audio_channels=row.version_audio_channels,
                version_audio_languages=row.version_audio_languages,
                version_size=row.version_size,
                version_path=row.version_path,
                version_file_name=row.version_file_name,
                version_subtitle_languages=row.version_subtitle_languages,
                reason_parts=reason_parts,
                reason_tokens=reason_tokens(reason_parts),
                estimated_space_bytes=estimated_space_bytes,
                has_pending_request=has_pending,
                created_at=to_utc_isoformat(c.created_at) or "",
                auto_delete_delay_days=auto_delete_policy.delay_days,
                auto_delete_eligible_at=(
                    to_utc_isoformat(auto_delete_policy.eligible_at) or ""
                ),
                auto_delete_is_eligible=auto_delete_policy.is_eligible,
                auto_delete_is_active=auto_delete_policy.is_enabled,
                auto_delete_state=auto_delete_policy.state,
                auto_delete_cancelled_at=to_utc_isoformat(c.auto_delete_cancelled_at),
                auto_delete_postponed_until=to_utc_isoformat(
                    c.auto_delete_postponed_until
                ),
                auto_delete_timer_started_at=to_utc_isoformat(
                    c.auto_delete_timer_started_at
                ),
                lifecycle_reason=c.lifecycle_reason,
                delete_operation=_candidate_delete_operation(
                    cast(list[int], c.matched_rule_ids),
                    candidate_rule_actions_by_id,
                ),
                delete_attempts=c.delete_attempts or 0,
                last_delete_attempt_at=to_utc_isoformat(c.last_delete_attempt_at),
                last_delete_error=c.last_delete_error,
                playback_deferral=c.playback_deferral,
                season_id=c.season_id,
                season_number=row.season_number,
                series_title=row.series_title if c.season_id is not None else None,
                season_has_hdr=row.season_has_hdr if c.season_id is not None else None,
                season_has_dolby_vision=row.season_has_dolby_vision
                if c.season_id is not None
                else None,
                season_max_video_width=row.season_max_video_width
                if c.season_id is not None
                else None,
                season_max_video_height=row.season_max_video_height
                if c.season_id is not None
                else None,
                season_video_codec_families=row.season_video_codec_families
                if c.season_id is not None
                else None,
                season_audio_codec_families=row.season_audio_codec_families
                if c.season_id is not None
                else None,
                season_audio_languages=row.season_audio_languages
                if c.season_id is not None
                else None,
                season_subtitle_languages=row.season_subtitle_languages
                if c.season_id is not None
                else None,
                series_library_refs=series_library_refs_by_id.get(c.series_id or -1)
                if c.season_id is not None
                else None,
                episode_id=c.episode_id,
                episode_number=row.episode_number if c.episode_id is not None else None,
                episode_name=row.episode_name if c.episode_id is not None else None,
            )
        )

    total_pages = (total + per_page - 1) // per_page if total else 0
    return PaginatedCandidatesResponse(
        items=items_out,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


@router.get("/candidates/rules", response_model=list[CandidateRuleFilterOption])
async def get_candidate_rule_filter_options(
    _user: Annotated[User, Depends(require_page_access(PageAccess.CANDIDATES))],
    db: AsyncSession = Depends(get_db),
) -> list[CandidateRuleFilterOption]:
    """Return configured rules that can produce reclaim candidates."""
    rules = (
        (
            await db.execute(
                select(ReclaimRule).order_by(ReclaimRule.name, ReclaimRule.id)
            )
        )
        .scalars()
        .all()
    )
    return [
        CandidateRuleFilterOption(
            id=rule.id,
            name=rule.name,
            media_type=rule.media_type,
            enabled=rule.enabled,
        )
        for rule in rules
        if normalize_rule_outcome(rule) == RULE_OUTCOME_CANDIDATE
    ]


def _candidate_scope_label(entry: CandidateEntry) -> str:
    if entry.episode_number is not None:
        return f"Episode S{entry.season_number or 0:02d}E{entry.episode_number:02d}"
    if entry.season_number is not None:
        return f"Season {entry.season_number}"
    if entry.media_type == MediaType.MOVIE.value:
        return "Version" if entry.movie_version_id is not None else "Movie"
    return "Series"


@router.get("/candidates/export")
async def export_candidates(
    user: Annotated[User, Depends(require_page_access(PageAccess.CANDIDATES))],
    db: AsyncSession = Depends(get_db),
    sort_by: str = Query("created_at", pattern=_CANDIDATE_SORT_PATTERN),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    search: str | None = Query(None, max_length=200),
    media_type: MediaType | None = Query(None),
    rule_id: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    """Download every candidate matching the list filters as CSV, not just one page.

    Pages through the list endpoint itself so the export can never disagree
    with what the Candidates page shows for the same filters.
    """
    entries: list[CandidateEntry] = []
    page = 1
    while True:
        result = await get_candidates(
            user,
            db,
            page=page,
            per_page=200,
            sort_by=sort_by,
            sort_order=sort_order,
            search=search,
            media_type=media_type,
            rule_id=rule_id,
        )
        entries.extend(result.items)
        if page >= result.total_pages:
            break
        page += 1

    rule_names = dict(
        (await db.execute(select(ReclaimRule.id, ReclaimRule.name))).tuples().all()
    )
    return csv_response(
        f"reclaimerr-candidates-{datetime.now(UTC):%Y%m%d}.csv",
        [
            "Title",
            "Year",
            "Type",
            "Scope",
            "Size (GB)",
            "Matched rules",
            "Flagged (UTC)",
            "Auto-delete (UTC)",
        ],
        (
            [
                entry.media_title,
                entry.media_year or "",
                entry.media_type,
                _candidate_scope_label(entry),
                csv_gigabytes(entry.estimated_space_bytes),
                "; ".join(
                    rule_names.get(rule_id, f"Rule {rule_id}")
                    for rule_id in entry.matched_rule_ids
                ),
                csv_datetime(entry.created_at),
                csv_datetime(entry.auto_delete_eligible_at)
                if entry.auto_delete_is_active
                else "",
            ]
            for entry in entries
        ),
    )


@router.get("/candidates/presence", response_model=CandidatesPresenceResponse)
async def get_candidates_presence(
    _user: Annotated[User, Depends(require_page_access(PageAccess.CANDIDATES))],
    db: AsyncSession = Depends(get_db),
) -> CandidatesPresenceResponse:
    """Return whether any reclaim candidates currently exist."""
    result = await db.execute(select(ReclaimCandidate.id).limit(1))
    return CandidatesPresenceResponse(
        has_candidates=result.scalar_one_or_none() is not None
    )


@router.post("/candidates/delete", response_model=CandidateOperationQueuedResponse)
async def delete_candidates(
    request: DeleteCandidatesRequest,
    user: Annotated[User, Depends(get_current_user)],
    _db: AsyncSession = Depends(get_db),
) -> CandidateOperationQueuedResponse:
    """Deletes specific reclaim candidates, removing them from the media server.

    Requires admin or manage_reclaim permission. Uses same deletion priority as
    the automated task: Radarr/Sonarr first, then media server fallback.
    """
    if not (
        user.role is UserRole.ADMIN or has_permission(user, Permission.MANAGE_RECLAIM)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Manage reclaim permission required",
        )

    if not request.candidate_ids:
        return CandidateOperationQueuedResponse(
            job_id=None,
            status="noop",
            message="No candidates selected",
        )

    item_labels, item_details, item_label_total = await _get_candidate_job_labels(
        _db, request.candidate_ids
    )
    job = await queue_candidate_file_op_job(
        operation=CandidateFileOpOperation.DELETE,
        candidate_ids=request.candidate_ids,
        requested_by_user_id=user.id,
        requested_by_username=user.username,
        item_labels=item_labels,
        item_label_total=item_label_total,
        item_details=item_details,
    )
    return CandidateOperationQueuedResponse(
        job_id=job.id,
        status="queued",
        message="Candidate delete queued",
    )


@router.post("/candidates/move", response_model=CandidateOperationQueuedResponse)
async def move_candidates(
    request: MoveCandidatesRequest,
    user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
) -> CandidateOperationQueuedResponse:
    """Move specific reclaim candidates to the configured destination instead of deleting.

    Requires admin or manage_reclaim permission and move must be enabled in General Settings.
    """
    if not (
        user.role is UserRole.ADMIN or has_permission(user, Permission.MANAGE_RECLAIM)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Manage reclaim permission required",
        )

    if not request.candidate_ids:
        return CandidateOperationQueuedResponse(
            job_id=None,
            status="noop",
            message="No candidates selected",
        )

    episode_scope_result = await db.execute(
        select(ReclaimCandidate.id).where(
            ReclaimCandidate.id.in_(request.candidate_ids),
            _episode_scope_clause(ReclaimCandidate),
        )
    )
    episode_scope_ids = [row[0] for row in episode_scope_result.all()]
    if episode_scope_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Episode candidates cannot be moved yet",
        )

    item_labels, item_details, item_label_total = await _get_candidate_job_labels(
        db, request.candidate_ids
    )
    job = await queue_candidate_file_op_job(
        operation=CandidateFileOpOperation.MOVE,
        candidate_ids=request.candidate_ids,
        requested_by_user_id=user.id,
        requested_by_username=user.username,
        item_labels=item_labels,
        item_label_total=item_label_total,
        item_details=item_details,
    )
    return CandidateOperationQueuedResponse(
        job_id=job.id,
        status="queued",
        message="Candidate move queued",
    )


def _reclaim_history_query(media_type: MediaType | None, search: str | None) -> Any:
    query = select(ReclaimHistory)
    if media_type is not None:
        query = query.where(ReclaimHistory.media_type == media_type)
    if search and search.strip():
        query = query.where(ReclaimHistory.name.ilike(f"%{search.strip()}%"))
    return query


@router.get("/reclaim-history/export")
async def export_reclaim_history(
    _user: Annotated[User, Depends(require_page_access(PageAccess.HISTORY))],
    db: AsyncSession = Depends(get_db),
    media_type: MediaType | None = Query(None),
    search: str | None = Query(None, max_length=200),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
) -> Response:
    """Download every history record matching the list filters as CSV."""
    order = ReclaimHistory.created_at
    rows = (
        (
            await db.execute(
                _reclaim_history_query(media_type, search).order_by(
                    order.asc() if sort_order == "asc" else order.desc(),
                    ReclaimHistory.id.asc()
                    if sort_order == "asc"
                    else ReclaimHistory.id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return csv_response(
        f"reclaimerr-history-{datetime.now(UTC):%Y%m%d}.csv",
        [
            "Date (UTC)",
            "Title",
            "Type",
            "Action",
            "Size (GB)",
            "Approved by",
            "Path",
            "Destination",
        ],
        (
            [
                csv_datetime(row.created_at),
                row.name or "",
                row.media_type.value,
                row.action or "deleted",
                csv_gigabytes(row.size),
                row.approved_by,
                row.path or "",
                row.destination_path or "",
            ]
            for row in rows
        ),
    )


@router.get("/reclaim-history", response_model=PaginatedReclaimHistoryResponse)
async def get_reclaim_history(
    _user: Annotated[User, Depends(require_page_access(PageAccess.HISTORY))],
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    media_type: MediaType | None = Query(None),
    search: str | None = Query(None, max_length=200),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
) -> PaginatedReclaimHistoryResponse:
    """Get paginated reclaim history records."""
    base = _reclaim_history_query(media_type, search)

    count_result = await db.execute(select(func.count()).select_from(base.subquery()))
    total: int = count_result.scalar_one()

    rows_result = await db.execute(
        base.order_by(
            ReclaimHistory.created_at.asc()
            if sort_order == "asc"
            else ReclaimHistory.created_at.desc()
        )
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    rows = rows_result.scalars().all()

    items = [
        ReclaimHistoryEntry(
            id=row.id,
            approved_by=row.approved_by,
            media_type=row.media_type.value,
            tmdb_id=row.tmdb_id,
            name=row.name,
            size=row.size,
            attributes=ReclaimHistoryAttributes.model_validate(row.attributes)
            if row.attributes is not None
            else None,
            action=row.action or "deleted",
            destination_path=row.destination_path,
            created_at=to_utc_isoformat(row.created_at) or "",
        )
        for row in rows
    ]

    total_pages = (total + per_page - 1) // per_page if total else 0
    return PaginatedReclaimHistoryResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


async def _get_history_row(db: AsyncSession, history_id: int) -> ReclaimHistory:
    row = await db.get(ReclaimHistory, history_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "History record not found")
    return row


@router.get("/reclaim-history/{history_id}/re-add-options", response_model=ReAddOptions)
async def get_reclaim_history_readd_options(
    history_id: int,
    _user: Annotated[User, Depends(require_permission(Permission.MANAGE_RECLAIM))],
    db: AsyncSession = Depends(get_db),
) -> ReAddOptions:
    """Instances, root folders, and profiles a deleted title can be re-added with."""
    return await get_readd_options(db, await _get_history_row(db, history_id))


@router.post("/reclaim-history/{history_id}/re-add", response_model=ReAddResponse)
async def readd_reclaim_history_title(
    history_id: int,
    request: ReAddRequest,
    user: Annotated[User, Depends(require_permission(Permission.MANAGE_RECLAIM))],
    db: AsyncSession = Depends(get_db),
) -> ReAddResponse:
    """Add a deleted movie or series back to Radarr or Sonarr."""
    row = await _get_history_row(db, history_id)
    try:
        return await readd_title(db, row, request, username=user.username)
    except ReAddError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except Exception as exc:
        LOG.warning(f"Re-add of history record {history_id} failed: {exc}")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
