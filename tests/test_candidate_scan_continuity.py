"""Keep candidate clocks through unverified scans (#526)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.routes.calendar import get_calendar
from backend.api.routes.v1.candidates import get_candidate, list_candidates
from backend.core.api_tokens import API_TOKEN_CANDIDATES_READ_SCOPE, ApiPrincipal
from backend.core.rule_engine import PlaybackHistoryResolver
from backend.database import Base
from backend.database.models import (
    DeleteRequest,
    Episode,
    Movie,
    MovieVersion,
    ProtectedMedia,
    ProtectionRequest,
    ReclaimCandidate,
    ReclaimHistory,
    ReclaimRule,
    Season,
    Series,
    SeriesArrRef,
    ServiceConfig,
    User,
)
from backend.enums import MediaType, Service, UserRole
from backend.models.cleanup import MatchedCandidateRecord
from backend.tasks import cleanup

SCOPES = ["movie_version", "series", "season", "episode"]
FLAGGED_AT = datetime(2026, 1, 1)


@asynccontextmanager
async def _database(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(cleanup, "async_db", sessions)
        yield sessions
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("source", "scope", "expected"),
    [
        ("active_protection", "season", {"series", "s08", "s08e01", "s08e02"}),
        ("active_protection", "episode", {"series", "s08", "s08e01"}),
        (
            "active_protection",
            "series",
            {"series", "s07", "s08", "s07e01", "s08e01", "s08e02"},
        ),
        ("expired_protection", "season", set()),
        ("pending_protection_request", "season", {"series", "s08", "s08e01", "s08e02"}),
        ("pending_delete_request", "season", {"series", "s08", "s08e01", "s08e02"}),
    ],
)
def test_auto_delete_holds_follow_the_media_scope(monkeypatch, source, scope, expected):
    async def run():
        async with _database(monkeypatch) as sessions, sessions() as db:
            user = User(username="admin", password_hash="x", role=UserRole.ADMIN)
            series = Series(title="Show", tmdb_id=556)
            rule = _rule("season")
            db.add_all([user, series, rule])
            await db.flush()
            s07 = Season(series_id=series.id, season_number=7)
            s08 = Season(series_id=series.id, season_number=8)
            db.add_all([s07, s08])
            await db.flush()
            s07e01 = Episode(season_id=s07.id, episode_number=1)
            s08e01 = Episode(season_id=s08.id, episode_number=1)
            s08e02 = Episode(season_id=s08.id, episode_number=2)
            db.add_all([s07e01, s08e01, s08e02])
            await db.flush()

            now = datetime.now(UTC)
            candidates = {}
            for name, season, episode in (
                ("series", None, None),
                ("s07", s07, None),
                ("s08", s08, None),
                ("s07e01", s07, s07e01),
                ("s08e01", s08, s08e01),
                ("s08e02", s08, s08e02),
            ):
                candidate = ReclaimCandidate(
                    media_type=MediaType.SERIES,
                    matched_rule_ids=[rule.id],
                    matched_criteria={},
                    reason="matched",
                    series_id=series.id,
                    season_id=season.id if season else None,
                    episode_id=episode.id if episode else None,
                )
                candidate.created_at = now - timedelta(days=16)
                candidates[name] = candidate
                db.add(candidate)

            hold_target = {
                "media_type": MediaType.SERIES,
                "series_id": series.id if scope != "episode" else None,
                "season_id": s08.id if scope == "season" else None,
                "episode_id": s08e01.id if scope == "episode" else None,
            }
            if source == "pending_protection_request":
                hold = ProtectionRequest(requested_by_user_id=user.id, **hold_target)
            elif source == "pending_delete_request":
                hold = DeleteRequest(requested_by_user_id=user.id, **hold_target)
            else:
                hold = ProtectedMedia(
                    **hold_target,
                    source="rule",
                    source_rule_id=rule.id,
                    permanent=source != "expired_protection",
                    expires_at=now - timedelta(days=1)
                    if source == "expired_protection"
                    else None,
                )
            db.add(hold)
            await db.commit()

            messages = []
            monkeypatch.setattr(cleanup.LOG, "info", messages.append)
            blocked_ids = {candidates[name].id for name in expected}
            eligible_ids = {
                candidate.id for candidate in candidates.values()
            } - blocked_ids
            (
                selected,
                skipped,
                waiting,
            ) = await cleanup._select_auto_delete_eligible_candidate_ids()
            assert set(selected) == eligible_ids
            assert (skipped, waiting) == (len(blocked_ids), 0)
            for candidate_id in blocked_ids:
                assert any(
                    f"skipped candidate {candidate_id} because of {source}" in message
                    for message in messages
                )

            principal = ApiPrincipal(
                1, "test", frozenset({API_TOKEN_CANDIDATES_READ_SCOPE})
            )
            api = await list_candidates(
                principal,
                db,
                tmdb_id=None,
                series_id=series.id,
                season_number=None,
                episode_number=None,
                auto_delete_state="blocked",
                rule_id=None,
            )
            assert {item.id for item in api.items} == blocked_ids
            for item in api.items:
                assert not item.auto_delete_is_eligible
                (blocker,) = item.auto_delete_blockers
                assert blocker.code == source
                assert blocker.scope == scope
                assert blocker.season_number == (8 if scope != "series" else None)
                assert blocker.episode_number == (1 if scope == "episode" else None)

            detail = await get_candidate(candidates["series"].id, principal, db)
            assert detail.auto_delete_is_eligible == ("series" not in expected)
            assert bool(detail.auto_delete_blockers) == ("series" in expected)

            deadline = (now - timedelta(days=2)).date()
            calendar = await get_calendar(
                _user=user, start=deadline, end=deadline, db=db
            )
            assert {
                item.candidate_id for day in calendar.days for item in day.items
            } == eligible_ids
            assert {item.candidate_id for item in calendar.held_items} == blocked_ids
            assert calendar.held_count == len(blocked_ids)

    asyncio.run(run())


def _rule(scope, field="playback.play_count"):
    conditions = [
        {"type": "condition", "field": field, "operator": "less_than", "value": 6}
    ]
    if field == "seerr.requested":
        conditions = [{"type": "condition", "field": field, "operator": "is_true"}]
    return ReclaimRule(
        name=f"Cleanup {scope}",
        media_type=MediaType.MOVIE if scope == "movie_version" else MediaType.SERIES,
        target_scope=scope,
        definition={
            "version": 1,
            "root": {"type": "group", "op": "and", "children": conditions},
        },
        action={
            "candidate": True,
            "auto_delete_enabled": True,
            "auto_delete_delay_days": 14,
        },
    )


async def _seed(db, scope, field="playback.play_count"):
    movie = Movie(title="Movie", tmdb_id=101, size=1000)
    series = Series(title="Show", tmdb_id=102, size=1000)
    rule = _rule(scope, field)
    db.add_all([movie, series, rule])
    await db.flush()
    version = MovieVersion(
        movie_id=movie.id,
        service=Service.PLEX,
        service_item_id="item",
        service_media_id="media",
        library_id="movies",
        library_name="Movies",
        path="/media/movie.mkv",
        size=1000,
    )
    season = Season(
        series_id=series.id,
        season_number=1,
        path="/media/show/Season 01",
        size=1000,
        episode_count=1,
    )
    db.add_all([version, season])
    await db.flush()
    episode = Episode(
        season_id=season.id, episode_number=1, path="/media/show/episode.mkv", size=1000
    )
    db.add(episode)
    await db.flush()
    identities = {
        "movie_version": dict(movie_id=movie.id, movie_version_id=version.id),
        "series": dict(series_id=series.id),
        "season": dict(series_id=series.id, season_id=season.id),
        "episode": dict(
            series_id=series.id, season_id=season.id, episode_id=episode.id
        ),
    }[scope]
    target_id = {
        "movie_version": version.id,
        "series": series.id,
        "season": season.id,
        "episode": episode.id,
    }[scope]
    record = MatchedCandidateRecord(
        media_type=rule.media_type,
        matched_rule_ids=[rule.id],
        matched_criteria={},
        reason="matched",
        reason_data=[],
        estimated_space_bytes=1000,
        **identities,
    )
    candidate = ReclaimCandidate(
        media_type=rule.media_type,
        matched_rule_ids=[rule.id],
        matched_criteria={},
        reason="matched",
        **identities,
    )
    candidate.created_at = FLAGGED_AT
    candidate.auto_delete_timer_started_at = FLAGGED_AT + timedelta(days=1)
    candidate.auto_delete_postponed_until = FLAGGED_AT + timedelta(days=2)
    candidate.lifecycle_reason = "Original lifecycle controls"
    candidate.requester_warned_at = FLAGGED_AT
    candidate.approved_for_deletion = True
    db.add(candidate)
    await db.commit()
    return rule.id, candidate.id, target_id, record


async def _process(db, scope, rules):
    if scope in {"movie_version", "series"}:
        media_type = MediaType.MOVIE if scope == "movie_version" else MediaType.SERIES
        return await cleanup._process_media(db, rules, media_type)
    if scope == "season":
        return await cleanup._process_series_seasons(db, rules)
    return await cleanup._process_series_episodes(db, rules)


async def _assert_original(db, candidate_id):
    candidate = await db.get(ReclaimCandidate, candidate_id)
    assert candidate is not None
    assert candidate.created_at == FLAGGED_AT
    assert candidate.auto_delete_timer_started_at == FLAGGED_AT + timedelta(days=1)
    assert candidate.auto_delete_postponed_until == FLAGGED_AT + timedelta(days=2)
    assert candidate.lifecycle_reason == "Original lifecycle controls"
    assert candidate.requester_warned_at == FLAGGED_AT
    assert candidate.approved_for_deletion is True
    return candidate


@pytest.mark.parametrize("scope", SCOPES)
def test_unknown_item_data_preserves_candidate_until_verified(monkeypatch, scope):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                rule_id, candidate_id, target_id, _ = await _seed(db, scope)
            for _ in range(2):
                async with sessions() as db:
                    PlaybackHistoryResolver({}).activate()
                    rule = await db.get(ReclaimRule, rule_id)
                    await _process(db, scope, [rule])
                async with sessions() as db:
                    await _assert_original(db, candidate_id)
                assert (await cleanup._select_auto_delete_eligible_candidate_ids())[
                    0
                ] == []

            async with sessions() as db:
                PlaybackHistoryResolver(
                    {(scope, target_id): {"playback.play_count": 0}}
                ).activate()
                await _process(db, scope, [await db.get(ReclaimRule, rule_id)])
            async with sessions() as db:
                await _assert_original(db, candidate_id)
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[0] == [
                candidate_id
            ]

            async with sessions() as db:
                PlaybackHistoryResolver(
                    {(scope, target_id): {"playback.play_count": 10}}
                ).activate()
                await _process(db, scope, [await db.get(ReclaimRule, rule_id)])
            async with sessions() as db:
                assert await db.get(ReclaimCandidate, candidate_id) is None

            async with sessions() as db:
                PlaybackHistoryResolver(
                    {(scope, target_id): {"playback.play_count": 0}}
                ).activate()
                await _process(db, scope, [await db.get(ReclaimRule, rule_id)])
            async with sessions() as db:
                reflagged = (await db.scalars(select(ReclaimCandidate))).one()
                assert reflagged.created_at > FLAGGED_AT
                assert reflagged.auto_delete_timer_started_at is None
                assert reflagged.auto_delete_postponed_until is None

    asyncio.run(run())


@pytest.mark.parametrize("scope", SCOPES)
def test_unknown_data_does_not_create_new_candidates(monkeypatch, scope):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                rule_id, candidate_id, _, _ = await _seed(db, scope)
                await db.delete(await db.get(ReclaimCandidate, candidate_id))
                await db.commit()
            async with sessions() as db:
                PlaybackHistoryResolver({}).activate()
                assert await _process(
                    db, scope, [await db.get(ReclaimRule, rule_id)]
                ) == (0, 0, 0)
            async with sessions() as db:
                assert (await db.scalars(select(ReclaimCandidate))).all() == []

    asyncio.run(run())


@pytest.mark.parametrize("scope", SCOPES)
def test_known_match_does_not_discard_an_unknown_previous_rule(monkeypatch, scope):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                rule_id, candidate_id, target_id, _ = await _seed(db, scope)
                other = _rule(scope, "media.size")
                other.definition["root"]["children"][0]["value"] = 2000
                other.action["auto_delete_delay_days"] = 0
                db.add(other)
                await db.commit()
                other_id = other.id
            async with sessions() as db:
                PlaybackHistoryResolver({}).activate()
                rules = list((await db.scalars(select(ReclaimRule))).all())
                await _process(db, scope, rules)
            async with sessions() as db:
                candidate = await _assert_original(db, candidate_id)
                assert candidate.matched_rule_ids == [rule_id]
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[0] == []

            async with sessions() as db:
                PlaybackHistoryResolver(
                    {(scope, target_id): {"playback.play_count": 10}}
                ).activate()
                await _process(
                    db, scope, list((await db.scalars(select(ReclaimRule))).all())
                )
            async with sessions() as db:
                candidate = await _assert_original(db, candidate_id)
                assert candidate.matched_rule_ids == [other_id]
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[0] == [
                candidate_id
            ]

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["and", "or"])
def test_known_rule_branch_resolves_unknown_data(monkeypatch, operation):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                rule_id, candidate_id, _, _ = await _seed(db, "movie_version")
                rule = await db.get(ReclaimRule, rule_id)
                definition = deepcopy(rule.definition)
                definition["root"]["op"] = operation
                definition["root"]["children"].append(
                    {
                        "type": "condition",
                        "field": "media.size",
                        "operator": "greater_than",
                        "value": 1 if operation == "or" else 2000,
                    }
                )
                rule.definition = definition
                await db.commit()
            async with sessions() as db:
                PlaybackHistoryResolver({}).activate()
                await _process(
                    db, "movie_version", [await db.get(ReclaimRule, rule_id)]
                )
            async with sessions() as db:
                if operation == "and":
                    assert await db.get(ReclaimCandidate, candidate_id) is None
                else:
                    await _assert_original(db, candidate_id)
            expected = [candidate_id] if operation == "or" else []
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[
                0
            ] == expected

    asyncio.run(run())


def test_disabling_rule_removes_held_candidate(monkeypatch):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                rule_id, candidate_id, _, _ = await _seed(db, "movie_version")
            async with sessions() as db:
                PlaybackHistoryResolver({}).activate()
                await _process(
                    db, "movie_version", [await db.get(ReclaimRule, rule_id)]
                )
            async with sessions() as db:
                await _assert_original(db, candidate_id)
                rule = await db.get(ReclaimRule, rule_id)
                rule.enabled = False
                await db.commit()
            _stub_scan_providers(monkeypatch)
            async with sessions() as db:
                await cleanup._scan_with_db_impl(db)
            async with sessions() as db:
                assert await db.get(ReclaimCandidate, candidate_id) is None

    asyncio.run(run())


def _stub_scan_providers(monkeypatch):
    for name in [
        "_refresh_arr_tags_for_rules",
        "_refresh_arr_monitoring_for_rules",
        "_activate_arr_id_rule_data_for_rules",
        "_activate_favorites_rule_data_for_rules",
        "_activate_rank_rule_data_for_rules",
        "_activate_collection_sibling_rule_data_for_rules",
        "_activate_watch_user_aliases_for_rules",
        "_activate_watch_completion_for_rules",
        "_sync_leaving_soon_collections",
        "enqueue_event_deliveries",
        "notify_admins",
    ]:
        monkeypatch.setattr(cleanup, name, AsyncMock())
    monkeypatch.setattr(
        cleanup,
        "_ensure_favorites_snapshot_if_enabled",
        AsyncMock(return_value=(True, None)),
    )
    monkeypatch.setattr(cleanup, "_load_arr_disk_space", AsyncMock(return_value=[]))
    monkeypatch.setattr(cleanup, "_load_path_mappings", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        cleanup,
        "_activate_sonarr_rule_data_for_rules",
        AsyncMock(return_value=cleanup._SonarrRuleDataResult(set(), set())),
    )
    playback = AsyncMock(return_value=cleanup._PlaybackRuleDataResult(snapshot=None))
    seerr = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(cleanup, "_activate_playback_history_for_rules", playback)
    monkeypatch.setattr(cleanup, "_activate_seerr_request_resolver_for_rules", seerr)
    return playback, seerr


def test_scan_notifies_for_new_targets_and_skips_already_flagged_movies(monkeypatch):
    async def run():
        async with _database(monkeypatch) as sessions:
            _stub_scan_providers(monkeypatch)
            send = AsyncMock()
            monkeypatch.setattr(cleanup, "notify_all_users", send)
            monkeypatch.setattr(cleanup, "warn_requesters_before_deletion", AsyncMock())
            monkeypatch.setattr(cleanup, "reconcile_candidate_arr_tags", AsyncMock())
            monkeypatch.setattr("backend.core.task_tracking.async_db", sessions)
            monkeypatch.setattr("backend.services.notifications.async_db", sessions)

            async with sessions() as db:
                _, candidate_id, _, original = await _seed(
                    db, "movie_version", "media.size"
                )
                candidate = await db.get(ReclaimCandidate, candidate_id)
                candidate.created_at = datetime.now(UTC).replace(
                    tzinfo=None
                ) + timedelta(seconds=10)
                movie = Movie(title="New Movie", tmdb_id=103, size=2000)
                db.add(movie)
                await db.flush()
                db.add(
                    MovieVersion(
                        movie_id=movie.id,
                        service=Service.PLEX,
                        service_item_id="new-item",
                        service_media_id="new-media",
                        library_id="movies",
                        library_name="Movies",
                        path="/media/new-movie.mkv",
                        size=2000,
                    )
                )
                db.add(
                    MovieVersion(
                        movie_id=original.movie_id,
                        service=Service.PLEX,
                        service_item_id="other-item",
                        service_media_id="other-media",
                        library_id="movies",
                        library_name="Movies",
                        path="/media/movie-other-version.mkv",
                        size=1500,
                    )
                )
                rule = (await db.scalars(select(ReclaimRule))).one()
                definition = deepcopy(rule.definition)
                definition["root"]["children"][0]["value"] = 3000
                rule.definition = definition
                await db.commit()

            await cleanup.scan_cleanup_candidates()
            send.assert_awaited_once()
            context = send.await_args.kwargs["context"]
            assert context["created_count"] == 1
            assert context["total_reclaimable_bytes"] == 2000
            assert [
                candidate["media_title"] for candidate in context["candidates"]
            ] == ["New Movie"]

            async with sessions() as db:
                versions = (
                    await db.scalars(
                        select(ReclaimCandidate)
                        .where(ReclaimCandidate.movie_id == original.movie_id)
                        .order_by(ReclaimCandidate.id)
                    )
                ).all()
                assert len(versions) == 2
                assert versions[0].id == candidate_id
                assert versions[0].auto_delete_timer_started_at == (
                    FLAGGED_AT + timedelta(days=1)
                )

            await cleanup.scan_cleanup_candidates()
            send.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("surviving_copy", [False, True])
def test_scan_skips_removed_season_copy_until_files_return(
    monkeypatch, tmp_path, surviving_copy
):
    async def run():
        async with _database(monkeypatch) as sessions:
            _stub_scan_providers(monkeypatch)
            notify = AsyncMock()
            monkeypatch.setattr(cleanup, "notify_all_users", notify)
            monkeypatch.setattr(cleanup, "warn_requesters_before_deletion", AsyncMock())
            monkeypatch.setattr(cleanup, "reconcile_candidate_arr_tags", AsyncMock())
            monkeypatch.setattr("backend.core.task_tracking.async_db", sessions)
            monkeypatch.setattr("backend.services.notifications.async_db", sessions)

            removed_root = tmp_path / "removed-copy" / "Show"
            removed_root.mkdir(parents=True)
            removed_folder = removed_root / "Season 01"
            if not surviving_copy:
                removed_folder.mkdir()
            async with sessions() as db:
                rule_id, candidate_id, season_id, record = await _seed(
                    db, "season", "media.size"
                )
                rule = await db.get(ReclaimRule, rule_id)
                definition = deepcopy(rule.definition)
                definition["root"]["children"][0]["value"] = 2000
                rule.definition = definition
                target = ServiceConfig(
                    service_type=Service.SONARR, base_url="http://target", api_key="x"
                )
                db.add(target)
                await db.flush()
                db.add(
                    SeriesArrRef(
                        record.series_id,
                        target.id,
                        11,
                        arr_series_path=str(removed_root),
                    )
                )
                season = await db.get(Season, season_id)
                listed_folder = removed_folder
                other = None
                if surviving_copy:
                    listed_folder = tmp_path / "surviving-copy" / "Show" / "Season 01"
                    listed_folder.mkdir(parents=True)
                    (listed_folder / "episode.mkv").write_bytes(b"video")
                    other = ServiceConfig(
                        service_type=Service.SONARR,
                        base_url="http://sibling",
                        api_key="x",
                        name="Sibling",
                    )
                    db.add(other)
                    await db.flush()
                    db.add(
                        SeriesArrRef(
                            record.series_id,
                            other.id,
                            22,
                            arr_series_path=str(listed_folder.parent),
                        )
                    )
                    rule.action = {
                        **rule.action,
                        "sonarr_service_config_ids": [target.id],
                    }
                season.path = str(listed_folder)
                season.episode_paths = [str(listed_folder / "episode.mkv")]
                db.add(
                    ReclaimHistory(
                        approved_by="auto",
                        media_type=MediaType.SERIES,
                        tmdb_id=102,
                        name="Show S01",
                        action="unmonitored",
                    )
                )
                await db.commit()

            target_sonarr = AsyncMock()
            target_sonarr.get_episodes.return_value = (
                []
                if surviving_copy
                else [{"seasonNumber": 1, "hasFile": False, "episodeFileId": 0}]
            )
            clients = {target.id: target_sonarr}
            if other is not None:
                other_sonarr = AsyncMock()
                other_sonarr.get_episodes.return_value = [
                    {"seasonNumber": 1, "hasFile": True, "episodeFileId": 200}
                ]
                clients[other.id] = other_sonarr
            monkeypatch.setattr(cleanup.service_manager, "get_sonarr", clients.get)

            target_sonarr.get_episodes.side_effect = ConnectionError()
            await cleanup.scan_cleanup_candidates()
            notify.assert_not_awaited()
            async with sessions() as db:
                await _assert_original(db, candidate_id)
            target_sonarr.get_episodes.side_effect = None
            target_sonarr.get_episodes.reset_mock()

            for _ in range(2):
                await cleanup.scan_cleanup_candidates()
                notify.assert_not_awaited()
                async with sessions() as db:
                    assert (await db.scalars(select(ReclaimCandidate))).all() == []
                    assert await db.get(Season, season_id) is not None
            assert target_sonarr.get_episodes.await_count == 2
            if other is not None:
                clients[other.id].get_episodes.assert_not_awaited()

            # A restored target must become a candidate even before Sonarr imports it.
            removed_folder.mkdir(exist_ok=True)
            (removed_folder / "episode.mkv").write_bytes(b"video")
            await cleanup.scan_cleanup_candidates()
            notify.assert_awaited_once()
            assert notify.await_args.kwargs["context"]["created_count"] == 1
            async with sessions() as db:
                candidate = (await db.scalars(select(ReclaimCandidate))).one()
                assert candidate.season_id == season_id
                assert candidate.created_at > FLAGGED_AT

    asyncio.run(run())


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("provider", ["playback", "seerr"])
@pytest.mark.parametrize("other_rule", [False, True])
def test_skipped_rule_preserves_candidate_across_scans_and_recovery(
    monkeypatch, scope, provider, other_rule
):
    async def run():
        async with _database(monkeypatch) as sessions:
            async with sessions() as db:
                field = (
                    "playback.play_count"
                    if provider == "playback"
                    else "seerr.requested"
                )
                _, candidate_id, _, record = await _seed(db, scope, field)
                if other_rule:
                    db.add(_rule(scope, "media.size"))
                    await db.commit()
            playback, seerr = _stub_scan_providers(monkeypatch)
            collector_name = {
                "movie_version": "_collect_movie_version_candidate_records",
                "series": "_collect_series_candidate_records",
                "season": "_collect_season_candidate_records",
                "episode": "_collect_episode_candidate_records",
            }[scope]
            collector = AsyncMock(return_value=[])
            monkeypatch.setattr(cleanup, collector_name, collector)
            if provider == "playback":
                playback.return_value = cleanup._PlaybackRuleDataResult(
                    snapshot=None, error="Provider offline", blocking=True
                )
            else:
                seerr.return_value = (False, "Provider offline")
            for _ in range(2):
                async with sessions() as db:
                    await cleanup._scan_with_db_impl(db)
                async with sessions() as db:
                    await _assert_original(db, candidate_id)
                assert (await cleanup._select_auto_delete_eligible_candidate_ids())[
                    0
                ] == []

            playback.return_value = cleanup._PlaybackRuleDataResult(snapshot=None)
            seerr.return_value = (True, None)
            collector.return_value = [record]
            async with sessions() as db:
                await cleanup._scan_with_db_impl(db)
            async with sessions() as db:
                await _assert_original(db, candidate_id)
            assert (await cleanup._select_auto_delete_eligible_candidate_ids())[0] == [
                candidate_id
            ]

    asyncio.run(run())
