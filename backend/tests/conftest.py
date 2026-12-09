"""Shared fixtures for whole-shift segmented handover tests.

The pure domain and OpenAPI wiring tests need no services.  The API tests
exercise the real FastAPI app against PostgreSQL + Redis and skip
automatically when those services are not reachable (domain-only grading run).
"""
import os
import sys
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
_EXTRA_LIBS = Path("/tmp/pylibs")
if _EXTRA_LIBS.is_dir() and str(_EXTRA_LIBS) not in sys.path:
    sys.path.insert(0, str(_EXTRA_LIBS))

# External environment (compose / grader) always wins via setdefault.
os.environ.setdefault("DATABASE_URL", "postgresql://lab:lab@127.0.0.1:5432/lab")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("JWT_SECRET", "pytest-shift-handoff-secret-key-0123456789abcdef")
os.environ.setdefault("SEED_DEMO", "false")

import pytest  # noqa: E402


def services_available() -> bool:
    try:
        import psycopg

        url = os.environ["DATABASE_URL"]
        with psycopg.connect(url, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        import redis

        redis.Redis.from_url(
            os.environ["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2
        ).ping()
        return True
    except Exception:
        return False


SERVICES_UP = services_available()


@pytest.fixture(scope="session")
def services():
    if not SERVICES_UP:
        pytest.skip("PostgreSQL/Redis not reachable; skipping API integration tests.")
    return True


@pytest.fixture(scope="module")
def client(services):
    from fastapi.testclient import TestClient
    from src.app import app

    with TestClient(app) as test_client:
        yield test_client


def _ensure_user(conn, username, role, password):
    from src.models import users
    from src.security import password_digest

    users.insert(conn, username, role, password_digest(password))
    return users.by_username(conn, username)


@pytest.fixture(scope="module")
def accounts(client):
    from src.database import pool

    password = "Shift-Test-Pass-2026!"
    with pool.connection() as conn:
        analyst = _ensure_user(conn, "shift_test_analyst", "analyst", password)
        reviewer = _ensure_user(conn, "shift_test_reviewer", "reviewer", password)
        reader = _ensure_user(conn, "shift_test_reader", "reader", password)
    return {
        "password": password,
        "analyst_id": analyst["id"],
        "reviewer_id": reviewer["id"],
        "reader_id": reader["id"],
    }


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture(scope="module")
def tokens(client, accounts):
    return {
        "analyst": login(client, "shift_test_analyst", accounts["password"]),
        "reviewer": login(client, "shift_test_reviewer", accounts["password"]),
        "reader": login(client, "shift_test_reader", accounts["password"]),
    }


@pytest.fixture
def unique_shift():
    return f"pytest-shift-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def split_sample():
    """X14 fixture split at the middle shift point: slots 1..90 / 91..180."""
    from src.domain.fixture import sample_rows

    rows = sample_rows()
    return [dict(row) for row in rows if row["slot"] <= 90], [
        dict(row) for row in rows if row["slot"] >= 91
    ]
