# Architecture map

One repository, one PostgreSQL, one panel. This file describes the system as
it is now. Why it is built this way, and what changed when, lives in
[ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md). Operational commands
live in RUNBOOK.md, acceptance terms in ACCEPTANCE_MATRIX.md, gate definitions
in QUALITY_GATES.md.

## Deployments

- **Server, contract mode** (`compose.release.yml`, host networking, one image
  `sterbrust-unified-release:local`):
  - `web` runs `scripts/rc_runtime.py`: the panel on `127.0.0.1:58161`, served
    to users through a reverse proxy with HTTPS.
  - `competitor-worker` runs `rc_runtime.py --scheduled-competitors`.
  - `supplier-worker` is the operator CLI `scripts/supplier_system.py`.
  - Manual supplier collection runs as a child process of `web`
    (`control_plane/manual_worker.py`); restarting `web` stops it.
  - PostgreSQL 17.11 is a separate host service on `127.0.0.1:55461`, not a
    compose service. A hash-pinned deployment contract
    (`deployment_contract.py`, `deployment-contract.example.json`) supplies
    the server's system identifier and PGDATA; host, port, database and
    version stay fixed.
  - Details and the release procedure: docs/unified-rc/RELEASE_20261116.md.
- **Default identity**: without a deployment contract the code expects the
  production Linux cluster (`pinned.DEFAULT_SYSTEM_IDENTIFIER`,
  `DEFAULT_PGDATA`). The former Windows workstation cluster was retired on
  2026-11-30; jobs signed for it cannot resume.

## Components

- **PostgreSQL**: `127.0.0.1:55461/rc_verify_vi_20261019`, PG 17.11. Writer
  role `rc_runtime` plus separate per-surface roles (`app_supplier`,
  `app_dispatch`, `competitor_runtime`); connections re-verify identity/role on
  every connect. Application accounts and access profiles live in `app_users`
  (migration 019); they do not create SQL roles.
  All pinned identities (this target, the unified RC and Stage 4 QA
  databases) and baseline counts (1282 mappings, LIVE11 sources) are
  defined once in `universal_supplier/pinned.py`.
- **Control plane** (`universal_supplier/control_plane/`): FastAPI panel
  (`web.py` + `routes/`), Postgres job queue (`queue.py`), Scheduler
  (`scheduler.py`), Orchestrator (`orchestrator.py`), bounded automation
  sessions (`automation_execution.py`, `supplier_automation.py`).
- **Source runtime** (`source_runtime.py`): leased per-host execution of the
  12 runtime sources (`source_jobs.RUNTIME_SOURCES`: the frozen LIVE11 set
  plus `ivstankomaster`); REFRESH (frozen URL list) / DISCOVERY (node
  traversal) / RESUME (receipt reconciliation before any new GET). Per-job
  durable checkpoints, manifests, immutable capture archive under
  `reports/source-runner-evidence/<source>/job-<id>/`.
- **HTTP boundary** (`host_fetch.py`, `http_capture.py`): one start-time rate
  gate per domain (`rate_control.DomainRateLimiter`), circuit breaker,
  Retry-After respect, redirect/host/robots validation, TLS via verified
  public trust (`public_connection.py`).
- **Matching** (`sterbrust_matching/`, `automatic_matching.py`): F01/F03
  strict identity; AUTO only for proven exact identity, REVIEW for ambiguity,
  CONFLICT for proven contradiction, NEW staged separately. Existing mappings
  (1282) are never silently retargeted. `matching_policy_v2.py` is the V2.1
  policy used by dual previews and KAMI overlap; `matching_policy_v22.py` is an
  experimental dry-run candidate that no runtime path imports.
- **Exports** (`xml_export.py`, `supplier_neutral_xml.py`, `yml_feed.py`):
  local previews only, `import_allowed=false`; production import is manual.
- **Competitor intel** (`competitor_intel/`): monitoring, news, articles,
  promotions; separate runner, same database, own rate/robots handling.
- **Content Studio** (`content_studio/`): mounted natively at
  `/content-studio` inside the panel with the panel session
  (`control_plane/content_studio.py`, `content_studio/shared_auth.py`). With
  `CONTENT_STUDIO_ENABLED=YES` it stores data in the `content_studio` schema of
  the main PostgreSQL (migration 020, `postgres_store.py`); otherwise the route
  explains that the migration is pending. `content_studio/storage.py` and
  `migration.py` keep the legacy SQLite format for import only.
- **Admin panel** (`control_plane/web.py`, `cabinet.py`): unified UI over
  supplier + competitor surfaces. `web.create_app` builds auth, middleware,
  login and the dashboard, then registers route groups from
  `control_plane/routes/` (products, suppliers, commercial_qa, runs,
  scheduler, previews, settings, exports, parser_tools, users) in a fixed
  order through `register(app, ctx)`. Order matters: FastAPI matches the
  first registered path.

## Package boundaries

- Application packages (`universal_supplier`, `competitor_intel`,
  `content_studio`, `sterbrust_matching`) never import `scripts/`;
  scripts are thin CLI wrappers (tests/test_package_import_boundary.py).
- Pinned identities and counts appear only in `universal_supplier/pinned.py`
  (tests/test_pinned_constants.py).

## Code identity

`source_runtime.engine_fingerprint()` hashes every `*.py` under
`universal_supplier/` and `sterbrust_matching/`. Approvals, saved manual jobs
and continuations pin this fingerprint and the release revision (git HEAD or
`.release-revision`). Any code change, including a pure refactor, therefore
invalidates pending manual jobs and approvals: deploy only when no collection
needs to continue.

## Rate limiting and robots — the exact chain

1. `DomainRatePolicy` (rate_control.py) per host: `min_request_interval_seconds`
   (start-time gate, all workers), `max_concurrency`, attempts/backoff/cooldown,
   `max_run_duration_seconds`, `respect_retry_after`.
2. `compile_policy` (host_fetch.py) validates bounds and, for non-native
   sources, requires the exact host-policy digest to be approved
   (`approval` reference or `STERBRUST_APPROVED_HOST_POLICIES` env, set by
   the scheduler host from the approval's `host_policies`).
3. `robots()` (source_runtime.py) fetches robots.txt live before product GETs,
   parses `Crawl-delay`/`Request-rate` for agent `UniversalSupplierReadOnly/1.0`,
   and requires `declared minimum ≤ min_request_interval_seconds`.
   Violation → `ROBOTS_REQUIRES_SLOWER_PROFILE`, source-local STOP
   (job-170 evidence). Per-URL `can_fetch` violations → `ROBOTS_DISALLOW`.
4. **Signed robots exception** (2026-10-30): pacing below the declared robots
   minimum is possible ONLY through a `robots_policy_exception` block inside
   an operator-signed approval (`robots-policy-exception/v1`), bound to the
   exact robots.txt SHA256 and an `applied_min_request_interval_seconds`
   that the job profile may not exceed. Inert without an active approved
   session; any mismatch (changed robots bytes, different source, faster
   profile, unsigned block) keeps the default STOP. The applied exception is
   recorded in `result.json` as `robots_policy_exception_applied`.
5. Approval chain (`automation_execution.load` / `validate_job`):
   `supplier-schedule-grant/v1` pins HEAD, engine fingerprint, TLS identity,
   exact 11 sources, per-source `rate_sha256`/`settings_sha256`/caps,
   window ≤24 h, 1282 mappings, protected LIVE11 batch. New HEAD or changed
   engine invalidates the approval; a new window requires an explicit
   `execution_reauthorization` block (same-scope-commercial-window/v1).

## Evidence model

Immutable file evidence under `reports/`: per-job `input.json`,
`checkpoint.json`, `result.json`, `captures/`, `responses/`,
`transport-errors/`, `FIRST_STOP.json`; automation sessions under
`reports/automation-runtime/<uuid>/` (SESSION/heartbeat/hourly/FINAL/STOP).
Approval documents are operator-held outside the repository and referenced by
SHA256 everywhere.

## Recovery model

Native RESUME reconciles checkpoint terminal receipts against SQL before any
new GET; UNCERTAIN states never silently re-enter the HTTP queue. Commercial
continuation (`commercial_continuation.py`) reuses durable receipts and
admits new work only for URLs proven NOT_REQUESTED, with frozen inputs,
ancestor proof chains and explicit window re-authorization.
