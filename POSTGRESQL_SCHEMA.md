# PostgreSQL schema guide

Covers migrations 001–023 (checked 2026-11-28). `migrations/` is the source of truth.

## Source of truth

Apply files in `migrations/` by numeric order. `schema.sql` is a concatenated convenience view and must not be edited independently.

1. `001_suppliers_and_crawls.sql` — suppliers and crawl-run gates.
2. `002_products_and_offers.sql` — normalized catalog shell, supplier cards, URL aliases and offers.
3. `003_catalog_details.sql` — category membership/paths, raw properties, media, options and product relations.
4. `004_history_errors_and_feeds.sql` — crawl items/errors, change history and future feed runs.
5. `005_indexes.sql` — selective unique and lookup indexes.
6. `006_sterbrust_registry_and_matching.sql` — read-only Sterbrust registry and auditable matching records.
7. `007_sterbrust_registry_indexes.sql` — Sterbrust/matching lookup indexes.
8. `008_sterbrust_supplier_identifiers.sql` — one-to-many supplier-specific Sterbrust identifiers.
9. `009_matching_data_quality.sql` — match warnings and composite optional-link integrity.
10. `010_persistent_match_quality.sql` — current/history matching state and durable fingerprints.
11. `011_sterbrust_optional_product_url.sql` — optional Sterbrust product URL handling.
12. `012_web_control_plane_scheduler.sql` — crawl job queue (`crawl_jobs`, one active job per supplier, leases), `supplier_schedules`, `product_identity_decisions`.
13. `013_operator_admin_review.sql` — `app_users`, `review_cases`, `review_decisions`, `candidate_rejections`, append-only `audit_events`; `crawl_jobs.requested_by_user_id`.
14. `014_stage6e_operator_data_tools.sql` — data-quality and diagnostic snapshots, missing/field observations, business rules, canonical property registry and supplier/Sterbrust property mappings, category filter profiles, field update policies, reparse previews; `offers.price_type/price_raw/price_source`.
15. `015_commercial_capture_observations.sql` — append-only `supplier_http_captures` and `offer_commercial_observations` (RESTRICT foreign keys, immutable history).
16. `016_review_decisions_source_product_index.sql` — index on `review_decisions.source_product_id`.
17. `017_session_revocation_login_throttle_heartbeats.sql` — `app_users.session_version`, shared `login_failures` throttle (hashed keys only), `component_heartbeats`.
18. `018_login_throttle_non_destructive_reset.sql` — `login_failures.cleared_at`; the runtime clears failures without DELETE.
19. `019_application_accounts.sql` — `app_access_profiles` (five built-in profiles plus custom permissions), `app_users.access_profile`, `must_change_password`.
20. `020_content_studio.sql` — schema `content_studio` (projects, revisions, media, composition runs, AI/VK settings and intents, project access, audit, migration receipts). Grants to `rc_runtime` apply only where that role exists.
21. `021_ivstankomaster_supplier.sql` — registers the `ivstankomaster` supplier, disabled.
22. `022_audit_events_recent_index.sql` — index for newest-first audit listings. Released as `018_audit_events_recent_index.sql`; the runner renames the recorded entry.
23. `023_content_manager_profile_permissions.sql` — Content Studio permissions for the untouched `CONTENT_MANAGER` seed.

Migrations 024–033 are described in their own files. `034_existing_link_checks.sql` — append-only `existing_link_checks`: results of re-checking saved links. `035_publisher_regional_prices.sql` — `price_rules.regional_groups` and `price_plan_rows.regional`: MSK and SPB follow BASE. `036_matching_pilot.sql` — `matching_pilots` (append-only pilot setting of a supplier) and `matching_pilot_held` (exact matches the pilot did not write). `037_publisher_first_price.sql` — `price_rules.create_first_price`: a card without prices may get its first BASE. `038_source_redirect_settings.sql` — append-only `source_redirect_settings`: the global redirect rule of supplier collection (ADR-040); the newest row is in force. `039_delta_tehno_supplier.sql` — a disabled row of the source `delta_tehno`. `040_unisender.sql` — schema `unisender`: profiles, connection, passes, refusals, membership journal, decisions, last outcomes, events (ADR-041).

## Reading price, availability and the site product

The product list, the card, CSV/XLSX/XML exports, quality counts and filters read these values only through `universal_supplier/control_plane/product_projection.py`. Do not select them from `offers` directly: passive suppliers keep the current offer with `active=false`. `product_identity_decisions.best_sterbrust_id` is a candidate; the confirmed product is `confirmed_sterbrust_id` of the projection.

## Schemas

- `public` — everything above except migration 020, plus `schema_migrations` (written by the runner).
- `content_studio` — migration 020.
- `competitor` — competitor monitoring tables (`competitor_*`). Migrations do not create them. They were moved from the former dedicated competitor database during consolidation; the mapping is in `docs/unified-rc/UNIFIED_DB_MAPPING.csv`. `competitor_intel/schema.sql` and `operator_capture_schema.sql` create them only in that dedicated legacy database and refuse any other.

The runtime roles are separate: `rc_runtime` works in `public` and `content_studio`; `competitor_runtime` sees only `competitor` (`search_path = competitor, pg_catalog`). Neither may run DDL. Grants: `docs/unified-rc/RELEASE_20261116.md`, Linux deployment step 2.

## Type choices

- Surrogate keys: `bigint GENERATED ALWAYS AS IDENTITY` for scale and simple foreign keys.
- Time: `timestamptz` everywhere operational order matters.
- Money/quantity: `numeric(18,4)`, never float; NULL means unknown/not published.
- Currency: nullable `varchar(3)` checked as uppercase letters.
- URLs/raw text: `text`; HTTP(S) checks catch obvious adapter mistakes.
- Supplier-specific payloads: JSONB constrained to object/array shape.
- Statuses: text plus CHECK constraints, easier to evolve than PostgreSQL enums.

## Critical constraints

- Stable card identity: partial unique `(supplier_id, external_id)`.
- Stable offer identity: partial unique `(supplier_id, external_offer_id)`.
- Offer ownership: composite FK requires the offer and product relationship to match.
- One default offer per source product; unlimited independently identified variant offers.
- Missing price allowed; negative prices/quantities rejected.
- Product can belong to many categories and keep multiple historical/published paths.
- Properties/media can be product-scoped or offer-scoped; partial unique indexes handle NULL correctly.
- Change history targets exactly one product or one offer and rejects no-op entries.
- Supplier-owned parent rows expose `UNIQUE (id, supplier_id)` and supplier-owned edges use composite foreign keys.
- Category parents, product/category membership and breadcrumb nodes cannot cross supplier boundaries.
- Product relations, crawl items/errors and change history cannot reference products/offers from another supplier.
- Feed scope is coherent: `supplier` requires a supplier, while `combined` forbids one.

## Referential-integrity integration test

`tests/postgres_integrity_tests.sql` proves nine invalid cross-supplier/scope cases are rejected and then inserts valid same-supplier controls. `scripts/test_postgres_integrity.sh` applies migrations `001`–`005` in order and runs the test against a fresh disposable PostgreSQL database. It refuses superusers, non-test database names and non-empty schemas, and it never creates or destroys the PostgreSQL service or database. See `docs/POSTGRES_INTEGRITY_TESTS.md`.

## Timestamp ownership

The ingest application explicitly updates `updated_at` and business timestamps in the same transaction as data changes. The schema deliberately avoids a generic trigger that would mark rows changed on operational no-op updates.

## Migration runner

`scripts/docker_postgres_migrate.py` applies pending files in numeric order, each in one transaction together with its `schema_migrations` row. Before that it verifies checksums:

- 001–015 against `stage6e_migration_baseline_sha256.json`, and 016–017 against `POST_BASELINE_IMMUTABLE` in the runner. A changed file stops the run.
- `RENAMED_MIGRATIONS` rewrites a recorded old name (018 audit index → 022) only when the bytes are identical.
- `ACCEPTED_PREVIOUS_SHA256` accepts the earlier released bytes of 020 (the grants became conditional).
- A migration recorded in the database but missing from the checkout stops the run.

Run it as the database owner. In `compose.release.yml` neither `web` nor the workers migrate on start. The historical `docker-compose.yml` still runs the migrator before `web` and the orchestrator.

## Deployment note

PostgreSQL 17.11 in both deployments (see ARCHITECTURE.md, "Deployments"):

- Server, contract mode: a host service on `127.0.0.1:55461`, database `rc_verify_vi_20261019`, outside Compose.
- The former local Windows cluster used the same port and database name; it was retired on 2026-11-30.

The Stage 3D Compose setup (`docker-compose.yml`, volume `universal_supplier_pgdata`) is historical; `docs/POSTGRES_DOCKER_DEPLOYMENT.md` and `docs/POSTGRES_BACKUP.md` describe it.

## Stage 3A registry and matching additions

Migrations `006` and `007` add the Sterbrust snapshot registry, canonical identifiers, approved brand aliases, auditable product matches, and indexes. `catalog_offer_selection` is only a schema placeholder; no selection or pricing policy is implemented.

Automatic matches require non-empty structured evidence and one of the two accepting statuses. Supplier-scoped identifiers require `supplier_id`; they cannot accidentally become global identifiers. `scripts/bootstrap_sterbrust_catalog.sql` creates exactly one initial canonical product for each complete Sterbrust registry row and aborts if any row remains unlinked.

The application still uses `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, and `DB_SSLMODE`, so host Python workflows remain supported. Inside Compose, `DB_HOST=postgres`; from Windows, use loopback and the configured host port.

## Stage 3A.2 evidence quality and integrity

Migration `009` adds JSONB `warnings` and `data_quality_flags` to `product_matches`. It also enforces that a populated supplier identifier link agrees with `suppliers.code`, and that a populated canonical identifier link agrees with `sterbrust_products.catalog_product_id`. Migrations `001`–`008` remain byte-for-byte unchanged from the approved Stage 3A.1 package.
