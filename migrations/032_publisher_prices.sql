-- Publisher stage E2.1 (ТЗ STERBRUST_SKU_E2_REST_PRICE_UPDATE, ADR-030): prices over REST.
-- Additive: new columns, new tables, wider CHECK lists.  No existing row changes its meaning, every rule starts as
-- «external / hold», the target stays disabled and nothing writes to a site from this migration.
BEGIN;

-- ---- the price rule becomes the full setting of one price source ----
-- scope: 'supplier:<suppliers.code>' (cards and offers of SKU) or 'prices:<price_profiles.code>' (a price list).
ALTER TABLE publisher.price_rules
    ADD COLUMN title                text NOT NULL DEFAULT '',
    ADD COLUMN mode                 text NOT NULL DEFAULT 'external',
    ADD COLUMN owner                text NOT NULL DEFAULT 'hold',
    ADD COLUMN owner_note           text NOT NULL DEFAULT '',
    ADD COLUMN owner_by             bigint REFERENCES public.app_users(id) ON DELETE RESTRICT,
    ADD COLUMN owner_at             timestamptz,
    ADD COLUMN source_price_type    text,
    ADD COLUMN source_vat_included  boolean,
    ADD COLUMN allow_fx             boolean NOT NULL DEFAULT false,
    ADD COLUMN allow_partial        boolean NOT NULL DEFAULT false,
    ADD COLUMN freshness_hours      integer,
    ADD COLUMN review_change_pct    numeric(6,3),
    ADD COLUMN max_changed_share    numeric(5,4),
    ADD COLUMN max_rows_drop_share  numeric(5,4),
    ADD COLUMN max_items_per_run    integer,
    ADD COLUMN plan_ttl_minutes     integer,
    ADD COLUMN schedule_kind        text NOT NULL DEFAULT 'off',
    ADD COLUMN schedule_time        text,
    ADD COLUMN version              integer NOT NULL DEFAULT 1,
    ADD COLUMN approved_by          bigint REFERENCES public.app_users(id) ON DELETE RESTRICT,
    ADD COLUMN approved_at          timestamptz,
    ADD CONSTRAINT price_rules_mode_ck CHECK (mode IN ('external', 'preview', 'rest_manual', 'rest_auto', 'stopped')),
    ADD CONSTRAINT price_rules_owner_ck CHECK (owner IN ('external', 'sku_rest', 'hold')),
    ADD CONSTRAINT price_rules_owner_stamp_ck CHECK (owner <> 'sku_rest'
        OR (owner_by IS NOT NULL AND owner_at IS NOT NULL AND btrim(owner_note) <> '')),
    ADD CONSTRAINT price_rules_source_type_ck CHECK (source_price_type IS NULL
        OR source_price_type IN ('RRP', 'retail', 'wholesale', 'dealer', 'promo')),
    ADD CONSTRAINT price_rules_limits_ck CHECK (
        (freshness_hours IS NULL OR freshness_hours BETWEEN 1 AND 8760)
        AND (review_change_pct IS NULL OR review_change_pct > 0)
        AND (max_changed_share IS NULL OR (max_changed_share > 0 AND max_changed_share <= 1))
        AND (max_rows_drop_share IS NULL OR (max_rows_drop_share > 0 AND max_rows_drop_share <= 1))
        AND (max_items_per_run IS NULL OR max_items_per_run BETWEEN 1 AND 5000)
        AND (plan_ttl_minutes IS NULL OR plan_ttl_minutes BETWEEN 5 AND 1440)),
    ADD CONSTRAINT price_rules_schedule_ck CHECK (schedule_kind IN ('off', 'daily', 'after_success')
        AND (schedule_time IS NULL OR schedule_time ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$')
        AND (schedule_kind <> 'daily' OR schedule_time IS NOT NULL)),
    -- Writing over REST needs an approved rule, the handed-over ownership and every limit spelled out (no hidden defaults).
    ADD CONSTRAINT price_rules_rest_ck CHECK (mode NOT IN ('rest_manual', 'rest_auto') OR (
        owner = 'sku_rest' AND approved_at IS NOT NULL AND freshness_hours IS NOT NULL AND review_change_pct IS NOT NULL
        AND max_changed_share IS NOT NULL AND max_rows_drop_share IS NOT NULL AND max_items_per_run IS NOT NULL
        AND plan_ttl_minutes IS NOT NULL));

-- ---- plans ----
ALTER TABLE publisher.plans
    ADD COLUMN price_rule_id    bigint REFERENCES publisher.price_rules(id) ON DELETE RESTRICT,
    ADD COLUMN rule_version     integer,
    ADD COLUMN content_sha256   char(64),
    ADD COLUMN reverts_run_id   bigint REFERENCES publisher.apply_runs(id) ON DELETE RESTRICT,
    DROP CONSTRAINT plans_status_ck,
    ADD CONSTRAINT plans_status_ck CHECK (status IN ('building', 'draft', 'in_review', 'approved', 'applying', 'applied',
        'partially_failed', 'verified', 'reverted', 'rejected', 'cancelled', 'failed'));
CREATE INDEX plans_price_rule_idx ON publisher.plans (price_rule_id, id DESC) WHERE price_rule_id IS NOT NULL;

ALTER TABLE publisher.plan_items
    ADD COLUMN reverts_item_id  bigint REFERENCES publisher.plan_items(id) ON DELETE RESTRICT,
    ADD COLUMN result_code      text,
    DROP CONSTRAINT plan_items_apply_state_ck,
    ADD CONSTRAINT plan_items_apply_state_ck CHECK (apply_state IN
        ('pending', 'applying', 'applied', 'failed', 'stale', 'skipped', 'uncertain'));
-- One final key (target element + field) has at most one write in progress or in doubt, across all plans and workers.
CREATE UNIQUE INDEX plan_items_one_open_write_uq ON publisher.plan_items (target_ref_kind, target_ref_id, field_key)
    WHERE apply_state IN ('applying', 'uncertain');
-- An item is rolled back once.
CREATE UNIQUE INDEX plan_items_one_revert_uq ON publisher.plan_items (reverts_item_id)
    WHERE reverts_item_id IS NOT NULL AND apply_state IN ('pending', 'applying', 'applied', 'uncertain');

-- What a person approved is what runs: the content of an item never changes after it is written.
CREATE FUNCTION publisher.plan_items_content_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.id, NEW.plan_id, NEW.target_ref_kind, NEW.target_ref_id, NEW.field_key, NEW.old_value, NEW.new_value, NEW.evidence,
        NEW.readiness, NEW.flags, NEW.idempotency_key, NEW.reverts_item_id)
       IS DISTINCT FROM
       (OLD.id, OLD.plan_id, OLD.target_ref_kind, OLD.target_ref_id, OLD.field_key, OLD.old_value, OLD.new_value, OLD.evidence,
        OLD.readiness, OLD.flags, OLD.idempotency_key, OLD.reverts_item_id) THEN
        RAISE EXCEPTION 'plan item content is immutable: build a new plan';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER plan_items_content_immutable BEFORE UPDATE ON publisher.plan_items
    FOR EACH ROW EXECUTE FUNCTION publisher.plan_items_content_immutable();

-- Every source position of a dry run, writable or not: the full report behind the counters.
CREATE TABLE publisher.price_plan_rows (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id             bigint NOT NULL REFERENCES publisher.plans(id) ON DELETE RESTRICT,
    row_no              integer NOT NULL,
    item_id             bigint REFERENCES publisher.plan_items(id) ON DELETE RESTRICT,
    bucket              text NOT NULL,
    code                text NOT NULL,
    detail              text NOT NULL DEFAULT '',
    is_duplicate        boolean NOT NULL DEFAULT false,
    source_product_id   bigint,
    source_ref          text NOT NULL DEFAULT '',
    article             text NOT NULL DEFAULT '',
    model               text NOT NULL DEFAULT '',
    name                text NOT NULL DEFAULT '',
    brand               text NOT NULL DEFAULT '',
    source_url          text NOT NULL DEFAULT '',
    source_price        numeric(18,4),
    source_currency     text,
    observed_at         timestamptz,
    match_status        text NOT NULL DEFAULT '',
    review_url          text NOT NULL DEFAULT '',
    candidates          jsonb NOT NULL DEFAULT '[]'::jsonb,
    target_kind         text,
    target_id           text,
    target_name         text NOT NULL DEFAULT '',
    target_url          text NOT NULL DEFAULT '',
    old_price           numeric(18,4),
    new_price           numeric(18,2),
    change_pct          numeric(14,3),
    CONSTRAINT price_plan_rows_uq UNIQUE (plan_id, row_no),
    CONSTRAINT price_plan_rows_bucket_ck CHECK (bucket IN ('needs_match', 'blocked', 'unchanged', 'review', 'ready')),
    CONSTRAINT price_plan_rows_kind_ck CHECK (target_kind IS NULL OR target_kind IN ('product', 'offer')),
    CONSTRAINT price_plan_rows_candidates_ck CHECK (jsonb_typeof(candidates) = 'array')
);
CREATE INDEX price_plan_rows_bucket_idx ON publisher.price_plan_rows (plan_id, bucket, code, row_no);
CREATE INDEX price_plan_rows_item_idx ON publisher.price_plan_rows (item_id) WHERE item_id IS NOT NULL;

CREATE FUNCTION publisher.price_plan_rows_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'publisher.price_plan_rows is append-only';
END;
$$;
CREATE TRIGGER price_plan_rows_no_change BEFORE UPDATE OR DELETE ON publisher.price_plan_rows
    FOR EACH ROW EXECUTE FUNCTION publisher.price_plan_rows_append_only();

-- ---- runs and journal ----
ALTER TABLE publisher.apply_runs
    ADD COLUMN items_uncertain  integer NOT NULL DEFAULT 0,
    ADD COLUMN actor_user_id    bigint REFERENCES public.app_users(id) ON DELETE SET NULL,
    ADD COLUMN stop_code        text;
ALTER TABLE publisher.apply_log
    ADD COLUMN event            text,
    ADD COLUMN code             text,
    ADD COLUMN attempt          integer,
    ADD COLUMN actor_user_id    bigint;
CREATE INDEX apply_log_item_idx ON publisher.apply_log (item_id, id);
CREATE OR REPLACE VIEW publisher.apply_log_v AS
    SELECT id, run_id, item_id, request, response, before, after, verified, at, event, code, attempt, actor_user_id
    FROM publisher.apply_log;

-- ---- work queue of the publisher worker (crawl_jobs is bound to a supplier crawl and cannot carry these) ----
CREATE TABLE publisher.price_jobs (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind            text NOT NULL,
    status          text NOT NULL DEFAULT 'queued',
    price_rule_id   bigint REFERENCES publisher.price_rules(id) ON DELETE RESTRICT,
    plan_id         bigint REFERENCES publisher.plans(id) ON DELETE RESTRICT,
    run_id          bigint REFERENCES publisher.apply_runs(id) ON DELETE RESTRICT,
    slot            text,
    args            jsonb NOT NULL DEFAULT '{}'::jsonb,
    requested_by    bigint REFERENCES public.app_users(id) ON DELETE SET NULL,
    requested_at    timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    heartbeat_at    timestamptz,
    finished_at     timestamptz,
    result          jsonb NOT NULL DEFAULT '{}'::jsonb,
    error_code      text,
    CONSTRAINT price_jobs_kind_ck CHECK (kind IN ('check_connection', 'build_plan', 'apply', 'reconcile', 'accept_site_price')),
    CONSTRAINT price_jobs_status_ck CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')),
    CONSTRAINT price_jobs_json_ck CHECK (jsonb_typeof(args) = 'object' AND jsonb_typeof(result) = 'object'),
    CONSTRAINT price_jobs_apply_plan_ck CHECK (kind <> 'apply' OR plan_id IS NOT NULL)
);
CREATE INDEX price_jobs_queue_idx ON publisher.price_jobs (id) WHERE status = 'queued';
CREATE UNIQUE INDEX price_jobs_one_build_uq ON publisher.price_jobs (price_rule_id) WHERE kind = 'build_plan' AND status IN ('queued', 'running');
CREATE UNIQUE INDEX price_jobs_one_check_uq ON publisher.price_jobs (kind) WHERE kind = 'check_connection' AND status IN ('queued', 'running');
-- A plan is used once, and one writer works at a time.
CREATE UNIQUE INDEX price_jobs_plan_once_uq ON publisher.price_jobs (plan_id) WHERE kind = 'apply';
CREATE UNIQUE INDEX price_jobs_one_writer_uq ON publisher.price_jobs ((true)) WHERE kind = 'apply' AND status = 'running';
-- A schedule slot (day or source snapshot) starts one build.
CREATE UNIQUE INDEX price_jobs_slot_uq ON publisher.price_jobs (price_rule_id, slot) WHERE slot IS NOT NULL;

CREATE TABLE publisher.worker_state (
    component       text PRIMARY KEY,
    last_tick_at    timestamptz NOT NULL,
    info            jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT worker_state_info_ck CHECK (jsonb_typeof(info) = 'object')
);

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT SELECT ON publisher.price_plan_rows, publisher.price_jobs, publisher.worker_state, publisher.apply_log_v TO publisher_app;
        GRANT INSERT, UPDATE ON publisher.price_jobs TO publisher_app;
        GRANT DELETE ON publisher.product_locks TO publisher_app;      -- a manual lock can be lifted; audit_events keeps both events
        GRANT USAGE, SELECT ON SEQUENCE publisher.price_jobs_id_seq TO publisher_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_worker') THEN
        GRANT SELECT ON publisher.price_plan_rows, publisher.price_jobs, publisher.worker_state TO publisher_worker;
        GRANT INSERT, UPDATE ON publisher.price_jobs, publisher.worker_state TO publisher_worker;
        GRANT INSERT ON publisher.price_plan_rows, publisher.plans, publisher.plan_items TO publisher_worker;
        GRANT UPDATE (enabled) ON publisher.standing_rules TO publisher_worker;
        GRANT USAGE, SELECT ON SEQUENCE publisher.price_jobs_id_seq, publisher.price_plan_rows_id_seq TO publisher_worker;
        GRANT USAGE ON SCHEMA supply_channels TO publisher_worker;
        GRANT SELECT ON supply_channels.supplier_channels, supply_channels.source_files TO publisher_worker;
        GRANT SELECT ON public.suppliers, public.source_products, public.offers, public.offer_commercial_observations, public.crawl_runs, public.product_matches, public.product_identity_decisions, public.sterbrust_products, public.review_cases, public.review_decisions, public.candidate_rejections, public.price_profiles, public.price_runs, public.price_run_rows, public.price_run_generic_rows, public.price_match_links, public.price_brands TO publisher_worker;
    END IF;
END
$grants$;

COMMIT;
