import pytest
from sqlalchemy import select
from test_external_deletions_api import SCHEDULES, WHEN, api, token

from backend.core.rule_actions import MANUAL_ARR_CONFIG_IDS
from backend.database.models import (
    Episode,
    ReclaimCandidate,
    ScheduledDeletion,
    Season,
    Series,
    SeriesArrRef,
    ServiceConfig,
)
from backend.enums import Service
from backend.services.scheduled_deletions import resolve_target
from backend.tasks.cleanup import _candidate_arr_config_ids


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def seed_two_copies(db):
    """One series held by two Sonarr instances (HD and UHD)."""
    series = Series(title="Show", tmdb_id=777)
    hd = ServiceConfig(
        service_type=Service.SONARR, name="Sonarr", base_url="http://hd", api_key="k"
    )
    uhd = ServiceConfig(
        service_type=Service.SONARR,
        name="Sonarr 4K",
        base_url="http://uhd",
        api_key="k",
    )
    db.add_all([series, hd, uhd])
    await db.flush()
    season = Season(series_id=series.id, season_number=3)
    db.add(season)
    await db.flush()
    db.add_all(
        [
            Episode(
                season_id=season.id,
                episode_number=1,
                path="/tv/Show/Season 3/e1.mkv",
                size=10,
            ),
            SeriesArrRef(
                series_id=series.id,
                service_config_id=hd.id,
                arr_series_id=1,
                arr_series_path="/tv/Show",
            ),
            SeriesArrRef(
                series_id=series.id,
                service_config_id=uhd.id,
                arr_series_id=2,
                arr_series_path="/tv4k/Show",
            ),
        ]
    )
    await db.flush()
    return series, season, hd, uhd


@pytest.mark.anyio
async def test_series_lists_its_sonarr_copies_and_a_schedule_can_name_one(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        series, season, hd, uhd = await seed_two_copies(db)
        _, headers = await token(db, "media:read", "scheduled_deletions:manage")
        await db.commit()

        detail = await client.get(f"/api/v1/series/{series.id}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["copies"] == [
            {
                "arr_config_id": hd.id,
                "name": "Sonarr",
                "path": "/tv/Show",
                "arr_series_id": 1,
            },
            {
                "arr_config_id": uhd.id,
                "name": "Sonarr 4K",
                "path": "/tv4k/Show",
                "arr_series_id": 2,
            },
        ]
        listed = await client.get(f"/api/v1/series?tmdb_id=777", headers=headers)
        assert listed.json()["items"][0]["copies"] == detail.json()["copies"]

        body = {
            "media_type": "series",
            "media_id": series.id,
            "season_id": season.id,
            "scheduled_at": WHEN,
        }
        # An instance that does not hold the series is refused, as is one on a movie.
        unknown = await client.post(
            SCHEDULES, headers=headers, json={**body, "arr_config_ids": [9999]}
        )
        assert unknown.status_code == 422
        empty = await client.post(
            SCHEDULES, headers=headers, json={**body, "arr_config_ids": []}
        )
        assert empty.status_code == 422

        created = await client.post(
            SCHEDULES, headers=headers, json={**body, "arr_config_ids": [uhd.id]}
        )
        assert created.status_code == 201, created.text
        assert created.json()["target"]["arr_config_ids"] == [uhd.id]

        saved = await db.get(ScheduledDeletion, created.json()["id"])
        candidate = await resolve_target(db, saved.target)
        assert candidate.matched_criteria == {MANUAL_ARR_CONFIG_IDS: [uhd.id]}
        assert _candidate_arr_config_ids(candidate, {}, "sonarr") == {uhd.id}


@pytest.mark.anyio
async def test_a_schedule_without_a_copy_still_means_every_instance(monkeypatch):
    async with api(monkeypatch) as (client, factory), factory() as db:
        series, season, _, _ = await seed_two_copies(db)
        _, headers = await token(db, "scheduled_deletions:manage")
        await db.commit()

        created = await client.post(
            SCHEDULES,
            headers=headers,
            json={
                "media_type": "series",
                "media_id": series.id,
                "season_id": season.id,
                "scheduled_at": WHEN,
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["target"]["arr_config_ids"] is None
        saved = await db.get(ScheduledDeletion, created.json()["id"])
        candidate = await resolve_target(db, saved.target)
        assert candidate.matched_criteria == {}
        assert _candidate_arr_config_ids(candidate, {}, "sonarr") is None


def test_the_scheduled_job_keeps_the_copy_limit_when_it_tags_the_candidate():
    candidate = ReclaimCandidate(
        media_type=None,
        matched_rule_ids=[],
        matched_criteria={MANUAL_ARR_CONFIG_IDS: [5]},
        reason="x",
    )
    assert _candidate_arr_config_ids(candidate, {}, "sonarr") == {5}
    candidate.matched_criteria = {
        **candidate.matched_criteria,
        "scheduled_deletion_id": 1,
    }
    assert _candidate_arr_config_ids(candidate, {}, "sonarr") == {5}
    assert select  # imported for parity with the other schedule tests
