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

Addendum 2026-12-17 (publisher, ADR-028): one more group, `routes/publisher_mount.py`, is registered last. It is a hook of at most 20 lines: it imports `publisher.web.mount` and calls it, and it logs and goes on if the publisher cannot start, so the panel stays up. All pages, rules and handlers of the publisher and of the supply channels live in `publisher/` and `supply_channels/`, outside the engine fingerprint. The hook must not change after its release: every edit of a file under `universal_supplier/` changes `engine_fingerprint()` and cancels signed approvals and deferred jobs. `web.py` imports and registers the hook (two changed lines, listed in ADR-029). `/publisher/*` is unknown to `access_policy.request_permission`, so it falls to `accounts.admin` (ADMIN only). Teaching `access_policy` the publisher permissions is the engine change of release E1 (ADR-028 addendum).

## ADR-026 — Pinned identities and counts have one source

Accepted 2026-11-28. Database identities (main target, unified RC, Stage 4 QA, historical system identifier/PGDATA) and baseline counts (1282 mappings, 11 LIVE11 sources) are defined only in `universal_supplier/pinned.py`, with the types that persisted documents compare. Field names in persisted documents (`mappings1282`, `original1282_exact`) are a wire format and do not change. Enforced by tests/test_pinned_constants.py.

## ADR-027 — USS family pages: one URL, several products

Accepted 2026-12-03. A static USS-Stanko page can sell several own articles: a model matrix, voltage versions, a listing of tools or accessory tiles. The single-card gate rejects such a page. `adapters/uss_family.py` then returns one product per own article, with identity `uss:<page path>#art<article>`. Ownership is fail-closed: only tables before "Рекомендуемые дополнительные принадлежности", no row that links to another page, no overview page (`index.htm`, `catalog.htm`). The checkpoint stays URL-keyed: one receipt with `external_id` = page ID and `family_external_ids`. `SourceBackend.persist_family` writes all members in one transaction, and the probe answers COMMITTED only for the whole family. `prepare_update` lets only members of the same page share a URL; a former single card at that URL still conflicts. Signed batch, release canary and commercial-only flows never write families. A page with no article, price or purchase control is `page_role:USS_NO_OFFER_PAGE`. Proven non-card pages (`page_role`) no longer make a manual run partial or count as errors. Enforced by tests/test_uss_family.py, tests/test_source_runtime.py (uss_family), tests/test_uss_family_db.py (CI postgres job).

## ADR-028 — The publisher replaces the Stage 7 import contract

Accepted 2026-12-17 (TZ_PUBLISHER_MCP.md v1.2, stage E0). Writing catalog data to sterbrust.com is done by a new package, `publisher/`, with its own schema `publisher` (migration 028). It replaces the Stage 7 contract (`universal_supplier/sterbrust_import_contract.py`, `config/sterbrust_import_safety.json`). The old files stay as history and are not edited: an edit would change the engine fingerprint.

The rule is: the agent proposes, the operator approves, the executor writes. A plan (`draft` → `in_review` → `approved` → `applying` → `applied` / `partially_failed` → `verified` / `reverted`) holds items "was / will be" with evidence. Only the executor writes, only approved items, and only through a `SiteTarget` (the interface in `publisher/targets/base.py`; `TargetRef.kind` is `product` or `offer`, the trade offer of infoblock 80). The MCP server has no tool that writes to a site, approves, applies, reverts, uploads a file or manages a rule; `mcp_clients.scopes` is checked by the database to hold only `read`, `draft`, `review_note`.

Decisions of this release:

1. **Switches.** `PUBLISHER_ENABLED`, `PUBLISHER_WRITE_ENABLE`, `PUBLISHER_TARGETS_ENABLED`, `PUBLISHER_STANDING_RULES_ENABLED`, `PUBLISHER_DWH_ENABLED`, `SUPPLY_CHANNELS_ENABLED`. All are off by default; only the exact text `YES` turns one on. `STERBRUST_WRITE_ENABLE` is not read by the publisher, so the old contract and the publisher cannot be switched on by one variable.
2. **E0 writes nothing.** There is no target implementation and no executor. The release holds the schema, the domain rules (field owners and match levels of ТЗ 8.1, thresholds of 12.3, flags of 8.2, price rule of 8.3, standing-rule check of 11.1), the `SiteTarget` interface, the MCP tool manifest, the switches and the panel pages.
3. **Field owners live in `publisher.field_policies`** (seeded by migration 028 from ТЗ 8.1). `code` and `seo` are site-owned and a CHECK keeps them so. `field_update_policies` (migration 014) stays for supplier data collection.
4. **Match levels.** `auto_strict` = `product_matches.status` in (`EXACT_MATCH`, `HIGH_CONFIDENCE_MATCH`) with equal brand and article, or equal supplier ID or EAN for a file source, or an operator decision. `REVIEW`, `CONFLICT`, `NEW_CANDIDATE` never publish. Checked against migration 006 on 2026-12-17: the five statuses are exactly those; a test keeps them equal.
5. **Journal.** `publisher.apply_log` is append-only: only `publisher_worker` has INSERT and SELECT, nobody has UPDATE or DELETE, a trigger refuses UPDATE, DELETE and TRUNCATE even for the owner. The panel and MCP read it through `publisher.apply_log_v`.
6. **Roles.** `publisher_app`, `publisher_worker`, `channels_worker` are NOLOGIN groups; the database owner creates them (RUNBOOK 6.3), the migrations grant only if they exist. `config/runtime_grants_publisher.json` is the repository copy of the grants; the server package `RUNTIME_GRANTS_REFERENCE.json` is not in the repository and gets the same lines at deploy. A test keeps the JSON equal to the migration text and a second test checks real privileges in a rolled-back transaction.
7. **Access in E0.** The pages are ADMIN only (see the ADR-025 addendum; E1 teaches `access_policy` the publisher permissions, see the addendum below). The permission names of ТЗ 11 are fixed in `publisher/permissions.py`.
8. **VAT rate** in the price rule was 20 % (a constant) in E0. The owner decided on 2026-12-17 that it is a setting (see the addendum, point 7).
9. **Not decided here (owner, ТЗ 15):** price rule type (15.2), availability and `STOCK` badge (15.3), foreign writers (15.4), labels (15.5), old price (15.6), AI rewriting (15.7), supplier photos (15.8), KDA photo upload (15.9), DWH mart (15.10). Each keeps the safe default of the ТЗ: no `STOCK` badge, no old price, no write.

Not in release E0: executor, `sterbrust_bitrix` and `kda_file` targets, MCP server (E1), REST user `sku-publisher`, memory snapshot `docker stats` under load (E0 asks for it; it needs the VM and is left for the deploy step), compose services `publisher-mcp` (E1) and `publisher-worker` (E2).

### ADR-028 addendum — stage E1 (MCP server, reading and comparing), 2026-12-17

Release E1 adds `publisher/mcp_server.py`, the tools of `publisher/mcp_tools.py`, the reader modules `publisher/sources/`, the pure rules `publisher/domain/{compare,readiness,coverage}.py`, migration 031 and the panel page `/publisher/clients`. It still writes nothing to a site and nothing to the SKU catalogue.

1. **MCP transport.** JSON-RPC 2.0 over HTTP, `POST /mcp`, one message per request, Bearer token. It is written in about 200 lines on FastAPI that the panel already uses. The official `mcp` package is not added: a new dependency would need its own lock and review, and the part of the protocol Claude Code uses (`initialize`, `ping`, `tools/list`, `tools/call`) is small. Protocol versions `2025-06-18`, `2025-03-26`, `2024-11-05` are accepted (проверить against the client version used at deploy). No streaming, no batches, `GET /mcp` answers 405. `Origin` must be empty or in `PUBLISHER_MCP_ALLOWED_ORIGINS`; the body is limited to 64 KB; 60 calls a minute per client.
2. **The tool list is the manifest.** A tool is listed only if `mcp_manifest.TOOLS` names it and `mcp_tools` implements it. E1 implements 16 read tools. The draft tools and `add_review_note` are in the manifest but have no code: even a client with the `draft` scope has no way to change anything. A test calls every manifest name with every scope and counts the SQL and site methods used.
3. **Read-only by construction.** The SKU reader opens its connection with `default_transaction_read_only=on` and a 30 s statement timeout. The site client sends only `catalog.product.list`, `catalog.product.get`, `catalog.product.offer.list`, `catalog.price.list`, `catalog.productProperty.list`, `catalog.productPropertyEnum.list`, `catalog.section.list`, also inside `batch`. The MCP server holds no write path for either side.
4. **Clients.** The ТЗ binds a client to a service user with the role `PUBLISHER_AGENT`. A new role would change the `app_users` CHECK of the engine (a migration of an engine table, and engine code that lists roles). E1 uses role `VIEWER` with `is_active=false` and a password hash no password can match: the user cannot sign in to the panel, and the client still has its own scopes in `publisher.mcp_clients`. The token is 32 random bytes; the database keeps the SHA-256.
5. **Engine change, one more file.** `universal_supplier/control_plane/access_policy.py` learns the eight permission names of `publisher/permissions.py` and the path rules of `/publisher` (`publisher.read`, `channels.manage`, `channels.upload`, `publisher.mcp.manage`; an unknown write path still falls to `accounts.admin`). The prefixes `publisher.` and `channels.` are «explicit only» like `prices.`: a user without a permission list gets none of them. The engine fingerprint changes with this file. Because E0 is not deployed yet, the deploy bundle changes the fingerprint once: `45c021f5…` → `01556fdc1c3671a28eaf2e23ac87f2232c8f2422753ec72806119195995ac123` (recompute on the deployed revision). Had E0 been deployed first, this would be a second reset of approvals. The ADR-025 hook is unchanged.
6. **Migration 031.** Adds `vat_rate` (default 0.20, 0 ≤ rate < 1) and `dealer_markup` to `publisher.price_rules`, and gives `publisher_app` read access to the SKU tables the tools read (`catalog_products`, `brands`, `catalog_product_identifiers`, `sterbrust_products`, `source_products`, `offers`, `product_media`, `product_properties`, `product_matches`, `review_cases`). Migration 028 gave that role only its own schemas and `suppliers`; without this the MCP server cannot read a card. A test proves the privileges with real roles.
7. **Owner decision on prices (2026-12-17), replaces point 8 above.** The VAT rate is a setting of the price rule, not a constant (`PriceRule.vat_rate`, column `vat_rate`). The price types are RRP and Dealer; the operator chooses the type of the rule. A supplier that has only a Dealer price for a rule that wants another type gets the operator's own markup (`dealer_markup`); when no markup is set, no price is built for that supplier (`PRICE_TYPE_MISSING`). The markup is applied before rounding together with the rule markup. E1 only has the domain rule and the columns; the page that edits the rule and the builder that uses it come with E2.
8. **Compare rules.** A price is the same within 0.5 %; a quantity must match exactly; an empty SKU value is `SITE_ONLY` and never erases the site (8.2.4). Flags: `locked` (`product_locks`), `foreign_writer` (a `foreign_writers` row whose scope matches the supplier or brand), `manual_edit` (the site no longer holds the value in `published_state`), `source_conflict` (suppliers differ and there is no priority). A product with trade offers is not compared on price and stock: they live on the offers (8.2.7); the answer says so in `not_compared`.
9. **Not verified, to check on the site copy (ТЗ 9.3):** the field names `detailText`, `detailPicture`, `iblockSectionId` in `catalog.product.list` and `catalog.product.offer.list`; whether the base price group is `catalogGroupId=1` for every product; that `filter[id][]` works in both list methods. The code treats a missing field as «не проверено», never as «пусто».
10. **Readiness.** The traffic light follows ТЗ 8.8.2. A requirement that E1 cannot check (the site section, `section_map`, comes with E5) is listed in `unchecked` and does not change the colour: a green with a non-empty `unchecked` is not «ready». The brand check uses the site snapshot (`sterbrust_products.normalized_brand`) and not infoblock 45.
11. **Network address (проверить at deploy).** ТЗ 5.2 says the service listens on `127.0.0.1:58171`; 5.3 says Claude Code reaches `172.30.47.5:58171` over NetBird. Loopback is not reachable from the network. The service reads `PUBLISHER_MCP_HOST` (default `127.0.0.1`); the owner sets the VM address that NetBird routes. No public address in E1.
12. **Limits.** `reconcile_supplier` reads the site for one page (≤ 100 cards) per call, about four requests with a 0.55 s pause; a whole supplier is many pages. The tools have no total counts beyond `reconcile_supplier.totals` and the coverage report. `get_product_signals` answers `DWH_DISABLED` until E7.

## ADR-029 — Supply channels: files and feeds feed `offers` (variant A)

Accepted 2026-12-17 (TZ_PUBLISHER_MCP.md v1.2 §6, stage E0b). Supplier data can come from an HTTP feed, a Yandex.Disk public link, a Google sheet or a manual upload. Code is in `supply_channels/`; migration 029 creates schema `supply_channels` and makes additive changes to public tables. Every channel gives the same result as a page crawl: `offers`, observations and an origin. Matching and the publisher do not know the channel.

**Origin: variant A chosen.** `offer_commercial_observations.capture_id` becomes nullable; `source_file_id` and `source_row_no` are added; a CHECK demands exactly one of `capture_id` and `source_file_id`. Variant B (a stub in `supplier_http_captures` per file row) is rejected: it would fill a table whose columns describe HTTP (`requested_url`, `http_status`, `evidence_ref`) with invented values, it would multiply rows (one stub per row per version), and the append-only capture history would carry data that is not a capture. Variant A keeps every existing row valid (`source_file_id` NULL) and keeps the composite foreign key (a NULL column skips it). Two existing constraints change: `offer_commercial_observations_public_type_ck` (`price_type = 'unknown'`) now allows the existing offer price types for a file origin only; `crawl_runs_type_ck` gets `file_ingest`.

**Where the keys live.** Supplier product ID: `source_products.external_id` (`id:<ID>`, stable). Without an ID the key is `art:<brand>:<article>`. EAN: new column `source_products.barcode` (8 to 14 digits, index per supplier). `catalog_product_identifiers` is not used: it belongs to the canonical product, not to a supplier card. **Matching does not read `barcode` yet** and the ID/EAN level of ТЗ 8.1 is not wired: that needs a change in `sterbrust_matching/` and is a separate release. What this release proves: an ingested card is read by the existing loader `identity_service._load_cards` and gives the matching `Product` with brand, article and name (test).

**Also stored.** `offers.source_file_id`, `offers.source_row_no` (the last file that touched the offer), `source_products.last_source_file_id`, `suppliers.channel_kind` (default `SITE_CRAWL`). Price type uses the existing offer enum (`RRP`, `retail`, `wholesale`, `dealer`, `promo`, `unknown`); the passport "закупка" is `dealer` (проверить с владельцем, вопрос 15.2).

**Freshness (6.6).** The observation time of a file is the file's modification time, clamped to the fetch time. Google export and manual upload give none, so the fetch time is used. A source is stale when the newest ingested version is older than 1.5 x the passport frequency. An observation row is written only when the commercial data of a card changed; `offers.last_seen_at` carries "seen again".

**Disappearance (6.6).** Only a profile marked complete counts. A card missing from a complete version gets `missed_crawls` + 1; after `missing_after_versions` (default 3, at least 2) in a row the offer becomes `out_of_stock`, quantity 0, `availability_raw = NOT_IN_COMPLETE_FILE`. `active` is never changed: deactivation is a person's act. A card that comes back is restored. A version held by a gate counts nobody as missing. A file that is older than the newest ingested one never overwrites newer values.

**Gates (12.3).** More than 5 % rejected rows, or a row count that moved more than 30 % from the previous ingested version, holds the version (`AWAITING_DECISION`); the operator can accept it. A different structure fingerprint stops the load completely (`STRUCTURE_CHANGED`). The fingerprint is a hash of the normalized headers in order and the column type (`number` when most non-empty cells are numbers, else `text`) over the first 50 000 rows. A missing header, sheet or offer path counts as a changed structure. The same bytes as the previous version create no version and are not parsed again.

**Profiles.** Versions are immutable (a trigger allows only the one-time approval stamp). A version works only after a trial parse and an operator approval. The parser reuses `price_lists.parse.parse_price` (no guessing between `1.234` and `1,234`); a price in an unknown currency rejects the row. A repeated key in one file rejects the later rows (`DUPLICATE_KEY`); a rule for several rows per card (warehouses) is an owner decision (проверить).

**Safety (6.7).** XML through `defusedxml` (dependency added: `requirements.txt`, both lock files); a plain `<!DOCTYPE ... SYSTEM "shops.dtd">` of a YML feed is removed, a DOCTYPE with an internal subset is refused. XLSX: ZIP entries, compression ratio (200), size after unpacking, macros, path traversal, `read_only` stored values (no formulas), cell text cut at 2000 characters. Limits: 100 MB, 500 000 rows (env can only lower them). Download hosts only from the passport list, HTTPS, no credentials, no IP literals, every resolved address must be public, no redirect outside the list, 30 s timeout and 3 attempts, a failed source is retried after an hour. Format is detected by content. Retention: a file is deleted after 90 days (hash and parsed rows stay); a file shared by a newer version in the window is kept. Antivirus: not implemented, there is none on the VM (проверить).

**Yandex.Disk.** Public link only. API host `cloud-api.yandex.net`. **The ТЗ names `downloader.disk.yandex.ru` as the download host; the current documentation (checked 2026-12-17, yandex.ru/dev/disk-api/doc/ru/reference/public) shows `downloader.dst.yandex.ru` in its example and does not say which hosts occur.** Both are allowed by default; any other host in the answer fails with `YANDEX_DOWNLOAD_HOST_NOT_ALLOWED` and a person adds it to the passport. Not tested against a live public link (проверить at the first real link). The metadata field `sha256` is used if present; the documentation does not list it (проверить). OAuth for closed folders is not implemented (question 15.16).

**Worker.** Not a new process. When `SUPPLY_CHANNELS_ENABLED=YES` the hook starts a daemon thread in the web process (the pattern of `price_lists.runtime`): once a minute it polls due channels and parses waiting versions, claiming them with `FOR UPDATE SKIP LOCKED`. Moving it into the job worker of SKU needs engine changes and is not done (проверить with the memory snapshot of E0). The manual upload in the panel is capped at 20 MB (the existing form parser); larger files arrive by feed or disk. The old `PostgresRepository.ingest` is not reused: it requires a supplier from `SUPPLIER_CONFIGS` or `bounded` mode, page cards, and it deactivates cards missing from a crawl.

**Engine edits (all, changing the engine fingerprint once).**
1. `universal_supplier/control_plane/routes/publisher_mount.py` (new, 18 lines): the hook.
2. `universal_supplier/control_plane/web.py`: the hook is imported and added to the tuple of route groups (two changed lines).

Nothing in `sterbrust_matching/` changed. The price-list module is imported, not edited (`price_lists.fetch.fetch_google_xlsx`, `FetchError`, `workbook` macro markers, `parse.parse_price`, `parse.article_key`). Its own tables and its CBR rates stay as they are; `supply_channels.fx_rates` is ready to be shared and is not yet written by anything in this release.

**Known risks.** (a) A supplier that has page cards and gets a file channel would double its cards: the panel refuses it, the database does not. (b) A file supplier has adapter `supply_channels`, `enabled = false`; the "start" button for such a supplier would fail with "unregistered supplier adapter". (c) Code that reads `offer_commercial_observations.capture_id` without a join and assumes it is set would meet NULL for file rows (no such row exists until a channel is switched on). (d) Dozor does not read channel states yet: the alert is a WARNING log line and the page (проверить, ТЗ 12.4). (e) One web process is assumed, as for the price-list scheduler: two processes would both poll a due channel (claiming of waiting versions is safe, polling is not). (f) A file is written row by row: about 390 rows per second measured locally, so a 500 000-row file takes about 20 minutes; batch writing is a later improvement.

## ADR-030 — Prices over REST: one field, one writer process, reading decides

Accepted for development 2026-12-22 (ТЗ E2.1). The first writing stage of the publisher changes the BASE price of an existing product or trade offer and nothing else. Code: `publisher/prices/`, `publisher/targets/sterbrust_bitrix.py` and `bitrix_writer.py` (the only code that sends a write), `publisher/web/prices.py`; migration 032. Operator and deploy guide: [docs/PUBLISHER_PRICES.md](docs/PUBLISHER_PRICES.md).

1. **Three processes, three rights.** The panel saves rules and puts jobs into `publisher.price_jobs`; it has no webhook and cannot write the journal. The worker `python -m publisher.prices.worker` (role `publisher_exec`) holds both webhooks. MCP stays read-only. `crawl_jobs` is not reused: its rows are bound to a supplier crawl and to a signed engine fingerprint.
2. **Ownership is explicit.** `price_rules.owner` is `external`, `sku_rest` or `hold`; for a supplier the passport `writer_mode` must agree and the stricter one wins. A price list without a rule here counts as an external writer. SKU never switches a foreign import off.
3. **A plan is immutable and used once.** A trigger refuses a change of item content; approval names the content hash; a unique index allows one apply job per plan. The idempotency key holds the plan and the base price record, so A → B → A is three changes.
4. **A read decides the outcome.** The journal gets INTENT before the request and RESULT after the read-back. HTTP 200 is not success. A lost answer is never sent again: the item is found by reading, or becomes `uncertain`, which stops the run and blocks the card until a check. Only a rate-limit refusal with the old price still in place is repeated, twice.
5. **No compare-and-swap in REST.** A foreign write between our read and our request cannot be excluded. The stage relies on the hand-over of ownership, detects drift and stops.
6. **Automatic mode is earned.** It needs a clean manual run, a verified rollback, the server switch and a dated permission with a daily limit. Over a limit nothing is written. Any failure, rollback or new rule version withdraws it.
7. **No hidden thresholds.** The form suggests values of the ТЗ; until the administrator saves them the price is not computed. The only fixed numbers are the ten cards of a first run and three refusals in a row.

**Engine edit (changes the engine fingerprint once).** `universal_supplier/control_plane/access_policy.py`: the permission `publisher.revert` and the path rules of `/publisher/prices`. The navigation template also changed; templates are not part of the fingerprint.

**Not verified on the live site:** `catalog.priceType.list`, `method.get`, `catalog.price.update`, the webhook rights, and whether the site recalculates other price types when BASE changes. The executor compares the other price records before and after and stops if one moved.

## ADR-031 — Regional prices follow BASE; one article of two machines gives no price

Accepted for development 2026-12-24. Extends ADR-030; migration 035.

1. **The card is the unit, not the record.** A rule may name price types 3 (MSK) and 4 (SPB) in `price_rules.regional_groups`; the default is none. One plan item then covers BASE and the regional records of a card: one approval, one limit slot, one result. All of them get the BASE price.
2. **Existing records only.** A missing regional record is not created. A double, ranged or non-ruble one blocks the card (`AMBIGUOUS_REGIONAL_PRICE`).
3. **A different regional price is a person's decision.** If MSK or SPB was not equal to BASE, the item is yellow (`REGIONAL_DIFFERS`). The largest change of the card is compared with the thresholds, so a card whose regional prices lag is never «unchanged».
4. **Regional records are written first, BASE last.** Each is read back before the next request. A site that refuses regional types therefore leaves the card untouched. A later refusal gives `PARTIAL` and stops the run; a rollback or a new plan finishes the card. The stop button works between cards, not inside one.
5. **Two machines under one article.** The KAMI price-list module compares the models of the repeated rows (`model_of` in `price_lists/parse.py`). Different models give `CONFLICT` with `DUPLICATE_DIFFERENT_MODELS`: no price for REST and no line in the KDA file. Different descriptions of one model keep the old rule, the higher price. A row without a recognizable model proves nothing and does not stop the card.

**Engine edit (changes the engine fingerprint once):** `universal_supplier/price_lists/parse.py`, `merge.py`, `output.py`.

**Needed on the site before use:** the limiter `Sterbrust\Rest\PublisherUser` lets the write webhook change BASE only. It must also allow types 3 and 4.

## ADR-032 — The site catalogue is refreshed as a whole, compared first and loaded in one transaction

Accepted for development 2026-12-24. Code: `universal_supplier/site_catalog/`, `routes/site_catalog.py`. Guide: [docs/SITE_CATALOG.md](docs/SITE_CATALOG.md). No migration: `sterbrust_snapshot_runs` (006) holds the runs.

1. **Read by ID, not by page.** The ID list comes first and is checked against the site's total; cards are then asked for by ID. A card added or deleted during a 20-minute read cannot shift the pages.
2. **Compare, then load.** The snapshot waits in a file whose SHA-256 is in the run. A person sees the difference. Hard checks refuse a snapshot that looks broken.
3. **Nothing is deleted.** A gone card becomes `active=false`, a lost supplier article too. A saved link to a gone card stays and becomes a `CONFLICT` link check: it is queued and the price publisher does not use it. Before, the planner found such links but stored nothing.
4. **`N` is an unset checkbox.** It is not stored as a property value.
5. **One web process is assumed**, as for the price-list scheduler; the database lock still allows only one refresh.

**Engine edits (change the engine fingerprint once):** `automatic_matching.py`, `link_checks.py`, `control_plane/{web,access_policy,admin_store}.py`, `price_lists/site_reader.py` (one more `*.list` method), the new package and route.

## ADR-033 — A link is automatic only when the exact execution is proven

Accepted for development 2026-12-25 (ТЗ 23.12, step 5). Rules and reasons: [docs/MATCHING_RULES.md](docs/MATCHING_RULES.md), section «Exact execution». No migration.

1. **The maker's full execution code is an identifier of its own.** CNC1 prints it (`VMC1160.F.11/15.10.20.P`). It is compared literally: normalizing would merge different executions. A code without its card never falls back to an automatic brand+model link.
2. **An article of a foreign brand says nothing.** It is neither a match nor a conflict, and it does not stop the search by name. This holds only when both brands are known.
3. **Counted parts are not a model** («3-х осевой», «21 шпиндель»). The axis count became an explicit execution mark instead: 3 axes against 4 is a conflict.
4. **One supplier, one product per site card.** A newcomer never joins a card that a saved link holds. Among newcomers only a single exact number wins. Saved links are never moved.
5. **Stated by one side only means a person decides.** Power, controller or axis count without confirmation gives REVIEW, not CONFLICT.
6. **Two site cards with one article go to a person** instead of the one that happens to hold the supplier's field.

**Engine edits (change the engine fingerprint once):** `sterbrust_matching/{matching,product_identity}.py`, `universal_supplier/{matching_input,matching_service,automatic_matching}.py`.

**Known limits.** The shared-target rule sees the current batch and all saved links, not proposals of earlier batches. Stored CNC1 cards get the code only at the next CNC1 collection; until then they stay in review.

## ADR-034 — A pilot limits which new links are written, not what is found

Accepted for development 2026-12-25. Code: `universal_supplier/matching_pilot.py`, `routes/matching_pilot.py`; migration 036. Guide: [docs/MATCHING_PILOT.md](docs/MATCHING_PILOT.md).

1. **One switch per supplier.** In pilot mode a new automatic link is written only for a listed product (at most 50). A supplier without a setting works as before.
2. **Everything is still matched.** An exact match outside the list goes to `matching_pilot_held` and is shown on the page. The link, `product_matches` and the review queue stay untouched. Review proposals, checks of saved links and manual decisions do not depend on the pilot.
3. **Own table, not `crawl_settings`.** The commercial refresh writes an old copy of `crawl_settings` back; that could end a pilot silently. `matching_pilots` is append-only, the newest row is in force.
4. **The panel never writes links.** A change of the list takes effect at the next matching of the supplier.

**Engine edits (change the engine fingerprint once):** `automatic_matching.py`, `matching_pilot.py`, `control_plane/{web,store,presentation}.py`, the new route.

**Known limit.** The pilot does not remove links that were already written.

## ADR-035 — The parent of a written offer is foreseen, and only the foreseen price passes

Accepted for development 2026-12-25. Extends ADR-030 and ADR-031. No migration.

**Why.** On 25.12.2026 the guard stopped four runs after one offer each (`SIDE_EFFECT`): Bitrix had changed BASE of the parent.

1. **The site's rule** (`Catalog\Product\Sku` in its code): per price type, the parent gets the lowest price among active offers in stock, or among all offers when none is in stock. Read back on the live site the same day: BASE of all 102 priced parents fits.
2. **The plan shows it.** `evidence.parent` holds the parent, the offers that count, and its prices now and after all offers of the plan. A parent that moves more than the threshold makes the item yellow.
3. **The run computes it again** from the card read just before the write, for the price types it really sent. That exact price on that exact record is logged as `PARENT_FOLLOWED`; the run goes on. Everything else is still `SIDE_EFFECT`.
4. **A parent that did not move when it should have** stops the run with `PARENT_NOT_UPDATED`: the rule is no longer the site's rule, so the next prediction is worthless.
5. **No guess.** An unknown stock state, a double, ranged or non-ruble price gives no prediction, and any move of the parent stops the run as before.
6. **Stock changed after the plan** gives `PARENT_CHANGED`: the operator saw another parent price.
7. **The parent is never written.** A rollback of the offer returns it by the same rule.

## ADR-036 — The name of the site card picks its machine among two under one article

Accepted for development 2026-12-25. Narrows ADR-031, point 5. No migration.

**Why.** KAMI prints ЛО 512689 for PBC 135-3200-6VL and for PBC 170-3200-6VR. The card stayed blocked although its name on the site says which machine it sells.

1. **Whole model only.** The card names a model when its own model equals it in full (`names_model` in `price_lists/parse.py`). Only leading words without a digit may be extra: that is the brand. A longer or shorter model is another machine.
2. **Exactly one.** Every repeated row must have a readable model, and the card must name exactly one of them. Otherwise `DUPLICATE_DIFFERENT_MODELS` blocks the card as before.
3. **Price and stock of that machine.** The other rows take no part. Several rows of the chosen machine keep the old rule, the higher price. The warning `DUPLICATE_MODEL_BY_CARD` stays on the position.
4. **The article still makes the link.** The name only chooses between rows of an article that already leads to this one card.

**Engine edit (changes the engine fingerprint once):** `universal_supplier/price_lists/parse.py`, `merge.py`, `output.py`. The rule works after the price list is processed again.

## ADR-037 — SKU may create the first BASE of a card that has no price at all

Accepted for development 2026-12-25. Extends ADR-030, which allowed changes of existing records only. Migration 037.

**Why.** 16 KAMI cards show «Цена по запросу»: the price list has a price, the site has no price record, and `catalog.price.update` has nothing to change.

1. **Off by default.** `price_rules.create_first_price` is a setting of one rule. Without it such a card stays `MISSING_BASE_PRICE`.
2. **Only an empty simple product.** An active product without offers and without a record of any price type. A card that has only MSK or SPB is not empty. An offer is left out, because its price moves the parent.
3. **BASE only.** MSK and SPB are not created. On 25.12.2026, 239 of 294 priced KAMI cards had BASE alone.
4. **A person approves each one.** The code is `FIRST_PRICE`, the item is yellow, and `first_price` is a single-approval flag: neither «все готовые» nor a standing permission covers it.
5. **The same proof as a change.** The card is read before the write; any record that appeared meanwhile gives `STALE_SITE`. Then one `catalog.price.add` and a read back. «No record» is a known answer (`ABSENT`), an unreadable or double record is not. A lost answer is `UNCERTAIN` and is never sent again. A second price type created by the site stops the run (`SIDE_EFFECT`).
6. **No rollback and no delete.** There is no previous price, and the write webhook gets no right to delete. A person removes a wrong first price in Bitrix. SKU then reports `SITE_DRIFT` and does not create it again.

**Needs the site.** The limiter `Sterbrust\Rest\PublisherUser` must allow `catalog.price.add` for type 1, RUB, a positive price and a product without prices. Until then the site refuses and the run stops with `AUTH_ERROR` or `REST_ERROR`; nothing changes.

## ADR-038 — Several articles in one cell, and the article of the card wins over the saved link

Accepted for development 2026-12-28. Changes the matching of KAMI-shaped price lists (`price_lists/parse.py`, `merge.py`). No migration.

**Why.** Run 22 left KAMI cards without a price link for two reasons. KAMI and the site print two articles in one field («МК 490590 / МС 506225»), and SKU treated the field as one unknown article. Four more cards had the right article, but the supplier card of the whole series was linked to another site card, and SKU stopped with a conflict.

1. **A cell may hold several articles.** Separators are `/ \ , ;` and a line break. Every part must be an article of the profile, otherwise the row stays an error. A part without letters takes the prefix before it when the number of digits is equal: «МС 347186, 517028».
2. **Rows that share an article are one machine,** also through a row that prints both. The old rules for repeated rows apply: the higher price, and different models stop the card (ADR-036). Hidden rows: see ADR-039.
3. **The site field is read in the same way.** Any of its articles finds the card.
4. **No guessing.** Articles of one machine on two site cards give `SITE_ARTICLE_NOT_UNIQUE`. Two separate machines on one site card give `SITE_CARD_TWO_MACHINES`; neither price is used.
5. **The article of the site card is stronger than the saved link of the supplier card.** When no linked supplier card confirms the target, the row keeps the warning `SUPPLIER_LINK_POINTS_ELSEWHERE`.
6. **A person approves such a price.** The plan item is yellow with the single-approval flag `link_differs` (code `LINK_DIFFERS` when nothing else asks for a review). Neither «все готовые» nor a standing permission covers it. The saved link itself is not changed.

**Engine edit (changes the engine fingerprint once):** `universal_supplier/price_lists/parse.py`, `merge.py`, `output.py`. The rule works after the price list is processed again.

## ADR-039 — A visible price row wins over a hidden one

Accepted for development 2026-12-28. Changes the price choice among repeated rows of KAMI-shaped price lists (`price_lists/parse.py`). Replaces «the higher price, hidden rows included» of ADR-038, point 2. No migration.

**Why.** KAMI hides rows, probably the outdated ones. SKU took the highest price of all rows of a machine, so a hidden row could set the price although a visible row was there.

1. **Visible rows decide.** When a machine has at least one visible row, only the visible rows give the price; the highest of them is taken.
2. **Hidden rows are the fallback.** They give the price only when every row of the machine is hidden.
3. **A visible row without a usable price means no price.** The price of a hidden row is not put in its place.
4. **The difference is shown.** `HIDDEN_PRICE_IGNORED` says that a hidden row has another price.
5. **Checks still read every row.** Different models under one article stop the card as before (ADR-036), after which the rule works inside the machine that the card names. Joining rows by article (ADR-038) and the stock are not changed.

The price wizard (`generic_match.py`) is not affected: there a repeated code with another price goes to a person.

**Engine edit (changes the engine fingerprint once):** `universal_supplier/price_lists/parse.py`, `output.py`. The rule works after the price list is processed again.

## ADR-040 — Redirects are one request, a domain is a setting, and identity is the supplier ID

Accepted for development 2026-12-29. Changes the collection of supplier sites only. Migration 038. Prices, matching rules, publication and the Sterbrust site are not touched.

**Why.** On 2026-12-29 the KAMI job 330 refused 136 cards as `PRODUCT_REDIRECT_OUTSIDE_BATCH`: the collector accepted only addresses from its queue and could not tell a moved card from a removed one. At least 98 of these addresses lead to a catalogue section, so they stay unsaved, now with the exact reason. The domain was fixed in the code. The quality and missing thresholds of the panel worked only in the old full ingest, which the active collector does not call.

1. **One rule, 5 hops.** `source_redirect_settings` is append-only; the newest row is in force. The default is written once, a repeated migration never resets it. 0 to 10 hops; 0 means «do not follow». A supplier inherits the rule or keeps its own in `suppliers.crawl_settings->'source_access'`.
2. **The job keeps its copy.** The rule and the domains are frozen in the signed job input as `access`. A continued job uses the copy of its parent. A job without `access` works exactly as before.
3. **Every hop is checked before it is sent.** Public HTTPS address, no downgrade, trusted domain, robots, no loop, hop limit, job scope. Every hop waits for the common pace of the host. An unknown domain gets no request; the page offers it to the administrator. Retries do not add hops.
4. **The address never proves identity.** A moved card is saved only when the page shows the same stable supplier ID, and the SKU and brand do not contradict. IDs built from the address (`url:`, `uss:`) cannot prove a move and wait for a person.
5. **Only 301 and 308 on every hop pin a new address.** The old one stays in `source_product_urls` as a redirect. 302, 303, 307 and a mirror update the data and keep the address. An address of another card is a conflict and nothing is written. A new address alone does not reopen a confirmed link.
6. **A mirror is an exact domain that passed a check.** The check is an explicit click of an ADMIN: robots.txt, one catalogue page, up to three known cards, no redirects, the pace of the supplier. It is valid for 7 days. The parser must know the domain, otherwise a code change is needed.
7. **The domain changes between runs, never inside one.** The queue, the host lease and the approved pace belong to one domain. A run that ends with a DNS, TLS, connection or 5xx failure records it; the next new run takes a confirmed mirror and new runs stay there for 24 hours. 401, 403, 429, CAPTCHA and robots never change the domain. Failover is off by default.
8. **Quality works on a complete REFRESH of all known cards on the main domain.** Pilots, stopped or continued-in-part queues, discovery and mirror runs are not compared and count nothing. Defaults: count below 60%, or a field that falls by 35 points to 25% or less, is an anomaly; an anomaly blocks the missing counter and does not become the new base.
9. **Missing means 404 or 410 without a redirect.** 2 full runs give WARNING, 3 give MISSING_CANDIDATE, a seen card resets the counter, one queue is one confirmation. Nothing is deactivated. `partner_st` and `optimum` are judged but not counted here: their counters feed the older deactivation.

**Engine edit (changes the engine fingerprint once):** `source_access.py`, `source_address.py`, `http_capture.py`, `source_update.py`, `postgres.py` and the collector modules of `control_plane/`. Unfinished jobs of the previous version should be finished before the deployment.

## ADR-041 — UniSender lists: a read-only controller in its own package

Accepted for development 2026-12-30. Migration 040, package `unisender/`. Replaces the code of PR 1, which is not merged.

**Why.** Subscribers of list 2 should reach list 911 or 912 by the domain of the address. Who adds them is not decided (owner question В2). Until then SKU only reads and shows. PR 1 mixed reading and writing, fixed the list numbers in the code and had no memory of refusals.

1. **No way to write.** The API client has a closed list of three reading methods. `importContacts` and `getContact` are absent, and a test guards this. Writing would be a separate decision.
2. **Outside the engine.** No `.py` file of `universal_supplier/` changes, so `engine_fingerprint()` stays the same and signed collection jobs survive. The section is mounted from `publisher.web.mount`, the only hook of this kind (ADR-025); its failure does not stop the panel or the publisher.
3. **The matrix is a pure function** of the snapshot, the registry and the journal. The same input gives the same answer; there is no checkpoint, every pass looks at the whole window from 2026-10-21 11:40 MSK.
4. **Three scopes.** Refusals: the whole account. Journal and rule 7: every member of a target list. Outcomes: subscribers of the source list in the window.
5. **A refusal outlives its status.** Opt-outs and blocks cannot be cancelled by hand, also by a CHECK. `spam_folder`, «disabled» and «removed from target» can, with a reason.
6. **Doubt stops, a person decides.** A short export, a mass removal and a restored database open a decision.
7. **Profiles.** List numbers and titles live in `unisender.profile_lists`. The runtime role cannot change them.
8. **Two keys.** Fernet for the API key, HMAC for addresses. A lost or replaced HMAC key stops the pass, because otherwise refusals would be lost silently.
