-- Global rule for HTTP redirects of supplier collection (ADR-040).
-- Additive.  A supplier keeps its own exception in suppliers.crawl_settings->'source_access'.
BEGIN;

-- Append-only: the newest row is the rule in force, older rows are the history.
CREATE TABLE IF NOT EXISTS source_redirect_settings (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    follow     boolean NOT NULL,
    max_hops   smallint NOT NULL,
    changed_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT source_redirect_settings_hops_ck CHECK (max_hops BETWEEN 0 AND 10)
);

COMMENT ON TABLE source_redirect_settings IS 'Append-only global redirect rule of supplier collection; the newest row is in force';

-- The default is written once.  A repeated migration never resets a saved value.
INSERT INTO source_redirect_settings (follow, max_hops)
SELECT true, 5 WHERE NOT EXISTS (SELECT 1 FROM source_redirect_settings);

DO $runtime$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, INSERT ON source_redirect_settings TO rc_runtime;
        GRANT USAGE, SELECT ON SEQUENCE source_redirect_settings_id_seq TO rc_runtime;
    END IF;
END
$runtime$;

COMMIT;
