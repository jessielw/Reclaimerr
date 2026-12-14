from datetime import datetime
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, Field, model_validator

from backend.enums import MediaType, ProtectionRequestStatus, Service
from backend.models.media_identity import MediaServerItem
from backend.models.media_locator import MediaLocator
from backend.models.requests import DeleteRequestResponse


# the largest value the database's integer columns hold
MAX_DB_INT = 2147483647


class DeleteRequestRequester(BaseModel):
    """The media server account asking, as linked to a local user."""

    source_service: Service
    source_service_config_id: int | None = Field(default=None, ge=1, le=MAX_DB_INT)
    source_user_id: str = Field(min_length=1, max_length=255)


class ExternalDeleteRequestCreate(MediaLocator):
    locator_fields: ClassVar[tuple[str, ...]] = (
        "source_item_id",
        *MediaLocator.locator_fields,
    )

    movie_version_id: int | None = Field(default=None, ge=1, le=MAX_DB_INT)
    season_id: int | None = Field(default=None, ge=1, le=MAX_DB_INT)
    episode_id: int | None = Field(default=None, ge=1, le=MAX_DB_INT)
    reason: str | None = Field(default=None, max_length=1000)
    requester: DeleteRequestRequester
    # the requester's media server item ID, instead of a locator
    source_item_id: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_source_item_id(self) -> Self:
        if self.source_item_id is not None and (
            self.season_id is not None or self.episode_id is not None
        ):
            raise ValueError("source_item_id selects a whole title, not a part of it")
        return self


class ExternalDeleteRequestCreated(BaseModel):
    """No requester details: a create-only token must not read accounts."""

    id: int
    status: ProtectionRequestStatus
    media_type: MediaType
    media_id: int
    target_scope: str | None
    movie_version_id: int | None
    season_id: int | None
    episode_id: int | None
    media_title: str
    created_at: str


class DeleteRequestListResponse(BaseModel):
    items: list[DeleteRequestResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class ApprovalOptionsResponse(BaseModel):
    delete_request_grace_period_days: int


class ScheduledDeletionTarget(BaseModel):
    media_type: MediaType
    media_id: int
    media_server_items: list[MediaServerItem] = Field(default_factory=list)
    scope: Literal["movie", "version", "series", "season", "episode"]
    title: str
    year: int | None
    tmdb_id: int
    movie_version_id: int | None = None
    season_id: int | None = None
    episode_id: int | None = None
    season_number: int | None = None
    episode_number: int | None = None
    # Series only: the Sonarr instances the schedule is limited to; null means every copy.
    arr_config_ids: list[int] | None = None
    estimated_space_bytes: int | None = None
    operation: Literal["delete", "move"]


class ExternalScheduledDeletionResponse(BaseModel):
    id: int
    scheduled_at: datetime
    state: str
    delete_request_id: int | None
    target: ScheduledDeletionTarget
    created_by_username: str
    created_by_api_token_id: int | None
    last_error: str | None


class ScheduledDeletionListResponse(BaseModel):
    items: list[ExternalScheduledDeletionResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class CancelScheduleResponse(BaseModel):
    message: str
