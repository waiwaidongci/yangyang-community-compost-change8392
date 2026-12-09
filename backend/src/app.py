from contextlib import asynccontextmanager
import logging

from typing import Annotated

from fastapi import Depends, FastAPI, Query

from src.cache import client
from src.config import settings
from src.database import migrate, pool
from src.domain import contract, decision
from src.enums import Role
from src.errors import configure_errors
from src.middleware import limit_body, request_context
from src.models import audit
from src.routes import auth, datasets, reviews, runs, shift_handoff
from src.security import require


@asynccontextmanager
async def lifespan(_app):
    settings.validate()
    pool.open(wait=True)
    try:
        migrate()
        if settings.seed_demo:
            from scripts.seed_demo import seed
            try:
                seed()
            except Exception:
                logging.getLogger(__name__).exception("Demo seed failed")
        yield
    finally:
        client.close()
        pool.close()


app = FastAPI(title=contract.TITLE, description=contract.WORKFLOW, version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
for router in (auth.router, datasets.router, runs.router, reviews.router, shift_handoff.router):
    app.include_router(router, prefix="/api")


@app.get("/healthz", tags=["Operations"])
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@app.get("/api/workflow", tags=["Operations"])
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": decision.RULE, "handoff_route": "/api/runs/{run_id}/release/shift-log-windows",
        "shift_segment_handoff": {
            "segment_ingest_route": "/api/shift-segments",
            "shift_detail_route": "/api/shifts/{shift_code}",
            "replay_route": "/api/shifts/{shift_code}/replay",
            "sign_route": "/api/shifts/{shift_code}/sign",
            "signature_ledger_route": "/api/shifts/{shift_code}/signatures",
            "release_route": "/api/shifts/{shift_code}/release",
            "windows_route": "/api/shifts/{shift_code}/windows?capacity=5",
            "rules": [
                "segments sharing one original shift_code replay as one whole shift",
                "segmented and whole-shift imports yield the same boundaries and handoff",
                "same-slot later segments are corrections; latest effective reading wins and versions stay traceable",
                "signatures are append-only and certify one replay content hash",
                "a correction creates a new version; the unstarted re-review waits for a new sign, old sign is historical-only",
                "a junction window not fully filled is never counted as confirmed",
                "identical segment re-upload and replay re-run return the same order",
                "late records are read back into their original shift",
                "whole-shift replay of 5000 records stays under 500 ms",
            ],
        },
    }


@app.get("/api/audit", tags=["Operations"])
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
