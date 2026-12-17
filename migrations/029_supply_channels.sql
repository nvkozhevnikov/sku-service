-- Supply channels: files and feeds as a source of offers (ТЗ TZ_PUBLISHER_MCP.md §6, §7.1, ADR-029 variant A).
-- Existing rows and the page-crawl flow do not change: every existing observation keeps its capture_id and
-- gets source_file_id NULL.  Secrets never live here; the connector reads them from runtime-secrets.
BEGIN;

CREATE SCHEMA supply_channels;

-- Channel passport (appendix A).  One passport per supplier.
CREATE TABLE supply_channels.supplier_channels (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id             bigint NOT NULL REFERENCES public.suppliers(id) ON DELETE RESTRICT,
    channel_kind            text NOT NULL,
    connector               text,
    source_ref              text NOT NULL DEFAULT '',
    file_mask               text NOT NULL DEFAULT '',
    file_format             text,
    how_shared              text,
    frequency_hours         integer,
    price_type              text NOT NULL DEFAULT 'unknown',
    currency                varchar(3),
    vat_included            boolean,
    has_stock               boolean NOT NULL DEFAULT false,
    has_new_items           boolean NOT NULL DEFAULT false,
    warehouses              text[] NOT NULL DEFAULT '{}',
    ship_days               integer,
    site_writer             text NOT NULL DEFAULT '',
    writer_mode             text NOT NULL DEFAULT 'external',
    owner_contact           text NOT NULL DEFAULT '',
    allowed_hosts           text[] NOT NULL DEFAULT '{}',
    missing_after_versions  integer NOT NULL DEFAULT 3,
    enabled                 boolean NOT NULL DEFAULT false,
    last_checked_at         timestamptz,
    last_check_status       text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT supplier_channels_supplier_uq UNIQUE (supplier_id),
    CONSTRAINT supplier_channels_kind_ck CHECK (channel_kind IN
        ('SITE_CRAWL', 'HTTP_FEED', 'FILE_DRIVE', 'FILE_EMAIL', 'MANUAL_UPLOAD', 'API')),
    CONSTRAINT supplier_channels_connector_ck CHECK (
        (channel_kind = 'HTTP_FEED' AND connector = 'http_feed')
        OR (channel_kind = 'FILE_DRIVE' AND connector IN ('yandex_disk', 'google_sheet'))
        OR (channel_kind = 'MANUAL_UPLOAD' AND connector = 'manual_upload')
        OR (channel_kind IN ('SITE_CRAWL', 'FILE_EMAIL', 'API') AND connector IS NULL)),
    CONSTRAINT supplier_channels_format_ck CHECK (file_format IS NULL OR file_format IN ('xlsx', 'csv', 'yml', 'xml')),
    CONSTRAINT supplier_channels_frequency_ck CHECK (frequency_hours IS NULL OR frequency_hours >= 1),
    CONSTRAINT supplier_channels_price_type_ck CHECK (price_type IN ('RRP', 'retail', 'wholesale', 'dealer', 'promo', 'unknown')),
    CONSTRAINT supplier_channels_currency_ck CHECK (currency IS NULL OR currency IN ('RUB', 'USD', 'EUR', 'CNY')),
    CONSTRAINT supplier_channels_ship_days_ck CHECK (ship_days IS NULL OR ship_days >= 0),
    CONSTRAINT supplier_channels_writer_mode_ck CHECK (writer_mode IN ('external', 'file_target', 'publisher')),
    CONSTRAINT supplier_channels_hosts_ck CHECK (array_to_string(allowed_hosts, ' ') ~ '^[a-z0-9. -]*$'),
    CONSTRAINT supplier_channels_mask_ck CHECK (char_length(file_mask) <= 200 AND file_mask !~ '[/\\]'),
    CONSTRAINT supplier_channels_missing_ck CHECK (missing_after_versions >= 2),
    -- A polling channel must say where to read before it is switched on; a manual upload has no source link.
    CONSTRAINT supplier_channels_enabled_ck CHECK (NOT enabled OR (connector IS NOT NULL AND (connector = 'manual_upload' OR source_ref <> '')))
);

-- Immutable profile versions (6.5).  Only the approval stamp may change, once.
CREATE TABLE supply_channels.file_profiles (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id              bigint NOT NULL REFERENCES supply_channels.supplier_channels(id) ON DELETE RESTRICT,
    version                 integer NOT NULL,
    mapping                 jsonb NOT NULL,
    structure_fingerprint   char(64) NOT NULL,
    is_complete             boolean NOT NULL DEFAULT false,
    created_by              bigint REFERENCES public.app_users(id) ON DELETE SET NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    approved_by             bigint REFERENCES public.app_users(id) ON DELETE RESTRICT,
    approved_at             timestamptz,
    CONSTRAINT file_profiles_version_uq UNIQUE (channel_id, version),
    CONSTRAINT file_profiles_version_ck CHECK (version >= 1),
    CONSTRAINT file_profiles_mapping_ck CHECK (jsonb_typeof(mapping) = 'object'),
    CONSTRAINT file_profiles_fingerprint_ck CHECK (structure_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT file_profiles_approval_ck CHECK ((approved_by IS NULL) = (approved_at IS NULL))
);

CREATE FUNCTION supply_channels.file_profiles_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'file profile versions are immutable';
    END IF;
    IF OLD.approved_by IS NULL
       AND NEW.approved_by IS NOT NULL
       AND (NEW.id, NEW.channel_id, NEW.version, NEW.mapping, NEW.structure_fingerprint, NEW.is_complete, NEW.created_by, NEW.created_at)
           IS NOT DISTINCT FROM
           (OLD.id, OLD.channel_id, OLD.version, OLD.mapping, OLD.structure_fingerprint, OLD.is_complete, OLD.created_by, OLD.created_at)
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'file profile versions are immutable: create a new version';
END;
$$;
CREATE TRIGGER file_profiles_immutable BEFORE UPDATE OR DELETE ON supply_channels.file_profiles
    FOR EACH ROW EXECUTE FUNCTION supply_channels.file_profiles_immutable();

CREATE TABLE supply_channels.source_files (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    channel_id          bigint NOT NULL REFERENCES supply_channels.supplier_channels(id) ON DELETE RESTRICT,
    profile_id          bigint REFERENCES supply_channels.file_profiles(id) ON DELETE RESTRICT,
    crawl_run_id        bigint REFERENCES public.crawl_runs(id) ON DELETE RESTRICT,
    trigger             text NOT NULL,
    original_name       text NOT NULL DEFAULT '',
    remote_modified_at  timestamptz,
    fetched_at          timestamptz NOT NULL DEFAULT now(),
    etag                text,
    sha256              char(64) NOT NULL,
    size                bigint NOT NULL,
    path                text,
    path_purged_at      timestamptz,
    status              text NOT NULL DEFAULT 'PENDING',
    rows_total          integer NOT NULL DEFAULT 0,
    rows_ok             integer NOT NULL DEFAULT 0,
    rows_rejected       integer NOT NULL DEFAULT 0,
    error_code          text,
    error_detail        text,
    override_gate       boolean NOT NULL DEFAULT false,
    processed_at        timestamptz,
    CONSTRAINT source_files_trigger_ck CHECK (trigger IN ('schedule', 'manual', 'upload')),
    CONSTRAINT source_files_sha_ck CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT source_files_size_ck CHECK (size >= 0),
    CONSTRAINT source_files_status_ck CHECK (status IN ('PENDING', 'PROCESSING', 'INGESTED', 'STRUCTURE_CHANGED',
        'NEEDS_PROFILE', 'AWAITING_DECISION', 'FAILED')),
    CONSTRAINT source_files_rows_ck CHECK (rows_total >= 0 AND rows_ok >= 0 AND rows_rejected >= 0),
    CONSTRAINT source_files_path_ck CHECK (path IS NULL OR path ~ '^[0-9]+/[0-9a-f]{64}\.(xlsx|csv|xml)$'),
    CONSTRAINT source_files_purge_ck CHECK (path_purged_at IS NULL OR path IS NULL)
);
CREATE INDEX source_files_channel_recent_idx ON supply_channels.source_files (channel_id, id DESC);
CREATE INDEX source_files_pending_idx ON supply_channels.source_files (status, id) WHERE status IN ('PENDING', 'PROCESSING');
CREATE INDEX source_files_profile_idx ON supply_channels.source_files (profile_id) WHERE profile_id IS NOT NULL;

-- CBR rates, shared with the price-list module (its code keeps its own copy until it adopts this table).
CREATE TABLE supply_channels.fx_rates (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    currency        varchar(3) NOT NULL,
    rate_date       date NOT NULL,
    nominal         integer NOT NULL DEFAULT 1,
    rate            numeric(18,6) NOT NULL,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    source_url      text NOT NULL DEFAULT '',
    response_sha256 char(64),
    CONSTRAINT fx_rates_uq UNIQUE (currency, rate_date),
    CONSTRAINT fx_rates_currency_ck CHECK (currency IN ('USD', 'EUR', 'CNY')),
    CONSTRAINT fx_rates_values_ck CHECK (rate > 0 AND nominal >= 1)
);

-- ---- Public tables: additive changes only (ADR-029 variant A) ----

ALTER TABLE public.suppliers
    ADD COLUMN channel_kind text NOT NULL DEFAULT 'SITE_CRAWL',
    ADD CONSTRAINT suppliers_channel_kind_ck CHECK (channel_kind IN
        ('SITE_CRAWL', 'HTTP_FEED', 'FILE_DRIVE', 'FILE_EMAIL', 'MANUAL_UPLOAD', 'API'));

ALTER TABLE public.crawl_runs DROP CONSTRAINT crawl_runs_type_ck;
ALTER TABLE public.crawl_runs ADD CONSTRAINT crawl_runs_type_ck
    CHECK (crawl_type IN ('discovery', 'fast', 'full', 'identity_validation', 'file_ingest'));

-- Supplier barcode (EAN) and the last file that touched a card.  Matching does not read them yet (ADR-029).
ALTER TABLE public.source_products
    ADD COLUMN barcode text,
    ADD COLUMN last_source_file_id bigint REFERENCES supply_channels.source_files(id) ON DELETE RESTRICT,
    ADD CONSTRAINT source_products_barcode_ck CHECK (barcode IS NULL OR barcode ~ '^[0-9]{8,14}$');
CREATE INDEX source_products_supplier_barcode_idx ON public.source_products (supplier_id, barcode) WHERE barcode IS NOT NULL;

ALTER TABLE public.offers
    ADD COLUMN source_file_id bigint REFERENCES supply_channels.source_files(id) ON DELETE RESTRICT,
    ADD COLUMN source_row_no integer,
    ADD CONSTRAINT offers_source_row_ck CHECK (source_row_no IS NULL OR (source_file_id IS NOT NULL AND source_row_no >= 1));
CREATE INDEX offers_source_file_idx ON public.offers (source_file_id) WHERE source_file_id IS NOT NULL;

-- Variant A: exactly one origin per observation, a captured page or a file row.
ALTER TABLE public.offer_commercial_observations
    ALTER COLUMN capture_id DROP NOT NULL,
    ADD COLUMN source_file_id bigint REFERENCES supply_channels.source_files(id) ON DELETE RESTRICT,
    ADD COLUMN source_row_no integer,
    ADD CONSTRAINT offer_commercial_observations_origin_ck CHECK (
        (capture_id IS NOT NULL)::int + (source_file_id IS NOT NULL)::int = 1),
    ADD CONSTRAINT offer_commercial_observations_row_ck CHECK (
        (source_file_id IS NULL AND source_row_no IS NULL) OR (source_file_id IS NOT NULL AND source_row_no >= 1));

-- Page observations stay 'unknown'; a file row may carry the passport price type.
ALTER TABLE public.offer_commercial_observations DROP CONSTRAINT offer_commercial_observations_public_type_ck;
ALTER TABLE public.offer_commercial_observations ADD CONSTRAINT offer_commercial_observations_public_type_ck
    CHECK (price_type IN ('RRP', 'retail', 'wholesale', 'dealer', 'promo', 'unknown')
           AND (source_file_id IS NOT NULL OR price_type = 'unknown'));

CREATE UNIQUE INDEX offer_commercial_observations_file_row_uq
    ON public.offer_commercial_observations (source_product_id, source_file_id, extraction_fingerprint)
    WHERE source_file_id IS NOT NULL;
CREATE INDEX offer_commercial_observations_file_idx
    ON public.offer_commercial_observations (source_file_id, source_row_no) WHERE source_file_id IS NOT NULL;

DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT USAGE ON SCHEMA supply_channels TO publisher_app;
        GRANT SELECT ON ALL TABLES IN SCHEMA supply_channels TO publisher_app;
        GRANT INSERT, UPDATE ON supply_channels.supplier_channels TO publisher_app;
        GRANT INSERT ON supply_channels.file_profiles TO publisher_app;
        GRANT UPDATE (approved_by, approved_at) ON supply_channels.file_profiles TO publisher_app;
        GRANT INSERT, UPDATE ON supply_channels.source_files TO publisher_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA supply_channels TO publisher_app;
        GRANT SELECT ON public.suppliers TO publisher_app;
        GRANT UPDATE (channel_kind, updated_at) ON public.suppliers TO publisher_app;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'channels_worker') THEN
        GRANT USAGE ON SCHEMA supply_channels TO channels_worker;
        GRANT SELECT ON ALL TABLES IN SCHEMA supply_channels TO channels_worker;
        GRANT INSERT, UPDATE ON supply_channels.source_files, supply_channels.fx_rates TO channels_worker;
        GRANT UPDATE (last_checked_at, last_check_status, updated_at) ON supply_channels.supplier_channels TO channels_worker;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA supply_channels TO channels_worker;
        GRANT SELECT ON public.suppliers TO channels_worker;
        GRANT UPDATE (channel_kind, updated_at) ON public.suppliers TO channels_worker;
        GRANT SELECT, INSERT, UPDATE ON public.crawl_runs, public.source_products, public.offers TO channels_worker;
        GRANT SELECT, INSERT ON public.offer_commercial_observations TO channels_worker;
        GRANT USAGE, SELECT ON SEQUENCE public.crawl_runs_id_seq, public.source_products_id_seq, public.offers_id_seq,
            public.offer_commercial_observations_id_seq TO channels_worker;
    END IF;
END
$grants$;

COMMIT;
