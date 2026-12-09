"""Orchestration for whole-shift segmented handover.

The service ties the pure :mod:`src.domain.shift_handoff` rules to PostgreSQL:
segment upsert (idempotent per ``(shift, segment_key)``), whole-shift replay
orders (idempotent per merged content hash), the append-only signature ledger
and the foreman publication / window planning views.
"""
import hashlib
import json
import logging
from typing import Any

from src.database import pool
from src.domain import handoff as window_plan
from src.domain.shift_handoff import (
    ShiftRuleError,
    derive_shift_binding,
    normalize_parameters,
    normalize_segment_envelope,
    normalize_signature_payload,
    pick,
    replay_shift,
    signature_state,
)
from src.errors import Problem
from src.models import audit, shift_handovers as store

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Envelope handling
# ---------------------------------------------------------------------------

def _checksum(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def envelope_from_input(data: Any) -> dict[str, Any]:
    """Resolve a loose ``ShiftSegmentInput`` (or dict) into a canonical envelope."""
    raw = data.model_dump() if hasattr(data, "model_dump") else dict(data or {})

    shift_code = pick(raw, ("shift", "shift_code", "shift_id", "shift_name", "shiftKey",
                            "shift_key", "shiftcode", "shiftId", "班别", "班次",
                            "班次标识", "原班次"))
    raw_rows = pick(raw, ("rows", "observations", "readings", "records", "items",
                          "data", "values"))
    if raw_rows is None:
        raise Problem(422, "invalid_observations", "Segment payload must include observation rows.")

    # Validate/coerce through the domain contract first (ranges, ids, slots).
    try:
        segment = normalize_segment_envelope(
            {"rows": raw_rows,
             "segment_key": pick(raw, ("segment_key", "segment", "segment_id", "segmentId",
                                        "segmentKey", "part_key", "part", "part_id", "piece",
                                        "seg", "section", "段号", "分段", "分段号")),
             "seq": pick(raw, ("seq", "sequence", "seq_no", "index", "order", "order_index",
                               "part_index", "segment_index", "part_no", "序号", "段序")),
             "name": pick(raw, ("name", "dataset_name", "batch_name", "filename",
                                "file_name", "sample"))},
            ordinal=0, shift_code=str(shift_code) if shift_code is not None else None,
        )
    except ShiftRuleError as error:
        raise Problem(422, error.code, error.detail) from None

    if not segment["shift_code"]:
        # Last resort: a part-suffixed name identifies the original shift.
        derived_code, derived_key = derive_shift_binding(segment.get("name"))
        if derived_code:
            segment["shift_code"] = derived_code
            if not raw.get("segment_key") and not raw.get("segment") and not raw.get("part"):
                segment["segment_key"] = derived_key or segment["segment_key"]
    if not segment["shift_code"]:
        raise Problem(422, "shift_required",
                      "A segment must name its original shift (shift/shift_code) "
                      "or use a part-suffixed batch name such as '<shift>-part-1'.")

    # Stable segment identity for re-transmission idempotency.
    client_key = pick(raw, ("segment_key", "segment", "segment_id", "part_key", "part",
                            "segmentKey", "segmentId"))
    if client_key is None and segment.get("name"):
        segment["segment_key"] = str(segment["name"])[:96]
    elif client_key is None:
        segment["segment_key"] = f"seg-{_checksum(segment['rows'])[:16]}"

    params = data.parameters if hasattr(data, "parameters") and data.parameters is not None else None
    params_alias = raw.get("params")
    window = raw.get("window_slots")
    try:
        if window is not None:
            parameters = normalize_parameters({"window_slots": int(window)})
        elif isinstance(params_alias, dict) and params_alias:
            parameters = normalize_parameters(params_alias)
        elif params is not None:
            # Already a validated contract.Parameters instance from the schema.
            parameters = normalize_parameters(params)
        else:
            parameters = normalize_parameters({})
    except Exception as error:  # pydantic ValidationError -> 422
        raise Problem(422, "invalid_parameters", str(error)[:300]) from None

    segment["checksum"] = _checksum(segment["rows"])
    segment["row_count"] = len(segment["rows"])
    segment["parameters"] = parameters.model_dump()
    return segment


# ---------------------------------------------------------------------------
# Bundle assembly
# ---------------------------------------------------------------------------

def _segment_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in (
        "id", "shift_id", "segment_key", "seq", "name", "dataset_id", "source",
        "checksum", "row_count", "revision", "created_by", "created_at", "updated_at",
    )}


def _replay_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in (
        "id", "shift_id", "code", "version", "input_sha256", "parameters",
        "segment_count", "effective_row_count", "correction_count", "complete",
        "replay_path", "trigger", "request_key", "created_by", "created_at",
    )}


def bundle(conn, shift_id: Any) -> dict[str, Any]:
    shift = store.get_shift(conn, shift_id)
    if shift is None:
        raise Problem(404, "shift_missing", "Shift was not found.")
    segments = store.list_segment_summaries(conn, shift_id)
    replay_rows = store.list_replays(conn, shift_id)
    current = store.get_replay(conn, shift["current_replay_id"]) if shift["current_replay_id"] else (
        replay_rows[-1] if replay_rows else None
    )
    signatures = store.list_signatures(conn, shift_id)
    state = signature_state(current["input_sha256"], signatures) if current else None
    return {
        "shift_code": shift["shift_code"],
        "state": shift["state"],
        "shift": shift,
        "segments": [_segment_summary(row) for row in segments],
        "replays": [_replay_summary(row) for row in reversed(replay_rows)],
        "current_replay": current,
        "current_report": current["report"] if current else None,
        "signatures": signatures,
        "signature_state": state,
        "policy": state["policy"] if state else None,
    }


def _shift_state_for(sign_state: str) -> str:
    return {
        "signed": "signed",
        "rejected": "rejected",
        "awaiting_signature": "pending_signature",
        "re_review_required": "pending_signature",
    }.get(sign_state, "pending_signature")


# ---------------------------------------------------------------------------
# Segment ingestion + replay
# ---------------------------------------------------------------------------

def ingest_canonical(segment: dict[str, Any], actor_id: str, *,
                     source: str = "shift_api", dataset_id=None,
                     idem_key: str | None = None) -> tuple[dict[str, Any], bool, bool]:
    """Upsert one segment, replay the whole shift, persist the version order."""
    shift_code = segment["shift_code"]
    parameters = normalize_parameters(segment.get("parameters"))

    with pool.connection() as conn:
        store.upsert_shift(conn, shift_code, actor_id, title=shift_code)
        shift = store.lock_shift_by_code(conn, shift_code)
        if shift is None:  # pragma: no cover - upsert just created it
            raise Problem(500, "shift_store_error", "Shift row unavailable after upsert.")

        existing = store.lock_segment(conn, shift["id"], segment["segment_key"])
        created_segment = existing is None
        revised = False
        if existing is None:
            store.insert_segment(conn, shift["id"], segment, actor_id,
                                 source=source, dataset_id=dataset_id)
        elif existing["checksum"] != segment["checksum"]:
            # Same segment key with corrected content: preserve the old payload
            # in the revision ledger and advance the current segment.
            store.archive_revision(conn, existing, actor_id)
            store.update_segment(conn, existing["id"], segment, revise=True,
                                 actor_id=actor_id, dataset_id=dataset_id)
            revised = True
        else:
            store.update_segment(conn, existing["id"], segment, revise=False,
                                 actor_id=actor_id, dataset_id=dataset_id)

        segment_rows = [
            {"segment_key": row["segment_key"], "seq": row["seq"], "rows": row["rows"]}
            for row in store.list_segments(conn, shift["id"])
        ]
        try:
            package = replay_shift(segment_rows, parameters, shift_code=shift_code)
        except ShiftRuleError as error:
            raise Problem(422, error.code, error.detail) from None
        except ValueError as error:
            raise Problem(422, "invalid_observations", str(error)[:300]) from None

        replay, created_replay = store.insert_replay(
            conn, shift["id"], package, actor_id=actor_id,
            trigger="segment_ingest", request_key=idem_key,
        )
        signatures = store.list_signatures(conn, shift["id"])
        state = signature_state(replay["input_sha256"], signatures)
        store.set_current_replay(conn, shift["id"], replay["id"],
                                  _shift_state_for(state["state"]))
        audit.record(
            conn, actor_id, "shift.segment_ingested", shift["id"],
            {
                "shift_code": shift_code, "segment_key": segment["segment_key"],
                "created_segment": created_segment, "revised_segment": revised,
                "rows": segment["row_count"], "replay_version": replay["version"],
                "replay_created": created_replay, "content_sha256": package["input_sha256"],
            },
        )
        result_bundle = bundle(conn, shift["id"])

    return result_bundle, created_segment, created_replay


def ingest_segment(data: Any, actor_id: str, idem_key: str | None = None):
    segment = envelope_from_input(data)
    return ingest_canonical(segment, actor_id, source="shift_api", idem_key=idem_key)


def attach_dataset_segment(*, data: Any, item: dict[str, Any], rows: list[dict[str, Any]],
                           checksum: str, actor_id: str) -> None:
    """Register a classic ``POST /compost-station-shift-log`` batch as a segment.

    Activated by an explicit ``shift`` field on the import or by a part-suffixed
    name (``<shift>-part-1``).  Failures are logged but never hide the dataset
    that was already imported.
    """
    try:
        explicit_code = getattr(data, "shift", None)
        code = str(explicit_code).strip() if explicit_code else None
        client_key = getattr(data, "segment_key", None)
        seq = getattr(data, "seq", None)
        if not code:
            code, derived_key = derive_shift_binding(item["name"])
            client_key = client_key or derived_key
        if not code:
            return
        segment = {
            "shift_code": code[:120],
            "segment_key": str(client_key or item["name"])[:96],
            "seq": int(seq) if seq is not None else 0,
            "name": item["name"],
            "checksum": checksum,
            "row_count": len(rows),
            "rows": rows,
            "parameters": {"window_slots": 9},
        }
        ingest_canonical(segment, actor_id, source="dataset_import", dataset_id=item["id"])
    except Exception:  # noqa: BLE001 - the dataset import itself must succeed
        logger.exception("Failed to attach dataset %s to a shift segment", item.get("id"))


# ---------------------------------------------------------------------------
# Explicit replay / queries
# ---------------------------------------------------------------------------

def replay(shift_code: str, actor_id: str, idem_key: str | None = None):
    with pool.connection() as conn:
        shift = store.lock_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        if idem_key:
            cached = store.get_replay_by_request_key(conn, shift["id"], idem_key)
            if cached is not None:
                audit.record(conn, actor_id, "shift.replay_idempotent", shift["id"],
                              {"request_key": idem_key, "replay_version": cached["version"]})
                return bundle(conn, shift["id"]), False
        segment_rows = [
            {"segment_key": row["segment_key"], "seq": row["seq"], "rows": row["rows"]}
            for row in store.list_segments(conn, shift["id"])
        ]
        if not segment_rows:
            raise Problem(409, "shift_has_no_segments", "Shift has no imported segments yet.")
        parameters = normalize_parameters(shift["parameters"])
        try:
            package = replay_shift(segment_rows, parameters, shift_code=shift_code)
        except ShiftRuleError as error:
            raise Problem(422, error.code, error.detail) from None
        except ValueError as error:
            raise Problem(422, "invalid_observations", str(error)[:300]) from None
        replay_row, created = store.insert_replay(
            conn, shift["id"], package, actor_id=actor_id,
            trigger="manual", request_key=idem_key,
        )
        signatures = store.list_signatures(conn, shift["id"])
        state = signature_state(replay_row["input_sha256"], signatures)
        store.set_current_replay(conn, shift["id"], replay_row["id"],
                                  _shift_state_for(state["state"]))
        audit.record(conn, actor_id, "shift.replayed", shift["id"],
                     {"replay_version": replay_row["version"], "replay_created": created,
                      "content_sha256": package["input_sha256"]})
        result = bundle(conn, shift["id"])
    return result, created


def detail(shift_code: str) -> dict[str, Any]:
    with pool.connection() as conn:
        shift = store.get_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        return bundle(conn, shift["id"])


def list_shifts(limit: int, offset: int) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        return store.list_shifts(conn, limit, offset)


def list_segments(shift_code: str) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        shift = store.get_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        return store.list_segment_summaries(conn, shift["id"])


def list_signatures(shift_code: str) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        shift = store.get_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        return store.list_signatures(conn, shift["id"])


# ---------------------------------------------------------------------------
# Foreman signature / final decision
# ---------------------------------------------------------------------------

def sign(shift_code: str, data: Any, actor_id: str) -> dict[str, Any]:
    try:
        verdict, note = normalize_signature_payload(data)
    except ShiftRuleError as error:
        raise Problem(422, error.code, error.detail) from None

    with pool.connection() as conn:
        shift = store.lock_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        current = store.get_replay(conn, shift["current_replay_id"]) if shift["current_replay_id"] else None
        if current is None:
            raise Problem(409, "shift_has_no_replay", "Replay the shift before recording a signature.")

        report = current["report"] or {}
        if verdict == "approve" and not report.get("handoff", {}).get("eligible"):
            raise Problem(409, "gate_not_met",
                          "The whole-shift holdout confirmation share did not meet the handoff rule.")

        identical = store.find_identical_signature(
            conn, current["id"], actor_id, verdict, note
        )
        if identical is not None:
            audit.record(conn, actor_id, "shift.signature_replayed", shift["id"],
                         {"signature_id": identical["id"], "replay_version": current["version"]})
            result_bundle = bundle(conn, shift["id"])
            return {"signature": identical, "signature_created": False, **result_bundle}

        signature = store.append_signature(conn, shift["id"], current, actor_id, verdict, note)
        signatures = store.list_signatures(conn, shift["id"])
        state = signature_state(current["input_sha256"], signatures)
        store.set_current_replay(conn, shift["id"], current["id"],
                                 _shift_state_for(state["state"]))
        audit.record(conn, actor_id, "shift.signature_recorded", shift["id"],
                     {"signature_id": signature["id"], "replay_version": current["version"],
                      "verdict": verdict, "content_sha256": current["input_sha256"]})
        result_bundle = bundle(conn, shift["id"])
    return {"signature": signature, "signature_created": True, **result_bundle}


# ---------------------------------------------------------------------------
# Release / window plan / CSV
# ---------------------------------------------------------------------------

def _current_publication(conn, shift_code: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    shift = store.get_shift_by_code(conn, shift_code)
    if shift is None:
        raise Problem(404, "shift_missing", "Shift was not found.")
    current = store.get_replay(conn, shift["current_replay_id"]) if shift["current_replay_id"] else None
    if current is None:
        raise Problem(409, "shift_has_no_replay", "The shift has no whole-shift replay yet.")
    signatures = store.list_signatures(conn, shift["id"])
    state = signature_state(current["input_sha256"], signatures)
    if not state["release_allowed"]:
        if state["state"] == "rejected":
            raise Problem(409, "release_rejected",
                          "The foreman rejected the current whole-shift version; release is closed.")
        raise Problem(
            409, "release_not_signed",
            "The current corrected whole-shift version has no matching foreman signature. "
            "Old signatures certify earlier readings only and remain on the signature ledger; "
            "the re-review must wait for a new sign on this version.",
        )
    latest = state["latest_current_signature"]
    return shift, current, latest


def publication(shift_code: str) -> dict[str, Any]:
    with pool.connection() as conn:
        shift, current, signature = _current_publication(conn, shift_code)
        report = current["report"]
        records = report["records"]
        return {
            "release_id": current["id"],
            "release_code": current["code"],
            "resource": "compost-station-shift-log",
            "shift_code": shift["shift_code"],
            "replay_version": current["version"],
            "replay_path": current["replay_path"],
            "input_sha256": current["input_sha256"],
            "dataset_sha256": current["input_sha256"],
            "handoff": report["handoff"],
            "metrics": report["metrics"],
            "junction_windows": report.get("junction_windows", []),
            "artifact": {"columns": list(records[0].keys()) if records else [], "records": records},
            "review": {
                "run_id": current["id"],
                "shift_id": shift["id"],
                "replay_id": current["id"],
                "reviewer": signature["signer"],
                "reviewer_id": signature["signer_id"],
                "verdict": signature["verdict"],
                "note": signature["note"],
                "created_at": signature["created_at"],
                "report_sha256": signature["report_sha256"],
            },
            "signature_state": signature_state(current["input_sha256"],
                                              store.list_signatures(conn, shift["id"])),
        }


def allocation(shift_code: str, capacity: int) -> dict[str, Any]:
    # Planning view is available before signing: it is the 复核单 allocation over
    # the current whole-shift records.  Only confirmed windows are dispatched.
    with pool.connection() as conn:
        shift = store.get_shift_by_code(conn, shift_code)
        if shift is None:
            raise Problem(404, "shift_missing", "Shift was not found.")
        current = store.get_replay(conn, shift["current_replay_id"]) if shift["current_replay_id"] else None
        if current is None:
            raise Problem(409, "shift_has_no_replay", "The shift has no whole-shift replay yet.")
        report = current["report"]
        plan = window_plan.plan(report["records"], capacity)
        signatures = store.list_signatures(conn, shift["id"])
        state = signature_state(current["input_sha256"], signatures)
    return {
        **plan,
        "capacity": capacity,
        "shift_code": shift["shift_code"],
        "release_id": current["id"],
        "replay_code": current["code"],
        "replay_version": current["version"],
        "input_sha256": current["input_sha256"],
        "action": report["handoff"]["action"],
        "eligible": report["handoff"]["eligible"],
        "junction_windows": report.get("junction_windows", []),
        "signature_state": state,
    }


def render_csv(shift_code: str) -> str:
    from src.services.exports import render_csv as render_artifact_csv

    return render_artifact_csv(publication(shift_code))
