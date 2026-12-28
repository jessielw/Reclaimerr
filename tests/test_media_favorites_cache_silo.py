from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.media_favorites_cache as favorites_cache_module
from backend.database import Base
from backend.database.models import MediaFavorite, ServiceConfig
from backend.enums import MediaType, Service
from backend.services.silo import SiloClient


def _new_silo_service(
    name: str = "silo-linked", *, enabled: bool = True
) -> ServiceConfig:
    return ServiceConfig(
        service_type=Service.SILO,
        name=name,
        base_url="http://silo.local:8080",
        api_key="silo-admin-key",
        enabled=enabled,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("42", 42),
        (" 42 ", 42),
        (42, 42),
        ("0", None),
        (0, None),
        (-5, None),
        (True, None),
        (False, None),
        (None, None),
        ("²", None),
        ("not-an-int", None),
    ],
)
def test_silo_parse_tmdb_id_handles_edge_cases(
    raw: object, expected: int | None
) -> None:
    assert SiloClient._parse_tmdb_id(raw) == expected


def test_silo_client_paginates_admin_profile_favorites_and_watchlist(
    monkeypatch,
) -> None:
    async def run() -> None:
        client = SiloClient("test-key", "http://silo.local:8080")
        calls: list[tuple[str, dict[str, str] | None]] = []

        async def fake_get(
            path: str,
            params: dict[str, str] | None = None,
            *,
            profile_id: str | None = None,
        ) -> dict[str, object]:
            assert profile_id is None
            calls.append((path, params))
            if path == "admin/users/7/profiles":
                return {
                    "items": [
                        {"id": "prof-1", "name": "Alice", "is_primary": True},
                        {"id": "prof-2", "name": "Kids", "is_primary": False},
                    ]
                }
            if path == "admin/users/7/profiles/prof-1/catalog":
                assert (params or {}).get("type") == "video"
                assert (params or {}).get("skip_total") == "true"
                source = (params or {}).get("source")
                if source == "favorites":
                    return {
                        "items": [
                            {"type": "movie", "tmdb_id": "101"},
                            {"type": "audiobook", "tmdb_id": "999"},
                        ],
                        "page": {"has_more": False},
                    }
                if source == "watchlist":
                    if (params or {}).get("cursor") == "c2":
                        return {
                            "items": [
                                {"type": "series", "tmdb_id": "301"},
                                {"type": "movie", "tmdb_id": "²"},
                            ],
                            "page": {"has_more": False},
                        }
                    return {
                        "items": [
                            {"type": "movie", "tmdb_id": "101"},
                            {"type": "movie", "tmdb_id": "102"},
                        ],
                        "page": {"has_more": True, "next_cursor": "c2"},
                    }
            if path == "admin/users/7/profiles/prof-2/catalog":
                if (params or {}).get("source") == "favorites":
                    return {
                        "items": [{"type": "movie", "tmdb_id": "205"}],
                        "page": {"has_more": False},
                    }
                return {"items": [], "page": {"has_more": False}}
            raise AssertionError(f"unexpected call: {path} {params}")

        monkeypatch.setattr(client, "_get", fake_get)
        try:
            (
                result,
                profile_count,
            ) = await client.get_account_favorite_and_watchlist_tmdb_ids("7")
            assert profile_count == 2
            assert result == {
                MediaType.MOVIE: {101, 102, 205},
                MediaType.SERIES: {301},
            }
            assert any(
                path == "admin/users/7/profiles/prof-1/catalog"
                and (params or {}).get("source") == "watchlist"
                and (params or {}).get("cursor") == "c2"
                for path, params in calls
            )
        finally:
            await client.close()

    asyncio.run(run())


def test_refresh_snapshot_imports_silo_favorites_skips_disabled_and_dedups_lookup(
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
            silo = _new_silo_service()
            db_session.add(silo)
            await db_session.commit()
            await db_session.refresh(silo)

            # Existing Plex row for alice on the same movie (101) to test lookup dedup.
            db_session.add(
                MediaFavorite(
                    media_type=MediaType.MOVIE,
                    tmdb_id=101,
                    username="alice",
                    username_normalized="alice",
                    source_service=Service.PLEX,
                    source_service_config_id=99,
                )
            )
            await db_session.commit()

            monkeypatch.setattr(
                SiloClient,
                "get_admin_users_capabilities",
                AsyncMock(return_value={"profile_catalog": True}),
            )
            monkeypatch.setattr(
                SiloClient,
                "get_accounts",
                AsyncMock(
                    return_value=[
                        {"id": "1", "username": "alice", "enabled": True},
                        {"id": "2", "username": "bob", "enabled": True},
                        {"id": "3", "username": "disabled_user", "enabled": False},
                    ]
                ),
            )

            async def fake_fetch(
                self: SiloClient, user_id: str
            ) -> tuple[dict[MediaType, set[int]], int]:
                if user_id == "1":
                    return {MediaType.MOVIE: {101, 102}, MediaType.SERIES: {301}}, 1
                return {MediaType.MOVIE: {205}, MediaType.SERIES: set()}, 1

            monkeypatch.setattr(
                SiloClient,
                "get_account_favorite_and_watchlist_tmdb_ids",
                fake_fetch,
            )

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            ok, error = await cache.refresh_snapshot(all_servers=[silo])
            assert ok is True
            assert error is None

            silo_rows = (
                (
                    await db_session.execute(
                        select(MediaFavorite)
                        .where(MediaFavorite.source_service == Service.SILO)
                        .order_by(
                            MediaFavorite.username.asc(),
                            MediaFavorite.media_type.asc(),
                            MediaFavorite.tmdb_id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert [(r.username, r.media_type, r.tmdb_id) for r in silo_rows] == [
                ("alice", MediaType.MOVIE, 101),
                ("alice", MediaType.MOVIE, 102),
                ("alice", MediaType.SERIES, 301),
                ("bob", MediaType.MOVIE, 205),
            ]

            users = await cache.get_favorites_user_lookup(force_refresh=True)
            assert users == [
                {
                    "username": "alice",
                    "has_favorites": True,
                    "favorites_count": 3,
                    "source_count": 2,
                    "sources": ["plex", "silo"],
                },
                {
                    "username": "bob",
                    "has_favorites": True,
                    "favorites_count": 1,
                    "source_count": 1,
                    "sources": ["silo"],
                },
            ]

        await engine.dispose()

    asyncio.run(run())


def test_refresh_snapshot_prunes_disabled_silo_with_explicit_servers(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            session_maker = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(favorites_cache_module, "async_db", session_maker)

            async with session_maker() as session:
                disabled = _new_silo_service("disabled", enabled=False)
                omitted = _new_silo_service("active-omitted")
                refreshed = _new_silo_service("active-refreshed")
                session.add_all([disabled, omitted, refreshed])
                await session.flush()
                session.add_all(
                    MediaFavorite(
                        media_type=MediaType.MOVIE,
                        tmdb_id=tmdb_id,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.SILO,
                        source_service_config_id=config.id,
                    )
                    for config, tmdb_id in [(disabled, 101), (omitted, 202)]
                )
                await session.commit()

            monkeypatch.setattr(
                SiloClient,
                "get_admin_users_capabilities",
                AsyncMock(return_value={"profile_catalog": True}),
            )
            monkeypatch.setattr(SiloClient, "get_accounts", AsyncMock(return_value=[]))

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            assert await cache.refresh_snapshot(all_servers=[refreshed]) == (True, None)

            async with session_maker() as session:
                assert (await session.scalars(select(MediaFavorite.tmdb_id))).all() == [
                    202
                ]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_refresh_snapshot_dedups_colliding_usernames_and_stale_rows(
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
            silo = _new_silo_service()
            db_session.add(silo)
            await db_session.commit()
            await db_session.refresh(silo)

            db_session.add_all(
                [
                    MediaFavorite(
                        media_type=MediaType.MOVIE,
                        tmdb_id=101,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.SILO,
                        source_service_config_id=silo.id,
                    ),
                    MediaFavorite(
                        media_type=MediaType.MOVIE,
                        tmdb_id=555,
                        username="alice",
                        username_normalized="alice",
                        source_service=Service.SILO,
                        source_service_config_id=silo.id,
                    ),
                ]
            )
            await db_session.commit()

            monkeypatch.setattr(
                SiloClient,
                "get_admin_users_capabilities",
                AsyncMock(return_value={"profile_catalog": True}),
            )
            monkeypatch.setattr(
                SiloClient,
                "get_accounts",
                AsyncMock(
                    return_value=[
                        {"id": "1", "username": "Alice", "enabled": True},
                        {"id": "2", "username": "alice", "enabled": True},
                    ]
                ),
            )

            async def fake_fetch(
                self: SiloClient, user_id: str
            ) -> tuple[dict[MediaType, set[int]], int]:
                if user_id == "1":
                    return {MediaType.MOVIE: {101, 202}, MediaType.SERIES: set()}, 1
                raise RuntimeError("transient error")

            monkeypatch.setattr(
                SiloClient,
                "get_account_favorite_and_watchlist_tmdb_ids",
                fake_fetch,
            )

            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            ok, error = await cache.refresh_snapshot(all_servers=[silo])
            assert ok is True
            assert error is None

            rows = (
                (
                    await db_session.execute(
                        select(MediaFavorite).order_by(MediaFavorite.tmdb_id.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert [(r.username_normalized, r.tmdb_id) for r in rows] == [
                ("alice", 101),
                ("alice", 202),
                ("alice", 555),
            ]

        await engine.dispose()

    asyncio.run(run())


def test_refresh_snapshot_keeps_stale_rows_when_profile_catalog_unsupported_or_zero_profile_masks_failure(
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
            silo = _new_silo_service()
            db_session.add(silo)
            await db_session.commit()
            await db_session.refresh(silo)

            db_session.add(
                MediaFavorite(
                    media_type=MediaType.MOVIE,
                    tmdb_id=555,
                    username="bob",
                    username_normalized="bob",
                    source_service=Service.SILO,
                    source_service_config_id=silo.id,
                )
            )
            await db_session.commit()

            # Case 1: server does not advertise profile_catalog.
            monkeypatch.setattr(
                SiloClient,
                "get_admin_users_capabilities",
                AsyncMock(return_value={"profile_catalog": False}),
            )
            cache = favorites_cache_module.MediaFavoritesSnapshotCache()
            ok, error = await cache.refresh_snapshot(all_servers=[silo])
            assert ok is False
            assert error is not None

            # Case 2: 0-profile account succeeds while the only profile-owning account fails.
            monkeypatch.setattr(
                SiloClient,
                "get_admin_users_capabilities",
                AsyncMock(return_value={"profile_catalog": True}),
            )
            monkeypatch.setattr(
                SiloClient,
                "get_accounts",
                AsyncMock(
                    return_value=[
                        {"id": "1", "username": "empty_user", "enabled": True},
                        {"id": "2", "username": "bob", "enabled": True},
                    ]
                ),
            )

            async def fake_fetch(
                self: SiloClient, user_id: str
            ) -> tuple[dict[MediaType, set[int]], int]:
                if user_id == "1":
                    return {MediaType.MOVIE: set(), MediaType.SERIES: set()}, 0
                raise RuntimeError("catalog unavailable")

            monkeypatch.setattr(
                SiloClient,
                "get_account_favorite_and_watchlist_tmdb_ids",
                fake_fetch,
            )

            ok2, error2 = await cache.refresh_snapshot(all_servers=[silo])
            assert ok2 is False
            assert error2 is not None

            rows = (await db_session.execute(select(MediaFavorite))).scalars().all()
            assert [(r.username, r.tmdb_id) for r in rows] == [("bob", 555)]

        await engine.dispose()

    asyncio.run(run())
