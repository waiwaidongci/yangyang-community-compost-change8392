"""Request schemas for whole-shift segmented handover.

The segment envelope accepts the canonical fields plus the common aliases used
by import tooling (``shift_code``/``part``/``observations`` ...); the domain
normaliser performs the final vocabulary resolution and validation.
"""
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.domain.contract import Parameters


class ShiftSegmentInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    # Canonical fields (the alias names are also declared so OpenAPI lists them).
    shift: str | None = Field(default=None, min_length=1, max_length=120)
    shift_code: str | None = Field(default=None, min_length=1, max_length=120)
    shift_id: str | None = Field(default=None, min_length=1, max_length=120)
    shift_name: str | None = Field(default=None, min_length=1, max_length=120)

    segment_key: str | None = Field(default=None, min_length=1, max_length=96)
    segment: str | None = Field(default=None, min_length=1, max_length=96)
    segment_id: str | None = Field(default=None, min_length=1, max_length=96)
    part: str | None = Field(default=None, min_length=1, max_length=96)
    part_key: str | None = Field(default=None, min_length=1, max_length=96)

    seq: int | None = Field(default=None, ge=0, le=10_000)
    index: int | None = Field(default=None, ge=0, le=10_000)
    order: int | None = Field(default=None, ge=0, le=10_000)

    name: str | None = Field(default=None, min_length=1, max_length=120)

    # Canonical typed rows; alias collections are passed through as raw dicts
    # and validated by the domain normaliser with the same ranges.
    rows: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=5000)
    observations: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=5000)
    readings: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=5000)
    records: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=5000)

    parameters: Parameters = Field(default_factory=Parameters)
    params: dict[str, Any] | None = None
    window_slots: int | None = Field(default=None, ge=6, le=12)


class ShiftSignatureInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    verdict: str | None = None
    decision: str | None = None
    action: str | None = None
    result: str | None = None
    note: str | None = Field(default=None, max_length=600)
    comment: str | None = Field(default=None, max_length=600)
    reason: str | None = Field(default=None, max_length=600)


class ShiftReplayInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    parameters: Parameters | None = None
    params: dict[str, Any] | None = None
    window_slots: int | None = Field(default=None, ge=6, le=12)
