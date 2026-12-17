-- Price wizard for new brands (ТЗ STERBRUST_SKU_JET_MAIHONG_CLAUDE_V2, stage 1).
-- Only adds: KAMI profiles, runs, files and rows keep working unchanged (migration 027 is not edited).
--
-- Decision (docs/PRICE_LISTS.md): brands created in the wizard live in their own table `price_brands`,
-- not in `brands`.  `brands` takes part in product matching (catalog_products.brand_id,
-- catalog_product_identifiers.brand_id, brand_aliases); a price-list brand must not change its results.
-- `price_brands.matching_brand_id` can link a row to `brands` later.
BEGIN;

CREATE TABLE price_brands (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    display_name        text NOT NULL,
    normalized_name     text NOT NULL,
    matching_brand_id   bigint REFERENCES brands(id) ON DELETE SET NULL,
    created_by          bigint,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT price_brands_name_ck CHECK (char_length(btrim(display_name)) BETWEEN 1 AND 100),
    CONSTRAINT price_brands_normalized_uq UNIQUE (normalized_name)
);

-- A profile belongs to a brand or to a supplier (KAMI keeps its supplier).
ALTER TABLE price_profiles ADD COLUMN brand_id bigint REFERENCES price_brands(id) ON DELETE RESTRICT;
ALTER TABLE price_profiles ALTER COLUMN supplier_id DROP NOT NULL;
ALTER TABLE price_profiles DROP CONSTRAINT price_profiles_source_kind_ck;
ALTER TABLE price_profiles ADD CONSTRAINT price_profiles_source_kind_ck
    CHECK (source_kind IN ('google_sheets', 'manual', 'yandex_disk', 'url'));
ALTER TABLE price_profiles ADD CONSTRAINT price_profiles_owner_ck
    CHECK (brand_id IS NOT NULL OR supplier_id IS NOT NULL);
CREATE INDEX price_profiles_brand_idx ON price_profiles (brand_id) WHERE brand_id IS NOT NULL;

ALTER TABLE price_runs DROP CONSTRAINT price_runs_trigger_ck;
ALTER TABLE price_runs ADD CONSTRAINT price_runs_trigger_ck
    CHECK (trigger IN ('fetch', 'upload', 'reprocess', 'reprocess_new_rate', 'schedule',
                       'yandex_fetch', 'url_fetch', 'test'));

ALTER TABLE price_run_files DROP CONSTRAINT price_run_files_kind_ck;
ALTER TABLE price_run_files ADD CONSTRAINT price_run_files_kind_ck
    CHECK (kind IN ('source', 'summary', 'kda', 'site_snapshot', 'report'));
ALTER TABLE price_run_files DROP CONSTRAINT price_run_files_storage_ck;
ALTER TABLE price_run_files ADD CONSTRAINT price_run_files_storage_ck
    CHECK (storage_name ~ '^[0-9]+/[a-z_]+\.(xlsx|xls|csv|xml|yml|json)$');

-- Rows of runs of generic profiles.  `price_run_rows` (KAMI columns reserve/kimry) is not touched.
CREATE TABLE price_run_generic_rows (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          bigint NOT NULL REFERENCES price_runs(id) ON DELETE RESTRICT,
    sheet           text NOT NULL DEFAULT '',
    source_row      integer,
    row_key         text NOT NULL DEFAULT '',
    status          text NOT NULL,
    target_kind     text,
    target_id       bigint,
    parent_id       bigint,
    "values"        jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_values   jsonb NOT NULL DEFAULT '{}'::jsonb,
    reasons         jsonb NOT NULL DEFAULT '[]'::jsonb,
    warnings        jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT price_run_generic_rows_target_kind_ck CHECK (target_kind IS NULL OR target_kind IN ('product', 'offer')),
    CONSTRAINT price_run_generic_rows_json_ck CHECK (jsonb_typeof("values") = 'object' AND jsonb_typeof(source_values) = 'object')
);
CREATE INDEX price_run_generic_rows_run_idx ON price_run_generic_rows (run_id, status);
CREATE INDEX price_run_generic_rows_key_idx ON price_run_generic_rows (row_key, run_id DESC);
CREATE INDEX price_run_generic_rows_target_idx ON price_run_generic_rows (target_kind, target_id) WHERE target_id IS NOT NULL;

-- Processing rules («Своя обработка»): JSON recipes, never executed as code.
CREATE TABLE price_profile_recipes (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile_id      bigint NOT NULL REFERENCES price_profiles(id) ON DELETE RESTRICT,
    version         integer NOT NULL,
    body            jsonb NOT NULL,
    sha256          char(64) NOT NULL,
    state           text NOT NULL DEFAULT 'DRAFT',
    created_by      bigint,
    created_at      timestamptz NOT NULL DEFAULT now(),
    tested_run_id   bigint REFERENCES price_runs(id) ON DELETE SET NULL,
    activated_by    bigint,
    activated_at    timestamptz,
    CONSTRAINT price_profile_recipes_state_ck CHECK (state IN ('DRAFT', 'ACTIVE', 'RETIRED')),
    CONSTRAINT price_profile_recipes_body_ck CHECK (jsonb_typeof(body) = 'object'),
    CONSTRAINT price_profile_recipes_version_uq UNIQUE (profile_id, version),
    CONSTRAINT price_profile_recipes_active_ck CHECK ((state = 'ACTIVE') = (activated_at IS NOT NULL) OR state = 'RETIRED')
);
-- At most one ACTIVE and one DRAFT recipe per profile.
CREATE UNIQUE INDEX price_profile_recipes_one_active_uq ON price_profile_recipes (profile_id) WHERE state = 'ACTIVE';
CREATE UNIQUE INDEX price_profile_recipes_one_draft_uq ON price_profile_recipes (profile_id) WHERE state = 'DRAFT';

-- Confirmed «supplier code -> site product» links, kept in SKU (nothing is written to the site).
CREATE TABLE price_match_links (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile_id      bigint NOT NULL REFERENCES price_profiles(id) ON DELETE RESTRICT,
    code            text NOT NULL,
    target_kind     text NOT NULL,
    target_id       bigint NOT NULL,
    confirmed_by    bigint,
    confirmed_at    timestamptz NOT NULL DEFAULT now(),
    active          boolean NOT NULL DEFAULT true,
    CONSTRAINT price_match_links_code_ck CHECK (btrim(code) <> ''),
    CONSTRAINT price_match_links_kind_ck CHECK (target_kind IN ('product', 'offer'))
);
-- One code, one active link per profile.
CREATE UNIQUE INDEX price_match_links_active_uq ON price_match_links (profile_id, code) WHERE active;

-- Shared snapshot of the site catalog (full read takes about 3 minutes).  Files live under
-- PRICE_LISTS_STORAGE_DIR/snapshots/<id>/; the database keeps checksums.
CREATE TABLE price_catalog_snapshots (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    taken_at        timestamptz NOT NULL DEFAULT now(),
    property_ids    integer[] NOT NULL DEFAULT '{}',
    counts          jsonb NOT NULL DEFAULT '{}'::jsonb,
    items_sha256    char(64) NOT NULL,
    items_size      bigint NOT NULL,
    meta_sha256     char(64) NOT NULL,
    meta_size       bigint NOT NULL,
    created_by      bigint,
    CONSTRAINT price_catalog_snapshots_counts_ck CHECK (jsonb_typeof(counts) = 'object')
);
CREATE INDEX price_catalog_snapshots_taken_idx ON price_catalog_snapshots (taken_at DESC);

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT SELECT, INSERT, UPDATE ON price_brands, price_run_generic_rows, price_profile_recipes, price_match_links,
            price_catalog_snapshots TO rc_runtime;
        GRANT USAGE, SELECT ON SEQUENCE price_brands_id_seq, price_run_generic_rows_id_seq, price_profile_recipes_id_seq,
            price_match_links_id_seq, price_catalog_snapshots_id_seq TO rc_runtime;
    END IF;
END
$grants$;

COMMIT;
