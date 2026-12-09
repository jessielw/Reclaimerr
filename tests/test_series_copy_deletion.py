"""The scheduled worker must stay inside the Sonarr copies a schedule names."""

import asyncio
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_scheduled_deletions import database, due_job, seed

from backend.database.models import (
    Episode,
    GeneralSettings,
    ReclaimHistory,
    ScheduledDeletion,
    Season,
    Series,
    SeriesArrRef,
    ServiceConfig,
)
from backend.enums import MediaType, Service
from backend.jobs import candidate_file_ops
from backend.models.jobs import CandidateFileOpJobPayload
from backend.models.live_playback import PlaybackDeferral, PlaybackDeferred
from backend.models.scheduled_deletions import (
    RescheduleDeletionRequest,
    ScheduleMediaRequest,
)
from backend.services import schedule_workflow, scheduled_deletion_notices
from backend.services.deletion_actor import DeletionActor
from backend.services.episode_ordering import EpisodeOrderingSnapshot
from backend.services.playback_guard import PlaybackGuard
from backend.tasks import cleanup

SCOPES = ["series", "season", "episode"]


def _can_symlink() -> bool:
    """Windows refuses symlinks without admin rights or Developer Mode."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            (Path(folder) / "link").symlink_to(folder, target_is_directory=True)
        except OSError:
            return False
    return True


requires_symlinks = pytest.mark.skipif(
    not _can_symlink(), reason="creating symlinks is not permitted here"
)


class MockSonarr:
    """One instance holding a single-episode copy of the show in its own folder."""

    def __init__(self, root, series_id: int, size: int) -> None:
        self.folder = root / "Show"
        self.file = self.folder / "Season 01" / "e1.mkv"
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"x")
        self.series_id = series_id
        self.size = size
        self.tmdb_id = 777
        self.has_file = True
        self.file_id = series_id * 100
        self.fail_delete = False
        self.entry_exists = True
        # what Sonarr reports; differs from the local folder when mapped
        self.reported = str(self.folder)
        self.changes: list[tuple] = []
        self.reads: list[int] = []

    async def get_series(self, series_id):
        assert series_id == self.series_id
        self.reads.append(series_id)
        if not self.entry_exists:
            raise ValueError("404 series not found")
        count = int(self.has_file)
        return SimpleNamespace(
            tvdb_id=None,
            tmdb_id=self.tmdb_id,
            path=self.reported,
            seasons=[SimpleNamespace(statistics={"episodeFileCount": count})],
        )

    async def get_episodes(self, series_id, season_number=None):
        assert series_id == self.series_id
        return [
            {
                "id": series_id * 10,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "episodeFileId": self.file_id if self.has_file else 0,
                "hasFile": self.has_file,
            }
        ]

    async def get_episode_files(self, series_id):
        try:
            path = f"{self.reported}/{self.file.relative_to(self.folder).as_posix()}"
        except ValueError:
            path = str(self.file)
        if not self.has_file:
            return []
        return [{"id": self.file_id, "size": self.size, "path": path}]

    def _remove(self, *change):
        if self.fail_delete:
            raise ValueError("Sonarr refused the delete")
        self.changes.append(change)
        self.file.unlink(missing_ok=True)
        self.has_file = False

    async def unmonitor_series(self, series_ids):
        self.changes.append(("unmonitor_series", *series_ids))

    async def update_season_monitoring(self, series_id, season_number, monitored):
        self.changes.append(("unmonitor_season", series_id, season_number))

    async def unmonitor_episode(self, episode_id):
        self.changes.append(("unmonitor_episode", episode_id))

    async def delete_series(
        self, series_id, delete_files=True, add_import_exclusion=False
    ):
        if delete_files:
            self._remove("delete_series", series_id)
            shutil.rmtree(self.folder)
        else:
            self.changes.append(("delete_series_keep_files", series_id))
        self.entry_exists = False

    async def delete_episode_files(self, file_ids):
        # Sonarr deletes exactly the files it is given
        assert list(file_ids) == [self.file_id]
        self._remove("delete_episode_files", *file_ids)

    async def refresh_series(self, series_ids):
        pass


async def run_schedule(
    monkeypatch,
    tmp_path,
    *,
    scope,
    select_copies=("uhd",),
    behavior="unmonitor",
    prepare=lambda hd, uhd, clients: None,
    mappings=lambda hd, uhd, ids: [],
    stored_paths=lambda hd, uhd: {"hd": hd.reported, "uhd": uhd.reported},
    retry=None,
    between=None,
):
    """Schedule the named copies, run the worker, and report what is left."""
    hd = MockSonarr(tmp_path / "hd", 1, size=100)
    uhd = MockSonarr(tmp_path / "uhd", 2, size=400)
    media = SimpleNamespace(delete_item=AsyncMock(), scan_item_path=AsyncMock())

    async with database(monkeypatch) as factory, factory() as db:
        user, *_ = await seed(db)
        series = Series(title="Show", tmdb_id=777, size=100)
        configs = {
            name: ServiceConfig(
                service_type=Service.SONARR,
                name=name,
                base_url=f"http://{name}",
                api_key="k",
                enabled=True,
            )
            for name in ("hd", "uhd")
        }
        db.add_all([series, *configs.values()])
        await db.flush()
        ids = {name: config.id for name, config in configs.items()}
        db.add(
            GeneralSettings(
                default_arr_delete_behavior=behavior,
                path_mappings=mappings(hd, uhd, ids),
            )
        )
        paths = stored_paths(hd, uhd)
        # the shared rows describe the HD copy, as the media server sync left them
        season = Season(
            series_id=series.id,
            season_number=1,
            size=100,
            path=str(hd.file.parent),
        )
        db.add(season)
        await db.flush()
        episode = Episode(
            season_id=season.id, episode_number=1, size=100, path=str(hd.file)
        )
        db.add(episode)
        for name, mock in (("hd", hd), ("uhd", uhd)):
            db.add(
                SeriesArrRef(
                    series_id=series.id,
                    service_config_id=configs[name].id,
                    arr_series_id=mock.series_id,
                    arr_series_path=paths[name],
                )
            )
        await db.commit()

        clients = {configs["hd"].id: hd, configs["uhd"].id: uhd}
        manager = cleanup.service_manager
        monkeypatch.setattr(manager, "_sonarr", hd)  # the default client is HD
        monkeypatch.setattr(manager, "_sonarr_clients", clients)
        monkeypatch.setattr(manager, "_main_media_server", media)
        monkeypatch.setattr(manager, "_plex", media)
        monkeypatch.setattr(manager, "_jellyfin", None)
        monkeypatch.setattr(manager, "_emby", None)
        monkeypatch.setattr(manager, "_seerr", None)
        monkeypatch.setattr(
            candidate_file_ops.PlaybackGuard,
            "load",
            AsyncMock(return_value=PlaybackGuard(False, [], {})),
        )
        events = AsyncMock()
        monkeypatch.setattr(cleanup, "_dispatch_reclaim_event", events)
        monkeypatch.setattr(cleanup, "record_cleanup_file_removal", lambda *a, **k: 0)

        async def aired_order(self, client, series_id):
            # a deleted entry has no order to report
            return "aired" if client.entry_exists else None

        monkeypatch.setattr(EpisodeOrderingSnapshot, "sonarr_order", aired_order)
        monkeypatch.setattr(
            EpisodeOrderingSnapshot, "primary_order", AsyncMock(return_value="aired")
        )
        monkeypatch.setattr(
            cleanup, "_prune_leaving_soon_before_candidate_actions", AsyncMock()
        )
        monkeypatch.setattr(
            cleanup, "_reconcile_leaving_soon_after_candidate_actions", AsyncMock()
        )
        monkeypatch.setattr(
            scheduled_deletion_notices, "notify_schedule_creator", AsyncMock()
        )
        monkeypatch.setattr(
            schedule_workflow, "request_leaving_soon_sync", lambda: None
        )

        saved = await schedule_workflow.create_media_schedule(
            db,
            DeletionActor.from_user(user),
            ScheduleMediaRequest(
                media_type=MediaType.SERIES,
                media_id=series.id,
                season_id=None if scope == "series" else season.id,
                episode_id=episode.id if scope == "episode" else None,
                arr_config_ids=[configs[name].id for name in select_copies],
                scheduled_at=datetime.now(UTC) + timedelta(days=2),
            ),
        )
        await db.commit()
        job = await due_job(db, saved.id)
        prepare(hd, uhd, {name: (clients, configs[name].id) for name in configs})
        result = await candidate_file_ops.run_candidate_file_op_job(
            job.id, CandidateFileOpJobPayload.model_validate(job.payload)
        )
        first_state = (
            await db.get(ScheduledDeletion, saved.id, populate_existing=True)
        ).state
        if retry:
            retry(hd, uhd)
            if between:
                await between(db, season.id, episode.id)
                await db.commit()
            await schedule_workflow.reschedule_schedule(
                db,
                saved.id,
                RescheduleDeletionRequest(
                    scheduled_at=datetime.now(UTC) + timedelta(days=2)
                ),
                user,
            )
            job = await due_job(db, saved.id)
            result = await candidate_file_ops.run_candidate_file_op_job(
                job.id, CandidateFileOpJobPayload.model_validate(job.payload)
            )

        async with factory() as fresh:
            schedule = await fresh.get(ScheduledDeletion, saved.id)
            series_row = await fresh.get(Series, series.id)
            return SimpleNamespace(
                hd=hd,
                uhd=uhd,
                media=media,
                result=result,
                first_state=first_state,
                events=[call.kwargs for call in events.await_args_list],
                state=schedule.state,
                error=schedule.last_error or "",
                series_removed=series_row.removed_at is not None,
                seasons=len((await fresh.scalars(select(Season))).all()),
                episodes=len((await fresh.scalars(select(Episode))).all()),
                history=(await fresh.scalars(select(ReclaimHistory))).all(),
            )


def assert_library_kept(run):
    assert (run.series_removed, run.seasons, run.episodes) == (False, 1, 1)


def assert_untouched(run, *mocks):
    for mock in mocks:
        assert mock.changes == []
        assert mock.file.exists()
    run.media.delete_item.assert_not_awaited()


@pytest.mark.parametrize("behavior", ["unmonitor", "remove_if_empty"])
@pytest.mark.parametrize("scope", SCOPES)
def test_only_the_selected_copy_is_removed_and_the_library_keeps_the_other(
    monkeypatch, tmp_path, scope, behavior
):
    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, behavior=behavior)
    )

    assert (run.state, run.result["failed"]) == ("completed", 0), run.error
    assert not run.uhd.file.exists()
    assert run.uhd.changes
    assert_untouched(run, run.hd)
    assert_library_kept(run)
    assert [row.size for row in run.history] == [400]


@pytest.mark.parametrize("scope", SCOPES)
def test_unavailable_selected_client_fails_without_using_another(
    monkeypatch, tmp_path, scope
):
    def drop_uhd(hd, uhd, refs):
        clients, config_id = refs["uhd"]
        del clients[config_id]

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=drop_uhd)
    )

    assert (run.state, run.result["failed"]) == ("failed", 1)
    # seasons and episodes are stopped earlier, by the episode ordering check
    assert (
        "is not available" if scope == "series" else "ordering could not be verified"
    ) in run.error
    assert run.hd.reads == []
    assert_untouched(run, run.hd, run.uhd)
    assert_library_kept(run)
    assert run.history == []


def test_an_entry_that_is_a_different_series_is_not_touched(monkeypatch, tmp_path):
    def reuse_id(hd, uhd, refs):
        uhd.tmdb_id = 1

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=reuse_id)
    )

    assert run.state == "failed"
    assert "no longer matches" in run.error
    assert_untouched(run, run.hd, run.uhd)


@pytest.mark.parametrize("scope", SCOPES)
def test_every_selected_copy_is_removed_and_then_the_library_records(
    monkeypatch, tmp_path, scope
):
    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            behavior="remove_if_empty",
        )
    )

    assert run.state == "completed", run.error
    assert not run.hd.file.exists() and not run.uhd.file.exists()
    assert sorted(row.size for row in run.history) == [100, 400]
    if scope == "series":
        assert run.series_removed
    else:
        assert (run.series_removed, run.seasons, run.episodes) == (True, 0, 0)
    run.media.delete_item.assert_not_awaited()


@pytest.mark.parametrize("scope", SCOPES)
def test_one_failing_copy_fails_the_job_and_keeps_the_library(
    monkeypatch, tmp_path, scope
):
    def break_uhd(hd, uhd, refs):
        uhd.fail_delete = True

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            behavior="remove_if_empty",
            prepare=break_uhd,
        )
    )

    assert (run.state, run.result["failed"]) == ("failed", 1)
    assert "Sonarr refused the delete" in run.error
    assert not run.hd.file.exists()
    assert run.uhd.file.exists()
    assert_library_kept(run)
    assert [row.size for row in run.history] == [100]
    run.media.delete_item.assert_not_awaited()


def test_a_folder_shared_with_an_unselected_copy_is_refused(monkeypatch, tmp_path):
    original = MockSonarr.__init__

    def same_folder(self, root, series_id, size):
        original(self, root, series_id, size)
        self.folder = tmp_path / "hd" / "Show"
        self.reported = str(self.folder)

    monkeypatch.setattr(MockSonarr, "__init__", same_folder)
    run = asyncio.run(run_schedule(monkeypatch, tmp_path, scope="series"))

    assert run.state == "failed"
    assert "shares its folder" in run.error
    assert_untouched(run, run.hd, run.uhd)


def same_path_in_both(monkeypatch, tmp_path):
    """Both containers report the HD path; Reclaimerr mounts UHD elsewhere."""
    original = MockSonarr.__init__

    def init(self, root, series_id, size):
        original(self, root, series_id, size)
        self.reported = str(tmp_path / "hd" / "Show")

    monkeypatch.setattr(MockSonarr, "__init__", init)

    def mappings(hd, uhd, ids):
        return [
            {
                "service_type": "sonarr",
                "service_config_id": ids["uhd"],
                "source_prefix": str(tmp_path / "hd"),
                "local_prefix": str(tmp_path / "uhd"),
            }
        ]

    return mappings


@pytest.mark.parametrize("scope", ["series", "season"])
def test_a_path_mapping_decides_which_folder_is_removed(monkeypatch, tmp_path, scope):
    mappings = same_path_in_both(monkeypatch, tmp_path)
    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, mappings=mappings)
    )

    assert run.state == "completed", run.error
    assert run.hd.file.exists()
    assert not run.uhd.file.exists()


@pytest.mark.parametrize("scope", ["series", "season"])
def test_a_missing_mapped_folder_never_falls_back_to_the_raw_path(
    monkeypatch, tmp_path, scope
):
    mappings = same_path_in_both(monkeypatch, tmp_path)

    def move_away(hd, uhd, refs):
        uhd.folder.rename(tmp_path / "uhd" / "elsewhere")

    run = asyncio.run(
        run_schedule(
            monkeypatch, tmp_path, scope=scope, mappings=mappings, prepare=move_away
        )
    )

    assert run.hd.file.exists()
    assert run.state == "failed"
    assert ("was not found" if scope == "series" else "cannot verify") in run.error
    assert run.uhd.changes == []


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("remote_copy", ["hd", "uhd"])
def test_a_copy_with_unverifiable_storage_blocks_deletion(
    monkeypatch, tmp_path, scope, remote_copy
):
    original = MockSonarr.__init__

    def remote_path(self, root, series_id, size):
        original(self, root, series_id, size)
        if root.name == remote_copy:
            self.reported = str(tmp_path / "unmounted" / remote_copy / "Show")

    monkeypatch.setattr(MockSonarr, "__init__", remote_path)
    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, behavior="remove_if_empty")
    )

    assert run.state == "failed"
    assert "cannot verify" in run.error
    assert "path mapping" in run.error
    assert_untouched(run, run.hd, run.uhd)


@requires_symlinks
def test_a_linked_folder_reaching_an_unselected_copy_is_refused(monkeypatch, tmp_path):
    def link(hd, uhd, refs):
        root = uhd.folder
        shutil.rmtree(root)
        root.symlink_to(hd.folder, target_is_directory=True)

    run = asyncio.run(run_schedule(monkeypatch, tmp_path, scope="series", prepare=link))

    assert "shares its folder" in run.error
    assert_untouched(run, run.hd)


@requires_symlinks
@pytest.mark.parametrize("scope", ["season", "episode"])
def test_a_linked_season_folder_reaching_an_unselected_copy_is_refused(
    monkeypatch, tmp_path, scope
):
    def link_season(hd, uhd, refs):
        # the series folders are separate; UHD's season folder is a link into
        # HD's, and Sonarr lists UHD's file through it
        season = uhd.file.parent
        shutil.rmtree(season)
        season.symlink_to(hd.file.parent, target_is_directory=True)

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=link_season)
    )

    assert run.state == "failed"
    assert "shares its folder" in run.error
    assert "Season 01/e1.mkv" in run.error
    assert run.uhd.changes == []
    assert_untouched(run, run.hd)
    assert_library_kept(run)


@requires_symlinks
@pytest.mark.parametrize("scope", SCOPES)
def test_an_unselected_season_folder_linking_into_the_selected_copy_is_refused(
    monkeypatch, tmp_path, scope
):
    def link_hd_season(hd, uhd, refs):
        # HD is not selected; its season folder is a link into UHD's tree, so
        # HD's episode is physically UHD's file
        season = hd.file.parent
        shutil.rmtree(season)
        season.symlink_to(uhd.file.parent, target_is_directory=True)
        assert hd.file.exists()

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=link_hd_season)
    )

    assert run.state == "failed"
    assert "shares its folder" in run.error
    assert f"'{run.hd.reported}/Season 01/e1.mkv'" in run.error
    assert_untouched(run, run.hd, run.uhd)
    assert_library_kept(run)
    assert run.history == []


@requires_symlinks
@pytest.mark.parametrize("scope", ["season", "episode"])
def test_an_unselected_file_linked_to_the_selected_one_is_refused(
    monkeypatch, tmp_path, scope
):
    def link_hd_file(hd, uhd, refs):
        hd.file.unlink()
        hd.file.symlink_to(uhd.file)

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=link_hd_file)
    )

    assert run.state == "failed"
    assert "shares its folder" in run.error
    assert_untouched(run, run.hd, run.uhd)


@requires_symlinks
def test_an_unlisted_link_in_the_unselected_folder_stops_a_series(
    monkeypatch, tmp_path
):
    def link_extras(hd, uhd, refs):
        # Sonarr lists no file through it, but removing UHD empties it
        (hd.folder / "Extras").symlink_to(uhd.folder, target_is_directory=True)

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=link_extras)
    )

    assert run.state == "failed"
    assert "is a link between the two copies" in run.error
    assert "Extras" in run.error
    assert_untouched(run, run.hd, run.uhd)


@requires_symlinks
def test_a_link_in_the_selected_folder_into_the_unselected_one_stops_a_series(
    monkeypatch, tmp_path
):
    def link_extras(hd, uhd, refs):
        (uhd.folder / "Extras").symlink_to(hd.folder, target_is_directory=True)

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=link_extras)
    )

    assert run.state == "failed"
    assert "is a link between the two copies" in run.error
    assert_untouched(run, run.hd, run.uhd)


@requires_symlinks
def test_links_elsewhere_do_not_stop_a_series(monkeypatch, tmp_path):
    def unrelated_links(hd, uhd, refs):
        shared = tmp_path / "shared"
        shared.mkdir()
        (hd.folder / "Extras").symlink_to(shared, target_is_directory=True)
        (uhd.folder / "Extras").symlink_to(shared, target_is_directory=True)

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=unrelated_links)
    )

    assert run.state == "completed", run.error
    assert run.hd.file.exists() and not run.uhd.file.exists()


def test_a_folder_too_large_to_scan_stops_a_series(monkeypatch, tmp_path):
    monkeypatch.setattr(cleanup, "LINK_SCAN_LIMIT", 1)
    run = asyncio.run(run_schedule(monkeypatch, tmp_path, scope="series"))

    assert run.state == "failed"
    assert "cannot be checked for links" in run.error
    assert_untouched(run, run.hd, run.uhd)


@pytest.mark.parametrize("scope", SCOPES)
def test_unselected_files_that_cannot_be_listed_stop_the_deletion(
    monkeypatch, tmp_path, scope
):
    def unlistable(hd, uhd, refs):
        async def down(series_id):
            raise ValueError("connection refused")

        hd.get_episode_files = down

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=unlistable)
    )

    assert run.state == "failed"
    assert "cannot list the files of Sonarr config" in run.error
    assert_untouched(run, run.hd, run.uhd)


def test_the_unselected_copys_live_path_is_checked_not_the_synced_one(
    monkeypatch, tmp_path
):
    def moved_onto_uhd(hd, uhd, refs):
        hd.reported = uhd.reported  # the synced path still says HD's own folder

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=moved_onto_uhd)
    )

    assert run.state == "failed"
    assert "shares its folder" in run.error
    assert run.uhd.file.exists() and not run.uhd.changes


def test_a_live_path_that_cannot_be_read_stops_the_deletion(monkeypatch, tmp_path):
    def unreadable(hd, uhd, refs):
        async def down(series_id):
            raise ValueError("connection refused")

        hd.get_series = down

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="series", prepare=unreadable)
    )

    assert run.state == "failed"
    assert "cannot confirm where Sonarr config" in run.error
    assert run.uhd.file.exists() and not run.uhd.changes


def test_a_season_removes_only_the_files_sonarr_listed(monkeypatch, tmp_path):
    def mixed_layout(hd, uhd, refs):
        # the folder named for the season holds other files; this season's
        # file lives elsewhere
        elsewhere = uhd.folder / "Specials Pack"
        elsewhere.mkdir()
        moved = elsewhere / "e1.mkv"
        uhd.file.rename(moved)
        unrelated = uhd.folder / "Season 01" / "other-show.mkv"
        unrelated.write_bytes(b"y")
        uhd.file = moved

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope="season", prepare=mixed_layout)
    )

    assert run.state == "completed", run.error
    assert not run.uhd.file.exists()
    assert (run.uhd.folder / "Season 01" / "other-show.mkv").exists()
    assert run.uhd.changes[-1] == ("delete_episode_files", run.uhd.file_id)
    assert_untouched(run, run.hd)


@pytest.mark.parametrize("reachable", [True, False])
def test_an_unselected_copy_without_a_saved_path(monkeypatch, tmp_path, reachable):
    def drop_hd(hd, uhd, refs):
        if not reachable:
            clients, config_id = refs["hd"]
            del clients[config_id]

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope="series",
            stored_paths=lambda hd, uhd: {"hd": None, "uhd": uhd.reported},
            prepare=drop_hd,
        )
    )

    assert run.hd.file.exists()
    assert run.uhd.file.exists() is not reachable
    assert run.state == ("completed" if reachable else "failed"), run.error


def defer(*args, **kwargs):
    raise PlaybackDeferred(PlaybackDeferral("currently_playing", "now", (1,)))


@pytest.mark.parametrize("scope", ["season", "episode"])
def test_a_playback_deferral_keeps_the_record_of_what_was_removed(
    monkeypatch, tmp_path, scope
):
    def playing(hd, uhd, refs):
        async def deferred(*args, **kwargs):
            defer()

        uhd.delete_episode_files = deferred

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            behavior="remove_if_empty",
            prepare=playing,
        )
    )

    assert run.state == "blocked"
    assert run.uhd.file.exists()
    assert [row.size for row in run.history] == [100]
    assert [event["reclaimed_bytes"] for event in run.events] == [100]
    assert_library_kept(run)


@pytest.mark.parametrize("scope", SCOPES)
def test_rescheduling_after_a_partial_failure_finishes_the_rest(
    monkeypatch, tmp_path, scope
):
    def break_uhd(hd, uhd, refs):
        uhd.fail_delete = True

    def repair(hd, uhd):
        uhd.fail_delete = False

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            behavior="remove_if_empty",
            prepare=break_uhd,
            retry=repair,
        )
    )

    # HD's whole entry went in the first run and is not looked for again
    assert not run.hd.entry_exists
    assert (run.first_state, run.state) == ("failed", "completed"), run.error
    assert not run.uhd.file.exists()
    assert sorted(row.size for row in run.history) == [100, 400]


@pytest.mark.parametrize("scope", SCOPES)
def test_unmonitor_only_leaves_files_and_records(monkeypatch, tmp_path, scope):
    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, behavior="unmonitor_only")
    )

    assert run.state == "completed", run.error
    assert [change[0] for change in run.uhd.changes] == [f"unmonitor_{scope}"]
    assert run.uhd.file.exists()
    assert_untouched(run, run.hd)
    assert_library_kept(run)


@pytest.mark.parametrize("scope", SCOPES)
def test_records_go_when_the_unselected_copy_has_no_files(monkeypatch, tmp_path, scope):
    def empty_hd(hd, uhd, refs):
        hd.has_file = False

    run = asyncio.run(
        run_schedule(monkeypatch, tmp_path, scope=scope, prepare=empty_hd)
    )

    assert run.state == "completed", run.error
    assert run.series_removed


@pytest.mark.parametrize(
    "scope,suffix",
    [("series", ""), ("season", "/Season 01"), ("episode", "/Season 01/e1.mkv")],
)
def test_events_name_only_what_was_removed(monkeypatch, tmp_path, scope, suffix):
    run = asyncio.run(run_schedule(monkeypatch, tmp_path, scope=scope))

    assert [Path(event["path"]) for event in run.events] == [
        Path(run.uhd.reported + suffix)
    ]


def test_rescheduling_before_sonarr_rescans_a_removed_folder(monkeypatch, tmp_path):
    def break_uhd(hd, uhd, refs):
        async def refuse(series_ids):
            raise ValueError("UHD is down")

        uhd.unmonitor_series = refuse

    def repair(hd, uhd):
        del uhd.unmonitor_series
        assert hd.has_file and not hd.file.exists()  # Sonarr is still stale

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope="series",
            select_copies=("hd", "uhd"),
            prepare=break_uhd,
            retry=repair,
        )
    )

    assert (run.first_state, run.state) == ("failed", "completed"), run.error
    assert not run.uhd.file.exists()
    assert sorted(row.size for row in run.history) == [100, 400]


async def hd_files_synced_away(db, season_id, episode_id):
    """A library sync after HD's copy was removed: its files leave the inventory."""
    season = await db.get(Season, season_id)
    episode = await db.get(Episode, episode_id)
    season.path = episode.path = None
    season.size = episode.size = 0


@pytest.mark.parametrize("scope", SCOPES)
def test_a_retry_after_a_sync_only_touches_the_remaining_copy(
    monkeypatch, tmp_path, scope
):
    hd_changes_before_retry = []

    def break_uhd(hd, uhd, refs):
        uhd.fail_delete = True

    def repair(hd, uhd):
        uhd.fail_delete = False
        hd_changes_before_retry.append(list(hd.changes))

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            behavior="remove_if_empty",
            prepare=break_uhd,
            retry=repair,
            between=hd_files_synced_away,
        )
    )

    assert (run.first_state, run.state) == ("failed", "completed"), run.error
    assert not run.uhd.file.exists()
    assert hd_changes_before_retry[0]
    assert run.hd.changes == hd_changes_before_retry[0]  # the retry left HD alone


def test_a_retry_still_rejects_changes_to_the_outstanding_copy(monkeypatch, tmp_path):
    async def sync_adds_a_file(db, season_id, episode_id):
        await hd_files_synced_away(db, season_id, episode_id)
        season = await db.get(Season, season_id)
        season.path = str(tmp_path / "uhd" / "Show" / "Season 01")
        episode = await db.get(Episode, episode_id)
        episode.path = str(tmp_path / "uhd" / "Show" / "Season 01" / "new.mkv")
        episode.size = 5

    def break_uhd(hd, uhd, refs):
        uhd.fail_delete = True

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            run_schedule(
                monkeypatch,
                tmp_path,
                scope="episode",
                select_copies=("hd", "uhd"),
                behavior="remove_if_empty",
                prepare=break_uhd,
                retry=lambda hd, uhd: None,
                between=sync_adds_a_file,
            )
        )

    assert caught.value.status_code == 409


UNMONITOR_CALLS = ("unmonitor_series", "update_season_monitoring", "unmonitor_episode")


def refuse_uhd(hd, uhd, refs):
    """UHD is down in the first run: nothing is done to it, HD is finished."""

    async def down(*args, **kwargs):
        raise ValueError("UHD is down")

    for name in UNMONITOR_CALLS:
        setattr(uhd, name, down)


def restore_uhd(uhd):
    for name in UNMONITOR_CALLS:
        delattr(uhd, name)


async def library_synced_to_empty(db, season_id, episode_id):
    """The sync drops HD's files, and UHD's copy was never in the library."""
    from backend.database.models import ReclaimCandidate
    from backend.services.scheduled_deletions import target_inventory

    await hd_files_synced_away(db, season_id, episode_id)
    await db.flush()
    season = await db.get(Season, season_id)
    whole_series = ReclaimCandidate(
        media_type=MediaType.SERIES,
        series_id=season.series_id,
        matched_rule_ids=[],
        matched_criteria={},
        reason="check",
    )
    assert (await target_inventory(db, whole_series))["files"] == {}


@pytest.mark.parametrize("scope", SCOPES)
def test_a_retry_after_a_sync_with_the_default_behavior(monkeypatch, tmp_path, scope):
    hd_changes_before_retry = []

    def repair(hd, uhd):
        restore_uhd(uhd)
        hd_changes_before_retry.append(list(hd.changes))

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            prepare=refuse_uhd,
            retry=repair,
            between=hd_files_synced_away,
        )
    )

    # the default behavior unmonitors and removes files; HD's entry stays
    assert run.hd.entry_exists
    assert (run.first_state, run.state) == ("failed", "completed"), run.error
    assert not run.hd.file.exists() and not run.uhd.file.exists()
    assert hd_changes_before_retry[0]
    assert run.hd.changes == hd_changes_before_retry[0]  # the retry left HD alone
    assert sorted(row.size for row in run.history) == [100, 400]


@pytest.mark.parametrize("behavior", ["unmonitor", "remove_if_empty"])
def test_a_whole_series_retry_leaves_unindexed_files_alone(
    monkeypatch, tmp_path, behavior
):
    def break_uhd(hd, uhd, refs):
        if behavior == "unmonitor":
            refuse_uhd(hd, uhd, refs)
        else:
            uhd.fail_delete = True

    def repair(hd, uhd):
        if behavior == "unmonitor":
            restore_uhd(uhd)
        else:
            uhd.fail_delete = False
        (uhd.folder / "unindexed.mkv").write_bytes(b"new")

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope="series",
            select_copies=("hd", "uhd"),
            behavior=behavior,
            prepare=break_uhd,
            retry=repair,
            between=hd_files_synced_away,
        )
    )

    assert (run.first_state, run.state) == ("failed", "completed"), run.error
    assert not run.uhd.file.exists()
    assert (run.uhd.folder / "unindexed.mkv").read_bytes() == b"new"
    assert ("delete_episode_files", run.uhd.file_id) in run.uhd.changes
    assert run.uhd.entry_exists == (behavior == "unmonitor")


@pytest.mark.parametrize("replaced", [True, False])
@pytest.mark.parametrize("scope", SCOPES)
def test_a_retry_deletes_only_what_the_first_run_saw_on_the_outstanding_copy(
    monkeypatch, tmp_path, scope, replaced
):
    def repair(hd, uhd):
        restore_uhd(uhd)
        if replaced:
            # Sonarr upgraded UHD's file; the library has not indexed it yet
            uhd.file.unlink()
            uhd.file = uhd.file.with_name("e1.REPACK.mkv")
            uhd.file.write_bytes(b"new")
            uhd.file_id, uhd.size = 999, 450

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope=scope,
            select_copies=("hd", "uhd"),
            prepare=refuse_uhd,
            retry=repair,
            between=library_synced_to_empty,
        )
    )

    assert run.first_state == "failed"
    assert not run.hd.file.exists()
    if replaced:
        assert run.state == "failed"
        assert "were not there when this deletion was first run" in run.error
        assert "e1.REPACK.mkv" in run.error
        assert run.uhd.file.exists()
        assert run.uhd.changes == []
        assert [row.size for row in run.history] == [100]
    else:
        assert run.state == "completed", run.error
        assert not run.uhd.file.exists()
        assert sorted(row.size for row in run.history) == [100, 400]


def test_a_retry_without_a_record_of_the_first_run_deletes_nothing(
    monkeypatch, tmp_path
):
    async def forget_the_record(db, season_id, episode_id):
        await hd_files_synced_away(db, season_id, episode_id)
        schedule = (await db.scalars(select(ScheduledDeletion))).one()
        assert set(schedule.target["arr_file_inventory"]) == {"1", "2"}
        schedule.target = {
            key: value
            for key, value in schedule.target.items()
            if key != "arr_file_inventory"
        }

    run = asyncio.run(
        run_schedule(
            monkeypatch,
            tmp_path,
            scope="season",
            select_copies=("hd", "uhd"),
            prepare=refuse_uhd,
            retry=lambda hd, uhd: restore_uhd(uhd),
            between=forget_the_record,
        )
    )

    assert run.state == "failed"
    assert "no record of the files it held" in run.error
    assert run.uhd.file.exists() and run.uhd.changes == []


def test_delete_episode_files_sends_exactly_the_given_ids():
    from types import MethodType

    from backend.services.sonarr import SonarrClient

    client = SimpleNamespace(_make_request=AsyncMock(return_value=(200, None)))
    delete = MethodType(SonarrClient.delete_episode_files, client)

    asyncio.run(delete([]))
    client._make_request.assert_not_awaited()

    asyncio.run(delete([7, 8, 7]))
    method, endpoint = client._make_request.await_args.args
    assert (method, endpoint) == ("DELETE", "episodefile/bulk")
    assert client._make_request.await_args.kwargs["json"] == {"episodeFileIds": [7, 8]}

    client._make_request.return_value = (500, None)
    with pytest.raises(ValueError):
        asyncio.run(delete([7]))


def inventory(files, directories=()):
    return {
        "files": dict(files),
        "directories": list(directories),
        "unidentified_files": 0,
    }


SAVED = inventory({"/hd/S1/e1.mkv": 100, "/uhd/S1/e1.mkv": 400}, directories=["/hd/S1"])


@pytest.mark.parametrize(
    "current,accepted",
    [
        # HD's copy synced away and the season now points at UHD's folder
        (inventory({"/uhd/S1/e1.mkv": 400}, ["/uhd/S1"]), True),
        (inventory({}, []), True),
        # the outstanding copy was replaced or something new appeared
        (inventory({"/uhd/S1/e1.mkv": 999}, ["/uhd/S1"]), False),
        (inventory({"/uhd/S1/e1.REPACK.mkv": 400}, ["/uhd/S1"]), False),
        (inventory({"/uhd/S1/e1.mkv": 400}, ["/elsewhere"]), False),
    ],
)
def test_a_partial_retry_accepts_only_a_shrunken_inventory(current, accepted):
    from backend.services.scheduled_deletions import inventory_matches_snapshot

    assert inventory_matches_snapshot(current, SAVED, True) is accepted
    assert inventory_matches_snapshot(current, SAVED, False) is (current == SAVED)
