from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import niquests
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_candidate_delete_failure_diagnostics import (
    FakeSonarr,
    _make_session,
    _patch_services,
    _seed_live_series_candidate,
)

from backend.core.settings import settings
from backend.core.utils.request import (
    CrossOriginRedirectError,
    service_session,
    service_tls_unverified,
)
from backend.database import Base
from backend.database.models import ReclaimCandidate, Series, ServiceConfig
from backend.enums import Service
from backend.services import media_user_import
from backend.services.emby import EmbyService
from backend.services.jellyfin import JellyfinService
from backend.services.media_auth import (
    PLEX_TV_USER_URL,
    PLEX_TV_USERS_URL,
    MediaAuthProvider,
    authenticate_plex_token,
)
from backend.services.plex import PlexService
from backend.services.radarr import RadarrClient
from backend.tasks import cleanup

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


# 2. a cross-origin redirect fails loudly -----------------------------------


@contextmanager
def _http_server(
    route: Callable[[str], tuple[int, str | None]],
) -> Iterator[tuple[str, list[str]]]:
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            hits.append(f"{self.command} {self.path}")
            status, location = route(self.path)
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_DELETE = _respond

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
    """A service that redirects /same to /final and everything else, deletes
    included, to another origin (the same host on another port)."""
    with _http_server(lambda _path: (200, None)) as (other, other_hits):

        def route(path: str) -> tuple[int, str | None]:
            if path == "/same":
                return 302, "/final"
            if path == "/final":
                return 200, None
            return 302, f"{other}/elsewhere"

        with _http_server(route) as (service, _hits):
            yield service, other_hits


def _get(url: str) -> niquests.Response:
    async def run():
        async with service_session() as session:
            return await session.get(url, timeout=5)

    return asyncio.run(run())


def test_unverified_session_refuses_cross_origin_redirects(monkeypatch):
    _set_verify(monkeypatch, False)
    with _redirecting_service() as (service, other_hits):
        with pytest.raises(CrossOriginRedirectError, match="another origin"):
            _get(f"{service}/cross")
        same = _get(f"{service}/same")

    assert other_hits == []
    assert same.status_code == 200 and same.url == f"{service}/final"


def test_verified_session_still_follows_cross_origin_redirects(monkeypatch):
    _set_verify(monkeypatch, True)
    with _redirecting_service() as (service, other_hits):
        cross = _get(f"{service}/cross")

    assert cross.status_code == 200 and other_hits == ["GET /elsewhere"]


@pytest.mark.parametrize("client_class", [PlexService, JellyfinService, EmbyService])
def test_media_server_delete_fails_when_redirect_is_blocked(client_class, monkeypatch):
    _set_verify(monkeypatch, False)
    with _redirecting_service() as (service, other_hits):
        client = client_class("token", service)
        with pytest.raises(ValueError, match="another origin"):
            asyncio.run(client.delete_item("77"))

    assert other_hits == []


def test_cleanup_keeps_candidate_when_media_server_redirect_is_blocked(monkeypatch):
    _set_verify(monkeypatch, False)

    async def run(service: str) -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                candidate_id = await _seed_live_series_candidate(
                    db, sonarr_series_id=None, plex_item_id="77"
                )
            _patch_services(
                monkeypatch,
                sonarr=FakeSonarr(),
                main_media_server=PlexService("token", service),
            )

            deleted, failed = await cleanup.delete_specific_candidates(
                [candidate_id], approved_by="tester"
            )

            assert (deleted, failed) == (0, 1)
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_id)
                assert candidate is not None
                assert "another origin" in (candidate.last_delete_error or "")
                series = await db.get(Series, candidate.series_id)
                assert series is not None and series.removed_at is None
        finally:
            await engine.dispose()

    with _redirecting_service() as (service, other_hits):
        asyncio.run(run(service))

    assert other_hits == []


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
        sessions = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )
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
