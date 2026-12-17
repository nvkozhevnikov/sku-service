-- Publisher schema (ТЗ TZ_PUBLISHER_MCP.md §7.1, ADR-028).
-- New schema only: no existing table is changed.  The publisher writes nothing
-- on a site from this migration; every switch stays NO (PUBLISHER_*).
-- No secret values live here: targets.secret_file is a bare file name that the
-- worker resolves inside runtime-secrets.
BEGIN;

CREATE SCHEMA publisher;

CREATE TABLE publisher.targets (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code            varchar(64) NOT NULL UNIQUE,
    kind            text NOT NULL,
    base_url        text,
    secret_file     text,
    enabled         boolean NOT NULL DEFAULT false,
    rate_limit_rps  numeric(6,2) NOT NULL DEFAULT 2,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT targets_code_ck CHECK (code ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT targets_kind_ck CHECK (kind IN ('site', 'file', 'ads', 'email')),
    CONSTRAINT targets_base_url_ck CHECK (base_url IS NULL OR base_url ~ '^https://'),
    CONSTRAINT targets_secret_file_ck CHECK (secret_file IS NULL OR secret_file ~ '^[A-Za-z0-9._-]{1,128}$'),
    CONSTRAINT targets_rate_ck CHECK (rate_limit_rps > 0 AND rate_limit_rps <= 50)
);

CREATE TABLE publisher.field_policies (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id           bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    field_kind          text NOT NULL,
    policy              text NOT NULL,
    first_publish_mode  text,
    min_match_level     text,
    needs_review        boolean NOT NULL DEFAULT false,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT field_policies_uq UNIQUE (target_id, field_kind),
    CONSTRAINT field_policies_kind_ck CHECK (field_kind ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT field_policies_policy_ck CHECK (policy IN ('sku', 'human', 'site')),
    CONSTRAINT field_policies_mode_ck CHECK (first_publish_mode IS NULL
        OR first_publish_mode IN ('overwrite', 'only_empty', 'do_not_touch', 'new_only', 'never')),
    CONSTRAINT field_policies_level_ck CHECK (min_match_level IS NULL OR min_match_level IN ('auto_strict', 'operator')),
    -- A field the site owns is never written and needs no match level.
    CONSTRAINT field_policies_site_never_ck CHECK (policy <> 'site' OR (first_publish_mode = 'never' AND min_match_level IS NULL)),
    -- CODE and SEO fields belong to the site for good (TZ 8.1): no setting can hand them to SKU.
    CONSTRAINT field_policies_code_seo_ck CHECK (field_kind NOT IN ('code', 'seo') OR policy = 'site')
);

CREATE TABLE publisher.source_priority (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id       bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    field_kind      text NOT NULL,
    scope           text NOT NULL DEFAULT 'all',
    supplier_order  text[] NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_priority_uq UNIQUE (target_id, field_kind, scope),
    CONSTRAINT source_priority_order_ck CHECK (cardinality(supplier_order) >= 1)
);

CREATE TABLE publisher.price_rules (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id           bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    scope               text NOT NULL DEFAULT 'all',
    price_type          text NOT NULL,
    selection           text NOT NULL DEFAULT 'source_priority',
    markup              numeric(9,6) NOT NULL DEFAULT 1,
    vat_mode            text NOT NULL DEFAULT 'as_is',
    rounding            numeric(10,2) NOT NULL DEFAULT 1,
    min_change_pct      numeric(6,3) NOT NULL DEFAULT 1,
    max_fx_age_days     integer NOT NULL DEFAULT 3,
    enabled             boolean NOT NULL DEFAULT false,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT price_rules_uq UNIQUE (target_id, scope),
    CONSTRAINT price_rules_price_type_ck CHECK (price_type IN ('RRP', 'retail', 'wholesale', 'dealer', 'promo')),
    CONSTRAINT price_rules_selection_ck CHECK (selection IN ('source_priority', 'max', 'min')),
    CONSTRAINT price_rules_vat_ck CHECK (vat_mode IN ('as_is', 'add_vat', 'strip_vat')),
    CONSTRAINT price_rules_markup_ck CHECK (markup > 0),
    CONSTRAINT price_rules_rounding_ck CHECK (rounding > 0),
    CONSTRAINT price_rules_change_ck CHECK (min_change_pct >= 0),
    CONSTRAINT price_rules_fx_age_ck CHECK (max_fx_age_days >= 0)
);

CREATE TABLE publisher.availability_map (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id           bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    availability_state  text NOT NULL,
    ship_days_max       integer,
    quantity            text NOT NULL DEFAULT 'sum',
    site_label          text NOT NULL,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT availability_map_uq UNIQUE (target_id, availability_state),
    CONSTRAINT availability_map_state_ck CHECK (availability_state IN ('in_stock', 'ship_days', 'on_order', 'out', 'unknown')),
    CONSTRAINT availability_map_quantity_ck CHECK (quantity IN ('sum', 'zero', 'keep')),
    CONSTRAINT availability_map_days_ck CHECK (ship_days_max IS NULL OR ship_days_max >= 0),
    CONSTRAINT availability_map_label_ck CHECK (btrim(site_label) <> '')
);

CREATE TABLE publisher.property_map (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id               bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    canonical_property_id   bigint NOT NULL REFERENCES public.canonical_properties(id) ON DELETE RESTRICT,
    target_property_id      text NOT NULL,
    target_code             text NOT NULL,
    unit                    text,
    value_map               jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT property_map_uq UNIQUE (target_id, canonical_property_id),
    CONSTRAINT property_map_value_map_ck CHECK (jsonb_typeof(value_map) = 'object')
);

CREATE TABLE publisher.section_map (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id               bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    supplier_category_id    bigint NOT NULL REFERENCES public.supplier_categories(id) ON DELETE RESTRICT,
    target_section_id       text NOT NULL,
    confirmed_by            bigint NOT NULL REFERENCES public.app_users(id) ON DELETE RESTRICT,
    confirmed_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT section_map_uq UNIQUE (target_id, supplier_category_id)
);

CREATE TABLE publisher.foreign_writers (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id   bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    writer      text NOT NULL,
    scope       jsonb NOT NULL DEFAULT '{}'::jsonb,
    fields      text[] NOT NULL DEFAULT '{}',
    source      text NOT NULL,
    seen_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT foreign_writers_uq UNIQUE (target_id, writer),
    CONSTRAINT foreign_writers_writer_ck CHECK (writer ~ '^[a-z0-9_]+(:[A-Za-z0-9_.-]+)?$'),
    CONSTRAINT foreign_writers_scope_ck CHECK (jsonb_typeof(scope) = 'object'),
    CONSTRAINT foreign_writers_source_ck CHECK (source IN ('registry.php', 'manual'))
);

CREATE TABLE publisher.product_locks (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id       bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    target_ref_kind text NOT NULL,
    target_ref_id   text NOT NULL,
    fields          text[] NOT NULL DEFAULT '{}',
    reason          text NOT NULL,
    user_id         bigint NOT NULL REFERENCES public.app_users(id) ON DELETE RESTRICT,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT product_locks_uq UNIQUE (target_id, target_ref_kind, target_ref_id),
    CONSTRAINT product_locks_kind_ck CHECK (target_ref_kind IN ('product', 'offer')),
    CONSTRAINT product_locks_reason_ck CHECK (btrim(reason) <> '')
);

CREATE TABLE publisher.published_state (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id       bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    target_ref_kind text NOT NULL,
    target_ref_id   text NOT NULL,
    field_key       text NOT NULL,
    value_hash      char(64) NOT NULL,
    value           jsonb,
    published_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT published_state_uq UNIQUE (target_id, target_ref_kind, target_ref_id, field_key),
    CONSTRAINT published_state_kind_ck CHECK (target_ref_kind IN ('product', 'offer')),
    CONSTRAINT published_state_hash_ck CHECK (value_hash ~ '^[0-9a-f]{64}$')
);

CREATE TABLE publisher.standing_rules (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id           bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    field_kind          text NOT NULL,
    condition           jsonb NOT NULL,
    max_items_per_day   integer NOT NULL DEFAULT 3000,
    approved_by         bigint NOT NULL REFERENCES public.app_users(id) ON DELETE RESTRICT,
    approved_at         timestamptz NOT NULL DEFAULT now(),
    expires_at          timestamptz NOT NULL DEFAULT now() + interval '90 days',
    enabled             boolean NOT NULL DEFAULT false,
    CONSTRAINT standing_rules_condition_ck CHECK (jsonb_typeof(condition) = 'object'),
    CONSTRAINT standing_rules_limit_ck CHECK (max_items_per_day >= 1),
    -- TZ 11.1: the first standing rules cover prices and stock only.
    CONSTRAINT standing_rules_field_ck CHECK (field_kind IN ('price', 'quantity', 'availability_label')),
    CONSTRAINT standing_rules_expiry_ck CHECK (expires_at > approved_at)
);

CREATE TABLE publisher.plans (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id       bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    kind            text NOT NULL,
    status          text NOT NULL DEFAULT 'draft',
    created_by      bigint REFERENCES public.app_users(id) ON DELETE SET NULL,
    source          text NOT NULL,
    summary         jsonb NOT NULL DEFAULT '{}'::jsonb,
    risk_level      text NOT NULL DEFAULT 'low',
    valid_until     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT plans_kind_ck CHECK (kind IN ('price_stock', 'content', 'badges', 'new_products', 'retire', 'news', 'promotion', 'revert')),
    CONSTRAINT plans_status_ck CHECK (status IN ('draft', 'in_review', 'approved', 'applying', 'applied',
                                                 'partially_failed', 'verified', 'reverted', 'rejected')),
    CONSTRAINT plans_source_ck CHECK (source IN ('agent', 'schedule', 'panel')),
    CONSTRAINT plans_risk_ck CHECK (risk_level IN ('low', 'medium', 'high')),
    CONSTRAINT plans_summary_ck CHECK (jsonb_typeof(summary) = 'object')
);
CREATE INDEX plans_target_status_idx ON publisher.plans (target_id, status, id DESC);

CREATE TABLE publisher.plan_items (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id             bigint NOT NULL REFERENCES publisher.plans(id) ON DELETE RESTRICT,
    target_ref_kind     text NOT NULL,
    target_ref_id       text NOT NULL,
    field_key           text NOT NULL,
    old_value           jsonb,
    new_value           jsonb,
    evidence            jsonb NOT NULL DEFAULT '{}'::jsonb,
    readiness           text NOT NULL DEFAULT 'green',
    flags               text[] NOT NULL DEFAULT '{}',
    decision            text NOT NULL DEFAULT 'pending',
    standing_rule_id    bigint REFERENCES publisher.standing_rules(id) ON DELETE RESTRICT,
    idempotency_key     text NOT NULL,
    apply_state         text NOT NULL DEFAULT 'pending',
    CONSTRAINT plan_items_key_uq UNIQUE (plan_id, idempotency_key),
    CONSTRAINT plan_items_kind_ck CHECK (target_ref_kind IN ('product', 'offer')),
    CONSTRAINT plan_items_readiness_ck CHECK (readiness IN ('green', 'yellow', 'red')),
    CONSTRAINT plan_items_decision_ck CHECK (decision IN ('pending', 'approved', 'rejected')),
    CONSTRAINT plan_items_apply_state_ck CHECK (apply_state IN ('pending', 'applied', 'failed', 'stale', 'skipped')),
    CONSTRAINT plan_items_evidence_ck CHECK (jsonb_typeof(evidence) = 'object'),
    -- A red item is never approved, by a person or by a rule.
    CONSTRAINT plan_items_red_ck CHECK (readiness <> 'red' OR decision <> 'approved'),
    -- Only a standing rule sets standing_rule_id, and only on an approved item.
    CONSTRAINT plan_items_rule_ck CHECK (standing_rule_id IS NULL OR decision = 'approved')
);
CREATE INDEX plan_items_plan_idx ON publisher.plan_items (plan_id, decision);
CREATE INDEX plan_items_ref_idx ON publisher.plan_items (target_ref_kind, target_ref_id);

CREATE TABLE publisher.plan_decisions (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id     bigint NOT NULL REFERENCES publisher.plans(id) ON DELETE RESTRICT,
    item_id     bigint REFERENCES publisher.plan_items(id) ON DELETE RESTRICT,
    filter      jsonb,
    decision    text NOT NULL,
    user_id     bigint NOT NULL REFERENCES public.app_users(id) ON DELETE RESTRICT,
    comment     text NOT NULL DEFAULT '',
    at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT plan_decisions_decision_ck CHECK (decision IN ('approve', 'reject', 'submit', 'revert')),
    CONSTRAINT plan_decisions_filter_ck CHECK (filter IS NULL OR jsonb_typeof(filter) = 'object')
);

CREATE TABLE publisher.apply_runs (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id         bigint NOT NULL REFERENCES publisher.plans(id) ON DELETE RESTRICT,
    mode            text NOT NULL,
    status          text NOT NULL DEFAULT 'running',
    items_total     integer NOT NULL DEFAULT 0,
    items_applied   integer NOT NULL DEFAULT 0,
    items_failed    integer NOT NULL DEFAULT 0,
    items_stale     integer NOT NULL DEFAULT 0,
    items_skipped   integer NOT NULL DEFAULT 0,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    CONSTRAINT apply_runs_mode_ck CHECK (mode IN ('dry_run', 'canary', 'full')),
    CONSTRAINT apply_runs_status_ck CHECK (status IN ('running', 'succeeded', 'partially_failed', 'failed', 'paused')),
    CONSTRAINT apply_runs_counts_ck CHECK (items_total >= 0 AND items_applied >= 0 AND items_failed >= 0
                                           AND items_stale >= 0 AND items_skipped >= 0)
);

-- Append-only journal (TZ 5.6).  Only publisher_worker holds INSERT and SELECT;
-- nobody holds UPDATE or DELETE, and a trigger refuses both even for the owner.
CREATE TABLE publisher.apply_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES publisher.apply_runs(id) ON DELETE RESTRICT,
    item_id     bigint NOT NULL REFERENCES publisher.plan_items(id) ON DELETE RESTRICT,
    request     jsonb,
    response    jsonb,
    before      jsonb,
    after       jsonb,
    verified    boolean NOT NULL DEFAULT false,
    at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX apply_log_run_idx ON publisher.apply_log (run_id, id);

CREATE FUNCTION publisher.apply_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'publisher.apply_log is append-only';
END;
$$;
CREATE TRIGGER apply_log_no_row_change BEFORE UPDATE OR DELETE ON publisher.apply_log
    FOR EACH ROW EXECUTE FUNCTION publisher.apply_log_append_only();
CREATE TRIGGER apply_log_no_truncate BEFORE TRUNCATE ON publisher.apply_log
    FOR EACH STATEMENT EXECUTE FUNCTION publisher.apply_log_append_only();

-- Panel and MCP read the journal through this view, never the table.
CREATE VIEW publisher.apply_log_v AS
    SELECT id, run_id, item_id, request, response, before, after, verified, at FROM publisher.apply_log;

CREATE TABLE publisher.media_assets (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_url  text,
    sha256      char(64) NOT NULL,
    width       integer,
    height      integer,
    mime        text NOT NULL,
    path        text NOT NULL,
    checks      jsonb NOT NULL DEFAULT '{}'::jsonb,
    role        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT media_assets_sha_ck CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT media_assets_role_ck CHECK (role IN ('source', 'before', 'after')),
    CONSTRAINT media_assets_mime_ck CHECK (mime IN ('image/jpeg', 'image/png', 'image/webp')),
    CONSTRAINT media_assets_checks_ck CHECK (jsonb_typeof(checks) = 'object')
);
CREATE INDEX media_assets_sha_idx ON publisher.media_assets (sha256);

-- Cache of the DWH mart (TZ 7.3).  No personal data, no margin on the site.
CREATE TABLE publisher.dwh_product_signals (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bitrix_id               bigint NOT NULL UNIQUE,
    sku_catalog_product_id  bigint,
    ones_ref                text,
    sales_qty_90d           numeric(18,3),
    sales_revenue_90d       numeric(18,2),
    quotes_90d              integer,
    site_orders_90d         integer,
    demand_without_product  integer,
    purchase_price          numeric(18,4),
    purchase_price_at       timestamptz,
    refreshed_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE publisher.site_snapshot_state (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_id       bigint NOT NULL REFERENCES publisher.targets(id) ON DELETE RESTRICT,
    kind            text NOT NULL,
    refreshed_at    timestamptz NOT NULL,
    rows            integer NOT NULL DEFAULT 0,
    CONSTRAINT site_snapshot_state_uq UNIQUE (target_id, kind),
    CONSTRAINT site_snapshot_state_rows_ck CHECK (rows >= 0)
);

CREATE TABLE publisher.mcp_clients (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name            text NOT NULL UNIQUE,
    token_hash      char(64) NOT NULL UNIQUE,
    scopes          text[] NOT NULL DEFAULT '{read}',
    user_id         bigint NOT NULL REFERENCES public.app_users(id) ON DELETE RESTRICT,
    enabled         boolean NOT NULL DEFAULT true,
    last_used_at    timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT mcp_clients_name_ck CHECK (name ~ '^[a-z][a-z0-9_.-]{1,63}$'),
    CONSTRAINT mcp_clients_hash_ck CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    -- TZ 10.1: approve, apply, channels.upload and rule management can never be granted to a client.
    CONSTRAINT mcp_clients_scopes_ck CHECK (cardinality(scopes) >= 1 AND scopes <@ ARRAY['read', 'draft', 'review_note']::text[])
);

-- Initial target and field owners (TZ 8.1).  The target starts disabled.
INSERT INTO publisher.targets (code, kind, base_url, secret_file, enabled)
VALUES ('sterbrust_bitrix', 'site', 'https://sterbrust.com', 'sterbrust_publisher_webhook', false);

INSERT INTO publisher.field_policies (target_id, field_kind, policy, first_publish_mode, min_match_level, needs_review)
SELECT t.id, v.field_kind, v.policy, v.mode, v.level, v.review
FROM publisher.targets t
CROSS JOIN (VALUES
    ('price',              'sku',   'overwrite',    'auto_strict', false),
    ('quantity',           'sku',   'overwrite',    'auto_strict', false),
    ('availability_label', 'sku',   'overwrite',    'auto_strict', false),
    ('properties',         'sku',   'only_empty',   'auto_strict', false),
    ('description',        'sku',   'only_empty',   'operator',    true),
    ('main_image',         'sku',   'only_empty',   'operator',    true),
    ('gallery',            'sku',   'only_empty',   'operator',    true),
    ('badges',             'sku',   NULL,           'auto_strict', false),
    ('name',               'sku',   'do_not_touch', 'operator',    true),
    ('brand',              'sku',   'only_empty',   'operator',    true),
    ('section',            'human', 'new_only',     'operator',    false),
    ('active',             'sku',   NULL,           'operator',    true),
    ('code',               'site',  'never',        NULL,          false),
    ('seo',                'site',  'never',        NULL,          false)
) AS v(field_kind, policy, mode, level, review)
WHERE t.code = 'sterbrust_bitrix';

-- Grants only when the roles exist, so a scratch or CI database applies the
-- schema.  Roles are created by the database owner (RUNBOOK §6.3), never here.
DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT USAGE ON SCHEMA publisher TO publisher_app;
        GRANT SELECT ON ALL TABLES IN SCHEMA publisher TO publisher_app;
        REVOKE SELECT ON publisher.apply_log FROM publisher_app;
        GRANT INSERT, UPDATE ON publisher.field_policies, publisher.source_priority, publisher.price_rules,
            publisher.availability_map, publisher.property_map, publisher.section_map, publisher.foreign_writers,
            publisher.product_locks, publisher.standing_rules, publisher.plans, publisher.plan_items,
            publisher.plan_decisions, publisher.mcp_clients, publisher.targets TO publisher_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA publisher TO publisher_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_worker') THEN
        GRANT USAGE ON SCHEMA publisher TO publisher_worker;
        GRANT SELECT ON ALL TABLES IN SCHEMA publisher TO publisher_worker;
        GRANT INSERT ON publisher.apply_log TO publisher_worker;
        GRANT INSERT, UPDATE ON publisher.apply_runs, publisher.published_state, publisher.media_assets,
            publisher.site_snapshot_state, publisher.dwh_product_signals, publisher.foreign_writers TO publisher_worker;
        GRANT UPDATE ON publisher.plans, publisher.plan_items TO publisher_worker;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA publisher TO publisher_worker;
    END IF;
END
$grants$;

COMMIT;
