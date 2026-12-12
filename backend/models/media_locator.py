from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field, model_validator

from backend.enums import MediaType


class MediaLocator(BaseModel):
    """Select one catalog title, regardless of its libraries or physical files."""

    # the fields of which exactly one must be set; subclasses may add more
    locator_fields: ClassVar[tuple[str, ...]] = (
        "media_id",
        "tmdb_id",
        "imdb_id",
        "tvdb_id",
        "anilist_id",
    )

    media_type: MediaType
    media_id: int | None = Field(default=None, ge=1)
    tmdb_id: int | None = Field(default=None, ge=1)
    imdb_id: str | None = Field(default=None, pattern=r"^tt[0-9]+$", max_length=20)
    tvdb_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]*$", max_length=20)
    anilist_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_media_locator(self) -> MediaLocator:
        fields = self.locator_fields
        if sum(getattr(self, field) is not None for field in fields) != 1:
            raise ValueError(
                f"Provide exactly one of {', '.join(fields[:-1])}, or {fields[-1]}"
            )
        if self.tvdb_id is not None and self.media_type is MediaType.MOVIE:
            raise ValueError("TVDB IDs are only supported for series")
        return self
