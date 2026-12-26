"""Translate Silo's native catalog and completed plays into sync records."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, Field

from backend.core.codecs import (
    normalize_audio_codec_family,
    normalize_video_codec_family,
)
from backend.core.utils.filesystem import normalize_fpath
from backend.enums import MediaType, Service
from backend.models.media import (
    AggregatedEpisodeData,
    AggregatedMovieData,
    AggregatedSeasonData,
    AggregatedSeriesData,
    EpisodeVersionData,
    ExternalIDs,
    MovieVersionData,
    NativePlaybackSnapshot,
)

from .silo_collections import SiloCollectionClient

# Silo returns the stored type, which can use the aliases its scanner accepts.
_LIBRARY_TYPES = {
    "movies": {"movies", "movie"},
    "series": {"series", "tv", "show", "tvshows"},
}


class _Library(BaseModel):
    id: str
    name: str
    type: str


class _File(BaseModel):
    file_id: str
    library_id: str
    file_path: str = Field(min_length=1)
    file_size: int = Field(ge=0)
    container: str | None = None
    resolution: str | None = None
    codec_video: str | None = None
    codec_audio: str | None = None
    audio_channels: int | None = None
    dynamic_range: str | None = None

    @property
    def hdr(self) -> bool | None:
        return self.dynamic_range != "sdr" if self.dynamic_range else None

    @property
    def dolby_vision(self) -> bool | None:
        return self.dynamic_range == "dolby_vision" if self.dynamic_range else None


class _Item(BaseModel):
    content_id: str = Field(min_length=1)
    type: Literal["movie", "series", "episode"]
    title: str
    year: int | None = None
    tmdb_id: int = 0
    imdb_id: str | None = None
    tvdb_id: str | None = None
    library_ids: list[str]
    versions: list[_File]
    added_at: datetime
    genres: list[str] | None = None
    series_id: str | None = None
    season_number: int | None = None
    episode_number: int | None = None

    @property
    def external_ids(self) -> ExternalIDs:
        return ExternalIDs(self.tmdb_id, self.imdb_id, None, self.tvdb_id)


class _Play(BaseModel):
    session_id: str
    media_item_id: str
    media_type: str
    user_id: str
    profile_id: str
    profile_name: str | None = None
    ended_at: datetime
    completed: bool


def _latest_play(plays: Iterable[NativePlaybackSnapshot]) -> datetime | None:
    return max((p.last_activity_at for p in plays if p.last_activity_at), default=None)


class SiloService(SiloCollectionClient):
    """Prepare inventory without treating finalized sessions as full watch state.

    Silo's administrator playback log does not expose every profile's current
    watched flags, imported history, or favorites.
    """

    service_type = Service.SILO

    async def _libraries(self, kind: str) -> list[_Library]:
        accepted_types = _LIBRARY_TYPES[kind]
        libraries = [_Library.model_validate(row) for row in await self.get_libraries()]
        return [
            library
            for library in libraries
            if library.type.strip().lower() in accepted_types
        ]

    async def get_movie_libraries(self) -> list[dict[str, str]]:
        return [
            {"id": lib.id, "name": lib.name} for lib in await self._libraries("movies")
        ]

    async def get_series_libraries(self) -> list[dict[str, str]]:
        return [
            {"id": lib.id, "name": lib.name} for lib in await self._libraries("series")
        ]

    async def _inventory(
        self, kind: str, included_libraries: list[str] | None
    ) -> tuple[dict[str, str], list[_Item]]:
        selected = set(included_libraries) if included_libraries is not None else None
        libraries = {
            library.id: library.name
            for library in await self._libraries(kind)
            if selected is None or library.id in selected
        }
        if selected is not None and not selected.issubset(libraries):
            raise ValueError("Silo's key cannot see every selected library")
        if not libraries:
            return {}, []
        rows = await self.get_catalog(**({"type": "movie"} if kind == "movies" else {}))
        items = [_Item.model_validate(row) for row in rows]
        return libraries, [
            item for item in items if not libraries.keys().isdisjoint(item.library_ids)
        ]

    async def is_inventory_empty(
        self, media_type: MediaType, included_libraries: list[str] | None = None
    ) -> bool:
        kind = "movies" if media_type is MediaType.MOVIE else "series"
        _, items = await self._inventory(kind, included_libraries)
        return not items

    async def get_native_playback_user_snapshots(
        self,
    ) -> list[NativePlaybackSnapshot]:
        grouped: dict[tuple[str, str, str], list[_Play]] = defaultdict(list)
        seen_sessions: set[str] = set()
        for row in await self.get_playback_history():
            play = _Play.model_validate(row)
            if (
                not play.completed
                or not play.media_item_id
                or play.media_type not in ("movie", "episode")
                or play.session_id in seen_sessions
            ):
                continue
            seen_sessions.add(play.session_id)
            grouped[play.media_item_id, play.user_id, play.profile_id].append(play)
        snapshots = []
        for (item_id, user_id, profile_id), plays in grouped.items():
            latest = max(plays, key=lambda play: play.ended_at)
            snapshots.append(
                NativePlaybackSnapshot(
                    source_item_id=item_id,
                    provider_media_type="movie"
                    if latest.media_type == "movie"
                    else "episode",
                    source_user_id=f"{user_id}:{profile_id}",
                    source_username=latest.profile_name,
                    play_count=len(plays),
                    completed=True,
                    last_activity_at=latest.ended_at.astimezone(UTC),
                )
            )
        return snapshots

    async def _watch_by_item(self) -> dict[str, list[NativePlaybackSnapshot]]:
        by_item: dict[str, list[NativePlaybackSnapshot]] = defaultdict(list)
        for play in await self.get_native_playback_user_snapshots():
            by_item[play.source_item_id].append(play)
        return by_item

    async def get_aggregated_movies(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedMovieData]:
        (libraries, items), watch = await asyncio.gather(
            self._inventory("movies", included_libraries), self._watch_by_item()
        )
        movies = []
        for item in items:
            versions = [
                MovieVersionData(
                    service=Service.SILO,
                    service_item_id=item.content_id,
                    service_media_id=file.file_id,
                    library_id=file.library_id,
                    library_name=libraries[file.library_id],
                    path=normalize_fpath(file.file_path),
                    size=file.file_size,
                    added_at=item.added_at,
                    container=file.container,
                    video_resolution=file.resolution,
                    video_codec=file.codec_video,
                    video_codec_family=normalize_video_codec_family(file.codec_video),
                    video_hdr=file.hdr,
                    video_dolby_vision=file.dolby_vision,
                    audio_codec=file.codec_audio,
                    audio_codec_family=normalize_audio_codec_family(file.codec_audio),
                    audio_channels=file.audio_channels,
                    media_server_genres=item.genres,
                )
                for file in item.versions
                if file.library_id in libraries
            ]
            if not versions:
                continue
            plays = watch.get(item.content_id, [])
            movies.append(
                AggregatedMovieData(
                    item.title,
                    item.year,
                    item.external_ids,
                    versions,
                    view_count=sum(p.play_count for p in plays),
                    last_viewed_at=_latest_play(plays),
                    played_by_user_count=len(plays),
                    watch_history_complete=False,
                )
            )
        return movies

    async def get_aggregated_series(
        self, included_libraries: list[str] | None = None
    ) -> list[AggregatedSeriesData]:
        (libraries, items), watch = await asyncio.gather(
            self._inventory("series", included_libraries), self._watch_by_item()
        )
        ranges = await self.get_file_ranges(
            {
                item.content_id
                for item in items
                if item.type == "episode"
                and any(file.library_id in libraries for file in item.versions)
            }
        )
        episodes: dict[tuple[str, str], dict[int, dict[int, AggregatedEpisodeData]]] = (
            defaultdict(lambda: defaultdict(dict))
        )
        for item in items:
            if (
                item.type != "episode"
                or not item.series_id
                or item.season_number is None
                or item.episode_number is None
            ):
                continue
            versions_by_library: dict[str, list[EpisodeVersionData]] = defaultdict(list)
            for file in item.versions:
                if file.library_id in libraries:
                    versions_by_library[file.library_id].append(
                        EpisodeVersionData(
                            service=Service.SILO,
                            service_item_id=item.content_id,
                            service_media_id=file.file_id,
                            library_id=file.library_id,
                            library_name=libraries[file.library_id],
                            path=normalize_fpath(file.file_path),
                            size=file.file_size,
                            added_at=item.added_at,
                            video_resolution=file.resolution,
                            video_codec_family=normalize_video_codec_family(
                                file.codec_video
                            ),
                            video_hdr=file.hdr,
                            video_dolby_vision=file.dolby_vision,
                            audio_codec_family=normalize_audio_codec_family(
                                file.codec_audio
                            ),
                            audio_channels=file.audio_channels,
                        )
                    )
            plays = watch.get(item.content_id, [])
            for library_id, versions in versions_by_library.items():
                season = episodes[item.series_id, library_id][item.season_number]
                for version in versions:
                    if version.service_media_id not in ranges:
                        raise ValueError(
                            "Silo did not expose a catalog episode file in its version list"
                        )
                    start, end = ranges[version.service_media_id] or (
                        item.episode_number,
                        item.episode_number,
                    )
                    for episode_number in range(start, end + 1):
                        episode = season.get(episode_number) or AggregatedEpisodeData(
                            episode_number=episode_number, view_count=0
                        )
                        if episode_number == item.episode_number:
                            episode = replace(
                                episode,
                                view_count=sum(p.play_count for p in plays),
                                name=item.title or None,
                                last_viewed_at=_latest_play(plays),
                            )
                        by_id = {v.service_media_id: v for v in episode.versions}
                        by_id.setdefault(version.service_media_id, version)
                        season[episode_number] = replace(
                            episode,
                            added_at=item.added_at,
                            size=sum(v.size for v in by_id.values()),
                            path=episode.path or version.path,
                            versions=tuple(by_id.values()),
                        )

        series = []
        for item in items:
            if item.type != "series":
                continue
            for library_id in item.library_ids:
                if library_id not in libraries:
                    continue
                seasons = []
                for number, episode_map in sorted(
                    episodes[item.content_id, library_id].items()
                ):
                    rows = list(episode_map.values())
                    files = {v.service_media_id: v for ep in rows for v in ep.versions}
                    paths = sorted({v.path for v in files.values() if v.path})
                    folders = {PurePosixPath(path).parent.as_posix() for path in paths}
                    dates = [ep.last_viewed_at for ep in rows if ep.last_viewed_at]
                    seasons.append(
                        AggregatedSeasonData(
                            service_series_id=item.content_id,
                            season_number=number,
                            size=sum(v.size for v in files.values()),
                            episode_count=len(rows),
                            view_count=sum(ep.view_count for ep in rows),
                            last_viewed_at=max(dates, default=None),
                            added_at=max(
                                (v.added_at for v in files.values() if v.added_at),
                                default=None,
                            ),
                            path=next(iter(folders)) if len(folders) == 1 else None,
                            episode_paths=paths,
                            episode_data=sorted(rows, key=lambda ep: ep.episode_number),
                        )
                    )
                dates = [s.last_viewed_at for s in seasons if s.last_viewed_at]
                files = {
                    v.service_media_id: v
                    for season in seasons
                    for ep in season.episode_data
                    for v in ep.versions
                }
                series.append(
                    AggregatedSeriesData(
                        id=item.content_id,
                        name=item.title,
                        year=item.year,
                        service=Service.SILO,
                        library_id=library_id,
                        library_name=libraries[library_id],
                        path=None,
                        added_at=item.added_at,
                        external_ids=item.external_ids,
                        size=sum(v.size for v in files.values()),
                        view_count=sum(s.view_count for s in seasons),
                        last_viewed_at=max(dates, default=None),
                        media_server_genres=item.genres,
                        season_data=seasons,
                        watch_history_complete=False,
                    )
                )
        return series
