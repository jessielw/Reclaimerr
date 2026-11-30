from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.database import Base
from backend.database.models import (
    GeneralSettings,
    Movie,
    MovieArrRef,
    MovieVersion,
    ProtectedMedia,
    ReclaimCandidate,
    ReclaimHistory,
    ReclaimRule,
    ServiceConfig,
)
from backend.enums import MediaType, SeerrRequestStatus, Service
from backend.models.live_playback import PlaybackDeferral, PlaybackDeferred
from backend.services import notifications
from backend.services.seerr import SeerrClient
from backend.tasks import cleanup


class FakeRadarr:
    def __init__(self, movie_files: list[dict[str, Any]] | None = None) -> None:
        self.deleted: list[dict[str, Any]] = []
        self.unmonitored: list[list[int]] = []
        self.refreshed: list[list[int]] = []
        # Radarr's own moviefile records, keyed by nothing in particular - the
        # routing only cares about `id` and `path`
        self.movie_files: list[dict[str, Any]] = movie_files or []
        self.deleted_file_ids: list[list[int]] = []

    async def get_movie_files(self, movie_id: int) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self.movie_files]

    async def delete_movie_files(self, movie_file_ids: list[int]) -> None:
        self.deleted_file_ids.append(movie_file_ids)
        remaining = [
            entry
            for entry in self.movie_files
            if entry.get("id") not in set(movie_file_ids)
        ]
        self.movie_files = remaining

    async def delete_movies(
        self,
        movie_ids: list[int],
        delete_files: bool = True,
        add_import_exclusion: bool = False,
    ) -> None:
        self.deleted.append(
            {
                "movie_ids": movie_ids,
                "delete_files": delete_files,
                "add_import_exclusion": add_import_exclusion,
            }
        )

    async def unmonitor_movies(self, movie_ids: list[int]) -> None:
        self.unmonitored.append(movie_ids)

    async def rescan_movies(self, movie_ids: list[int]) -> None:
        self.refreshed.append(movie_ids)


class FailingRadarr(FakeRadarr):
    async def delete_movies(
        self,
        movie_ids: list[int],
        delete_files: bool = True,
        add_import_exclusion: bool = False,
    ) -> None:
        raise RuntimeError("radarr unavailable")


@pytest.mark.parametrize(
    "outcome", ["deferred", "failed", "disabled", "deleted", "local"]
)
def test_movie_unmonitor_requires_confirmed_removal(monkeypatch, tmp_path, outcome):
    async def run():
        folder = tmp_path / "Movie"
        source = folder / "Movie.mkv"
        if outcome == "local":
            folder.mkdir()
            source.write_bytes(b"movie")
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                movie_id, candidates, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[str(source)],
                    candidate_version_indexes=[0],
                    arr_action="unmonitor",
                    arr_movie_path=str(folder),
                    media_server_fallback_enabled=outcome != "disabled",
                )
            media = FakeMediaServer()
            if outcome in {"deferred", "local"}:
                media.delete_item = AsyncMock(
                    side_effect=PlaybackDeferred(
                        PlaybackDeferral("playback_unavailable", "2026-10-17", (1,))
                    )
                )
            elif outcome == "failed":
                media.delete_item = AsyncMock(
                    side_effect=ValueError("native removal failed")
                )
            _patch_services(monkeypatch, FakeRadarr(), config_id, media)
            monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", AsyncMock())
            if outcome == "deferred":
                with pytest.raises(PlaybackDeferred):
                    await cleanup._delete_movie_candidates(frozenset(candidates))
            else:
                count = await cleanup._delete_movie_candidates(frozenset(candidates))
                assert count == int(outcome in {"deleted", "local"})
            success = outcome in {"deleted", "local"}
            async with sessions() as db:
                assert (
                    (await db.get(Movie, movie_id)).removed_at is not None
                ) is success
                assert (
                    await db.get(ReclaimCandidate, candidates[0]) is None
                ) is success
                assert len((await db.scalars(select(ReclaimHistory))).all()) == int(
                    success
                )
            if outcome == "local":
                media.delete_item.assert_not_awaited()
                assert not source.exists()
        finally:
            await engine.dispose()

    asyncio.run(run())


class FakeMediaServer:
    def __init__(self) -> None:
        self.deleted_items: list[str] = []
        self.scanned_paths: list[str] = []

    async def delete_item(self, item_id: str) -> None:
        self.deleted_items.append(item_id)

    async def scan_item_path(self, item_path: str) -> bool:
        self.scanned_paths.append(item_path)
        return True


def _patch_services(
    monkeypatch,
    radarr: FakeRadarr | dict[int, FakeRadarr],
    config_id: int | None = None,
    media_server: FakeMediaServer | None = None,
) -> None:
    clients = radarr if isinstance(radarr, dict) else {config_id: radarr}
    monkeypatch.setattr(cleanup.service_manager, "_radarr", None)
    monkeypatch.setattr(cleanup.service_manager, "_radarr_clients", clients)
    monkeypatch.setattr(cleanup.service_manager, "_main_media_server", media_server)
    monkeypatch.setattr(cleanup.service_manager, "_jellyfin", None)
    monkeypatch.setattr(cleanup.service_manager, "_emby", None)
    monkeypatch.setattr(cleanup.service_manager, "_plex", media_server)
    monkeypatch.setattr(cleanup.service_manager, "_seerr", None)


async def _make_session(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(
        engine, expire_on_commit=False, class_=AsyncSession
    )
    monkeypatch.setattr(cleanup, "async_db", session_maker)
    return engine, session_maker


@pytest.fixture
def seerr_api(monkeypatch):
    media_info = {"id": 20, "requests": []}

    async def respond(method, endpoint, **kwargs):
        if method == "GET":
            return 200, {"mediaInfo": media_info}
        return 204, None

    request = AsyncMock(side_effect=respond)
    monkeypatch.setattr(SeerrClient, "_make_request", request)
    monkeypatch.setattr(
        cleanup.service_manager,
        "_seerr_clients",
        {1: SeerrClient(api_key="test", base_url="http://seerr.invalid")},
    )
    return media_info, request


async def _seed_movie_version_case(
    db: AsyncSession,
    *,
    version_paths: list[str],
    candidate_version_indexes: list[int],
    arr_action: str = "delete",
    media_server_fallback_enabled: bool = False,
    path_mappings: list[dict] | None = None,
    arr_movie_path: str | None = "/data/movies/Movie1",
    arr_movie_id: int = 55,
    move_destination_movies: str | None = None,
    version_library_ids: list[str] | None = None,
    protected_version_indexes: list[int] | None = None,
) -> tuple[int, list[int], int]:
    db.add(
        GeneralSettings(
            media_server_fallback_enabled=media_server_fallback_enabled,
            path_mappings=path_mappings or [],
            move_destination_movies=move_destination_movies,
        )
    )
    service_config = ServiceConfig(
        service_type=Service.RADARR,
        base_url="http://radarr",
        api_key="secret",
        name="Radarr",
        enabled=True,
    )
    movie = Movie(title="Movie1", tmdb_id=101, year=2020, size=0)
    rule = ReclaimRule(
        name="Rule",
        media_type=MediaType.MOVIE,
        enabled=True,
        target_scope="movie_version",
        definition={
            "version": 1,
            "root": {"type": "group", "op": "and", "children": []},
        },
        action={"candidate": True, "arr_action": arr_action},
    )
    db.add_all([service_config, movie, rule])
    await db.flush()

    versions: list[MovieVersion] = []
    for index, path in enumerate(version_paths, start=1):
        library_id = version_library_ids[index - 1] if version_library_ids else "lib-1"
        version = MovieVersion(
            movie_id=movie.id,
            service=Service.PLEX,
            service_item_id=f"item-{index}",
            service_media_id=f"media-{index}",
            library_id=library_id,
            library_name=f"Movies ({library_id})",
            path=path,
            size=100,
        )
        versions.append(version)
        db.add(version)
    # one row per library, so twins of one file must not inflate the total
    movie.size = len({path for path in version_paths}) * 100
    db.add(
        MovieArrRef(
            movie_id=movie.id,
            service_config_id=service_config.id,
            arr_movie_id=arr_movie_id,
            arr_movie_path=arr_movie_path,
            tmdb_id=movie.tmdb_id,
        )
    )
    await db.flush()

    for index in protected_version_indexes or []:
        db.add(
            ProtectedMedia(
                media_type=MediaType.MOVIE,
                movie_id=movie.id,
                movie_version_id=versions[index].id,
                source="manual",
                reason="kept",
                permanent=True,
            )
        )
    await db.flush()

    candidate_ids: list[int] = []
    for index in candidate_version_indexes:
        candidate = ReclaimCandidate(
            media_type=MediaType.MOVIE,
            matched_rule_ids=[rule.id],
            matched_criteria={},
            reason="cleanup",
            reason_data=[],
            movie_id=movie.id,
            movie_version_id=versions[index].id,
            estimated_space_bytes=versions[index].size,
        )
        db.add(candidate)
        await db.flush()
        candidate_ids.append(candidate.id)

    await db.commit()
    return movie.id, candidate_ids, service_config.id


async def _seed_whole_movie_case(
    db: AsyncSession,
    *,
    media_server_fallback_enabled: bool = False,
    with_arr_ref: bool = False,
) -> tuple[int, int, int | None]:
    db.add(
        GeneralSettings(
            media_server_fallback_enabled=media_server_fallback_enabled,
            default_arr_delete_behavior="remove_if_empty",
            path_mappings=[],
        )
    )
    movie = Movie(title="Movie1", tmdb_id=101, year=2020, size=100)
    db.add(movie)
    await db.flush()

    service_config_id: int | None = None
    if with_arr_ref:
        service_config = ServiceConfig(
            service_type=Service.RADARR,
            base_url="http://radarr",
            api_key="secret",
            name="Radarr",
            enabled=True,
        )
        db.add(service_config)
        await db.flush()
        service_config_id = service_config.id
        db.add(
            MovieArrRef(
                movie_id=movie.id,
                service_config_id=service_config.id,
                arr_movie_id=55,
                arr_movie_path="/data/movies/Movie1",
                tmdb_id=movie.tmdb_id,
            )
        )

    candidate = ReclaimCandidate(
        media_type=MediaType.MOVIE,
        matched_rule_ids=[],
        matched_criteria={},
        reason="manual",
        reason_data=[],
        movie_id=movie.id,
        estimated_space_bytes=movie.size,
    )
    db.add(candidate)
    await db.flush()
    await db.commit()
    return movie.id, candidate.id, service_config_id


def test_single_version_candidate_promotes_to_radarr_delete(monkeypatch) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/data/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
            async with session_maker() as db:
                assert await db.get(ReclaimCandidate, candidate_ids[0]) is None
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert movie.removed_at is not None
                versions = (await db.execute(select(MovieVersion))).scalars().all()
                assert versions == []
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("mapping_owner", ["main", "other"])
@pytest.mark.parametrize("partial", [False, True])
def test_radarr_routing_honors_media_server_config_scoped_path_mapping(
    monkeypatch, mapping_owner, partial
):
    async def run():
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/media/movies/Movie1/1080p.mkv",
                        "/media/movies/Movie1/4k.mkv",
                    ]
                    if partial
                    else ["/media/movies/Movie1/1080p.mkv"],
                    candidate_version_indexes=[0],
                    arr_movie_path="/movies/Movie1",
                )
                main = ServiceConfig(
                    service_type=Service.JELLYFIN,
                    name="Main",
                    base_url="http://jellyfin",
                    api_key="secret",
                    enabled=True,
                    is_main=True,
                )
                other = ServiceConfig(
                    service_type=Service.JELLYFIN,
                    name="Other",
                    base_url="http://other",
                    api_key="secret",
                    enabled=True,
                )
                db.add_all([main, other])
                await db.flush()
                versions = (await db.scalars(select(MovieVersion))).all()
                for version in versions:
                    version.service = Service.JELLYFIN
                settings = (await db.scalars(select(GeneralSettings))).one()
                settings.path_mappings = [
                    {
                        "source_prefix": "/media/movies",
                        "local_prefix": "/common/movies",
                        "service_config_id": main.id
                        if mapping_owner == "main"
                        else other.id,
                    },
                    {
                        "source_prefix": "/movies",
                        "local_prefix": "/common/movies",
                        "service_config_id": config_id,
                    },
                ]
                rule = (await db.scalars(select(ReclaimRule))).one()
                rule.action = {**rule.action, "radarr_service_config_ids": [config_id]}
                await db.commit()
            radarr = FakeRadarr(
                movie_files=[
                    {"id": 700, "path": "/movies/Movie1/1080p.mkv"},
                    {"id": 701, "path": "/movies/Movie1/4k.mkv"},
                ]
                if partial
                else []
            )
            _patch_services(monkeypatch, radarr, config_id)
            deleted = await cleanup._delete_movie_candidates(frozenset(candidate_ids))
            assert deleted == int(mapping_owner == "main")
            assert len(radarr.deleted) == int(mapping_owner == "main" and not partial)
            assert radarr.deleted_file_ids == (
                [[700]] if mapping_owner == "main" and partial else []
            )
            async with sessions() as db:
                assert (await db.get(ReclaimCandidate, candidate_ids[0]) is None) is (
                    mapping_owner == "main"
                )
                if partial:
                    kept = (
                        await db.scalars(
                            select(MovieVersion).where(
                                MovieVersion.movie_id == movie_id
                            )
                        )
                    ).all()
                    assert any(version.path.endswith("/4k.mkv") for version in kept)
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("whole_movie", [False, True])
@pytest.mark.parametrize(
    "failure, expected",
    [
        ("runtime", "have no initialized runtime client"),
        ("link", "No synced Radarr movie link for TMDB 101"),
        ("unavailable-link", "Synced movie links refer to unavailable Radarr configs"),
        ("rule-target", "The rule's selected Radarr configs"),
    ],
)
def test_unmatched_radarr_route_preserves_specific_diagnosis(
    monkeypatch, caplog, whole_movie, failure, expected
):
    async def run():
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                _, candidates, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/data/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )
                if whole_movie:
                    (
                        await db.get(ReclaimCandidate, candidates[0])
                    ).movie_version_id = None
                if failure == "link":
                    await db.execute(delete(MovieArrRef))
                elif failure in {"unavailable-link", "rule-target"}:
                    other = ServiceConfig(
                        service_type=Service.RADARR,
                        name="Other",
                        base_url="http://other",
                        api_key="secret",
                        enabled=failure != "unavailable-link",
                    )
                    db.add(other)
                    await db.flush()
                    if failure == "unavailable-link":
                        (
                            await db.scalars(select(MovieArrRef))
                        ).one().service_config_id = other.id
                    else:
                        rule = (await db.scalars(select(ReclaimRule))).one()
                        rule.action = {
                            **rule.action,
                            "radarr_service_config_ids": [other.id],
                        }
                await db.commit()
            radarr = FakeRadarr()
            _patch_services(
                monkeypatch, {} if failure == "runtime" else {config_id: radarr}
            )
            assert await cleanup._delete_movie_candidates(frozenset(candidates)) == 0
            assert radarr.deleted == []
            assert radarr.deleted_file_ids == []
            async with sessions() as db:
                candidate = await db.get(ReclaimCandidate, candidates[0])
                assert expected in candidate.last_delete_error
            route_logs = [
                record.message
                for record in caplog.records
                if "No Radarr deletion route" in record.message
            ]
            assert len(route_logs) == 1
            assert expected in route_logs[0]
            assert "http://" not in route_logs[0]
            assert "secret" not in route_logs[0]
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["unmonitor", cleanup.ARR_ACTION_LIST_EXCLUSION])
def test_unmonitor_removes_file_using_media_server_config_scoped_mapping(
    monkeypatch, tmp_path, action
):
    async def run():
        source = tmp_path / "Movie1" / "Movie1.mkv"
        source.parent.mkdir()
        source.write_bytes(b"movie")
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                movie_id, candidates, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/media/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                    arr_movie_path="/movies/Movie1",
                    arr_action=action,
                )
                main = ServiceConfig(
                    service_type=Service.JELLYFIN,
                    name="Main",
                    base_url="http://jellyfin",
                    api_key="secret",
                    enabled=True,
                    is_main=True,
                )
                db.add(main)
                await db.flush()
                (
                    await db.scalars(select(MovieVersion))
                ).one().service = Service.JELLYFIN
                settings = (await db.scalars(select(GeneralSettings))).one()
                settings.path_mappings = [
                    {
                        "source_prefix": "/media/movies",
                        "local_prefix": str(tmp_path),
                        "service_config_id": main.id,
                    },
                    {
                        "source_prefix": "/movies",
                        "local_prefix": str(tmp_path),
                        "service_config_id": config_id,
                    },
                ]
                rule = (await db.scalars(select(ReclaimRule))).one()
                rule.action = {**rule.action, "radarr_service_config_ids": [config_id]}
                await db.commit()
            radarr = FakeRadarr()
            radarr.add_import_exclusion = AsyncMock()
            _patch_services(monkeypatch, radarr, config_id)
            assert await cleanup._delete_movie_candidates(frozenset(candidates)) == 1
            assert radarr.unmonitored == [[55]]
            assert not source.exists()
            if action == cleanup.ARR_ACTION_LIST_EXCLUSION:
                radarr.add_import_exclusion.assert_awaited_once_with(55)
            async with sessions() as db:
                assert await db.get(ReclaimCandidate, candidates[0]) is None
                assert (await db.get(Movie, movie_id)).removed_at is not None
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["delete", "unmonitor"])
def test_scoped_mapping_preserves_protection_for_same_file_alias(
    monkeypatch, tmp_path, action
):
    async def run():
        source = tmp_path / "Movie1" / "Movie1.mkv"
        source.parent.mkdir()
        source.write_bytes(b"kept")
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                _, candidates, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/media/movies/Movie1/Movie1.mkv",
                        "/alternate/movies/Movie1/Movie1.mkv",
                    ],
                    candidate_version_indexes=[0],
                    protected_version_indexes=[1],
                    arr_movie_path="/movies/Movie1",
                    arr_action=action,
                )
                main = ServiceConfig(
                    service_type=Service.JELLYFIN,
                    name="Main",
                    base_url="http://jellyfin",
                    api_key="secret",
                    enabled=True,
                    is_main=True,
                )
                db.add(main)
                await db.flush()
                for version in (await db.scalars(select(MovieVersion))).all():
                    version.service = Service.JELLYFIN
                settings = (await db.scalars(select(GeneralSettings))).one()
                settings.path_mappings = [
                    {
                        "source_prefix": prefix,
                        "local_prefix": str(tmp_path),
                        "service_config_id": owner,
                    }
                    for prefix, owner in [
                        ("/media/movies", main.id),
                        ("/alternate/movies", main.id),
                        ("/movies", config_id),
                    ]
                ]
                rule = (await db.scalars(select(ReclaimRule))).one()
                rule.action = {**rule.action, "radarr_service_config_ids": [config_id]}
                await db.commit()
            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)
            assert await cleanup._delete_movie_candidates(frozenset(candidates)) == 0
            assert radarr.deleted == []
            assert radarr.unmonitored == []
            assert radarr.deleted_file_ids == []
            assert source.read_bytes() == b"kept"
            async with sessions() as db:
                assert (
                    "protected"
                    in (
                        await db.get(ReclaimCandidate, candidates[0])
                    ).last_delete_error.lower()
                )
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_whole_movie_without_radarr_ref_records_failure_when_fallback_disabled(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                _movie_id, candidate_id, _config_id = await _seed_whole_movie_case(
                    db,
                    media_server_fallback_enabled=False,
                    with_arr_ref=False,
                )

            _patch_services(monkeypatch, {}, None)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset([candidate_id]),
                approved_by="tester",
            )

            assert deleted == 0
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_id)
                assert candidate is not None
                assert candidate.delete_attempts == 1
                assert candidate.last_delete_error is not None
                assert "not found in any active Radarr instance" in (
                    candidate.last_delete_error
                )
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_whole_movie_radarr_batch_failure_records_candidate_error(
    monkeypatch, seerr_api
) -> None:
    async def run() -> None:
        _, request = seerr_api
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                _movie_id, candidate_id, config_id = await _seed_whole_movie_case(
                    db,
                    media_server_fallback_enabled=False,
                    with_arr_ref=True,
                )

            assert config_id is not None
            _patch_services(monkeypatch, FailingRadarr(), config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset([candidate_id]),
                approved_by="tester",
            )

            assert deleted == 0
            request.assert_not_awaited()
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_id)
                assert candidate is not None
                assert candidate.delete_attempts == 1
                assert candidate.last_delete_error is not None
                assert "Radarr delete failed" in candidate.last_delete_error
                assert "radarr unavailable" in candidate.last_delete_error
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "second_delete_succeeds", [True, False], ids=["both", "partial"]
)
def test_whole_movie_across_two_radarr_instances_preserves_seerr_requests(
    monkeypatch, seerr_api, second_delete_succeeds
) -> None:
    async def run() -> None:
        _, request = seerr_api
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_id, config_id = await _seed_whole_movie_case(
                    db, with_arr_ref=True
                )
                second_config = ServiceConfig(
                    service_type=Service.RADARR,
                    base_url="http://radarr-4k",
                    api_key="secret",
                    name="Radarr 4K",
                    enabled=True,
                )
                db.add(second_config)
                await db.flush()
                db.add(
                    MovieArrRef(
                        movie_id=movie_id,
                        service_config_id=second_config.id,
                        arr_movie_id=66,
                        arr_movie_path="/data/movies-4k/Movie1",
                        tmdb_id=101,
                    )
                )
                await db.commit()
                second_config_id = second_config.id

            assert config_id is not None
            primary = FakeRadarr()
            secondary = FakeRadarr() if second_delete_succeeds else FailingRadarr()
            delete_secondary = AsyncMock(wraps=secondary.delete_movies)
            monkeypatch.setattr(secondary, "delete_movies", delete_secondary)
            _patch_services(
                monkeypatch, {config_id: primary, second_config_id: secondary}
            )

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset([candidate_id]),
                approved_by="tester",
            )

            assert deleted == 1
            assert [batch["movie_ids"] for batch in primary.deleted] == [[55]]
            delete_secondary.assert_awaited_once_with([66], add_import_exclusion=True)
            request.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_whole_movie_media_server_fallback_preserves_seerr_requests(
    monkeypatch, seerr_api
) -> None:
    async def run() -> None:
        _, request = seerr_api
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_id, _ = await _seed_whole_movie_case(
                    db, media_server_fallback_enabled=True
                )
                db.add(
                    MovieVersion(
                        movie_id=movie_id,
                        service=Service.PLEX,
                        service_item_id="movie-item",
                        service_media_id="movie-media",
                        library_id="movies",
                        library_name="Movies",
                        path="/plex/movies/Movie1/Movie1.mkv",
                        size=100,
                    )
                )
                await db.commit()

            media = FakeMediaServer()
            _patch_services(monkeypatch, {}, media_server=media)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset([candidate_id]),
                approved_by="tester",
            )

            assert deleted == 1
            assert media.deleted_items == ["movie-item"]
            request.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_single_version_candidate_promotes_without_path_proof_for_one_radarr(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                _movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/plex/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_partial_version_candidate_deletes_only_its_file_via_radarr(
    monkeypatch,
) -> None:
    """A partial selection removes just that file and keeps the Radarr entry.

    A whole-movie delete would take the 4k copy too, so this used to demote to
    the media server and fail outright when fallback was off. Radarr can delete
    the one file instead.
    """

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/data/movies/Movie1/Movie1-1080p.mkv",
                        "/data/movies/Movie1/Movie1-4k.mkv",
                    ],
                    candidate_version_indexes=[0],
                )

            radarr = FakeRadarr(
                movie_files=[
                    {"id": 901, "path": "/data/movies/Movie1/Movie1-1080p.mkv"},
                    {"id": 902, "path": "/data/movies/Movie1/Movie1-4k.mkv"},
                ]
            )
            _patch_services(monkeypatch, radarr, config_id)

            notify = AsyncMock()
            monkeypatch.setattr(notifications, "notify_all_users", notify)
            async with notifications.batch_cleanup_removal_notifications():
                deleted = await cleanup._delete_movie_candidates(
                    restrict_to_ids=frozenset(candidate_ids),
                    approved_by="tester",
                )

            assert deleted == 1
            notify.assert_awaited_once()
            context = notify.await_args.kwargs["context"]
            assert context["total_reclaimed_bytes"] == 100
            assert context["removals"] == [
                {
                    "title": "Movie1",
                    "media_type": "movie",
                    "tmdb_id": 101,
                    "scope": None,
                    "file_name": "Movie1-1080p.mkv",
                    "reclaimed_bytes": 100,
                }
            ]
            # the movie entry itself is untouched
            assert radarr.deleted == []
            assert radarr.deleted_file_ids == [[901]]
            async with session_maker() as db:
                assert await db.get(ReclaimCandidate, candidate_ids[0]) is None
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                # the 4k copy is still there, so the movie stays
                assert movie.removed_at is None
                assert movie.size == 100
                versions = (await db.execute(select(MovieVersion))).scalars().all()
                assert [v.path for v in versions] == [
                    "/data/movies/Movie1/Movie1-4k.mkv"
                ]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_partial_version_candidate_fails_closed_on_unmatched_radarr_file(
    monkeypatch,
) -> None:
    """A selected version Radarr has no file for must not delete anything."""

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/data/movies/Movie1/Movie1-1080p.mkv",
                        "/data/movies/Movie1/Movie1-4k.mkv",
                    ],
                    candidate_version_indexes=[0],
                )

            # Radarr only knows the 4k file, so the 1080p selection is unprovable
            radarr = FakeRadarr(
                movie_files=[
                    {"id": 902, "path": "/data/movies/Movie1/Movie1-4k.mkv"},
                ]
            )
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 0
            assert radarr.deleted == []
            assert radarr.deleted_file_ids == []
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_ids[0])
                assert candidate is not None
                assert candidate.delete_attempts == 1
                assert candidate.last_delete_error is not None
                assert "Partial movie-version delete requires" in (
                    candidate.last_delete_error
                )
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert movie.removed_at is None
                versions = (await db.execute(select(MovieVersion))).scalars().all()
                assert len(versions) == 2
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_same_file_in_two_libraries_promotes_to_radarr_delete(monkeypatch) -> None:
    """One file indexed twice is not a partial delete.

    Plex hands out a separate ratingKey and Media.id per library section, so a
    single file becomes two MovieVersion rows with one path, and a rule scoped
    to one library can only select one of them. Radarr still has a single file
    to remove, so the delete covers everything and must be promoted rather than
    demoted to a media-server fallback that is switched off.
    """

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/data/movies/Movie1/Movie1-4k.mkv",
                        "/data/movies/Movie1/Movie1-4k.mkv",
                    ],
                    version_library_ids=["lib-hd", "lib-uhd"],
                    candidate_version_indexes=[1],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
            async with session_maker() as db:
                assert await db.get(ReclaimCandidate, candidate_ids[0]) is None
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                # both rows named the one file Radarr removed
                assert movie.removed_at is not None
                versions = (await db.execute(select(MovieVersion))).scalars().all()
                assert versions == []
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_protected_twin_blocks_deleting_the_same_file(monkeypatch) -> None:
    """Protecting one library's row protects the bytes, not just that row."""

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/data/movies/Movie1/Movie1-4k.mkv",
                        "/data/movies/Movie1/Movie1-4k.mkv",
                    ],
                    version_library_ids=["lib-hd", "lib-uhd"],
                    candidate_version_indexes=[1],
                    protected_version_indexes=[0],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 0
            assert radarr.deleted == []
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_ids[0])
                assert candidate is not None
                assert candidate.delete_attempts == 1
                assert "protects the same physical file" in (
                    candidate.last_delete_error or ""
                )
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert movie.removed_at is None
                versions = (await db.execute(select(MovieVersion))).scalars().all()
                assert len(versions) == 2
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "selected_is_4k", [False, True], ids=["delete-hd", "delete-4k"]
)
@pytest.mark.parametrize(
    "retained_request_status",
    [
        SeerrRequestStatus.PENDING,
        SeerrRequestStatus.APPROVED,
        SeerrRequestStatus.COMPLETED,
    ],
    ids=["pending", "downloading", "available"],
)
def test_single_version_multi_radarr_uses_path_mapping_to_target_ref(
    monkeypatch, seerr_api, selected_is_4k, retained_request_status
) -> None:
    async def run() -> None:
        media_info, request = seerr_api
        media_info["requests"] = [
            {
                "id": request_id,
                "type": "movie",
                "status": status.value,
                "media": {"id": media_info["id"], "tmdbId": 101},
                "requestedBy": {"id": request_id},
                "createdAt": "2026-11-28T00:00:00Z",
                "is4k": is_4k,
            }
            for request_id, status, is_4k in (
                (31, SeerrRequestStatus.COMPLETED, selected_is_4k),
                (32, retained_request_status, not selected_is_4k),
            )
        ]
        selected_quality = "4k" if selected_is_4k else "hd"
        retained_quality = "hd" if selected_is_4k else "4k"
        version_paths = [f"/plex-{selected_quality}/Movie1/Movie1.mkv"]
        retained_file_exists = retained_request_status is SeerrRequestStatus.COMPLETED
        if retained_file_exists:
            version_paths.append(f"/plex-{retained_quality}/Movie1/Movie1.mkv")

        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=version_paths,
                    candidate_version_indexes=[0],
                    path_mappings=[
                        {
                            "source_prefix": f"/{provider}-{quality}",
                            "local_prefix": f"/library-{quality}",
                        }
                        for quality in (selected_quality, retained_quality)
                        for provider in ("plex", "radarr")
                    ],
                    arr_movie_path=f"/radarr-{selected_quality}/Movie1",
                    arr_movie_id=55,
                )
                second_config = ServiceConfig(
                    service_type=Service.RADARR,
                    base_url=f"http://radarr-{retained_quality}",
                    api_key="secret",
                    name=f"Radarr {retained_quality}",
                    enabled=True,
                )
                db.add(second_config)
                await db.flush()
                db.add(
                    MovieArrRef(
                        movie_id=movie_id,
                        service_config_id=second_config.id,
                        arr_movie_id=66,
                        arr_movie_path=f"/radarr-{retained_quality}/Movie1",
                        tmdb_id=101,
                    )
                )
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                rule.action = {
                    **(rule.action or {}),
                    "radarr_service_config_ids": [config_id, second_config.id],
                }
                await db.commit()

            primary = FakeRadarr()
            secondary = FakeRadarr()
            _patch_services(
                monkeypatch,
                {config_id: primary, second_config.id: secondary},
            )

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert primary.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
            assert secondary.deleted == []
            async with session_maker() as db:
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert (movie.removed_at is None) is retained_file_exists
                remaining_paths = (
                    await db.scalars(
                        select(MovieVersion.path).where(
                            MovieVersion.movie_id == movie_id
                        )
                    )
                ).all()
                assert remaining_paths == version_paths[1:]
            request.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_multi_radarr_rule_targets_exclude_unselected_matching_instance(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                (
                    movie_id,
                    candidate_ids,
                    primary_config_id,
                ) = await _seed_movie_version_case(
                    db,
                    version_paths=["/data/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )
                secondary_config = ServiceConfig(
                    service_type=Service.RADARR,
                    base_url="http://radarr-4k",
                    api_key="secret",
                    name="Radarr 4K",
                    enabled=True,
                )
                db.add(secondary_config)
                await db.flush()
                db.add(
                    MovieArrRef(
                        movie_id=movie_id,
                        service_config_id=secondary_config.id,
                        arr_movie_id=66,
                        arr_movie_path="/data/movies4k/Movie1",
                        tmdb_id=101,
                    )
                )
                rule = (await db.execute(select(ReclaimRule))).scalar_one()
                rule.action = {
                    **(rule.action or {}),
                    "radarr_service_config_ids": [secondary_config.id],
                }
                await db.commit()

            primary = FakeRadarr()
            secondary = FakeRadarr()
            _patch_services(
                monkeypatch,
                {
                    primary_config_id: primary,
                    secondary_config.id: secondary,
                },
            )

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 0
            assert primary.deleted == []
            assert secondary.deleted == []
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_ids[0])
                assert candidate is not None
                assert candidate.delete_attempts == 1
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_single_version_multi_radarr_without_path_proof_fails_closed(
    monkeypatch,
) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/plex/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                    arr_movie_path="/radarr1080/Movie1",
                    arr_movie_id=55,
                )
                second_config = ServiceConfig(
                    service_type=Service.RADARR,
                    base_url="http://radarr-4k",
                    api_key="secret",
                    name="Radarr 4K",
                    enabled=True,
                )
                db.add(second_config)
                await db.flush()
                db.add(
                    MovieArrRef(
                        movie_id=movie_id,
                        service_config_id=second_config.id,
                        arr_movie_id=66,
                        arr_movie_path="/radarr4k/Movie1",
                        tmdb_id=101,
                    )
                )
                await db.commit()

            primary = FakeRadarr()
            secondary = FakeRadarr()
            _patch_services(
                monkeypatch,
                {config_id: primary, second_config.id: secondary},
            )

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 0
            assert primary.deleted == []
            assert secondary.deleted == []
            async with session_maker() as db:
                candidate = await db.get(ReclaimCandidate, candidate_ids[0])
                assert candidate is not None
                assert candidate.delete_attempts == 1
                assert candidate.last_delete_error is not None
                assert "Radarr delete that covers the full Radarr movie entry" in (
                    candidate.last_delete_error
                )
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_all_versions_selected_can_delete_via_radarr(monkeypatch) -> None:
    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=[
                        "/data/movies/Movie1/Movie1-1080p.mkv",
                        "/data/movies/Movie1/Movie1-4k.mkv",
                    ],
                    candidate_version_indexes=[0, 1],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
            async with session_maker() as db:
                assert (
                    await db.execute(select(ReclaimCandidate))
                ).scalars().all() == []
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert movie.removed_at is not None
                assert (await db.execute(select(MovieVersion))).scalars().all() == []
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("arr_action", ["unmonitor", "unmonitor_only"])
def test_movie_unmonitor_preserves_seerr_requests(
    monkeypatch, tmp_path: Path, seerr_api, arr_action
) -> None:
    async def run() -> None:
        _, request = seerr_api
        movie_dir = tmp_path / "movies" / "Movie1"
        movie_dir.mkdir(parents=True)
        media_file = movie_dir / "Movie1.mkv"
        media_file.write_bytes(b"movie")

        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/data/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                    arr_action=arr_action,
                    path_mappings=[
                        {
                            "source_prefix": "/data",
                            "local_prefix": str(tmp_path).replace("\\", "/"),
                        }
                    ],
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == []
            assert radarr.unmonitored == [[55]]
            keep_files = arr_action == "unmonitor_only"
            assert media_file.exists() is keep_files
            async with session_maker() as db:
                assert await db.get(ReclaimCandidate, candidate_ids[0]) is None
                movie = await db.get(Movie, movie_id)
                assert movie is not None
                assert (movie.removed_at is None) is keep_files
            request.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_move_delete_action_removes_radarr_entry_without_deleting_archive(
    monkeypatch, tmp_path: Path
) -> None:
    async def run() -> None:
        local_root = tmp_path / "data"
        movie_dir = local_root / "movies" / "Movie1"
        movie_dir.mkdir(parents=True)
        media_file = movie_dir / "Movie1.mkv"
        subtitle_file = movie_dir / "Movie1.eng.srt"
        extra_file = movie_dir / "other_file.txt"
        media_file.write_bytes(b"movie")
        subtitle_file.write_bytes(b"subtitle")
        extra_file.write_bytes(b"")
        destination_root = tmp_path / "archive"
        destination_dir = destination_root / "movies" / "Movie1"
        destination_dir.mkdir(parents=True)
        (destination_dir / "im_already_here.txt").write_bytes(b"")

        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                _movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/data/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                    arr_action="delete",
                    path_mappings=[
                        {
                            "source_prefix": "/data",
                            "local_prefix": str(local_root).replace("\\", "/"),
                        }
                    ],
                    arr_movie_path="/data/movies/Movie1",
                    move_destination_movies=str(destination_root),
                )

            radarr = FakeRadarr()
            _patch_services(monkeypatch, radarr, config_id)

            moved, failed = await cleanup._move_specific_candidates_impl(
                candidate_ids,
                approved_by="tester",
            )

            assert (moved, failed) == (1, 0)
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": False,
                    "add_import_exclusion": True,
                }
            ]
            assert radarr.unmonitored == []
            assert radarr.refreshed == []
            assert not movie_dir.exists()
            assert (destination_dir / media_file.name).read_bytes() == b"movie"
            assert (destination_dir / subtitle_file.name).read_bytes() == b"subtitle"
            assert (destination_dir / extra_file.name).read_bytes() == b""
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_stale_arr_ref_does_not_block_single_version_promotion(monkeypatch) -> None:
    """A ref for a Radarr that is not loaded must not count as a second route.

    Disabling a Radarr instance leaves its `MovieArrRef` rows behind (sync only
    rewrites rows for configs it can reach) and the UI hides them, so the movie
    still looks like it lives in one Radarr. Deletion routing used to count the
    stale row anyway, which defeated the single-ref promotion check and demoted
    a perfectly promotable whole-movie delete to a media-server version delete.
    """

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/plex/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )
                stale_config = ServiceConfig(
                    service_type=Service.RADARR,
                    base_url="http://radarr-old",
                    api_key="secret",
                    name="Radarr (retired)",
                    enabled=False,
                )
                db.add(stale_config)
                await db.flush()
                db.add(
                    MovieArrRef(
                        movie_id=movie_id,
                        service_config_id=stale_config.id,
                        arr_movie_id=66,
                        arr_movie_path="/old-radarr/Movie1",
                        tmdb_id=101,
                    )
                )
                await db.commit()

            radarr = FakeRadarr()
            # only the live instance is loaded, exactly as at runtime
            _patch_services(monkeypatch, radarr, config_id)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            assert radarr.deleted == [
                {
                    "movie_ids": [55],
                    "delete_files": True,
                    "add_import_exclusion": True,
                }
            ]
            async with session_maker() as db:
                assert await db.get(ReclaimCandidate, candidate_ids[0]) is None
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_radarr_delete_scans_media_server_path(monkeypatch) -> None:
    """Radarr removed the files; the media server still has to be told."""

    async def run() -> None:
        engine, session_maker = await _make_session(monkeypatch)
        try:
            async with session_maker() as db:
                _movie_id, candidate_ids, config_id = await _seed_movie_version_case(
                    db,
                    version_paths=["/plex/movies/Movie1/Movie1.mkv"],
                    candidate_version_indexes=[0],
                )

            radarr = FakeRadarr()
            media = FakeMediaServer()
            _patch_services(monkeypatch, radarr, config_id, media_server=media)

            deleted = await cleanup._delete_movie_candidates(
                restrict_to_ids=frozenset(candidate_ids),
                approved_by="tester",
            )

            assert deleted == 1
            # never a destructive media-server call - Radarr already did the work
            assert media.deleted_items == []
            assert media.scanned_paths == ["/plex/movies/Movie1/Movie1.mkv"]
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "move,failure",
    [
        (False, None),
        (False, "remove"),
        (False, "exclude"),
        (True, None),
        (True, "exclude"),
    ],
)
def test_list_exclusion_keeps_radarr_entry_after_removal(
    monkeypatch, tmp_path, move, failure
):
    async def run():
        movie_dir = tmp_path / "movies" / "Movie1"
        movie_dir.mkdir(parents=True)
        source = movie_dir / "Movie1.mkv"
        source.write_bytes(b"movie")
        engine, sessions = await _make_session(monkeypatch)
        try:
            async with sessions() as db:
                _, candidates, config = await _seed_movie_version_case(
                    db,
                    version_paths=[str(source)],
                    candidate_version_indexes=[0],
                    arr_action=cleanup.ARR_ACTION_LIST_EXCLUSION,
                    arr_movie_path=str(movie_dir),
                    move_destination_movies=str(tmp_path / "archive"),
                )
            radarr = FakeRadarr()
            excluded = []

            async def exclude(movie_id):
                assert not source.exists()
                assert radarr.unmonitored == [[55]]
                excluded.append(movie_id)
                if failure == "exclude":
                    raise RuntimeError("exclusion unavailable")

            radarr.add_import_exclusion = exclude
            _patch_services(monkeypatch, radarr, config)
            if failure == "remove":
                monkeypatch.setattr(cleanup, "sibling_cleanup", lambda *a, **k: None)
            if move:
                assert await cleanup._move_specific_candidates_impl(
                    candidates, approved_by="tester"
                ) == (1, 0)
                assert (
                    list((tmp_path / "archive").rglob("*.mkv"))[0].read_bytes()
                    == b"movie"
                )
            else:
                assert await cleanup._delete_movie_candidates(
                    restrict_to_ids=frozenset(candidates), approved_by="tester"
                ) == int(failure != "remove")
            assert radarr.deleted == []
            assert excluded == ([] if failure == "remove" else [55])
            async with sessions() as db:
                if failure == "remove":
                    assert source.exists()
                    assert (
                        await db.get(ReclaimCandidate, candidates[0])
                    ).last_delete_error
                    assert (await db.scalars(select(ReclaimHistory))).all() == []
                    return
                history = (await db.execute(select(ReclaimHistory))).scalar_one()
                assert history.attributes["arr_list_exclusion"] == (
                    "failed" if failure else "added"
                )
        finally:
            await engine.dispose()

    asyncio.run(run())
