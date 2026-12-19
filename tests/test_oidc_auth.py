from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import backend.api.routes.auth as auth_routes
from backend.api.routes.settings.oidc import update_oidc_settings
from backend.core.encryption import fer_encrypt
from backend.core.oidc import (
    OIDCProviderMetadata,
    create_oidc_client,
    extract_userinfo,
)
from backend.database import Base
from backend.database.models import (
    GeneralSettings,
    OIDCSettings,
    ServiceConfig,
    User,
    UserSession,
)
from backend.enums import Service, UserRole
from backend.models.settings import OIDCSettingsUpdate
from backend.services.media_auth import (
    DiscoveredMediaUser,
    PlexPendingAuth,
)


def _make_callback_request() -> Request:
    headers = [
        (b"host", b"testserver"),
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/oidc/callback",
        "headers": headers,
        "query_string": b"code=test-code&state=expected-state",
        "client": ("127.0.0.1", 4242),
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


def _make_plex_callback_request(
    state: str = "expected-state", *, flow_cookie: str | None = "expected-state"
) -> Request:
    headers = [
        (b"host", b"testserver"),
    ]
    if flow_cookie is not None:
        headers.append((b"cookie", f"plex_auth_flow={flow_cookie}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/media/plex/callback",
        "headers": headers,
        "query_string": f"state={state}".encode(),
        "client": ("127.0.0.1", 4242),
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


def _make_plex_poll_request(*, flow_cookie: str | None = None) -> Request:
    headers = [
        (b"host", b"testserver"),
    ]
    if flow_cookie is not None:
        headers.append((b"cookie", f"plex_auth_flow={flow_cookie}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/media/plex/poll",
        "headers": headers,
        "query_string": b"",
        "client": ("127.0.0.1", 4242),
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


_DISCOVERY_METADATA = {
    "issuer": "https://auth.example.com",
    "authorization_endpoint": "https://auth.example.com/authorize",
    "token_endpoint": "https://auth.example.com/token",
    "jwks_uri": "https://auth.example.com/jwks",
}


def _make_oidc_start_request(*, scheme: str = "http") -> Request:
    headers = [
        (b"host", b"testserver"),
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/oidc/start",
        "headers": headers,
        "query_string": b"",
        "client": ("127.0.0.1", 4242),
        "scheme": scheme,
        "server": ("testserver", 443 if scheme == "https" else 80),
        "router": auth_routes.router,
    }
    return Request(scope)


def _make_plex_start_request(
    *,
    scheme: str = "http",
    referer: str | None = None,
    sec_fetch_site: str = "same-origin",
) -> Request:
    headers = [
        (b"host", b"testserver"),
        (b"sec-fetch-site", sec_fetch_site.encode()),
    ]
    if referer is not None:
        headers.append((b"referer", referer.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/auth/media/plex/start",
        "headers": headers,
        "query_string": b"service_config_id=1",
        "client": ("127.0.0.1", 4242),
        "scheme": scheme,
        "server": ("testserver", 443 if scheme == "https" else 80),
        "router": auth_routes.router,
    }
    return Request(scope)


def _new_user(*, username: str, email: str | None, role: UserRole) -> User:
    return User(
        username=username,
        password_hash="hashed",
        email=email,
        role=role,
        permissions=[],
    )


def test_oidc_client_uses_pkce(monkeypatch) -> None:
    async def run() -> None:
        client = create_oidc_client(
            issuer_url="https://auth.example.com",
            client_id="reclaimerr",
            client_secret="secret",
            scopes="openid profile email",
        )
        monkeypatch.setattr(
            client,
            "load_server_metadata",
            AsyncMock(
                return_value={
                    "authorization_endpoint": "https://auth.example.com/authorize",
                }
            ),
        )
        request = _make_oidc_start_request()
        request.scope["session"] = {}
        response = await client.authorize_redirect(
            request, "http://testserver/api/auth/oidc/callback"
        )
        params = parse_qs(urlsplit(response.headers["location"]).query)
        assert params["code_challenge_method"] == ["S256"]
        assert "code_verifier" not in params

        fetch_access_token = AsyncMock(return_value={"access_token": "test-token"})
        monkeypatch.setattr(client, "fetch_access_token", fetch_access_token)
        callback_request = _make_callback_request()
        callback_request.scope["session"] = request.session
        callback_request.scope["query_string"] = urlencode(
            {"code": "test-code", "state": params["state"][0]}
        ).encode()
        await client.authorize_access_token(callback_request)

        fetch_access_token.assert_awaited_once()
        verifier = fetch_access_token.call_args.kwargs["code_verifier"]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        assert params["code_challenge"] == [challenge]

    asyncio.run(run())


def test_update_oidc_settings_requires_secret_when_enabling() -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            admin = _new_user(
                username="admin",
                email="admin@example.com",
                role=UserRole.ADMIN,
            )
            db_session.add(admin)
            await db_session.commit()
            await db_session.refresh(admin)

            with pytest.raises(HTTPException) as exc:
                await update_oidc_settings(
                    request=OIDCSettingsUpdate(
                        enabled=True,
                        issuer_url="https://auth.example.com",
                        client_id="reclaimerr",
                        client_secret=None,
                        scopes="openid email profile",
                        email_claim="email",
                    ),
                    admin=admin,
                    db=db_session,
                )
            assert exc.value.status_code == 400
            assert "client secret" in str(exc.value.detail).lower()

        await engine.dispose()

    asyncio.run(run())


def test_update_oidc_settings_persists_token_endpoint_auth_method() -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            admin = _new_user(
                username="admin",
                email="admin@example.com",
                role=UserRole.ADMIN,
            )
            db_session.add(admin)
            await db_session.commit()
            await db_session.refresh(admin)

            response = await update_oidc_settings(
                request=OIDCSettingsUpdate(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret="secret",
                    scopes="openid email profile",
                    email_claim="email",
                    token_endpoint_auth_method="client_secret_post",
                ),
                admin=admin,
                db=db_session,
            )

            assert response.token_endpoint_auth_method == "client_secret_post"
            settings_row = (await db_session.execute(select(OIDCSettings))).scalar_one()
            assert settings_row.token_endpoint_auth_method == "client_secret_post"

        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("tab_label", "button_label", "expected_tab", "expected_button"),
    [
        (
            "  Authentik  ",
            "  Sign in with Authentik  ",
            "Authentik",
            "Sign in with Authentik",
        ),
        (" ", "\t", "SSO", "Sign In with SSO"),
        ("Company", "", "Company", "Sign In with SSO"),
        ("", "Company Login", "SSO", "Company Login"),
    ],
)
def test_oidc_login_labels_persist_and_are_public(
    tab_label: str, button_label: str, expected_tab: str, expected_button: str
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(engine, expire_on_commit=False)
        async with session_maker() as db:
            admin = _new_user(username="admin", email=None, role=UserRole.ADMIN)
            db.add(admin)
            await db.commit()
            response = await update_oidc_settings(
                request=OIDCSettingsUpdate(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret="secret",
                    sso_tab_label=tab_label,
                    sso_button_label=button_label,
                ),
                admin=admin,
                db=db,
            )
            assert response.sso_tab_label == tab_label.strip()
            assert response.sso_button_label == button_label.strip()
            db.expunge_all()
            row = (await db.execute(select(OIDCSettings))).scalar_one()
            assert row.sso_tab_label == tab_label.strip()
            assert row.sso_button_label == button_label.strip()
            status = await auth_routes.oidc_auth_status(db=db)
            assert status.model_dump() == {
                "enabled": True,
                "sso_tab_label": expected_tab,
                "sso_button_label": expected_button,
            }
            # Clearing a previously saved label restores its default independently.
            await update_oidc_settings(
                request=OIDCSettingsUpdate(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                ),
                admin=admin,
                db=db,
            )
            cleared = await auth_routes.oidc_auth_status(db=db)
            assert cleared.sso_tab_label == "SSO"
            assert cleared.sso_button_label == "Sign In with SSO"
            assert cleared.enabled
        await engine.dispose()

    asyncio.run(run())


def test_oidc_status_without_settings_uses_default_labels() -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as db:
            status = await auth_routes.oidc_auth_status(db=db)
            assert status.model_dump() == {
                "enabled": False,
                "sso_tab_label": "SSO",
                "sso_button_label": "Sign In with SSO",
            }
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("field", "limit"), [("sso_tab_label", 16), ("sso_button_label", 64)]
)
def test_oidc_login_labels_enforce_length_limits(field: str, limit: int) -> None:
    assert getattr(OIDCSettingsUpdate(**{field: "x" * limit}), field) == "x" * limit
    with pytest.raises(ValidationError):
        OIDCSettingsUpdate(**{field: "x" * (limit + 1)})


def test_oidc_callback_redirect_uri_uses_override() -> None:
    request = _make_oidc_start_request(scheme="https")
    settings_row = OIDCSettings(
        redirect_uri_override="https://login.example.com/callback",
    )

    callback_uri = auth_routes._oidc_callback_redirect_uri(request, settings_row)  # pyright: ignore[reportPrivateUsage]

    assert callback_uri == "https://login.example.com/callback"


def test_oidc_callback_redirect_uri_uses_request_scheme() -> None:
    request = _make_oidc_start_request(scheme="https")
    settings_row = OIDCSettings(redirect_uri_override=None)

    callback_uri = auth_routes._oidc_callback_redirect_uri(request, settings_row)  # pyright: ignore[reportPrivateUsage]

    assert callback_uri == "https://testserver/api/auth/oidc/callback"


def test_oidc_callback_redirect_uri_prefers_application_url() -> None:
    request = _make_oidc_start_request(scheme="http")
    settings_row = OIDCSettings(redirect_uri_override=None)

    callback_uri = auth_routes._oidc_callback_redirect_uri(  # pyright: ignore[reportPrivateUsage]
        request,
        settings_row,
        application_url="https://public.example.com/",
    )

    assert callback_uri == "https://public.example.com/api/auth/oidc/callback"


def test_oidc_start_stores_sanitized_return_to(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            db_session.add(
                OIDCSettings(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret=fer_encrypt("secret"),
                    scopes="openid profile email",
                    email_claim="email",
                )
            )
            await db_session.commit()

            class FakeOIDCClient:
                async def load_server_metadata(self):
                    return _DISCOVERY_METADATA

                async def authorize_redirect(
                    self,
                    request: Request,
                    callback_uri: str,
                ):
                    assert callback_uri == ("http://testserver/api/auth/oidc/callback")
                    return auth_routes.RedirectResponse("https://auth.example.com")

            monkeypatch.setattr(
                auth_routes,
                "_create_configured_oidc_client",
                lambda _settings_row: FakeOIDCClient(),
            )

            request = _make_oidc_start_request()
            request.scope["session"] = {}
            response = await auth_routes.oidc_start(
                request=request,
                return_to="/#/auth/complete",
                db=db_session,
            )

            assert response.status_code == 307
            assert request.scope["session"]["oidc_return_to"] == "/#/auth/complete"

        await engine.dispose()

    asyncio.run(run())


@contextmanager
def _unavailable_issuer(failure: str) -> Iterator[str]:
    """An issuer whose discovery endpoint answers 503, or that refuses connections."""
    if failure == "connection_refused":
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        yield f"http://127.0.0.1:{port}"  # nothing listens once the socket closes
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


async def _oidc_start_with_real_client(
    issuer_url: str | None, mode: str, *, allow_sso: bool = True
) -> auth_routes.Response:
    """Run /oidc/start with the real Authlib client (no OIDC settings if issuer_url is None)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )
    try:
        async with session_maker() as db_session:
            if issuer_url is not None:
                db_session.add(
                    OIDCSettings(
                        enabled=True,
                        issuer_url=issuer_url,
                        client_id="reclaimerr",
                        client_secret=fer_encrypt("secret"),
                        allow_sso_login=allow_sso,
                    )
                )
                await db_session.commit()
            request = _make_oidc_start_request()
            request.scope["session"] = {}
            return await auth_routes.oidc_start(
                request=request,
                return_to="/#/auth/complete",
                mode=mode,
                db=db_session,
            )
    finally:
        await engine.dispose()


def _returned_auth_error(response: auth_routes.Response) -> str:
    """The error a redirect-mode failure hands back to the login flow."""
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location.fragment == "/auth/complete"  # auth-complete → login form
    return parse_qs(location.query)["auth_error"][0]


@pytest.mark.parametrize("failure", ["discovery_503", "connection_refused"])
def test_oidc_start_discovery_failure_returns_to_login_form(failure: str) -> None:
    with _unavailable_issuer(failure) as issuer_url:
        response = asyncio.run(_oidc_start_with_real_client(issuer_url, "redirect"))

    assert _returned_auth_error(response) == (
        "Failed to fetch OIDC discovery metadata from "
        f"{issuer_url}/.well-known/openid-configuration"
    )


def test_oidc_start_without_settings_returns_to_login_form() -> None:
    response = asyncio.run(_oidc_start_with_real_client(None, "redirect"))

    assert _returned_auth_error(response) == "OIDC login is not configured"


@pytest.mark.parametrize(
    ("failure", "mode", "status_code"),
    [
        ("discovery_503", "popup", 503),
        # the login-method policy gate stays a plain 403 in every mode
        ("sso_disallowed", "redirect", 403),
    ],
)
def test_oidc_start_failures_that_still_raise(
    failure: str, mode: str, status_code: int
) -> None:
    with _unavailable_issuer(failure) as issuer_url:
        with pytest.raises(auth_routes.HTTPException) as exc:
            asyncio.run(
                _oidc_start_with_real_client(
                    issuer_url, mode, allow_sso=failure != "sso_disallowed"
                )
            )

    assert exc.value.status_code == status_code


def test_oidc_start_uses_absolute_return_to_origin_for_callback(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            db_session.add(
                OIDCSettings(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret=fer_encrypt("secret"),
                    scopes="openid profile email",
                    email_claim="email",
                )
            )
            await db_session.commit()

            captured: dict[str, str] = {}

            class FakeOIDCClient:
                async def load_server_metadata(self):
                    return _DISCOVERY_METADATA

                async def authorize_redirect(
                    self,
                    request: Request,
                    callback_uri: str,
                ):
                    captured["callback_uri"] = callback_uri
                    return auth_routes.RedirectResponse("https://auth.example.com")

            monkeypatch.setattr(
                auth_routes,
                "_create_configured_oidc_client",
                lambda _settings_row: FakeOIDCClient(),
            )

            request = _make_oidc_start_request()
            request.scope["session"] = {}
            response = await auth_routes.oidc_start(
                request=request,
                return_to="http://localhost:3000/#/auth/complete",
                db=db_session,
            )

            assert response.status_code == 307
            assert captured["callback_uri"] == (
                "http://localhost:3000/api/auth/oidc/callback"
            )
            assert request.scope["session"]["oidc_return_to"] == (
                "http://localhost:3000/#/auth/complete"
            )

        await engine.dispose()

    asyncio.run(run())


def test_oidc_callback_uses_session_return_to(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            user = _new_user(
                username="member",
                email="member@example.com",
                role=UserRole.USER,
            )
            db_session.add(user)
            db_session.add(
                OIDCSettings(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret=fer_encrypt("secret"),
                    scopes="openid profile email",
                    email_claim="email",
                    redirect_uri_override="http://testserver/api/auth/oidc/callback",
                )
            )
            await db_session.commit()
            await db_session.refresh(user)

            async def fake_load_provider_metadata(
                _client: object, **kwargs: object
            ) -> OIDCProviderMetadata:
                issuer_url = str(kwargs["issuer_url"])
                return OIDCProviderMetadata(
                    issuer=issuer_url,
                    authorization_endpoint=f"{issuer_url}/authorize",
                    token_endpoint=f"{issuer_url}/token",
                    jwks_uri=f"{issuer_url}/jwks",
                    userinfo_endpoint=f"{issuer_url}/userinfo",
                )

            class FakeOIDCClient:
                async def authorize_access_token(
                    self, request: Request
                ) -> dict[str, object]:
                    return {
                        "access_token": "access-token",
                        "userinfo": {
                            "sub": "oidc-subject-1",
                            "email": "member@example.com",
                        },
                    }

            monkeypatch.setattr(
                auth_routes,
                "create_oidc_client",
                lambda **_: FakeOIDCClient(),
            )
            monkeypatch.setattr(
                auth_routes,
                "load_provider_metadata",
                fake_load_provider_metadata,
            )

            request = _make_callback_request()
            request.scope["session"] = {"oidc_return_to": "/#/auth/complete"}
            response = await auth_routes.oidc_callback(
                request=request,
                code="test-code",
                state="expected-state",
                error=None,
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "/#/auth/complete"
            assert "oidc_return_to" not in request.scope["session"]

        await engine.dispose()

    asyncio.run(run())


def test_post_auth_redirect_uses_application_url_default() -> None:
    redirect = auth_routes._resolve_post_auth_redirect(  # pyright: ignore[reportPrivateUsage]
        None,
        application_url="https://public.example.com",
    )

    assert redirect == "https://public.example.com/"


def test_post_auth_redirect_rejects_localhost_when_application_url_is_public() -> None:
    redirect = auth_routes._resolve_post_auth_redirect(  # pyright: ignore[reportPrivateUsage]
        "http://localhost:3000/",
        application_url="https://public.example.com",
    )

    assert redirect == "https://public.example.com/"


def test_post_auth_redirect_allows_localhost_without_application_url() -> None:
    redirect = auth_routes._resolve_post_auth_redirect(  # pyright: ignore[reportPrivateUsage]
        "http://localhost:3000/",
    )

    assert redirect == "http://localhost:3000/"


def test_post_auth_redirect_allows_relative_path() -> None:
    redirect = auth_routes._resolve_post_auth_redirect(  # pyright: ignore[reportPrivateUsage]
        "/",
        application_url="https://public.example.com",
    )

    assert redirect == "/"


def test_extract_userinfo_fetches_userinfo_when_email_missing() -> None:
    async def run() -> None:
        class FakeOIDCClient:
            async def userinfo(self, token: dict[str, object]) -> dict[str, str]:
                assert token["access_token"] == "access-token"
                return {"sub": "oidc-subject-1", "email": "member@example.com"}

        claims = await extract_userinfo(
            FakeOIDCClient(),
            {
                "access_token": "access-token",
                "userinfo": {"sub": "oidc-subject-1"},
            },
            required_claim="email",
        )

        assert claims == {
            "sub": "oidc-subject-1",
            "email": "member@example.com",
        }

    asyncio.run(run())


def test_oidc_callback_links_existing_user_by_email(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            user = _new_user(
                username="member",
                email="member@example.com",
                role=UserRole.USER,
            )
            db_session.add(user)
            db_session.add(
                OIDCSettings(
                    enabled=True,
                    issuer_url="https://auth.example.com",
                    client_id="reclaimerr",
                    client_secret=fer_encrypt("secret"),
                    scopes="openid profile email",
                    email_claim="email",
                    redirect_uri_override="http://testserver/api/auth/oidc/callback",
                )
            )
            await db_session.commit()
            await db_session.refresh(user)

            async def fake_load_provider_metadata(
                _client: object, **kwargs: object
            ) -> OIDCProviderMetadata:
                issuer_url = str(kwargs["issuer_url"])
                return OIDCProviderMetadata(
                    issuer=issuer_url,
                    authorization_endpoint=f"{issuer_url}/authorize",
                    token_endpoint=f"{issuer_url}/token",
                    jwks_uri=f"{issuer_url}/jwks",
                    userinfo_endpoint=f"{issuer_url}/userinfo",
                )

            class FakeOIDCClient:
                async def authorize_access_token(
                    self, request: Request
                ) -> dict[str, object]:
                    return {
                        "access_token": "access-token",
                        "userinfo": {
                            "sub": "oidc-subject-1",
                            "email": "member@example.com",
                        },
                    }

            monkeypatch.setattr(
                auth_routes,
                "create_oidc_client",
                lambda **_: FakeOIDCClient(),
            )
            monkeypatch.setattr(
                auth_routes,
                "load_provider_metadata",
                fake_load_provider_metadata,
            )

            request = _make_callback_request()
            response = await auth_routes.oidc_callback(
                request=request,
                code="test-code",
                state="expected-state",
                error=None,
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "/"

            refreshed_user = (
                await db_session.execute(select(User).where(User.id == user.id))
            ).scalar_one()
            assert refreshed_user.oidc_issuer == "https://auth.example.com"
            assert refreshed_user.oidc_subject == "oidc-subject-1"

            sessions = (
                (
                    await db_session.execute(
                        select(UserSession).where(UserSession.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(sessions) == 1

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_callback_redirects_to_localhost_without_application_url(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            user = _new_user(
                username="plexmember",
                email="plexmember@example.com",
                role=UserRole.USER,
            )
            service = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex.local",
                api_key="server-token",
                name="plex-main",
                enabled=True,
            )
            db_session.add_all([user, service])
            await db_session.commit()
            await db_session.refresh(user)
            await db_session.refresh(service)

            def fake_pop_pending_plex_auth(state: str) -> PlexPendingAuth:
                return PlexPendingAuth(
                    state=state,
                    service_config_id=service.id,
                    client_identifier="plex-client-id",
                    pin_id=123,
                    pin_code="abcd",
                    return_to="http://localhost:3000/",
                    created_at=datetime.now(UTC),
                )

            async def fake_exchange_plex_pin_for_token(
                pending: PlexPendingAuth,
            ) -> str:
                assert pending.service_config_id == service.id
                return "plex-user-token"

            async def fake_authenticate_plex_token(
                db: AsyncSession,
                *,
                provider: object,
                plex_user_token: str,
            ) -> DiscoveredMediaUser:
                assert db is db_session
                assert plex_user_token == "plex-user-token"
                return DiscoveredMediaUser(
                    source_service=Service.PLEX,
                    source_service_config_id=service.id,
                    source_service_name="plex-main",
                    source_user_id="plex-user-42",
                    username="plexmember",
                    username_normalized="plexmember",
                    email="plexmember@example.com",
                    display_name="Plex Member",
                    raw={"source": "plex"},
                )

            async def fake_resolve_or_create_user_for_identity(
                db: AsyncSession,
                *,
                identity: DiscoveredMediaUser,
            ) -> User:
                assert db is db_session
                assert identity.source_service == Service.PLEX
                return user

            async def fake_issue_login_session(**_: object) -> None:
                return None

            monkeypatch.setattr(
                auth_routes,
                "pop_pending_plex_auth",
                fake_pop_pending_plex_auth,
            )
            monkeypatch.setattr(
                auth_routes,
                "exchange_plex_pin_for_token",
                fake_exchange_plex_pin_for_token,
            )
            monkeypatch.setattr(
                auth_routes,
                "authenticate_plex_token",
                fake_authenticate_plex_token,
            )
            monkeypatch.setattr(
                auth_routes,
                "resolve_or_create_user_for_identity",
                fake_resolve_or_create_user_for_identity,
            )
            monkeypatch.setattr(
                auth_routes,
                "_issue_login_session",
                fake_issue_login_session,
            )

            request = _make_plex_callback_request()
            response = await auth_routes.media_plex_callback(
                request=request,
                state="expected-state",
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "http://localhost:3000/"

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_callback_uses_application_url_when_return_to_is_localhost(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            user = _new_user(
                username="plexmember",
                email="plexmember@example.com",
                role=UserRole.USER,
            )
            service = ServiceConfig(
                service_type=Service.PLEX,
                base_url="http://plex.local",
                api_key="server-token",
                name="plex-main",
                enabled=True,
            )
            db_session.add_all(
                [
                    user,
                    service,
                    GeneralSettings(application_url="https://public.example.com/"),
                ]
            )
            await db_session.commit()
            await db_session.refresh(user)
            await db_session.refresh(service)

            def fake_pop_pending_plex_auth(state: str) -> PlexPendingAuth:
                return PlexPendingAuth(
                    state=state,
                    service_config_id=service.id,
                    client_identifier="plex-client-id",
                    pin_id=123,
                    pin_code="abcd",
                    return_to="http://localhost:3000/",
                    created_at=datetime.now(UTC),
                )

            async def fake_exchange_plex_pin_for_token(
                pending: PlexPendingAuth,
            ) -> str:
                assert pending.service_config_id == service.id
                return "plex-user-token"

            async def fake_authenticate_plex_token(
                db: AsyncSession,
                *,
                provider: object,
                plex_user_token: str,
            ) -> DiscoveredMediaUser:
                assert db is db_session
                assert plex_user_token == "plex-user-token"
                return DiscoveredMediaUser(
                    source_service=Service.PLEX,
                    source_service_config_id=service.id,
                    source_service_name="plex-main",
                    source_user_id="plex-user-42",
                    username="plexmember",
                    username_normalized="plexmember",
                    email="plexmember@example.com",
                    display_name="Plex Member",
                    raw={"source": "plex"},
                )

            async def fake_resolve_or_create_user_for_identity(
                db: AsyncSession,
                *,
                identity: DiscoveredMediaUser,
            ) -> User:
                assert db is db_session
                assert identity.source_service == Service.PLEX
                return user

            async def fake_issue_login_session(**_: object) -> None:
                return None

            monkeypatch.setattr(
                auth_routes,
                "pop_pending_plex_auth",
                fake_pop_pending_plex_auth,
            )
            monkeypatch.setattr(
                auth_routes,
                "exchange_plex_pin_for_token",
                fake_exchange_plex_pin_for_token,
            )
            monkeypatch.setattr(
                auth_routes,
                "authenticate_plex_token",
                fake_authenticate_plex_token,
            )
            monkeypatch.setattr(
                auth_routes,
                "resolve_or_create_user_for_identity",
                fake_resolve_or_create_user_for_identity,
            )
            monkeypatch.setattr(
                auth_routes,
                "_issue_login_session",
                fake_issue_login_session,
            )

            request = _make_plex_callback_request()
            response = await auth_routes.media_plex_callback(
                request=request,
                state="expected-state",
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "https://public.example.com/"

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_callback_expired_state_uses_application_url_error() -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            db_session.add(
                GeneralSettings(application_url="https://public.example.com")
            )
            await db_session.commit()

            request = _make_plex_callback_request(
                "expired-state", flow_cookie="expired-state"
            )
            response = await auth_routes.media_plex_callback(
                request=request,
                state="expired-state",
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location", "").startswith(
                "https://public.example.com/?auth_error="
            )

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_start_uses_application_url(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            db_session.add(
                GeneralSettings(application_url="https://public.example.com/")
            )
            await db_session.commit()

            provider = auth_routes.MediaAuthProviderConfig(
                service_config_id=1,
                service_type=Service.PLEX,
                name="plex-main",
                base_url="http://plex.local",
                auth_mode="redirect",
            )
            captured: dict[str, str] = {}

            async def fake_get_media_auth_provider(
                _db: AsyncSession,
                *,
                service_config_id: int,
            ) -> object | None:
                assert service_config_id == 1
                return provider

            async def fake_start_plex_pin_flow(
                *,
                provider: object,
                callback_url: str,
                return_to: str | None = None,
                mode: str = "redirect",
                state: str | None = None,
            ) -> str:
                captured["callback_url"] = callback_url
                captured["return_to"] = return_to or ""
                assert isinstance(provider, auth_routes.MediaAuthProviderConfig)
                assert provider.service_type is Service.PLEX
                return "http://plex.local/auth"

            monkeypatch.setattr(
                auth_routes,
                "get_media_auth_provider",
                fake_get_media_auth_provider,
            )
            monkeypatch.setattr(
                auth_routes,
                "start_plex_pin_flow",
                fake_start_plex_pin_flow,
            )

            request = _make_plex_start_request()
            response = await auth_routes.media_plex_start(
                request=request,
                service_config_id=1,
                return_to="http://localhost:3000/",
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "http://plex.local/auth"
            assert captured["callback_url"] == (
                "https://public.example.com/api/auth/media/plex/callback"
            )
            assert captured["return_to"] == "https://public.example.com/"

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_start_uses_absolute_return_to_origin_without_application_url(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            provider = auth_routes.MediaAuthProviderConfig(
                service_config_id=1,
                service_type=Service.PLEX,
                name="plex-main",
                base_url="http://plex.local",
                auth_mode="redirect",
            )
            captured: dict[str, str] = {}

            async def fake_get_media_auth_provider(
                _db: AsyncSession,
                *,
                service_config_id: int,
            ) -> object | None:
                assert service_config_id == 1
                return provider

            async def fake_start_plex_pin_flow(
                *,
                provider: object,
                callback_url: str,
                return_to: str | None = None,
                mode: str = "redirect",
                state: str | None = None,
            ) -> str:
                captured["callback_url"] = callback_url
                captured["return_to"] = return_to or ""
                assert isinstance(provider, auth_routes.MediaAuthProviderConfig)
                return "http://plex.local/auth"

            monkeypatch.setattr(
                auth_routes,
                "get_media_auth_provider",
                fake_get_media_auth_provider,
            )
            monkeypatch.setattr(
                auth_routes,
                "start_plex_pin_flow",
                fake_start_plex_pin_flow,
            )

            request = _make_plex_start_request()
            response = await auth_routes.media_plex_start(
                request=request,
                service_config_id=1,
                return_to="http://localhost:3000/#/auth/complete",
                db=db_session,
            )

            assert response.status_code == 302
            assert response.headers.get("location") == "http://plex.local/auth"
            assert captured["callback_url"] == (
                "http://localhost:3000/api/auth/media/plex/callback"
            )
            assert captured["return_to"] == "http://localhost:3000/#/auth/complete"

        await engine.dispose()

    asyncio.run(run())


def test_return_to_accepts_the_origin_the_browser_is_already_on() -> None:
    # Default self-hosted config: no Application URL, CORS_ORIGINS left at "*".
    # Without this the proxy origin is rejected and the flow silently falls back
    # to "/", which is what dropped popups into a second copy of the app (#353).
    assert auth_routes._is_allowed_return_to_url(
        "https://reclaimerr.example.com/#/auth/complete",
        application_url=None,
        request_origin="https://reclaimerr.example.com",
    )
    assert not auth_routes._is_allowed_return_to_url(
        "https://evil.example.com/#/auth/complete",
        application_url=None,
        request_origin="https://reclaimerr.example.com",
    )
    assert not auth_routes._is_allowed_return_to_url(
        "https://reclaimerr.example.com/#/auth/complete",
        application_url=None,
        request_origin=None,
    )


def test_request_origin_prefers_origin_then_referer() -> None:
    def _request(headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/auth/media/plex/start",
                "headers": [(b"sec-fetch-site", b"same-origin"), *headers],
                "query_string": b"",
                "client": ("127.0.0.1", 4242),
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )

    assert (
        auth_routes._request_origin(
            _request(
                [
                    (b"origin", b"https://from-origin.example.com"),
                    (b"referer", b"https://from-referer.example.com/login"),
                ]
            )
        )
        == "https://from-origin.example.com"
    )
    assert (
        auth_routes._request_origin(
            _request([(b"referer", b"https://from-referer.example.com/#/login")])
        )
        == "https://from-referer.example.com"
    )
    assert auth_routes._request_origin(_request([(b"origin", b"null")])) is None
    assert auth_routes._request_origin(_request([])) is None


@pytest.mark.parametrize("sec_fetch_site", [None, "cross-site", "same-site", "none"])
def test_request_origin_ignores_navigations_from_other_sites(
    sec_fetch_site: str | None,
) -> None:
    # A link on another site sends that site in Referer. Trusting it would let the
    # link choose the post-login redirect and the Plex callback host.
    headers = [(b"referer", b"https://evil.example.com/")]
    if sec_fetch_site is not None:
        headers.append((b"sec-fetch-site", sec_fetch_site.encode()))
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/auth/media/plex/start",
            "headers": headers,
            "query_string": b"",
            "client": ("127.0.0.1", 4242),
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    assert auth_routes._request_origin(request) is None


@pytest.mark.parametrize("flow_cookie", [None, "other-state"])
def test_media_plex_callback_rejects_state_from_another_browser(
    monkeypatch, flow_cookie: str | None
) -> None:
    # state rides through Plex in forwardUrl, so whoever controls that URL sees
    # it. Without the cookie it must neither sign in nor consume the real flow.
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )

        def fail_pop(_state: str) -> None:
            raise AssertionError("flow must not be consumed")

        monkeypatch.setattr(auth_routes, "pop_pending_plex_auth", fail_pop)

        async with session_maker() as db_session:
            response = await auth_routes.media_plex_callback(
                request=_make_plex_callback_request(
                    "victim-state", flow_cookie=flow_cookie
                ),
                state="victim-state",
                db=db_session,
            )

            assert response.status_code == 302
            assert "auth_error=" in (response.headers.get("location") or "")
            assert "set-cookie" not in response.headers

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_callback_popup_mode_returns_self_closing_page(
    monkeypatch,
) -> None:
    async def run() -> None:
        def fail_pop(state: str) -> None:
            raise AssertionError("popup mode must not consume the pending flow")

        monkeypatch.setattr(auth_routes, "pop_pending_plex_auth", fail_pop)

        response = await auth_routes.media_plex_callback(
            request=_make_plex_callback_request(),
            state="expected-state",
            mode="popup",
            db=None,  # never touched: the hop returns before any db access  # type: ignore[reportAttributeAccessIssue]
        )

        assert response.status_code == 200
        assert response.media_type == "text/html"
        # The popup must dead-end here. Sending it back into the SPA is what left
        # users staring at a second, separate copy of Reclaimerr.
        assert "location" not in response.headers
        body = response.body.decode()  # type: ignore[reportAttributeAccessIssue]
        assert "window.close()" in body
        assert "location.href" not in body

    asyncio.run(run())


def test_media_plex_start_popup_mode_binds_flow_and_tags_callback(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            provider = auth_routes.MediaAuthProviderConfig(
                service_config_id=1,
                service_type=Service.PLEX,
                name="plex-main",
                base_url="http://plex.local",
                auth_mode="redirect",
            )
            captured: dict[str, str] = {}

            async def fake_get_media_auth_provider(
                _db: AsyncSession,
                *,
                service_config_id: int,
            ) -> object | None:
                return provider

            async def fake_start_plex_pin_flow(
                *,
                provider: object,
                callback_url: str,
                return_to: str | None = None,
                mode: str = "redirect",
                state: str | None = None,
            ) -> str:
                captured["callback_url"] = callback_url
                captured["return_to"] = return_to or ""
                captured["mode"] = mode
                captured["state"] = state or ""
                return "http://plex.local/auth"

            monkeypatch.setattr(
                auth_routes,
                "get_media_auth_provider",
                fake_get_media_auth_provider,
            )
            monkeypatch.setattr(
                auth_routes,
                "start_plex_pin_flow",
                fake_start_plex_pin_flow,
            )

            response = await auth_routes.media_plex_start(
                request=_make_plex_start_request(
                    referer="https://reclaimerr.example.com/#/login"
                ),
                service_config_id=1,
                return_to="https://reclaimerr.example.com/#/auth/complete",
                mode="popup",
                db=db_session,
            )

            assert response.status_code == 302
            # No Application URL and CORS_ORIGINS="*": the origin the browser is
            # already on is what keeps this off the internal testserver URL.
            assert captured["callback_url"] == (
                "https://reclaimerr.example.com/api/auth/media/plex/callback?mode=popup"
            )
            assert captured["return_to"] == (
                "https://reclaimerr.example.com/#/auth/complete"
            )
            assert captured["mode"] == "popup"

            cookie = response.headers.get("set-cookie") or ""
            assert f"{auth_routes.PLEX_FLOW_COOKIE}={captured['state']}" in cookie
            assert "httponly" in cookie.lower()
            assert f"Path={auth_routes.PLEX_FLOW_COOKIE_PATH}" in cookie

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_start_redirect_mode_binds_flow_without_tagging_callback(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            provider = auth_routes.MediaAuthProviderConfig(
                service_config_id=1,
                service_type=Service.PLEX,
                name="plex-main",
                base_url="http://plex.local",
                auth_mode="redirect",
            )
            captured: dict[str, str] = {}

            async def fake_get_media_auth_provider(
                _db: AsyncSession,
                *,
                service_config_id: int,
            ) -> object | None:
                return provider

            async def fake_start_plex_pin_flow(
                *,
                provider: object,
                callback_url: str,
                return_to: str | None = None,
                mode: str = "redirect",
                state: str | None = None,
            ) -> str:
                captured["callback_url"] = callback_url
                captured["state"] = state or ""
                return "http://plex.local/auth"

            monkeypatch.setattr(
                auth_routes,
                "get_media_auth_provider",
                fake_get_media_auth_provider,
            )
            monkeypatch.setattr(
                auth_routes,
                "start_plex_pin_flow",
                fake_start_plex_pin_flow,
            )

            response = await auth_routes.media_plex_start(
                request=_make_plex_start_request(),
                service_config_id=1,
                return_to="http://localhost:3000/#/auth/complete",
                db=db_session,
            )

            assert response.status_code == 302
            assert captured["state"]
            assert "mode=" not in captured["callback_url"]
            # The callback checks this cookie against state (see
            # test_media_plex_callback_rejects_state_from_another_browser).
            cookie = response.headers.get("set-cookie") or ""
            assert f"{auth_routes.PLEX_FLOW_COOKIE}={captured['state']}" in cookie

        await engine.dispose()

    asyncio.run(run())


def _install_plex_poll_fakes(
    monkeypatch,
    *,
    db_session: AsyncSession,
    service_config_id: int,
    user: User,
    tokens: list[str | None],
) -> dict[str, object]:
    """Wire up a Plex poll so it hands back ``tokens`` one call at a time."""
    seen: dict[str, object] = {"popped": [], "issued": None}

    pending = PlexPendingAuth(
        state="flow-state",
        service_config_id=service_config_id,
        client_identifier="plex-client-id",
        pin_id=123,
        pin_code="abcd",
        return_to=None,
        created_at=datetime.now(UTC),
        mode="popup",
    )
    provider = auth_routes.MediaAuthProviderConfig(
        service_config_id=service_config_id,
        service_type=Service.PLEX,
        name="plex-main",
        base_url="http://plex.local",
        auth_mode="redirect",
    )

    async def fake_get_media_auth_provider(
        _db: AsyncSession,
        *,
        service_config_id: int,
    ) -> object | None:
        return provider

    async def fake_poll_plex_pin_for_token(_pending: PlexPendingAuth) -> str | None:
        return tokens.pop(0)

    async def fake_authenticate_plex_token(
        _db: AsyncSession,
        *,
        provider: object,
        plex_user_token: str,
    ) -> DiscoveredMediaUser:
        return DiscoveredMediaUser(
            source_service=Service.PLEX,
            source_service_config_id=service_config_id,
            source_service_name="plex-main",
            source_user_id="plex-user-42",
            username="plexmember",
            username_normalized="plexmember",
            email="plexmember@example.com",
            display_name="Plex Member",
            raw={"source": "plex"},
        )

    async def fake_resolve_or_create_user_for_identity(
        _db: AsyncSession,
        *,
        identity: DiscoveredMediaUser,
    ) -> User:
        return user

    async def fake_persist_plex_identity_token(*_: object, **__: object) -> None:
        return None

    async def fake_issue_login_session(**kwargs: object) -> None:
        seen["issued"] = kwargs.get("response")

    monkeypatch.setattr(auth_routes, "peek_pending_plex_auth", lambda state: pending)
    monkeypatch.setattr(
        auth_routes,
        "pop_pending_plex_auth",
        lambda state: seen["popped"].append(state),  # type: ignore[union-attr]
    )
    monkeypatch.setattr(
        auth_routes, "get_media_auth_provider", fake_get_media_auth_provider
    )
    monkeypatch.setattr(
        auth_routes, "poll_plex_pin_for_token", fake_poll_plex_pin_for_token
    )
    monkeypatch.setattr(
        auth_routes, "authenticate_plex_token", fake_authenticate_plex_token
    )
    monkeypatch.setattr(
        auth_routes,
        "resolve_or_create_user_for_identity",
        fake_resolve_or_create_user_for_identity,
    )
    monkeypatch.setattr(
        auth_routes, "persist_plex_identity_token", fake_persist_plex_identity_token
    )
    monkeypatch.setattr(auth_routes, "_issue_login_session", fake_issue_login_session)
    monkeypatch.setattr(auth_routes.limiter, "enabled", False)
    return seen


def test_media_plex_poll_waits_then_completes_the_sign_in(monkeypatch) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

        async with session_maker() as db_session:
            user = _new_user(
                username="plexmember",
                email="plexmember@example.com",
                role=UserRole.USER,
            )
            db_session.add(user)
            await db_session.commit()
            await db_session.refresh(user)

            seen = _install_plex_poll_fakes(
                monkeypatch,
                db_session=db_session,
                service_config_id=1,
                user=user,
                tokens=[None, "plex-user-token"],
            )

            request = _make_plex_poll_request(flow_cookie="flow-state")

            first = await auth_routes.media_plex_poll(request=request, db=db_session)
            assert json.loads(first.body) == {"status": "pending"}  # type: ignore[reportAttributeAccessIssue]
            # A pending poll must leave the flow cookie alone, or the next poll
            # would have nothing to look the PIN up with.
            assert not first.headers.get("set-cookie")
            assert seen["popped"] == []

            second = await auth_routes.media_plex_poll(request=request, db=db_session)
            assert json.loads(second.body) == {"status": "authenticated"}  # type: ignore[reportAttributeAccessIssue]
            assert seen["popped"] == ["flow-state"]
            # The session must land on the opener's own response, not the popup's.
            assert seen["issued"] is second
            assert auth_routes.PLEX_FLOW_COOKIE in (
                second.headers.get("set-cookie") or ""
            )

        await engine.dispose()

    asyncio.run(run())


def test_media_plex_poll_without_a_flow_cookie_reports_expired(monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setattr(auth_routes.limiter, "enabled", False)

        def fail_peek(state: str) -> None:
            raise AssertionError("no cookie means there is nothing to look up")

        monkeypatch.setattr(auth_routes, "peek_pending_plex_auth", fail_peek)

        response = await auth_routes.media_plex_poll(
            request=_make_plex_poll_request(),
            db=None,  # never touched  # type: ignore[reportAttributeAccessIssue]
        )
        assert json.loads(response.body) == {"status": "expired"}  # type: ignore[reportAttributeAccessIssue]

    asyncio.run(run())


def test_signin_window_paints_before_handing_off_to_the_opener() -> None:
    async def run() -> None:
        response = await auth_routes.auth_signin_window()

        assert response.status_code == 200
        assert response.media_type == "text/html"
        body = response.body.decode()  # type: ignore[reportAttributeAccessIssue]
        # The spinner has to paint before the window hands off, which is the whole
        # reason this page exists.
        assert "requestAnimationFrame" in body
        assert "reclaimerr-auth-window-ready" in body
        # No destination is reflected into the page - the opener knows where to
        # send it, so nothing user-supplied is rendered here at all.
        assert "location.replace" not in body
        assert "/api/auth/media/plex/start" not in body

    asyncio.run(run())


def test_auth_pages_keep_untrusted_text_out_of_the_script_block() -> None:
    body = auth_routes._terminal_auth_page(
        '<img src=x onerror=alert(1)>"</script><script>alert(2)</script>'
    ).body.decode()  # type: ignore[reportAttributeAccessIssue]

    lowered = body.lower()
    assert lowered.count("<script") == 1
    assert lowered.count("</script") == 1
    assert "<img" not in lowered
    # The message is carried in an escaped attribute and read back from the DOM,
    # so it never becomes part of a script.
    attribute = body.split('data-error="')[1].split('"')[0]
    assert '"' not in attribute
    assert "&lt;img" in attribute
