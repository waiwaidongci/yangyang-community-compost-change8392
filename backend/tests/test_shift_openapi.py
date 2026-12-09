"""OpenAPI wiring tests that do not require a database or Redis."""
import warnings

from src.app import app


def test_shift_handoff_routes_are_registered():
    paths = set(app.openapi()["paths"])
    expected = {
        "/api/shift-segments",
        "/api/shifts",
        "/api/shifts/{shift_code}",
        "/api/shifts/{shift_code}/replay",
        "/api/shifts/{shift_code}/sign",
        "/api/shifts/{shift_code}/signatures",
        "/api/shifts/{shift_code}/release",
        "/api/shifts/{shift_code}/release.csv",
        "/api/shifts/{shift_code}/windows",
        "/api/shift-handovers/{shift_code}/sign",
        "/api/shifts/{shift_code}/review",
        "/api/shifts/{shift_code}/finalize",
        "/api/shift-handovers/{shift_code}/shift-log-windows",
        "/api/compost-station-shift-log/segments",
    }
    assert expected <= paths


def test_legacy_workflow_routes_remain_registered():
    paths = set(app.openapi()["paths"])
    assert {
        "/api/workflow", "/api/runs", "/api/runs/{run_id}",
        "/api/runs/{run_id}/review", "/api/runs/{run_id}/release",
        "/api/runs/{run_id}/release/shift-log-windows",
        "/api/compost-station-shift-log", "/api/auth/login", "/api/audit",
    } <= paths


def test_workflow_documents_shift_policy():
    schema = app.openapi()
    # Building the schema must not raise and the workflow payload carries the
    # segmented-handover contract.
    from src.app import workflow

    payload = workflow()
    section = payload["shift_segment_handoff"]
    assert section["segment_ingest_route"] == "/api/shift-segments"
    assert any("junction window" in rule and "confirmed" in rule for rule in section["rules"])
    assert any("500 ms" in rule for rule in section["rules"])


def test_segment_input_schema_accepts_shift_aliases():
    properties = app.openapi()["components"]["schemas"]["ShiftSegmentInput"]["properties"]
    assert {"shift", "shift_code", "segment_key", "part", "rows", "parameters"} <= set(properties)


def test_openapi_generation_has_no_duplicate_operation_ids():
    app.openapi_schema = None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app.openapi()
    duplicates = [str(w.message) for w in caught if "Duplicate Operation ID" in str(w.message)]
    assert duplicates == []
