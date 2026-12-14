from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

StorageCapacityMode = Literal["auto", "include", "exclude"]


class StorageMountTarget(BaseModel):
    service_type: Literal["radarr", "sonarr"]
    service_config_id: int = Field(ge=0)
    path: str = Field(min_length=1, max_length=4096)


class StorageMountUpdate(BaseModel):
    targets: list[StorageMountTarget] = Field(min_length=1, max_length=100)
    mode: StorageCapacityMode


class StorageMountSource(BaseModel):
    """An Arr instance that reports a given mount."""

    service_type: str
    service_config_id: int
    name: str


class StorageMount(BaseModel):
    """One volume as an Arr reports it.

    ``used_bytes`` is null when the Arr reported free space without a total,
    which some remote and network mounts do.
    """

    path: str
    label: str | None = None
    total_bytes: int | None = None
    free_bytes: int | None = None
    used_bytes: int | None = None
    sources: list[StorageMountSource]
    capacity_mode: StorageCapacityMode = "auto"
    included_in_capacity: bool = True
    duplicate_of: str | None = None


class StorageInstanceUsage(BaseModel):
    service_type: str
    service_config_id: int
    name: str
    mount_count: int
    total_bytes: int
    free_bytes: int
    used_bytes: int


class StorageLibraryTotals(BaseModel):
    media_type: str
    item_count: int
    total_bytes: int


class StorageReclaimable(BaseModel):
    media_type: str
    candidate_count: int
    total_bytes: int


class StorageReclaimed(BaseModel):
    media_type: str
    action: str
    item_count: int
    total_bytes: int


class StorageResponse(BaseModel):
    mounts: list[StorageMount]
    capacity_total_bytes: int
    capacity_free_bytes: int
    capacity_used_bytes: int
    # true when at least one mount reported free space but no total, so the
    # capacity figures above are a floor rather than the whole picture
    capacity_incomplete: bool
    instances: list[StorageInstanceUsage]
    libraries: list[StorageLibraryTotals]
    library_total_bytes: int
    reclaimable: list[StorageReclaimable]
    reclaimable_total_bytes: int
    reclaimed: list[StorageReclaimed]
    reclaimed_total_bytes: int
    # one line per Arr that could not be reached; the rest of the page is still
    # accurate for whatever did answer
    errors: list[str]


GIB = 1024**3


class StoragePressureSource(BaseModel):
    service_type: Literal["local", "radarr", "sonarr"]
    service_config_id: int | None = Field(default=None, ge=0)
    path: str = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def check_source(self):
        if (self.service_type == "local") != (self.service_config_id is None):
            raise ValueError("Select a local path or an Arr instance and mount")
        return self


class StoragePressurePolicy(BaseModel):
    enabled: bool = False
    source: StoragePressureSource
    unit: Literal["gib", "percent"]
    start: float = Field(gt=0, allow_inf_nan=False)
    target: float = Field(gt=0, allow_inf_nan=False)
    review_days: int = Field(default=0, ge=0, le=3650, strict=True)
    rule_ids: list[int] = Field(max_length=100)
    library_ids: list[int] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_policy(self):
        if self.enabled and not self.rule_ids:
            raise ValueError("Select at least one cleanup rule")
        if self.target <= self.start:
            raise ValueError("Recovery target must exceed the start threshold")
        if self.unit == "percent" and self.target > 100:
            raise ValueError("Recovery target cannot exceed 100%")
        if any(i <= 0 for i in self.rule_ids + self.library_ids):
            raise ValueError("Select valid cleanup rules and libraries")
        return self
