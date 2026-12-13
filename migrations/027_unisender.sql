CREATE TABLE unisender_connection (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    revision bigint NOT NULL CHECK (revision >= 0),
    enabled boolean NOT NULL DEFAULT false,
    encrypted_key bytea,
    key_version text,
    checked_at timestamptz,
    check_ok boolean,
    checkpoint timestamptz,
    CHECK ((encrypted_key IS NULL) = (key_version IS NULL)),
    CHECK (NOT enabled OR encrypted_key IS NOT NULL)
);
INSERT INTO unisender_connection (revision) VALUES (0);

CREATE TABLE unisender_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    revision bigint NOT NULL,
    operator_id bigint NOT NULL,
    preview_id bigint UNIQUE REFERENCES unisender_runs(id),
    kind text NOT NULL CHECK (kind IN ('preview', 'apply')),
    state text NOT NULL CHECK (state IN ('queued', 'running', 'reconcile', 'review', 'complete', 'stopped')),
    requested_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    cutoff timestamptz,
    rules_version text NOT NULL,
    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    reason text,
    finished_at timestamptz,
    CHECK ((kind = 'apply') = (preview_id IS NOT NULL))
);
CREATE UNIQUE INDEX unisender_one_open_run ON unisender_runs ((true))
    WHERE state IN ('queued', 'running', 'reconcile', 'review');
CREATE INDEX unisender_previews_by_revision ON unisender_runs (revision, id DESC)
    WHERE kind = 'preview' AND state = 'complete';

CREATE TABLE unisender_batches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES unisender_runs(id),
    target smallint NOT NULL CHECK (target IN (911, 912)),
    contact_count smallint NOT NULL CHECK (contact_count BETWEEN 1 AND 20),
    receipt jsonb NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'verified')),
    created_at timestamptz NOT NULL DEFAULT now(),
    verified_at timestamptz,
    contradiction boolean NOT NULL DEFAULT false,
    phone_count smallint NOT NULL DEFAULT 0,
    ip_changes smallint NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX unisender_pending_batch ON unisender_batches ((true)) WHERE state = 'pending';
CREATE INDEX unisender_run_batches ON unisender_batches (run_id, id);

CREATE TABLE unisender_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    operator_id bigint NOT NULL,
    action text NOT NULL,
    run_id bigint REFERENCES unisender_runs(id),
    happened_at timestamptz NOT NULL DEFAULT now()
);

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, UPDATE ON unisender_connection TO rc_runtime;
        GRANT SELECT, INSERT, UPDATE ON unisender_runs, unisender_batches TO rc_runtime;
        GRANT INSERT ON unisender_events TO rc_runtime;
        GRANT USAGE ON SEQUENCE unisender_runs_id_seq, unisender_batches_id_seq,
            unisender_events_id_seq TO rc_runtime;
    END IF;
END
$grants$;
