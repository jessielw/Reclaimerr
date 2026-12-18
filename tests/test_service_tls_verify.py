from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import niquests
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.core.settings import settings
from backend.core.utils.request import service_session, service_tls_unverified
from backend.database import Base
from backend.database.models import ServiceConfig
from backend.enums import Service
from backend.services import media_user_import
from backend.services.media_auth import (
    PLEX_TV_USER_URL,
    PLEX_TV_USERS_URL,
    MediaAuthProvider,
    authenticate_plex_token,
)
from backend.services.plex import PlexService
from backend.services.radarr import RadarrClient

PLEX_SERVER = "https://plex.lan:32400"
CA_BUNDLE_VARS = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def _set_verify(monkeypatch, verify: bool, ca_bundle: str | None = None) -> None:
    monkeypatch.setattr(settings, "service_tls_verify", verify)
    for name in CA_BUNDLE_VARS:
        monkeypatch.delenv(name, raising=False)
    if ca_bundle is not None:
        monkeypatch.setenv(CA_BUNDLE_VARS[0], ca_bundle)


class _Response:
    def __init__(self, payload: object = None, text: str = "") -> None:
        self.status_code = 200
        self.payload, self.text = payload, text
        self.content = b"body"

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self.payload


PLEX_RESPONSES = {
    PLEX_TV_USER_URL: _Response({"id": "100", "username": "owner"}),
    PLEX_TV_USERS_URL: _Response(text="<MediaContainer/>"),
    f"{PLEX_SERVER}/identity": _Response(
        {"MediaContainer": {"machineIdentifier": "abc123"}}
    ),
}


def _record_requests(monkeypatch) -> list[tuple[str, object]]:
    """Answer every niquests request from PLEX_RESPONSES, noting each one's
    URL and effective ``verify`` (a per-request value overrides the session's)."""
    calls: list[tuple[str, object]] = []

    async def fake_request(self, method, url, *args, **kwargs):
        verify = kwargs.get("verify")
        calls.append((url, self.verify if verify is None else verify))
        return PLEX_RESPONSES[url]

    monkeypatch.setattr(niquests.AsyncSession, "request", fake_request)
    return calls


def _plex_tv_verified(calls: list[tuple[str, object]]) -> bool:
    plex_tv = [verify for url, verify in calls if url.startswith("https://plex.tv/")]
    return bool(plex_tv) and all(verify is True for verify in plex_tv)


@pytest.mark.parametrize("verify", [True, False])
def test_service_session_follows_service_tls_verify(verify, monkeypatch):
    _set_verify(monkeypatch, verify)

    assert service_session().verify is verify
    # service clients build their long-lived session through the same helper
    assert RadarrClient(api_key="x", base_url="https://radarr").session.verify is verify


def test_service_tls_verify_defaults_to_on():
    assert type(settings).model_fields["service_tls_verify"].default is True


# 1. plex.tv stays verified -------------------------------------------------


def test_plex_client_keeps_plex_tv_verified_when_service_tls_is_off(monkeypatch):
    _set_verify(monkeypatch, False)
    calls = _record_requests(monkeypatch)
    client = PlexService("server-token", PLEX_SERVER)

    async def run():
        await client.get_watch_user_directory()  # api/users + api/v2/user
        await client._get_plex_tv_user_map()  # api/users
        await client.session.get(f"{PLEX_SERVER}/identity")

    asyncio.run(run())

    assert [url for url, _ in calls if url.startswith("https://plex.tv/")] == [
        PLEX_TV_USERS_URL,
        PLEX_TV_USER_URL,
        PLEX_TV_USERS_URL,
    ]
    assert _plex_tv_verified(calls)
    assert (f"{PLEX_SERVER}/identity", False) in calls


# 2. no unverified redirect to another origin -------------------------------


@contextmanager
def _http_server(
    route: Callable[[str], tuple[int, str | None]],
) -> Iterator[tuple[str, list[str]]]:
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            status, location = route(self.path)
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _redirecting_service() -> Iterator[tuple[str, list[str]]]:
    """A service whose /cross redirects to another origin and /same to /final."""
    with _http_server(lambda _path: (200, None)) as (other, other_hits):

        def route(path: str) -> tuple[int, str | None]:
            if path == "/cross":
                return 302, f"{other}/elsewhere"
            if path == "/same":
                return 302, "/final"
            return 200, None

        with _http_server(route) as (service, _hits):
            yield service, other_hits


def _get(*urls: str) -> list[niquests.Response]:
    async def run():
        async with service_session() as session:
            return [await session.get(url, timeout=5) for url in urls]

    return asyncio.run(run())


def test_unverified_session_does_not_follow_cross_origin_redirects(monkeypatch):
    _set_verify(monkeypatch, False)
    with _redirecting_service() as (service, other_hits):
        cross, same = _get(f"{service}/cross", f"{service}/same")

    assert cross.status_code == 302 and other_hits == []
    assert same.status_code == 200 and same.url == f"{service}/final"


def test_verified_session_still_follows_cross_origin_redirects(monkeypatch):
    _set_verify(monkeypatch, True)
    with _redirecting_service() as (service, other_hits):
        (cross,) = _get(f"{service}/cross")

    assert cross.status_code == 200 and other_hits == ["/elsewhere"]


# 3. a custom CA bundle takes precedence ------------------------------------


@pytest.mark.parametrize("name", CA_BUNDLE_VARS)
def test_ca_bundle_takes_precedence_over_service_tls_verify(name, monkeypatch):
    _set_verify(monkeypatch, False)
    monkeypatch.setenv(name, "/certs/ca.pem")

    assert service_tls_unverified() is False
    assert service_session().verify is True


def _plex_provider(service_config_id: int = 1) -> MediaAuthProvider:
    return MediaAuthProvider(
        service_config_id, Service.PLEX, "plex", PLEX_SERVER, "redirect"
    )


def _plex_user_import_requests(monkeypatch) -> list[tuple[str, object]]:
    calls = _record_requests(monkeypatch)
    asyncio.run(media_user_import.discover_import_users(_plex_provider(), "token"))
    return calls


def _plex_media_login_requests(monkeypatch) -> list[tuple[str, object]]:
    calls = _record_requests(monkeypatch)

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
        async with sessions() as db:
            config = ServiceConfig(
                service_type=Service.PLEX,
                name="plex",
                base_url=PLEX_SERVER,
                api_key="owner-token",
                enabled=True,
            )
            db.add(config)
            await db.commit()
            await authenticate_plex_token(
                db, provider=_plex_provider(config.id), plex_user_token="owner-token"
            )
        await engine.dispose()

    asyncio.run(run())
    return calls


@pytest.mark.parametrize(
    "flow", [_plex_user_import_requests, _plex_media_login_requests]
)
@pytest.mark.parametrize(
    ("ca_bundle", "server_verify"), [(None, False), ("/certs/ca.pem", True)]
)
def test_media_login_and_user_import_scope_tls_bypass_to_the_server(
    flow, ca_bundle, server_verify, monkeypatch
):
    _set_verify(monkeypatch, False, ca_bundle)

    calls = flow(monkeypatch)

    assert (f"{PLEX_SERVER}/identity", server_verify) in calls
    assert _plex_tv_verified(calls)
