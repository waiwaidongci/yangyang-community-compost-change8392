from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from src.domain.contract import Observation


class DatasetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    rows: list[Observation] = Field(min_length=1, max_length=5000)
    # Optional whole-shift segmented handover binding.  The same association is
    # derived from part-suffixed names (e.g. "<shift>-part-1") when omitted.
    shift: str | None = Field(
        default=None, min_length=1, max_length=120,
        validation_alias=AliasChoices("shift", "shift_code", "shift_id", "shift_name"),
    )
    segment_key: str | None = Field(
        default=None, min_length=1, max_length=96,
        validation_alias=AliasChoices("segment_key", "segment", "part_key", "part"),
    )
    seq: int | None = Field(default=None, ge=0, le=10_000, validation_alias=AliasChoices("seq", "index"))


class DatasetItem(BaseModel):
    id: UUID
    name: str
    checksum: str
    row_count: int
    created_at: datetime


class DatasetDetail(DatasetItem):
    preview: list[dict[str, Any]]
