"""Background job that removes the files a user picked on the Duplicates page.

Deliberately separate from candidate file ops: a duplicate delete removes one
redundant file while the item keeps another, so it must never unmonitor, remove
the Arr entry or add an import exclusion. Per file the route is:

1. the Arr instance tracking that exact file (Radarr moviefile / Sonarr
   episodefile delete), which keeps the entry monitored with its other file.
   An Arr tracks one file per movie/episode, so this only runs when a kept file
   sits in the Arr's folder, where the follow-up rescan picks it up; otherwise
   the Arr would see the item as missing and download it again;
2. otherwise the main media server, when media server fallback is enabled.
   Silo verifies the catalog file and removes only the mapped local file.

Upgrade leftovers (Radarr download-folder copies of replaced files) ride the same
job but are removed straight from disk: no Arr or media server tracks them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from functools import partial, wraps
from pathlib import Path
from stat import S_ISREG
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select

from backend.core.diagnostic_trace import current_job_id, current_operation_id
from backend.core.logger import LOG
from backend.core.operation_diagnostics import (
    OperationRecorder,
    current_candidates,
    current_group,
    current_operation_recorder,
    observe_step,
    operation_step,
    record_outcome,
)
from backend.core.protection_scope import detach_movie_version_references
from backend.core.service_manager import service_manager
from backend.core.utils.filesystem import (
    mapped_path_variants,
    normalize_fpath,
    paths_equivalent,
    resolve_path,
    sibling_cleanup,
)
from backend.core.utils.request import summarize_error_message
from backend.core.workflow_locks import candidate_workflow_lock
from backend.database import async_db
from backend.database.models import (
    BackgroundJob,
    Episode,
    EpisodeVersion,
    GeneralSettings,
    Movie,
    MovieArrRef,
    MovieVersion,
    ReclaimCandidate,
    ReclaimHistory,
    Season,
    Series,
    SeriesArrRef,
    ServiceConfig,
    UpgradeLeftover,
)
from backend.enums import BackgroundJobPriority, BackgroundJobType, MediaType, Service
from backend.jobs.queue import enqueue_background_job, update_background_job_payload
from backend.models.jobs import (
    CandidateFileOpJobProgress,
    DuplicateDeleteJobItem,
    DuplicateDeleteJobPayload,
    DuplicateDeleteJobResult,
    LeftoverDeleteJobItem,
)
from backend.models.live_playback import PlaybackDeferred
from backend.services.duplicates import (
    DuplicateActionError,
    DuplicateFile,
    DuplicateGroup,
    plan_duplicate_delete,
)
from backend.services.notifications import batch_cleanup_removal_notifications
from backend.services.playback_guard import (
    PlaybackGuard,
    PlaybackOperation,
    PlaybackTarget,
    candidate_playback_target,
    current_playback_operation,
    playback_checkpoint,
    playback_step_completed,
)
from backend.services.radarr import RadarrClient
from backend.services.scheduled_deletions import blocking_file_paths
from backend.services.silo import SiloClient
from backend.services.sonarr import SonarrClient
from backend.services.support_history import persist_operation_details
from backend.services.upgrade_leftovers import (
    check_before_delete,
    load_leftovers,
    remove_release_folder,
)
from backend.tasks.cleanup import (
    _best_effort_radarr_rescan,
    _best_effort_sonarr_refresh,
    _build_reclaim_history_attributes,
    _dispatch_reclaim_event,
    _reconcile_media_server_after_delete,
)


async def queue_duplicate_delete_job(
    *,
    items: list[DuplicateDeleteJobItem],
    requested_by_user_id: int,
    requested_by_username: str,
    leftovers: list[LeftoverDeleteJobItem] | None = None,
) -> BackgroundJob:
    leftovers = leftovers or []
    payload = DuplicateDeleteJobPayload(
        items=items,
        leftovers=leftovers,
        requested_by_user_id=requested_by_user_id,
        requested_by_username=requested_by_username,
        item_labels=[i.display_label for i in [*items, *leftovers]],
        progress=CandidateFileOpJobProgress(total_items=len(items) + len(leftovers)),
    ).model_dump(mode="json")
    job = await enqueue_background_job(
        job_type=BackgroundJobType.DUPLICATE_DELETE,
        payload=payload,
        priority=BackgroundJobPriority.HIGH,
    )
    if job is None:
        raise RuntimeError("Failed to queue duplicate delete")
    return job


async def run_duplicate_delete_job(
    job_id: int, payload: DuplicateDeleteJobPayload
) -> dict[str, Any]:
    """Serialized with candidate scans and file ops, which touch the same rows."""
    token = current_job_id.set(job_id)
    try:
        async with batch_cleanup_removal_notifications(), candidate_workflow_lock:
            return await _run_unlocked(job_id, payload)
    finally:
        current_job_id.reset(token)


async def _run_unlocked(
    job_id: int, payload: DuplicateDeleteJobPayload
) -> dict[str, Any]:
    total = len(payload.items) + len(payload.leftovers)
    succeeded = 0
    failed = 0
    deferred = 0
    deferrals: list[str] = []
    async with async_db() as db:
        guard = await PlaybackGuard.load(db)
    freed = 0
    errors: list[str] = []

    async def _progress(label: str | None, completed: int) -> None:
        percent = 100 if total == 0 else int(completed / total * 100)
        progress = CandidateFileOpJobProgress(
            total_items=total,
            completed_items=completed,
            failed_items=failed,
            deferred_items=deferred,
            current_item_label=label,
            percent=min(100, max(0, percent)),
        )
        await update_background_job_payload(
            job_id, {"progress": progress.model_dump(mode="json")}
        )

    approved_by = payload.requested_by_username
    work: Sequence[tuple[str, Callable[[], Awaitable[int]]]] = [
        (
            item.display_label,
            partial(
                delete_duplicate_files,
                item,
                approved_by=approved_by,
                playback_guard=guard,
            ),
        )
        for item in payload.items
    ] + [
        (
            leftover.display_label,
            partial(
                delete_leftover, leftover, approved_by=approved_by, playback_guard=guard
            ),
        )
        for leftover in payload.leftovers
    ]
    for index, (label, run) in enumerate(work):
        await _progress(label, index)
        try:
            freed += await run()
            succeeded += 1
        except PlaybackDeferred as e:
            deferred += 1
            freed += e.freed_bytes
            deferrals.append(f"{label}: {e}")
        except DuplicateActionError as e:
            failed += 1
            errors.append(f"{label}: {e}")
        except Exception as e:
            LOG.exception(f"Duplicate delete failed for {label}")
            failed += 1
            reason = summarize_error_message(str(e), max_chars=300) or str(e)
            errors.append(f"{label}: {reason}")
    await _progress(None, total)

    return DuplicateDeleteJobResult(
        processed=total,
        succeeded=succeeded,
        failed=failed,
        freed_bytes=freed,
        deferred=deferred,
        deferrals=deferrals,
        errors=errors,
    ).model_dump(mode="json")


async def _delete_duplicate_files_impl(
    item: DuplicateDeleteJobItem, *, approved_by: str
) -> int:
    """Delete the picked files of one group. Returns bytes freed.

    The group is re-planned from the database first, so a sync or another
    delete since the page loaded cannot make this remove the last file.
    """
    async with async_db() as db:
        group, selected = await plan_duplicate_delete(
            db,
            media_type=item.media_type,
            item_id=item.item_id,
            version_ids=item.version_ids,
        )
        settings = (
            (await db.execute(select(GeneralSettings).limit(1))).scalars().first()
        )
    mappings: list[dict[str, Any]] = (
        list(settings.path_mappings or []) if settings else []
    )
    fallback_enabled = settings.media_server_fallback_enabled if settings else True

    kept = [f for f in group.files if f not in selected]
    await asyncio.to_thread(_require_kept_on_disk, group.files, kept, mappings)
    freed = 0
    for f in selected:
        keys = (
            tuple(f.version_ids)
            if group.media_type is MediaType.MOVIE
            else (item.item_id,)
        )
        current_candidates.set(keys)
        try:
            with operation_step("playback_guard", path=f.path, subject="file"):
                await playback_checkpoint()
            if group.media_type is MediaType.MOVIE:
                await _delete_movie_file(
                    group,
                    f,
                    kept,
                    approved_by=approved_by,
                    mappings=mappings,
                    fallback_enabled=fallback_enabled,
                )
            else:
                await _delete_episode_file(
                    group,
                    f,
                    kept,
                    approved_by=approved_by,
                    mappings=mappings,
                    fallback_enabled=fallback_enabled,
                )
        except PlaybackDeferred as exc:
            exc.freed_bytes = freed
            raise
        if group.media_type is MediaType.MOVIE:
            for key in keys:
                record_outcome(key, "succeeded", stage="completed", path=f.path)
        freed += f.size
    return freed


@observe_step("validation")
def _require_kept_on_disk(
    files: Sequence[DuplicateFile],
    kept: Sequence[DuplicateFile],
    mappings: list[dict[str, Any]],
) -> None:
    """Refuse when the disk shows files exist but none of them is kept.

    Skipped when no file in the group can be found at all, since Reclaimerr then
    cannot see that storage and has nothing to verify against.
    """

    def exists(f: DuplicateFile) -> bool:
        return (
            resolve_path(
                f.path, mappings, service_type=f.service.value, warn_missing=False
            )
            is not None
        )

    if any(exists(f) for f in kept):
        return
    if any(exists(f) for f in files):
        raise DuplicateActionError(
            "None of the files being kept exist on disk, so deleting would remove "
            "the only real copy. Refresh the page"
        )


def _arr_file_ids(
    entries: Sequence[dict[str, object]],
    f: DuplicateFile,
    mappings: list[dict[str, Any]],
    *,
    arr: Service,
    config_id: int,
) -> list[int]:
    ids: list[int] = []
    for entry in entries:
        entry_id = entry.get("id")
        entry_path = entry.get("path")
        if not isinstance(entry_id, int) or not isinstance(entry_path, str):
            continue
        if paths_equivalent(
            f.path,
            entry_path,
            mappings,
            left_service_type=f.service.value,
            right_service_type=arr.value,
            right_service_config_id=config_id,
        ):
            ids.append(entry_id)
    return ids


def _kept_in_arr_folder(
    kept: Sequence[DuplicateFile],
    folder: str | None,
    mappings: list[dict[str, Any]],
    *,
    arr: Service,
    config_id: int,
) -> bool:
    """Whether a kept file sits inside the Arr's movie/series folder."""
    folders = mapped_path_variants(
        folder, mappings, service_type=arr.value, service_config_id=config_id
    )
    return any(
        variant.startswith(f"{root}/")
        for f in kept
        for variant in mapped_path_variants(
            f.path, mappings, service_type=f.service.value
        )
        for root in folders
    )


@observe_step("validation")
def _require_kept_in_arr_folder(
    kept: Sequence[DuplicateFile],
    folder: str | None,
    mappings: list[dict[str, Any]],
    *,
    arr: Service,
    config_id: int,
) -> None:
    if not _kept_in_arr_folder(kept, folder, mappings, arr=arr, config_id=config_id):
        name = arr.value.capitalize()
        raise DuplicateActionError(
            f"{name} tracks this file and the kept copy is outside its folder, "
            f"so {name} would download it again. Keep this file instead, or "
            "delete it by hand"
        )


async def _cleanup_sidecars(
    f: DuplicateFile, kept: Sequence[DuplicateFile], mappings: list[dict[str, Any]]
) -> Path | None:
    """Remove subtitle/nfo leftovers after a media-server delete.

    sibling_cleanup removes every file sharing the deleted file's stem, so it is
    skipped when a kept copy shares that stem (Movie.mkv next to Movie.mp4).
    """
    local = resolve_path(f.path, mappings, service_type=f.service.value)
    if local is None:
        return None
    for other in kept:
        other_local = resolve_path(
            other.path, mappings, service_type=other.service.value, warn_missing=False
        )
        if (
            other_local is not None
            and other_local.parent == local.parent
            and other_local.stem == local.stem
        ):
            LOG.info(
                f"Skipping sidecar cleanup for '{f.path}': a kept file shares its name"
            )
            return local
    try:
        await playback_checkpoint(path=str(local), siblings=True)
        sibling_cleanup(local)
        playback_step_completed("Cleaned up matching files at " + str(local))
    except PlaybackDeferred:
        raise
    except Exception as e:
        LOG.warning(f"sibling_cleanup failed for '{f.path}': {e}")
    return local


async def _media_server_delete(
    f: DuplicateFile,
    pairs: set[tuple[str, str]],
    kept: Sequence[DuplicateFile],
    mappings: list[dict[str, Any]],
    *,
    fallback_enabled: bool,
    arr_name: str,
) -> tuple[Service, Path | None]:
    if not fallback_enabled:
        raise DuplicateActionError(
            f"{arr_name} doesn't track this file and media server fallback "
            "deletion is turned off in General Settings"
        )
    main = service_manager.main_media_server
    main_type = service_manager.main_media_server_type
    if main is None or main_type is None:
        raise DuplicateActionError("No main media server configured")
    if f.service != main_type:
        raise DuplicateActionError(
            f"File belongs to {f.service.value}, main media server is {main_type.value}"
        )
    if isinstance(main, SiloClient):
        return main_type, await _delete_local_silo_duplicate(
            main, f, pairs, kept, mappings
        )
    # Plex removes the one Media entry; Jellyfin/Emby remove the item, which the
    # manual-review check guarantees holds only this file.
    for item_id, media_id in sorted(pairs):
        await main.delete_movie_version(item_id, media_id)
    return main_type, await _cleanup_sidecars(f, kept, mappings)


async def _delete_local_silo_duplicate(
    client: SiloClient,
    file: DuplicateFile,
    pairs: set[tuple[str, str]],
    kept: Sequence[DuplicateFile],
    mappings: list[dict[str, Any]],
) -> Path:
    if not file.path or not pairs:
        raise DuplicateActionError(
            "The selected Silo catalog file is no longer identifiable"
        )
    expected = normalize_fpath(file.path)
    episode_ids = set()
    for item_id in sorted({item_id for item_id, _ in pairs}):
        rows = [
            row
            for row in await client.get_catalog(content_ids=item_id)
            if row.get("content_id") == item_id
        ]
        if any(row.get("type") == "episode" for row in rows):
            episode_ids.add(item_id)
        confirmed = {
            (item_id, version.get("file_id"))
            for row in rows
            if isinstance(versions := row.get("versions"), list)
            for version in versions
            if isinstance(version, dict)
            and isinstance(version.get("file_path"), str)
            and normalize_fpath(version["file_path"]) == expected
            and version.get("file_size") == file.size
        }
        if not {pair for pair in pairs if pair[0] == item_id} <= confirmed:
            raise DuplicateActionError(
                "The selected Silo catalog file changed. Refresh and try again."
            )
    if episode_ids:
        ranges = await client.get_file_ranges(episode_ids)
        for item_id, file_id in pairs:
            span = ranges.get(file_id)
            if item_id in episode_ids and (
                file_id not in ranges or (span is not None and span[0] != span[1])
            ):
                raise DuplicateActionError(
                    "Silo could not confirm the file belongs to just one episode"
                )

    async with async_db() as db:
        config_id = await db.scalar(
            select(ServiceConfig.id).where(
                ServiceConfig.service_type == Service.SILO,
                ServiceConfig.is_main.is_(True),
                ServiceConfig.enabled.is_(True),
            )
        )
    if (
        config_id is None
        or service_manager.get_media_server(Service.SILO, config_id) is not client
    ):
        raise DuplicateActionError(
            "The main Silo connection changed. Refresh and try again."
        )
    source = resolve_path(file.path, mappings, Service.SILO.value, config_id)
    if source is None:
        raise DuplicateActionError(
            "Silo duplicate cleanup requires access to the selected file on disk"
        )
    before = source.lstat()
    if not S_ISREG(before.st_mode) or before.st_size != file.size:
        raise DuplicateActionError(
            "The local file differs from the selected Silo version"
        )

    await playback_checkpoint(path=str(source))
    if source.lstat() != before:
        raise DuplicateActionError(
            "The selected file changed during the playback check"
        )
    for other in kept:
        local = resolve_path(
            other.path, mappings, other.service.value, config_id, warn_missing=False
        )
        if local is None:
            continue
        try:
            remaining = local.lstat()
        except FileNotFoundError:
            continue
        if (
            S_ISREG(remaining.st_mode)
            and remaining.st_size == other.size
            and (remaining.st_dev, remaining.st_ino) != (before.st_dev, before.st_ino)
        ):
            break
    else:
        raise DuplicateActionError(
            "Silo duplicate cleanup requires a distinct copy to keep on disk"
        )

    with operation_step("remove_source", path=source, subject="file"):
        source.unlink()
    playback_step_completed("Removed file " + str(source))
    return source


async def _delete_movie_file(
    group: DuplicateGroup,
    f: DuplicateFile,
    kept: Sequence[DuplicateFile],
    *,
    approved_by: str,
    mappings: list[dict[str, Any]],
    fallback_enabled: bool,
) -> None:
    async with async_db() as db:
        movie = await db.get(Movie, group.item_id)
        rows = (
            (
                await db.execute(
                    select(MovieVersion).where(MovieVersion.id.in_(f.version_ids))
                )
            )
            .scalars()
            .all()
        )
        refs = (
            await db.execute(
                select(
                    MovieArrRef.service_config_id,
                    MovieArrRef.arr_movie_id,
                    MovieArrRef.arr_movie_path,
                ).where(MovieArrRef.movie_id == group.item_id)
            )
        ).all()
        history_attrs = (
            _build_reclaim_history_attributes(movie_version=rows[0]) if rows else None
        )
    if movie is None or not rows:
        raise DuplicateActionError("Movie no longer in the database - refresh the page")
    title, tmdb_id = movie.title, movie.tmdb_id

    clients = service_manager.radarr_clients()
    if not clients and service_manager.radarr:
        clients = {0: service_manager.radarr}
    # check every instance before deleting on any, so a refusal leaves no half-done work
    planned: list[tuple[RadarrClient, int, int, list[int]]] = []
    for config_id, arr_movie_id, arr_movie_path in refs:
        client = clients.get(config_id)
        if client is None:
            continue
        file_ids = _arr_file_ids(
            await client.get_movie_files(arr_movie_id),
            f,
            mappings,
            arr=Service.RADARR,
            config_id=config_id,
        )
        if file_ids:
            _require_kept_in_arr_folder(
                kept,
                arr_movie_path,
                mappings,
                arr=Service.RADARR,
                config_id=config_id,
            )
            planned.append((client, config_id, arr_movie_id, file_ids))

    routed: dict[int, set[int]] = {}
    for client, config_id, arr_movie_id, file_ids in planned:
        await client.delete_movie_files(file_ids)
        routed.setdefault(config_id, set()).add(arr_movie_id)
        LOG.info(
            f"Duplicate delete: removed '{f.path}' for '{title}' via Radarr "
            f"(config_id={config_id}, file_ids={file_ids})"
        )

    local_path: Path | None = None
    if routed:
        via = Service.RADARR
    else:
        via, local_path = await _media_server_delete(
            f,
            {(r.service_item_id, r.service_media_id) for r in rows},
            kept,
            mappings,
            fallback_enabled=fallback_enabled,
            arr_name="Radarr",
        )
        LOG.info(f"Duplicate delete: removed '{f.path}' for '{title}' via {via.value}")

    async with async_db() as db:
        movie_db = await db.get(Movie, group.item_id)
        if movie_db is not None and movie_db.size:
            movie_db.size = max(0, movie_db.size - f.size)
        await detach_movie_version_references(db, f.version_ids)
        await db.execute(delete(MovieVersion).where(MovieVersion.id.in_(f.version_ids)))
        db.add(
            ReclaimHistory(
                approved_by=approved_by,
                media_type=MediaType.MOVIE,
                tmdb_id=tmdb_id,
                name=title,
                path=f.path,
                size=f.size,
                attributes=history_attrs,
            )
        )
        await db.commit()

    if routed or via is Service.SILO:
        await _reconcile_media_server_after_delete(
            item_id=None,
            paths=[f.path],
            allow_delete_item=False,
            context=f"duplicate delete '{title}'",
        )
        if routed:
            await _best_effort_radarr_rescan(routed, context="duplicate delete")
    await _dispatch_reclaim_event(
        action="deleted",
        media_type=MediaType.MOVIE,
        title=title,
        tmdb_id=tmdb_id,
        path=f.path,
        local_path=str(local_path) if local_path else None,
        service_type=via,
        movie_version_id=rows[0].id,
        reclaimed_bytes=f.size or None,
    )


async def _delete_episode_file(
    group: DuplicateGroup,
    f: DuplicateFile,
    kept: Sequence[DuplicateFile],
    *,
    approved_by: str,
    mappings: list[dict[str, Any]],
    fallback_enabled: bool,
) -> None:
    async with async_db() as db:
        episode = await db.get(Episode, group.item_id)
        series = await db.get(Series, group.series_id) if group.series_id else None
        rows = (
            (
                await db.execute(
                    select(EpisodeVersion).where(EpisodeVersion.id.in_(f.version_ids))
                )
            )
            .scalars()
            .all()
        )
        refs = (
            await db.execute(
                select(
                    SeriesArrRef.service_config_id,
                    SeriesArrRef.arr_series_id,
                    SeriesArrRef.arr_series_path,
                ).where(SeriesArrRef.series_id == group.series_id)
            )
        ).all()
    if episode is None or series is None or not rows:
        raise DuplicateActionError(
            "Episode no longer in the database - refresh the page"
        )
    label = f"{series.title} S{group.season_number or 0:02d}E{group.episode_number or 0:02d}"

    clients = service_manager.sonarr_clients()
    if not clients and service_manager.sonarr:
        clients = {0: service_manager.sonarr}
    # check every instance before deleting on any, so a refusal leaves no half-done work
    planned: list[tuple[SonarrClient, int, int, list[int]]] = []
    for config_id, arr_series_id, arr_series_path in refs:
        client = clients.get(config_id)
        if client is None:
            continue
        file_ids = _arr_file_ids(
            await client.get_episode_files(arr_series_id),
            f,
            mappings,
            arr=Service.SONARR,
            config_id=config_id,
        )
        if file_ids:
            _require_kept_in_arr_folder(
                kept,
                arr_series_path,
                mappings,
                arr=Service.SONARR,
                config_id=config_id,
            )
            planned.append((client, config_id, arr_series_id, file_ids))

    routed: dict[int, set[int]] = {}
    for client, config_id, arr_series_id, file_ids in planned:
        for file_id in file_ids:
            await client.delete_episode_file(file_id)
        routed.setdefault(config_id, set()).add(arr_series_id)
        LOG.info(
            f"Duplicate delete: removed '{f.path}' for {label} via Sonarr "
            f"(config_id={config_id}, file_ids={file_ids})"
        )

    local_path: Path | None = None
    if routed:
        via = Service.SONARR
    else:
        via, local_path = await _media_server_delete(
            f,
            {(r.service_item_id, r.service_media_id) for r in rows},
            kept,
            mappings,
            fallback_enabled=fallback_enabled,
            arr_name="Sonarr",
        )
        LOG.info(f"Duplicate delete: removed '{f.path}' for {label} via {via.value}")

    async with async_db() as db:
        await db.execute(
            delete(EpisodeVersion).where(EpisodeVersion.id.in_(f.version_ids))
        )
        episode_db = await db.get(Episode, group.item_id)
        if episode_db is not None and episode_db.path == f.path and kept:
            # the primary file is gone; point the episode at the best kept copy
            episode_db.path = kept[0].path
            episode_db.size = kept[0].size
        season_db = await db.get(Season, group.season_id) if group.season_id else None
        if season_db is not None and season_db.size:
            season_db.size = max(0, season_db.size - f.size)
        series_db = await db.get(Series, group.series_id) if group.series_id else None
        if series_db is not None and series_db.size:
            series_db.size = max(0, series_db.size - f.size)
        db.add(
            ReclaimHistory(
                approved_by=approved_by,
                media_type=MediaType.SERIES,
                tmdb_id=series.tmdb_id,
                name=label,
                path=f.path,
                size=f.size,
                attributes={
                    "resolution": f.video_resolution,
                    "hdr": f.video_hdr,
                    "dolby_vision": f.video_dolby_vision,
                },
            )
        )
        await db.commit()

    if routed or via is Service.SILO:
        await _reconcile_media_server_after_delete(
            item_id=None,
            paths=[f.path],
            allow_delete_item=False,
            context=f"duplicate delete {label}",
        )
        if routed:
            await _best_effort_sonarr_refresh(routed, context="duplicate delete")
    await _dispatch_reclaim_event(
        action="deleted",
        media_type=MediaType.SERIES,
        title=series.title,
        tmdb_id=series.tmdb_id,
        path=f.path,
        local_path=str(local_path) if local_path else None,
        service_type=via,
        season_id=group.season_id,
        season_number=group.season_number,
        episode_id=group.item_id,
        episode_number=group.episode_number,
        reclaimed_bytes=f.size or None,
    )


async def _delete_leftover_impl(
    item: LeftoverDeleteJobItem, *, approved_by: str
) -> int:
    """Delete one upgrade leftover from disk. Returns bytes freed.

    Hardlinked leftovers free nothing, since another link keeps the data.
    """
    async with async_db() as db:
        row = await db.get(UpgradeLeftover, item.id)
        settings = (
            (await db.execute(select(GeneralSettings).limit(1))).scalars().first()
        )
    if row is None:
        raise DuplicateActionError("No longer listed - rescan")
    client = service_manager.get_radarr(row.service_config_id)
    if client is None:
        raise DuplicateActionError("Its Radarr instance isn't connected")
    movie = await client.get_movie(row.arr_movie_id)
    mappings: list[dict[str, Any]] = (
        list(settings.path_mappings or []) if settings else []
    )
    with operation_step("validation", path=row.local_path, subject="file"):
        st = check_before_delete(row, movie, mappings)

    local = Path(row.local_path)
    await playback_checkpoint(path=str(local))
    async with async_db() as db:
        views = await load_leftovers(db, ids=[item.id])
        if not views or views[0].protected:
            raise DuplicateActionError(
                "Title is protected or leftover no longer exists"
            )
    with operation_step("remove_source", path=local, subject="file"):
        local.unlink()
    playback_step_completed("Removed file " + str(local))
    remove_release_folder(local.parent, [row.source_title or "", local.stem])
    freed = st.st_size if st.st_nlink <= 1 else 0
    LOG.info(f"Upgrade leftover deleted: {local} ({item.display_label})")

    async with async_db() as db:
        await db.execute(delete(UpgradeLeftover).where(UpgradeLeftover.id == row.id))
        db.add(
            ReclaimHistory(
                approved_by=approved_by,
                media_type=MediaType.MOVIE,
                tmdb_id=movie.tmdb_id,
                name=item.display_label,
                path=row.dropped_path,
                size=freed,
                attributes={"source": "upgrade_leftover"},
            )
        )
        await db.commit()
    await _dispatch_reclaim_event(
        action="deleted",
        media_type=MediaType.MOVIE,
        title=item.display_label,
        tmdb_id=movie.tmdb_id,
        path=row.dropped_path,
        local_path=str(local),
        service_type=Service.RADARR,
        service_config_id=row.service_config_id,
        reclaimed_bytes=freed,
    )
    return freed


def _observe_duplicate(
    function: Callable[..., Awaitable[int]],
) -> Callable[..., Awaitable[int]]:
    @wraps(function)
    async def wrapper(item, *, approved_by, playback_guard=None):
        correlation = str(uuid4())
        recorder = OperationRecorder(
            "delete",
            kind="duplicate"
            if isinstance(item, DuplicateDeleteJobItem)
            else "upgrade_leftover",
        )
        snapshots = []
        try:
            if (
                isinstance(item, DuplicateDeleteJobItem)
                and item.media_type is MediaType.MOVIE
            ):
                snapshots = [
                    {
                        "observation_key": key,
                        "candidate_id": None,
                        "target_scope": "movie_version",
                        "target_id": key,
                        "movie_id": item.item_id,
                    }
                    for key in dict.fromkeys(item.version_ids[:1000])
                ]
                recorder.dropped += max(0, len(item.version_ids) - 1000)
            else:
                async with async_db() as db:
                    if isinstance(item, DuplicateDeleteJobItem):
                        episode = await db.get(Episode, item.item_id)
                        season = (
                            await db.get(Season, episode.season_id) if episode else None
                        )
                        snapshots = [
                            {
                                "observation_key": item.item_id,
                                "candidate_id": None,
                                "target_scope": "episode",
                                "target_id": item.item_id,
                                "season_id": season.id if season else None,
                                "series_id": season.series_id if season else None,
                            }
                        ]
                    else:
                        leftover = await db.get(UpgradeLeftover, item.id)
                        if leftover and leftover.movie_id:
                            snapshots = [
                                {
                                    "observation_key": item.id,
                                    "candidate_id": None,
                                    "target_scope": "movie",
                                    "target_id": leftover.movie_id,
                                    "movie_id": leftover.movie_id,
                                }
                            ]
        except Exception:
            LOG.warning("Duplicate operation targets could not be captured")
        keys = tuple(row["observation_key"] for row in snapshots)
        tokens = (
            current_operation_recorder.set(recorder),
            current_candidates.set(keys),
            current_group.set(keys),
            current_operation_id.set(correlation),
        )
        try:
            try:
                result = await function(
                    item, approved_by=approved_by, playback_guard=playback_guard
                )
            except Exception as exc:
                for key in current_candidates.get():
                    if key not in recorder.outcomes:
                        record_outcome(
                            key,
                            "deferred"
                            if isinstance(exc, PlaybackDeferred)
                            else "failed",
                            error=exc,
                            deferral_code=exc.detail.code
                            if isinstance(exc, PlaybackDeferred)
                            else None,
                            stage="playback_guard"
                            if isinstance(exc, PlaybackDeferred)
                            else "unknown",
                        )
                raise
            else:
                for key in keys:
                    if key not in recorder.outcomes:
                        record_outcome(key, "succeeded", stage="completed")
                return result
        finally:
            try:
                for key in keys:
                    if key not in recorder.outcomes:
                        record_outcome(key, "unknown")
                for outcome in recorder.outcomes.values():
                    outcome["subject"] = "file"
                await persist_operation_details(
                    snapshots, correlation, recorder, session_factory=async_db
                )
            except Exception:
                LOG.warning(
                    "Duplicate operation evidence could not be recorded; result is unchanged"
                )
            finally:
                current_operation_id.reset(tokens[3])
                current_group.reset(tokens[2])
                current_candidates.reset(tokens[1])
                current_operation_recorder.reset(tokens[0])

    return wrapper


@_observe_duplicate
async def delete_duplicate_files(
    item: DuplicateDeleteJobItem,
    *,
    approved_by: str,
    playback_guard: PlaybackGuard | None = None,
) -> int:
    async with async_db() as db:
        guard = playback_guard or await PlaybackGuard.load(db)
        group, selected = await plan_duplicate_delete(
            db,
            media_type=item.media_type,
            item_id=item.item_id,
            version_ids=item.version_ids,
        )
        target = PlaybackTarget()
        scheduled = await blocking_file_paths(db, (file.path for file in selected))
        if scheduled is not None:
            raise DuplicateActionError(
                f"This file has scheduled deletion #{scheduled.id}; cancel its schedule before deleting it here"
            )
        if item.media_type is MediaType.MOVIE:
            for version_id in item.version_ids:
                candidate = ReclaimCandidate(
                    media_type=item.media_type,
                    movie_id=item.item_id,
                    movie_version_id=version_id,
                    matched_rule_ids=[],
                    matched_criteria={},
                    reason="Duplicate deletion",
                )
                target.extend(await candidate_playback_target(db, candidate))
        else:
            candidate = ReclaimCandidate(
                media_type=item.media_type,
                series_id=group.series_id,
                season_id=group.season_id,
                episode_id=item.item_id,
                matched_rule_ids=[],
                matched_criteria={},
                reason="Duplicate deletion",
            )
            target = await candidate_playback_target(db, candidate)
            # Only the selected physical versions are removed, not every file of the episode.
            from backend.database.models import EpisodeVersion
            from backend.services.media_identity import load_media_identity_ownership

            ownership = await load_media_identity_ownership(db)
            main = ownership.main_config_id
            rows = (
                await db.scalars(
                    select(EpisodeVersion).where(
                        EpisodeVersion.id.in_(item.version_ids)
                    )
                )
            ).all()
            target.paths = [(r.path, r.service, main, False) for r in rows if r.path]
            target.identities = {
                identity for identity in target.identities if identity[0] != main
            }
            if main is not None:
                target.identities.update(
                    (main, r.service_item_id, r.service_media_id) for r in rows
                )
    with operation_step("playback_guard"):
        await guard.check(target)
    token = current_playback_operation.set(PlaybackOperation(guard, target))
    try:
        return await _delete_duplicate_files_impl(item, approved_by=approved_by)
    finally:
        current_playback_operation.reset(token)


@_observe_duplicate
async def delete_leftover(
    item: LeftoverDeleteJobItem,
    *,
    approved_by: str,
    playback_guard: PlaybackGuard | None = None,
) -> int:
    async with async_db() as db:
        guard = playback_guard or await PlaybackGuard.load(db)
        row = await db.get(UpgradeLeftover, item.id)
        if row is None:
            raise DuplicateActionError("No longer listed - rescan")
        scheduled = await blocking_file_paths(db, (row.local_path, row.dropped_path))
        if scheduled is not None:
            raise DuplicateActionError(
                f"This file has scheduled deletion #{scheduled.id}; cancel its schedule before deleting it here"
            )
        target = PlaybackTarget(
            paths=[
                (row.local_path, None, None, False),
                (row.dropped_path, Service.RADARR, row.service_config_id, False),
            ]
        )
        if row.movie_id is not None:
            associated = await candidate_playback_target(
                db,
                ReclaimCandidate(
                    media_type=MediaType.MOVIE,
                    movie_id=row.movie_id,
                    matched_rule_ids=[],
                    matched_criteria={},
                    reason="Upgrade leftover",
                ),
            )
            target.relevant_configs.update(associated.relevant_configs)
    with operation_step("playback_guard"):
        await guard.check(target)
    token = current_playback_operation.set(PlaybackOperation(guard, target))
    try:
        return await _delete_leftover_impl(item, approved_by=approved_by)
    finally:
        current_playback_operation.reset(token)
