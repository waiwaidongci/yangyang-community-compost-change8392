"""Persistence for shifts, segments, replay orders and the signature ledger."""
from uuid import uuid4

from psycopg.types.json import Jsonb


SHIFT_SUMMARY = (
    "id, shift_code, title, state, parameters, current_replay_id, "
    "created_by, created_at, updated_at"
)

SEGMENT_SUMMARY = (
    "id, shift_id, segment_key, seq, name, dataset_id, source, checksum, "
    "row_count, revision, created_by, created_at, updated_at"
)

REPLAY_SUMMARY = (
    "id, shift_id, code, version, input_sha256, parameters, segment_count, "
    "effective_row_count, correction_count, complete, replay_path, trigger, "
    "request_key, created_by, created_at"
)


# ---------------------------------------------------------------------------
# shifts
# ---------------------------------------------------------------------------

def upsert_shift(conn, shift_code, actor_id, title=None):
    return conn.execute(
        """INSERT INTO shifts (id, shift_code, title, created_by)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (shift_code) DO UPDATE SET updated_at = now()
           RETURNING *""",
        (uuid4(), shift_code, title or shift_code, actor_id),
    ).fetchone()


def lock_shift_by_code(conn, shift_code):
    return conn.execute(
        "SELECT * FROM shifts WHERE shift_code = %s FOR UPDATE", (shift_code,)
    ).fetchone()


def get_shift(conn, shift_id):
    return conn.execute("SELECT * FROM shifts WHERE id = %s", (shift_id,)).fetchone()


def get_shift_by_code(conn, shift_code):
    return conn.execute("SELECT * FROM shifts WHERE shift_code = %s", (shift_code,)).fetchone()


def list_shifts(conn, limit, offset):
    return conn.execute(
        f"SELECT {SHIFT_SUMMARY} FROM shifts "
        "ORDER BY updated_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def set_current_replay(conn, shift_id, replay_id, state):
    return conn.execute(
        """UPDATE shifts
           SET current_replay_id = %s, state = %s, updated_at = now()
           WHERE id = %s RETURNING *""",
        (replay_id, state, shift_id),
    ).fetchone()


# ---------------------------------------------------------------------------
# segments
# ---------------------------------------------------------------------------

def lock_segment(conn, shift_id, segment_key):
    return conn.execute(
        "SELECT * FROM shift_segments WHERE shift_id = %s AND segment_key = %s FOR UPDATE",
        (shift_id, segment_key),
    ).fetchone()


def insert_segment(conn, shift_id, segment, actor_id, source="shift_api", dataset_id=None):
    row = conn.execute(
        """INSERT INTO shift_segments
               (id, shift_id, segment_key, seq, name, dataset_id, source,
                checksum, row_count, rows, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (
            uuid4(), shift_id, segment["segment_key"], segment.get("seq", 0),
            segment.get("name"), dataset_id, source, segment["checksum"],
            segment["row_count"], Jsonb(segment["rows"]), actor_id,
        ),
    ).fetchone()
    return row


def archive_revision(conn, segment_row, actor_id):
    conn.execute(
        """INSERT INTO shift_segment_revisions
               (segment_id, revision, checksum, row_count, rows, replaced_by)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (
            segment_row["id"], segment_row["revision"], segment_row["checksum"],
            segment_row["row_count"], Jsonb(segment_row["rows"]), actor_id,
        ),
    )


def update_segment(conn, segment_id, segment, *, revise, actor_id, dataset_id=None):
    if revise:
        return conn.execute(
            """UPDATE shift_segments
               SET seq = %s, name = COALESCE(%s, name),
                   dataset_id = COALESCE(%s, dataset_id),
                   checksum = %s, row_count = %s, rows = %s,
                   revision = revision + 1, updated_at = now()
               WHERE id = %s RETURNING *""",
            (
                segment.get("seq", 0), segment.get("name"), dataset_id,
                segment["checksum"], segment["row_count"], Jsonb(segment["rows"]),
                segment_id,
            ),
        ).fetchone()
    return conn.execute(
        """UPDATE shift_segments
           SET seq = %s, name = COALESCE(%s, name),
               dataset_id = COALESCE(%s, dataset_id), updated_at = now()
           WHERE id = %s RETURNING *""",
        (segment.get("seq", 0), segment.get("name"), dataset_id, segment_id),
    ).fetchone()


def list_segments(conn, shift_id):
    return conn.execute(
        f"SELECT {SEGMENT_SUMMARY}, rows FROM shift_segments WHERE shift_id = %s "
        "ORDER BY seq ASC, created_at ASC, id ASC",
        (shift_id,),
    ).fetchall()


def list_segment_summaries(conn, shift_id):
    return conn.execute(
        f"SELECT {SEGMENT_SUMMARY} FROM shift_segments WHERE shift_id = %s "
        "ORDER BY seq ASC, created_at ASC, id ASC",
        (shift_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# replays (the per-version 交班单)
# ---------------------------------------------------------------------------

def next_version(conn, shift_id):
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 AS version FROM shift_replays WHERE shift_id = %s",
        (shift_id,),
    ).fetchone()
    return int(row["version"])


def insert_replay(conn, shift_id, package, *, actor_id, trigger, request_key=None):
    """Insert a replay order unless the same content hash already exists.

    Returns ``(row, created)``.  The caller holds the shift row lock, so the
    version number and the content unique key cannot race across requests.
    """
    existing = conn.execute(
        "SELECT * FROM shift_replays WHERE shift_id = %s AND input_sha256 = %s",
        (shift_id, package["input_sha256"]),
    ).fetchone()
    if existing is not None:
        return existing, False

    version = next_version(conn, shift_id)
    replay_id = uuid4()
    code = f"SH-{str(shift_id).replace('-', '')[:12]}-v{version}"
    row = conn.execute(
        """INSERT INTO shift_replays
               (id, shift_id, code, version, input_sha256, parameters,
                segment_count, effective_row_count, correction_count, complete,
                replay_path, report, trigger, request_key, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (shift_id, input_sha256) DO NOTHING
           RETURNING *""",
        (
            replay_id, shift_id, code, version, package["input_sha256"],
            Jsonb(package["parameters"]), package["segment_count"],
            package["effective_row_count"], package["correction_count"],
            bool(package["merge"]["complete"]), package["replay_path"],
            Jsonb(package), trigger, request_key, actor_id,
        ),
    ).fetchone()
    if row is not None:
        return row, True
    return conn.execute(
        "SELECT * FROM shift_replays WHERE shift_id = %s AND input_sha256 = %s",
        (shift_id, package["input_sha256"]),
    ).fetchone(), False


def get_replay(conn, replay_id):
    return conn.execute("SELECT * FROM shift_replays WHERE id = %s", (replay_id,)).fetchone()


def get_replay_by_request_key(conn, shift_id, request_key):
    if not request_key:
        return None
    return conn.execute(
        "SELECT * FROM shift_replays WHERE shift_id = %s AND request_key = %s",
        (shift_id, request_key),
    ).fetchone()


def list_replays(conn, shift_id):
    return conn.execute(
        f"SELECT {REPLAY_SUMMARY} FROM shift_replays WHERE shift_id = %s ORDER BY version ASC",
        (shift_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# signatures (append-only ledger)
# ---------------------------------------------------------------------------

def append_signature(conn, shift_id, replay, signer_id, verdict, note):
    return conn.execute(
        """INSERT INTO shift_signatures
               (shift_id, replay_id, version, report_sha256, signer_id, verdict, note)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           RETURNING *""",
        (
            shift_id, replay["id"], replay["version"], replay["input_sha256"],
            signer_id, verdict, note,
        ),
    ).fetchone()


def list_signatures(conn, shift_id):
    return conn.execute(
        """SELECT s.id, s.shift_id, s.replay_id, s.version, s.report_sha256,
                  s.signer_id, s.verdict, s.note, s.created_at,
                  u.username AS signer, u.role AS signer_role
           FROM shift_signatures s JOIN users u ON u.id = s.signer_id
           WHERE s.shift_id = %s ORDER BY s.id ASC""",
        (shift_id,),
    ).fetchall()


def find_identical_signature(conn, replay_id, signer_id, verdict, note):
    return conn.execute(
        """SELECT * FROM shift_signatures
           WHERE replay_id = %s AND signer_id = %s AND verdict = %s AND note = %s
           ORDER BY id DESC LIMIT 1""",
        (replay_id, signer_id, verdict, note),
    ).fetchone()
