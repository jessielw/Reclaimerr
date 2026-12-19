import re
from datetime import datetime
from typing import Any, Literal

from email_validator import EmailNotValidError, validate_email
from pydantic import (
    BaseModel,
    EmailStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from backend.enums import PageAccess, Permission, UserRole

PASSWORD_REGEX = re.compile(r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[\W_]).{8,64}$")
NAME_REGEX = re.compile(r"^[a-zA-Z0-9_-]+$")


class UsernameMixin:
    @classmethod
    def validate_username(cls, v: str) -> str:
        MIN_LEN = 5
        MAX_LEN = 32
        stripped = v.strip()
        user_len = len(stripped)
        if user_len < MIN_LEN or user_len > MAX_LEN:
            raise PydanticCustomError(
                "username_length",
                "Username must be between {min_len} and {max_len} characters long",
                {"min_len": MIN_LEN, "max_len": MAX_LEN},
            )
        if not re.match(NAME_REGEX, stripped):
            raise PydanticCustomError(
                "username_format",
                "Username can only contain letters, numbers, underscores, and hyphens",
            )
        return stripped

    @classmethod
    def validate_email(cls, v: str) -> str:
        stripped = v.strip()
        try:
            email_info = validate_email(stripped, check_deliverability=False)
            return email_info.normalized
        except EmailNotValidError as e:
            raise PydanticCustomError(
                "email_invalid",
                "Invalid email address: {error}",
                {"error": str(e)},
            ) from e


class DisplayNameMixin:
    @classmethod
    def validate_display_name(cls, v: str | None) -> str | None:
        if v is None:
            return v
        stripped = v.strip()
        if not stripped:
            return None
        MIN_LEN = 3
        MAX_LEN = 32
        name_len = len(stripped)
        if name_len < MIN_LEN or name_len > MAX_LEN:
            raise PydanticCustomError(
                "display_name_length",
                "Display name must be between {min_len} and {max_len} characters long",
                {"min_len": MIN_LEN, "max_len": MAX_LEN},
            )
        return stripped


class PasswordValidationMixin:
    @classmethod
    def validate_password(cls, v: str) -> str:
        pw_stripped = v.strip()
        MIN_LEN = 3
        MAX_LEN = 64
        pw_len = len(pw_stripped)
        if pw_len < MIN_LEN or pw_len > MAX_LEN:
            raise PydanticCustomError(
                "password_length",
                "Password must be between {min_len} and {max_len} characters long",
                {"min_len": MIN_LEN, "max_len": MAX_LEN},
            )
        # if not re.match(PASSWORD_REGEX, pw_stripped):
        #     raise PydanticCustomError(
        #         "password_complexity",
        #         "Password must contain at least one lowercase letter, one uppercase letter, one digit, "
        #         "and one special character",
        #     )
        return pw_stripped


class LoginRequest(BaseModel, UsernameMixin, PasswordValidationMixin):
    username: str
    password: str

    @field_validator("username")
    @classmethod
    def username_validation(cls, v: str) -> str:
        if "@" in v:
            return cls.validate_email(v)
        return cls.validate_username(v)

    @field_validator("password")
    @classmethod
    def password_validation(cls, v: str) -> str:
        return cls.validate_password(v)


class UserInfo(BaseModel, UsernameMixin, DisplayNameMixin):
    id: int
    username: str
    display_name: str | None
    email: EmailStr | None
    date_format: Literal["mdy", "dmy", "iso"] = "mdy"
    avatar_path: str | None
    role: UserRole
    permissions: list[Permission] = []
    allowed_pages: list[PageAccess] | None = None
    created_at: datetime
    last_login_at: datetime | None = None
    has_local_password: bool
    require_password_change: bool

    @field_validator("username")
    @classmethod
    def username_validation(cls, v: str) -> str:
        return cls.validate_username(v)

    @field_validator("display_name")
    @classmethod
    def display_name_validation(cls, v: str | None) -> str | None:
        return cls.validate_display_name(v)

    @field_validator("email", mode="before")
    @classmethod
    def empty_email_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("permissions", mode="before")
    @classmethod
    def coerce_permissions(
        cls, value: list[Permission] | list[str] | tuple[str, ...] | None
    ) -> list[Permission]:
        """Coerce raw DB permission strings to Permission enums."""
        if not value:
            return []

        parsed: list[Permission] = []
        for perm in value:
            if isinstance(perm, Permission):
                parsed.append(perm)
                continue
            try:
                parsed.append(Permission(perm))
            except ValueError:
                continue
        return parsed

    @field_validator("allowed_pages", mode="before")
    @classmethod
    def coerce_allowed_pages(
        cls, value: list[PageAccess] | list[str] | tuple[str, ...] | None
    ) -> list[PageAccess] | None:
        """Coerce raw DB page-access strings to PageAccess enums."""
        if value is None:
            return None

        parsed: list[PageAccess] = []
        for page in value:
            if isinstance(page, PageAccess):
                parsed.append(page)
                continue
            try:
                parsed.append(PageAccess(page))
            except ValueError:
                continue
        return list(dict.fromkeys(parsed))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def avatar_url(self) -> str | None:
        """Generate full URL for avatar if avatar_path exists."""
        if self.avatar_path:
            return f"/avatars/{self.avatar_path}"
        return None

    @classmethod
    def from_user(cls, user: Any) -> "UserInfo":
        """Build UserInfo from DB user-like objects with string permissions."""
        return cls(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            email=user.email,
            date_format=getattr(user, "date_format", "mdy"),
            avatar_path=user.avatar_path,
            role=user.role,
            permissions=cls.coerce_permissions(user.permissions),
            allowed_pages=cls.coerce_allowed_pages(
                getattr(user, "allowed_pages", None)
            ),
            created_at=user.created_at,
            last_login_at=getattr(user, "last_login_at", None),
            has_local_password=bool(user.password_hash),
            require_password_change=user.require_password_change or False,
        )


class CurrentUserInfo(UserInfo):
    """UserInfo plus how the current request was authenticated.

    Session-scoped, so it is used only by GET /api/account/me. UserInfo itself
    stays unchanged for login and the admin user list, where these fields would
    always be null.
    """

    auth_source: Literal["forward_auth", "local"] = "local"
    logout_url: str | None = None

    @classmethod
    def from_current_user(
        cls,
        user: Any,
        *,
        auth_source: Literal["forward_auth", "local"],
        logout_url: str | None,
    ) -> "CurrentUserInfo":
        """Build from a DB user plus the current request's auth context."""
        return cls(
            **UserInfo.from_user(user).model_dump(),
            auth_source=auth_source,
            logout_url=logout_url,
        )


class AuthResponse(BaseModel):
    user: UserInfo


class LoginMethodsResponse(BaseModel):
    local_enabled: bool = True
    media_enabled: bool = True
    sso_enabled: bool = True
    local_recovery_active: bool = False
    sso_auto_login: bool = False


class OIDCAuthStatusResponse(BaseModel):
    enabled: bool
    sso_tab_label: str = "SSO"
    sso_button_label: str = "Sign In with SSO"


class MediaAuthProvider(BaseModel):
    service_config_id: int
    service_type: str
    name: str
    auth_mode: Literal["credentials", "redirect"]


class MediaAuthProvidersResponse(BaseModel):
    providers: list[MediaAuthProvider]
    default_service_config_id: int | None = None


class MediaLoginRequest(BaseModel):
    service_config_id: int
    username: str
    password: str

    @model_validator(mode="after")
    def sanitize_fields(self) -> "MediaLoginRequest":
        self.username = self.username.strip()
        self.password = self.password.strip()
        if not self.username or not self.password:
            raise PydanticCustomError(
                "media_credentials",
                "Username and password are required",
            )
        return self


class UserSessionInfo(BaseModel):
    session_id: str
    user_agent: str | None
    ip_address: str | None
    created_at: datetime
    last_seen_at: datetime | None
    expires_at: datetime
    is_current: bool


class RevokeSessionResponse(BaseModel):
    message: str
    revoked_current: bool


class RevokeOtherSessionsResponse(BaseModel):
    message: str
    revoked_count: int


class MediaIdentityItem(BaseModel):
    id: int
    source_service: str
    source_service_config_id: int
    source_service_name: str
    source_user_id: str
    username: str
    username_normalized: str
    email: str | None = None
    display_name: str | None = None
    user_id: int | None = None
    user_username: str | None = None
    user_display_name: str | None = None
    last_seen_at: datetime
    linked_at: datetime | None = None


class MediaIdentityListResponse(BaseModel):
    items: list[MediaIdentityItem]
    total: int


class MediaIdentityLinkRequest(BaseModel):
    target_user_id: int


class CreateUserRequest(
    BaseModel, UsernameMixin, DisplayNameMixin, PasswordValidationMixin
):
    username: str
    password: str
    display_name: str | None = None
    email: EmailStr | None = None
    role: UserRole
    permissions: list[Permission] = []
    allowed_pages: list[PageAccess] | None = None
    use_default_page_access: bool = True
    require_password_change: bool = True

    @field_validator("username")
    @classmethod
    def username_validation(cls, v: str) -> str:
        return cls.validate_username(v)

    @field_validator("display_name")
    @classmethod
    def display_name_validation(cls, v: str | None) -> str | None:
        return cls.validate_display_name(v)

    @field_validator("email", mode="before")
    @classmethod
    def empty_email_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("password")
    @classmethod
    def password_validation(cls, v: str) -> str:
        return cls.validate_password(v)

    @model_validator(mode="after")
    def sanitize_fields(self) -> "CreateUserRequest":
        self.permissions = list(dict.fromkeys(self.permissions))
        if self.allowed_pages is not None:
            self.allowed_pages = list(dict.fromkeys(self.allowed_pages))
            if not self.allowed_pages:
                raise PydanticCustomError(
                    "allowed_pages",
                    "At least one page must be selected",
                )
        return self


class UpdateUserRequest(
    BaseModel, UsernameMixin, DisplayNameMixin, PasswordValidationMixin
):
    username: str | None = None
    display_name: str | None = None
    email: EmailStr | None = None
    role: UserRole
    permissions: list[Permission] = []
    allowed_pages: list[PageAccess] | None = None
    password: str | None = None

    @field_validator("username", mode="before")
    @classmethod
    def empty_username_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("username")
    @classmethod
    def username_validation(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return cls.validate_username(v)

    @field_validator("display_name")
    @classmethod
    def display_name_validation(cls, v: str | None) -> str | None:
        return cls.validate_display_name(v)

    @field_validator("email", mode="before")
    @classmethod
    def empty_email_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("password")
    @classmethod
    def password_validation(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return cls.validate_password(v)

    @model_validator(mode="after")
    def sanitize_fields(self) -> "UpdateUserRequest":
        self.permissions = list(dict.fromkeys(self.permissions))
        if self.allowed_pages is not None:
            self.allowed_pages = list(dict.fromkeys(self.allowed_pages))
            if not self.allowed_pages:
                raise PydanticCustomError(
                    "allowed_pages",
                    "At least one page must be selected",
                )
        return self


class ChangeProfileInfoRequest(BaseModel, DisplayNameMixin):
    display_name: str | None = None
    email: EmailStr | None = None
    date_format: Literal["mdy", "dmy", "iso"] | None = None

    @field_validator("display_name")
    @classmethod
    def display_name_validation(cls, v: str | None) -> str | None:
        return cls.validate_display_name(v)

    @field_validator("email", mode="before")
    @classmethod
    def empty_email_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        return v


class ChangePasswordRequest(BaseModel, PasswordValidationMixin):
    old_password: str | None = None
    new_password: str

    @field_validator("new_password")
    @classmethod
    def password_validation(cls, v: str) -> str:
        return cls.validate_password(v)

    @model_validator(mode="after")
    def sanitize_fields(self) -> "ChangePasswordRequest":
        if self.old_password is not None:
            self.old_password = self.old_password.strip() or None
        return self
