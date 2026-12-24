-- Fresh checks of saved links (source card -> Sterbrust product).  Append-only: a row is added only when the finding
-- changes.  The link itself (source_products.catalog_product_id), product_matches and the manual decisions stay as they are.
-- A CONFLICT row holds the link until a later CONFIRMED row or a later MANUAL_CONFIRMED decision
-- (universal_supplier/link_checks.py).  Additive; nothing existing is rewritten.
BEGIN;

CREATE TABLE existing_link_checks (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id    bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    catalog_product_id   bigint NOT NULL REFERENCES catalog_products(id) ON DELETE CASCADE,
    sterbrust_product_id text NOT NULL,
    outcome              text NOT NULL,
    reason               text NOT NULL,
    conflicts            jsonb NOT NULL DEFAULT '{}'::jsonb,
    evidence             jsonb NOT NULL DEFAULT '{}'::jsonb,
    finding_fingerprint  char(64) NOT NULL,
    source_fingerprint   char(64) NOT NULL,
    target_fingerprint   char(64) NOT NULL,
    policy_version       text NOT NULL,
    checked_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT existing_link_checks_outcome_ck CHECK (outcome IN ('CONFIRMED', 'REVIEW', 'CONFLICT')),
    CONSTRAINT existing_link_checks_json_ck CHECK (jsonb_typeof(conflicts) = 'object' AND jsonb_typeof(evidence) = 'object')
);
CREATE INDEX existing_link_checks_latest_idx ON existing_link_checks (source_product_id, catalog_product_id, id DESC);

COMMENT ON TABLE existing_link_checks IS 'Append-only results of re-checking saved links; a CONFLICT stops price writes through the link';
COMMENT ON COLUMN existing_link_checks.checked_at IS 'clock_timestamp() under the source row lock: a decision made before it did not see this finding';

DO $runtime$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, INSERT ON existing_link_checks TO rc_runtime;
        GRANT USAGE, SELECT ON SEQUENCE existing_link_checks_id_seq TO rc_runtime;
    END IF;
END
$runtime$;

-- Publisher roles: the reference is config/runtime_grants_publisher.json.
DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT SELECT ON public.existing_link_checks TO publisher_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_worker') THEN
        GRANT SELECT ON public.existing_link_checks TO publisher_worker;
    END IF;
END
$grants$;

COMMIT;
