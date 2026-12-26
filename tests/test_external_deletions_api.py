from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_delete_request_scheduling import seed_request
from test_movie_version_radarr_delete_routing import (
    _patch_services,
    _seed_movie_version_case,
)
from test_scheduled_deletions import database, due_job, seed

from backend.api.routes.v1 import router
from backend.core.api_tokens import generate_api_token
from backend.database import get_db
from backend.database.models import (
    ApiToken,
    BackgroundJob,
    DeleteRequest,
    GeneralSettings,
    MediaUserIdentity,
    MovieArrRef,
    MovieVersion,
    ProtectedMedia,
    ReclaimCandidate,
    ScheduledDeletion,
    ServiceConfig,
    SupplementalMediaMatch,
    User,
)
from backend.enums import BackgroundJobStatus, MediaType, Permission, Service, UserRole
from backend.jobs import candidate_file_ops, queue
from backend.models.jobs import CandidateFileOpJobPayload
from backend.services import (
    delete_request_workflow,
    schedule_workflow,
    scheduled_deletion_notices,
)
from backend.services.radarr import RadarrClient
from backend.tasks import cleanup

WHEN = "2099-06-01T12:30:00-04:00"
REQUESTS = "/api/v1/delete-requests"
SCHEDULES = "/api/v1/scheduled-deletions"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def api(monkeypatch) -> AsyncIterator:
    monkeypatch.setattr(schedule_workflow, "request_leaving_soon_sync", lambda: None)
    monkeypatch.setattr(delete_request_workflow, "notify_user", AsyncMock())
    monkeypatch.setattr(candidate_file_ops, "notify_user", AsyncMock())
    monkeypatch.setattr(candidate_file_ops, "notify_admins", AsyncMock())
    async with database(monkeypatch) as factory:
        app = FastAPI()
        app.include_router(router)

        async def session():
            async with factory() as db:
                try:
                    yield db
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

        app.dependency_overrides[get_db] = session
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, factory


async def token(db, *scopes, name="Integration", **kwargs):
    secret, prefix, digest = generate_api_token()
    row = ApiToken(
        name=name, token_prefix=prefix, token_hash=digest, scopes=list(scopes), **kwargs
    )
    db.add(row)
    await db.flush()
    return row, {"Authorization": f"Bearer {secret}"}


@pytest.mark.anyio
async def test_deletion_routes_require_bearer_and_matching_scope(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, read = await token(db, "delete_requests:read", "scheduled_deletions:read")
        _, unrelated = await token(db, "candidates:manage")
        _, expired = await token(
            db, "delete_requests:manage", expires_at=datetime.now(UTC)
        )
        _, revoked = await token(
            db, "scheduled_deletions:manage", revoked_at=datetime.now(UTC)
        )
        await db.commit()
        routes = [
            ("GET", REQUESTS, None),
            ("GET", f"{REQUESTS}/1", None),
            ("GET", f"{REQUESTS}/approval-options", None),
            ("POST", f"{REQUESTS}/1/approve", {}),
            ("POST", f"{REQUESTS}/1/deny", {}),
            ("POST", f"{REQUESTS}/1/retry", None),
            ("GET", SCHEDULES, None),
            ("GET", f"{SCHEDULES}/1", None),
            (
                "POST",
                SCHEDULES,
                {"media_type": "movie", "media_id": 1, "scheduled_at": WHEN},
            ),
            ("POST", f"{SCHEDULES}/1/reschedule", {"scheduled_at": WHEN}),
            ("POST", f"{SCHEDULES}/1/cancel", None),
        ]
        for method, url, body in routes:
            for headers, expected in (
                ({}, 401),
                (unrelated, 403),
                (expired, 401),
                (revoked, 401),
            ):
                response = await client.request(method, url, headers=headers, json=body)
                assert response.status_code == expected, (url, response.text)
            if method == "POST":
                assert (
                    await client.post(url, headers=read, json=body)
                ).status_code == 403


@pytest.mark.anyio
async def test_token_lookup_schedules_exact_movie_version_and_recovers_after_revocation(
    monkeypatch,
):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, movie, first, _, _ = await seed(db)
        first.video_resolution = "1080p"
        second = MovieVersion(
            movie_id=movie.id,
            service=Service.PLEX,
            service_item_id="movie",
            service_media_id="4k",
            library_id="movies",
            library_name="Movies",
            path="/movies/4k.mkv",
            size=0,
            video_resolution="4K",
        )
        db.add(second)
        original_token, original = await token(
            db, "media:read", "scheduled_deletions:manage"
        )
        replacement, manager = await token(
            db, "scheduled_deletions:manage", name="Replacement"
        )
        _, request_manager = await token(db, "delete_requests:manage")
        await db.commit()

        listed = await client.get(
            f"/api/v1/movies?tmdb_id={movie.tmdb_id}", headers=original
        )
        detail = await client.get(f"/api/v1/movies/{movie.id}", headers=original)
        versions = detail.json()["versions"]
        assert listed.json()["items"][0]["versions"] == versions
        assert [version["id"] for version in versions] == [first.id, second.id]
        assert versions[1] == {
            "id": second.id,
            "path": "/movies/4k.mkv",
            "service_item_id": "movie",
            "service_media_id": "4k",
            "size_bytes": 0,
            "resolution": "4K",
        }

        body = {
            "media_type": "movie",
            "media_id": movie.id,
            "movie_version_id": second.id,
            "scheduled_at": WHEN,
        }
        stale = await client.post(
            SCHEDULES, headers=original, json={**body, "movie_version_id": 9999}
        )
        assert stale.status_code == 409
        created = await client.post(SCHEDULES, headers=original, json=body)
        assert created.status_code == 201, created.text
        saved = created.json()
        assert saved["target"]["movie_version_id"] == second.id
        assert saved["scheduled_at"] == "2099-06-01T16:30:00Z"
        assert {"inventory", "routing_settings", "version_path"}.isdisjoint(
            saved["target"]
        )
        url = f"{SCHEDULES}/{saved['id']}"
        assert (
            await client.post(f"{url}/cancel", headers=request_manager)
        ).status_code == 403
        assert (
            await client.post(SCHEDULES, headers=original, json=body)
        ).status_code == 409

        executor = AsyncMock(return_value=(1, 0))
        monkeypatch.setattr(candidate_file_ops, "delete_specific_candidates", executor)
        original_token.revoked_at = datetime.now(UTC)
        await db.commit()
        old_job = await due_job(db, saved["id"])
        result = await candidate_file_ops.run_candidate_file_op_job(
            old_job.id, CandidateFileOpJobPayload.model_validate(old_job.payload)
        )
        assert result["failed"] == 1
        executor.assert_not_awaited()
        blocked = (await client.get(url, headers=manager)).json()
        assert blocked["state"] == "blocked"
        assert "revoked" in blocked["last_error"]

        recovered = await client.post(
            f"{url}/reschedule", headers=manager, json={"scheduled_at": WHEN}
        )
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["created_by_api_token_id"] == replacement.id
        job = await due_job(db, saved["id"])

        async def delete_file(candidate_ids, **_):
            async with factory() as read_db:
                candidate = await read_db.get(ReclaimCandidate, candidate_ids[0])
                assert candidate.movie_version_id == second.id
            return 1, 0

        executor.side_effect = delete_file
        result = await candidate_file_ops.run_candidate_file_op_job(
            job.id, CandidateFileOpJobPayload.model_validate(job.payload)
        )
        assert result["succeeded"] == 1
        assert (await client.get(SCHEDULES, headers=manager)).json()["total"] == 0
        assert (
            await client.get(f"{SCHEDULES}?active_only=false", headers=manager)
        ).json()["total"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario",
    [
        "hd",
        "4k",
        "protected_sibling",
        "unindexed_sibling",
        "ambiguous_entries",
        "ambiguous_files",
        "missing_file",
        "invalid_recheck",
    ],
)
async def test_schedule_movie_version_remove_if_empty(monkeypatch, scenario):
    hd_path = "/hd/Movie/1080p.mkv"
    four_k_path = (
        "/hd/Movie/4k.mkv" if scenario == "protected_sibling" else "/4k/Movie/4k.mkv"
    )
    hd_files = [{"id": 501, "path": hd_path}]
    if scenario == "protected_sibling":
        hd_files.append({"id": 502, "path": four_k_path})
    if scenario == "unindexed_sibling":
        hd_files.append({"id": 503, "path": "/hd/Movie/unindexed.mkv"})
    if scenario == "ambiguous_files":
        hd_files.append({"id": 503, "path": hd_path})
    if scenario == "missing_file":
        hd_files.clear()

    class MockRadarrClient(RadarrClient):
        pass

    def radarr_client(files, *, invalid_recheck=False):
        client = MockRadarrClient(api_key="test", base_url="http://radarr.invalid")

        async def response(method, endpoint, **kwargs):
            if (method, endpoint) == ("GET", "moviefile"):
                if invalid_recheck and not files:
                    return 200, [None]
                return 200, list(files)
            if (method, endpoint) == ("DELETE", "moviefile/bulk"):
                ids = kwargs["json"]["movieFileIds"]
                files[:] = [row for row in files if row["id"] not in ids]
                return 204, None
            if (method, endpoint) == ("DELETE", "movie/editor"):
                return 200, None
            assert (method, endpoint) == ("POST", "command")
            return 201, None

        request = AsyncMock(side_effect=response)
        monkeypatch.setattr(client, "_make_request", request)
        return client, request

    hd_client, hd_request = radarr_client(
        hd_files, invalid_recheck=scenario == "invalid_recheck"
    )
    four_k_client, four_k_request = radarr_client([{"id": 504, "path": four_k_path}])
    load_playback_guard = candidate_file_ops.PlaybackGuard.load
    monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", AsyncMock())
    monkeypatch.setattr(cleanup, "record_operations", AsyncMock())
    monkeypatch.setattr(cleanup, "persist_operation_details", AsyncMock())
    monkeypatch.setattr(
        scheduled_deletion_notices, "notify_schedule_creator", AsyncMock()
    )

    async with api(monkeypatch) as (client, factory):
        monkeypatch.setattr(
            candidate_file_ops.PlaybackGuard,
            "load",
            AsyncMock(side_effect=load_playback_guard),
        )
        async with factory() as db:
            movie_id, _, hd_config_id = await _seed_movie_version_case(
                db,
                version_paths=[hd_path, four_k_path],
                candidate_version_indexes=[],
                arr_movie_path="/hd/Movie",
                protected_version_indexes=[1]
                if scenario == "protected_sibling"
                else [],
            )
            settings = (await db.scalars(select(GeneralSettings))).one()
            settings.default_arr_delete_behavior = "remove_if_empty"
            settings.add_arr_import_exclusions_on_delete = scenario != "4k"
            four_k_config = ServiceConfig(
                service_type=Service.RADARR,
                base_url="http://radarr-4k.invalid",
                api_key="test",
                name="4K Radarr",
                enabled=True,
            )
            db.add(four_k_config)
            await db.flush()
            four_k_config_id = four_k_config.id
            db.add(
                MovieArrRef(
                    movie_id=movie_id,
                    service_config_id=four_k_config_id,
                    arr_movie_id=66,
                    arr_movie_path="/hd/Movie"
                    if scenario == "ambiguous_entries"
                    else "/4k/Movie",
                    tmdb_id=101,
                )
            )
            version_ids = list(
                await db.scalars(select(MovieVersion.id).order_by(MovieVersion.id))
            )
            _, headers = await token(db, "scheduled_deletions:manage")
            await db.commit()

        _patch_services(
            monkeypatch, {hd_config_id: hd_client, four_k_config_id: four_k_client}
        )
        selected_index = int(scenario == "4k")
        selected_id = version_ids[selected_index]
        created = await client.post(
            SCHEDULES,
            headers=headers,
            json={
                "media_type": "movie",
                "media_id": movie_id,
                "movie_version_id": selected_id,
                "scheduled_at": WHEN,
            },
        )
        assert created.status_code == 201, created.text
        schedule_id = created.json()["id"]
        async with factory() as db:
            due = await due_job(db, schedule_id)
        job = await queue.claim_next_background_job("test")
        assert job is not None and job.id == due.id
        result = await candidate_file_ops.run_candidate_file_op_job(
            job.id, CandidateFileOpJobPayload.model_validate(job.payload)
        )
        status = await client.get(f"{SCHEDULES}/{schedule_id}", headers=headers)
        assert status.status_code == 200
        async with factory() as db:
            remaining = list(
                await db.scalars(select(MovieVersion.id).order_by(MovieVersion.id))
            )
            assert await db.scalar(select(ReclaimCandidate.id)) is None

        request, other_request = (
            (four_k_request, hd_request)
            if selected_index
            else (hd_request, four_k_request)
        )
        other_request.assert_not_awaited()
        failure_message = {
            "ambiguous_entries": "Multiple Radarr entries match",
            "ambiguous_files": "Could not verify the selected movie file",
            "missing_file": "Could not verify the selected movie file",
        }.get(scenario)
        calls = request.await_args_list
        if failure_message:
            assert status.json()["state"] == "failed"
            assert failure_message in status.json()["last_error"]
            assert result["failed"] == 1
            assert remaining == version_ids
            assert all(call.args[0] == "GET" for call in calls)
            return

        assert status.json()["state"] == "completed"
        assert result["succeeded"] == 1
        assert remaining == [version_ids[1 - selected_index]]
        assert [call.args for call in calls[:3]] == [
            ("GET", "moviefile"),
            ("DELETE", "moviefile/bulk"),
            ("GET", "moviefile"),
        ]
        assert calls[1].kwargs["json"] == {
            "movieFileIds": [504 if selected_index else 501]
        }
        if scenario in {"hd", "4k"}:
            assert [call.args for call in calls[3:]] == [("DELETE", "movie/editor")]
            assert calls[3].kwargs["json"] == {
                "movieIds": [66 if selected_index else 55],
                "deleteFiles": False,
                "addImportExclusion": not selected_index,
            }
        else:
            assert [call.args for call in calls[3:]] == [("POST", "command")]


@pytest.mark.anyio
async def test_request_manager_can_review_and_manage_linked_schedule(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, request, _, _ = await seed_request(db, days=3)
        reviewer, reviews = await token(db, "delete_requests:manage")
        _, schedules = await token(db, "scheduled_deletions:manage")
        await db.commit()
        detail = f"{REQUESTS}/{request.id}"
        page = await client.get(
            f"{REQUESTS}?status=pending&per_page=1", headers=reviews
        )
        assert page.json()["total"] == page.json()["total_pages"] == 1
        assert page.json()["items"][0]["requested_by_user_id"] == user.id
        options = await client.get(f"{REQUESTS}/approval-options", headers=reviews)
        assert options.json()["delete_request_grace_period_days"] == 3

        approved = await client.post(f"{detail}/approve", headers=reviews, json={})
        assert approved.status_code == 200, approved.text
        response = approved.json()
        assert response["reviewed_by_api_token_id"] == reviewer.id
        assert response["reviewed_by_api_token_name"] == reviewer.name
        assert response["reviewed_by_user_id"] is None
        assert response["schedule_state"] == "scheduled"
        schedule_id = response["scheduled_deletion_id"]
        url = f"{SCHEDULES}/{schedule_id}"
        assert (
            await client.post(f"{detail}/retry", headers=reviews)
        ).status_code == 409
        reschedule = {"scheduled_at": WHEN}
        assert (
            await client.post(f"{url}/reschedule", headers=schedules, json=reschedule)
        ).status_code == 403
        assert (
            await client.post(f"{url}/cancel", headers=schedules)
        ).status_code == 403
        changed = await client.post(
            f"{url}/reschedule", headers=reviews, json=reschedule
        )
        assert changed.status_code == 200
        assert changed.json()["delete_request_id"] == request.id
        assert (await client.post(f"{url}/cancel", headers=reviews)).status_code == 200
        updated = await client.get(detail, headers=reviews)
        assert updated.json()["schedule_state"] == "canceled"


@pytest.mark.anyio
async def test_exact_server_items_across_leaving_soon_requests_and_schedules(
    monkeypatch,
):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, version, _, _ = await seed(db)
        db.add(GeneralSettings(delete_request_grace_period_days=3))
        sibling = MovieVersion(
            movie_id=version.movie_id,
            service=Service.PLEX,
            service_item_id=version.service_item_id,
            service_media_id="4k",
            library_id="movies",
            library_name="Movies",
            path="/movies/4k.mkv",
        )
        main = ServiceConfig(
            service_type=Service.PLEX,
            name="Main",
            base_url="http://private-main",
            api_key="private-key",
            is_main=True,
        )
        linked = ServiceConfig(
            service_type=Service.PLEX,
            name="Linked",
            base_url="http://private-linked",
            api_key="private-key",
        )
        db.add_all([main, linked, sibling])
        await db.flush()
        db.add_all(
            [
                SupplementalMediaMatch(
                    source_service=Service.PLEX,
                    source_service_config_id=linked.id,
                    source_item_id=version.service_item_id,
                    media_type=MediaType.MOVIE,
                    movie_id=version.movie_id,
                    source_media_id="linked-hd",
                    path_tail="movies/original.mkv",
                ),
                SupplementalMediaMatch(
                    source_service=Service.PLEX,
                    source_service_config_id=linked.id,
                    source_item_id="sibling-item",
                    media_type=MediaType.MOVIE,
                    movie_id=version.movie_id,
                    source_media_id="linked-4k",
                    path_tail="movies/4k.mkv",
                ),
            ]
        )
        _, headers = await token(
            db, "candidates:read", "delete_requests:manage", "scheduled_deletions:read"
        )
        await db.commit()
        expected = [
            {
                "source_service": "plex",
                "source_service_config_id": main.id,
                "source_service_name": "Main",
                "source_item_id": version.service_item_id,
                "source_media_id": version.service_media_id,
            },
            {
                "source_service": "plex",
                "source_service_config_id": linked.id,
                "source_service_name": "Linked",
                "source_item_id": version.service_item_id,
                "source_media_id": "linked-hd",
            },
        ]
        feed = "/api/v1/leaving-soon"
        (item,) = (await client.get(feed, headers=headers)).json()["items"]
        assert item["source"] == "candidate"
        assert item["media_server_items"] == expected

        request = DeleteRequest(
            media_type=MediaType.MOVIE,
            requested_by_user_id=user.id,
            movie_id=movie.id,
            movie_version_id=version.id,
            target_scope="movie_version",
        )
        db.add(request)
        await db.commit()
        assert (await client.get(feed, headers=headers)).json()["items"] == []

        detail = f"{REQUESTS}/{request.id}"
        assert (await client.get(REQUESTS, headers=headers)).json()["items"][0][
            "media_server_items"
        ] == expected
        assert (await client.get(detail, headers=headers)).json()[
            "media_server_items"
        ] == expected

        approved = await client.post(f"{detail}/approve", headers=headers, json={})
        assert approved.status_code == 200, approved.text
        assert approved.json()["media_server_items"] == expected
        schedule_id = approved.json()["scheduled_deletion_id"]
        url = f"{SCHEDULES}/{schedule_id}"
        response = await client.get(url, headers=headers)
        assert response.json()["target"]["media_server_items"] == expected
        assert "private-" not in response.text and ".mkv" not in response.text
        assert (await client.get(SCHEDULES, headers=headers)).json()["items"][0][
            "target"
        ]["media_server_items"] == expected
        (item,) = (await client.get(feed, headers=headers)).json()["items"]
        assert item["source"] == "delete_request"
        assert item["media_server_items"] == expected

        # Legacy schedules resolve from the exact stored scope. If the same row
        # now points at a different file, the original identity is unavailable.
        schedule = await db.get(ScheduledDeletion, schedule_id)
        assert schedule.target["media_server_items"] == expected
        schedule.target = {
            key: value
            for key, value in schedule.target.items()
            if key != "media_server_items"
        }
        await db.commit()
        assert (await client.get(url, headers=headers)).json()["target"][
            "media_server_items"
        ] == expected
        sibling.path = "/another/movies/original.mkv"
        await db.commit()
        assert (await client.get(url, headers=headers)).json()["target"][
            "media_server_items"
        ] == expected[:1]
        version.path = "/movies/replaced.mkv"
        await db.commit()
        assert (await client.get(url, headers=headers)).json()["target"][
            "media_server_items"
        ] == []


@pytest.mark.anyio
async def test_expired_immediate_approval_cannot_execute_and_can_be_retried(
    monkeypatch,
):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, request, _, _ = await seed_request(db, days=3)
        reviewer, approval = await token(db, "delete_requests:manage")
        retrier, retry = await token(db, "delete_requests:manage", name="Retry token")
        await db.commit()
        url = f"{REQUESTS}/{request.id}"
        approved = await client.post(
            f"{url}/approve", headers=approval, json={"scheduled_at": None}
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["scheduled_deletion_id"] is None
        job = await db.scalar(select(BackgroundJob))
        assert job.payload["requested_by_api_token_id"] == reviewer.id
        assert job.payload["requested_by_user_id"] is None

        reviewer.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        executor = AsyncMock()
        monkeypatch.setattr(candidate_file_ops, "delete_specific_candidates", executor)
        result = await candidate_file_ops.run_candidate_file_op_job(
            job.id, CandidateFileOpJobPayload.model_validate(job.payload)
        )
        assert result["failed"] == 1
        executor.assert_not_awaited()
        assert (
            "expired"
            in (await client.get(url, headers=retry)).json()["execution_error"]
        )
        job.status = BackgroundJobStatus.FAILED
        await db.commit()

        retried = await client.post(f"{url}/retry", headers=retry)
        assert retried.status_code == 200, retried.text
        assert retried.json()["execution_error"] is None
        assert retried.json()["reviewed_by_api_token_id"] == reviewer.id
        new_job = await db.scalar(
            select(BackgroundJob).order_by(BackgroundJob.id.desc())
        )
        assert new_job.payload["requested_by_api_token_id"] == retrier.id
        assert (await client.post(f"{url}/retry", headers=retry)).status_code == 409
        assert await db.scalar(select(ScheduledDeletion)) is None


@pytest.mark.anyio
async def test_immediate_approval_and_queue_commit_together(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, request, _, _ = await seed_request(db)
        reviewer, headers = await token(db, "delete_requests:manage")
        await db.commit()
        url = f"{REQUESTS}/{request.id}"
        monkeypatch.setattr(
            delete_request_workflow,
            "queue_candidate_file_op_job",
            AsyncMock(side_effect=RuntimeError("queue write failed")),
        )
        with pytest.raises(RuntimeError, match="queue write failed"):
            await client.post(f"{url}/approve", headers=headers, json={})
        pending = (await client.get(url, headers=headers)).json()
        assert pending["status"] == "pending"
        assert pending["reviewed_by_api_token_id"] is None
        assert await db.scalar(select(BackgroundJob)) is None
        assert (
            await db.scalar(
                select(ReclaimCandidate).where(
                    ReclaimCandidate.delete_request_id == request.id
                )
            )
            is None
        )

        denied = await client.post(
            f"{url}/deny", headers=headers, json={"admin_notes": "Keep this"}
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["status"] == "denied"
        assert denied.json()["reviewed_by_api_token_id"] == reviewer.id
        assert denied.json()["admin_notes"] == "Keep this"


@pytest.mark.anyio
async def test_queued_request_cannot_broaden_when_its_movie_version_disappears(
    monkeypatch,
):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, request, _, _ = await seed_request(db)
        _, headers = await token(db, "delete_requests:manage")
        await db.commit()
        url = f"{REQUESTS}/{request.id}"
        approved = await client.post(f"{url}/approve", headers=headers, json={})
        assert approved.status_code == 200, approved.text
        job = await db.scalar(select(BackgroundJob))
        version = await db.get(MovieVersion, request.movie_version_id)
        await db.delete(version)
        await db.commit()

        executor = AsyncMock()
        monkeypatch.setattr(candidate_file_ops, "delete_specific_candidates", executor)
        result = await candidate_file_ops.run_candidate_file_op_job(
            job.id, CandidateFileOpJobPayload.model_validate(job.payload)
        )
        assert result["failed"] == 1
        executor.assert_not_awaited()
        detail = (await client.get(url, headers=headers)).json()
        assert detail["target_available"] is False
        assert detail["executed_at"] is None


async def link_requester(db, user, *configs, source_user_id="u1"):
    """Link a media server account to a user on each of the given servers."""
    for config in configs:
        db.add(
            MediaUserIdentity(
                source_service=Service.PLEX,
                source_service_config_id=config.id,
                source_user_id=source_user_id,
                username=source_user_id,
                username_normalized=source_user_id,
                last_seen_at=datetime.now(UTC),
                user_id=user.id,
            )
        )
    await db.commit()


async def seed_servers(db):
    """A movie with one version on the main server, plus a linked server."""
    user, movie, version, _, _ = await seed(db)
    main = ServiceConfig(
        service_type=Service.PLEX,
        name="Main",
        base_url="http://main",
        api_key="key",
        is_main=True,
    )
    linked = ServiceConfig(
        service_type=Service.PLEX, name="Linked", base_url="http://linked", api_key="k"
    )
    db.add_all([main, linked])
    await db.flush()
    return user, movie, version, main, linked


def file_request(config=None, *, source_user_id="u1", **body):
    requester = {"source_service": "plex", "source_user_id": source_user_id}
    if config is not None:
        requester["source_service_config_id"] = config.id
    return {"media_type": "movie", "tmdb_id": 987, "requester": requester, **body}


async def filed_requests(factory):
    async with factory() as db:
        return (await db.scalars(select(DeleteRequest))).all()


@pytest.mark.anyio
async def test_filing_a_delete_request_needs_the_create_scope(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        _, movie, _, main, _ = await seed_servers(db)
        _, read = await token(db, "delete_requests:read")
        _, manage = await token(db, "delete_requests:manage")
        await db.commit()
        body = file_request(main)
        assert (await client.post(REQUESTS, json=body)).status_code == 401
        for headers in (read, manage):
            response = await client.post(REQUESTS, headers=headers, json=body)
            assert response.status_code == 403, response.text
        assert await filed_requests(factory) == []


@pytest.mark.anyio
async def test_filing_a_delete_request_rejects_unusable_identities(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, _, _, main, linked = await seed_servers(db)
        other = User(username="other", password_hash="unused", role=UserRole.ADMIN)
        db.add(other)
        await db.flush()
        _, headers = await token(db, "delete_requests:create")
        await db.commit()

        async def file(body):
            return await client.post(REQUESTS, headers=headers, json=body)

        # nobody is linked to this identity
        assert (await file(file_request(main))).status_code == 404
        await link_requester(db, user, main)
        await link_requester(db, other, linked)
        # the same ID belongs to two users on two servers
        assert (await file(file_request())).status_code == 409
        # disabled accounts and accounts without the request permission
        user.is_active = False
        await db.commit()
        assert (await file(file_request(main))).status_code == 403
        user.is_active = True
        user.role = UserRole.USER
        user.permissions = [Permission.AUTO_APPROVE.value]
        await db.commit()
        assert (await file(file_request(main))).status_code == 403
        assert await filed_requests(factory) == []


@pytest.mark.anyio
async def test_filing_a_delete_request_creates_one_pending_request(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, _, main, _ = await seed_servers(db)
        await link_requester(db, user, main)
        submitter, headers = await token(
            db, "delete_requests:create", name="Media bridge"
        )
        _, reader = await token(db, "delete_requests:read")
        await db.commit()
        body = file_request(main, reason="Nobody watches it")
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 201, response.text
        created = response.json()
        assert created["status"] == "pending"
        assert created["media_id"] == movie.id
        assert created["media_title"] == "Scheduled movie"
        assert not {"requested_by_user_id", "requested_by", "username", "user"} & set(
            created
        )
        assert "scheduler" not in response.text
        assert "submitted_by_api_token_id" not in created
        assert "submitted_by_api_token_name" not in created
        (row,) = await filed_requests(factory)
        assert row.requested_by_user_id == user.id and row.id == created["id"]

        duplicate = await client.post(REQUESTS, headers=headers, json=body)
        assert duplicate.status_code == 400
        assert len(await filed_requests(factory)) == 1

        submitter.revoked_at = datetime.now(UTC)
        submitter.name = "Renamed"
        await db.commit()
        detail = await client.get(f"{REQUESTS}/{created['id']}", headers=reader)
        assert detail.status_code == 200, detail.text
        assert detail.json()["submitted_by_api_token_id"] == submitter.id
        assert detail.json()["submitted_by_api_token_name"] == "Media bridge"


@pytest.mark.anyio
async def test_filing_a_delete_request_refuses_protected_media(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, _, main, _ = await seed_servers(db)
        await link_requester(db, user, main)
        db.add(
            ProtectedMedia(
                media_type=MediaType.MOVIE, movie_id=movie.id, permanent=True
            )
        )
        _, headers = await token(db, "delete_requests:create")
        await db.commit()
        response = await client.post(REQUESTS, headers=headers, json=file_request(main))
        assert response.status_code == 400
        assert "protected" in response.json()["detail"]
        assert await filed_requests(factory) == []


@pytest.mark.anyio
async def test_filing_a_delete_request_by_server_item_id(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, version, main, _ = await seed_servers(db)
        await link_requester(db, user, main)
        _, headers = await token(db, "delete_requests:create")
        await db.commit()

        def by_item(item_id, config=None):
            body = file_request(config)
            del body["tmdb_id"]
            return {**body, "source_item_id": item_id}

        missing = await client.post(
            REQUESTS, headers=headers, json=by_item("no-such-item", main)
        )
        assert missing.status_code == 404
        assert await filed_requests(factory) == []

        # without a server ID, the requester's own server is used
        response = await client.post(REQUESTS, headers=headers, json=by_item("movie"))
        assert response.status_code == 201, response.text
        assert response.json()["media_id"] == movie.id
        assert response.json()["movie_version_id"] == version.id


@pytest.mark.anyio
async def test_server_item_id_never_resolves_on_another_servers_title(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, version, main, linked = await seed_servers(db)
        version.service_item_id = "1234"  # the main server's ID for this movie
        _, headers = await token(db, "delete_requests:create")
        await db.commit()
        body = file_request()
        del body["tmdb_id"]
        body["source_item_id"] = "1234"

        # the account only exists on the linked server, where 1234 is not synced
        await link_requester(db, user, linked)
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 404, response.text
        assert await filed_requests(factory) == []

        # an account on both servers has to say which one the ID belongs to
        await link_requester(db, user, main)
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 409, response.text
        body["requester"]["source_service_config_id"] = main.id
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 201, response.text
        assert response.json()["media_id"] == movie.id


@pytest.mark.anyio
async def test_filing_a_delete_request_bounds_its_inputs(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, _, _, main, _ = await seed_servers(db)
        await link_requester(db, user, main)
        _, headers = await token(db, "delete_requests:create")
        await db.commit()
        huge = 2**70
        bodies = [
            file_request(movie_version_id=huge),
            file_request(season_id=huge),
            file_request(episode_id=huge),
            file_request(source_user_id=""),
            file_request(source_user_id="x" * 256),
        ]
        bodies.append(file_request(main))
        bodies[-1]["requester"]["source_service_config_id"] = huge
        for body in bodies:
            response = await client.post(REQUESTS, headers=headers, json=body)
            assert response.status_code == 422, (body, response.text)


@pytest.mark.anyio
async def test_server_item_matching_all_movie_versions_requires_explicit_version(
    monkeypatch,
):
    async with api(monkeypatch) as (client, factory), factory() as db:
        user, movie, first, main, _ = await seed_servers(db)
        await link_requester(db, user, main)
        db.add(
            MovieVersion(
                movie_id=movie.id,
                service=first.service,
                service_item_id=first.service_item_id,
                service_media_id="4k",
                library_id="movies",
                library_name="Movies",
                path="/movies/4k.mkv",
            )
        )
        _, headers = await token(db, "delete_requests:create")
        await db.commit()

        body = file_request(main, source_item_id=first.service_item_id)
        del body["tmdb_id"]
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 409, response.text
        assert await filed_requests(factory) == []

        body["movie_version_id"] = first.id
        response = await client.post(REQUESTS, headers=headers, json=body)
        assert response.status_code == 201, response.text
        (row,) = await filed_requests(factory)
        assert row.movie_version_id == first.id
        assert row.target_scope == "movie_version"
