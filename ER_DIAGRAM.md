# ER diagram

Covers migrations 001–023 (checked 2026-11-28). The first diagram is the
catalog and matching core (001–011). The next two show the control plane,
review and evidence tables (012–019) and Content Studio (020). Migrations
021–023 add data and indexes only. `migrations/` is the source of truth.

## Catalog and matching core (001–011)

```mermaid
erDiagram
    SUPPLIERS ||--o{ CRAWL_RUNS : runs
    SUPPLIERS ||--o{ SOURCE_PRODUCTS : publishes
    CATALOG_PRODUCTS o|--o{ SOURCE_PRODUCTS : normalizes
    BRANDS o|--o{ CATALOG_PRODUCTS : brands
    MANUFACTURERS o|--o{ CATALOG_PRODUCTS : manufactures
    SOURCE_PRODUCTS ||--o{ SOURCE_PRODUCT_URLS : aliases
    SOURCE_PRODUCTS ||--|{ OFFERS : sells
    SOURCE_PRODUCTS ||--o{ PRODUCT_PROPERTIES : has
    OFFERS o|--o{ PRODUCT_PROPERTIES : scopes
    SOURCE_PRODUCTS ||--o{ PRODUCT_MEDIA : has
    OFFERS o|--o{ PRODUCT_MEDIA : scopes
    SUPPLIERS ||--o{ SUPPLIER_CATEGORIES : defines
    SUPPLIER_CATEGORIES o|--o{ SUPPLIER_CATEGORIES : parent
    SOURCE_PRODUCTS ||--o{ SOURCE_PRODUCT_CATEGORIES : belongs
    SUPPLIER_CATEGORIES ||--o{ SOURCE_PRODUCT_CATEGORIES : includes
    SOURCE_PRODUCTS ||--o{ PRODUCT_CATEGORY_PATHS : publishes
    PRODUCT_CATEGORY_PATHS ||--|{ PRODUCT_CATEGORY_PATH_NODES : orders
    SOURCE_PRODUCTS ||--o{ SOURCE_PRODUCT_OPTIONS : exposes
    SOURCE_PRODUCT_OPTIONS ||--o{ SOURCE_PRODUCT_OPTION_VALUES : contains
    SOURCE_PRODUCT_OPTION_VALUES o|--o{ SOURCE_PRODUCT_RELATIONS : explains
    SOURCE_PRODUCTS ||--o{ SOURCE_PRODUCT_RELATIONS : from
    SOURCE_PRODUCTS ||--o{ SOURCE_PRODUCT_RELATIONS : to
    CRAWL_RUNS ||--o{ CRAWL_RUN_ITEMS : records
    CRAWL_RUNS ||--o{ CRAWL_ERRORS : reports
    CRAWL_RUNS ||--o{ ENTITY_CHANGE_HISTORY : caused
    SUPPLIERS ||--o{ FEED_RUNS : exports
    STERBRUST_SNAPSHOT_RUNS ||--o{ STERBRUST_PRODUCTS : observes
    CATALOG_PRODUCTS ||--o| STERBRUST_PRODUCTS : represents
    STERBRUST_PRODUCTS ||--o{ STERBRUST_PRODUCT_SUPPLIER_IDENTIFIERS : carries
    CATALOG_PRODUCTS o|--o{ STERBRUST_PRODUCT_SUPPLIER_IDENTIFIERS : normalizes
    SUPPLIERS o|--o{ STERBRUST_PRODUCT_SUPPLIER_IDENTIFIERS : namespaces
    CATALOG_PRODUCTS ||--o{ CATALOG_PRODUCT_IDENTIFIERS : identified_by
    BRANDS ||--o{ BRAND_ALIASES : aliases
    SOURCE_PRODUCTS ||--o{ PRODUCT_MATCHES : evaluated
    CATALOG_PRODUCTS o|--o{ PRODUCT_MATCHES : candidate
    PRODUCT_MATCHES o|--o{ PRODUCT_MATCHES : previous_decision
    CATALOG_PRODUCTS ||--o| CATALOG_OFFER_SELECTION : future_selection
```

The `catalog_products` association on supplier cards remains optional until anti-duplicate matching succeeds. Each complete Sterbrust registry card is bootstrapped one-to-one; existing lookalikes are review candidates and are not merged. Partner-ST has one default offer per source product; different supplier prices and availability remain separate offers, not variants.

Supplier-specific articles are one-to-many from a Sterbrust product. Duplicate `(supplier_code, normalized article)` observations can point to multiple Sterbrust products and remain explicit review cases rather than being blocked by a global uniqueness constraint.

Migration 009 makes the optional supplier and canonical links composite integrity contracts: populated supplier IDs must agree with `supplier_code`, and populated canonical IDs must agree with the owning Sterbrust product. Matching warnings/data-quality flags remain attributes of `PRODUCT_MATCHES`.

Supplier-owned relationships shown above are implemented with composite `(entity_id, supplier_id)` foreign keys where a mismatched supplier could otherwise produce a valid-looking edge. The diagram omits repeated `supplier_id` columns for readability; the migrations are the constraint-level source of truth.

Migration 010 keeps `SOURCE_PRODUCTS.catalog_product_id` as the current accepted mapping and makes `PRODUCT_MATCHES` a current-plus-history event stream. A partial unique index permits one current decision per source product; repeated unchanged validation updates `last_validated_at` instead of adding duplicate history rows.

## Control plane, review and evidence (012–019)

Tables from the core diagram appear here by name only.

```mermaid
erDiagram
    SUPPLIERS ||--o{ CRAWL_JOBS : queues
    CRAWL_RUNS o|--o{ CRAWL_JOBS : executes
    CRAWL_JOBS o|--o{ CRAWL_JOBS : deduplicated_into
    APP_USERS o|--o{ CRAWL_JOBS : requested_by
    SUPPLIERS ||--o| SUPPLIER_SCHEDULES : scheduled_by
    SOURCE_PRODUCTS ||--o| PRODUCT_IDENTITY_DECISIONS : classified_as
    SOURCE_PRODUCTS ||--o| REVIEW_CASES : reviewed_in
    STERBRUST_PRODUCTS o|--o{ REVIEW_CASES : proposed
    APP_USERS o|--o{ REVIEW_CASES : assigned
    REVIEW_CASES ||--o{ REVIEW_DECISIONS : decided_by
    REVIEW_DECISIONS o|--o{ REVIEW_DECISIONS : previous
    APP_USERS ||--o{ REVIEW_DECISIONS : made
    STERBRUST_PRODUCTS o|--o{ REVIEW_DECISIONS : targets
    REVIEW_CASES ||--o{ CANDIDATE_REJECTIONS : records
    STERBRUST_PRODUCTS ||--o{ CANDIDATE_REJECTIONS : rejected
    APP_USERS o|--o{ AUDIT_EVENTS : acts
    APP_ACCESS_PROFILES o|--o{ APP_USERS : grants
    SUPPLIERS ||--o{ DATA_QUALITY_SNAPSHOTS : measured
    SUPPLIERS ||--o{ DIAGNOSTIC_EVIDENCE_SNAPSHOTS : diagnosed
    SOURCE_PRODUCTS ||--o| MISSING_OBSERVATIONS : missing_state
    SOURCE_PRODUCTS ||--o{ FIELD_OBSERVATIONS : observed
    SOURCE_PRODUCTS ||--o{ REPARSE_PREVIEWS : previewed
    SUPPLIERS o|--o{ BUSINESS_RULES : scopes
    CANONICAL_PROPERTIES ||--o{ SUPPLIER_PROPERTY_MAPPINGS : mapped_from
    SUPPLIERS ||--o{ SUPPLIER_PROPERTY_MAPPINGS : owns
    CANONICAL_PROPERTIES ||--o{ STERBRUST_PROPERTY_MAPPINGS : mapped_to
    CATEGORY_FILTER_PROFILES ||--o{ CATEGORY_FILTER_PROFILE_PROPERTIES : lists
    CANONICAL_PROPERTIES ||--o{ CATEGORY_FILTER_PROFILE_PROPERTIES : used_in
    SOURCE_PRODUCTS ||--o{ SUPPLIER_HTTP_CAPTURES : captured
    SUPPLIER_HTTP_CAPTURES ||--o{ OFFER_COMMERCIAL_OBSERVATIONS : yields
    OFFERS ||--o{ OFFER_COMMERCIAL_OBSERVATIONS : priced
```

Not shown: `created_by`/`updated_by` links to `APP_USERS` on the 014 tables,
optional `crawl_run_id` links on snapshots and observations, and the
standalone tables `login_failures` and `component_heartbeats` (017).

`crawl_jobs` holds both scheduled and manual collection jobs; a partial unique
index allows one `queued`/`running` job per supplier. `review_cases` has at most
one row per source product. The commercial evidence tables (015) use RESTRICT
foreign keys and composite `(id, supplier_id)` / `(id, source_product_id)`
references, so a capture or observation cannot belong to another supplier or
product, and deleting a product with evidence fails.

## Content Studio (020)

```mermaid
erDiagram
    PROJECTS ||--o{ REVISIONS : versions
    PROJECTS ||--o{ MEDIA : holds
    PROJECTS ||--o{ COMPOSITION_RUNS : composes
    PROJECTS ||--o{ VK_INTENTS : publishes
    VK_INTENTS ||--o{ VK_STEPS : steps
    PROJECTS ||--o{ PROJECT_ACCESS : shares
    APP_USERS ||--o{ PROJECT_ACCESS : member
    APP_USERS ||--o{ CS_AUDIT_EVENTS : acts
```

All tables are in schema `content_studio`; `APP_USERS` is `public.app_users`
(one login for the panel and the studio). `CS_AUDIT_EVENTS` is
`content_studio.audit_events`. Settings tables (`ai_settings`, `ai_gateway`,
`vk_settings`), `schema_version` and `migration_receipts` have no foreign keys.
A partial unique index allows one `dispatch_claim` step per VK intent.

The `competitor` schema has no foreign keys to `public`; see
POSTGRESQL_SCHEMA.md, "Schemas".
