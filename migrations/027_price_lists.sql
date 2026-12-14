-- Supplier price lists (ТЗ STERBRUST_SKU_PRICE_MODULE_KAMI_V5).
-- New tables only; catalog, matching and supplier tables are not changed.
-- Files live on disk (PRICE_LISTS_STORAGE_DIR); the database keeps their SHA-256.
BEGIN;

CREATE TABLE price_profiles (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                varchar(64) NOT NULL UNIQUE,
    supplier_id         bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_kind         text NOT NULL,
    source_ref          text NOT NULL DEFAULT '',
    current_version_id  bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT price_profiles_code_ck CHECK (code ~ '^[a-z][a-z0-9_-]{1,63}$'),
    CONSTRAINT price_profiles_source_kind_ck CHECK (source_kind IN ('google_sheets', 'manual'))
);

CREATE TABLE price_profile_versions (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile_id      bigint NOT NULL REFERENCES price_profiles(id) ON DELETE RESTRICT,
    config          jsonb NOT NULL,
    config_sha256   char(64) NOT NULL,
    created_by      bigint,
    reason          text NOT NULL DEFAULT '',
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT price_profile_versions_config_ck CHECK (jsonb_typeof(config) = 'object'),
    CONSTRAINT price_profile_versions_uq UNIQUE (profile_id, config_sha256)
);

ALTER TABLE price_profiles
    ADD CONSTRAINT price_profiles_current_version_fk
    FOREIGN KEY (current_version_id) REFERENCES price_profile_versions(id) ON DELETE RESTRICT;

CREATE TABLE price_runs (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile_id          bigint NOT NULL REFERENCES price_profiles(id) ON DELETE RESTRICT,
    profile_version_id  bigint NOT NULL REFERENCES price_profile_versions(id) ON DELETE RESTRICT,
    parent_run_id       bigint REFERENCES price_runs(id) ON DELETE RESTRICT,
    trigger             text NOT NULL,
    status              text NOT NULL,
    started_by          bigint,
    run_date            date NOT NULL,
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    source_name         text,
    source_sha256       char(64),
    fx                  jsonb,
    summary             jsonb NOT NULL DEFAULT '{}'::jsonb,
    blockers            jsonb NOT NULL DEFAULT '[]'::jsonb,
    warnings            jsonb NOT NULL DEFAULT '[]'::jsonb,
    missing_runs        jsonb NOT NULL DEFAULT '{}'::jsonb,
    kda_content_sha256  char(64),
    error_code          text,
    error_detail        text,
    CONSTRAINT price_runs_trigger_ck CHECK (trigger IN ('fetch', 'upload', 'reprocess', 'reprocess_new_rate', 'schedule')),
    CONSTRAINT price_runs_status_ck CHECK (status IN ('RUNNING', 'READY', 'BLOCKED', 'FETCH_FAILED', 'FAILED')),
    CONSTRAINT price_runs_finished_ck CHECK ((status = 'RUNNING') = (finished_at IS NULL))
);
-- One running run per profile («Профиль занят»).
CREATE UNIQUE INDEX price_runs_one_running_uq ON price_runs (profile_id) WHERE status = 'RUNNING';
CREATE INDEX price_runs_profile_recent_idx ON price_runs (profile_id, id DESC);

CREATE TABLE price_run_files (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          bigint NOT NULL REFERENCES price_runs(id) ON DELETE RESTRICT,
    kind            text NOT NULL,
    filename        text NOT NULL,
    storage_name    text NOT NULL,
    sha256          char(64) NOT NULL,
    size_bytes      bigint NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT price_run_files_kind_ck CHECK (kind IN ('source', 'summary', 'kda', 'site_snapshot')),
    CONSTRAINT price_run_files_storage_ck CHECK (storage_name ~ '^[0-9]+/[a-z_]+\.(xlsx|json)$'),
    CONSTRAINT price_run_files_size_ck CHECK (size_bytes >= 0),
    CONSTRAINT price_run_files_uq UNIQUE (run_id, kind)
);

-- Per-row journal (kept 5 years, V5 §14).
CREATE TABLE price_run_rows (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          bigint NOT NULL REFERENCES price_runs(id) ON DELETE RESTRICT,
    article_key     text NOT NULL,
    article         text NOT NULL,
    status          text NOT NULL,
    target_kind     text,
    target_id       bigint,
    parent_id       bigint,
    source_places   text NOT NULL DEFAULT '',
    price_source    numeric(18,4),
    price_exact     numeric(20,6),
    price_rub       numeric(18,2),
    site_price      numeric(18,4),
    change_ratio    numeric(12,6),
    reserve         integer,
    kimry           integer,
    missing_runs    integer NOT NULL DEFAULT 0,
    reasons         jsonb NOT NULL DEFAULT '[]'::jsonb,
    warnings        jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT price_run_rows_target_kind_ck CHECK (target_kind IS NULL OR target_kind IN ('product', 'offer'))
);
CREATE INDEX price_run_rows_run_idx ON price_run_rows (run_id, status);
CREATE INDEX price_run_rows_article_idx ON price_run_rows (article_key, run_id DESC);

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, INSERT, UPDATE ON price_profiles, price_profile_versions, price_runs, price_run_files, price_run_rows TO rc_runtime;
        GRANT USAGE, SELECT ON SEQUENCE price_profiles_id_seq, price_profile_versions_id_seq, price_runs_id_seq,
            price_run_files_id_seq, price_run_rows_id_seq TO rc_runtime;
    END IF;
END
$grants$;

COMMIT;
