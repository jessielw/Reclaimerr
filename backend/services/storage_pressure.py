"""Verify storage and Arr file identity for bounded automatic cleanup."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps
from pathlib import Path
from shutil import disk_usage
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.rule_engine import (
    collect_rule_conditions,
    normalize_rule_outcome,
    normalize_rule_target,
)
from backend.core.service_manager import service_manager
from backend.core.settings import settings
from backend.core.utils.datetime_utils import ensure_utc
from backend.core.utils.filesystem import (
    normalize_fpath,
    paths_equivalent,
    resolve_path,
)
from backend.core.utils.misc import as_int
from backend.database.models import (
    Episode,
    EpisodeVersion,
    GeneralSettings,
    Movie,
    MovieArrRef,
    MovieVersion,
    ReclaimCandidate,
    ReclaimRule,
    Season,
    Series,
    SeriesArrRef,
    SeriesServiceRef,
    ServiceConfig,
    ServiceMediaLibrary,
)
from backend.enums import MediaType, Service
from backend.models.storage import GIB, StoragePressurePolicy, StoragePressureSource
from backend.services.candidate_blockers import load_candidate_blockers
from backend.services.media_identity import (
    MediaIdentityOwnership,
    load_media_identity_ownership,
)
from backend.services.radarr import RadarrClient
from backend.services.scheduled_deletions import (
    active_schedules,
    blocking_schedule,
    inventory_cache,
    target_inventory,
)
from backend.services.sonarr import SonarrClient


class PressureUnavailable(Exception):
    """The operation cannot be verified with the available evidence."""


class PressureLocalPathNotAllowed(PressureUnavailable):
    """The requested directory is outside the deployment's approved list."""


class PressureOutsideFilesystem(PressureUnavailable):
    """A known file belongs to a different filesystem."""


@dataclass(slots=True)
class PressureRun:
    id: UUID = field(default_factory=uuid4)
    stop_requested: bool = False


_active_run: PressureRun | None = None


def active_pressure_run() -> PressureRun | None:
    return _active_run


@contextmanager
def track_pressure_run() -> Iterator[PressureRun]:
    """Expose the active run to the administrator while the workflow lock is held."""
    global _active_run
    run = PressureRun()
    _active_run = run
    try:
        yield run
    finally:
        _active_run = None


def pressure_rule_revision(rule: ReclaimRule) -> str:
    """Snapshot fields that can change the verdict or deletion route."""
    return dumps(
        (
            rule.enabled,
            rule.media_type.value,
            rule.target_scope,
            rule.definition,
            rule.action,
        ),
        sort_keys=True,
        separators=(",", ":"),
    )


def pressure_policy(settings: GeneralSettings | None) -> StoragePressurePolicy | None:
    raw = settings.storage_pressure_policy if settings else None
    if raw is None:
        return None
    try:
        return StoragePressurePolicy.model_validate(raw)
    except ValidationError as exc:
        raise PressureUnavailable("The saved pressure policy is invalid") from exc


def supported_pressure_rule(rule: ReclaimRule) -> bool:
    action = rule.action or {}
    return (
        normalize_rule_target(rule) in {"movie_version", "series", "season", "episode"}
        and normalize_rule_outcome(rule) == "candidate"
        and action.get("auto_delete_enabled") is True
        and action.get("arr_action", "delete") == "delete"
        and action.get("move_instead_of_delete") is not True
        and not any(
            collect_rule_conditions(rule.definition, field=field)
            for field in ("disk.free_bytes", "disk.free_percent")
        )
    )


def _absolute_path(value: object) -> str:
    path = normalize_fpath(value) if isinstance(value, str) else ""
    if not path.startswith("/") and path[1:3] != ":/":
        return ""
    if any(part in {".", ".."} for part in path.split("/")):
        return ""
    if path[1:3] == ":/" or path.startswith("//"):
        path = path.casefold()
    return path.rstrip("/") or "/"


def _contains(root: str, path: str) -> bool:
    return bool(root and path) and (
        path == root or path.startswith(root.rstrip("/") + "/")
    )


def _arr_clients(service: Service) -> dict[int, RadarrClient | SonarrClient]:
    if service is Service.RADARR:
        radarr = service_manager.radarr_clients()
        return dict(radarr) or (
            {0: service_manager.radarr} if service_manager.radarr else {}
        )
    sonarr = service_manager.sonarr_clients()
    return dict(sonarr) or (
        {0: service_manager.sonarr} if service_manager.sonarr else {}
    )


@dataclass(frozen=True, slots=True)
class PressureDisk:
    free: int
    total: int
    device: tuple[int, int] | None = None
    mount: str = ""
    mounts: tuple[str, ...] = ()

    def value(self, unit: str) -> float:
        return self.free / GIB if unit == "gib" else self.free * 100 / self.total

    def same_filesystem(self, other: PressureDisk) -> bool:
        return (self.device, self.mount, self.total, self.mounts) == (
            other.device,
            other.mount,
            other.total,
            other.mounts,
        )


async def read_pressure_disk(source: StoragePressureSource) -> PressureDisk:
    if source.service_type == "local":
        requested = Path(source.path)
        # The request selects a configured directory. Only the configured path
        # reaches the filesystem, including during symlink resolution.
        approved = next(
            (
                root
                for root in settings.storage_pressure_local_roots
                if root == requested
            ),
            None,
        )
        if approved is None:
            raise PressureLocalPathNotAllowed(
                "Select a local path listed in STORAGE_PRESSURE_LOCAL_ROOTS."
            )
        root = approved.resolve(strict=True)
        if not root.is_dir():
            raise PressureUnavailable("The local storage path must be a directory")
        stat = root.stat()
        usage = disk_usage(root)
        disk = PressureDisk(
            usage.free, usage.total, (stat.st_dev, stat.st_ino), str(root)
        )
    else:
        client = _arr_clients(Service(source.service_type)).get(
            source.service_config_id or 0
        )
        if not client:
            raise PressureUnavailable("The selected Arr instance is unavailable")
        entries = await client.get_disk_space(strict=True)
        mount = _absolute_path(source.path)
        mounts = tuple(sorted(_absolute_path(entry["path"]) for entry in entries))
        matches = [entry for entry in entries if _absolute_path(entry["path"]) == mount]
        if not mount or "" in mounts or len(matches) != 1:
            raise PressureUnavailable("The selected Arr mount could not be identified")
        free = as_int(matches[0].get("free_space"))
        disk = PressureDisk(
            free if free is not None else -1,
            as_int(matches[0].get("total_space")) or 0,
            mount=mount,
            mounts=mounts,
        )
    if disk.total <= 0 or not 0 <= disk.free <= disk.total:
        raise PressureUnavailable(
            "The selected filesystem returned invalid capacity or free space"
        )
    return disk


@dataclass(frozen=True, slots=True)
class PressureFile:
    id: int
    path: str
    imported_at: datetime
    size: int
    local_identity: tuple[str, int, int, int, int] | None = None


@dataclass(frozen=True, slots=True)
class PressureTarget:
    candidate_id: int
    media_id: int
    movie_version_id: int | None
    title: str
    service: Service
    config_id: int
    arr_id: int
    files: tuple[PressureFile, ...]
    client: RadarrClient | SonarrClient
    library_name: str | None = None
    # set for a season or episode target; files then hold only that part
    season_id: int | None = None
    episode_id: int | None = None

    @property
    def imported_at(self) -> datetime:
        return max(file.imported_at for file in self.files)

    @property
    def scope(self) -> str:
        if self.movie_version_id:
            return "movie_version"
        if self.episode_id:
            return "episode"
        if self.season_id:
            return "season"
        return "series"

    def preview(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "scope": self.scope,
            "title": self.title,
            "library_name": self.library_name,
            "file_name": self.files[0].path.replace("\\", "/").rsplit("/", 1)[-1]
            if self.movie_version_id or self.episode_id
            else None,
            "imported_at": self.imported_at.isoformat(),
            "estimated_bytes": sum(file.size for file in self.files),
        }

    async def arr_files(self) -> list[dict[str, object]]:
        if self.service is Service.RADARR:
            assert isinstance(self.client, RadarrClient)
            return await self.client.get_movie_files(self.arr_id)
        assert isinstance(self.client, SonarrClient)
        return await self.client.get_episode_files(self.arr_id, strict=True)

    async def verify_removed(self) -> None:
        remaining = await self.arr_files()
        removed_ids = {file.id for file in self.files}
        removed_paths = {_absolute_path(file.path) for file in self.files}
        for raw in remaining:
            file_id = as_int(raw.get("id"))
            path = _absolute_path(raw.get("path"))
            if (
                file_id is None
                or file_id <= 0
                or not path
                or file_id in removed_ids
                or path in removed_paths
            ):
                raise PressureUnavailable(
                    "Arr could not confirm the selected files were removed"
                )
        for file in self.files:
            if file.local_identity:
                try:
                    Path(file.local_identity[0]).stat()
                except FileNotFoundError:
                    continue
                raise PressureUnavailable(
                    "A selected file is still present on the filesystem"
                )


async def pressure_review_deadlines(
    db: AsyncSession, settings: GeneralSettings | None
) -> dict[int, datetime]:
    if not settings or not settings.storage_pressure_review:
        return {}
    try:
        policy = pressure_policy(settings)
    except PressureUnavailable:
        return {}
    if not policy or not policy.enabled or not policy.review_days:
        return {}
    entries = settings.storage_pressure_review
    candidates = (
        await db.scalars(
            select(ReclaimCandidate).where(
                ReclaimCandidate.id.in_([int(candidate_id) for candidate_id in entries])
            )
        )
    ).all()
    rules = (
        await db.scalars(
            select(ReclaimRule).where(
                ReclaimRule.id.in_(policy.rule_ids), ReclaimRule.enabled.is_(True)
            )
        )
    ).all()
    active_rules = {rule.id for rule in rules if supported_pressure_rule(rule)}
    now = datetime.now(UTC)
    holds = await load_candidate_blockers(db, now)
    schedules = await active_schedules(db)
    cache = await inventory_cache(db, candidates, schedules)
    deadlines = {}
    for candidate in candidates:
        if (
            not active_rules.intersection(candidate.matched_rule_ids or [])
            or candidate.auto_delete_cancelled_at is not None
            or (
                candidate.auto_delete_postponed_until is not None
                and ensure_utc(candidate.auto_delete_postponed_until) > now
            )
            or holds.candidate_hold(candidate)
            or holds.overlapping(candidate)
            or await blocking_schedule(db, candidate, schedules, cache)
        ):
            continue
        entry = entries[str(candidate.id)]
        deadlines[candidate.id] = ensure_utc(datetime.fromisoformat(entry["delete_at"]))
    return deadlines


def pressure_review_selection(
    policy: StoragePressurePolicy,
    disk: PressureDisk,
    targets: Sequence[PressureTarget],
    previous: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Select an oldest-first prefix of distinct deletion targets."""
    selection: dict[str, Any] = {}
    estimated_free = disk.free
    files_seen: set[str] = set()
    for target in targets:
        if (
            estimated_free / GIB
            if policy.unit == "gib"
            else estimated_free * 100 / disk.total
        ) >= policy.target:
            break
        paths = {_absolute_path(file.path) for file in target.files}
        if paths & files_seen:
            continue
        files_seen.update(paths)
        estimated_free += sum(file.size for file in target.files)
        fingerprint = sha256(
            dumps(
                (
                    disk.device,
                    disk.mount,
                    disk.mounts,
                    disk.total,
                    target.service.value,
                    target.config_id,
                    target.arr_id,
                    target.scope,
                    sorted(
                        (
                            file.id,
                            file.path,
                            file.size,
                            file.imported_at.isoformat(),
                            file.local_identity,
                        )
                        for file in target.files
                    ),
                )
            ).encode()
        ).hexdigest()
        key = str(target.candidate_id)
        old = previous.get(key)
        selection[key] = (
            old
            if old and old["fingerprint"] == fingerprint
            else {
                "fingerprint": fingerprint,
                "delete_at": (now + timedelta(days=policy.review_days)).isoformat(),
            }
        )
    return selection


def _pressure_file(
    raw: dict[str, object],
    source: StoragePressureSource,
    disk: PressureDisk,
    service: Service,
    config_id: int,
    mappings: list[dict[str, Any]],
) -> PressureFile:
    file_id = as_int(raw.get("id"))
    path = raw.get("path")
    if (
        file_id is None
        or file_id <= 0
        or not isinstance(path, str)
        or not _absolute_path(path)
    ):
        raise PressureUnavailable("An Arr file is missing its path or file ID")
    identity = None
    if disk.device is not None:
        local = resolve_path(
            path, mappings, service.value, config_id, warn_missing=False
        )
        if local is None or not local.is_file():
            raise PressureUnavailable(
                "An Arr file could not be mapped to local storage"
            )
        real = local.resolve(strict=True)
        stat = real.stat()
        if stat.st_dev != disk.device[0]:
            raise PressureOutsideFilesystem("A file is on a different filesystem")
        if local.is_symlink():
            raise PressureUnavailable("An Arr file path is a symbolic link")
        identity = (str(real), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    else:
        if (service.value, config_id) != (
            source.service_type,
            source.service_config_id,
        ):
            raise PressureOutsideFilesystem(
                "The Arr route is outside the selected storage source"
            )
        matching_mounts = [
            mount for mount in disk.mounts if _contains(mount, _absolute_path(path))
        ]
        if not matching_mounts:
            raise PressureUnavailable("Arr did not report a mount for a file")
        if max(matching_mounts, key=len) != disk.mount:
            raise PressureOutsideFilesystem("A file is outside the selected Arr mount")
    date = raw.get("dateAdded")
    if not isinstance(date, str):
        raise PressureUnavailable("An Arr file is missing its import date")
    try:
        imported_at = ensure_utc(datetime.fromisoformat(date))
    except ValueError as exc:
        raise PressureUnavailable("An Arr file has an invalid import date") from exc
    size = as_int(raw.get("size"))
    return PressureFile(file_id, path, imported_at, max(0, size or 0), identity)


async def plan_pressure_target(
    db: AsyncSession,
    candidate: ReclaimCandidate,
    policy: StoragePressurePolicy,
    disk: PressureDisk,
    allowed_configs: set[int] | None,
    mappings: list[dict[str, Any]],
) -> PressureTarget | None:
    if candidate.media_type is MediaType.MOVIE:
        version = (
            await db.get(MovieVersion, candidate.movie_version_id)
            if candidate.movie_version_id
            else None
        )
        movie = await db.get(Movie, candidate.movie_id) if candidate.movie_id else None
        if (
            version is None
            or movie is None
            or movie.removed_at
            or version.movie_id != movie.id
        ):
            return None
        library_ids = {(version.service, version.library_id)}
        media = movie
        service = Service.RADARR
        refs = (
            await db.execute(
                select(MovieArrRef.service_config_id, MovieArrRef.arr_movie_id).where(
                    MovieArrRef.movie_id == movie.id
                )
            )
        ).all()
    else:
        if not candidate.series_id or (
            candidate.episode_id is not None and candidate.season_id is None
        ):
            return None
        series = await db.get(Series, candidate.series_id)
        if series is None or series.removed_at:
            return None
        library_ids = set(
            (
                await db.execute(
                    select(SeriesServiceRef.service, SeriesServiceRef.library_id).where(
                        SeriesServiceRef.series_id == series.id
                    )
                )
            )
            .tuples()
            .all()
        )
        library_ids.update(
            (
                await db.execute(
                    select(EpisodeVersion.service, EpisodeVersion.library_id)
                    .join(Episode, Episode.id == EpisodeVersion.episode_id)
                    .join(Season, Season.id == Episode.season_id)
                    .where(Season.series_id == series.id)
                )
            )
            .tuples()
            .all()
        )
        version = None
        media = series
        service = Service.SONARR
        refs = (
            await db.execute(
                select(
                    SeriesArrRef.service_config_id, SeriesArrRef.arr_series_id
                ).where(SeriesArrRef.series_id == series.id)
            )
        ).all()

    if policy.source.service_type not in {"local", service.value}:
        return None
    owner = await load_media_identity_ownership(db)
    if policy.library_ids:
        selected = set(
            (
                await db.execute(
                    select(ServiceConfig.service_type, ServiceMediaLibrary.library_id)
                    .join(
                        ServiceConfig,
                        ServiceConfig.id == ServiceMediaLibrary.service_config_id,
                    )
                    .where(
                        ServiceMediaLibrary.id.in_(policy.library_ids),
                        ServiceMediaLibrary.selected.is_(True),
                        ServiceMediaLibrary.service_config_id == owner.main_config_id,
                    )
                )
            )
            .tuples()
            .all()
        )
        if not library_ids or not library_ids.issubset(selected):
            return None

    clients = _arr_clients(service)
    missing_configs = {
        config_id
        for config_id, _ in refs
        if config_id not in clients
        and (allowed_configs is None or config_id in allowed_configs)
    }
    if missing_configs and await db.scalar(
        select(ServiceConfig.id)
        .where(ServiceConfig.id.in_(missing_configs), ServiceConfig.enabled.is_(True))
        .limit(1)
    ):
        raise PressureUnavailable(
            "An Arr instance needed to verify the target is unavailable"
        )
    routes = [(config_id, arr_id) for config_id, arr_id in refs if config_id in clients]
    if version is None:
        if len(refs) != 1:
            raise PressureUnavailable(
                "A show target requires one unambiguous Sonarr entry"
            )
        return await _plan_series(
            db,
            candidate,
            policy,
            disk,
            mappings,
            allowed_configs,
            routes,
            clients,
            media.id,
            media.title,
            owner,
        )
    if not version.path or not routes:
        raise PressureUnavailable(
            "No Arr route could be verified for the movie version"
        )

    matches = []
    for config_id, arr_id in routes:
        if allowed_configs is not None and config_id not in allowed_configs:
            continue
        client = clients[config_id]
        assert isinstance(client, RadarrClient)
        inventory = await client.get_movie_files(arr_id)
        ids = [as_int(raw.get("id")) for raw in inventory]
        if any(file_id is None or file_id <= 0 for file_id in ids) or len(
            set(ids)
        ) != len(ids):
            raise PressureUnavailable(
                "Radarr returned duplicate or unidentified movie files"
            )
        for raw in inventory:
            arr_path = raw.get("path")
            if not _absolute_path(arr_path):
                raise PressureUnavailable("Radarr returned an unidentified movie file")
            if paths_equivalent(
                version.path,
                str(arr_path),
                mappings,
                left_service_type=version.service.value,
                left_service_config_id=owner.main_config_id_for(version.service),
                right_service_type=service.value,
                right_service_config_id=config_id,
            ):
                matches.append((config_id, arr_id, client, raw))
    if len(matches) != 1:
        raise PressureUnavailable(
            "The movie version did not resolve to one Radarr file"
        )
    config_id, arr_id, client, raw = matches[0]
    if (
        policy.source.service_type != "local"
        and config_id != policy.source.service_config_id
    ):
        return None
    file = _pressure_file(raw, policy.source, disk, service, config_id, mappings)
    return PressureTarget(
        candidate.id,
        media.id,
        version.id,
        media.title,
        service,
        config_id,
        arr_id,
        (file,),
        client,
        library_name=version.library_name,
    )


async def _plan_series(
    db: AsyncSession,
    candidate: ReclaimCandidate,
    policy: StoragePressurePolicy,
    disk: PressureDisk,
    mappings: list[dict[str, Any]],
    allowed_configs: set[int] | None,
    routes: list[tuple[int, int]],
    clients: dict[int, RadarrClient | SonarrClient],
    series_id: int,
    title: str,
    owner: MediaIdentityOwnership,
) -> PressureTarget:
    if len(routes) != 1:
        raise PressureUnavailable("A show target requires one unambiguous Sonarr entry")
    config_id, arr_id = routes[0]
    if allowed_configs is not None and config_id not in allowed_configs:
        raise PressureUnavailable(
            "The Sonarr entry is outside the rule's Arr selection"
        )
    client = clients[config_id]
    assert isinstance(client, SonarrClient)
    inventory = await target_inventory(db, candidate)
    if not inventory["files"] or inventory["unidentified_files"]:
        raise PressureUnavailable("The target has an incomplete media-server inventory")
    raw_files = await client.get_episode_files(arr_id, strict=True)
    if candidate.season_id is not None:
        raw_files, label = await _season_or_episode_files(
            db, candidate, client, arr_id, raw_files
        )
        title = f"{title} {label}"
    files = tuple(
        sorted(
            (
                _pressure_file(
                    raw, policy.source, disk, Service.SONARR, config_id, mappings
                )
                for raw in raw_files
            ),
            key=lambda file: file.id,
        )
    )
    if (
        not files
        or len({file.id for file in files}) != len(files)
        or len({_absolute_path(file.path) for file in files}) != len(files)
    ):
        raise PressureUnavailable(
            "Sonarr did not return a unique, complete file inventory"
        )
    matched_file_ids = set()
    for path in inventory["files"]:
        matches = [
            file.id
            for file in files
            if paths_equivalent(
                path,
                file.path,
                mappings,
                left_service_type=owner.main_service.value
                if owner.main_service
                else None,
                left_service_config_id=owner.main_config_id,
                right_service_type=Service.SONARR.value,
                right_service_config_id=config_id,
            )
        ]
        if len(matches) != 1:
            raise PressureUnavailable(
                "The media-server and Sonarr inventories disagree"
            )
        matched_file_ids.update(matches)
    if matched_file_ids != {file.id for file in files}:
        raise PressureUnavailable("Sonarr reports files outside the target inventory")
    return PressureTarget(
        candidate.id,
        series_id,
        None,
        title,
        Service.SONARR,
        config_id,
        arr_id,
        files,
        client,
        season_id=candidate.season_id,
        episode_id=candidate.episode_id,
    )


async def _season_or_episode_files(
    db: AsyncSession,
    candidate: ReclaimCandidate,
    client: SonarrClient,
    arr_id: int,
    raw_files: list[dict[str, object]],
) -> tuple[list[dict[str, object]], str]:
    """Narrow a series' Sonarr files to the candidate's season or episode."""
    season = await db.get(Season, candidate.season_id)
    if season is None or season.series_id != candidate.series_id:
        raise PressureUnavailable("The season no longer belongs to the series")
    label = f"S{season.season_number:02d}"
    if candidate.episode_id is None:
        return [
            raw
            for raw in raw_files
            if as_int(raw.get("seasonNumber")) == season.season_number
        ], label
    episode = await db.get(Episode, candidate.episode_id)
    if episode is None or episode.season_id != season.id:
        raise PressureUnavailable("The episode no longer belongs to the season")
    sonarr_episodes = await client.get_episodes(arr_id)
    file_ids = {
        as_int(item.get("episodeFileId"))
        for item in sonarr_episodes
        if as_int(item.get("seasonNumber")) == season.season_number
        and as_int(item.get("episodeNumber")) == episode.episode_number
    }
    if len(file_ids) != 1 or not (file_id := file_ids.pop()) or file_id <= 0:
        raise PressureUnavailable("The episode did not resolve to one Sonarr file")
    # deleting a multi-episode file would take its other episodes with it
    sharing = [
        item for item in sonarr_episodes if as_int(item.get("episodeFileId")) == file_id
    ]
    if len(sharing) != 1:
        raise PressureUnavailable("The episode's file also holds other episodes")
    return [
        raw for raw in raw_files if as_int(raw.get("id")) == file_id
    ], f"{label}E{episode.episode_number:02d}"
