from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from backend.database.models import User
from backend.enums import (
    LeavingSoonCollectionMembership,
    LeavingSoonCollectionSort,
    MediaType,
    NotificationChannel,
    NotificationType,
    PageAccess,
    Service,
)
from backend.services.email_templates import TEMPLATE_EVENTS
from backend.user_types import (
    DEFAULT_NEW_USER_ALLOWED_PAGES,
    MEDIA_SERVERS,
    MediaServerType,
)
from backend.utils.helpers import (
    DEFAULT_LEAVING_SOON_MOVIE_TITLE,
    DEFAULT_LEAVING_SOON_SERIES_TITLE,
    MAX_LEAVING_SOON_TITLE_LENGTH,
    normalize_leaving_soon_collection_sort,
    normalize_leaving_soon_movie_title,
    normalize_leaving_soon_series_title,
)


def _validate_notification_url(url: str) -> None:
    """Basic sanity check that a notification URL has a recognizable scheme."""
    if url and "://" not in url:
        raise PydanticCustomError(
            "notification_url",
            "Notification URL must include a scheme (e.g. discord://, https://, ntfy://)",
        )


def _validate_email_address(value: str) -> None:
    """Cheap structural check for an email address.

    Deliberately not a deliverability check: this only rejects the shapes that
    could never be a recipient, and the SMTP server has the final say.
    """
    local, _, domain = value.partition("@")
    if not local or not domain or "." not in domain or any(c.isspace() for c in value):
        raise PydanticCustomError(
            "notification_email",
            "Enter a valid email address",
        )


def _validate_notification_destination(
    channel: NotificationChannel,
    url: str | None,
    target_email: str | None,
) -> tuple[str | None, str | None]:
    """Normalize a destination pair and enforce what the channel requires.

    A system email row has no URL of its own - it is built at send time from the
    instance SMTP settings - so the URL is dropped rather than validated, and
    the optional recipient override is checked instead.
    """
    cleaned_url = (url or "").strip() or None
    cleaned_email = (target_email or "").strip() or None

    if channel == NotificationChannel.SYSTEM_EMAIL:
        if cleaned_email is not None:
            _validate_email_address(cleaned_email)
        return None, cleaned_email

    if cleaned_url is None:
        raise PydanticCustomError(
            "notification_url",
            "An Apprise URL is required for this destination",
        )
    _validate_notification_url(cleaned_url)
    return cleaned_url, None


class ServiceConfigUpdate(BaseModel):
    id: int | None = None
    name: str | None = None
    service_type: Service
    base_url: str
    api_key: str | None = None  # None = keep existing key (used if frontend changes it)
    enabled: bool
    extra_settings: dict[str, Any] | None = None
    # Only media servers are eligible; at most one server may have this True.
    is_main: bool = False
    libraries: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> ServiceConfigUpdate:
        """Sanitize fields after model initialization."""
        if self.name is not None:
            self.name = self.name.strip()
        self.base_url = self.base_url.strip()
        if self.api_key is not None:
            self.api_key = self.api_key.strip() or None  # treat empty string as None
        if self.extra_settings and "external_url" in self.extra_settings:
            external_url = str(self.extra_settings["external_url"] or "").strip()
            # without a scheme the browser treats it as a path on Reclaimerr itself
            if external_url and "://" not in external_url:
                raise PydanticCustomError(
                    "external_url_invalid",
                    "External URL must include a scheme (e.g. http://192.168.1.2:8989)",
                )
            self.extra_settings["external_url"] = external_url.rstrip("/")
        settings = self.extra_settings or {}
        if "playback_history_provider" in settings:
            allowed = {"automatic", "tracearr"}
            if self.service_type == Service.PLEX:
                allowed.add("tautulli")
            elif self.service_type in {Service.JELLYFIN, Service.EMBY}:
                allowed.add("playback_reporting")
            elif self.service_type is Service.SILO:
                allowed = {"automatic", "silo"}
            if (
                self.service_type not in MEDIA_SERVERS
                or not isinstance(settings["playback_history_provider"], str)
                or settings["playback_history_provider"] not in allowed
            ):
                raise ValueError(
                    "Invalid playback history provider for this media server"
                )
        if "plex_service_config_id" in settings:
            binding = settings["plex_service_config_id"]
            if self.service_type != Service.TAUTULLI or (
                binding is not None
                and (
                    not isinstance(binding, int)
                    or isinstance(binding, bool)
                    or binding <= 0
                )
            ):
                raise ValueError("Tautulli binding must be a Plex server config ID")
        if self.is_main and self.service_type not in MEDIA_SERVERS:
            raise PydanticCustomError(
                "is_main_invalid",
                "Only Plex, Jellyfin, and Emby can be designated as the main media server",
            )
        return self


class TracearrDiscoveryRequest(BaseModel):
    """Credentials used to discover and match Tracearr media servers."""

    id: int | None = None
    base_url: str
    api_key: str | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> TracearrDiscoveryRequest:
        self.base_url = self.base_url.strip()
        if self.api_key is not None:
            self.api_key = self.api_key.strip() or None
        return self


class UpdateMediaLibrariesRequest(BaseModel):
    service_type: MediaServerType | None = None


class LibrarySelectionUpdate(BaseModel):
    id: int
    selected: bool


def default_notification_preferences() -> dict[str, dict[str, Any]]:
    """Return default notification formatting preferences."""
    return {
        NotificationType.NEW_CLEANUP_CANDIDATES.value: {
            "detail": "top_n_summary",
            "max_items": 5,
        },
        NotificationType.CLEANUP_FILES_REMOVED.value: {"detail": "standard"},
        NotificationType.REQUEST_APPROVED.value: {"detail": "standard"},
        NotificationType.REQUEST_DECLINED.value: {"detail": "standard"},
        NotificationType.ADMIN_MESSAGE.value: {"detail": "standard"},
        NotificationType.TASK_FAILURE.value: {"detail": "standard"},
        NotificationType.ADMIN_NEW_DELETE_REQUEST.value: {"detail": "standard"},
        NotificationType.ADMIN_NEW_PROTECTION_REQUEST.value: {"detail": "standard"},
        NotificationType.ADMIN_REQUEST_CANCELLED.value: {"detail": "standard"},
        NotificationType.ADMIN_DELETE_EXECUTION_FAILED.value: {"detail": "standard"},
        NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED.value: {
            "detail": "standard"
        },
        NotificationType.DELETE_REQUEST_EXECUTION_FAILED.value: {"detail": "standard"},
        NotificationType.REQUESTER_LEAVING_SOON.value: {"detail": "standard"},
        NotificationType.UPDATE_AVAILABLE.value: {"detail": "standard"},
    }


def normalize_notification_preferences(
    preferences: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Normalize and validate notification formatting preferences."""
    normalized = default_notification_preferences()
    if not isinstance(preferences, dict):
        return normalized

    cleanup_key = NotificationType.NEW_CLEANUP_CANDIDATES.value
    cleanup_raw = preferences.get(cleanup_key)
    if isinstance(cleanup_raw, dict):
        detail = str(cleanup_raw.get("detail") or "").strip().lower()
        allowed_cleanup = {"count_only", "top_n_summary", "top_n_with_reasons"} | (
            {"template"} if cleanup_key in TEMPLATE_EVENTS else set()
        )
        if detail in allowed_cleanup:
            normalized[cleanup_key]["detail"] = detail
        max_items_raw = cleanup_raw.get("max_items")
        try:
            max_items = (
                int(max_items_raw)
                if max_items_raw is not None
                else normalized[cleanup_key]["max_items"]
            )
            normalized[cleanup_key]["max_items"] = min(max(max_items, 1), 20)
        except (TypeError, ValueError):
            pass

    for notif_type in (
        NotificationType.CLEANUP_FILES_REMOVED,
        NotificationType.REQUEST_APPROVED,
        NotificationType.REQUEST_DECLINED,
        NotificationType.ADMIN_MESSAGE,
        NotificationType.TASK_FAILURE,
        NotificationType.ADMIN_NEW_DELETE_REQUEST,
        NotificationType.ADMIN_NEW_PROTECTION_REQUEST,
        NotificationType.ADMIN_REQUEST_CANCELLED,
        NotificationType.ADMIN_DELETE_EXECUTION_FAILED,
        NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
        NotificationType.DELETE_REQUEST_EXECUTION_FAILED,
        NotificationType.REQUESTER_LEAVING_SOON,
        NotificationType.UPDATE_AVAILABLE,
    ):
        key = notif_type.value
        raw = preferences.get(key)
        if not isinstance(raw, dict):
            continue
        detail = str(raw.get("detail") or "").strip().lower()
        # "template" sends the admin's custom email template, where one exists
        allowed = {"compact", "standard"} | (
            {"template"} if key in TEMPLATE_EVENTS else set()
        )
        if detail in allowed:
            normalized[key]["detail"] = detail

    return normalized


class NotificationSettingItem(BaseModel):
    """Model for creating or updating notification settings."""

    id: int | None = None  # None for new, populated for updates
    enabled: bool = True
    name: str | None = None
    channel: NotificationChannel = NotificationChannel.APPRISE
    # required for an apprise destination, always null for a system email one
    url: str | None = None
    # system email only: recipient override, else the account email is used
    target_email: str | None = None
    new_cleanup_candidates: bool = False
    cleanup_files_removed: bool = False
    request_approved: bool = False
    request_declined: bool = False
    admin_message: bool = False
    task_failure: bool = False
    admin_new_delete_request: bool = False
    admin_new_protection_request: bool = False
    admin_request_cancelled: bool = False
    admin_delete_execution_failed: bool = False
    update_available: bool = False
    delete_request_execution_succeeded: bool = False
    delete_request_execution_failed: bool = False
    requester_leaving_soon: bool = True
    preferences: dict[str, dict[str, Any]] = Field(
        default_factory=default_notification_preferences
    )
    # response only: whether this destination needs/has admin approval. Always
    # recomputed server side; a value sent by the client is ignored.
    approval: Literal["not_required", "approved", "pending", "invalid"] | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> NotificationSettingItem:
        """Sanitize and validate the destination for this channel."""
        self.url, self.target_email = _validate_notification_destination(
            self.channel, self.url, self.target_email
        )
        self.preferences = normalize_notification_preferences(self.preferences)
        return self


class RestrictedDestination(BaseModel):
    """A non-admin destination outside the built-in services, for admin review."""

    id: int
    username: str
    name: str | None
    state: Literal["approved", "pending"]
    service: str
    host: str
    redacted_url: str
    internal_host: bool
    # echoed back on approve so a URL edited mid-review cannot be approved blind
    fingerprint: str


class ApproveDestinationRequest(BaseModel):
    fingerprint: str


class NotificationTestRequest(BaseModel):
    channel: NotificationChannel = NotificationChannel.APPRISE
    url: str | None = None
    target_email: str | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> NotificationTestRequest:
        """Sanitize and validate the destination for this channel."""
        self.url, self.target_email = _validate_notification_destination(
            self.channel, self.url, self.target_email
        )
        return self


class PathMappingItem(BaseModel):
    source_prefix: str
    local_prefix: str
    service_type: Service | None = None
    service_config_id: int | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> PathMappingItem:
        self.source_prefix = self.source_prefix.strip()
        self.local_prefix = self.local_prefix.strip()
        return self


class RequesterWatchUserMapping(BaseModel):
    """Map Seerr requester identities to media server watch user keys."""

    # Which Seerr the requester belongs to. Left unset the mapping matches the
    # named user on every instance, which is what someone who exists on both
    # Seerrs under one name wants; set, it is confined to that instance.
    # "Named" is load-bearing: unset, matching runs on the username, because a
    # user id only identifies a person inside the Seerr that issued it and
    # spreading one across instances would name a different person on each.
    seerr_service_config_id: int | None = None
    seerr_user_id: int | None = None
    seerr_username: str | None = None
    media_user_key: str
    service_type: Service | None = None

    @model_validator(mode="after")
    def normalize_fields(self) -> RequesterWatchUserMapping:
        if self.seerr_username is not None:
            self.seerr_username = self.seerr_username.strip().lower() or None
        self.media_user_key = self.media_user_key.strip()
        if not self.media_user_key:
            raise PydanticCustomError(
                "requester_watch_user_mapping",
                "media_user_key is required",
            )
        if self.seerr_user_id is None and self.seerr_username is None:
            raise PydanticCustomError(
                "requester_watch_user_mapping",
                "Either seerr_user_id or seerr_username is required",
            )
        return self


class FavoritesUserLookupResponse(BaseModel):
    username: str
    has_favorites: bool
    favorites_count: int
    source_count: int
    sources: list[str] = Field(default_factory=list)


class WatchUserLookupResponse(BaseModel):
    user_key: str
    user_key_normalized: str
    source_services: list[Service] = Field(default_factory=list)
    # The account's other recorded names -- provider ids, emails, a Tracearr
    # identity. Shown as secondary text and searchable, but never their own row.
    aliases: list[str] = Field(default_factory=list)


class FavoritesMediaEntryResponse(BaseModel):
    media_type: MediaType
    tmdb_id: int
    title: str
    year: int | None = None
    poster_url: str | None = None
    favorite_user_count: int
    favorite_users: list[str] = Field(default_factory=list)
    is_missing_metadata: bool = False


class PaginatedFavoritesMediaResponse(BaseModel):
    items: list[FavoritesMediaEntryResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class GeneralSettingsResponse(BaseModel):
    worker_poll_min_seconds: float | None = None
    worker_poll_max_seconds: float | None = None

    # path mappings for resolving media-server paths to local paths
    path_mappings: list[PathMappingItem] = Field(default_factory=list)

    # move destinations
    move_destination_movies: str | None = None
    move_destination_series: str | None = None

    # deletion routing
    active_playback_protection_enabled: bool = True
    playback_unavailable_protection_enabled: bool = True
    media_server_fallback_enabled: bool = True
    default_arr_delete_behavior: Literal[
        "unmonitor", "unmonitor_only", "remove_if_empty"
    ] = "unmonitor"
    add_arr_import_exclusions_on_delete: bool = True
    auto_delete_movie_delay_days: int = Field(default=14, ge=0, le=3650)
    auto_delete_series_delay_days: int = Field(default=7, ge=0, le=3650)
    delete_request_grace_period_days: int = Field(default=0, ge=0, le=3650)
    application_url: str | None = None

    # minimum playback event duration (seconds) before it counts as activity
    playback_movie_min_seconds: int = Field(default=15, ge=0, le=3600)
    playback_episode_min_seconds: int = Field(default=7, ge=0, le=3600)

    # scheduled database backups kept in <data_dir>/backups
    database_backup_retention: int = Field(default=4, ge=1, le=100)
    # warn Seerr requesters this many days before automatic deletion; 0 is off
    requester_warning_days: int = Field(default=7, ge=0, le=90)

    # favorites
    favorites_ignore_enabled: bool = False
    favorites_protect_all_users: bool = False
    favorites_usernames: list[str] = Field(default_factory=list)
    requester_watch_user_mappings: list[RequesterWatchUserMapping] = Field(
        default_factory=list
    )
    requester_watch_ignore_request_date: bool = False
    default_allowed_pages: list[PageAccess] = Field(
        default_factory=lambda: [
            PageAccess(page) for page in DEFAULT_NEW_USER_ALLOWED_PAGES
        ]
    )
    leaving_soon_enabled: bool = False
    leaving_soon_movie_collection_title: str = Field(
        default=DEFAULT_LEAVING_SOON_MOVIE_TITLE,
        max_length=MAX_LEAVING_SOON_TITLE_LENGTH,
    )
    leaving_soon_series_collection_title: str = Field(
        default=DEFAULT_LEAVING_SOON_SERIES_TITLE,
        max_length=MAX_LEAVING_SOON_TITLE_LENGTH,
    )
    leaving_soon_collection_membership: LeavingSoonCollectionMembership = (
        LeavingSoonCollectionMembership.ALL_CANDIDATES
    )
    leaving_soon_collection_sort: LeavingSoonCollectionSort = (
        LeavingSoonCollectionSort.DEFAULT
    )
    leaving_soon_visible_on_recommended: bool = False
    leaving_soon_visible_on_home: bool = False
    leaving_soon_emby_home_enabled: bool = False
    # read-only here: stored filenames served from /static/collection-posters.
    # The poster/thumb upload and delete endpoints own these; the general
    # settings PUT ignores whatever a client sends so a stale body cannot clear
    # an image.
    leaving_soon_movie_poster_path: str | None = None
    leaving_soon_series_poster_path: str | None = None
    leaving_soon_movie_thumb_path: str | None = None
    leaving_soon_series_thumb_path: str | None = None

    # metadata (only updated on PUT, not required on GET)
    updated_at: datetime | None = None
    updated_by: User | None = None

    @field_validator("worker_poll_min_seconds", "worker_poll_max_seconds")
    @classmethod
    def validate_worker_poll_seconds(cls, v: float | None) -> float | None:
        if v is None:
            return None
        if v <= 0:
            raise PydanticCustomError(
                "worker_poll_seconds",
                "Worker polling values must be greater than 0",
            )
        if v > 60:
            raise PydanticCustomError(
                "worker_poll_seconds",
                "Worker polling values cannot exceed 60 seconds",
            )
        return float(v)

    @model_validator(mode="after")
    def validate_worker_poll_range(self) -> GeneralSettingsResponse:
        if (
            self.worker_poll_min_seconds is not None
            and self.worker_poll_max_seconds is not None
            and self.worker_poll_min_seconds > self.worker_poll_max_seconds
        ):
            raise PydanticCustomError(
                "worker_poll_range",
                "Worker poll min seconds cannot be greater than worker poll max seconds",
            )
        return self

    @model_validator(mode="after")
    def normalize_usernames(self) -> GeneralSettingsResponse:
        """Normalize usernames in favorites_usernames."""
        normalized_usernames: list[str] = []
        seen: set[str] = set()
        for raw in self.favorites_usernames:
            value = str(raw).strip().lower()
            if not value or value in seen:
                continue
            seen.add(value)
            normalized_usernames.append(value)
        self.favorites_usernames = normalized_usernames
        return self

    @model_validator(mode="after")
    def normalize_leaving_soon_titles(self) -> GeneralSettingsResponse:
        """Normalize both managed collection titles and keep them distinct.

        Jellyfin and Emby collections are global, so two managed collections
        sharing a name would resolve to the same BoxSet and each sync half
        would strip out the other half's items.
        """
        self.leaving_soon_movie_collection_title = normalize_leaving_soon_movie_title(
            self.leaving_soon_movie_collection_title
        )
        self.leaving_soon_series_collection_title = normalize_leaving_soon_series_title(
            self.leaving_soon_series_collection_title
        )
        if (
            self.leaving_soon_movie_collection_title.casefold()
            == self.leaving_soon_series_collection_title.casefold()
        ):
            raise PydanticCustomError(
                "leaving_soon_collection_titles",
                "Leaving Soon movie and series collection titles must be different",
            )
        return self

    @field_validator("leaving_soon_collection_sort", mode="before")
    @classmethod
    def coerce_leaving_soon_collection_sort(
        cls, value: object
    ) -> LeavingSoonCollectionSort:
        """Coerce an unknown or blank collection sort back to the default.

        Runs before enum parsing so a value this build does not recognize -
        a row written by a newer version, or hand-edited - degrades to leaving
        the collection ordering untouched instead of failing the whole settings
        read with a validation error.
        """
        return normalize_leaving_soon_collection_sort(value)

    @model_validator(mode="after")
    def normalize_requester_watch_user_mappings(self) -> GeneralSettingsResponse:
        """Normalize and dedupe requester watch user mappings."""
        deduped: list[RequesterWatchUserMapping] = []
        seen: set[tuple[int | None, int | None, str | None, str, Service | None]] = (
            set()
        )
        for mapping in self.requester_watch_user_mappings:
            key = (
                mapping.seerr_service_config_id,
                mapping.seerr_user_id,
                mapping.seerr_username,
                mapping.media_user_key.strip().lower(),
                mapping.service_type,
            )
            if key in seen:
                continue
            seen.add(key)
            deduped.append(mapping)
        self.requester_watch_user_mappings = deduped
        return self

    @model_validator(mode="after")
    def normalize_default_allowed_pages(self) -> GeneralSettingsResponse:
        self.default_allowed_pages = list(dict.fromkeys(self.default_allowed_pages))
        if not self.default_allowed_pages:
            raise PydanticCustomError(
                "default_allowed_pages",
                "At least one default page must be selected",
            )
        return self

    @model_validator(mode="after")
    def normalize_application_url(self) -> GeneralSettingsResponse:
        value = self.application_url
        if value is None:
            return self

        normalized = value.strip().rstrip("/")
        if not normalized:
            self.application_url = None
            return self

        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise PydanticCustomError(
                "application_url",
                "Application URL must be an absolute http:// or https:// URL",
            )

        self.application_url = normalized
        return self

    model_config = ConfigDict(from_attributes=True)


class OIDCSettingsResponse(BaseModel):
    media_login_configured: bool = False
    local_recovery_active: bool = False
    enabled: bool = False
    allow_local_login: bool = True
    allow_media_login: bool = True
    allow_sso_login: bool = True
    sso_tab_label: str = Field(default="", max_length=16)
    sso_button_label: str = Field(default="", max_length=64)
    issuer_url: str = ""
    client_id: str = ""
    scopes: str = "openid profile email"
    email_claim: str = "email"
    token_endpoint_auth_method: Literal["client_secret_basic", "client_secret_post"] = (
        "client_secret_basic"
    )
    redirect_uri_override: str | None = None
    client_secret_configured: bool = False
    updated_at: datetime | None = None
    updated_by: User | None = None

    @field_validator("sso_tab_label", "sso_button_label", mode="before")
    @classmethod
    def normalize_sso_labels(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def sanitize_fields(self) -> OIDCSettingsResponse:
        self.issuer_url = self.issuer_url.strip().rstrip("/")
        self.client_id = self.client_id.strip()
        self.scopes = " ".join(self.scopes.split()) or "openid profile email"
        self.email_claim = self.email_claim.strip() or "email"
        self.redirect_uri_override = (
            self.redirect_uri_override.strip()
            if self.redirect_uri_override is not None
            else None
        ) or None
        return self


class OIDCSettingsUpdate(BaseModel):
    enabled: bool = False
    allow_local_login: bool = True
    allow_media_login: bool = True
    allow_sso_login: bool = True
    sso_tab_label: str = Field(default="", max_length=16)
    sso_button_label: str = Field(default="", max_length=64)
    issuer_url: str = ""
    client_id: str = ""
    client_secret: str | None = None  # None = keep existing secret
    scopes: str = "openid profile email"
    email_claim: str = "email"
    token_endpoint_auth_method: Literal["client_secret_basic", "client_secret_post"] = (
        "client_secret_basic"
    )
    redirect_uri_override: str | None = None

    @field_validator("sso_tab_label", "sso_button_label", mode="before")
    @classmethod
    def normalize_sso_labels(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def sanitize_fields(self) -> OIDCSettingsUpdate:
        self.issuer_url = self.issuer_url.strip().rstrip("/")
        self.client_id = self.client_id.strip()
        self.client_secret = (
            self.client_secret.strip() if self.client_secret is not None else None
        ) or None
        self.scopes = " ".join(self.scopes.split()) or "openid profile email"
        self.email_claim = self.email_claim.strip() or "email"
        self.redirect_uri_override = (
            self.redirect_uri_override.strip()
            if self.redirect_uri_override is not None
            else None
        ) or None
        return self


class OIDCTestResponse(BaseModel):
    success: bool
    issuer: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    jwks_uri: str | None = None
    userinfo_endpoint: str | None = None


class SMTPSettingsResponse(BaseModel):
    """Instance SMTP configuration, never carrying the password itself."""

    enabled: bool = False
    host: str = ""
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "insecure"] = "starttls"
    username: str = ""
    from_address: str = ""
    from_name: str = "Reclaimerr"
    reply_to: str | None = None
    password_configured: bool = False
    updated_at: datetime | None = None
    # only set by a save that switched email on: destinations created for
    # existing users as a result
    auto_enabled_users: int = 0


class SMTPSettingsUpdate(BaseModel):
    enabled: bool = False
    host: str = ""
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "insecure"] = "starttls"
    username: str = ""
    password: str | None = None  # None = keep existing password
    from_address: str = ""
    from_name: str = "Reclaimerr"
    reply_to: str | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> SMTPSettingsUpdate:
        self.host = self.host.strip()
        self.username = self.username.strip()
        self.password = (
            self.password.strip() if self.password is not None else None
        ) or None
        self.from_address = self.from_address.strip()
        self.from_name = self.from_name.strip() or "Reclaimerr"
        self.reply_to = (
            self.reply_to.strip() if self.reply_to is not None else None
        ) or None

        # Only validate addresses that were actually supplied; a disabled,
        # half-filled row is a legitimate saved draft.
        if self.from_address:
            _validate_email_address(self.from_address)
        if self.reply_to:
            _validate_email_address(self.reply_to)
        return self


class SMTPTestRequest(BaseModel):
    """Test the supplied settings without saving them."""

    settings: SMTPSettingsUpdate
    # defaults to the requesting admin's own account email
    to: str | None = None

    @model_validator(mode="after")
    def sanitize_fields(self) -> SMTPTestRequest:
        self.to = (self.to.strip() if self.to is not None else None) or None
        if self.to:
            _validate_email_address(self.to)
        return self


class SMTPCoverageResponse(BaseModel):
    """How many users the instance could email, for the bulk enable control."""

    total_users: int = 0
    with_email: int = 0
    already_enabled: int = 0
    eligible: int = 0


class SMTPEnableAllResponse(BaseModel):
    created: int = 0
    skipped_no_email: int = 0


class NotificationEmailStatus(BaseModel):
    """Whether the signed-in user can add a system email destination."""

    available: bool = False
    account_email: str | None = None
    already_configured: bool = False
    # events an admin has written an email template for; a destination can
    # choose "Template" for these
    template_events: list[str] = Field(default_factory=list)
    # events that can have a template at all
    template_event_types: list[str] = Field(default_factory=list)
    # events an admin sends to every Email destination, whatever its dropdown says
    template_everyone: list[str] = Field(default_factory=list)


class DatabaseBackupInfo(BaseModel):
    name: str
    size_bytes: int
    created_at: datetime


class DatabaseBackupList(BaseModel):
    directory: str
    backups: list[DatabaseBackupInfo]
    # a restore is staged and will be applied on the next start
    restore_pending: bool = False
