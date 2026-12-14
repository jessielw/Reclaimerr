from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.routes import storage as storage_routes
from backend.api.routes.storage import (
    get_storage_pressure_run,
    stop_storage_pressure_run,
)
from backend.database import Base
from backend.database.models import (
    Episode,
    GeneralSettings,
    Movie,
    MovieArrRef,
    MovieVersion,
    ReclaimCandidate,
    ReclaimRule,
    Season,
    Series,
    SeriesArrRef,
    User,
)
from backend.enums import MediaType, Service, UserRole
from backend.models.live_playback import CandidateOperationResult
from backend.models.storage import GIB, StoragePressurePolicy, StoragePressureSource
from backend.services import storage_pressure
from backend.services.candidate_lifecycle import candidate_status_payload
from backend.services.radarr import RadarrClient
from backend.services.sonarr import SonarrClient
from backend.services.storage_pressure import (
    PressureDisk,
    PressureFile,
    PressureLocalPathNotAllowed,
    PressureTarget,
    PressureUnavailable,
    plan_pressure_target,
    pressure_rule_revision,
    read_pressure_disk,
)
from backend.tasks import cleanup


@pytest.fixture
def policy():
    return StoragePressurePolicy(
        enabled=True,
        source=StoragePressureSource(
            service_type="radarr", service_config_id=1, path="/media"
        ),
        unit="gib",
        start=650,
        target=800,
        rule_ids=[1],
    )


def _disk(free):
    return PressureDisk(free * GIB, 1200 * GIB, mount="/media", mounts=("/media",))


def _arr_file(id, path, day):
    return {
        "id": id,
        "path": path,
        "dateAdded": datetime(2026, 11, day, tzinfo=UTC).isoformat(),
        "size": id * GIB,
    }


def _target(id, day):
    return PressureTarget(
        id,
        id,
        id,
        "Movie",
        Service.RADARR,
        1,
        id,
        (
            PressureFile(
                id, f"/media/{id}.mkv", datetime(2026, 11, day, tzinfo=UTC), GIB
            ),
        ),
        AsyncMock(spec=RadarrClient),
    )


@pytest.mark.parametrize(
    ("readings", "expected", "reason"),
    [
        ([650], [], "above_start_threshold"),
        ([640, 640, 730, 730, 810], [1, 2], "target_reached"),
        ([640, 640, 640, 640, 640], [1], "no_space_reclaimed"),
        ([640, 640, OSError("unavailable")], [1], "disk_unavailable"),
    ],
)
def test_pressure_stops_at_measured_target_or_unavailable_disk(
    monkeypatch, policy, readings, expected, reason
):
    async def select_current(*, pressure_rules, only_id, pressure_review):
        assert pressure_rules == {1}
        assert pressure_review is False
        return [only_id], 0, 0

    async def revalidate(ids, *, pressure_rules):
        return cleanup._AutoDeleteRevalidationResult(
            ids,
            authorizing_rules={
                id: dict.fromkeys(pressure_rules, "revision") for id in ids
            },
        )

    measure = AsyncMock(
        side_effect=[
            _disk(reading) if isinstance(reading, int) else reading
            for reading in readings
        ]
    )
    delete = AsyncMock(return_value=CandidateOperationResult(succeeded=1))
    monkeypatch.setattr(cleanup, "read_pressure_disk", measure)
    monkeypatch.setattr(
        cleanup,
        "_storage_pressure_order",
        AsyncMock(return_value=([_target(1, 1), _target(2, 2), _target(3, 3)], 0)),
    )
    monkeypatch.setattr(
        cleanup, "_select_auto_delete_eligible_candidate_ids", select_current
    )
    monkeypatch.setattr(cleanup, "_revalidate_auto_delete_candidate_ids", revalidate)
    monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
    monkeypatch.setattr(cleanup.asyncio, "sleep", AsyncMock())

    result = asyncio.run(cleanup._run_storage_pressure(policy))

    assert [call.args[0][0] for call in delete.await_args_list] == expected
    assert result["reason"] == reason
    assert result["deleted"] == len(expected)
    if reason == "target_reached":
        assert result["after_free_bytes"] == 810 * GIB


def test_pressure_review_persists_and_resizes_before_deletion(monkeypatch, policy):
    policy = policy.model_copy(update={"review_days": 2, "start": 649, "target": 650})
    targets = [_target(1, 1), _target(2, 2), _target(3, 3)]
    measure = AsyncMock(return_value=_disk(647))
    delete = AsyncMock(return_value=CandidateOperationResult(succeeded=1))
    monkeypatch.setattr(cleanup, "read_pressure_disk", measure)
    monkeypatch.setattr(
        cleanup, "_storage_pressure_order", AsyncMock(return_value=(targets, 0))
    )
    monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
    select_eligible = AsyncMock(return_value=([1], 0, 0))
    monkeypatch.setattr(
        cleanup, "_select_auto_delete_eligible_candidate_ids", select_eligible
    )
    monkeypatch.setattr(
        cleanup,
        "_revalidate_auto_delete_candidate_ids",
        AsyncMock(
            return_value=cleanup._AutoDeleteRevalidationResult(
                [1], authorizing_rules={1: {1: "revision"}}
            )
        ),
    )

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(cleanup, "async_db", session_factory)

        async def selection():
            async with session_factory() as db:
                settings = await db.scalar(select(GeneralSettings))
                return settings.storage_pressure_review

        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with session_factory.begin() as db:
                db.add(
                    GeneralSettings(
                        storage_pressure_policy=policy.model_dump(mode="json")
                    )
                )

            assert (await cleanup._run_storage_pressure(policy))[
                "reason"
            ] == "waiting_for_review"
            original = await selection()
            assert list(original) == ["1", "2", "3"]
            assert datetime.fromisoformat(original["1"]["delete_at"]) > datetime.now(
                UTC
            )
            delete.assert_not_awaited()

            measure.return_value = _disk(648)
            assert (await cleanup._run_storage_pressure(policy))[
                "reason"
            ] == "waiting_for_review"
            assert await selection() == {key: original[key] for key in ("1", "2")}

            async with session_factory.begin() as db:
                settings = await db.scalar(select(GeneralSettings))
                saved = settings.storage_pressure_review
                due = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
                settings.storage_pressure_review = {
                    **saved,
                    "1": {**saved["1"], "delete_at": due},
                }

            measure.side_effect = [_disk(648), _disk(648), _disk(650)]
            assert (await cleanup._run_storage_pressure(policy))[
                "reason"
            ] == "target_reached"
            delete.assert_awaited_once_with([1], approved_by="system:storage-pressure")
            select_eligible.assert_awaited_once_with(
                pressure_rules={1}, only_id=1, pressure_review=True
            )
            assert await selection() is None
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_uncertain_removal_stops_before_next_candidate(monkeypatch, policy):
    first, second = _target(1, 1), _target(2, 2)
    monkeypatch.setattr(
        cleanup, "read_pressure_disk", AsyncMock(return_value=_disk(640))
    )
    monkeypatch.setattr(
        cleanup, "_storage_pressure_order", AsyncMock(return_value=([first, second], 0))
    )
    monkeypatch.setattr(
        cleanup,
        "_select_auto_delete_eligible_candidate_ids",
        AsyncMock(return_value=([1], 0, 0)),
    )
    monkeypatch.setattr(
        cleanup,
        "_revalidate_auto_delete_candidate_ids",
        AsyncMock(
            return_value=cleanup._AutoDeleteRevalidationResult(
                [1], authorizing_rules={1: {1: "revision"}}
            )
        ),
    )
    delete = AsyncMock(return_value=CandidateOperationResult(failed=1))
    monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
    result = asyncio.run(cleanup._run_storage_pressure(policy))
    delete.assert_awaited_once_with([1], approved_by="system:storage-pressure")
    assert result["deleted"] == 0
    assert result["reason"] == "deletion_unverified"


def test_playback_deferral_skips_target_without_counting_a_delete(monkeypatch, policy):
    targets = [_target(1, 1), _target(2, 2)]
    monkeypatch.setattr(
        cleanup,
        "read_pressure_disk",
        AsyncMock(side_effect=[_disk(640), _disk(640), _disk(640), _disk(810)]),
    )
    monkeypatch.setattr(
        cleanup, "_storage_pressure_order", AsyncMock(return_value=(targets, 0))
    )
    monkeypatch.setattr(
        cleanup,
        "_select_auto_delete_eligible_candidate_ids",
        AsyncMock(side_effect=[([1], 0, 0), ([2], 0, 0)]),
    )
    monkeypatch.setattr(
        cleanup,
        "_revalidate_auto_delete_candidate_ids",
        AsyncMock(
            side_effect=[
                cleanup._AutoDeleteRevalidationResult(
                    [id], authorizing_rules={id: {1: "revision"}}
                )
                for id in (1, 2)
            ]
        ),
    )
    delete = AsyncMock(
        side_effect=[
            CandidateOperationResult(deferrals={1: {"code": "currently_playing"}}),
            CandidateOperationResult(succeeded=1),
        ]
    )
    monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
    result = asyncio.run(cleanup._run_storage_pressure(policy))
    assert [call.args[0][0] for call in delete.await_args_list] == [1, 2]
    assert result["deleted"] == 1
    assert result["reason"] == "target_reached"


def test_stop_request_finishes_current_item_and_only_targets_one_run(
    monkeypatch, policy
):
    admin = User(username="admin", password_hash="unused", role=UserRole.ADMIN)
    monkeypatch.setattr(
        cleanup,
        "read_pressure_disk",
        AsyncMock(side_effect=[_disk(640), _disk(640), _disk(730)]),
    )
    monkeypatch.setattr(
        cleanup,
        "_storage_pressure_order",
        AsyncMock(return_value=([_target(1, 1), _target(2, 2)], 0)),
    )
    monkeypatch.setattr(
        cleanup,
        "_select_auto_delete_eligible_candidate_ids",
        AsyncMock(return_value=([1], 0, 0)),
    )
    monkeypatch.setattr(
        cleanup,
        "_revalidate_auto_delete_candidate_ids",
        AsyncMock(
            return_value=cleanup._AutoDeleteRevalidationResult(
                [1], authorizing_rules={1: {1: "revision"}}
            )
        ),
    )

    async def run():
        async with cleanup.candidate_workflow_lock:
            with storage_pressure.track_pressure_run() as active:

                async def remove(_ids, *, approved_by):
                    assert (await get_storage_pressure_run(admin)) is active
                    with pytest.raises(HTTPException) as failure:
                        await stop_storage_pressure_run(uuid4(), admin)
                    assert failure.value.status_code == 409
                    assert not active.stop_requested
                    result = await asyncio.wait_for(
                        stop_storage_pressure_run(active.id, admin), timeout=1
                    )
                    assert result.stop_requested
                    return CandidateOperationResult(succeeded=1)

                delete = AsyncMock(side_effect=remove)
                monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
                result = await cleanup._run_storage_pressure(policy, active)
                assert result["reason"] == "stopped_by_admin"
                assert result["deleted"] == 1
                assert result["after_free_bytes"] == 730 * GIB
                delete.assert_awaited_once_with(
                    [1], approved_by="system:storage-pressure"
                )
        assert await get_storage_pressure_run(admin) is None

    asyncio.run(run())


def test_cleanup_runs_hold_the_same_workflow_lock(monkeypatch):
    async def run():
        lock = asyncio.Lock()
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = []
        monkeypatch.setattr(cleanup, "candidate_workflow_lock", lock)
        monkeypatch.setattr(cleanup, "persist_auto_delete_history", AsyncMock())

        async def work():
            assert lock.locked()
            calls.append(len(calls))
            started.set()
            await finish.wait()
            return {}

        monkeypatch.setattr(cleanup, "_delete_cleanup_candidates_unlocked", work)
        first = asyncio.create_task(cleanup.delete_cleanup_candidates())
        await started.wait()
        second = asyncio.create_task(cleanup.delete_cleanup_candidates())
        await asyncio.sleep(0)
        assert calls == [0]
        finish.set()
        await asyncio.gather(first, second)
        assert calls == [0, 1]

    asyncio.run(run())


def test_missing_free_space_is_distinct_from_a_full_disk(monkeypatch, policy):
    client = AsyncMock(spec=RadarrClient)
    monkeypatch.setattr(storage_pressure, "_arr_clients", lambda _: {1: client})
    client.get_disk_space.side_effect = [
        [{"path": "/media", "total_space": 1200 * GIB}],
        [{"path": "/media", "total_space": 1200 * GIB, "free_space": 0}],
    ]

    async def run():
        with pytest.raises(PressureUnavailable):
            await read_pressure_disk(policy.source)
        assert (await read_pressure_disk(policy.source)).free == 0

    asyncio.run(run())


def test_local_pressure_measures_configured_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(
        storage_pressure.settings, "storage_pressure_local_roots", (tmp_path,)
    )
    source = StoragePressureSource(service_type="local", path=tmp_path.as_posix())

    disk = asyncio.run(read_pressure_disk(source))

    root = tmp_path.resolve()
    stat = root.stat()
    assert disk.mount == str(root)
    assert disk.device == (stat.st_dev, stat.st_ino)
    assert disk.total > 0
    assert 0 <= disk.free <= disk.total


@pytest.mark.parametrize("selection", ["unconfigured", "sibling", "child", "parent"])
def test_local_pressure_rejects_unapproved_paths_before_resolving(
    monkeypatch, tmp_path, selection
):
    allowed = tmp_path / "media"
    paths = {
        "unconfigured": allowed,
        "sibling": tmp_path / "media-other",
        "child": allowed / "child",
        "parent": allowed / "..",
    }
    roots = () if selection == "unconfigured" else (allowed,)
    monkeypatch.setattr(
        storage_pressure.settings, "storage_pressure_local_roots", roots
    )
    source = StoragePressureSource(service_type="local", path=str(paths[selection]))

    resolve = Mock(side_effect=AssertionError("Unapproved path reached resolve"))
    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "resolve", resolve)
        with pytest.raises(
            PressureLocalPathNotAllowed, match="STORAGE_PRESSURE_LOCAL_ROOTS"
        ):
            asyncio.run(read_pressure_disk(source))
    resolve.assert_not_called()


def test_unapproved_local_pressure_policy_fails_at_each_entry_point(
    monkeypatch, tmp_path, policy
):
    monkeypatch.setattr(storage_pressure.settings, "storage_pressure_local_roots", ())
    monkeypatch.setattr(
        storage_routes, "_validate_storage_pressure_selection", AsyncMock()
    )
    monkeypatch.setattr(storage_routes, "candidate_workflow_lock", asyncio.Lock())
    monkeypatch.setattr(cleanup, "candidate_workflow_lock", asyncio.Lock())
    policy.source = StoragePressureSource(service_type="local", path=str(tmp_path))
    admin = User(username="admin", password_hash="x", role=UserRole.ADMIN)
    db = AsyncMock()

    async def run():
        for endpoint in (
            storage_routes.save_storage_pressure,
            storage_routes.get_storage_pressure_preview,
        ):
            with pytest.raises(HTTPException) as exc:
                await endpoint(policy, admin, db)
            assert exc.value.status_code == 422
            assert "STORAGE_PRESSURE_LOCAL_ROOTS" in exc.value.detail
        assert (await cleanup._run_storage_pressure(policy))[
            "reason"
        ] == "disk_unavailable"

    asyncio.run(run())
    db.commit.assert_not_awaited()


def test_paused_pressure_rule_keeps_ordinary_batch_and_routing_independent(
    monkeypatch, policy
):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            db = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", db)
            async with db() as session:
                pressure_rule = ReclaimRule(
                    name="Pressure",
                    media_type=MediaType.MOVIE,
                    action={
                        "auto_delete_enabled": True,
                        "auto_delete_delay_days": 14,
                        "radarr_service_config_ids": [1],
                    },
                )
                ordinary_rule = ReclaimRule(
                    name="Age",
                    media_type=MediaType.MOVIE,
                    action={
                        "auto_delete_enabled": True,
                        "auto_delete_delay_days": 0,
                        "radarr_service_config_ids": [2],
                    },
                )
                session.add_all([pressure_rule, ordinary_rule])
                await session.flush()
                settings = GeneralSettings(
                    storage_pressure_policy=policy.model_copy(
                        update={"enabled": False, "rule_ids": [pressure_rule.id]}
                    ).model_dump()
                )
                pressure_candidate = ReclaimCandidate(
                    media_type=MediaType.MOVIE,
                    matched_rule_ids=[pressure_rule.id],
                    matched_criteria={},
                    reason="pressure only",
                )
                both = ReclaimCandidate(
                    media_type=MediaType.MOVIE,
                    matched_rule_ids=[pressure_rule.id, ordinary_rule.id],
                    matched_criteria={},
                    reason="age and pressure",
                )
                old = datetime.now(UTC) - timedelta(days=1)
                pressure_candidate.created_at = both.created_at = old
                session.add_all([settings, pressure_candidate, both])
                await session.commit()
                paused = await candidate_status_payload(session, pressure_candidate)
                ordinary = await candidate_status_payload(session, both)
                assert paused["auto_delete_state"] == "disk_pressure_paused"
                assert not paused["auto_delete_is_eligible"]
                assert paused["auto_delete_eligible_at"] == old + timedelta(days=14)
                assert ordinary["auto_delete_state"] == "eligible"
                settings.storage_pressure_policy = policy.model_copy(
                    update={"rule_ids": [pressure_rule.id]}
                ).model_dump()
                await session.commit()
                waiting = await candidate_status_payload(session, pressure_candidate)
                assert waiting["auto_delete_state"] == "waiting_for_disk_pressure"
                assert not waiting["auto_delete_is_eligible"]
            routes = {pressure_rule.id: pressure_rule, ordinary_rule.id: ordinary_rule}
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[0] == [
                both.id
            ]
            pressure_rules = {pressure_rule.id}
            assert (
                await cleanup._select_auto_delete_eligible_candidate_ids(
                    pressure_rules=pressure_rules,
                    only_id=pressure_candidate.id,
                )
            )[0] == []
            assert (
                await cleanup._select_auto_delete_eligible_candidate_ids(
                    pressure_rules=pressure_rules,
                    only_id=pressure_candidate.id,
                    pressure_review=True,
                )
            )[0] == [pressure_candidate.id]

            async def delete(ids, *, approved_by):
                assert ids == [both.id]
                assert cleanup._candidate_arr_config_ids(both, routes, "radarr") == {2}
                return CandidateOperationResult(succeeded=1)

            monkeypatch.setattr(cleanup, "delete_specific_candidates", delete)
            monkeypatch.setattr(cleanup, "reconcile_candidate_arr_tags", AsyncMock())
            result = await cleanup._delete_ordinary_cleanup_candidates()
            assert result["deleted"] == 1
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("edit_rule", [False, True])
def test_movie_import_order_and_exact_file_delete(monkeypatch, policy, edit_rule):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        client = AsyncMock(spec=RadarrClient)
        monkeypatch.setattr(storage_pressure, "_arr_clients", lambda _: {1: client})
        monkeypatch.setattr(
            cleanup, "read_pressure_disk", AsyncMock(return_value=_disk(640))
        )
        movie_files = [
            _arr_file(11, "/media/movies/Movie HD.mkv", 10),
            _arr_file(12, "/media/movies/4k/Movie 4K.mkv", 3),
        ]
        client.get_movie_files.side_effect = lambda _: list(movie_files)

        async def remove_files(ids, *, before_delete):
            if edit_rule:
                async with db() as session:
                    current = await session.get(ReclaimRule, rule.id)
                    current.definition = {
                        "version": 1,
                        "root": {
                            "type": "condition",
                            "field": "media.size",
                            "operator": "greater_than",
                            "value": 100,
                        },
                    }
                    await session.commit()
            await before_delete()
            movie_files[:] = [file for file in movie_files if file["id"] not in ids]

        client.delete_movie_files.side_effect = remove_files
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            db = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", db)
            async with db() as session:
                movie = Movie(title="Movie", tmdb_id=10)
                rule = ReclaimRule(
                    name="Pressure",
                    media_type=MediaType.MOVIE,
                    target_scope="movie_version",
                    action={"auto_delete_enabled": True, "arr_action": "delete"},
                )
                session.add_all([movie, rule])
                await session.flush()
                versions = [
                    MovieVersion(
                        movie_id=movie.id,
                        service=Service.JELLYFIN,
                        service_item_id=str(file["id"]),
                        service_media_id=str(file["id"]),
                        library_id="movies",
                        library_name="Movies",
                        path=file["path"],
                        size=10,
                    )
                    for file in movie_files
                ]
                session.add_all(
                    [
                        MovieArrRef(
                            movie_id=movie.id, service_config_id=1, arr_movie_id=7
                        ),
                        *versions,
                    ]
                )
                await session.flush()
                candidates = [
                    ReclaimCandidate(
                        media_type=MediaType.MOVIE,
                        matched_rule_ids=[rule.id],
                        matched_criteria={},
                        reason="pressure",
                        movie_id=movie.id,
                        movie_version_id=version.id,
                    )
                    for version in versions
                ]
                session.add_all(candidates)
                await session.commit()
            ids = [candidate.id for candidate in candidates]
            monkeypatch.setattr(
                cleanup,
                "_select_auto_delete_eligible_candidate_ids",
                AsyncMock(return_value=(ids, 0, 0)),
            )
            monkeypatch.setattr(
                cleanup,
                "_revalidate_auto_delete_candidate_ids",
                AsyncMock(
                    return_value=cleanup._AutoDeleteRevalidationResult(
                        ids,
                        authorizing_rules={
                            id: {rule.id: pressure_rule_revision(rule)} for id in ids
                        },
                    )
                ),
            )
            monkeypatch.setattr(
                cleanup, "_reconcile_media_server_after_delete", AsyncMock()
            )
            monkeypatch.setattr(cleanup, "_best_effort_radarr_rescan", AsyncMock())
            monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", AsyncMock())
            targets, unavailable = await cleanup._storage_pressure_order(
                policy, _disk(640)
            )
            assert unavailable == 0
            assert [target.candidate_id for target in targets] == ids[::-1]
            older_date = movie_files[1].pop("dateAdded")
            result = await cleanup._run_storage_pressure(policy)
            assert result["reason"] == "queue_unverified"
            assert result["unverified"] == 1
            client.delete_movie_files.assert_not_awaited()
            disk = PressureDisk(
                640 * GIB,
                1200 * GIB,
                mount="/media",
                mounts=("/media", "/media/movies/4k"),
            )
            outside, unverified = await cleanup._storage_pressure_order(policy, disk)
            assert [target.candidate_id for target in outside] == ids[:1]
            assert unverified == 0
            movie_files[1]["dateAdded"] = older_date
            dispatch = cleanup._PressureDispatch(
                policy, _disk(640), targets[0], {rule.id: pressure_rule_revision(rule)}
            )
            if edit_rule:
                with pytest.raises(
                    cleanup._PressureDispatchAborted, match="rule_changed"
                ):
                    await cleanup._delete_verified_pressure_target(
                        dispatch, [ids[1]], "system:test"
                    )
                assert [file["id"] for file in movie_files] == [11, 12]
            else:
                assert await cleanup._delete_verified_pressure_target(
                    dispatch, [ids[1]], "system:test"
                ) == (1, 0)
            assert client.delete_movie_files.await_args.args == ([12],)
            client.delete_movies.assert_not_awaited()
            async with db() as session:
                remaining = versions if edit_rule else versions[:1]
                assert list(await session.scalars(select(MovieVersion.id))) == [
                    version.id for version in remaining
                ]
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_series_uses_latest_import_and_refuses_files_on_another_mount(
    monkeypatch, policy
):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        client = AsyncMock(spec=SonarrClient)
        monkeypatch.setattr(storage_pressure, "_arr_clients", lambda _: {2: client})
        monkeypatch.setattr(
            cleanup.service_manager, "sonarr_clients", lambda: {2: client}
        )
        selected = policy.model_copy(
            update={
                "source": StoragePressureSource(
                    service_type="sonarr", service_config_id=2, path="/media"
                )
            }
        )
        records = [
            _arr_file(1, "/media/tv/Series/one.mkv", 7),
            _arr_file(2, "/media/tv/Series/two.mkv", 20),
        ]
        client.get_episode_files.side_effect = lambda *_args, **_kwargs: list(records)

        control = storage_pressure.PressureRun()

        async def remove_file(file_id, *, before_delete):
            await before_delete()
            records[:] = [record for record in records if record["id"] != file_id]
            control.stop_requested = True

        client.delete_episode_file.side_effect = remove_file
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            db = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", db)
            async with db() as session:
                series = Series(title="Series", tmdb_id=11)
                rule = ReclaimRule(
                    name="Pressure",
                    media_type=MediaType.SERIES,
                    target_scope="series",
                    action={"auto_delete_enabled": True, "arr_action": "delete"},
                )
                session.add_all([series, rule])
                await session.flush()
                season = Season(series_id=series.id, season_number=1)
                session.add(season)
                await session.flush()
                candidate = ReclaimCandidate(
                    media_type=MediaType.SERIES,
                    matched_rule_ids=[rule.id],
                    matched_criteria={},
                    reason="pressure",
                    series_id=series.id,
                )
                session.add_all(
                    [
                        candidate,
                        SeriesArrRef(
                            series_id=series.id, service_config_id=2, arr_series_id=8
                        ),
                        *[
                            Episode(
                                season_id=season.id,
                                episode_number=record["id"],
                                path=record["path"],
                            )
                            for record in records
                        ],
                    ]
                )
                await session.commit()
                target = await plan_pressure_target(
                    session, candidate, selected, _disk(640), None, []
                )
                assert target is not None and target.imported_at.day == 20
                split = PressureDisk(
                    640 * GIB,
                    1200 * GIB,
                    mount="/media",
                    mounts=("/media", "/media/tv/Series/two.mkv"),
                )
                with pytest.raises(PressureUnavailable, match="outside"):
                    await plan_pressure_target(
                        session, candidate, selected, split, None, []
                    )
            monkeypatch.setattr(
                cleanup, "read_pressure_disk", AsyncMock(return_value=_disk(640))
            )
            monkeypatch.setattr(
                cleanup,
                "_select_auto_delete_eligible_candidate_ids",
                AsyncMock(return_value=([candidate.id], 0, 0)),
            )
            monkeypatch.setattr(
                cleanup, "_reconcile_media_server_after_delete", AsyncMock()
            )
            monkeypatch.setattr(cleanup, "_best_effort_sonarr_refresh", AsyncMock())
            monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", AsyncMock())
            dispatch = cleanup._PressureDispatch(
                selected,
                _disk(640),
                target,
                {rule.id: pressure_rule_revision(rule)},
                control,
            )
            assert await cleanup._delete_verified_pressure_target(
                dispatch, [candidate.id], "system:test"
            ) == (1, 0)
            assert [
                request.args for request in client.delete_episode_file.await_args_list
            ] == [(1,), (2,)]
            client.delete_series.assert_awaited_once_with(
                8, delete_files=False, add_import_exclusion=True
            )
        finally:
            await engine.dispose()

    asyncio.run(run())


def _sonarr_policy(policy):
    return policy.model_copy(
        update={
            "source": StoragePressureSource(
                service_type="sonarr", service_config_id=2, path="/media"
            )
        }
    )


async def _seed_two_seasons(session, records, *, target_scope):
    """Series with S01 (files 1, 2) and S02 (file 3); one candidate of the scope."""
    series = Series(title="Series", tmdb_id=11)
    rule = ReclaimRule(
        name="Pressure",
        media_type=MediaType.SERIES,
        target_scope=target_scope,
        action={"auto_delete_enabled": True, "arr_action": "delete"},
    )
    session.add_all([series, rule])
    await session.flush()
    seasons = {
        number: Season(series_id=series.id, season_number=number) for number in (1, 2)
    }
    session.add_all(seasons.values())
    await session.flush()
    episodes = {
        record["id"]: Episode(
            season_id=seasons[record["seasonNumber"]].id,
            episode_number=record["id"],
            path=record["path"],
        )
        for record in records
    }
    session.add_all(
        [
            *episodes.values(),
            SeriesArrRef(series_id=series.id, service_config_id=2, arr_series_id=8),
        ]
    )
    await session.flush()
    candidate = ReclaimCandidate(
        media_type=MediaType.SERIES,
        matched_rule_ids=[rule.id],
        matched_criteria={},
        reason="pressure",
        series_id=series.id,
        season_id=seasons[1].id,
        episode_id=episodes[2].id if target_scope == "episode" else None,
    )
    session.add(candidate)
    await session.commit()
    return rule, candidate


def _season_records():
    return [
        {**_arr_file(1, "/media/tv/Series/s01e01.mkv", 7), "seasonNumber": 1},
        {**_arr_file(2, "/media/tv/Series/s01e02.mkv", 9), "seasonNumber": 1},
        {**_arr_file(3, "/media/tv/Series/s02e03.mkv", 20), "seasonNumber": 2},
    ]


def _sonarr_episodes(records, *, shared=False):
    episodes = [
        {
            "id": 100 + record["id"],
            "seasonNumber": record["seasonNumber"],
            "episodeNumber": record["id"],
            "episodeFileId": record["id"],
        }
        for record in records
    ]
    if shared:
        # episode 1's file also holds episode 2
        episodes[0]["episodeFileId"] = 2
    return episodes


def _patch_delete_side_effects(monkeypatch, candidate_id):
    monkeypatch.setattr(
        cleanup, "read_pressure_disk", AsyncMock(return_value=_disk(640))
    )
    monkeypatch.setattr(
        cleanup,
        "_select_auto_delete_eligible_candidate_ids",
        AsyncMock(return_value=([candidate_id], 0, 0)),
    )
    monkeypatch.setattr(cleanup, "_reconcile_media_server_after_delete", AsyncMock())
    monkeypatch.setattr(cleanup, "_best_effort_sonarr_refresh", AsyncMock())
    monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", AsyncMock())


def test_season_pressure_deletes_only_that_seasons_files(monkeypatch, policy):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        client = AsyncMock(spec=SonarrClient)
        monkeypatch.setattr(storage_pressure, "_arr_clients", lambda _: {2: client})
        monkeypatch.setattr(
            cleanup.service_manager, "sonarr_clients", lambda: {2: client}
        )
        monkeypatch.setattr(cleanup.service_manager, "get_sonarr", lambda _: client)
        selected = _sonarr_policy(policy)
        records = _season_records()
        client.get_episode_files.side_effect = lambda *_a, **_k: list(records)
        client.get_episodes.side_effect = lambda *_a, **_k: _sonarr_episodes(records)
        # S02 keeps its file, so the series must stay in Sonarr
        client.get_series.return_value = SimpleNamespace(
            seasons=[SimpleNamespace(statistics={"episodeFileCount": 1})]
        )

        async def remove_file(file_id, *, before_delete):
            await before_delete()
            records[:] = [record for record in records if record["id"] != file_id]

        client.delete_episode_file.side_effect = remove_file
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            db = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", db)
            async with db() as session:
                rule, candidate = await _seed_two_seasons(
                    session, records, target_scope="season"
                )
                target = await plan_pressure_target(
                    session, candidate, selected, _disk(640), None, []
                )
            assert storage_pressure.supported_pressure_rule(rule)
            assert target is not None
            assert [file.id for file in target.files] == [1, 2]
            assert target.preview()["scope"] == "season"
            assert target.preview()["title"] == "Series S01"
            assert target.imported_at.day == 9

            _patch_delete_side_effects(monkeypatch, candidate.id)
            dispatch = cleanup._PressureDispatch(
                selected,
                _disk(640),
                target,
                {rule.id: pressure_rule_revision(rule)},
            )
            assert await cleanup._delete_verified_pressure_target(
                dispatch, [candidate.id], "system:test"
            ) == (1, 0)
            assert [
                request.args for request in client.delete_episode_file.await_args_list
            ] == [(1,), (2,)]
            assert [record["id"] for record in records] == [3]
            client.update_season_monitoring.assert_awaited_once_with(
                8, 1, monitored=False
            )
            client.delete_season_files.assert_not_awaited()
            client.delete_series.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("shared", [False, True])
def test_episode_pressure_deletes_one_unshared_file(monkeypatch, policy, shared):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        client = AsyncMock(spec=SonarrClient)
        monkeypatch.setattr(storage_pressure, "_arr_clients", lambda _: {2: client})
        monkeypatch.setattr(
            cleanup.service_manager, "sonarr_clients", lambda: {2: client}
        )
        monkeypatch.setattr(cleanup.service_manager, "get_sonarr", lambda _: client)
        selected = _sonarr_policy(policy)
        records = _season_records()
        client.get_episode_files.side_effect = lambda *_a, **_k: list(records)
        client.get_episodes.side_effect = lambda *_a, **_k: _sonarr_episodes(
            records, shared=shared
        )
        client.get_series.return_value = SimpleNamespace(
            seasons=[SimpleNamespace(statistics={"episodeFileCount": 1})]
        )

        async def remove_file(file_id, *, before_delete):
            await before_delete()
            records[:] = [record for record in records if record["id"] != file_id]

        client.delete_episode_file.side_effect = remove_file
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            db = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", db)
            async with db() as session:
                rule, candidate = await _seed_two_seasons(
                    session, records, target_scope="episode"
                )
                if shared:
                    with pytest.raises(PressureUnavailable, match="other episodes"):
                        await plan_pressure_target(
                            session, candidate, selected, _disk(640), None, []
                        )
                    return
                target = await plan_pressure_target(
                    session, candidate, selected, _disk(640), None, []
                )
            assert target is not None
            assert [file.id for file in target.files] == [2]
            assert target.preview()["scope"] == "episode"
            assert target.preview()["title"] == "Series S01E02"

            _patch_delete_side_effects(monkeypatch, candidate.id)
            dispatch = cleanup._PressureDispatch(
                selected,
                _disk(640),
                target,
                {rule.id: pressure_rule_revision(rule)},
            )
            assert await cleanup._delete_verified_pressure_target(
                dispatch, [candidate.id], "system:test"
            ) == (1, 0)
            assert [
                request.args for request in client.delete_episode_file.await_args_list
            ] == [(2,)]
            client.unmonitor_episode.assert_awaited_once_with(102)
            client.delete_series.assert_not_awaited()
        finally:
            await engine.dispose()

    asyncio.run(run())
