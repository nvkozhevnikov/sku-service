-- Convenience schema view. Source of truth: migrations/*.sql

-- ===== 001_suppliers_and_crawls.sql =====
BEGIN;

CREATE TABLE suppliers (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                    varchar(64) NOT NULL,
    name                    text NOT NULL,
    base_url                text NOT NULL,
    enabled                 boolean NOT NULL DEFAULT true,
    adapter_name            text NOT NULL,
    transport_mode          text NOT NULL DEFAULT 'direct',
    crawl_settings          jsonb NOT NULL DEFAULT '{}'::jsonb,
    rate_settings           jsonb NOT NULL DEFAULT '{}'::jsonb,
    deactivate_after_misses integer NOT NULL DEFAULT 3,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT suppliers_code_uq UNIQUE (code),
    CONSTRAINT suppliers_code_format_ck CHECK (code ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT suppliers_base_url_ck CHECK (base_url ~ '^https?://'),
    CONSTRAINT suppliers_transport_mode_ck CHECK (transport_mode IN ('direct', 'proxy_optional', 'proxy_required')),
    CONSTRAINT suppliers_deactivate_after_misses_ck CHECK (deactivate_after_misses >= 1),
    CONSTRAINT suppliers_crawl_settings_object_ck CHECK (jsonb_typeof(crawl_settings) = 'object'),
    CONSTRAINT suppliers_rate_settings_object_ck CHECK (jsonb_typeof(rate_settings) = 'object')
);

CREATE TABLE crawl_runs (
    id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id                 bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    crawl_type                  text NOT NULL,
    started_at                  timestamptz NOT NULL DEFAULT now(),
    finished_at                 timestamptz,
    status                      text NOT NULL DEFAULT 'running',
    discovered_count            integer NOT NULL DEFAULT 0,
    fetched_count               integer NOT NULL DEFAULT 0,
    new_count                   integer NOT NULL DEFAULT 0,
    changed_count               integer NOT NULL DEFAULT 0,
    unchanged_count             integer NOT NULL DEFAULT 0,
    missing_count               integer NOT NULL DEFAULT 0,
    error_count                 integer NOT NULL DEFAULT 0,
    baseline_discovered_count   integer,
    discovery_ratio             numeric(9,6),
    anomalous_discovery         boolean NOT NULL DEFAULT false,
    deactivation_allowed        boolean NOT NULL DEFAULT false,
    metadata                    jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT crawl_runs_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT crawl_runs_type_ck CHECK (crawl_type IN ('discovery', 'fast', 'full', 'identity_validation')),
    CONSTRAINT crawl_runs_status_ck CHECK (status IN ('running', 'succeeded', 'partial', 'failed', 'cancelled')),
    CONSTRAINT crawl_runs_finished_ck CHECK (finished_at IS NULL OR finished_at >= started_at),
    CONSTRAINT crawl_runs_counts_ck CHECK (
        discovered_count >= 0 AND fetched_count >= 0 AND new_count >= 0 AND changed_count >= 0
        AND unchanged_count >= 0 AND missing_count >= 0 AND error_count >= 0
    ),
    CONSTRAINT crawl_runs_baseline_ck CHECK (baseline_discovered_count IS NULL OR baseline_discovered_count >= 0),
    CONSTRAINT crawl_runs_ratio_ck CHECK (discovery_ratio IS NULL OR discovery_ratio >= 0),
    CONSTRAINT crawl_runs_metadata_object_ck CHECK (jsonb_typeof(metadata) = 'object')
);

COMMIT;

-- ===== 002_products_and_offers.sql =====
BEGIN;

CREATE TABLE brands (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    normalized_name text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT brands_normalized_name_uq UNIQUE (normalized_name)
);

CREATE TABLE manufacturers (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    normalized_name text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT manufacturers_normalized_name_uq UNIQUE (normalized_name)
);

CREATE TABLE catalog_products (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             text NOT NULL,
    brand_id         bigint REFERENCES brands(id) ON DELETE SET NULL,
    manufacturer_id  bigint REFERENCES manufacturers(id) ON DELETE SET NULL,
    normalized_data  jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT catalog_products_normalized_data_object_ck CHECK (jsonb_typeof(normalized_data) = 'object')
);

CREATE TABLE source_products (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id             bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    catalog_product_id      bigint REFERENCES catalog_products(id) ON DELETE SET NULL,
    external_id             text,
    external_id_is_stable   boolean NOT NULL DEFAULT false,
    sku                     text,
    name                    text NOT NULL,
    source_url              text NOT NULL,
    canonical_url           text,
    brand_raw               text,
    manufacturer_raw        text,
    description_text        text,
    description_html        text,
    raw_data                jsonb NOT NULL DEFAULT '{}'::jsonb,
    identity_hash           text,
    description_hash        text,
    properties_hash         text,
    images_hash             text,
    documents_hash          text,
    category_hash           text,
    first_seen_at           timestamptz NOT NULL,
    last_seen_at            timestamptz NOT NULL,
    last_success_at         timestamptz,
    last_changed_at         timestamptz,
    active                  boolean NOT NULL DEFAULT true,
    missed_crawls           integer NOT NULL DEFAULT 0,
    last_http_status        smallint,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_products_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT source_products_source_url_ck CHECK (source_url ~ '^https?://'),
    CONSTRAINT source_products_canonical_url_ck CHECK (canonical_url IS NULL OR canonical_url ~ '^https?://'),
    CONSTRAINT source_products_external_identity_ck CHECK (NOT external_id_is_stable OR external_id IS NOT NULL),
    CONSTRAINT source_products_missed_crawls_ck CHECK (missed_crawls >= 0),
    CONSTRAINT source_products_http_status_ck CHECK (last_http_status IS NULL OR last_http_status BETWEEN 100 AND 599),
    CONSTRAINT source_products_seen_order_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT source_products_raw_data_object_ck CHECK (jsonb_typeof(raw_data) = 'object')
);

CREATE TABLE source_product_urls (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    url               text NOT NULL,
    url_kind          text NOT NULL,
    is_current        boolean NOT NULL DEFAULT false,
    first_seen_at     timestamptz NOT NULL,
    last_seen_at      timestamptz NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_product_urls_product_url_uq UNIQUE (source_product_id, url),
    CONSTRAINT source_product_urls_url_ck CHECK (url ~ '^https?://'),
    CONSTRAINT source_product_urls_kind_ck CHECK (url_kind IN ('source', 'canonical', 'redirect', 'alias')),
    CONSTRAINT source_product_urls_seen_order_ck CHECK (last_seen_at >= first_seen_at)
);

CREATE TABLE offers (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id             bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id       bigint NOT NULL,
    external_offer_id       text,
    external_id_is_stable   boolean NOT NULL DEFAULT false,
    offer_kind              text NOT NULL DEFAULT 'default',
    sku                     text,
    title                   text,
    price                   numeric(18,4),
    old_price               numeric(18,4),
    currency                varchar(3),
    availability_raw        text,
    availability_normalized text NOT NULL DEFAULT 'unknown',
    quantity                numeric(18,4),
    raw_data                jsonb NOT NULL DEFAULT '{}'::jsonb,
    commercial_hash         text,
    identity_hash           text,
    first_seen_at           timestamptz NOT NULL,
    last_seen_at            timestamptz NOT NULL,
    last_success_at         timestamptz,
    last_changed_at         timestamptz,
    active                  boolean NOT NULL DEFAULT true,
    missed_crawls           integer NOT NULL DEFAULT 0,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT offers_id_product_uq UNIQUE (id, source_product_id),
    CONSTRAINT offers_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT offers_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT offers_external_identity_ck CHECK (NOT external_id_is_stable OR external_offer_id IS NOT NULL),
    CONSTRAINT offers_kind_ck CHECK (offer_kind IN ('default', 'variant')),
    CONSTRAINT offers_price_ck CHECK (price IS NULL OR price >= 0),
    CONSTRAINT offers_old_price_ck CHECK (old_price IS NULL OR old_price >= 0),
    CONSTRAINT offers_currency_ck CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
    CONSTRAINT offers_availability_ck CHECK (availability_normalized IN (
        'unknown', 'in_stock', 'out_of_stock', 'preorder', 'incoming', 'backorder', 'discontinued'
    )),
    CONSTRAINT offers_quantity_ck CHECK (quantity IS NULL OR quantity >= 0),
    CONSTRAINT offers_missed_crawls_ck CHECK (missed_crawls >= 0),
    CONSTRAINT offers_seen_order_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT offers_raw_data_object_ck CHECK (jsonb_typeof(raw_data) = 'object')
);

COMMIT;

-- ===== 003_catalog_details.sql =====
BEGIN;

CREATE TABLE supplier_categories (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id         bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    external_id         text,
    name                text NOT NULL,
    source_url          text,
    parent_id           bigint,
    depth               integer NOT NULL DEFAULT 0,
    raw_metadata        jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at       timestamptz NOT NULL,
    last_seen_at        timestamptz NOT NULL,
    active              boolean NOT NULL DEFAULT true,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT supplier_categories_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT supplier_categories_parent_supplier_fk FOREIGN KEY (parent_id, supplier_id)
        REFERENCES supplier_categories(id, supplier_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT supplier_categories_depth_ck CHECK (depth >= 0),
    CONSTRAINT supplier_categories_url_ck CHECK (source_url IS NULL OR source_url ~ '^https?://'),
    CONSTRAINT supplier_categories_seen_order_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT supplier_categories_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object')
);

CREATE TABLE source_product_categories (
    supplier_id       bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint NOT NULL,
    category_id       bigint NOT NULL,
    membership_source text NOT NULL DEFAULT 'listing',
    first_seen_at     timestamptz NOT NULL,
    last_seen_at      timestamptz NOT NULL,
    PRIMARY KEY (supplier_id, source_product_id, category_id),
    CONSTRAINT source_product_categories_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_categories_category_supplier_fk FOREIGN KEY (category_id, supplier_id)
        REFERENCES supplier_categories(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_categories_source_ck CHECK (membership_source IN ('listing', 'breadcrumb', 'sitemap', 'adapter')),
    CONSTRAINT source_product_categories_seen_order_ck CHECK (last_seen_at >= first_seen_at)
);

CREATE TABLE product_category_paths (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id       bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint NOT NULL,
    path_type         text NOT NULL DEFAULT 'published',
    is_current        boolean NOT NULL DEFAULT true,
    raw_breadcrumb    jsonb NOT NULL DEFAULT '[]'::jsonb,
    observed_at       timestamptz NOT NULL,
    CONSTRAINT product_category_paths_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT product_category_paths_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT product_category_paths_type_ck CHECK (path_type IN ('published', 'canonical', 'alternate')),
    CONSTRAINT product_category_paths_raw_breadcrumb_array_ck CHECK (jsonb_typeof(raw_breadcrumb) = 'array')
);

CREATE TABLE product_category_path_nodes (
    supplier_id  bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    path_id      bigint NOT NULL,
    position     integer NOT NULL,
    category_id  bigint,
    raw_name     text NOT NULL,
    raw_url      text,
    PRIMARY KEY (supplier_id, path_id, position),
    CONSTRAINT product_category_path_nodes_path_supplier_fk FOREIGN KEY (path_id, supplier_id)
        REFERENCES product_category_paths(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT product_category_path_nodes_category_supplier_fk FOREIGN KEY (category_id, supplier_id)
        REFERENCES supplier_categories(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT product_category_path_nodes_position_ck CHECK (position >= 0),
    CONSTRAINT product_category_path_nodes_url_ck CHECK (raw_url IS NULL OR raw_url ~ '^https?://')
);

CREATE TABLE product_properties (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    offer_id          bigint,
    raw_name          text NOT NULL,
    raw_value         text,
    raw_unit          text,
    raw_value_html    text,
    position          integer NOT NULL,
    normalized_name   text,
    normalized_value  text,
    normalized_unit   text,
    raw_metadata      jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT product_properties_offer_product_fk FOREIGN KEY (offer_id, source_product_id)
        REFERENCES offers(id, source_product_id) ON DELETE CASCADE,
    CONSTRAINT product_properties_position_ck CHECK (position >= 0),
    CONSTRAINT product_properties_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object')
);

CREATE TABLE product_media (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    offer_id          bigint,
    media_type        text NOT NULL,
    source_url        text NOT NULL,
    title             text,
    document_type     text,
    position          integer NOT NULL,
    is_primary        boolean NOT NULL DEFAULT false,
    content_hash      text,
    raw_metadata      jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at     timestamptz NOT NULL,
    last_seen_at      timestamptz NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT product_media_offer_product_fk FOREIGN KEY (offer_id, source_product_id)
        REFERENCES offers(id, source_product_id) ON DELETE CASCADE,
    CONSTRAINT product_media_type_ck CHECK (media_type IN ('image', 'document', 'video')),
    CONSTRAINT product_media_url_ck CHECK (source_url ~ '^https?://'),
    CONSTRAINT product_media_position_ck CHECK (position >= 0),
    CONSTRAINT product_media_seen_order_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT product_media_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object')
);

CREATE TABLE source_product_options (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id       bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint NOT NULL,
    raw_name          text NOT NULL,
    position          integer NOT NULL,
    raw_metadata      jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_product_options_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT source_product_options_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_options_position_ck CHECK (position >= 0),
    CONSTRAINT source_product_options_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object'),
    CONSTRAINT source_product_options_product_position_uq UNIQUE (source_product_id, position)
);

CREATE TABLE source_product_option_values (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id           bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    option_id             bigint NOT NULL,
    raw_value             text NOT NULL,
    position              integer NOT NULL,
    target_url            text,
    variant_internal_id   text,
    classification        text NOT NULL DEFAULT 'UNKNOWN_REVIEW',
    is_selected           boolean NOT NULL DEFAULT false,
    raw_metadata          jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_product_option_values_id_supplier_uq UNIQUE (id, supplier_id),
    CONSTRAINT source_product_option_values_option_supplier_fk FOREIGN KEY (option_id, supplier_id)
        REFERENCES source_product_options(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_option_values_position_ck CHECK (position >= 0),
    CONSTRAINT source_product_option_values_target_url_ck CHECK (target_url IS NULL OR target_url ~ '^https?://'),
    CONSTRAINT source_product_option_values_classification_ck CHECK (classification IN (
        'NAVIGATION_TO_PRODUCT', 'TRUE_VARIANT', 'INFORMATIONAL', 'UNKNOWN_REVIEW'
    )),
    CONSTRAINT source_product_option_values_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object'),
    CONSTRAINT source_product_option_values_option_position_uq UNIQUE (option_id, position)
);

CREATE TABLE source_product_relations (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id             bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    from_source_product_id  bigint NOT NULL,
    to_source_product_id    bigint NOT NULL,
    relation_type           text NOT NULL,
    source_option_value_id  bigint,
    raw_metadata            jsonb NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at           timestamptz NOT NULL,
    last_seen_at            timestamptz NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT source_product_relations_from_supplier_fk FOREIGN KEY (from_source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_relations_to_supplier_fk FOREIGN KEY (to_source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT source_product_relations_option_value_supplier_fk FOREIGN KEY (source_option_value_id, supplier_id)
        REFERENCES source_product_option_values(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT source_product_relations_type_ck CHECK (relation_type IN ('navigation', 'variant', 'related', 'accessory', 'replacement')),
    CONSTRAINT source_product_relations_not_self_ck CHECK (from_source_product_id <> to_source_product_id),
    CONSTRAINT source_product_relations_seen_order_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT source_product_relations_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object')
);

COMMIT;

-- ===== 004_history_errors_and_feeds.sql =====
BEGIN;

CREATE TABLE crawl_run_items (
    crawl_run_id       bigint NOT NULL,
    supplier_id        bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id  bigint,
    discovered_url     text NOT NULL,
    item_status        text NOT NULL,
    http_status        smallint,
    error_type         text,
    processed_at       timestamptz NOT NULL DEFAULT now(),
    raw_metadata       jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (crawl_run_id, discovered_url),
    CONSTRAINT crawl_run_items_run_supplier_fk FOREIGN KEY (crawl_run_id, supplier_id)
        REFERENCES crawl_runs(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT crawl_run_items_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT crawl_run_items_url_ck CHECK (discovered_url ~ '^https?://'),
    CONSTRAINT crawl_run_items_status_ck CHECK (item_status IN (
        'discovered', 'fetched_new', 'fetched_changed', 'fetched_unchanged', 'missing', 'error', 'skipped'
    )),
    CONSTRAINT crawl_run_items_http_status_ck CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    CONSTRAINT crawl_run_items_raw_metadata_object_ck CHECK (jsonb_typeof(raw_metadata) = 'object')
);

CREATE TABLE crawl_errors (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    crawl_run_id      bigint NOT NULL,
    supplier_id       bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint,
    offer_id          bigint,
    url               text NOT NULL,
    error_type        text NOT NULL,
    http_status       smallint,
    message           text NOT NULL,
    details           jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT crawl_errors_run_supplier_fk FOREIGN KEY (crawl_run_id, supplier_id)
        REFERENCES crawl_runs(id, supplier_id) ON DELETE CASCADE,
    CONSTRAINT crawl_errors_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT crawl_errors_offer_supplier_fk FOREIGN KEY (offer_id, supplier_id)
        REFERENCES offers(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT crawl_errors_url_ck CHECK (url ~ '^https?://'),
    CONSTRAINT crawl_errors_http_status_ck CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    CONSTRAINT crawl_errors_details_object_ck CHECK (jsonb_typeof(details) = 'object')
);

CREATE TABLE entity_change_history (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    crawl_run_id      bigint NOT NULL,
    supplier_id       bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint,
    offer_id          bigint,
    field_group       text NOT NULL,
    field_name        text,
    old_value         jsonb,
    new_value         jsonb,
    changed_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT entity_change_history_run_supplier_fk FOREIGN KEY (crawl_run_id, supplier_id)
        REFERENCES crawl_runs(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT entity_change_history_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT entity_change_history_offer_supplier_fk FOREIGN KEY (offer_id, supplier_id)
        REFERENCES offers(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT entity_change_history_target_ck CHECK (num_nonnulls(source_product_id, offer_id) = 1),
    CONSTRAINT entity_change_history_group_ck CHECK (field_group IN (
        'identity', 'commercial', 'description', 'properties', 'images', 'documents', 'categories', 'other'
    )),
    CONSTRAINT entity_change_history_actual_change_ck CHECK (old_value IS DISTINCT FROM new_value)
);

CREATE TABLE feed_runs (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    feed_scope            text NOT NULL,
    supplier_id           bigint REFERENCES suppliers(id) ON DELETE RESTRICT,
    feed_type              text NOT NULL,
    started_at             timestamptz NOT NULL DEFAULT now(),
    finished_at            timestamptz,
    product_count          integer NOT NULL DEFAULT 0,
    offer_count            integer NOT NULL DEFAULT 0,
    file_path              text,
    checksum               text,
    status                 text NOT NULL DEFAULT 'running',
    error                  text,
    metadata               jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT feed_runs_scope_ck CHECK (feed_scope IN ('supplier', 'combined')),
    CONSTRAINT feed_runs_scope_supplier_ck CHECK (
        (feed_scope = 'supplier' AND supplier_id IS NOT NULL)
        OR (feed_scope = 'combined' AND supplier_id IS NULL)
    ),
    CONSTRAINT feed_runs_status_ck CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled')),
    CONSTRAINT feed_runs_finished_ck CHECK (finished_at IS NULL OR finished_at >= started_at),
    CONSTRAINT feed_runs_counts_ck CHECK (product_count >= 0 AND offer_count >= 0),
    CONSTRAINT feed_runs_metadata_object_ck CHECK (jsonb_typeof(metadata) = 'object')
);

COMMIT;

-- ===== 005_indexes.sql =====
BEGIN;

CREATE UNIQUE INDEX source_products_supplier_stable_external_id_uq
    ON source_products (supplier_id, external_id)
    WHERE external_id IS NOT NULL AND external_id_is_stable;

CREATE INDEX source_products_supplier_sku_idx
    ON source_products (supplier_id, sku)
    WHERE sku IS NOT NULL;

CREATE INDEX source_products_supplier_canonical_url_idx
    ON source_products (supplier_id, canonical_url)
    WHERE canonical_url IS NOT NULL;

CREATE INDEX source_products_supplier_active_seen_idx
    ON source_products (supplier_id, active, last_seen_at DESC);

CREATE INDEX source_products_updated_at_idx ON source_products (updated_at DESC);
CREATE INDEX source_products_last_changed_at_idx ON source_products (last_changed_at DESC) WHERE last_changed_at IS NOT NULL;
CREATE INDEX source_product_urls_url_idx ON source_product_urls (url);
CREATE UNIQUE INDEX source_product_urls_one_current_kind_uq
    ON source_product_urls (source_product_id, url_kind)
    WHERE is_current;

CREATE UNIQUE INDEX offers_supplier_stable_external_id_uq
    ON offers (supplier_id, external_offer_id)
    WHERE external_offer_id IS NOT NULL AND external_id_is_stable;

CREATE INDEX offers_source_product_idx ON offers (source_product_id);
CREATE INDEX offers_supplier_sku_idx ON offers (supplier_id, sku) WHERE sku IS NOT NULL;
CREATE INDEX offers_supplier_active_availability_idx ON offers (supplier_id, active, availability_normalized);
CREATE INDEX offers_updated_at_idx ON offers (updated_at DESC);
CREATE INDEX offers_last_changed_at_idx ON offers (last_changed_at DESC) WHERE last_changed_at IS NOT NULL;
CREATE UNIQUE INDEX offers_one_default_per_product_uq ON offers (source_product_id) WHERE offer_kind = 'default';

CREATE UNIQUE INDEX supplier_categories_supplier_external_id_uq
    ON supplier_categories (supplier_id, external_id)
    WHERE external_id IS NOT NULL;
CREATE INDEX supplier_categories_parent_idx ON supplier_categories (parent_id);
CREATE UNIQUE INDEX supplier_categories_supplier_source_url_uq ON supplier_categories (supplier_id, source_url) WHERE source_url IS NOT NULL;
CREATE INDEX source_product_categories_category_idx ON source_product_categories (supplier_id, category_id, source_product_id);
CREATE INDEX product_category_paths_product_current_idx ON product_category_paths (supplier_id, source_product_id, is_current);
CREATE INDEX product_category_path_nodes_category_idx ON product_category_path_nodes (supplier_id, category_id) WHERE category_id IS NOT NULL;

CREATE UNIQUE INDEX product_properties_product_position_uq
    ON product_properties (source_product_id, position) WHERE offer_id IS NULL;
CREATE UNIQUE INDEX product_properties_offer_position_uq
    ON product_properties (offer_id, position) WHERE offer_id IS NOT NULL;
CREATE INDEX product_properties_product_position_idx ON product_properties (source_product_id, position);
CREATE INDEX product_properties_offer_position_idx ON product_properties (offer_id, position) WHERE offer_id IS NOT NULL;
CREATE INDEX product_properties_normalized_name_idx ON product_properties (normalized_name) WHERE normalized_name IS NOT NULL;

CREATE UNIQUE INDEX product_media_product_url_uq
    ON product_media (source_product_id, media_type, source_url) WHERE offer_id IS NULL;
CREATE UNIQUE INDEX product_media_offer_url_uq
    ON product_media (offer_id, media_type, source_url) WHERE offer_id IS NOT NULL;
CREATE INDEX product_media_product_type_position_idx ON product_media (source_product_id, media_type, position);
CREATE INDEX product_media_offer_type_position_idx ON product_media (offer_id, media_type, position) WHERE offer_id IS NOT NULL;

CREATE INDEX source_product_options_product_position_idx ON source_product_options (supplier_id, source_product_id, position);
CREATE INDEX source_product_option_values_option_position_idx ON source_product_option_values (supplier_id, option_id, position);
CREATE INDEX source_product_option_values_target_url_idx ON source_product_option_values (supplier_id, target_url) WHERE target_url IS NOT NULL;
CREATE INDEX source_product_relations_from_idx ON source_product_relations (supplier_id, from_source_product_id, relation_type);
CREATE INDEX source_product_relations_to_idx ON source_product_relations (supplier_id, to_source_product_id, relation_type);
CREATE UNIQUE INDEX source_product_relations_option_uq
    ON source_product_relations (from_source_product_id, to_source_product_id, relation_type, source_option_value_id)
    WHERE source_option_value_id IS NOT NULL;
CREATE UNIQUE INDEX source_product_relations_direct_uq
    ON source_product_relations (from_source_product_id, to_source_product_id, relation_type)
    WHERE source_option_value_id IS NULL;

CREATE INDEX crawl_runs_supplier_started_idx ON crawl_runs (supplier_id, started_at DESC);
CREATE INDEX crawl_runs_status_started_idx ON crawl_runs (status, started_at DESC) WHERE status <> 'succeeded';
CREATE INDEX crawl_run_items_product_idx ON crawl_run_items (supplier_id, source_product_id, crawl_run_id) WHERE source_product_id IS NOT NULL;
CREATE INDEX crawl_errors_run_idx ON crawl_errors (crawl_run_id, created_at);
CREATE INDEX crawl_errors_supplier_created_idx ON crawl_errors (supplier_id, created_at DESC);
CREATE INDEX entity_change_history_product_changed_idx ON entity_change_history (supplier_id, source_product_id, changed_at DESC) WHERE source_product_id IS NOT NULL;
CREATE INDEX entity_change_history_offer_changed_idx ON entity_change_history (supplier_id, offer_id, changed_at DESC) WHERE offer_id IS NOT NULL;
CREATE INDEX entity_change_history_group_changed_idx ON entity_change_history (field_group, changed_at DESC);
CREATE INDEX feed_runs_supplier_started_idx ON feed_runs (supplier_id, started_at DESC);

COMMIT;

-- ===== 006_sterbrust_registry_and_matching.sql =====
BEGIN;

CREATE TABLE sterbrust_snapshot_runs (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_kind         text NOT NULL,
    source_url          text NOT NULL,
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    status              text NOT NULL DEFAULT 'running',
    discovered_count    integer NOT NULL DEFAULT 0,
    synced_count         integer NOT NULL DEFAULT 0,
    write_methods_used  integer NOT NULL DEFAULT 0,
    field_map            jsonb NOT NULL DEFAULT '{}'::jsonb,
    metadata             jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT sterbrust_snapshot_runs_source_ck CHECK (source_kind IN ('rest_api_get', 'read_only_export', 'sitemap_fallback')),
    CONSTRAINT sterbrust_snapshot_runs_status_ck CHECK (status IN ('running', 'succeeded', 'partial', 'failed', 'blocked')),
    CONSTRAINT sterbrust_snapshot_runs_counts_ck CHECK (discovered_count >= 0 AND synced_count >= 0 AND write_methods_used = 0),
    CONSTRAINT sterbrust_snapshot_runs_json_ck CHECK (jsonb_typeof(field_map) = 'object' AND jsonb_typeof(metadata) = 'object')
);

CREATE TABLE sterbrust_products (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sterbrust_product_id    text NOT NULL,
    catalog_product_id      bigint REFERENCES catalog_products(id) ON DELETE RESTRICT,
    name                    text NOT NULL,
    normalized_name         text NOT NULL,
    article_raw             text,
    supplier_article_raw    text,
    normalized_supplier_article text,
    brand_raw               text,
    normalized_brand        text,
    manufacturer_raw        text,
    model_raw               text,
    normalized_model        text,
    category_id             text,
    category_name           text,
    category_path           text,
    category_metadata       jsonb NOT NULL DEFAULT '{}'::jsonb,
    properties              jsonb NOT NULL DEFAULT '{}'::jsonb,
    product_url             text NOT NULL,
    active                  boolean,
    raw_data                jsonb NOT NULL DEFAULT '{}'::jsonb,
    snapshot_hash           text NOT NULL,
    first_seen_at           timestamptz NOT NULL,
    last_seen_at            timestamptz NOT NULL,
    last_synced_at          timestamptz NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sterbrust_products_product_id_uq UNIQUE (sterbrust_product_id),
    CONSTRAINT sterbrust_products_url_ck CHECK (product_url ~ '^https?://'),
    CONSTRAINT sterbrust_products_seen_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT sterbrust_products_json_ck CHECK (jsonb_typeof(category_metadata) = 'object' AND jsonb_typeof(properties) = 'object' AND jsonb_typeof(raw_data) = 'object')
);

CREATE TABLE catalog_product_identifiers (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    catalog_product_id  bigint NOT NULL REFERENCES catalog_products(id) ON DELETE CASCADE,
    identifier_type     text NOT NULL,
    normalized_value    text NOT NULL,
    raw_value           text NOT NULL,
    brand_id            bigint REFERENCES brands(id) ON DELETE SET NULL,
    supplier_id         bigint REFERENCES suppliers(id) ON DELETE CASCADE,
    source_kind         text NOT NULL,
    source_record_id    text,
    reliability         text NOT NULL DEFAULT 'supporting',
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT catalog_product_identifiers_type_ck CHECK (identifier_type IN ('sterbrust_id', 'manufacturer_article', 'gtin', 'ean', 'upc', 'model', 'supplier_article', 'source_external_id')),
    CONSTRAINT catalog_product_identifiers_reliability_ck CHECK (reliability IN ('global', 'manufacturer', 'supplier_scoped', 'supporting')),
    CONSTRAINT catalog_product_identifiers_supplier_ck CHECK ((identifier_type IN ('supplier_article', 'source_external_id')) = (supplier_id IS NOT NULL))
);

CREATE TABLE brand_aliases (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    brand_id            bigint NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
    alias_raw           text NOT NULL,
    normalized_alias    text NOT NULL,
    approved            boolean NOT NULL DEFAULT false,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT brand_aliases_normalized_uq UNIQUE (normalized_alias)
);

CREATE TABLE product_matches (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id   bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    catalog_product_id  bigint REFERENCES catalog_products(id) ON DELETE RESTRICT,
    status              text NOT NULL,
    match_method        text NOT NULL,
    confidence_score    numeric(6,5) NOT NULL,
    evidence            jsonb NOT NULL DEFAULT '{}'::jsonb,
    conflicts           jsonb NOT NULL DEFAULT '{}'::jsonb,
    rule_version        text NOT NULL,
    auto_accepted       boolean NOT NULL DEFAULT false,
    created_at          timestamptz NOT NULL DEFAULT now(),
    accepted_at         timestamptz,
    reviewed_at         timestamptz,
    CONSTRAINT product_matches_status_ck CHECK (status IN ('EXACT_MATCH', 'HIGH_CONFIDENCE_MATCH', 'REVIEW', 'NEW_CANDIDATE', 'CONFLICT')),
    CONSTRAINT product_matches_confidence_ck CHECK (confidence_score BETWEEN 0 AND 1),
    CONSTRAINT product_matches_json_ck CHECK (jsonb_typeof(evidence) = 'object' AND jsonb_typeof(conflicts) = 'object'),
    CONSTRAINT product_matches_auto_ck CHECK (NOT auto_accepted OR (status IN ('EXACT_MATCH', 'HIGH_CONFIDENCE_MATCH') AND catalog_product_id IS NOT NULL AND jsonb_typeof(evidence) = 'object' AND evidence <> '{}'::jsonb)),
    CONSTRAINT product_matches_source_rule_uq UNIQUE (source_product_id, rule_version)
);

-- Structural placeholder only. Stage 3A does not implement offer selection.
CREATE TABLE catalog_offer_selection (
    catalog_product_id  bigint PRIMARY KEY REFERENCES catalog_products(id) ON DELETE CASCADE,
    selected_offer_id   bigint,
    selection_status    text NOT NULL DEFAULT 'not_evaluated',
    rule_version        text,
    evidence            jsonb NOT NULL DEFAULT '{}'::jsonb,
    evaluated_at        timestamptz,
    CONSTRAINT catalog_offer_selection_status_ck CHECK (selection_status IN ('not_evaluated', 'selected', 'no_eligible_offer', 'review')),
    CONSTRAINT catalog_offer_selection_offer_fk FOREIGN KEY (selected_offer_id)
        REFERENCES offers(id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT catalog_offer_selection_json_ck CHECK (jsonb_typeof(evidence) = 'object')
);

COMMIT;

-- ===== 007_sterbrust_registry_indexes.sql =====
BEGIN;

CREATE INDEX sterbrust_products_catalog_idx ON sterbrust_products (catalog_product_id);
CREATE INDEX sterbrust_products_brand_model_idx ON sterbrust_products (normalized_brand, normalized_model) WHERE normalized_brand IS NOT NULL AND normalized_model IS NOT NULL;
CREATE INDEX sterbrust_products_supplier_article_idx ON sterbrust_products (normalized_brand, normalized_supplier_article) WHERE normalized_supplier_article IS NOT NULL;
CREATE INDEX sterbrust_products_category_idx ON sterbrust_products (category_id);
CREATE INDEX sterbrust_products_properties_gin_idx ON sterbrust_products USING gin (properties);
CREATE INDEX catalog_product_identifiers_lookup_idx ON catalog_product_identifiers (identifier_type, normalized_value, brand_id, supplier_id);
CREATE UNIQUE INDEX catalog_product_identifiers_uq ON catalog_product_identifiers
    (identifier_type, normalized_value, COALESCE(brand_id, 0), COALESCE(supplier_id, 0), catalog_product_id);
CREATE INDEX product_matches_status_idx ON product_matches (status, auto_accepted);
CREATE INDEX product_matches_catalog_idx ON product_matches (catalog_product_id);

COMMIT;

-- ===== 008_sterbrust_supplier_identifiers.sql =====
BEGIN;

CREATE TABLE sterbrust_product_supplier_identifiers (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sterbrust_product_id    text NOT NULL REFERENCES sterbrust_products(sterbrust_product_id) ON DELETE CASCADE,
    catalog_product_id      bigint REFERENCES catalog_products(id) ON DELETE RESTRICT,
    supplier_id             bigint REFERENCES suppliers(id) ON DELETE RESTRICT,
    supplier_code           varchar(64) NOT NULL,
    property_id             bigint NOT NULL,
    property_code           text NOT NULL,
    identifier_type         text NOT NULL DEFAULT 'supplier_article',
    raw_value               text NOT NULL,
    normalized_value        text NOT NULL,
    first_seen_at           timestamptz NOT NULL,
    last_seen_at            timestamptz NOT NULL,
    active                  boolean NOT NULL DEFAULT true,
    raw_metadata            jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sterbrust_supplier_identifiers_supplier_code_ck CHECK (supplier_code ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT sterbrust_supplier_identifiers_type_ck CHECK (identifier_type = 'supplier_article'),
    CONSTRAINT sterbrust_supplier_identifiers_values_ck CHECK (btrim(raw_value) <> '' AND btrim(normalized_value) <> ''),
    CONSTRAINT sterbrust_supplier_identifiers_seen_ck CHECK (last_seen_at >= first_seen_at),
    CONSTRAINT sterbrust_supplier_identifiers_json_ck CHECK (jsonb_typeof(raw_metadata) = 'object'),
    CONSTRAINT sterbrust_supplier_identifiers_observation_uq UNIQUE
        (sterbrust_product_id, property_id, normalized_value)
);

CREATE INDEX sterbrust_supplier_identifiers_lookup_idx
    ON sterbrust_product_supplier_identifiers (supplier_code, normalized_value);
CREATE INDEX sterbrust_supplier_identifiers_product_idx
    ON sterbrust_product_supplier_identifiers (sterbrust_product_id);
CREATE INDEX sterbrust_supplier_identifiers_catalog_idx
    ON sterbrust_product_supplier_identifiers (catalog_product_id)
    WHERE catalog_product_id IS NOT NULL;

-- Deliberately no UNIQUE(supplier_code, normalized_value): duplicate values in
-- the existing Sterbrust catalog are retained for DUPLICATE_IDENTIFIER_REVIEW.

COMMIT;

-- ===== 009_matching_data_quality.sql =====
BEGIN;

ALTER TABLE product_matches
    ADD COLUMN warnings jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN data_quality_flags jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD CONSTRAINT product_matches_warnings_object_ck CHECK (jsonb_typeof(warnings) = 'object'),
    ADD CONSTRAINT product_matches_data_quality_flags_array_ck CHECK (jsonb_typeof(data_quality_flags) = 'array');

ALTER TABLE suppliers
    ADD CONSTRAINT suppliers_id_code_uq UNIQUE (id, code);

ALTER TABLE sterbrust_products
    ADD CONSTRAINT sterbrust_products_id_catalog_uq UNIQUE (sterbrust_product_id, catalog_product_id);

ALTER TABLE sterbrust_product_supplier_identifiers
    ADD CONSTRAINT sterbrust_supplier_identifiers_supplier_code_fk
        FOREIGN KEY (supplier_id, supplier_code)
        REFERENCES suppliers(id, code) ON DELETE RESTRICT,
    ADD CONSTRAINT sterbrust_supplier_identifiers_catalog_relation_fk
        FOREIGN KEY (sterbrust_product_id, catalog_product_id)
        REFERENCES sterbrust_products(sterbrust_product_id, catalog_product_id) ON DELETE RESTRICT;

COMMIT;

-- ===== 010_persistent_match_quality.sql =====
BEGIN;

-- source_products.catalog_product_id remains the authoritative current accepted
-- supplier-to-catalog relationship. product_matches stores decision events.
ALTER TABLE product_matches
    ADD COLUMN last_validated_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN is_current boolean NOT NULL DEFAULT true,
    ADD COLUMN previous_match_id bigint REFERENCES product_matches(id) ON DELETE SET NULL,
    ADD COLUMN decision_fingerprint varchar(64),
    ADD COLUMN warning_fingerprint varchar(64),
    ADD CONSTRAINT product_matches_validation_time_ck CHECK (last_validated_at >= created_at),
    ADD CONSTRAINT product_matches_decision_fingerprint_ck CHECK (
        decision_fingerprint IS NULL OR decision_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    ADD CONSTRAINT product_matches_warning_fingerprint_ck CHECK (
        warning_fingerprint IS NULL OR warning_fingerprint ~ '^[0-9a-f]{64}$'
    );

-- Existing packages can contain one decision per rule version. Mark only the
-- newest one current before enforcing a single current decision per source.
WITH ranked AS (
    SELECT id, row_number() OVER (
        PARTITION BY source_product_id ORDER BY created_at DESC, id DESC
    ) AS position
    FROM product_matches
)
UPDATE product_matches AS target
SET is_current = (ranked.position = 1)
FROM ranked
WHERE target.id = ranked.id;

ALTER TABLE product_matches
    DROP CONSTRAINT product_matches_source_rule_uq;

CREATE UNIQUE INDEX product_matches_one_current_per_source_uq
    ON product_matches (source_product_id)
    WHERE is_current;

CREATE INDEX product_matches_history_idx
    ON product_matches (source_product_id, created_at DESC, id DESC);

CREATE INDEX product_matches_previous_idx
    ON product_matches (previous_match_id)
    WHERE previous_match_id IS NOT NULL;

COMMIT;

-- ===== 011_sterbrust_optional_product_url.sql =====
BEGIN;

-- The read-only Sterbrust registry contains legacy/inactive products for which
-- the API exposes no public URL. Keep those identity records without inventing
-- a URL; when a URL is present it must still be absolute HTTP(S).
ALTER TABLE sterbrust_products
    DROP CONSTRAINT sterbrust_products_url_ck,
    ALTER COLUMN product_url DROP NOT NULL,
    ADD CONSTRAINT sterbrust_products_url_ck
        CHECK (product_url IS NULL OR product_url ~ '^https?://');

COMMIT;

-- ===== 012_web_control_plane_scheduler.sql =====
BEGIN;

-- Stage 6C schema gap: crawl_runs represents work only after it starts.  It
-- cannot persist queued/manual/scheduled intent, leases, deduplication or cron
-- state.  These objects are internal supplier-crawl control-plane state only.
CREATE TABLE crawl_jobs (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id           bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    trigger_type          text NOT NULL,
    crawl_type            text NOT NULL,
    status                text NOT NULL DEFAULT 'queued',
    scheduled_for         timestamptz NOT NULL,
    requested_at          timestamptz NOT NULL DEFAULT now(),
    started_at            timestamptz,
    heartbeat_at          timestamptz,
    lease_expires_at      timestamptz,
    finished_at           timestamptz,
    crawl_run_id          bigint REFERENCES crawl_runs(id) ON DELETE SET NULL,
    settings_snapshot     jsonb NOT NULL,
    error_message         text,
    deduplicated_job_id   bigint REFERENCES crawl_jobs(id) ON DELETE SET NULL,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT crawl_jobs_trigger_ck CHECK (trigger_type IN ('manual', 'schedule')),
    CONSTRAINT crawl_jobs_type_ck CHECK (crawl_type IN ('discovery', 'fast', 'full', 'identity_validation')),
    CONSTRAINT crawl_jobs_status_ck CHECK (status IN (
        'queued', 'running', 'succeeded', 'partial', 'failed', 'cancelled',
        'skipped_locked', 'skipped_already_queued', 'stale_failed'
    )),
    CONSTRAINT crawl_jobs_settings_object_ck CHECK (jsonb_typeof(settings_snapshot) = 'object'),
    CONSTRAINT crawl_jobs_times_ck CHECK (
        (started_at IS NULL OR started_at >= requested_at)
        AND (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)
    )
);

CREATE UNIQUE INDEX crawl_jobs_one_active_supplier_uq
    ON crawl_jobs (supplier_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX crawl_jobs_queue_idx
    ON crawl_jobs (scheduled_for, requested_at, id)
    WHERE status = 'queued';
CREATE INDEX crawl_jobs_supplier_history_idx
    ON crawl_jobs (supplier_id, requested_at DESC, id DESC);
CREATE INDEX crawl_jobs_running_lease_idx
    ON crawl_jobs (lease_expires_at)
    WHERE status = 'running';

CREATE TABLE supplier_schedules (
    supplier_id            bigint PRIMARY KEY REFERENCES suppliers(id) ON DELETE CASCADE,
    enabled                boolean NOT NULL DEFAULT false,
    cron_expression        text,
    timezone               text NOT NULL DEFAULT 'UTC',
    crawl_type             text NOT NULL DEFAULT 'full',
    last_enqueued_for      timestamptz,
    last_evaluated_at      timestamptz,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT supplier_schedules_cron_ck CHECK (
        (NOT enabled) OR (cron_expression IS NOT NULL AND btrim(cron_expression) <> '')
    ),
    CONSTRAINT supplier_schedules_timezone_ck CHECK (btrim(timezone) <> ''),
    CONSTRAINT supplier_schedules_type_ck CHECK (crawl_type IN ('discovery', 'fast', 'full', 'identity_validation'))
);

-- Stable Stage 6B presentation layer.  It does not mutate matching decisions;
-- imports preserve the rule version and full evidence/reason.
CREATE TABLE product_identity_decisions (
    source_product_id      bigint PRIMARY KEY REFERENCES source_products(id) ON DELETE CASCADE,
    decision               text NOT NULL,
    own_model              text,
    reference_model        text,
    product_kind           text,
    best_sterbrust_id      text,
    decision_reason        text NOT NULL,
    conflicts              jsonb NOT NULL DEFAULT '{}'::jsonb,
    identity_characteristics jsonb NOT NULL DEFAULT '{}'::jsonb,
    rule_version           text NOT NULL,
    audited_at             timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT product_identity_decision_ck CHECK (decision IN (
        'EXACT_EXISTING', 'HIGH_CONFIDENCE_EXISTING', 'REVIEW_EXISTING', 'CONFLICT',
        'SAFE_NEW_PRODUCT_CANDIDATE', 'ACCESSORY_OR_COMPATIBILITY_ITEM', 'INSUFFICIENT_IDENTITY'
    )),
    CONSTRAINT product_identity_json_ck CHECK (
        jsonb_typeof(conflicts) = 'object' AND jsonb_typeof(identity_characteristics) = 'object'
    )
);

CREATE INDEX product_identity_decision_idx ON product_identity_decisions (decision, source_product_id);
CREATE INDEX product_identity_kind_idx ON product_identity_decisions (product_kind, source_product_id);
CREATE INDEX source_products_supplier_brand_id_idx ON source_products (supplier_id, brand_raw, id);
CREATE INDEX source_products_supplier_name_id_idx ON source_products (supplier_id, lower(name), id);
CREATE INDEX offers_product_availability_idx ON offers (source_product_id, availability_normalized, id);

-- Preserve existing values: defaults fill only absent keys.
UPDATE suppliers SET rate_settings =
    CASE code
      WHEN 'partner_st' THEN '{"max_concurrency":4,"min_request_interval_seconds":0.20,"jitter_min_seconds":0.0,"jitter_max_seconds":0.10,"request_timeout_seconds":40,"max_attempts":3,"backoff_base_seconds":0.5,"backoff_max_seconds":8,"respect_retry_after":true,"consecutive_error_threshold":5,"cooldown_seconds":30,"max_run_duration_seconds":7200}'::jsonb || rate_settings
      WHEN 'optimum' THEN '{"max_concurrency":3,"min_request_interval_seconds":0.15,"jitter_min_seconds":0.0,"jitter_max_seconds":0.10,"request_timeout_seconds":35,"max_attempts":3,"backoff_base_seconds":0.5,"backoff_max_seconds":8,"respect_retry_after":true,"consecutive_error_threshold":5,"cooldown_seconds":30,"max_run_duration_seconds":7200}'::jsonb || rate_settings
      ELSE rate_settings
    END,
    updated_at = now()
WHERE code IN ('partner_st', 'optimum');

INSERT INTO supplier_schedules (supplier_id, enabled, timezone, crawl_type)
SELECT id, false, 'UTC', 'full' FROM suppliers
ON CONFLICT (supplier_id) DO NOTHING;

COMMIT;

-- ===== 013_operator_admin_review.sql =====
BEGIN;

-- Stage 6D adds internal operator identity and review state.  It does not add
-- any Sterbrust/ESOL write path.
CREATE TABLE app_users (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username        text NOT NULL,
    display_name    text NOT NULL,
    password_hash   text NOT NULL,
    role            text NOT NULL,
    is_active       boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),
    last_login_at   timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT app_users_username_ck CHECK (username = lower(username) AND username ~ '^[a-z0-9][a-z0-9_.-]{2,63}$'),
    CONSTRAINT app_users_display_name_ck CHECK (btrim(display_name) <> ''),
    CONSTRAINT app_users_password_hash_ck CHECK (password_hash LIKE 'scrypt$%'),
    CONSTRAINT app_users_role_ck CHECK (role IN ('ADMIN','OPERATOR','VIEWER')),
    CONSTRAINT app_users_username_uq UNIQUE (username)
);

CREATE TABLE review_cases (
    id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id           bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    lifecycle_status            text NOT NULL DEFAULT 'OPEN',
    priority_rank               integer NOT NULL,
    priority_reason             text NOT NULL,
    automatic_decision          text NOT NULL,
    proposed_sterbrust_id       text REFERENCES sterbrust_products(sterbrust_product_id) ON DELETE SET NULL,
    explanation                 jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_identity_fingerprint char(64) NOT NULL,
    source_identity_snapshot    jsonb NOT NULL,
    assigned_to_user_id         bigint REFERENCES app_users(id) ON DELETE SET NULL,
    postponed_comment           text,
    resolved_decision_class     text,
    opened_at                   timestamptz NOT NULL DEFAULT now(),
    resolved_at                 timestamptz,
    updated_at                  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT review_cases_source_uq UNIQUE (source_product_id),
    CONSTRAINT review_cases_lifecycle_ck CHECK (lifecycle_status IN ('OPEN','ASSIGNED','POSTPONED','RESOLVED','REOPENED_SOURCE_CHANGED')),
    CONSTRAINT review_cases_priority_ck CHECK (priority_rank BETWEEN 1 AND 4),
    CONSTRAINT review_cases_json_ck CHECK (jsonb_typeof(explanation)='object' AND jsonb_typeof(source_identity_snapshot)='object'),
    CONSTRAINT review_cases_fingerprint_ck CHECK (source_identity_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT review_cases_resolution_ck CHECK ((lifecycle_status='RESOLVED') = (resolved_decision_class IS NOT NULL))
);

CREATE INDEX review_cases_queue_idx ON review_cases (lifecycle_status, priority_rank, updated_at, id);
CREATE INDEX review_cases_assignee_idx ON review_cases (assigned_to_user_id, lifecycle_status, priority_rank);

CREATE TABLE review_decisions (
    id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_case_id              bigint NOT NULL REFERENCES review_cases(id) ON DELETE RESTRICT,
    source_product_id           bigint NOT NULL REFERENCES source_products(id) ON DELETE RESTRICT,
    user_id                     bigint NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    decision_class              text NOT NULL,
    sterbrust_product_id        text REFERENCES sterbrust_products(sterbrust_product_id) ON DELETE RESTRICT,
    parent_sterbrust_product_id text REFERENCES sterbrust_products(sterbrust_product_id) ON DELETE RESTRICT,
    comment                     text,
    source_identity_fingerprint char(64) NOT NULL,
    source_identity_snapshot    jsonb NOT NULL,
    previous_decision_id        bigint REFERENCES review_decisions(id) ON DELETE SET NULL,
    created_at                  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT review_decisions_class_ck CHECK (decision_class IN ('MANUAL_CONFIRMED','MANUAL_CONFIRMED_NEW','MANUAL_ACCESSORY','POSTPONED','MARKED_REVIEWED')),
    CONSTRAINT review_decisions_comment_ck CHECK (
      (decision_class='MANUAL_CONFIRMED' AND sterbrust_product_id IS NOT NULL)
      OR (decision_class='MANUAL_CONFIRMED_NEW' AND sterbrust_product_id IS NULL AND btrim(coalesce(comment,''))<>'')
      OR (decision_class='MANUAL_ACCESSORY' AND btrim(coalesce(comment,''))<>'')
      OR decision_class IN ('POSTPONED','MARKED_REVIEWED')
    ),
    CONSTRAINT review_decisions_json_ck CHECK (jsonb_typeof(source_identity_snapshot)='object')
);
CREATE INDEX review_decisions_case_history_idx ON review_decisions (review_case_id, created_at DESC, id DESC);

CREATE TABLE candidate_rejections (
    id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    review_case_id              bigint NOT NULL REFERENCES review_cases(id) ON DELETE RESTRICT,
    source_product_id           bigint NOT NULL REFERENCES source_products(id) ON DELETE RESTRICT,
    sterbrust_product_id        text NOT NULL REFERENCES sterbrust_products(sterbrust_product_id) ON DELETE RESTRICT,
    user_id                     bigint NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    evidence_fingerprint        char(64) NOT NULL,
    comment                     text NOT NULL,
    created_at                  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT candidate_rejections_comment_ck CHECK (btrim(comment)<>''),
    CONSTRAINT candidate_rejections_uq UNIQUE (source_product_id, sterbrust_product_id, evidence_fingerprint)
);

CREATE TABLE audit_events (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id          bigint REFERENCES app_users(id) ON DELETE RESTRICT,
    action           text NOT NULL,
    entity_type      text NOT NULL,
    entity_id        text NOT NULL,
    before_state     jsonb,
    after_state      jsonb,
    comment          text,
    correlation_id   text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT audit_events_action_ck CHECK (btrim(action)<>''),
    CONSTRAINT audit_events_entity_ck CHECK (btrim(entity_type)<>'' AND btrim(entity_id)<>''),
    CONSTRAINT audit_events_json_ck CHECK ((before_state IS NULL OR jsonb_typeof(before_state)='object') AND (after_state IS NULL OR jsonb_typeof(after_state)='object'))
);
CREATE INDEX audit_events_entity_idx ON audit_events (entity_type, entity_id, created_at DESC, id DESC);
CREATE INDEX audit_events_user_idx ON audit_events (user_id, created_at DESC, id DESC);

CREATE OR REPLACE FUNCTION prevent_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only';
END;
$$;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE OR DELETE ON audit_events
FOR EACH ROW EXECUTE FUNCTION prevent_audit_mutation();

ALTER TABLE crawl_jobs ADD COLUMN requested_by_user_id bigint REFERENCES app_users(id) ON DELETE SET NULL;
CREATE INDEX crawl_jobs_requested_by_idx ON crawl_jobs (requested_by_user_id, requested_at DESC, id DESC);

COMMIT;

-- ===== 014_stage6e_operator_data_tools.sql =====
BEGIN;

-- Stage 6E is an internal-data and read-only preview layer.  No table or
-- function in this migration can write to Sterbrust or invoke ESOL.
ALTER TABLE offers
    ADD COLUMN price_type text NOT NULL DEFAULT 'unknown',
    ADD COLUMN price_raw text,
    ADD COLUMN price_source text,
    ADD CONSTRAINT offers_price_type_ck CHECK (price_type IN ('RRP','retail','wholesale','dealer','promo','unknown'));

CREATE TABLE data_quality_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    crawl_run_id bigint REFERENCES crawl_runs(id) ON DELETE SET NULL,
    products_seen integer NOT NULL,
    products_parsed integer NOT NULL,
    metrics jsonb NOT NULL,
    anomaly_codes text[] NOT NULL DEFAULT '{}',
    critical boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT data_quality_counts_ck CHECK (products_seen >= 0 AND products_parsed >= 0),
    CONSTRAINT data_quality_metrics_ck CHECK (jsonb_typeof(metrics)='object')
);
CREATE INDEX data_quality_supplier_time_idx ON data_quality_snapshots(supplier_id,created_at DESC,id DESC);

CREATE TABLE diagnostic_evidence_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    source_product_id bigint REFERENCES source_products(id) ON DELETE CASCADE,
    crawl_run_id bigint REFERENCES crawl_runs(id) ON DELETE SET NULL,
    evidence_type text NOT NULL,
    source_url text NOT NULL,
    http_metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    sanitized_excerpt text,
    parser_version text,
    observed_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT (now()+interval '30 days'),
    CONSTRAINT diagnostic_evidence_type_ck CHECK (evidence_type IN ('parser_error','schema_drift','identity_conflict','material_identity_change')),
    CONSTRAINT diagnostic_evidence_url_ck CHECK (source_url ~ '^https?://'),
    CONSTRAINT diagnostic_evidence_metadata_ck CHECK (jsonb_typeof(http_metadata)='object'),
    CONSTRAINT diagnostic_evidence_expiry_ck CHECK (expires_at>observed_at)
);

CREATE TABLE missing_observations (
    source_product_id bigint PRIMARY KEY REFERENCES source_products(id) ON DELETE CASCADE,
    consecutive_confirmed integer NOT NULL DEFAULT 0,
    last_evidence_type text,
    state text NOT NULL DEFAULT 'ACTIVE',
    first_missing_at timestamptz,
    last_observed_at timestamptz NOT NULL DEFAULT now(),
    last_crawl_run_id bigint REFERENCES crawl_runs(id) ON DELETE SET NULL,
    history jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT missing_observations_count_ck CHECK (consecutive_confirmed>=0),
    CONSTRAINT missing_observations_evidence_ck CHECK (last_evidence_type IS NULL OR last_evidence_type IN ('HTTP_404','HTTP_410','NOT_IN_SITEMAP','NOT_DISCOVERED','TIMEOUT','HTTP_403','HTTP_429','NETWORK_ERROR','PARSER_ERROR','SEEN')),
    CONSTRAINT missing_observations_state_ck CHECK (state IN ('ACTIVE','WATCH','WARNING','MISSING_CANDIDATE')),
    CONSTRAINT missing_observations_history_ck CHECK (jsonb_typeof(history)='array')
);

CREATE TABLE business_rules (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint REFERENCES suppliers(id) ON DELETE CASCADE,
    scope text NOT NULL,
    entity_key text,
    rule_type text NOT NULL,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    reason text NOT NULL,
    created_by bigint NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT business_rules_scope_ck CHECK (scope IN ('supplier','product','category','property')),
    CONSTRAINT business_rules_type_ck CHECK (rule_type IN ('IGNORE_PRODUCT','DO_NOT_IMPORT','FORCE_REVIEW','BRAND_OVERRIDE','CATEGORY_OVERRIDE','PROPERTY_MAPPING_OVERRIDE','DO_NOT_USE_SUPPLIER_FIELD')),
    CONSTRAINT business_rules_config_ck CHECK (jsonb_typeof(config)='object'),
    CONSTRAINT business_rules_reason_ck CHECK (btrim(reason)<>'')
);
CREATE INDEX business_rules_active_idx ON business_rules(supplier_id,scope,entity_key,rule_type) WHERE active;

CREATE TABLE canonical_properties (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE,
    display_name_ru text NOT NULL,
    data_type text NOT NULL,
    canonical_unit text,
    description text,
    active boolean NOT NULL DEFAULT true,
    show_in_characteristics boolean NOT NULL DEFAULT true,
    usable_for_identity boolean NOT NULL DEFAULT false,
    identity_critical boolean NOT NULL DEFAULT false,
    usable_as_filter boolean NOT NULL DEFAULT false,
    created_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT canonical_properties_code_ck CHECK (code ~ '^[A-Z][A-Z0-9_]*$'),
    CONSTRAINT canonical_properties_name_ck CHECK (btrim(display_name_ru)<>''),
    CONSTRAINT canonical_properties_type_ck CHECK (data_type IN ('number','integer','boolean','string','enum','range')),
    CONSTRAINT canonical_properties_identity_ck CHECK (NOT identity_critical OR usable_for_identity)
);

CREATE TABLE supplier_property_mappings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
    category_context text NOT NULL DEFAULT '',
    source_name text NOT NULL,
    normalized_source_name text NOT NULL,
    sample_value text,
    source_unit text,
    inferred_type text,
    canonical_property_id bigint REFERENCES canonical_properties(id) ON DELETE RESTRICT,
    status text NOT NULL DEFAULT 'UNMAPPED',
    confidence numeric(6,5),
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    comment text,
    confirmed_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT supplier_property_mapping_uq UNIQUE(supplier_id,category_context,normalized_source_name),
    CONSTRAINT supplier_property_mapping_status_ck CHECK (status IN ('AUTO_PROPOSED','MANUAL_CONFIRMED','MANUAL_REJECTED','IGNORED','UNMAPPED')),
    CONSTRAINT supplier_property_mapping_confidence_ck CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    CONSTRAINT supplier_property_mapping_evidence_ck CHECK (jsonb_typeof(evidence)='object'),
    CONSTRAINT supplier_property_mapping_confirmed_ck CHECK (status<>'MANUAL_CONFIRMED' OR (canonical_property_id IS NOT NULL AND confirmed_by IS NOT NULL))
);

CREATE TABLE sterbrust_property_mappings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    canonical_property_id bigint NOT NULL REFERENCES canonical_properties(id) ON DELETE CASCADE,
    category_context text NOT NULL DEFAULT '',
    sterbrust_property_id text,
    sterbrust_code text,
    sterbrust_name text,
    sterbrust_type text,
    sterbrust_unit text,
    filter_enabled_evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'UNMAPPED',
    comment text,
    confirmed_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT sterbrust_property_mapping_uq UNIQUE(canonical_property_id,category_context),
    CONSTRAINT sterbrust_property_mapping_status_ck CHECK (status IN ('MATCHED','REVIEW','UNMAPPED','CONFLICT','IGNORED')),
    CONSTRAINT sterbrust_property_mapping_evidence_ck CHECK (jsonb_typeof(filter_enabled_evidence)='object')
);

CREATE TABLE category_filter_profiles (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    category_key text NOT NULL UNIQUE,
    display_name_ru text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    created_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE category_filter_profile_properties (
    profile_id bigint NOT NULL REFERENCES category_filter_profiles(id) ON DELETE CASCADE,
    canonical_property_id bigint NOT NULL REFERENCES canonical_properties(id) ON DELETE CASCADE,
    use_as_characteristic boolean NOT NULL DEFAULT true,
    use_as_filter boolean NOT NULL DEFAULT false,
    position integer NOT NULL DEFAULT 0,
    PRIMARY KEY(profile_id,canonical_property_id),
    CONSTRAINT category_filter_profile_position_ck CHECK(position>=0)
);

CREATE TABLE field_observations (
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    field_name text NOT NULL,
    value jsonb,
    source_kind text NOT NULL,
    source_path text,
    observed_at timestamptz NOT NULL,
    normalized_by text,
    PRIMARY KEY(source_product_id,field_name),
    CONSTRAINT field_observations_kind_ck CHECK(source_kind IN ('supplier_html','supplier_json','supplier_xml','supplier_api','operator','derived'))
);

CREATE TABLE field_update_policies (
    field_name text PRIMARY KEY,
    policy text NOT NULL,
    reason text,
    updated_by bigint REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT field_update_policy_ck CHECK(policy IN ('SUPPLIER_ALLOWED','MANUAL_ONLY','STERBRUST_OWNED','REVIEW_REQUIRED','NEVER_OVERWRITE'))
);
INSERT INTO field_update_policies(field_name,policy,reason) VALUES
 ('price','SUPPLIER_ALLOWED','Commercial supplier field'),
 ('availability','SUPPLIER_ALLOWED','Commercial supplier field'),
 ('quantity','SUPPLIER_ALLOWED','Commercial supplier field'),
 ('description','STERBRUST_OWNED','Editorial content is protected'),
 ('seo_title','STERBRUST_OWNED','Manual SEO field'),
 ('seo_description','STERBRUST_OWNED','Manual SEO field'),
 ('category','MANUAL_ONLY','Category requires operator control'),
 ('brand','REVIEW_REQUIRED','Supplier changes require review'),
 ('main_image','NEVER_OVERWRITE','Primary media is protected');

CREATE TABLE reparse_previews (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE CASCADE,
    requested_by bigint NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    current_data jsonb NOT NULL,
    proposed_data jsonb NOT NULL,
    diff jsonb NOT NULL,
    persisted boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT reparse_preview_json_ck CHECK(jsonb_typeof(current_data)='object' AND jsonb_typeof(proposed_data)='object' AND jsonb_typeof(diff)='object')
);

COMMIT;

-- ===== 015_commercial_capture_observations.sql =====
BEGIN;

-- Additive, append-only evidence for public commercial observations.  This
-- migration never creates catalog_products or product_matches and does not
-- change offer-selection policy.
CREATE TABLE supplier_http_captures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE RESTRICT,
    requested_url text NOT NULL,
    final_url text NOT NULL,
    http_status smallint,
    content_type text,
    observed_at timestamptz NOT NULL,
    capture_fingerprint char(64) NOT NULL,
    response_sha256 char(64) NOT NULL,
    evidence_sha256 char(64) NOT NULL,
    evidence_ref text NOT NULL,
    redirect_urls jsonb NOT NULL DEFAULT '[]'::jsonb,
    region_code text NOT NULL DEFAULT '',
    region_label text,
    diagnostics jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT supplier_http_captures_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT supplier_http_captures_urls_ck CHECK (requested_url ~ '^https?://' AND final_url ~ '^https?://'),
    CONSTRAINT supplier_http_captures_status_ck CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    CONSTRAINT supplier_http_captures_fingerprint_ck CHECK (capture_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT supplier_http_captures_response_hash_ck CHECK (response_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT supplier_http_captures_evidence_hash_ck CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT supplier_http_captures_redirects_array_ck CHECK (jsonb_typeof(redirect_urls) = 'array'),
    CONSTRAINT supplier_http_captures_diagnostics_object_ck CHECK (jsonb_typeof(diagnostics) = 'object'),
    CONSTRAINT supplier_http_captures_product_capture_uq UNIQUE (source_product_id, capture_fingerprint),
    CONSTRAINT supplier_http_captures_id_product_uq UNIQUE (id, source_product_id)
);

CREATE INDEX supplier_http_captures_supplier_observed_idx
    ON supplier_http_captures (supplier_id, observed_at DESC, id DESC);

CREATE TABLE offer_commercial_observations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    supplier_id bigint NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
    source_product_id bigint NOT NULL REFERENCES source_products(id) ON DELETE RESTRICT,
    offer_id bigint NOT NULL REFERENCES offers(id) ON DELETE RESTRICT,
    capture_id bigint NOT NULL REFERENCES supplier_http_captures(id) ON DELETE RESTRICT,
    observed_at timestamptz NOT NULL,
    extraction_fingerprint char(64) NOT NULL,
    price_state text NOT NULL,
    price numeric(18,4),
    old_price numeric(18,4),
    currency varchar(3),
    availability_raw text,
    availability_normalized text NOT NULL DEFAULT 'unknown',
    price_type text NOT NULL DEFAULT 'unknown',
    price_raw text,
    price_source text,
    extraction_evidence jsonb NOT NULL,
    unusable_price_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    region_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT offer_commercial_observations_product_supplier_fk FOREIGN KEY (source_product_id, supplier_id)
        REFERENCES source_products(id, supplier_id) ON DELETE RESTRICT,
    CONSTRAINT offer_commercial_observations_offer_product_fk FOREIGN KEY (offer_id, source_product_id)
        REFERENCES offers(id, source_product_id) ON DELETE RESTRICT,
    CONSTRAINT offer_commercial_observations_capture_product_fk FOREIGN KEY (capture_id, source_product_id)
        REFERENCES supplier_http_captures(id, source_product_id) ON DELETE RESTRICT,
    CONSTRAINT offer_commercial_observations_fingerprint_ck CHECK (extraction_fingerprint ~ '^[0-9a-f]{64}$'),
    CONSTRAINT offer_commercial_observations_state_ck CHECK (price_state IN ('numeric_public','price_on_request','missing','parse_error','zero_invalid','ambiguous')),
    CONSTRAINT offer_commercial_observations_price_ck CHECK (price IS NULL OR price > 0),
    CONSTRAINT offer_commercial_observations_old_price_ck CHECK (old_price IS NULL OR old_price > 0),
    CONSTRAINT offer_commercial_observations_currency_ck CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
    CONSTRAINT offer_commercial_observations_price_state_ck CHECK (
        (price_state = 'numeric_public' AND price IS NOT NULL AND currency IS NOT NULL)
        OR (price_state <> 'numeric_public' AND price IS NULL AND old_price IS NULL)
    ),
    CONSTRAINT offer_commercial_observations_availability_ck CHECK (availability_normalized IN ('unknown','in_stock','out_of_stock','preorder','incoming','backorder','discontinued')),
    CONSTRAINT offer_commercial_observations_public_type_ck CHECK (price_type = 'unknown'),
    CONSTRAINT offer_commercial_observations_evidence_object_ck CHECK (jsonb_typeof(extraction_evidence) = 'object'),
    CONSTRAINT offer_commercial_observations_reasons_array_ck CHECK (jsonb_typeof(unusable_price_reasons) = 'array'),
    CONSTRAINT offer_commercial_observations_capture_fingerprint_uq UNIQUE (source_product_id, capture_id, extraction_fingerprint)
);

CREATE INDEX offer_commercial_observations_product_time_idx
    ON offer_commercial_observations (source_product_id, observed_at DESC, id DESC);

-- History is immutable even to the runtime table owner.  RESTRICT FKs make
-- source/offer deletion fail rather than silently erasing observations.
CREATE OR REPLACE FUNCTION commercial_history_append_only()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'commercial history is append-only';
END;
$$;

CREATE TRIGGER supplier_http_captures_append_only
    BEFORE UPDATE OR DELETE ON supplier_http_captures
    FOR EACH ROW EXECUTE FUNCTION commercial_history_append_only();

CREATE TRIGGER offer_commercial_observations_append_only
    BEFORE UPDATE OR DELETE ON offer_commercial_observations
    FOR EACH ROW EXECUTE FUNCTION commercial_history_append_only();

REVOKE UPDATE, DELETE ON supplier_http_captures, offer_commercial_observations FROM PUBLIC;

COMMIT;

-- ===== 016_review_decisions_source_product_index.sql =====
BEGIN;

-- review_decisions.source_product_id references source_products(id) but has no
-- index, so per-product decision lookups and ON DELETE checks scan the table.
-- Additive and idempotent; no data changes.
CREATE INDEX IF NOT EXISTS review_decisions_source_product_idx ON review_decisions (source_product_id);

COMMIT;

-- ===== 017_session_revocation_login_throttle_heartbeats.sql =====
BEGIN;

-- Session revocation: every signed session cookie carries the user's
-- session_version; bumping it (logout, deactivation, admin action) invalidates
-- all of that user's outstanding sessions without a server-side session table.
ALTER TABLE app_users ADD COLUMN session_version integer NOT NULL DEFAULT 1;
ALTER TABLE app_users ADD CONSTRAINT app_users_session_version_ck CHECK (session_version >= 1);

-- Login throttle shared by all web workers and surviving restarts.
-- throttle_key is sha256(username || NUL || client address); no raw usernames
-- or addresses are stored. Rows are pruned by the application.
CREATE TABLE login_failures (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    throttle_key    char(64) NOT NULL,
    failed_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT login_failures_key_ck CHECK (throttle_key ~ '^[0-9a-f]{64}$')
);

CREATE INDEX login_failures_key_time_idx ON login_failures (throttle_key, failed_at);
CREATE INDEX login_failures_failed_at_idx ON login_failures (failed_at);

-- Liveness of background loops (scheduler, orchestrator) for /health.
CREATE TABLE component_heartbeats (
    component               text PRIMARY KEY,
    last_tick_at            timestamptz NOT NULL,
    last_success_at         timestamptz,
    last_error_at           timestamptz,
    last_error              text,
    consecutive_failures    integer NOT NULL DEFAULT 0,
    poll_seconds            double precision NOT NULL,
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT component_heartbeats_component_ck CHECK (component IN ('scheduler','orchestrator')),
    CONSTRAINT component_heartbeats_failures_ck CHECK (consecutive_failures >= 0),
    CONSTRAINT component_heartbeats_poll_ck CHECK (poll_seconds > 0)
);

COMMIT;

-- ===== 018_login_throttle_non_destructive_reset.sql =====
BEGIN;

-- Preserve failure evidence; runtime needs SELECT/INSERT/UPDATE, never DELETE.
ALTER TABLE public.login_failures ADD COLUMN IF NOT EXISTS cleared_at timestamptz;
CREATE INDEX IF NOT EXISTS login_failures_active_key_time_idx
    ON public.login_failures (throttle_key, failed_at) WHERE cleared_at IS NULL;

COMMIT;

-- ===== 019_application_accounts.sql =====
BEGIN;

CREATE TABLE app_access_profiles (
    code text PRIMARY KEY CHECK (code ~ '^[A-Z][A-Z0-9_]{2,47}$'),
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 100),
    base_role text NOT NULL CHECK (base_role IN ('ADMIN','OPERATOR','VIEWER')),
    permissions jsonb NOT NULL CHECK (jsonb_typeof(permissions)='array'),
    is_builtin boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO app_access_profiles(code,name,base_role,permissions,is_builtin) VALUES
 ('ADMIN','Главный администратор','ADMIN','["*"]',true),
 ('SUPPLIER_MANAGER','Менеджер поставщиков','OPERATOR',
  '["catalog.read","supplier.manage","matching.read","matching.manage","xml.read","xml.generate","reports.read","settings.read","applications.read"]',true),
 ('CONTENT_MANAGER','Контент-менеджер','OPERATOR',
  '["competitor.read","applications.read"]',true),
 ('ANALYST','Аналитик','VIEWER',
  '["catalog.read","matching.read","xml.read","competitor.read","reports.read","applications.read"]',true),
 ('OBSERVER','Наблюдатель','VIEWER','["catalog.read"]',true);

ALTER TABLE app_users ADD COLUMN must_change_password boolean NOT NULL DEFAULT false;
ALTER TABLE app_users ADD COLUMN access_profile text REFERENCES app_access_profiles(code);
CREATE INDEX app_users_access_profile_idx ON app_users(access_profile);
-- Existing accounts, password hashes, sessions and history are retained.

COMMIT;

-- ===== 020_content_studio.sql =====
-- Apply only to an explicitly approved target. No public/business table rewrite.
BEGIN;
CREATE SCHEMA content_studio;
CREATE TABLE content_studio.schema_version(version integer PRIMARY KEY CHECK(version=1));
INSERT INTO content_studio.schema_version VALUES(1);
CREATE TABLE content_studio.projects(id text PRIMARY KEY CHECK(id ~ '^[0-9a-f]{32}$'),title text NOT NULL,revision integer NOT NULL,payload text NOT NULL,updated_at text NOT NULL);
CREATE TABLE content_studio.revisions(project_id text NOT NULL REFERENCES content_studio.projects(id),revision integer NOT NULL,payload text NOT NULL,created_at text NOT NULL,hash text NOT NULL,PRIMARY KEY(project_id,revision));
CREATE TABLE content_studio.media(id text PRIMARY KEY CHECK(id ~ '^[0-9a-f]{32}$'),project_id text NOT NULL REFERENCES content_studio.projects(id),metadata text NOT NULL);
CREATE TABLE content_studio.composition_runs(id text PRIMARY KEY,project_id text NOT NULL REFERENCES content_studio.projects(id),revision integer NOT NULL,payload text NOT NULL,created_at text NOT NULL);
CREATE TABLE content_studio.ai_settings(singleton integer PRIMARY KEY CHECK(singleton=1),payload text NOT NULL);
CREATE TABLE content_studio.ai_gateway(singleton integer PRIMARY KEY CHECK(singleton=1),payload text NOT NULL);
CREATE TABLE content_studio.vk_settings(singleton integer PRIMARY KEY CHECK(singleton=1),payload text NOT NULL);
CREATE TABLE content_studio.vk_intents(id text PRIMARY KEY,project_id text NOT NULL REFERENCES content_studio.projects(id),revision integer NOT NULL,digest text NOT NULL UNIQUE,payload text NOT NULL,state text NOT NULL,expires double precision NOT NULL,result text NOT NULL,created_at text NOT NULL);
CREATE TABLE content_studio.vk_steps(id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,intent_id text NOT NULL REFERENCES content_studio.vk_intents(id),stage text NOT NULL,state text NOT NULL,payload text NOT NULL,created_at text NOT NULL);
CREATE UNIQUE INDEX vk_single_dispatch ON content_studio.vk_steps(intent_id) WHERE stage='dispatch_claim';
CREATE INDEX media_project ON content_studio.media(project_id);
CREATE INDEX composition_project ON content_studio.composition_runs(project_id,created_at DESC);
CREATE INDEX intents_project ON content_studio.vk_intents(project_id,created_at DESC);
CREATE TABLE content_studio.project_access(project_id text NOT NULL REFERENCES content_studio.projects(id),user_id bigint NOT NULL REFERENCES public.app_users(id),can_edit boolean NOT NULL DEFAULT false,PRIMARY KEY(project_id,user_id));
CREATE TABLE content_studio.audit_events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,actor_id bigint NOT NULL REFERENCES public.app_users(id),action text NOT NULL,object_id text,created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE content_studio.migration_receipts(source_sha256 text PRIMARY KEY,manifest text NOT NULL,imported_at timestamptz NOT NULL DEFAULT now());
INSERT INTO content_studio.ai_settings VALUES(1,'{}');
INSERT INTO content_studio.ai_gateway VALUES(1,'{"revision":0,"profiles":{},"tasks":{},"default":"legacy"}');
INSERT INTO content_studio.vk_settings VALUES(1,'{}');
-- Existing least-privilege runtime, no owner role used by web. Only new schema.
-- Granted only where that role exists (the Unified RC deployment); a scratch
-- or CI database without rc_runtime applies the schema and skips the grants.
DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT USAGE ON SCHEMA content_studio TO rc_runtime;
        GRANT SELECT ON content_studio.schema_version TO rc_runtime;
        GRANT SELECT,INSERT,UPDATE ON content_studio.projects,content_studio.revisions,content_studio.media,content_studio.composition_runs,content_studio.ai_settings,content_studio.ai_gateway,content_studio.vk_settings,content_studio.vk_intents,content_studio.vk_steps,content_studio.project_access TO rc_runtime;
        GRANT SELECT,INSERT ON content_studio.audit_events TO rc_runtime;
        GRANT USAGE,SELECT ON SEQUENCE content_studio.vk_steps_id_seq,content_studio.audit_events_id_seq TO rc_runtime;
    END IF;
END
$grants$;
COMMIT;

-- ===== 021_ivstankomaster_supplier.sql =====
-- Register a passive namespace. Supplier activation stays under the operator's control.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'ivstankomaster', 'Ивстанкомастер', 'https://ivstankomaster.ru/', 'ivstankomaster', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 30, "max_run_duration_seconds": 900}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 20, "max_attempts": 1,
      "max_run_duration_seconds": 900}'::jsonb
)
ON CONFLICT (code) DO NOTHING;

-- ===== 022_audit_events_recent_index.sql =====
BEGIN;

-- The settings page and audit listings read the newest events first
-- (ORDER BY created_at DESC, id DESC LIMIT n); login auditing makes the table
-- grow with every sign-in. Additive and idempotent; no data changes.
CREATE INDEX IF NOT EXISTS audit_events_recent_idx ON audit_events (created_at DESC, id DESC);

COMMIT;

-- ===== 023_content_manager_profile_permissions.sql =====
BEGIN;

-- 019 seeded CONTENT_MANAGER without the Content Studio permissions that
-- accounts.BUILTINS defines, so on PostgreSQL that profile got 403 on the
-- whole studio. Only the untouched 019 seed is updated: a profile already
-- edited by an administrator is left as it is.
UPDATE app_access_profiles
   SET permissions = '["competitor.read","applications.read","content.read","content.edit","content.media","content.export","content.rules.manage","content.ai.use","content.site.export"]'::jsonb,
       updated_at = now()
 WHERE code = 'CONTENT_MANAGER'
   AND is_builtin
   AND permissions = '["competitor.read","applications.read"]'::jsonb;

COMMIT;

-- ===== 024_cnc1_metalcraft_supplier.sql =====
-- Register a passive supplier for MetalCraft machine tools. Activation is manual.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'cnc1_metalcraft', 'CNC1 — станки MetalCraft', 'https://cnc1.ru/', 'cnc1_metalcraft', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 100, "max_run_duration_seconds": 3600}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 20, "max_attempts": 1,
      "max_run_duration_seconds": 3600}'::jsonb
)
ON CONFLICT (code) DO NOTHING;

-- ===== 025_stanko_tech_supplier.sql =====
-- Register a passive source, leaving other supplier rows untouched.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'stanko_tech', 'Станко-Тех', 'https://stanko-tech.ru/', 'stanko_tech', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 350, "max_run_duration_seconds": 7200}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 20, "max_attempts": 1,
      "max_run_duration_seconds": 7200}'::jsonb
)
ON CONFLICT (code) DO NOTHING;

-- ===== 026_kami_domain_move.sql =====
-- KAMI moved www.stanki.ru -> kami-stanki.ru on 2026-12-02 (HTTP 301, same paths).
-- Only the fields the collector reads to build its queue change here. HTTP
-- captures keep the host that was really fetched. Media and category URLs are
-- rewritten by the next refresh, which also records the move as a change.
UPDATE suppliers
   SET base_url = 'https://kami-stanki.ru/'
 WHERE code = 'kami' AND base_url = 'https://www.stanki.ru/';

UPDATE source_products sp
   SET source_url = 'https://kami-stanki.ru/' || substr(sp.source_url, length('https://www.stanki.ru/') + 1)
  FROM suppliers s
 WHERE s.id = sp.supplier_id AND s.code = 'kami'
   AND sp.source_url LIKE 'https://www.stanki.ru/%';

UPDATE source_products sp
   SET canonical_url = 'https://kami-stanki.ru/' || substr(sp.canonical_url, length('https://www.stanki.ru/') + 1)
  FROM suppliers s
 WHERE s.id = sp.supplier_id AND s.code = 'kami'
   AND sp.canonical_url LIKE 'https://www.stanki.ru/%';

-- ===== 027_price_lists.sql =====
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

-- ===== 028_publisher.sql =====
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

-- ===== 029_supply_channels.sql =====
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

-- ===== 030_price_wizard.sql =====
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
-- ===== 031_publisher_price_settings.sql =====
-- ТЗ v1.2 E1, owner decision 17.12.2026: the VAT rate is a setting of the price rule, and a supplier that gives only a
-- Dealer price gets the operator's own markup.  Additive; nothing is rewritten.  The new columns are covered by the
-- table-level GRANTs of migration 028 (INSERT, UPDATE on publisher.price_rules for publisher_app).  The same file
-- gives publisher_app read access to the SKU tables the MCP tools read.
BEGIN;

ALTER TABLE publisher.price_rules
    ADD COLUMN vat_rate      numeric(6,4) NOT NULL DEFAULT 0.2000,
    ADD COLUMN dealer_markup numeric(9,6),
    ADD CONSTRAINT price_rules_vat_rate_ck CHECK (vat_rate >= 0 AND vat_rate < 1),
    ADD CONSTRAINT price_rules_dealer_markup_ck CHECK (dealer_markup IS NULL OR dealer_markup > 0);

COMMENT ON COLUMN publisher.price_rules.vat_rate IS 'VAT share used by vat_mode add_vat / strip_vat; the owner changes it here, not in code';
COMMENT ON COLUMN publisher.price_rules.dealer_markup IS 'Own markup for a supplier that has only a dealer price when the rule wants another type';

-- E1: the MCP server runs as publisher_app and reads SKU.  Migration 028 gave that role only the publisher schema, the
-- supply_channels schema and public.suppliers.  Read access to the card, offer and match tables is added here, only when
-- the role exists (the database owner creates it, RUNBOOK §6.3a).  No write right on any of them.
DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT SELECT ON public.catalog_products, public.brands, public.catalog_product_identifiers, public.sterbrust_products,
            public.source_products, public.offers, public.product_media, public.product_properties, public.product_matches,
            public.review_cases TO publisher_app;
    END IF;
END
$grants$;

COMMIT;

-- ===== 032_publisher_prices.sql =====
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

-- ===== 033_yumz_supplier.sql =====
-- Register a passive source, leaving other supplier rows untouched.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'yumz', 'ЮМЗ', 'https://yumz.group/', 'yumz', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 350, "max_run_duration_seconds": 7200}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 20, "max_attempts": 1,
      "max_run_duration_seconds": 7200}'::jsonb
)
ON CONFLICT (code) DO NOTHING;

-- ===== 034_existing_link_checks.sql =====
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

-- ===== 035_publisher_regional_prices.sql =====
-- Publisher stage E2.1: regional price types follow BASE (ADR-031).
-- Additive.  Every existing rule keeps an empty list, that is, it still changes BASE only.
BEGIN;

-- Price types of the site written together with BASE: 3 = MSK, 4 = SPB.  Only existing records are changed.
ALTER TABLE publisher.price_rules
    ADD COLUMN regional_groups integer[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT price_rules_regional_ck CHECK (regional_groups <@ ARRAY[3, 4] AND array_position(regional_groups, NULL) IS NULL);

-- The regional records of the card as the dry run saw them: [{"group": 3, "name": "MSK", "price": "1000.00"}].
ALTER TABLE publisher.price_plan_rows
    ADD COLUMN regional jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD CONSTRAINT price_plan_rows_regional_ck CHECK (jsonb_typeof(regional) = 'array');

COMMIT;

-- ===== 036_matching_pilot.sql =====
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

-- ===== 037_publisher_first_price.sql =====
-- Publisher stage E2.1: the first price of a card (ADR-037).
-- Additive.  Every existing rule keeps false, that is, it still changes existing price records only.
BEGIN;

-- true: a simple product without a single price record may get its first BASE.  Each one is approved by a person.
ALTER TABLE publisher.price_rules
    ADD COLUMN create_first_price boolean NOT NULL DEFAULT false;

COMMIT;

-- ===== 038_source_redirect_settings.sql =====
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

-- ===== 039_delta_tehno_supplier.sql =====
-- Register a passive source, leaving other supplier rows untouched.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'delta_tehno', 'Дельта-Техно', 'https://delta-tehno.ru/', 'delta_tehno', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 20, "max_run_duration_seconds": 18000}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 30, "max_attempts": 1,
      "max_run_duration_seconds": 18000}'::jsonb
)
ON CONFLICT (code) DO NOTHING;

-- ===== 040_unisender.sql =====
-- «UniSender → Списки», read-only stage (ADR-041).
-- Additive: a new schema, no change to existing tables.  There is no table for writing to UniSender.
-- Open addresses, phones, IP, keys and provider answers are never stored: an address is an HMAC and a mask.
BEGIN;

CREATE SCHEMA unisender;

-- Which lists belong to which environment.  The runtime role only reads it: a profile changes by migration or by the DBA.
CREATE TABLE unisender.profiles (
    code            text PRIMARY KEY CHECK (code ~ '^[a-z][a-z0-9_]{1,31}$'),
    path            text NOT NULL DEFAULT 'N' CHECK (path IN ('N', 'S', 'W')),
    allowed_writers text[] NOT NULL DEFAULT '{}'
);
CREATE TABLE unisender.profile_lists (
    profile     text NOT NULL REFERENCES unisender.profiles(code),
    list_id     bigint NOT NULL CHECK (list_id > 0),
    role        text NOT NULL CHECK (role IN ('source', 'personal', 'business')),
    title       text NOT NULL CHECK (title <> ''),
    title_match text NOT NULL DEFAULT 'exact' CHECK (title_match IN ('exact', 'prefix')),
    PRIMARY KEY (profile, list_id),
    UNIQUE (profile, role)
);
INSERT INTO unisender.profiles (code) VALUES ('prod');
INSERT INTO unisender.profile_lists (profile, list_id, role, title, title_match) VALUES
    ('prod', 2, 'source', 'основная база', 'prefix'),
    ('prod', 911, 'personal', 'физические лица', 'exact'),
    ('prod', 912, 'business', 'юридические лица', 'exact');

-- Connection and settings of one profile.  Replacing the API key touches the key columns only.
CREATE TABLE unisender.accounts (
    profile             text PRIMARY KEY REFERENCES unisender.profiles(code),
    revision            bigint NOT NULL DEFAULT 0,
    enabled             boolean NOT NULL DEFAULT false,
    encrypted_key       bytea,
    key_version         text,
    checked_at          timestamptz,
    check_ok            boolean,
    schedule_enabled    boolean NOT NULL DEFAULT false,
    schedule_enabled_at timestamptz,
    schedule_time       time NOT NULL DEFAULT '09:00',
    -- Admission rule of question В4: 'a' active and available, 'b' also a confirmation time.
    consent_rule        text NOT NULL DEFAULT 'b' CHECK (consent_rule IN ('a', 'b')),
    -- Rule 17 waits for experiment К5.
    role_rule           boolean NOT NULL DEFAULT false,
    reference_rows      integer CHECK (reference_rows > 0),
    baseline_run_id     bigint,
    worker_seen_at      timestamptz,
    CHECK ((encrypted_key IS NULL) = (key_version IS NULL)),
    CHECK (NOT enabled OR encrypted_key IS NOT NULL)
);
INSERT INTO unisender.accounts (profile) VALUES ('prod');

-- Proof that the HMAC key file still holds the key of a version, not another key under the same number.
CREATE TABLE unisender.hmac_versions (
    version     text PRIMARY KEY,
    check_value text NOT NULL
);

-- Append-only: the newest row of a kind is in force.
CREATE TABLE unisender.dictionaries (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind       text NOT NULL CHECK (kind IN ('public_domains', 'role_names', 'own_domains')),
    entries    text[] NOT NULL CHECK (array_position(entries, NULL) IS NULL),
    reason     text NOT NULL,
    changed_by bigint,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO unisender.dictionaries (kind, entries, reason) VALUES
    ('public_domains', string_to_array('mail.ru bk.ru inbox.ru list.ru internet.ru yandex.ru yandex.com ya.ru yandex.by yandex.kz yandex.com.tr gmail.com googlemail.com rambler.ru ro.ru autorambler.ru myrambler.ru rambler.ua lenta.ru outlook.com outlook.ru hotmail.com hotmail.ru live.com live.ru msn.com yahoo.com yahoo.ru yahoo.co.uk yahoo.de yahoo.fr yahoo.co.jp ymail.com rocketmail.com icloud.com icloud.ru me.com mac.com aol.com aim.com proton.me protonmail.com protonmail.ch pm.me gmx.com gmx.net gmx.de mail.com tutanota.com tuta.com', ' '), 'Начальный список из PR №1'),
    ('role_names', string_to_array('abuse admin billing contact help hostmaster info mail marketing noreply no-reply office postmaster root sales security support webmaster', ' '), 'Начальный список, проверить опытом К5'),
    ('own_domains', '{}', 'Пусто до ответа владельца');

CREATE TABLE unisender.runs (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    trigger       text NOT NULL CHECK (trigger IN ('manual', 'schedule')),
    slot          date,
    requested_by  bigint,
    revision      bigint NOT NULL,
    state         text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'complete', 'stopped')),
    attempts      smallint NOT NULL DEFAULT 0,
    baseline      boolean NOT NULL DEFAULT false,
    requested_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at   timestamptz,
    snapshot_at   timestamptz,
    upper_bound   timestamptz,
    rules_version text,
    report        jsonb,
    reason        text,
    CHECK ((trigger = 'schedule') = (slot IS NOT NULL)),
    CHECK ((state IN ('complete', 'stopped')) = (finished_at IS NOT NULL)),
    UNIQUE (profile, slot)
);
CREATE UNIQUE INDEX unisender_one_open_run ON unisender.runs (profile) WHERE state IN ('queued', 'running');
ALTER TABLE unisender.accounts ADD FOREIGN KEY (baseline_run_id) REFERENCES unisender.runs(id);

-- Registry of refusals of the whole base.  A row is never deleted; it only stops being active.
CREATE TABLE unisender.refusals (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    contact_id    bigint NOT NULL,
    fingerprint   text,
    hmac_version  text REFERENCES unisender.hmac_versions(version),
    reason        text NOT NULL CHECK (reason IN ('UNSUBSCRIBED_ALL', 'SPAM_FOLDER', 'BLOCKED', 'UNSUBSCRIBED_LIST', 'DISABLED', 'REMOVED')),
    list_id       bigint,
    source        text NOT NULL CHECK (source IN ('snapshot', 'membership')),
    first_seen    timestamptz NOT NULL,
    last_seen     timestamptz NOT NULL,
    state         text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'cancelled')),
    cancelled_by  bigint,
    cancelled_at  timestamptz,
    cancel_reason text,
    CHECK ((fingerprint IS NULL) = (hmac_version IS NULL)),
    CHECK ((state = 'cancelled') = (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)),
    -- An opt-out and a block are never cancelled by hand, whatever the panel sends.
    CHECK (state = 'active' OR reason IN ('SPAM_FOLDER', 'DISABLED', 'REMOVED'))
);
CREATE UNIQUE INDEX unisender_active_refusal ON unisender.refusals (profile, contact_id, reason, list_id, fingerprint) NULLS NOT DISTINCT WHERE state = 'active';
CREATE INDEX unisender_refusals_by_fingerprint ON unisender.refusals (profile, fingerprint);

-- Who was seen in a target list.  A row is never deleted.
CREATE TABLE unisender.memberships (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile      text NOT NULL,
    list_id      bigint NOT NULL,
    contact_id   bigint NOT NULL,
    fingerprint  text,
    hmac_version text REFERENCES unisender.hmac_versions(version),
    source       text NOT NULL CHECK (source IN ('baseline', 'external', 'allowed_writer', 'module')),
    -- present: in the list at the last pass; vanished: the contact is not in the account; pending: left the list, waits for
    -- the administrator; removed: left the list, a refusal exists; closed: left the list, explained or cancelled.
    state        text NOT NULL DEFAULT 'present' CHECK (state IN ('present', 'vanished', 'pending', 'removed', 'closed')),
    first_seen   timestamptz NOT NULL,
    last_seen    timestamptz NOT NULL,
    CHECK ((fingerprint IS NULL) = (hmac_version IS NULL)),
    FOREIGN KEY (profile, list_id) REFERENCES unisender.profile_lists(profile, list_id),
    UNIQUE NULLS NOT DISTINCT (profile, contact_id, list_id, fingerprint)
);

-- «Ждёт решения администратора».
CREATE TABLE unisender.decisions (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile           text NOT NULL REFERENCES unisender.profiles(code),
    kind              text NOT NULL CHECK (kind IN ('ROWS_DROP', 'MASS_REMOVAL', 'RESTORED')),
    run_id            bigint REFERENCES unisender.runs(id),
    details           jsonb NOT NULL DEFAULT '{}',
    opened_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at       timestamptz,
    resolved_by       bigint,
    resolution        text,
    resolution_reason text,
    CHECK ((resolved_at IS NULL) = (resolution IS NULL) AND (resolved_at IS NULL) = (resolution_reason IS NULL))
);
CREATE UNIQUE INDEX unisender_one_open_decision ON unisender.decisions (profile, kind) WHERE resolved_at IS NULL;

-- Outcomes of the last complete pass only.  Older passes keep numbers in runs.report.
CREATE TABLE unisender.outcomes (
    profile      text NOT NULL REFERENCES unisender.profiles(code),
    contact_id   bigint NOT NULL,
    run_id       bigint NOT NULL REFERENCES unisender.runs(id),
    outcome      text NOT NULL,
    reason       text NOT NULL,
    membership   bigint[] NOT NULL,
    masked       text NOT NULL,
    domain       text NOT NULL,
    subscribed   timestamptz,
    is_new       boolean NOT NULL,
    PRIMARY KEY (profile, contact_id)
);
CREATE INDEX unisender_outcomes_by_code ON unisender.outcomes (profile, outcome, contact_id);

-- Append-only journal of administrator actions: who, what, when, why.
CREATE TABLE unisender.events (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    operator_id   bigint NOT NULL,
    operator_name text NOT NULL,
    action        text NOT NULL,
    reason        text NOT NULL CHECK (reason <> ''),
    details       jsonb NOT NULL DEFAULT '{}',
    happened_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);

COMMENT ON SCHEMA unisender IS 'UniSender lists, read-only stage (ADR-041): refusals, membership of the target lists, outcomes of the last pass';

DO $runtime$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT USAGE ON SCHEMA unisender TO rc_runtime;
        GRANT SELECT ON unisender.profiles, unisender.profile_lists, unisender.dictionaries TO rc_runtime;
        GRANT SELECT, UPDATE ON unisender.accounts TO rc_runtime;
        GRANT SELECT, INSERT ON unisender.hmac_versions, unisender.events TO rc_runtime;
        GRANT SELECT, INSERT, UPDATE ON unisender.runs, unisender.refusals, unisender.memberships, unisender.decisions TO rc_runtime;
        GRANT SELECT, INSERT, DELETE ON unisender.outcomes TO rc_runtime;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA unisender TO rc_runtime;
    END IF;
END
$runtime$;

COMMIT;
