# Architecture decisions

## ADR-001 — Universal tables, adapter-specific ingestion

Accepted. New suppliers use adapters and configuration, not copied product tables. JSONB retains source-specific facts without changing the canonical contract.

## ADR-002 — Separate source card, canonical product and offer

Accepted. A supplier card may map to an optional cross-supplier canonical product and one or many offers. Partner-ST uses one card → one default offer. This preserves simplicity while supporting future true variants.

## ADR-003 — Conditional external-ID uniqueness

Accepted. `(supplier_id, external_id)` is unique only when `external_id_is_stable=true`. Partner-ST passed full validation and enables it. Adapters without proven stable IDs may keep the field NULL/unstable until audited.

## ADR-004 — Options are raw controls plus explicit relations

Accepted. Option text never creates products. Partner-ST targets resolve to independent cards, so cross-card values become navigation relations; selected self-values remain informational. True variants require proven offer identity.

## ADR-005 — Raw plus normalized values

Accepted. Raw availability, characteristics and option metadata are retained next to normalized columns. Normalization is nullable and reversible.

## ADR-006 — Field-group hashes and sparse history

Accepted. Separate hashes permit cheap fast updates. History records only real changes, not unchanged daily snapshots.

## ADR-007 — Safe deactivation is crawl-gated

Accepted. Misses increase only in healthy full crawls. Individual 404 and global discovery collapse are different events. Out-of-stock is never inactive.

## ADR-008 — No premature XML or proxy implementation

Accepted. `feed_runs` and transport configuration reserve interfaces, but this stage defines no Sterbrust XML, scheduler, server deployment, proxy pool or CAPTCHA behavior.

## ADR-009 — PostgreSQL topology used by Stage 3B

Superseded by ADR-019 in Stage 3D. Earlier Stage 3B evidence correctly records the host PostgreSQL topology used at that time and is retained as historical evidence only.

## ADR-010 — Supplier isolation is a database invariant

Accepted. Supplier-owned entities expose `(id, supplier_id)` candidate keys and all ambiguity-prone edges reference those pairs. Category parents/memberships/paths, product relations, crawl evidence and change history cannot cross supplier boundaries. This duplicates `supplier_id` on dependent rows intentionally: it turns a security and correctness assumption into an immediately enforceable PostgreSQL constraint and enables supplier-leading indexes.

## ADR-011 — Existing Sterbrust cards bootstrap one-to-one

Accepted. Every complete Sterbrust registry card initially owns a separate `catalog_products` row. Similarity can create an `EXISTING_DUPLICATE_CANDIDATE` review record/report but never an automatic merge.

## ADR-012 — Negative identity evidence has veto power

Accepted. Conflicting brand, model, manufacturer article, or identity-defining characteristic blocks automatic matching. Fuzzy name similarity retrieves candidates only and cannot override a conflict.

## ADR-013 — Public sitemap is a blocked fallback, not a full registry

Accepted. A sitemap run can prove discoverable URLs while maintaining zero writes, but it cannot prove inactive coverage or exact Bitrix property codes. Canonical bootstrap therefore requires a read-only API/export snapshot with stable Sterbrust IDs and raw fields.

## ADR-014 — Stage 3B application boundary

Accepted. Generic HTTP transport, domain models, change detection, crawl state and repositories are supplier-independent. Partner-ST sitemap/HTML selectors live only in its adapter. Supplier SKU is a namespaced identifier and one Partner-ST card produces exactly one default offer; option navigation never produces variants.

## ADR-015 — Historical Stage 3B integration gate

Historical. Stage 3B required an external PostgreSQL integration run. Stage 3D replaces that runtime topology; the historical reports are not rewritten.

## ADR-016 — Stage 3B repairs use the existing schema

Accepted. No migration 011 is required. Crawl audit, URL history, missing/deactivation state and entity history already have dedicated tables. The only absent comparison slot, the options/navigation hash, is stored as internal `_stage3b` metadata in existing `source_products.raw_data`; options remain normalized in their existing tables.

## ADR-017 — Integration evidence is durable but secret-free

Accepted. Only the integration runner reads DB credentials. A successful run records timestamp, server version, non-superuser gate, migrations, integrity assertions and row counts without connection secrets. Static package QA trusts only a complete PASS evidence contract and cannot downgrade it merely because a reviewer has no DB environment.

## ADR-018 — Psycopg reads cannot own write durability

Accepted. Repository connections use `autocommit=True`; explicit repository transaction blocks own atomic writes. A PASS decision requires closing the original connection and independently verifying all durable state through a newly opened connection. SQL files executed through Psycopg must contain only PostgreSQL SQL, never psql client commands.

## ADR-019 — Docker PostgreSQL is the canonical runtime

Accepted and mandatory from Stage 3D. PostgreSQL uses the pinned `postgres:17.11` image, the named `universal_supplier_pgdata` volume and a healthcheck. The bootstrap role is separate from the `NOSUPERUSER NOCREATEDB NOCREATEROLE` application role. The default host port is bound only to `127.0.0.1`; containers use the internal Docker network and `DB_HOST=postgres`. Local/internal traffic uses `DB_SSLMODE=disable` because the stock local container has no TLS certificate. A future remote production topology must configure and verify TLS explicitly.

## ADR-020 — Persistence and backup are distinct controls

Accepted. `docker compose down` and container recreation must retain the named volume. No normal helper removes volumes. Host-visible custom-format `pg_dump` files are stored under `backups/`, excluded from source packages, and must be proven by restoring into a temporary database without touching the primary database.

## ADR-021 — All11 model discovery stays inside the existing matcher

Accepted 2026-11-16 (moved from ARCHITECTURE.md). RegistryContext adds `by_title_model` to the existing CSV/SQL loaders. Strong article/model retrieval is unioned; missing model comparison can use a visible OWN_MODEL title projection without changing database/raw fields. The same F01/F03 `match_product` stays the positive authority. The native automatic planner adds only a negative generic-model guard and keeps hard CONFLICT/manual ID protection. No second matching engine or schema, no supplier namespace merge, no new ingestion. Scope and offline proof: docs/unified-rc/ALL11_MATCHING_COVERAGE.md.

## ADR-022 — Native canary reuses the existing queue and receipts

Accepted 2026-11-16 (moved from ARCHITECTURE.md). The native canary is a purpose-specific policy inside the existing `commercial_refresh` and `automation_execution`, on the same queue, Orchestrator, SourceBackend and receipts; there is no second engine. Native source updates transactionally preserve the signed source PK and catalog link; matching stays dry-run. Details: docs/unified-rc/CANARY_EXECUTION.md.

## ADR-023 — Release topology and deployment contract

Accepted 2026-11-16 (moved from ARCHITECTURE.md). Migration 019 extends the existing `app_users` with access profiles and mandatory password change; application roles do not create SQL roles. Release Compose contains the app and explicit workers only; PostgreSQL 17.11 remains a separate host service on 55461. A confirmed hash-pinned deployment contract replaces only the machine-specific system ID and PGDATA; host, port, database and version remain fixed. Details: docs/unified-rc/RELEASE_20261116.md.

The 2026-11-16 text also described Content Studio as a separate SQLite/DPAPI application without shared auth. That part is superseded: Content Studio is now mounted natively in the panel with the panel session and the `content_studio` PostgreSQL schema (migration 020); see ARCHITECTURE.md.

## ADR-024 — Application packages do not import scripts

Accepted 2026-11-28. Logic that the panel or runtime needs lives in the packages; `scripts/` holds thin CLI wrappers and operator tools. One-off stage/supplier scripts and core modules that no runtime path imported were removed rather than archived; git history keeps them (PROJECT_INDEX.md says how to restore one). Enforced by tests/test_package_import_boundary.py.

## ADR-025 — Panel routes are registered in fixed groups

Accepted 2026-11-28. `web.create_app` keeps auth, middleware, error handlers, login/logout, the dashboard, rc-final and health, and registers `control_plane/routes/<group>.register(app, ctx)` in a fixed order. The order is part of the contract because FastAPI matches the first registered path. Tests that patch a dependency of a route patch it in the route module that calls it.

## ADR-026 — Pinned identities and counts have one source

Accepted 2026-11-28. Database identities (main target, unified RC, Stage 4 QA, historical system identifier/PGDATA) and baseline counts (1282 mappings, 11 LIVE11 sources) are defined only in `universal_supplier/pinned.py`, with the types that persisted documents compare. Field names in persisted documents (`mappings1282`, `original1282_exact`) are a wire format and do not change. Enforced by tests/test_pinned_constants.py.

## ADR-027 — USS family pages: one URL, several products

Accepted 2026-12-03. A static USS-Stanko page can sell several own articles: a model matrix, voltage versions, a listing of tools or accessory tiles. The single-card gate rejects such a page. `adapters/uss_family.py` then returns one product per own article, with identity `uss:<page path>#art<article>`. Ownership is fail-closed: only tables before "Рекомендуемые дополнительные принадлежности", no row that links to another page, no overview page (`index.htm`, `catalog.htm`). The checkpoint stays URL-keyed: one receipt with `external_id` = page ID and `family_external_ids`. `SourceBackend.persist_family` writes all members in one transaction, and the probe answers COMMITTED only for the whole family. `prepare_update` lets only members of the same page share a URL; a former single card at that URL still conflicts. Signed batch, release canary and commercial-only flows never write families. A page with no article, price or purchase control is `page_role:USS_NO_OFFER_PAGE`. Proven non-card pages (`page_role`) no longer make a manual run partial or count as errors. Enforced by tests/test_uss_family.py, tests/test_source_runtime.py (uss_family), tests/test_uss_family_db.py (CI postgres job).
