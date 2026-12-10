from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from backend.enums import MediaType


class MediaResponse(BaseModel):
    id: int
    media_type: MediaType
    title: str
    year: int | None = None
    tmdb_id: int
    imdb_id: str | None = None
    tvdb_id: str | None = None
    status: str | None = None
    size_bytes: int | None = None
    poster_url: str | None = None
    genres: list[str] = Field(default_factory=list)
    is_monitored: bool | None = None
    added_at: datetime | None = None
    arr_added_at: datetime | None = None
    last_viewed_at: datetime | None = None
    view_count: int = 0
    removed_at: datetime | None = None
    candidate_ids: list[int] = Field(default_factory=list)
    protection_ids: list[int] = Field(default_factory=list)


class MediaPage(BaseModel):
    total: int
    page: int
    per_page: int
    total_pages: int


class MediaListResponse(MediaPage):
    items: list[MediaResponse]


class MovieVersionResponse(BaseModel):
    id: int
    path: str | None
    service_item_id: str
    service_media_id: str
    size_bytes: int
    resolution: str | None


class MovieResponse(MediaResponse):
    versions: list[MovieVersionResponse]


class MovieListResponse(MediaPage):
    items: list[MovieResponse]


class SeriesCopyResponse(BaseModel):
    """One Sonarr instance holding the series; a copy can be scheduled on its own."""

    arr_config_id: int
    name: str
    path: str | None
    arr_series_id: int


class SeriesResponse(MediaResponse):
    copies: list[SeriesCopyResponse] = Field(default_factory=list)


class SeriesListResponse(MediaPage):
    items: list[SeriesResponse]
