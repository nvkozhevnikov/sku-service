-- Pilot of automatic matching (ADR-034): for a supplier in pilot mode new links are written only for the listed products.
-- Additive.  A supplier without a row works as before.
BEGIN;

-- Append-only: the newest row of a supplier is its setting, older rows are the history.
CREATE TABLE matching_pilots (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id  bigint NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    active       boolean NOT NULL,
    external_ids text[] NOT NULL DEFAULT '{}',
    changed_by   bigint REFERENCES app_users(id) ON DELETE SET NULL,
    changed_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT matching_pilots_ids_ck CHECK (array_position(external_ids, NULL) IS NULL AND cardinality(external_ids) <= 50),
    CONSTRAINT matching_pilots_off_ck CHECK (active OR cardinality(external_ids) = 0)
);
CREATE INDEX matching_pilots_latest_idx ON matching_pilots (supplier_id, id DESC);

-- Exact matches the pilot did not write.  One row per source product, replaced by its next matching.
CREATE TABLE matching_pilot_held (
    source_product_id    bigint PRIMARY KEY REFERENCES source_products(id) ON DELETE CASCADE,
    sterbrust_product_id text NOT NULL,
    match_method         text NOT NULL,
    found_at             timestamptz NOT NULL DEFAULT clock_timestamp()
);

COMMENT ON TABLE matching_pilots IS 'Append-only pilot settings of automatic matching; the newest row of a supplier is in force';
COMMENT ON TABLE matching_pilot_held IS 'Exact matches found but not written because the product is not on the pilot list';

DO $runtime$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, INSERT ON matching_pilots TO rc_runtime;
        GRANT USAGE, SELECT ON SEQUENCE matching_pilots_id_seq TO rc_runtime;
        GRANT SELECT, INSERT, UPDATE, DELETE ON matching_pilot_held TO rc_runtime;
    END IF;
END
$runtime$;

COMMIT;
