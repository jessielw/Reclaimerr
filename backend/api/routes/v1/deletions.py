from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.routes import delete_requests
from backend.core.api_tokens import (
    API_TOKEN_DELETE_REQUESTS_CREATE_SCOPE,
    API_TOKEN_DELETE_REQUESTS_MANAGE_SCOPE,
    API_TOKEN_DELETE_REQUESTS_READ_SCOPE,
    API_TOKEN_SCHEDULED_DELETIONS_MANAGE_SCOPE,
    API_TOKEN_SCHEDULED_DELETIONS_READ_SCOPE,
    ApiPrincipal,
    get_api_principal,
    require_api_scope,
)
from backend.core.auth import get_acting_user
from backend.core.logger import LOG
from backend.core.media_locator import resolve_media_locator
from backend.core.utils.filesystem import path_tail
from backend.database import get_db
from backend.database.models import (
    MediaUserIdentity,
    Movie,
    MovieVersion,
    ScheduledDeletion,
    Series,
    SeriesServiceRef,
    SupplementalMediaMatch,
    User,
)
from backend.enums import MediaType, ProtectionRequestStatus
from backend.models.api_v1.common import total_pages
from backend.models.api_v1.deletions import (
    ApprovalOptionsResponse,
    CancelScheduleResponse,
    DeleteRequestListResponse,
    ExternalDeleteRequestCreate,
    ExternalDeleteRequestCreated,
    ExternalScheduledDeletionResponse,
    ScheduledDeletionListResponse,
    ScheduledDeletionTarget,
)
from backend.models.requests import (
    ApproveDeleteRequest,
    CreateDeleteRequest,
    DeleteRequestResponse,
    ReviewDeleteRequest,
)
from backend.models.scheduled_deletions import (
    RescheduleDeletionRequest,
    ScheduledDeletionResponse,
    ScheduleMediaRequest,
)
from backend.services import delete_request_workflow, schedule_workflow
from backend.services.deletion_actor import DeletionActor
from backend.services.media_identity import load_media_identity_ownership
from backend.services.scheduled_deletions import (
    ACTIVE_SCHEDULE_STATES,
    schedule_response,
    schedule_responses,
)

router = APIRouter()
request_router = APIRouter(prefix="/delete-requests", tags=["v1:delete-requests"])
schedule_router = APIRouter(
    prefix="/scheduled-deletions", tags=["v1:scheduled-deletions"]
)

Db = Annotated[AsyncSession, Depends(get_db)]


async def _actor(
    http: Request, principal: ApiPrincipal, db: AsyncSession
) -> DeletionActor:
    """Record the user behind an integration's call, when it names one."""
    user = await get_acting_user(http, db)
    if user is None:
        return DeletionActor.from_token(principal)
    return DeletionActor.from_token_for_user(principal, user)


ReadRequests = Annotated[
    ApiPrincipal, Depends(require_api_scope(API_TOKEN_DELETE_REQUESTS_READ_SCOPE))
]
CreateRequests = Annotated[
    ApiPrincipal, Depends(require_api_scope(API_TOKEN_DELETE_REQUESTS_CREATE_SCOPE))
]
ManageRequests = Annotated[
    ApiPrincipal, Depends(require_api_scope(API_TOKEN_DELETE_REQUESTS_MANAGE_SCOPE))
]
ReadSchedules = Annotated[
    ApiPrincipal, Depends(require_api_scope(API_TOKEN_SCHEDULED_DELETIONS_READ_SCOPE))
]
ManageManualSchedules = Annotated[
    ApiPrincipal, Depends(require_api_scope(API_TOKEN_SCHEDULED_DELETIONS_MANAGE_SCOPE))
]
Page = Annotated[int, Query(ge=1)]
PerPage = Annotated[int, Query(ge=1, le=200)]


@request_router.get("")
async def list_delete_requests(
    _principal: ReadRequests,
    db: Db,
    page: Page = 1,
    per_page: PerPage = 50,
    status_filter: Annotated[
        ProtectionRequestStatus | None, Query(alias="status")
    ] = None,
) -> DeleteRequestListResponse:
    items, total = await delete_request_workflow.list_requests(
        db, status_filter, offset=(page - 1) * per_page, limit=per_page
    )
    return DeleteRequestListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages(total, per_page),
    )


async def _resolve_source_item(
    db: AsyncSession, request: ExternalDeleteRequestCreate
) -> tuple[int, int | None]:
    """Find (media_id, movie_version_id) for a media server item, from stored refs."""
    requester = request.requester
    service = requester.source_service
    config_id = requester.source_service_config_id
    if config_id is None:
        # Item IDs only mean something on one server, so take the server the
        # requester's account lives on (the same links the caller matched).
        config_ids = (
            await db.scalars(
                select(MediaUserIdentity.source_service_config_id)
                .join(User, MediaUserIdentity.user_id == User.id)
                .where(
                    MediaUserIdentity.source_service == service,
                    MediaUserIdentity.source_user_id == requester.source_user_id,
                )
                .distinct()
            )
        ).all()
        if len(config_ids) != 1:
            raise HTTPException(
                409,
                "This media identity is linked on several servers; "
                "send source_service_config_id",
            )
        config_id = config_ids[0]
    ownership = await load_media_identity_ownership(db)
    # movie versions and series refs hold the main server's item IDs
    use_main = ownership.owns_media_rows(service, config_id)
    # season and episode matches must never select a whole series
    query = select(SupplementalMediaMatch).where(
        SupplementalMediaMatch.source_service == service,
        SupplementalMediaMatch.source_item_id == request.source_item_id,
        SupplementalMediaMatch.media_type == request.media_type,
        SupplementalMediaMatch.season_id.is_(None),
        SupplementalMediaMatch.episode_id.is_(None),
    )
    query = query.where(SupplementalMediaMatch.source_service_config_id == config_id)
    linked = (await db.scalars(query)).all()

    not_found = HTTPException(404, "Media server item not found in the synced catalog")
    # title ID -> the movie versions behind the item (stays empty for series)
    found: dict[int, set[int]] = {}
    if request.media_type is MediaType.MOVIE:
        live = select(MovieVersion).join(Movie).where(Movie.removed_at.is_(None))
        if use_main:
            for version in await db.scalars(
                live.where(
                    MovieVersion.service == service,
                    MovieVersion.service_item_id == request.source_item_id,
                )
            ):
                found.setdefault(version.movie_id, set()).add(version.id)
        for match in linked:
            versions = await db.scalars(
                live.where(MovieVersion.movie_id == match.movie_id)
            )
            same_file = [v for v in versions if path_tail(v.path, 2) == match.path_tail]
            # never fall through to another server's title under the same ID
            if not match.path_tail or len(same_file) != 1:
                raise not_found
            found.setdefault(same_file[0].movie_id, set()).add(same_file[0].id)
    else:
        refs = select(SeriesServiceRef).join(Series).where(Series.removed_at.is_(None))
        if use_main:
            for ref in await db.scalars(
                refs.where(
                    SeriesServiceRef.service == service,
                    SeriesServiceRef.service_id == request.source_item_id,
                )
            ):
                found[ref.series_id] = set()
        for match in linked:
            # Linked sync falls back to the TMDB ID, which another show can share
            # (and be missing from the catalog), so require the same folder.
            same_folder = [
                ref.series_id
                for ref in await db.scalars(
                    refs.where(SeriesServiceRef.series_id == match.series_id)
                )
                if path_tail(ref.path, 1) == match.path_tail
            ]
            if not match.path_tail or not same_folder:
                raise not_found
            found[same_folder[0]] = set()

    if not found:
        raise not_found
    if len(found) > 1:
        raise HTTPException(409, "This item ID matches multiple titles")
    [(media_id, version_ids)] = found.items()
    version_id = request.movie_version_id
    if request.media_type is MediaType.SERIES:
        return media_id, version_id  # the create handler rejects a version here
    if version_id is not None:
        if version_id not in version_ids:
            raise HTTPException(422, "movie_version_id does not belong to this item")
        return media_id, version_id
    every_version = await db.scalars(
        select(MovieVersion.id).where(MovieVersion.movie_id == media_id)
    )
    if len(version_ids) > 1 and version_ids != set(every_version):
        raise HTTPException(409, "This item has several versions; choose one")
    return media_id, next(iter(version_ids)) if len(version_ids) == 1 else None


@request_router.post("", status_code=201)
async def create_delete_request(
    request: ExternalDeleteRequestCreate, principal: CreateRequests, db: Db
) -> ExternalDeleteRequestCreated:
    """File a pending request for the user linked to a media server account."""
    requester = request.requester
    query = (
        select(User)
        .join(MediaUserIdentity, MediaUserIdentity.user_id == User.id)
        .filter_by(**requester.model_dump(exclude_none=True))
    )
    # unique(): one account may be linked to this identity on several servers
    users = (await db.scalars(query)).unique().all()
    if not users:
        raise HTTPException(404, "No user is linked to this media identity")
    if len(users) > 1:
        raise HTTPException(
            409,
            "This media identity matches several users; send source_service_config_id",
        )
    user = users[0]
    if not user.is_active:
        raise HTTPException(403, "User account is disabled")
    if request.source_item_id is None:
        media_id = (await resolve_media_locator(db, request)).id
        movie_version_id = request.movie_version_id
    else:
        media_id, movie_version_id = await _resolve_source_item(db, request)
    # The web UI's handler checks the request permission and every media rule. It
    # only ever creates pending requests, even for users who can auto-approve.
    created = await delete_requests.create_delete_request(
        CreateDeleteRequest(
            media_type=request.media_type,
            media_id=media_id,
            movie_version_id=movie_version_id,
            season_id=request.season_id,
            episode_id=request.episode_id,
            reason=request.reason,
        ),
        user,
        db,
    )
    LOG.info(
        f"API token {principal.name!r} (ID {principal.token_id}) filed delete "
        f"request {created.id} for user ID {user.id}"
    )
    return ExternalDeleteRequestCreated.model_validate(created, from_attributes=True)


@request_router.get("/approval-options")
async def get_approval_options(
    _principal: ReadRequests, db: Db
) -> ApprovalOptionsResponse:
    return ApprovalOptionsResponse(**await delete_request_workflow.approval_options(db))


@request_router.get("/{request_id}")
async def get_delete_request(
    request_id: int, _principal: ReadRequests, db: Db
) -> DeleteRequestResponse:
    return await delete_request_workflow.get_request(db, request_id)


@request_router.post("/{request_id}/approve")
async def approve_delete_request(
    request_id: int,
    review: ApproveDeleteRequest,
    http: Request,
    principal: ManageRequests,
    db: Db,
) -> DeleteRequestResponse:
    return await delete_request_workflow.approve_request(
        db, request_id, review, await _actor(http, principal, db)
    )


@request_router.post("/{request_id}/deny")
async def deny_delete_request(
    request_id: int,
    review: ReviewDeleteRequest,
    http: Request,
    principal: ManageRequests,
    db: Db,
) -> DeleteRequestResponse:
    return await delete_request_workflow.deny_request(
        db, request_id, review, await _actor(http, principal, db)
    )


@request_router.post("/{request_id}/retry")
async def retry_delete_request(
    request_id: int, http: Request, principal: ManageRequests, db: Db
) -> DeleteRequestResponse:
    return await delete_request_workflow.retry_request(
        db, request_id, await _actor(http, principal, db)
    )


async def _require_schedule_manager(
    principal: Annotated[ApiPrincipal, Depends(get_api_principal)],
) -> ApiPrincipal:
    if not (
        principal.has_scope(API_TOKEN_SCHEDULED_DELETIONS_MANAGE_SCOPE)
        or principal.has_scope(API_TOKEN_DELETE_REQUESTS_MANAGE_SCOPE)
    ):
        raise HTTPException(403, "API token requires a deletion management scope")
    return principal


ManageSchedules = Annotated[ApiPrincipal, Depends(_require_schedule_manager)]


def _schedule_summary(
    schedule: ScheduledDeletionResponse,
) -> ExternalScheduledDeletionResponse:
    return ExternalScheduledDeletionResponse(
        id=schedule.id,
        scheduled_at=schedule.scheduled_at,
        state=schedule.state,
        delete_request_id=schedule.delete_request_id,
        target=ScheduledDeletionTarget.model_validate(schedule.target),
        created_by_username=schedule.created_by_username,
        created_by_api_token_id=schedule.created_by_api_token_id,
        last_error=schedule.last_error,
    )


@schedule_router.get("")
async def list_scheduled_deletions(
    _principal: ReadSchedules,
    db: Db,
    page: Page = 1,
    per_page: PerPage = 50,
    active_only: bool = True,
) -> ScheduledDeletionListResponse:
    query = select(ScheduledDeletion)
    if active_only:
        query = query.where(ScheduledDeletion.state.in_(ACTIVE_SCHEDULE_STATES))
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await db.scalars(
        query.order_by(ScheduledDeletion.scheduled_at, ScheduledDeletion.id)
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    items = [
        _schedule_summary(response)
        for response in await schedule_responses(db, rows.all())
    ]
    return ScheduledDeletionListResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages(total, per_page),
    )


@schedule_router.get("/{schedule_id}")
async def get_scheduled_deletion(
    schedule_id: int, _principal: ReadSchedules, db: Db
) -> ExternalScheduledDeletionResponse:
    row = await db.get(ScheduledDeletion, schedule_id)
    if row is None:
        raise HTTPException(404, "Scheduled deletion not found")
    return _schedule_summary(await schedule_response(db, row))


@schedule_router.post("", status_code=201)
async def create_scheduled_deletion(
    request: ScheduleMediaRequest,
    http: Request,
    principal: ManageManualSchedules,
    db: Db,
) -> ExternalScheduledDeletionResponse:
    schedule = await schedule_workflow.create_media_schedule(
        db, await _actor(http, principal, db), request
    )
    return _schedule_summary(schedule)


@schedule_router.post("/{schedule_id}/reschedule")
async def reschedule_deletion(
    schedule_id: int,
    request: RescheduleDeletionRequest,
    http: Request,
    principal: ManageSchedules,
    db: Db,
) -> ExternalScheduledDeletionResponse:
    schedule = await schedule_workflow.reschedule_schedule(
        db,
        schedule_id,
        request,
        principal,
        actor=await _actor(http, principal, db),
    )
    return _schedule_summary(schedule)


@schedule_router.post("/{schedule_id}/cancel")
async def cancel_deletion(
    schedule_id: int, principal: ManageSchedules, db: Db
) -> CancelScheduleResponse:
    return CancelScheduleResponse(
        **await schedule_workflow.cancel_schedule(db, schedule_id, principal)
    )


router.include_router(request_router)
router.include_router(schedule_router)
