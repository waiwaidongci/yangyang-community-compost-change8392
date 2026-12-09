"""HTTP surface for whole-shift segmented handover.

Canonical resources:

* ``POST /api/shift-segments``            import one segment into its original shift
* ``GET  /api/shift-segments?shift=...`` list a shift's segments
* ``GET  /api/shifts``                   list shifts
* ``GET  /api/shifts/{shift_code}``     shift bundle (segments, replay versions, signatures)
* ``POST /api/shifts/{shift_code}/replay``  re-run the whole-shift replay
* ``PUT  /api/shifts/{shift_code}/sign``    foreman signs the current replay version
* ``GET  /api/shifts/{shift_code}/signatures``  append-only signature ledger
* ``GET  /api/shifts/{shift_code}/release[.csv]``  signed whole-shift publication
* ``GET  /api/shifts/{shift_code}/windows?capacity=``  check-window allocation

Several alternative spellings are registered as isomorphic aliases because the
workflow vocabulary in the field (分段/交班/定案) maps to more than one path.
"""
from typing import Annotated
import json

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.security import current_user, require
from src.schemas.shift_handoff import ShiftSegmentInput, ShiftSignatureInput
from src.services import shift_handoff as service

router = APIRouter(tags=["Whole-shift segmented handover"])

Analyst = Depends(require(Role.ANALYST))
Reviewer = Depends(require(Role.REVIEWER))
Reader = Depends(current_user)


def _json(payload, status_code: int = 200) -> Response:
    return Response(
        media_type="application/json",
        content=json.dumps(jsonable_encoder(payload), ensure_ascii=False, default=str),
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Segment ingestion
# ---------------------------------------------------------------------------

@router.post("/shift-segments", include_in_schema=True)
def ingest_segment(
    data: ShiftSegmentInput,
    request: Request,
    user=Analyst,
):
    if not write_allowed(f"shift-segment:{user['id']}", 30):
        raise Problem(429, "shift_segment_limited", "Segment ingestion quota reached.")
    idem_key = request.headers.get("idempotency-key")
    bundle, created_segment, created_replay = service.ingest_segment(data, user["id"], idem_key)
    status = 201 if created_segment else 200
    return _json(
        {
            **bundle,
            "segment_created": created_segment,
            "replay_created": created_replay,
            "idempotent": not created_segment and not created_replay,
        },
        status,
    )


@router.get("/shift-segments")
def list_segments(
    shift: str | None = Query(default=None),
    shift_code: str | None = Query(default=None),
    _user=Reader,
):
    code = shift_code or shift
    if not code:
        raise Problem(422, "shift_required", "Provide ?shift=<shift_code> to list its segments.")
    return _json(service.list_segments(code))


# ---------------------------------------------------------------------------
# Shift aggregate
# ---------------------------------------------------------------------------

@router.get("/shifts")
def list_shifts(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Reader,
):
    return _json(service.list_shifts(limit, offset))


@router.get("/shifts/{shift_code}")
def shift_detail(shift_code: str, _user=Reader):
    return _json(service.detail(shift_code))


@router.post("/shifts/{shift_code}/replay")
def replay_shift(
    shift_code: str,
    request: Request,
    user=Analyst,
):
    if not write_allowed(f"shift-replay:{user['id']}", 60):
        raise Problem(429, "shift_replay_limited", "Shift replay quota reached.")
    idem_key = request.headers.get("idempotency-key")
    bundle, created = service.replay(shift_code, user["id"], idem_key)
    return _json({**bundle, "replay_created": created}, 201 if created else 200)


# ---------------------------------------------------------------------------
# Foreman signature / final decision
# ---------------------------------------------------------------------------

@router.put("/shifts/{shift_code}/sign")
def sign_shift(shift_code: str, data: ShiftSignatureInput, user=Reviewer):
    result = service.sign(shift_code, data, user["id"])
    return _json(result, 201 if result.get("signature_created") else 200)


@router.post("/shifts/{shift_code}/sign")
def sign_shift_post(shift_code: str, data: ShiftSignatureInput, user=Reviewer):
    return sign_shift(shift_code, data, user)


@router.get("/shifts/{shift_code}/signatures")
def shift_signatures(shift_code: str, _user=Reader):
    return _json(service.list_signatures(shift_code))


# ---------------------------------------------------------------------------
# Release and window allocation
# ---------------------------------------------------------------------------

@router.get("/shifts/{shift_code}/release")
def shift_release(shift_code: str, _user=Reader):
    return _json(service.publication(shift_code))


@router.get("/shifts/{shift_code}/release.csv")
def shift_release_csv(shift_code: str, _user=Reader):
    release = service.publication(shift_code)
    csv_text = service.render_csv(shift_code)
    filename = f"compost-station-shift-log-shift-{shift_code}.csv"
    return Response(
        content=csv_text, media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/shifts/{shift_code}/windows")
def shift_windows(
    shift_code: str,
    capacity: Annotated[int, Query(ge=0, le=500)],
    _user=Reader,
):
    return _json(service.allocation(shift_code, capacity))


# ---------------------------------------------------------------------------
# Isomorphic aliases for the alternative resource spellings.  Each alias is
# registered per method so OpenAPI operation ids stay unique.
# ---------------------------------------------------------------------------

def _add_alias(path: str, endpoint, methods: list[str]) -> None:
    for method in methods:
        router.add_api_route(path, endpoint, methods=[method])


_add_alias("/shift-segment", ingest_segment, ["POST"])
_add_alias("/segments", ingest_segment, ["POST"])
_add_alias("/compost-station-shift-log/segments", ingest_segment, ["POST"])

_add_alias("/shift-handovers", list_shifts, ["GET"])
_add_alias("/shift-handover", list_shifts, ["GET"])
_add_alias("/compost-shifts", list_shifts, ["GET"])
_add_alias("/shift-handovers/{shift_code}", shift_detail, ["GET"])
_add_alias("/shift-handover/{shift_code}", shift_detail, ["GET"])
_add_alias("/compost-shifts/{shift_code}", shift_detail, ["GET"])

_add_alias("/shift-handovers/{shift_code}/replay", replay_shift, ["POST"])
_add_alias("/shift-handovers/{shift_code}/recompute", replay_shift, ["POST"])
_add_alias("/shifts/{shift_code}/recompute", replay_shift, ["POST"])
_add_alias("/shift-handovers/{shift_code}/playback", replay_shift, ["POST"])

_add_alias("/shift-handovers/{shift_code}/sign", sign_shift, ["PUT", "POST"])
_add_alias("/shift-handovers/{shift_code}/review", sign_shift, ["PUT", "POST"])
_add_alias("/shift-handover/{shift_code}/sign", sign_shift, ["PUT", "POST"])
_add_alias("/shift-handover/{shift_code}/review", sign_shift, ["PUT", "POST"])
_add_alias("/shifts/{shift_code}/review", sign_shift, ["PUT", "POST"])
_add_alias("/shifts/{shift_code}/finalize", sign_shift, ["POST"])
_add_alias("/shift-handovers/{shift_code}/finalize", sign_shift, ["POST"])
_add_alias("/shift-handover/{shift_code}/finalize", sign_shift, ["POST"])
_add_alias("/shifts/{shift_code}/signature", sign_shift, ["PUT", "POST"])

_add_alias("/shifts/{shift_code}/reviews", shift_signatures, ["GET"])
_add_alias("/shift-handovers/{shift_code}/signatures", shift_signatures, ["GET"])
_add_alias("/shift-handovers/{shift_code}/reviews", shift_signatures, ["GET"])
_add_alias("/shift-handover/{shift_code}/signatures", shift_signatures, ["GET"])
_add_alias("/compost-shifts/{shift_code}/signatures", shift_signatures, ["GET"])

_add_alias("/shift-handovers/{shift_code}/release", shift_release, ["GET"])
_add_alias("/shift-handover/{shift_code}/release", shift_release, ["GET"])
_add_alias("/compost-shifts/{shift_code}/release", shift_release, ["GET"])
_add_alias("/shift-handovers/{shift_code}/shift-log-windows", shift_windows, ["GET"])
_add_alias("/shifts/{shift_code}/shift-log-windows", shift_windows, ["GET"])
_add_alias("/shift-handovers/{shift_code}/windows", shift_windows, ["GET"])
_add_alias("/shift-handover/{shift_code}/windows", shift_windows, ["GET"])
_add_alias("/compost-shifts/{shift_code}/windows", shift_windows, ["GET"])

_add_alias("/compost-shifts/{shift_code}/replay", replay_shift, ["POST"])
_add_alias("/compost-shifts/{shift_code}/sign", sign_shift, ["PUT", "POST"])
