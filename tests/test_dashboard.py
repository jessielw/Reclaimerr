from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.routes.dashboard import get_dashboard, router
from backend.core.auth import get_current_user
from backend.database import Base, get_db
from backend.database.models import Movie, ReclaimHistory, Series, TaskRun, User
from backend.enums import MediaType, PageAccess, Task, TaskStatus, UserRole


def _admin_user() -> User:
    return User(username="admin", password_hash="x", role=UserRole.ADMIN)


@pytest.mark.anyio
async def test_recently_removed_filters_deletions_and_requires_history_access() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            movie = Movie(title="Movie", tmdb_id=90, poster_url="/movie.jpg")
            movie.removed_at = datetime.now(UTC)
            series = Series(title="Show", tmdb_id=90, poster_url="/show.jpg")
            db.add_all([movie, series])

            for kind, title, action, attributes in [
                (MediaType.SERIES, "Show S01", "deleted", {"resolution": "2160p"}),
                (MediaType.MOVIE, "Movie", "deleted", None),
                (
                    MediaType.SERIES,
                    "Show S02",
                    "unmonitored",
                    {"removed_copy_resolution": "2160p"},
                ),
                (MediaType.SERIES, "Show S03", "unmonitored_only", None),
                (MediaType.MOVIE, "Moved movie", "moved", None),
                (MediaType.MOVIE, "Re-added movie", "re-added", None),
            ]:
                entry = ReclaimHistory(
                    approved_by="auto",
                    media_type=kind,
                    tmdb_id=90,
                    name=title,
                    action=action,
                    attributes=attributes,
                )
                entry.created_at = datetime(2026, 10, 1)
                db.add(entry)
            await db.commit()

            viewer = User(
                username="viewer",
                password_hash="x",
                role=UserRole.USER,
                allowed_pages=[PageAccess.DASHBOARD.value],
            )
            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[get_db] = lambda: db
            app.dependency_overrides[get_current_user] = lambda: viewer
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                url = "/api/dashboard/recently-removed"
                assert (await client.get(url)).status_code == 403
                viewer.allowed_pages.append(PageAccess.HISTORY.value)
                limited = await client.get(url, params={"limit": 2})
                assert limited.status_code == 200
                assert [row["title"] for row in limited.json()] == ["Show S02", "Movie"]
                response = await client.get(url)
                assert response.status_code == 200
                items = response.json()
                assert [row["title"] for row in items] == [
                    "Show S02",
                    "Movie",
                    "Show S01",
                ]
                assert [row["poster_url"] for row in items] == [
                    "/show.jpg",
                    "/movie.jpg",
                    "/show.jpg",
                ]
                assert [row["copy_resolution"] for row in items] == [
                    "2160p",
                    None,
                    None,
                ]
                assert items[0]["removed_at"] == "2026-10-01T00:00:00Z"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_dashboard_totals_exclude_soft_deleted_media() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    session_maker = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_maker() as db:
        user = _admin_user()
        removed_movie = Movie(title="Removed Movie", tmdb_id=2, size=200)
        removed_movie.removed_at = datetime.now(UTC)
        removed_series = Series(title="Removed Series", tmdb_id=4, size=400)
        removed_series.removed_at = datetime.now(UTC)
        db.add_all(
            [
                user,
                Movie(title="Active Movie", tmdb_id=1, size=100),
                removed_movie,
                Series(title="Active Series", tmdb_id=3, size=300),
                removed_series,
            ]
        )
        await db.flush()

        response = await get_dashboard(current_user=user, db=db)

    await engine.dispose()

    assert response.kpis.total_movies == 1
    assert response.kpis.total_series == 1
    assert response.kpis.total_movies_size_bytes == 100
    assert response.kpis.total_series_size_bytes == 300


@pytest.mark.anyio
async def test_dashboard_materializes_provider_rating_task_history() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    session_maker = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with session_maker() as db:
        user = _admin_user()
        db.add_all(
            [
                user,
                TaskRun(
                    task=Task.MDBLIST_RATINGS_REFRESH,
                    status=TaskStatus.COMPLETED,
                ),
            ]
        )
        await db.flush()

        response = await get_dashboard(current_user=user, db=db)

    await engine.dispose()

    assert any(
        item.title == "Refresh MDBList Ratings completed" for item in response.activity
    )
