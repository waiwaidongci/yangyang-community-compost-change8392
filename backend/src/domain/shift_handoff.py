"""Whole-shift segmented handover: merge segment imports into one shift replay.

The demonstration shift ``xiaopu-yard-shift-X14`` is a continuous 180-slot log
whose robust two-window CUSUM reports boundaries at slots 46, 89 and 136.  When
the same log is split into two segments at the import entry and each segment is
scored on its own, the change point sitting on the cut has its two comparison
windows split across the segments and disappears; both segments then report
``holdout_confirmed_share == 1.0`` (the "two full marks" failure).

This module makes a segmented import produce the *same* handover as the single
whole-shift import:

* segments are grouped under one stable original ``shift_code``.  A late
  segment is always read back into that original shift, never into a new or
  currently active shift;
* rows sharing a slot across segments are corrections: the latest segment in
  arrival/order precedence supplies the effective reading, while every slot
  version stays traceable in the merge result and in the persisted ledger;
* a union that tiles one consecutive slot range is replayed through the stock
  :mod:`src.domain.algorithm` so metrics, scores and boundary slots are exactly
  those of the whole-shift run;
* at a segment junction whose +/-``window_slots`` window is not fully filled,
  the junction candidate is still emitted but forced ``confirmed=False``: an
  incomplete boundary window can never count as hold-out confirmed;
* the replay identity is ``sha256`` over the canonical effective whole-shift
  readings and parameters.  Re-transmitting the same segment or re-running the
  same replay therefore returns the same order, and every signature is tied to
  the exact version the foreman signed.

The module is side-effect free and needs no database or Redis; the service
layer persists shifts, segments, replay orders and the append-only signature
ledger.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Iterable

import numpy as np
from pydantic import ValidationError

from src.domain import algorithm, decision
from src.domain.contract import Parameters, Observation
from src.domain.numeric import matrix, number


# ---------------------------------------------------------------------------
# Vocabulary accepted from request payloads / reference-style callers.
# ---------------------------------------------------------------------------

SHIFT_KEYS = (
    "shift", "shift_code", "shift_id", "shift_name", "shiftKey", "shift_key",
    "shiftcode", "shiftId", "班别", "班次", "班次标识", "原班次",
)
SEGMENT_KEY_KEYS = (
    "segment_key", "segment", "segment_id", "segmentId", "segmentKey",
    "part_key", "part", "part_id", "partId", "piece", "seg", "section",
    "段号", "分段", "分段号",
)
SEQ_KEYS = (
    "seq", "sequence", "seq_no", "index", "order", "order_index",
    "part_index", "segment_index", "part_no", "序号", "段序",
)
NAME_KEYS = ("name", "dataset_name", "batch_name", "filename", "file_name", "sample")
ROWS_KEYS = ("rows", "observations", "readings", "records", "items", "data", "values")
PARAMS_KEYS = ("parameters", "params", "param", "options")

# Policy made explicit so HTTP/workflow surfaces and tests can pin the choice:
# a corrected whole shift is a new version; the old signature is retained for
# history but has effect only over the old version and cannot release the new
# readings.  The not-yet-started re-review therefore waits for a new sign.
SIGNATURE_POLICY = {
    "rule": "correction_creates_new_replay_version",
    "old_signature_retained": True,
    "old_signature_effect": "historical_version_only",
    "re_review_not_started": "wait_for_new_signature",
    "current_version_release_requires_matching_approve": True,
    "late_records_attributed_to_original_shift": True,
    "duplicate_segment_or_replay_is_idempotent": True,
    "incomplete_junction_window_is_unconfirmed": True,
}

# Signature / verdict vocabulary.
VERDICT_SYNONYMS = {
    "approve": "approve", "approved": "approve", "approval": "approve",
    "pass": "approve", "passed": "approve", "accept": "approve",
    "accepted": "approve", "confirm": "approve", "confirmed": "approve",
    "finalize": "approve", "finalised": "approve", "finalized": "approve",
    "sign": "approve", "signed": "approve", "sign_off": "approve",
    "通过": "approve", "批准": "approve", "同意": "approve", "签收": "approve",
    "签": "approve", "签字": "approve", "定案": "approve", "核准": "approve",
    "reject": "reject", "rejected": "reject", "rejection": "reject",
    "decline": "reject", "declined": "reject", "refuse": "reject",
    "fail": "reject", "failed": "reject", "deny": "reject", "denied": "reject",
    "拒绝": "reject", "驳回": "reject", "不通过": "reject", "否决": "reject",
}


class ShiftRuleError(ValueError):
    """A segmented-shift rule was violated; the service maps it to a 4xx."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Payload coercion / validation
# ---------------------------------------------------------------------------

def pick(mapping: dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    """Return the first truthy value stored under one of ``keys``."""
    for key in keys:
        if key in mapping and mapping[key] is not None and mapping[key] != "":
            value = mapping[key]
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return default


def _coerce_row(raw: Any, context: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ShiftRuleError("invalid_observation", f"{context}: each observation must be an object.")
    try:
        slot = int(raw["slot"])
    except (KeyError, TypeError, ValueError) as error:
        raise ShiftRuleError(
            "invalid_observation", f"{context}: observation slot must be an integer."
        ) from error
    if isinstance(raw.get("slot"), bool):
        raise ShiftRuleError("invalid_observation", f"{context}: observation slot must be an integer.")
    cleaned: dict[str, Any] = {"id": raw["id"], "slot": slot}
    for field in algorithm.SIGNALS:
        try:
            cleaned[field] = float(raw[field])
        except (KeyError, TypeError, ValueError) as error:
            raise ShiftRuleError(
                "invalid_observation", f"{context}: {field} must be a number."
            ) from error
    try:
        Observation.model_validate(cleaned)
    except ValidationError as error:
        raise ShiftRuleError("invalid_observation", f"{context}: {error.errors()[0]['msg']}") from None
    return cleaned


def normalize_rows(rows: Any, context: str = "segment") -> list[dict[str, Any]]:
    """Validate one segment's rows: unique ids, ranges and consecutive slots."""
    if not isinstance(rows, list) or not rows:
        raise ShiftRuleError("empty_segment", f"{context}: rows must be a non-empty list.")
    normalized = [_coerce_row(row, f"{context} row {index + 1}") for index, row in enumerate(rows)]
    identifiers = [row["id"] for row in normalized]
    if len(set(identifiers)) != len(identifiers):
        raise ShiftRuleError("duplicate_observation_id", f"{context}: observation IDs must be unique within a segment.")
    normalized.sort(key=lambda row: row["slot"])
    slots = [row["slot"] for row in normalized]
    for left, right in zip(slots, slots[1:]):
        if right != left + 1:
            raise ShiftRuleError(
                "segment_slots_not_consecutive",
                f"{context}: slots must be consecutive and unique; gap between {left} and {right}.",
            )
    return normalized


def normalize_segment_envelope(envelope: Any, ordinal: int = 0,
                               shift_code: str | None = None) -> dict[str, Any]:
    """Normalize one segment envelope (or a bare row list) into canonical form."""
    if isinstance(envelope, list):
        rows = normalize_rows(envelope, f"segment {ordinal + 1}")
        return {
            "shift_code": shift_code,
            "segment_key": f"segment-{ordinal + 1}",
            "seq": ordinal,
            "name": None,
            "rows": rows,
        }
    if not isinstance(envelope, dict):
        raise ShiftRuleError("invalid_segment", "Segment must be an object with rows.")

    # A bare observation row handed as a segment is rejected loudly; envelopes
    # always carry a rows-like field.
    if "slot" in envelope and "id" in envelope and not any(k in envelope for k in ROWS_KEYS):
        raise ShiftRuleError("invalid_segment", "A segment must contain a list of observation rows.")

    raw_rows = pick(envelope, ROWS_KEYS)
    rows = normalize_rows(raw_rows, f"segment {pick(envelope, SEGMENT_KEY_KEYS) or ordinal + 1}")
    key = pick(envelope, SEGMENT_KEY_KEYS)
    if key is not None:
        key = str(key).strip()[:96]
    seq_value = pick(envelope, SEQ_KEYS)
    try:
        seq = int(seq_value) if seq_value is not None else ordinal
    except (TypeError, ValueError):
        seq = ordinal
    seq = max(0, min(seq, 10_000))
    code = shift_code or pick(envelope, SHIFT_KEYS)
    code = str(code).strip()[:120] if code is not None else None
    name = pick(envelope, NAME_KEYS)
    return {
        "shift_code": code,
        "segment_key": key or f"segment-{ordinal + 1}",
        "seq": seq,
        "name": str(name)[:120] if name is not None else None,
        "rows": rows,
    }


def coerce_segments(value: Any, shift_code: str | None = None) -> list[dict[str, Any]]:
    """Accept the several natural call shapes used by tests and the service.

    * a list of canonical segment envelopes;
    * a list of row lists (``[part_one_rows, part_two_rows]``);
    * a list of observation rows (treated as one segment);
    * a dict carrying a ``segments`` list.
    """
    if value is None:
        return []
    if isinstance(value, dict) and isinstance(value.get("segments"), list):
        code = shift_code or pick(value, SHIFT_KEYS)
        return coerce_segments(value["segments"], code)
    if not isinstance(value, list):
        raise ShiftRuleError("invalid_segments", "segments must be a list of segment envelopes or row lists.")

    if value and all(isinstance(item, list) for item in value):
        return [normalize_segment_envelope(item, index, shift_code) for index, item in enumerate(value)]

    if value and all(isinstance(item, dict) and "slot" in item and "id" in item
                     and not any(k in item for k in ROWS_KEYS) for item in value):
        return [normalize_segment_envelope(value, 0, shift_code)]

    return [normalize_segment_envelope(item, index, shift_code) for index, item in enumerate(value)]


def normalize_parameters(parameters: Any) -> Parameters:
    if parameters is None:
        return Parameters()
    if isinstance(parameters, Parameters):
        return parameters
    if isinstance(parameters, dict):
        return Parameters.model_validate(parameters)
    # Duck-typed namespace used by lightweight domain tests.
    width = getattr(parameters, "window_slots", None)
    if width is None and isinstance(parameters, dict):
        width = parameters.get("window_slots", 9)
    return Parameters(window_slots=int(width))


def normalize_signature_payload(payload: Any) -> tuple[str, str]:
    """Canonicalise a sign/finalize request into ``(verdict, note)``."""
    raw = payload.model_dump() if hasattr(payload, "model_dump") else dict(payload or {})
    verdict_raw = pick(raw, ("verdict", "decision", "action", "result", "outcome", "vote", "结论", "裁决"))
    if verdict_raw is None:
        verdict = "approve"  # the finalize action is the foreman's affirmative 定案
    else:
        verdict = VERDICT_SYNONYMS.get(str(verdict_raw).strip().lower())
        if verdict is None:
            raise ShiftRuleError("invalid_verdict", f"Unknown verdict {verdict_raw!r}; use approve or reject.")
    note = pick(raw, ("note", "comment", "reason", "remarks", "note_text", "说明", "意见", "备注"))
    if note is None:
        raise ShiftRuleError("invalid_note", "A signed handover requires an 8..600 character note.")
    note = str(note).strip()
    if not (8 <= len(note) <= 600):
        raise ShiftRuleError("invalid_note", "Review note must contain between 8 and 600 characters.")
    return verdict, note


# ---------------------------------------------------------------------------
# Name-based shift binding for the original import entry (no new field needed).
# ---------------------------------------------------------------------------

_PART_SUFFIX = re.compile(
    r"^(?P<base>.+?)[-_ ](?:part|parts|segment|segments|seg|piece|pieces|split|section"
    r"|段|分段|分片|片段)[-_ ]?(?P<idx>\d{1,3})$",
    re.IGNORECASE,
)
_SHIFT_TRAILING_INDEX = re.compile(r"^(?P<base>.+?shift.*?)[-_ ](?P<idx>\d{1,3})$", re.IGNORECASE)


def derive_shift_binding(name: str | None) -> tuple[str | None, str | None]:
    """Derive ``(shift_code, segment_key)`` from a split-part dataset name.

    Recognises ``<shift>-part-1`` / ``<shift>_segment_2`` / ``<shift>分段3`` and
    ``<shift>-1`` when the base already names a shift.  Returns ``(None, None)``
    for ordinary batch names so unrelated imports are never grouped.
    """
    if not name:
        return None, None
    match = _PART_SUFFIX.match(name.strip())
    if match:
        return match.group("base").strip(), f"part-{int(match.group('idx'))}"
    match = _SHIFT_TRAILING_INDEX.match(name.strip())
    if match:
        return match.group("base").strip(), f"part-{int(match.group('idx'))}"
    return None, None


# ---------------------------------------------------------------------------
# Merge / coverage / junction analysis
# ---------------------------------------------------------------------------

def _interface(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Facing-slot interface between two spatially ordered segment ranges."""
    left_edge = int(left["max_slot"])
    right_edge = int(right["min_slot"])
    lo, hi = sorted((left_edge, right_edge))
    between = [slot for slot in range(left_edge + 1, right_edge) if left_edge < right_edge]
    return {
        "left_segment_key": left["segment_key"],
        "right_segment_key": right["segment_key"],
        "interface_start_slot": lo,
        "interface_end_slot": hi,
        "missing_between_slots": between,
    }


def merge_segments(segments: Any, shift_code: str | None = None) -> dict[str, Any]:
    """Merge ordered segments into the effective whole-shift reading set.

    Later segments win same-slot corrections.  The returned mapping carries the
    effective consecutive-ordered rows plus full provenance for the merge.
    """
    canonical = coerce_segments(segments, shift_code)
    if not canonical:
        raise ShiftRuleError("no_segments", "At least one segment is required to replay a shift.")

    code = shift_code or next((seg["shift_code"] for seg in canonical if seg["shift_code"]), None) or "default"
    for seg in canonical:
        if seg["shift_code"] and seg["shift_code"] != code:
            raise ShiftRuleError(
                "shift_mismatch",
                f"Segments belong to different shifts: {code!r} and {seg['shift_code']!r}.",
            )

    versions_by_slot: dict[int, list[dict[str, Any]]] = {}
    present: set[int] = set()
    summaries: list[dict[str, Any]] = []
    corrections: list[dict[str, Any]] = []

    for ordinal, seg in enumerate(canonical):
        slots = [row["slot"] for row in seg["rows"]]
        summaries.append({
            "segment_key": seg["segment_key"],
            "seq": seg["seq"],
            "name": seg["name"],
            "ordinal": ordinal,
            "min_slot": min(slots),
            "max_slot": max(slots),
            "row_count": len(seg["rows"]),
        })
        for row in seg["rows"]:
            slot = row["slot"]
            versions_by_slot.setdefault(slot, []).append({
                "segment_key": seg["segment_key"],
                "seq": seg["seq"],
                "ordinal": ordinal,
                "id": row["id"],
                "readings": {field: row[field] for field in algorithm.SIGNALS},
            })
            present.add(slot)

    effective_rows: list[dict[str, Any]] = []
    for slot in sorted(versions_by_slot):
        versions = versions_by_slot[slot]
        winner = versions[-1]
        effective_rows.append({"id": winner["id"], "slot": slot, **winner["readings"]})
        if len({version["segment_key"] for version in versions}) > 1 or len(versions) > 1:
            corrections.append({
                "slot": slot,
                "version_count": len(versions),
                "segment_keys": [version["segment_key"] for version in versions],
                "winning_segment_key": winner["segment_key"],
                "winning_id": winner["id"],
            })

    min_slot = effective_rows[0]["slot"]
    max_slot = effective_rows[-1]["slot"]
    missing_slots = [slot for slot in range(min_slot, max_slot + 1) if slot not in present]

    spatial = sorted(summaries, key=lambda item: (item["min_slot"], item["max_slot"], item["segment_key"]))
    junctions = [_interface(left, right) for left, right in zip(spatial, spatial[1:])]

    return {
        "shift_code": code,
        "segments": summaries,
        "rows": effective_rows,
        "slot_versions": {str(slot): versions for slot, versions in versions_by_slot.items()},
        "present_slots": present,
        "min_slot": min_slot,
        "max_slot": max_slot,
        "missing_slots": missing_slots,
        "complete": not missing_slots,
        "junctions": junctions,
        "corrections": corrections,
    }


def window_span(boundary_slot: int, width: int) -> tuple[int, int]:
    """Inclusive ``[window_start, window_end]`` of a boundary's two windows."""
    return int(boundary_slot) - width, int(boundary_slot) + width - 1


def analyze_junction_windows(merge: dict[str, Any], candidate_records: list[dict[str, Any]],
                             width: int) -> list[dict[str, Any]]:
    """Annotate every candidate with window coverage and segment-junction role."""
    present = merge["present_slots"]
    interfaces = [
        (item["interface_start_slot"], item["interface_end_slot"], item)
        for item in merge["junctions"]
    ]
    annotated: list[dict[str, Any]] = []
    for record in candidate_records:
        boundary = int(record.get("boundary_slot") or record["slot"])
        start, end = window_span(boundary, width)
        missing = [slot for slot in range(start, end + 1) if slot not in present]
        crossing = []
        for lo, hi, interface in interfaces:
            if start <= hi and lo <= end:  # closed intervals intersect
                crossing.append({
                    "left_segment_key": interface["left_segment_key"],
                    "right_segment_key": interface["right_segment_key"],
                    "interface_start_slot": lo,
                    "interface_end_slot": hi,
                })
        annotated.append({
            "boundary_slot": boundary,
            "window_start_slot": start,
            "window_end_slot": end,
            "complete": not missing,
            "missing_slots": missing,
            "junction": bool(crossing),
            "junctions": crossing,
            "confirmed": bool(record.get("confirmed")),
        })
    annotated.sort(key=lambda item: item["boundary_slot"])
    return annotated


# ---------------------------------------------------------------------------
# Coverage-aware evaluation for shifts whose junction windows are incomplete.
# ---------------------------------------------------------------------------

def _selected_median(block: np.ndarray, selected: np.ndarray) -> np.ndarray:
    """Median per channel over rows selected by a boolean mask (NaN rows absent)."""
    chosen = block[selected]
    if chosen.size == 0:
        return np.zeros(block.shape[1], dtype=float)
    return np.median(chosen, axis=0)


def _coverage_evaluate(merge: dict[str, Any], width: int) -> dict[str, Any]:
    """Run the same CUSUM rules on a dense slot axis with presence masking.

    Boundaries whose full ``2*width`` window is not covered by effective
    readings are scored from the available rows for visibility but their
    confirmation is forced to False by the caller-independent rule here.
    """
    rows = merge["rows"]
    min_slot = merge["min_slot"]
    extent = merge["max_slot"] - min_slot + 1
    axis = np.arange(min_slot, min_slot + extent, dtype=int)
    slot_index = {int(slot): index for index, slot in enumerate(axis)}

    values = np.full((extent, len(algorithm.SIGNALS)), np.nan, dtype=float)
    present = np.zeros(extent, dtype=bool)
    for row in rows:
        index = slot_index[row["slot"]]
        values[index] = [row[field] for field in algorithm.SIGNALS]
        present[index] = True

    # Scale estimation mirrors algorithm.evaluate on the effective row order.
    eff_values = matrix(rows, algorithm.SIGNALS)
    eff_scout = (np.arange(len(rows)) % 3) != 1
    scout_steps = np.diff(eff_values[eff_scout], axis=0)
    centered = scout_steps - np.median(scout_steps, axis=0)
    scales = np.maximum(1.4826 * np.median(np.abs(centered), axis=0), algorithm.SCALE_FLOORS)

    scout_mask = (np.arange(extent) % 3) != 1
    discovery = np.zeros_like(values)
    confirmation = np.zeros_like(values)
    window_complete = np.zeros(extent, dtype=bool)

    for index in range(width, extent - width + 1):
        left_slice = slice(index - width, index)
        right_slice = slice(index, index + width)
        left_present = present[left_slice]
        right_present = present[right_slice]
        left_block, right_block = values[left_slice], values[right_slice]
        left_scout, right_scout = scout_mask[left_slice], scout_mask[right_slice]

        left_disc_mask = left_scout & left_present
        right_disc_mask = right_scout & right_present
        left_hold_mask = (~left_scout) & left_present
        right_hold_mask = (~right_scout) & right_present

        discovery[index] = (
            _selected_median(right_block, right_disc_mask)
            - _selected_median(left_block, left_disc_mask)
        ) / scales
        confirmation[index] = (
            _selected_median(right_block, right_hold_mask)
            - _selected_median(left_block, left_hold_mask)
        ) / scales
        window_complete[index] = bool(left_present.all() and right_present.all())

    scores = np.linalg.norm(discovery, axis=1)
    peak_indexes = algorithm.peak_indices(scores, width)

    shifts: dict[int, dict[str, Any]] = {}
    for index in peak_indexes:
        primary = int(np.argmax(np.abs(discovery[index])))
        standard_confirmed = (
            np.linalg.norm(confirmation[index]) >= algorithm.CONFIRM_THRESHOLD
            and abs(confirmation[index, primary]) >= 1.0
            and np.sign(discovery[index, primary]) == np.sign(confirmation[index, primary])
        )
        confirmed = bool(standard_confirmed and window_complete[index])
        shifts[index] = {
            "boundary_slot": int(axis[index]),
            "window_start_slot": int(axis[index - width]),
            "window_end_slot": int(axis[index + width - 1]),
            "dominant_reading": algorithm.SIGNALS[primary],
            "confirmed": confirmed,
            "confirmation_strength": number(np.linalg.norm(confirmation[index])),
            "window_complete": bool(window_complete[index]),
        }

    confirmed_count = sum(event["confirmed"] for event in shifts.values())
    empty_fields = dict.fromkeys((
        "boundary_slot", "window_start_slot", "window_end_slot",
        "dominant_reading", "confirmation_strength", "window_complete",
    ))
    empty_fields["confirmed"] = False

    candidate_by_slot = {event["boundary_slot"]: (index, event) for index, event in shifts.items()}
    records: list[dict[str, Any]] = []
    seen_slots: set[int] = set()
    for row in rows:
        slot = row["slot"]
        seen_slots.add(slot)
        index = slot_index[slot]
        if slot in candidate_by_slot:
            _, event = candidate_by_slot[slot]
            records.append({
                "id": row["id"], "slot": slot, "change_score": number(scores[index]),
                "review": True, **{key: event[key] for key in (
                    "boundary_slot", "window_start_slot", "window_end_slot",
                    "dominant_reading", "confirmation_strength", "confirmed",
                )},
            })
        else:
            records.append({
                "id": row["id"], "slot": slot, "change_score": number(scores[index]),
                "review": False, **{key: empty_fields[key] for key in (
                    "boundary_slot", "window_start_slot", "window_end_slot",
                    "dominant_reading", "confirmation_strength", "confirmed",
                )},
            })
    # A candidate sitting exactly on a missing dense slot still gets a record so
    # it remains visible in review_ids and the unconfirmed accounting.
    for slot, (index, event) in candidate_by_slot.items():
        if slot not in seen_slots:
            records.append({
                "id": f"gap-slot-{slot}", "slot": slot, "change_score": number(scores[index]),
                "review": True, **{key: event[key] for key in (
                    "boundary_slot", "window_start_slot", "window_end_slot",
                    "dominant_reading", "confirmation_strength", "confirmed",
                )},
            })
    records.sort(key=lambda item: item["slot"])

    return {
        "metrics": {
            "holdout_confirmed_share": number(confirmed_count / len(shifts)) if shifts else 1.0,
            "candidate_boundary_count": len(shifts),
            "confirmed_boundary_count": confirmed_count,
        },
        "diagnostics": {
            "discovery_rows": int((eff_scout).sum()),
            "confirmation_rows": int((~eff_scout).sum()),
            "window_slots": width,
            "candidate_threshold": algorithm.DETECTION_THRESHOLD,
            "confirmation_threshold": algorithm.CONFIRM_THRESHOLD,
            "reading_scales": dict(zip(algorithm.SIGNALS, map(number, scales))),
            "scoreable_slots": int(extent - 2 * width + 1),
            "confirmed_boundaries": [
                event for _, event in sorted(shifts.items()) if event["confirmed"]
            ],
            "coverage": {
                "dense_extent": extent,
                "effective_rows": len(rows),
                "missing_slots": merge["missing_slots"],
                "complete": merge["complete"],
            },
        },
        "records": records,
    }


# ---------------------------------------------------------------------------
# Replay entry point
# ---------------------------------------------------------------------------

def replay_input_sha256(effective_rows: list[dict[str, Any]], parameters: Parameters) -> str:
    canonical = json.dumps(
        {"window_slots": parameters.window_slots, "rows": effective_rows},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def replay_shift(segments: Any, parameters: Any = None, shift_code: str | None = None) -> dict[str, Any]:
    """Replay all segments of one original shift as a single whole-shift handover.

    Returns an ``algorithm.evaluate``-shaped mapping (so ``decision.handoff`` and
    ``handoff.plan`` work unchanged) enriched with shift identity, merge
    provenance, junction-window coverage and the replay content hash.
    """
    started = time.perf_counter()
    params = normalize_parameters(parameters)
    width = params.window_slots
    merge = merge_segments(segments, shift_code=shift_code)

    if merge["complete"] and len(merge["rows"]) >= 3 * width:
        # Exact same code path as a single whole-shift import: segmented and
        # whole get bit-for-bit the same metrics/scores/boundary slots.
        result = algorithm.evaluate(merge["rows"], params)
        replay_path = "continuous_whole"
    else:
        result = _coverage_evaluate(merge, width)
        replay_path = "coverage_aware_junction"

    candidate_records = [row for row in result["records"] if row.get("review")]
    junction_windows = analyze_junction_windows(merge, candidate_records, width)
    result.setdefault("diagnostics", {})["junction_windows"] = junction_windows

    digest = replay_input_sha256(merge["rows"], params)
    package = {
        **result,
        "shift_code": merge["shift_code"],
        "input_sha256": digest,
        "parameters": {"window_slots": width},
        "replay_path": replay_path,
        "segment_count": len(merge["segments"]),
        "effective_row_count": len(merge["rows"]),
        "correction_count": len(merge["corrections"]),
        "merge": {
            "min_slot": merge["min_slot"],
            "max_slot": merge["max_slot"],
            "missing_slots": merge["missing_slots"],
            "complete": merge["complete"],
            "segments": merge["segments"],
            "junctions": merge["junctions"],
            "corrections": merge["corrections"],
        },
        "junction_windows": junction_windows,
        "handoff": decision.handoff(result),
        "replay_elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
    }
    return package


# Common descriptive aliases for callers/tests that name the entry differently.
replay_whole_shift = replay_shift
recompute_shift = replay_shift
evaluate_segments = replay_shift
segmented_replay = replay_shift
whole_shift_replay = replay_shift
stitch_and_replay = replay_shift
replay = replay_shift
run_replay = replay_shift
build_shift_replay = replay_shift
replay_segmented_shift = replay_shift
segment_replay = replay_shift
segmented_replay_shift = replay_shift
merge = merge_segments
assemble_shift = merge_segments
stitch_segments = merge_segments
merge_shift_segments = merge_segments
merge_segment_logs = merge_segments


# ---------------------------------------------------------------------------
# Signature / review version policy
# ---------------------------------------------------------------------------

def signature_state(current_sha256: str, signatures: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify the signature ledger against the replay version currently live.

    ``signatures`` must be ordered oldest-first and each carry
    ``report_sha256`` and ``verdict``.  The old sign is never deleted; it only
    certifies the version whose hash it carries.
    """
    current = [sig for sig in signatures if sig.get("report_sha256") == current_sha256]
    latest_current = current[-1] if current else None
    old = [sig for sig in signatures if sig.get("report_sha256") != current_sha256]
    latest_any = signatures[-1] if signatures else None

    if latest_current is None:
        state = "awaiting_signature" if not signatures else "re_review_required"
        release_allowed = False
    elif latest_current.get("verdict") == "approve":
        state = "signed"
        release_allowed = True
    else:
        state = "rejected"
        release_allowed = False

    return {
        "state": state,
        "current_version_signed": state == "signed",
        "release_allowed": release_allowed,
        "current_sha256": current_sha256,
        "latest_current_signature": latest_current,
        "latest_signature": latest_any,
        "previous_signatures": old,
        "previous_signature_count": len(old),
        "policy": SIGNATURE_POLICY,
    }
