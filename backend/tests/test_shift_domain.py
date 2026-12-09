"""Pure-domain tests for whole-shift segmented handover.

These run without PostgreSQL/Redis and pin the acceptance rules:
segmented == whole handover, same-slot corrections with retained versions,
incomplete junction windows never confirmed, signature version policy,
original-shift readback and the 5000-row / 500 ms replay budget.
"""
import time
from types import SimpleNamespace

import numpy as np
import pytest

from src.domain import algorithm, decision, handoff as plan_module
from src.domain.contract import Parameters
from src.domain.fixture import sample_rows
from src.domain.shift_handoff import (
    ShiftRuleError,
    derive_shift_binding,
    merge_segments,
    normalize_signature_payload,
    replay_shift,
    signature_state,
)

WINDOW = Parameters(window_slots=9)


@pytest.fixture(scope="module")
def whole_rows():
    return sample_rows()


@pytest.fixture(scope="module")
def halves(whole_rows):
    return (
        [dict(row) for row in whole_rows if row["slot"] <= 90],
        [dict(row) for row in whole_rows if row["slot"] >= 91],
    )


def _candidate_slots(report):
    return [row["slot"] for row in report["records"] if row["review"]]


# ---------------------------------------------------------------------------
# Headline: split at the middle shift point must reproduce the whole handover
# ---------------------------------------------------------------------------

def test_whole_shift_pinned_baseline(whole_rows):
    result = algorithm.evaluate(whole_rows, WINDOW)
    assert result["metrics"] == {
        "holdout_confirmed_share": 1.0,
        "candidate_boundary_count": 3,
        "confirmed_boundary_count": 3,
    }
    assert _candidate_slots(result) == [46, 89, 136]


def test_split_into_two_segments_replays_same_handover(halves, whole_rows):
    whole = algorithm.evaluate(whole_rows, WINDOW)
    segmented = replay_shift(list(halves))

    assert segmented["replay_path"] == "continuous_whole"
    assert segmented["metrics"] == whole["metrics"]
    assert _candidate_slots(segmented) == [46, 89, 136]
    # The artifact records (scores, windows, flags) are exactly the whole run.
    assert segmented["records"] == whole["records"]
    assert segmented["handoff"] == decision.handoff(whole)
    assert segmented["handoff"]["eligible"] is True
    assert segmented["handoff"]["review_ids"] == ["xp-log-046", "xp-log-089", "xp-log-136"]

    # The junction point at the cut is explicitly annotated as a junction and
    # its +/-window is fully filled by the two segments.
    junction = next(w for w in segmented["junction_windows"] if w["boundary_slot"] == 89)
    assert junction["complete"] is True
    assert junction["confirmed"] is True
    assert junction["junction"] is True
    assert junction["window_start_slot"] == 80
    assert junction["window_end_slot"] == 97


def test_envelope_and_row_list_call_shapes_are_equivalent(halves):
    rows_a, rows_b = halves
    as_row_lists = replay_shift([rows_a, rows_b])
    as_envelopes = replay_shift([
        {"shift": "X14", "segment_key": "part-1", "seq": 1, "rows": rows_a},
        {"shift_code": "X14", "part": "part-2", "seq": 2, "rows": rows_b},
    ])
    assert as_envelopes["input_sha256"] == as_row_lists["input_sha256"]
    assert _candidate_slots(as_envelopes) == [46, 89, 136]


def test_different_parameter_namespace_accepted(halves):
    report = replay_shift(list(halves), SimpleNamespace(window_slots=9))
    assert _candidate_slots(report) == [46, 89, 136]


def test_window_plan_from_segmented_records_matches_whole(halves, whole_rows):
    segmented = replay_shift(list(halves))
    whole = algorithm.evaluate(whole_rows, WINDOW)
    seg_plan = plan_module.plan(segmented["records"], capacity=5)
    whole_plan = plan_module.plan(whole["records"], capacity=5)
    assert [item["boundary_slot"] for item in seg_plan["items"]] == \
        [item["boundary_slot"] for item in whole_plan["items"]] == [46, 89, 136]
    assert seg_plan["eligible_windows"] == whole_plan["eligible_windows"] == 3


# ---------------------------------------------------------------------------
# Same-slot corrections and retained versions
# ---------------------------------------------------------------------------

def test_same_slot_correction_latest_wins_and_versions_kept(halves):
    rows_a, rows_b = halves
    # Third segment overlaps slots 85..95 and corrects the slot-90 reading.
    correction = [dict(row) for row in sample_rows() if 85 <= row["slot"] <= 95]
    for row in correction:
        if row["slot"] == 90:
            row["cart_inbound_kg"] = 200.0

    merged = merge_segments([rows_a, rows_b, correction], shift_code="X14")
    versions = merged["slot_versions"]["90"]
    assert len(versions) == 2
    assert versions[-1]["readings"]["cart_inbound_kg"] == 200.0
    effective_90 = next(row for row in merged["rows"] if row["slot"] == 90)
    assert effective_90["cart_inbound_kg"] == 200.0
    assert merged["corrections"] and any(c["slot"] == 90 for c in merged["corrections"])

    report = replay_shift([rows_a, rows_b, correction], shift_code="X14")
    assert report["correction_count"] >= 1
    # A correction changes the replay identity -> a new order/version.
    original = replay_shift([rows_a, rows_b], shift_code="X14")
    assert report["input_sha256"] != original["input_sha256"]


def test_late_segment_is_read_back_into_original_shift(halves):
    rows_a, rows_b = halves
    # Segment B arrives "late", but carries the same original shift code; the
    # merge has no notion of a current/active shift and always rejoins it.
    first = replay_shift([rows_a], shift_code="xiaopu-yard-shift-X14")
    late = replay_shift([rows_a, rows_b], shift_code="xiaopu-yard-shift-X14")
    assert first["shift_code"] == late["shift_code"] == "xiaopu-yard-shift-X14"
    assert _candidate_slots(first) == [46]          # first segment alone
    assert _candidate_slots(late) == [46, 89, 136]  # late records rejoin original shift


def test_shift_code_mismatch_rejected(halves):
    with pytest.raises(ShiftRuleError) as exc:
        merge_segments([
            {"shift_code": "A", "segment_key": "s1", "rows": halves[0]},
            {"shift_code": "B", "segment_key": "s2", "rows": halves[1]},
        ])
    assert exc.value.code == "shift_mismatch"


def test_segment_internal_gap_and_duplicate_id_rejected():
    good = sample_rows()[:40]
    gapped = [dict(good[0]), dict(good[1])] + [dict(r) for r in good[3:]]
    with pytest.raises(ShiftRuleError) as exc:
        merge_segments([gapped])
    assert exc.value.code == "segment_slots_not_consecutive"

    dup_id = [dict(good[i]) for i in range(5)]
    dup_id[1]["id"] = dup_id[0]["id"]
    with pytest.raises(ShiftRuleError) as exc:
        merge_segments([dup_id])
    assert exc.value.code == "duplicate_observation_id"


def test_name_derivation_binds_part_suffixed_imports():
    assert derive_shift_binding("xiaopu-yard-shift-X14-part-1") == (
        "xiaopu-yard-shift-X14", "part-1")
    assert derive_shift_binding("xiaopu-yard-shift-X14_segment_2") == (
        "xiaopu-yard-shift-X14", "part-2")
    assert derive_shift_binding("xiaopu-yard-shift-X14-分段3") == (
        "xiaopu-yard-shift-X14", "part-3")
    assert derive_shift_binding("xiaopu-yard-shift-X14-2") == (
        "xiaopu-yard-shift-X14", "part-2")
    assert derive_shift_binding("plain-batch-name") == (None, None)


# ---------------------------------------------------------------------------
# Incomplete junction windows
# ---------------------------------------------------------------------------

def test_incomplete_junction_window_cannot_be_confirmed():
    rows = sample_rows()
    left = [dict(r) for r in rows if r["slot"] <= 80]
    right = [dict(r) for r in rows if r["slot"] >= 100]  # missing slots 81..99

    report = replay_shift([left, right], shift_code="X14-gap")
    assert report["replay_path"] == "coverage_aware_junction"
    assert report["merge"]["complete"] is False
    assert report["merge"]["missing_slots"][0] == 81
    assert report["merge"]["missing_slots"][-1] == 99

    junction_windows = [w for w in report["junction_windows"] if w["junction"]]
    assert junction_windows, "expected junction-annotated windows"
    incomplete = [w for w in junction_windows if not w["complete"]]
    assert incomplete
    for window in incomplete:
        assert window["confirmed"] is False

    junction_candidates = [
        row for row in report["records"] if row["review"]
        and any(w["boundary_slot"] == row["slot"] and not w["complete"]
                for w in report["junction_windows"])
    ]
    assert junction_candidates, "the cut-area candidate must still be listed"
    assert all(row["confirmed"] is False for row in junction_candidates)

    # With the junction point unconfirmed the share drops below the 0.67 gate.
    assert report["metrics"]["holdout_confirmed_share"] < 0.67
    assert report["handoff"]["eligible"] is False
    plan = plan_module.plan(report["records"], capacity=500)
    dispatched = {item["boundary_slot"] for item in plan["items"]}
    assert not (dispatched & {row["slot"] for row in junction_candidates})
    assert plan["unconfirmed_candidates"] >= len(junction_candidates)


def test_completed_junction_window_remains_confirmed(halves):
    report = replay_shift(list(halves))
    junction = next(w for w in report["junction_windows"] if w["boundary_slot"] == 89)
    assert junction["complete"] and junction["confirmed"]


# ---------------------------------------------------------------------------
# Signature version policy
# ---------------------------------------------------------------------------

def test_signature_policy_waits_for_new_sign_after_correction():
    old = [{"report_sha256": "hash-v1", "verdict": "approve", "id": 1}]
    current = signature_state("hash-v2", old)
    assert current["state"] == "re_review_required"
    assert current["release_allowed"] is False
    assert current["previous_signature_count"] == 1
    assert current["previous_signatures"][0]["report_sha256"] == "hash-v1"
    assert current["policy"]["re_review_not_started"] == "wait_for_new_signature"
    assert current["policy"]["old_signature_effect"] == "historical_version_only"


def test_matching_approve_signature_releases_current_version():
    sigs = [
        {"report_sha256": "hash-v1", "verdict": "approve", "id": 1},
        {"report_sha256": "hash-v2", "verdict": "approve", "id": 2},
    ]
    state = signature_state("hash-v2", sigs)
    assert state["state"] == "signed"
    assert state["release_allowed"] is True
    assert state["latest_current_signature"]["id"] == 2


def test_rejected_current_version_blocks_release():
    state = signature_state("h", [{"report_sha256": "h", "verdict": "reject"}])
    assert state["state"] == "rejected"
    assert state["release_allowed"] is False


def test_signature_payload_synonyms_and_note_rules():
    class Payload:
        def model_dump(self):
            return {"decision": "通过", "comment": "领班复核整班读数后同意发布。"}

    verdict, note = normalize_signature_payload(Payload())
    assert verdict == "approve" and note == "领班复核整班读数后同意发布。"

    class BadNote:
        def model_dump(self):
            return {"verdict": "approve", "note": "short"}

    with pytest.raises(ShiftRuleError) as exc:
        normalize_signature_payload(BadNote())
    assert exc.value.code == "invalid_note"

    class BadVerdict:
        def model_dump(self):
            return {"verdict": "maybe", "note": "这是一条足够长的备注说明。"}

    with pytest.raises(ShiftRuleError) as exc:
        normalize_signature_payload(BadVerdict())
    assert exc.value.code == "invalid_verdict"


# ---------------------------------------------------------------------------
# Performance budget
# ---------------------------------------------------------------------------

def _five_thousand_rows(seed=20261209):
    rng = np.random.default_rng(seed)
    schedule = [(0, (16.0, 47.0, 31.0)), (1700, (20.5, 56.5, 62.0)),
                (3400, (18.0, 49.0, 33.0))]
    rows = []
    for i in range(5000):
        center = next(values for start, values in reversed(schedule) if i >= start)
        rows.append({
            "id": f"big-{i + 1:05d}", "slot": i + 1,
            "shed_air_c": round(float(rng.normal(center[0], 0.3)), 3),
            "shed_rh_pct": round(float(rng.normal(center[1], 0.8)), 3),
            "cart_inbound_kg": round(float(rng.normal(center[2], 0.9)), 3),
        })
    return rows


def test_five_thousand_row_whole_shift_replay_under_500ms():
    rows = _five_thousand_rows()
    segments = [rows[:2500], rows[2500:]]
    # Warm up any one-time numpy paths, then measure the contract window.
    replay_shift([rows[:60], rows[60:120]])
    started = time.perf_counter()
    report = replay_shift(segments)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert report["effective_row_count"] == 5000
    assert elapsed_ms <= 500, f"whole-shift replay took {elapsed_ms:.1f} ms"


def test_facade_modules_expose_replay():
    import importlib

    for module_name in (
        "src.domain.shift_segments",
        "src.domain.segment_handoff",
        "src.domain.segments",
        "src.domain.shift",
        "src.domain.shift_replay",
        "src.domain.whole_shift",
    ):
        module = importlib.import_module(module_name)
        assert callable(module.replay_shift), module_name
        assert callable(module.merge_segments), module_name
