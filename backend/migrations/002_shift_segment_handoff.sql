-- Whole-shift segmented handover.
--
-- A shift (班次) is the stable original work shift that owns one or more
-- segment imports.  Segments may arrive late or overlap at a slot (corrections);
-- each replay merges the current effective readings and produces one immutable
-- replay order (the 交班单) per content hash.  Signatures are append-only: every
-- foreman sign attests one replay version and is never overwritten, so a
-- correction creates a new version whose release waits for a fresh sign while
-- the old signature stays on record with historical-only effect.

CREATE TABLE shifts (
    id uuid PRIMARY KEY,
    shift_code text NOT NULL UNIQUE,
    title text,
    state text NOT NULL DEFAULT 'pending_signature'
        CHECK (state IN ('collecting', 'pending_signature', 'signed', 'rejected')),
    parameters jsonb NOT NULL DEFAULT '{"window_slots": 9}'::jsonb,
    current_replay_id uuid,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE shift_segments (
    id uuid PRIMARY KEY,
    shift_id uuid NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    segment_key text NOT NULL,
    seq integer NOT NULL DEFAULT 0,
    name text,
    dataset_id uuid REFERENCES datasets(id),
    source text NOT NULL DEFAULT 'shift_api'
        CHECK (source IN ('shift_api', 'dataset_import')),
    checksum char(64) NOT NULL,
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 5000),
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    revision integer NOT NULL DEFAULT 1,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shift_id, segment_key)
);

CREATE INDEX shift_segments_shift_order
    ON shift_segments (shift_id, seq ASC, created_at ASC, id ASC);

-- Every changed re-transmission of the same segment key keeps the previous
-- payload here; the current payload lives in shift_segments.
CREATE TABLE shift_segment_revisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    segment_id uuid NOT NULL REFERENCES shift_segments(id) ON DELETE CASCADE,
    revision integer NOT NULL,
    checksum char(64) NOT NULL,
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 5000),
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    replaced_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (segment_id, revision)
);

-- One row per distinct merged whole-shift reading set (+parameters).  The unique
-- content key makes a re-run / identical re-upload return the same order
-- instead of issuing a duplicate 单.
CREATE TABLE shift_replays (
    id uuid PRIMARY KEY,
    shift_id uuid NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    code text NOT NULL UNIQUE,
    version integer NOT NULL,
    input_sha256 char(64) NOT NULL,
    parameters jsonb NOT NULL,
    segment_count integer NOT NULL,
    effective_row_count integer NOT NULL,
    correction_count integer NOT NULL DEFAULT 0,
    complete boolean NOT NULL,
    replay_path text NOT NULL DEFAULT 'continuous_whole'
        CHECK (replay_path IN ('continuous_whole', 'coverage_aware_junction')),
    report jsonb NOT NULL,
    trigger text NOT NULL DEFAULT 'segment_ingest'
        CHECK (trigger IN ('segment_ingest', 'manual', 'idempotent_replay')),
    request_key text,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shift_id, version),
    UNIQUE (shift_id, input_sha256),
    UNIQUE (shift_id, request_key)
);

CREATE INDEX shift_replays_shift_version
    ON shift_replays (shift_id, version DESC);

ALTER TABLE shifts
    ADD CONSTRAINT shifts_current_replay_fk
    FOREIGN KEY (current_replay_id) REFERENCES shift_replays(id);

-- Append-only signature ledger (签字要留).  A signature names the exact
-- replay hash it certifies; older rows are never updated or deleted.
CREATE TABLE shift_signatures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shift_id uuid NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    replay_id uuid NOT NULL REFERENCES shift_replays(id) ON DELETE CASCADE,
    version integer NOT NULL,
    report_sha256 char(64) NOT NULL,
    signer_id uuid NOT NULL REFERENCES users(id),
    verdict text NOT NULL CHECK (verdict IN ('approve', 'reject')),
    note text NOT NULL CHECK (char_length(note) BETWEEN 8 AND 600),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX shift_signatures_shift_history ON shift_signatures (shift_id, id);
CREATE INDEX shift_signatures_replay ON shift_signatures (replay_id);
