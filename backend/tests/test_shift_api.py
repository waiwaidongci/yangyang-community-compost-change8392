"""End-to-end HTTP tests for segmented shift handover plus legacy flow regression.

Skipped automatically when PostgreSQL/Redis are not reachable.  Each test uses
a fresh random shift code and dedicated test accounts.
"""
import time
import uuid

import pytest


pytestmark = pytest.mark.usefixtures("services")


def _post_segment(client, headers, code, key, rows, **extra):
    payload = {"shift": code, "segment_key": key, "rows": rows, **extra}
    return client.post("/api/shift-segments", json=payload, headers=headers)


def _wait_run(client, headers, run_id, attempts=30):
    from src.services.compute import process_one

    for _ in range(attempts):
        response = client.get(f"/api/runs/{run_id}", headers=headers)
        state = response.json()["state"]
        if state in ("succeeded", "failed"):
            return response.json()
        try:
            process_one()
        except Exception:  # noqa: BLE001 - a concurrent worker may own the lease
            pass
        time.sleep(0.1)
    return client.get(f"/api/runs/{run_id}", headers=headers).json()


# ---------------------------------------------------------------------------
# Core narrative
# ---------------------------------------------------------------------------

def test_segmented_two_parts_match_whole_and_requires_new_sign_after_correction(
    client, tokens, unique_shift, split_sample
):
    analyst, reviewer, reader = tokens["analyst"], tokens["reviewer"], tokens["reader"]
    part_a, part_b = split_sample
    code = unique_shift

    # First segment signed while it is the only available part.
    r = _post_segment(client, analyst, code, "part-1", part_a, seq=1)
    assert r.status_code == 201, r.text
    assert [row["slot"] for row in r.json()["current_report"]["records"] if row["review"]] == [46]

    r = client.put(f"/api/shifts/{code}/sign", headers=reviewer,
                   json={"verdict": "approve", "note": "首段读数核对无误，领班签署首段交班。"})
    assert r.status_code in (200, 201), r.text
    assert r.json()["signature_state"]["state"] == "signed"
    assert client.get(f"/api/shifts/{code}/release", headers=reader).status_code == 200

    # Second segment completes the shift: the junction point reappears and the
    # merged handover equals the whole-shift run.
    r = _post_segment(client, analyst, code, "part-2", part_b, seq=2)
    assert r.status_code == 201, r.text
    body = r.json()
    assert [row["slot"] for row in body["current_report"]["records"] if row["review"]] == [46, 89, 136]
    assert body["current_report"]["metrics"] == {
        "holdout_confirmed_share": 1.0,
        "candidate_boundary_count": 3,
        "confirmed_boundary_count": 3,
    }
    assert body["signature_state"]["state"] == "re_review_required"
    assert len(body["signatures"]) == 1  # old sign retained

    # Old sign does not release the new corrected/complete version.
    blocked = client.get(f"/api/shifts/{code}/release", headers=reader)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "release_not_signed"

    windows = client.get(f"/api/shifts/{code}/windows?capacity=5", headers=reader)
    assert windows.status_code == 200
    assert [item["boundary_slot"] for item in windows.json()["items"]] == [46, 89, 136]

    # Foreman finalizes on the whole-shift readings; release is now published.
    r = client.put(f"/api/shifts/{code}/sign", headers=reviewer,
                   json={"verdict": "approve", "note": "两段合并为整班，含切分处换班点，领班按整班读数定案。"})
    assert r.status_code in (200, 201), r.text
    assert r.json()["signature_state"]["state"] == "signed"
    release = client.get(f"/api/shifts/{code}/release", headers=reader)
    assert release.status_code == 200, release.text
    assert release.json()["handoff"]["review_ids"] == ["xp-log-046", "xp-log-089", "xp-log-136"]

    csv_response = client.get(f"/api/shifts/{code}/release.csv", headers=reader)
    assert csv_response.status_code == 200
    assert csv_response.text.splitlines()[0].startswith("id,slot,review,")


def test_same_segment_reupload_and_replay_do_not_issue_duplicate_orders(
    client, tokens, unique_shift, split_sample
):
    analyst = tokens["analyst"]
    part_a, _ = split_sample
    code = unique_shift

    first = _post_segment(client, analyst, code, "part-1", part_a)
    assert first.status_code == 201
    version_id = first.json()["current_replay"]["id"]

    second = _post_segment(client, analyst, code, "part-1", part_a)
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["segment_created"] is False
    assert body["replay_created"] is False
    assert body["current_replay"]["id"] == version_id
    assert len(body["replays"]) == 1

    replay = client.post(f"/api/shifts/{code}/replay", headers=analyst)
    assert replay.status_code == 200, replay.text
    assert replay.json()["replay_created"] is False
    assert len(replay.json()["replays"]) == 1


def test_correction_at_same_slot_keeps_all_signatures_and_needs_new_sign(
    client, tokens, unique_shift
):
    from src.domain.fixture import sample_rows

    analyst, reviewer = tokens["analyst"], tokens["reviewer"]
    rows = sample_rows()
    code = unique_shift
    part_a = [dict(r) for r in rows if r["slot"] <= 90]
    part_b = [dict(r) for r in rows if r["slot"] >= 91]

    assert _post_segment(client, analyst, code, "part-1", part_a).status_code == 201
    r = client.put(f"/api/shifts/{code}/sign", headers=reviewer,
                   json={"verdict": "approve", "note": "首段已签，签字必须原样保留在台账中。"})
    assert r.status_code in (200, 201)

    assert _post_segment(client, analyst, code, "part-2", part_b).status_code == 201
    corrected = [dict(r) for r in rows if 85 <= r["slot"] <= 95]
    for row in corrected:
        if row["slot"] == 90:
            row["cart_inbound_kg"] = 200.0
    r = _post_segment(client, analyst, code, "part-2-correction", corrected, seq=3)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["current_replay"]["version"] == 3
    assert any(c["slot"] == 90 for c in body["current_report"]["merge"]["corrections"])

    ledger = client.get(f"/api/shifts/{code}/signatures", headers=tokens["reader"])
    assert ledger.status_code == 200
    assert len(ledger.json()) == 1  # the v1 sign is still there, untouched

    r = client.put(f"/api/shifts/{code}/sign", headers=reviewer,
                   json={"verdict": "approve", "note": "第二段更正同槽已并入，按含更正整班读数重新定案。"})
    assert r.status_code in (200, 201), r.text
    ledger = client.get(f"/api/shifts/{code}/signatures", headers=tokens["reader"])
    sigs = ledger.json()
    assert len(sigs) == 2
    assert len({sig["report_sha256"] for sig in sigs}) == 2  # each sign ties to its version
    assert all(sig["note"] for sig in sigs)


def test_incomplete_junction_window_blocks_approval(client, tokens, unique_shift):
    from src.domain.fixture import sample_rows

    analyst, reviewer = tokens["analyst"], tokens["reviewer"]
    rows = sample_rows()
    code = unique_shift
    left = [dict(r) for r in rows if r["slot"] <= 80]
    right = [dict(r) for r in rows if r["slot"] >= 100]

    assert _post_segment(client, analyst, code, "a", left).status_code == 201
    r = _post_segment(client, analyst, code, "b", right)
    assert r.status_code == 201
    report = r.json()["current_report"]
    assert report["merge"]["complete"] is False
    assert report["metrics"]["holdout_confirmed_share"] < 0.67

    denied = client.put(f"/api/shifts/{code}/sign", headers=reviewer,
                        json={"verdict": "approve", "note": "交界窗尚未补齐也不能算作已确认，批准应被拦截。"})
    assert denied.status_code == 409
    assert denied.json()["code"] == "gate_not_met"

    windows = client.get(f"/api/shifts/{code}/windows?capacity=500", headers=tokens["reader"])
    slots = {item["boundary_slot"] for item in windows.json()["items"]}
    assert 86 not in slots and 95 not in slots  # incomplete junction candidates not dispatched


def test_classic_import_entry_auto_binds_part_suffixed_names(client, tokens):
    from src.domain.fixture import sample_rows

    analyst = tokens["analyst"]
    rows = sample_rows()
    part_a = [dict(r) for r in rows if r["slot"] <= 90]
    part_b = [dict(r) for r in rows if r["slot"] >= 91]
    base = f"pytest-classic-{uuid.uuid4().hex[:10]}"

    r1 = client.post("/api/compost-station-shift-log", headers=analyst,
                     json={"name": f"{base}-part-1", "rows": part_a})
    assert r1.status_code == 201, r1.text
    r2 = client.post("/api/compost-station-shift-log", headers=analyst,
                     json={"name": f"{base}-part-2", "rows": part_b})
    assert r2.status_code == 201, r2.text

    detail = client.get(f"/api/shifts/{base}", headers=tokens["reader"])
    assert detail.status_code == 200, detail.text
    candidates = [row["slot"] for row in detail.json()["current_report"]["records"] if row["review"]]
    assert candidates == [46, 89, 136]

    # Explicit shift_code alias on the classic entry is honoured too.
    name = f"pytest-explicit-{uuid.uuid4().hex[:8]}"
    code = f"pytest-explicit-shift-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/compost-station-shift-log", headers=analyst,
                    json={"name": name, "shift_code": code, "rows": rows})
    assert r.status_code == 201, r.text
    detail = client.get(f"/api/shifts/{code}", headers=tokens["reader"])
    assert detail.status_code == 200
    assert detail.json()["current_report"]["metrics"]["candidate_boundary_count"] == 3


def test_role_guards_on_segment_and_sign_endpoints(client, tokens, unique_shift, split_sample):
    reader, analyst, reviewer = tokens["reader"], tokens["analyst"], tokens["reviewer"]
    part_a, _ = split_sample
    code = unique_shift

    r = _post_segment(client, reader, code, "p", part_a)
    assert r.status_code == 403
    r = client.put(f"/api/shifts/{code}/sign", headers=analyst,
                  json={"verdict": "approve", "note": "分析员不能替代领班做最终签字定案。"})
    assert r.status_code == 403
    # reviewer can ingest? No: ingestion is analyst-only.
    r = _post_segment(client, reviewer, code, "p", part_a)
    assert r.status_code == 403


def test_unknown_shift_and_bad_capacity_shape(client, tokens):
    r = client.get("/api/shifts/does-not-exist-xyz", headers=tokens["reader"])
    assert r.status_code == 404
    r = client.get("/api/shifts/whatever/windows?capacity=501", headers=tokens["reader"])
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Legacy flow regression through the original run / review / release endpoints
# ---------------------------------------------------------------------------

def test_legacy_run_review_release_flow_still_works(client, tokens):
    from src.domain.fixture import sample_rows

    analyst, reviewer, reader = tokens["analyst"], tokens["reviewer"], tokens["reader"]
    name = f"pytest-legacy-{uuid.uuid4().hex[:10]}.csv"
    ingested = client.post("/api/compost-station-shift-log", headers=analyst,
                           json={"name": name, "rows": sample_rows()})
    assert ingested.status_code == 201, ingested.text
    dataset_id = ingested.json()["id"]

    submitted = client.post(
        "/api/runs", headers={**analyst, "Idempotency-Key": f"pytest-legacy-{uuid.uuid4().hex}"},
        json={"dataset_id": str(dataset_id), "parameters": {"window_slots": 9}},
    )
    assert submitted.status_code == 202, submitted.text
    run_id = submitted.json()["id"]

    finished = _wait_run(client, analyst, run_id)
    assert finished["state"] == "succeeded", finished.get("failure")
    report = finished["report"]
    assert report["metrics"] == {
        "holdout_confirmed_share": 1.0,
        "candidate_boundary_count": 3,
        "confirmed_boundary_count": 3,
    }
    slots = [row["slot"] for row in report["artifact"]["records"] if row["review"]]
    assert slots == [46, 89, 136]

    review = client.put(f"/api/runs/{run_id}/review", headers=reviewer,
                        json={"verdict": "approve", "note": "回归测试：CUSUM 整班结果满足 0.67 门槛，批准发布。"})
    assert review.status_code == 200, review.text

    release = client.get(f"/api/runs/{run_id}/release", headers=reader)
    assert release.status_code == 200, release.text
    plan = client.get(f"/api/runs/{run_id}/release/shift-log-windows?capacity=4", headers=reader)
    assert plan.status_code == 200, plan.text
    assert sorted(item["boundary_slot"] for item in plan.json()["items"]) == [46, 89, 136]
