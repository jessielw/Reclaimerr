from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.media_favorites_cache as favorites_cache_module
from backend.core.encryption import fer_encrypt
from backend.database import Base
from backend.database.models import (
    MediaFavorite,
    MediaUserIdentity,
    ServiceConfig,
    User,
)
from backend.enums import MediaType, Service, UserRole
from backend.services.seerr import SeerrClient, SeerrUser


def _new_seerr_service(name: str = "seerr-main") -> ServiceConfig:
    return ServiceConfig(
        service_type=Service.SEERR,
        name=name,
        base_url="http://seerr.local:5055",
        api_key="seerr-api-key",
        enabled=True,
    )


def _new_plex_service(name: str = "plex-main") -> ServiceConfig:
    return ServiceConfig(
        service_type=Service.PLEX,
        name=name,
        base_url="http://plex.local:32400",
        api_key="plex-server-token",
        enabled=True,
    )


def test_seerr_client_get_user_watchlist_paginates_and_filters(monkeypatch) -> None:
    async def run() -> None:
        client = SeerrClient(api_key="k", base_url="http://seerr.local")
        pages: dict[int, dict[str, Any]] = {
            1: {
                "page": 1,
                "totalPages": 3,
                "totalResults": 41,
                "results": [
                    {"tmdbId": 101, "mediaType": "movie", "title": "Movie A"},
                    {"tmdbId": 202, "mediaType": "tv", "title": "Show B"},
                    {"tmdbId": 0, "mediaType": "movie"},
                    {"tmdbId": 999, "mediaType": "person"},
                ],
            },
            2: {
                "page": 2,
                "totalPages": 3,
                "totalResults": 41,
                "results": [],
            },
            3: {
                "page": 3,
                "totalPages": 3,
                "totalResults": 41,
                "results": [
                    {"tmdbId": 103, "mediaType": "movie", "title": "Movie C"},
                    {"tmdbId": 101, "mediaType": "movie", "title": "Duplicate"},
                ],
            },
        }
        seen_pages: list[int] = []

        async def fake_request(
            self: SeerrClient,
            method: str,
            endpoint: str,
            *,
            params: dict[str, Any] | None = None,
            timeout: Any = None,
            **kwargs: Any,
        ) -> tuple[int, dict[str, Any]]:
            assert method == "GET"
            assert endpoint == "user/4/watchlist"
            page = int((params or {}).get("page", 1))
            seen_pages.append(page)
            return 200, pages[page]

        monkeypatch.setattr(SeerrClient, "_make_request", fake_request)
        try:
            grouped = await client.get_user_watchlist(4)
        finally:
            await client.session.close()
        assert seen_pages == [1, 2, 3]
        assert grouped == {
            MediaType.MOVIE: {101, 103},
            MediaType.SERIES: {202},
        }

    asyncio.run(run())


def test_refresh_snapshot_imports_seerr_watchlists_and_coexists_with_plex(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )
        monkeypatch.setattr(favorites_cache_module, "async_db", session_maker)

        async with session_maker() as db_session:
            user = User(
                username="alice",
                password_hash="hashed",
                role=UserRole.USER,
                permissions=[],
            )
            plex = _new_plex_service()
            seerr = _new_seerr_service()
            db_session.add_all([user, plex, seerr])
            await db_session.commit()
            await db_session.refresh(user)
            await db_session.refresh(plex)
            await db_session.refresh(seerr)

            db_session.add(
                MediaUserIdentity(
                    source_service=Service.PLEX,
                    source_service_config_id=plex.id,
                    source_user_id="plex-1",
                    username="alice",
                    username_normalized="alice",
                    user_id=user.id,
                    email=None,
                    display_name="Alice",
                    raw={"source": "plex"},
                    plex_auth_token=fer_encrypt("plex-token-alice"),
                    last_seen_at=datetime.now(UTC),
                )
            )
            await db_session.commit()

            async def fake_plex_fetch(
                self: favorites_cache_module.MediaFavoritesSnapshotCache,
                plex_user_token: str,
            ) -> dict[MediaType, set[int]]:
                return {MediaType.MOVIE: {101}, MediaType.SERIES: set()}

            async def fake_seerr_users(self: SeerrClient) -> list[SeerrUser]:
                return [
                    SeerrUser(
                        id=1,
                        plex_username="alice",
                        username="alice-local",
                        display_name="Alice",
                        email="alice@example.com",
                    ),
                    SeerrUser(
                        id=2,
                        plex_username="bob",
                        username=None,
                        display_name="Bob",
                        email="bob@example.com",
                    ),
                ]

            async def fake_seerr_watchlist(
                self: SeerrClient, user_id: int
            ) -> dict[MediaType, set[int]]:
                if user_id == 1:
                    return {MediaType.MOVIE: {101}, MediaType.SERIES: {301}}
                return {MediaType.MOVIE: {201}, MediaType.SERIES: set()}

            monkeypatch.setattr(
                favorites_cache_module.MediaFavoritesSnapshotCache,
                "_fetch_plex_watchlist_tmdb_ids",
                fake_plex_fetch,
            )
            monkeypatch.setattr(SeerrClient, "get_all_users", fake_seerr_users)
            monkeypatch.setattr(SeerrClient, "get_user_watchlist", fake_seerr_watchlist)

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            ok, error = await cache.refresh_snapshot(all_servers=[plex, seerr])
            assert ok is True
            assert error is None

            rows = (
                (
                    await db_session.execute(
                        select(MediaFavorite).order_by(
                            MediaFavorite.source_service.asc(),
                            MediaFavorite.username_normalized.asc(),
                            MediaFavorite.tmdb_id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            got = [
                (r.source_service, r.username_normalized, r.media_type, r.tmdb_id)
                for r in rows
            ]
            assert got == [
                (Service.PLEX, "alice", MediaType.MOVIE, 101),
                (Service.SEERR, "alice", MediaType.MOVIE, 101),
                (Service.SEERR, "alice", MediaType.SERIES, 301),
                (Service.SEERR, "bob", MediaType.MOVIE, 201),
            ]

        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("failed_total_pages", [None, 0, 101])
def test_refresh_snapshot_seerr_preserves_stale_rows_on_incomplete_watchlist(
    monkeypatch,
    failed_total_pages: int | None,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )
        monkeypatch.setattr(favorites_cache_module, "async_db", session_maker)

        async with session_maker() as db_session:
            seerr = _new_seerr_service()
            db_session.add(seerr)
            await db_session.commit()
            await db_session.refresh(seerr)

            db_session.add(
                MediaFavorite(
                    media_type=MediaType.MOVIE,
                    tmdb_id=777,
                    username="bob",
                    username_normalized="bob",
                    source_service=Service.SEERR,
                    source_service_config_id=seerr.id,
                )
            )
            await db_session.commit()

            async def fake_seerr_users(self: SeerrClient) -> list[SeerrUser]:
                return [
                    SeerrUser(
                        id=1,
                        username=None,
                        display_name="Alice",
                        plex_username="alice",
                    ),
                    SeerrUser(
                        id=2,
                        username=None,
                        display_name="Bob",
                        plex_username="bob",
                    ),
                ]

            async def fake_request(
                self: SeerrClient, method: str, endpoint: str, **kwargs: Any
            ) -> tuple[int, dict[str, Any]]:
                assert method == "GET"
                assert kwargs["params"] == {"page": 1}
                if endpoint == "user/2/watchlist":
                    if failed_total_pages is None:
                        raise RuntimeError("upstream timeout")
                    return 200, {
                        "totalPages": failed_total_pages,
                        "results": (
                            [{"tmdbId": 888, "mediaType": "movie"}]
                            if failed_total_pages
                            else []
                        ),
                    }
                assert endpoint == "user/1/watchlist"
                return 200, {
                    "totalPages": 1,
                    "results": [{"tmdbId": 555, "mediaType": "movie"}],
                }

            monkeypatch.setattr(SeerrClient, "get_all_users", fake_seerr_users)
            monkeypatch.setattr(SeerrClient, "_make_request", fake_request)

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            ok, error = await cache.refresh_snapshot(all_servers=[seerr])
            assert ok is True
            assert error is None

            rows = (
                (
                    await db_session.execute(
                        select(MediaFavorite).order_by(
                            MediaFavorite.username_normalized.asc(),
                            MediaFavorite.tmdb_id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert [(r.username_normalized, r.tmdb_id) for r in rows] == [
                ("alice", 555),
                ("bob", 777),
            ]

        await engine.dispose()

    asyncio.run(run())


def test_seerr_client_get_user_watchlist_raises_on_malformed_payload(
    monkeypatch,
) -> None:
    async def run() -> None:
        client = SeerrClient(api_key="k", base_url="http://seerr.local")

        async def fake_bad_request(
            self: SeerrClient,
            method: str,
            endpoint: str,
            *,
            params: dict[str, Any] | None = None,
            timeout: Any = None,
            **kwargs: Any,
        ) -> tuple[int, Any]:
            return 200, {"unexpected": True}

        monkeypatch.setattr(SeerrClient, "_make_request", fake_bad_request)
        try:
            await client.get_user_watchlist(4)
        except ValueError:
            pass
        else:
            raise AssertionError("Expected ValueError for missing results list")
        finally:
            await client.session.close()

    asyncio.run(run())


def test_sync_media_servers_only_still_refreshes_seerr_and_prunes_disabled(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )
        monkeypatch.setattr(favorites_cache_module, "async_db", session_maker)

        async with session_maker() as db_session:
            plex = _new_plex_service()
            seerr = _new_seerr_service()
            disabled_seerr = ServiceConfig(
                service_type=Service.SEERR,
                name="seerr-old",
                base_url="http://seerr-old.local:5055",
                api_key="old-key",
                enabled=False,
            )
            db_session.add_all([plex, seerr, disabled_seerr])
            await db_session.commit()
            await db_session.refresh(plex)
            await db_session.refresh(seerr)
            await db_session.refresh(disabled_seerr)

            db_session.add(
                MediaFavorite(
                    media_type=MediaType.MOVIE,
                    tmdb_id=999,
                    username="stale_user",
                    username_normalized="stale_user",
                    source_service=Service.SEERR,
                    source_service_config_id=disabled_seerr.id,
                )
            )
            await db_session.commit()

            fetched_user_ids: list[int] = []

            async def fake_seerr_users(self: SeerrClient) -> list[SeerrUser]:
                return [
                    SeerrUser(
                        id=10,
                        username=None,
                        display_name="Bob",
                        plex_username="bob",
                        plex_id=12345,
                    ),
                    SeerrUser(
                        id=11,
                        username="local-only",
                        display_name="Local Only",
                        plex_username=None,
                        plex_id=None,
                    ),
                ]

            async def fake_seerr_watchlist(
                self: SeerrClient, user_id: int
            ) -> dict[MediaType, set[int]]:
                fetched_user_ids.append(user_id)
                return {MediaType.MOVIE: {42}, MediaType.SERIES: set()}

            monkeypatch.setattr(SeerrClient, "get_all_users", fake_seerr_users)
            monkeypatch.setattr(SeerrClient, "get_user_watchlist", fake_seerr_watchlist)

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            # Simulate sync_media() passing MEDIA_SERVERS only (no Seerr in all_servers)
            ok, error = await cache.refresh_snapshot(all_servers=[plex])
            assert ok is True
            assert error is None
            # Local-only user (id=11) must be skipped
            assert fetched_user_ids == [10]

            rows = (await db_session.execute(select(MediaFavorite))).scalars().all()
            # Disabled Seerr's stale row (999) pruned; active Seerr row (42) imported
            assert [(r.username_normalized, r.tmdb_id) for r in rows] == [("bob", 42)]

        await engine.dispose()

    asyncio.run(run())


def test_favorites_user_lookup_deduplicates_count_across_plex_and_seerr(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        session_maker = async_sessionmaker(
            engine, expire_on_commit=False, class_=AsyncSession
        )
        monkeypatch.setattr(favorites_cache_module, "async_db", session_maker)

        async with session_maker() as db_session:
            plex = _new_plex_service()
            seerr = _new_seerr_service()
            db_session.add_all([plex, seerr])
            await db_session.commit()
            await db_session.refresh(plex)
            await db_session.refresh(seerr)

            db_session.add_all(
                [
                    MediaFavorite(
                        media_type=MediaType.MOVIE,
                        tmdb_id=101,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.PLEX,
                        source_service_config_id=plex.id,
                    ),
                    MediaFavorite(
                        media_type=MediaType.MOVIE,
                        tmdb_id=101,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.SEERR,
                        source_service_config_id=seerr.id,
                    ),
                    MediaFavorite(
                        media_type=MediaType.SERIES,
                        tmdb_id=301,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.SEERR,
                        source_service_config_id=seerr.id,
                    ),
                ]
            )
            await db_session.commit()

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()

            async def fake_ensure_fresh(
                self: favorites_cache_module.MediaFavoritesSnapshotCache,
                *,
                force: bool = False,
            ) -> tuple[bool, str | None]:
                return True, None

            async def fake_live_users(
                self: favorites_cache_module.MediaFavoritesSnapshotCache,
                *,
                force_refresh: bool = False,
            ) -> dict[str, dict[str, Any]]:
                return {}

            monkeypatch.setattr(
                favorites_cache_module.MediaFavoritesSnapshotCache,
                "ensure_fresh_snapshot",
                fake_ensure_fresh,
            )
            monkeypatch.setattr(
                favorites_cache_module.MediaFavoritesSnapshotCache,
                "_load_live_users",
                fake_live_users,
            )

            lookup = await cache.get_favorites_user_lookup()
            assert len(lookup) == 1
            assert lookup[0]["username"] == "alice"
            # Distinct (media_type, tmdb_id) is 2 (movie 101 + series 301), not 3
            assert lookup[0]["favorites_count"] == 2
            assert set(lookup[0]["sources"]) == {"plex", "seerr"}

        await engine.dispose()

    asyncio.run(run())
