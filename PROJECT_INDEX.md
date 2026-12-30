# PROJECT_INDEX — where things are (2026-10-30)

Entry point: README.md. Dated journals and superseded guides: docs/history/.

Top-level operator documents: CURRENT_STATE.md (current state only),
ARCHITECTURE.md (map), RUNBOOK.md (procedures), ACCEPTANCE_MATRIX.md
(acceptance terms), QUALITY_GATES.md (gates), WORKING_RULES.md,
ANTIPATTERNS.md, CANONICAL_DATA_MODEL.md, ER_DIAGRAM.md,
POSTGRESQL_SCHEMA.md, UPDATE_STATE_MACHINE.md, FALSE_MATCH_CASES.md,
DATA_RETENTION_POLICY.md,
ARCHITECTURE_DECISIONS.md.

## Release continuation 2026-11-16

- [All11 matching coverage correction](docs/unified-rc/ALL11_MATCHING_COVERAGE.md):
 18959native offline replay, title-model index/projection, generic-descriptor hold,
 stored-vs-proposed statistics,61pending pairs, old-registry and application limits.

- [XML continuity / LAST KNOWN GOOD](docs/unified-rc/XML_CONTINUITY.md): canonical
  preservation gate,117/48/206 reconstruction,206enrichment cohort, authenticated
  downloads, current freshness separation and operational recovery. Current XML
  readiness differs from saved history; RELEASE_READY remains NO.

- [Native canary execution](docs/unified-rc/CANARY_EXECUTION.md): strict20+20 on
  existing queue/worker/receipts, waiting exact LIVE confirmation; old1270 unchanged.
- [Content Studio integration remainder](docs/unified-rc/CONTENT_STUDIO_INTEGRATION_REMAINDER.md):
  actual auth/storage boundaries, migration/security acceptance; not implemented SSO.

- [Release accounts, applications boundary and Linux runbook](docs/unified-rc/RELEASE_20261116.md).
- compose.release.yml / Dockerfile.server / requirements.lock: host PostgreSQL,
  no DB service; Dockerfile.release-qa / requirements-qa.lock: isolated QA only.
- migration019: additive application profiles and mandatory initial password change.

## Publisher and supply channels (2026-12-17, stages E0, E0b and E1)

- [docs/PUBLISHER.md](docs/PUBLISHER.md): module, switches (all off), grants, deploy steps. Spec: [docs/TZ_PUBLISHER_MCP.md](docs/TZ_PUBLISHER_MCP.md).
- [docs/PUBLISHER_PRICES.md](docs/PUBLISHER_PRICES.md): E2.1, prices over REST: administrator guide, executor, deploy steps (ADR-030, ADR-031, ADR-035, ADR-037, ADR-038, ADR-039, migrations 032, 035 and 037, `publisher/prices/`).
  Decisions: ADR-028, ADR-029, addendum to ADR-025. Not deployed; nothing writes to a site.
- [docs/unified-rc/UNISENDER.md](docs/unified-rc/UNISENDER.md): «UniSender → Списки», read-only (ADR-041, migration 040, `unisender/`).
- `publisher/` (domain rules, `SiteTarget`, MCP manifest, panel pages), `supply_channels/` (connectors, readers, profiles, load into `offers`),
  migrations 028, 029 and 031, `config/runtime_grants_publisher.json`; E1: `publisher/mcp_server.py` (MCP, read only), `publisher/mcp_tools.py`, `publisher/sources/`, `publisher/clients.py`.

## Code

- `universal_supplier/control_plane/` — panel, queue, scheduler,
  orchestrator, automation sessions, source runtime, host fetch, rate
  control, recovery/continuation, exports plumbing.
  - `source_runtime.py` — leased source execution; robots guard; signed
    robots exception (`ROBOTS_EXCEPTION_KIND`, `signed_robots_exception`).
  - `host_fetch.py` — bounded per-host fetcher; policy digest approval.
  - `rate_control.py` — DomainRatePolicy/Limiter, breaker, Retry-After.
  - `automation_execution.py` — approval load/validate (pins HEAD/engine/
    rate/window); robots-exception contract validation.
  - `commercial_continuation.py` / `commercial_refresh.py` — receipt reuse
    and window re-authorization.
- `universal_supplier/` root — adapters (11 sources), http_capture,
  matching integration, xml/yml exports, commercial persistence.
  2026-11-28: 15 modules that no runtime path or remaining script imported
  were removed (offline closures, evidence verifiers, two_new_readiness,
  release_canary proposal draft, manufacturer_collection, etc.); restore one
  from git history as described under `scripts/`. `matching_policy_v22.py` is
  kept on purpose: experimental, not wired (see its module docstring).
- `sterbrust_matching/` — identity/normalization library (F01/F03).
- `competitor_intel/` — competitor monitoring/news/promotions runner.
- `scripts/` — operator entry points. The service runs on Linux only (Docker, `compose.release.yml`);
  Windows workstation scripts (`*.ps1`, LOCALAPPDATA-bound one-off runners) were removed, see git history:
  - `rc_runtime.py` — permanent local UI + competitor runner.
  - 2026-11-28: 260 unreferenced one-off stage/supplier scripts were removed.
    Find one with `git log --diff-filter=D --oneline -- scripts/<name>` and
    restore it with `git show <commit>^:scripts/<name>`. Application code
    must not import `scripts` (tests/test_package_import_boundary.py).

## Tests

`tests/` — offline only (fake network/SQL). Key files for this change:
`test_robots_policy_exception.py` (signed exception: allow/stop matrix +
approval contract), `test_source_runtime.py` (nine parsers, robots stop,
resume), `test_host_fetch.py` (policy digest, limiter), 
`test_automation_execution.py` (grant load/session), 
`test_supplier_network_isolation.py`, `offline_host_profiles.py`
(synthetic 20 s offline profile).

## Evidence and reports

- `reports/source-runner-evidence/<source>/job-<id>/` — immutable per-job
  evidence (input/checkpoint/result/captures/responses/FIRST_STOP).
- `reports/automation-runtime/<uuid>/` — session lifecycle.
- `reports/automation-launch/<guid>/` — one-shot host state (HOST.json).
- `reports/integration/` — DB preparation artifacts, runtime credentials
  holder (`private-main-supplier-runtime.json` — local secrets, never push).
- `reports/xml-previews/`, `reports/qa-*.xml` — export previews, QA junit.
- Approval documents are operator-held OUTSIDE the repo; referenced by SHA.

## Database

`127.0.0.1:55461/rc_verify_vi_20261019` (see RUNBOOK §6). Key tables:
`suppliers`, `source_products`, `offers`, `supplier_http_captures`,
`offer_commercial_observations`, `product_matches`, `crawl_jobs`,
`crawl_runs`, `app_users`, `audit_events`.

## Known local-only gaps in a fresh worktree

`reports/LTT_USS_INTEGRATION_2026-10-13/...` evidence files referenced by
`tests/test_uss_terminal_batch.py` exist only in the main checkout; that
test file errors at collection in a fresh worktree (pre-existing, unrelated
to runtime code).
