from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from granian.utils.proxies import wrap_asgi_with_proxy_headers
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.api.routes.account import router as account_router
from backend.api.routes.auth import router as auth_router
from backend.api.routes.background_jobs import router as background_jobs_router
from backend.api.routes.calendar import router as calendar_router
from backend.api.routes.dashboard import router as dashboard_router
from backend.api.routes.delete_requests import router as delete_requests_router
from backend.api.routes.diagnostics import router as diagnostics_router
from backend.api.routes.duplicates import router as duplicates_router
from backend.api.routes.info import router as info_router
from backend.api.routes.media import router as media_router
from backend.api.routes.protected import router as protected_router
from backend.api.routes.requests import router as requests_router
from backend.api.routes.rules import router as rules_router
from backend.api.routes.scheduled_deletions import router as scheduled_deletions_router
from backend.api.routes.settings import router as settings_router
from backend.api.routes.setup import router as setup_router
from backend.api.routes.storage import router as storage_router
from backend.api.routes.system import router as system_router
from backend.api.routes.tasks import router as tasks_router
from backend.api.routes.v1 import router as external_api_router
from backend.api.routes.v1.docs import (
    DOCS_ASSETS_DIR,
    DOCS_ASSETS_URL,
    redoc_html,
    swagger_ui_html,
)
from backend.api.utils.exception_handlers import register_exception_handlers
from backend.api.utils.middleware import (
    cors_middleware,
    oidc_session_middleware,
    security_headers_middleware,
    setup_guard_middleware,
    sliding_session_middleware,
)
from backend.core.__version__ import __version__
from backend.core.auth import ORIGINAL_CLIENT_HOST_STATE_KEY
from backend.core.logger import LOG
from backend.core.service_bootstrap import load_enabled_services
from backend.core.service_manager import service_manager
from backend.core.settings import settings
from backend.core.utils.request import service_tls_unverified
from backend.core.worker import start_worker_pool
from backend.database import async_db, close_db, init_db
from backend.jobs.queue import reset_stale_jobs
from backend.scheduler import shutdown_scheduler, start_scheduler
from backend.services.admin_notices import (
    sync_forward_auth_fallback_notice,
    sync_login_recovery_notice,
)
from backend.services.lifecycle_webhooks import recover_pending_webhook_deliveries
from backend.services.notification_destinations import (
    sync_pending_destination_notice,
)
from backend.services.watch_identity import seed_watch_user_aliases_if_empty
from backend.utils.create_admin import create_initial_admin

limiter = Limiter(key_func=get_remote_address)


def _wrap_proxy_headers(
    asgi_app: ASGIApp, *, trusted_hosts: list[str] | str
) -> ASGIApp:
    """Return an ASGI3-compatible proxy-header wrapper for the given app."""
    wrapped_app = wrap_asgi_with_proxy_headers(
        asgi_app,
        trusted_hosts=trusted_hosts,
    )

    async def _asgi(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            client = scope.get("client")
            if client:
                state = scope.setdefault("state", {})
                state[ORIGINAL_CLIENT_HOST_STATE_KEY] = str(client[0])
        await wrapped_app(scope, receive, send)

    return _asgi


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Initialize client manager on startup."""
    worker_tasks: list[asyncio.Task[Any]] = []
    # Holds strong references so fire-and-forget startup work is not collected.
    background_tasks: list[asyncio.Task[Any]] = []
    scheduler_started = False

    try:
        LOG.set_log_level(settings.log_level_enum)
        LOG.info("Starting reclaimerr API server")
        LOG.info(f"Log level: {settings.log_level_enum}")

        if settings.cors_origins == "*":
            LOG.warning(
                "CORS is configured to allow ALL origins ('*'). "
                "This is insecure for production. Set CORS_ORIGINS to your frontend URL."
            )

        if settings.forward_auth_enabled:
            LOG.info(
                "Trusted proxy authentication enabled using header "
                f"{settings.forward_auth_user_header} from "
                f"{', '.join(settings.forward_auth_trusted_proxies_list)}"
            )
            if settings.forward_auth_allow_local_fallback:
                LOG.warning(
                    "FORWARD_AUTH_ALLOW_LOCAL_FALLBACK is enabled. An unrecognised "
                    "proxy identity will fall back to local password login. Remove "
                    "this variable once the matching user exists."
                )

        if service_tls_unverified():
            LOG.warning(
                "SERVICE_TLS_VERIFY is false: TLS certificates of configured services "
                "are not verified. Use only on a network you trust."
            )
        elif not settings.service_tls_verify:
            LOG.info("SERVICE_TLS_VERIFY=false is ignored: a CA bundle is set")

        # init db
        await init_db()

        # check if admin account needs created
        await create_initial_admin()

        # Recovery mode is only meaningful while forward auth is on; with it off
        # the fallback is inert and a notice would be noise.
        async with async_db() as session:
            await sync_forward_auth_fallback_notice(
                session,
                fallback_active=(
                    settings.forward_auth_enabled
                    and settings.forward_auth_allow_local_fallback
                ),
            )
            await sync_login_recovery_notice(
                session, recovery_active=settings.auth_force_local_login
            )
            # destinations saved before approvals existed need an admin's review
            await sync_pending_destination_notice(session)
            await session.commit()

        # load service configs from database and initialize clients
        await load_enabled_services()

        # Register playback-user identities in the background so requester
        # watch rules work on the first preview after an upgrade rather than
        # waiting for the periodic playback refresh. Provider round-trips must
        # not delay startup, so this is not awaited.
        background_tasks.append(asyncio.create_task(seed_watch_user_aliases_if_empty()))

        # start scheduler
        await start_scheduler()
        scheduler_started = True

        # reset any jobs left in RUNNING state from a previous process
        await reset_stale_jobs()
        await recover_pending_webhook_deliveries()

        # Durable command executors run as lightweight asyncio tasks in this one
        # API process. Compatibility aware claiming prevents conflicting work
        host_pid = f"{socket.gethostname()}:{os.getpid()}"
        worker_tasks = start_worker_pool(host_pid, settings.command_workers)
        LOG.info(
            f"Started {settings.command_workers} durable background command executor(s)"
        )

        LOG.info("reclaimerr API ready")

        yield

    except Exception as e:
        LOG.exception(f"Error in API lifespan: {e}")
        raise
    finally:
        LOG.info("Shutting down reclaimerr API")

        for background_task in background_tasks:
            background_task.cancel()

        for worker_task in worker_tasks:
            worker_task.cancel()
        worker_results = await asyncio.gather(*worker_tasks, return_exceptions=True)
        for worker_result in worker_results:
            if isinstance(worker_result, Exception) and not isinstance(
                worker_result, asyncio.CancelledError
            ):
                LOG.error(
                    f"Background command executor exited unexpectedly: {worker_result}",
                )

        if scheduler_started:
            await shutdown_scheduler()

        await service_manager.clear_all()
        await close_db()

        LOG.info("reclaimerr API shutdown complete")
        LOG.stop()  # flush and join the logging background thread


fastapi_app = FastAPI(
    title="reclaimerr API",
    description="Media server cleanup and deletion management tool",
    version=str(__version__),
    lifespan=lifespan,
    # replaced below with pages that load vendored assets instead of the CDN
    docs_url=None,
    redoc_url=None,
)

# register exception handlers
register_exception_handlers(fastapi_app)

# setup limiter
fastapi_app.state.limiter = limiter

# add middleware (order matters: outermost middleware added last)
cors_middleware(fastapi_app)
security_headers_middleware(fastapi_app)
oidc_session_middleware(fastapi_app)
sliding_session_middleware(fastapi_app)
setup_guard_middleware(fastapi_app)

# routers
fastapi_app.include_router(setup_router)
fastapi_app.include_router(info_router)
fastapi_app.include_router(settings_router)
fastapi_app.include_router(dashboard_router)
fastapi_app.include_router(calendar_router)
fastapi_app.include_router(storage_router)
fastapi_app.include_router(auth_router)
fastapi_app.include_router(rules_router)
fastapi_app.include_router(account_router)
fastapi_app.include_router(tasks_router)
fastapi_app.include_router(background_jobs_router)
fastapi_app.include_router(media_router)
fastapi_app.include_router(scheduled_deletions_router)
fastapi_app.include_router(requests_router)
fastapi_app.include_router(delete_requests_router)
fastapi_app.include_router(diagnostics_router)
fastapi_app.include_router(duplicates_router)
fastapi_app.include_router(protected_router)
fastapi_app.include_router(system_router)
fastapi_app.include_router(external_api_router)


@fastapi_app.get("/docs", include_in_schema=False)
async def internal_api_swagger(request: Request) -> HTMLResponse:
    return swagger_ui_html(
        request, "/openapi.json", f"{fastapi_app.title} - Swagger UI"
    )


@fastapi_app.get("/redoc", include_in_schema=False)
async def internal_api_redoc(request: Request) -> HTMLResponse:
    return redoc_html(request, "/openapi.json", f"{fastapi_app.title} - ReDoc")


# mount static files LAST
fastapi_app.mount(
    "/static", StaticFiles(directory=settings.static_dir_path), name="static"
)
fastapi_app.mount(
    "/avatars", StaticFiles(directory=settings.avatars_dir_path), name="avatars"
)
fastapi_app.mount(
    DOCS_ASSETS_URL, StaticFiles(directory=DOCS_ASSETS_DIR), name="docs-assets"
)


def _resolve_spa_file(fe_dist_root: Path, full_path: str) -> Path:
    """Map an SPA request path to a file to serve.

    Resolves the requested path and requires it to stay inside the built
    frontend directory, so ``../`` traversal or absolute paths cannot read
    arbitrary files off the host (CWE-22). Anything that escapes the dist
    directory, or is not a real file, falls back to the SPA entrypoint.
    """
    candidate = (fe_dist_root / full_path).resolve()
    if candidate.is_file() and candidate.is_relative_to(fe_dist_root):
        return candidate
    return fe_dist_root / "index.html"


# serve built frontend (desktop mode) when FRONTEND_DIST is set
if settings.frontend_dist and settings.frontend_dist.is_dir():
    fe_dist = settings.frontend_dist
    fe_dist_root = fe_dist.resolve()
    fastapi_app.mount(
        "/assets", StaticFiles(directory=fe_dist / "assets"), name="frontend-assets"
    )

    @fastapi_app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        return FileResponse(_resolve_spa_file(fe_dist_root, full_path))


app = _wrap_proxy_headers(
    fastapi_app.__call__,
    trusted_hosts=settings.proxy_trusted_hosts_list,
)
