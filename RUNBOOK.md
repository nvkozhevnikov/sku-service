# RUNBOOK — operator procedures

The service runs only on Linux: a server in deployment contract mode
(`compose.release.yml`) — §6. The former local Windows cluster
(system identifier 7698346631476390904) was retired on 2026-11-30; its
procedure is in git history.

§2–§5 apply to the server. No procedure here performs a LIVE supplier request,
production write, push, merge or import unless it says so and names the
approval it needs.

## 1. (removed)

The local Windows cluster procedure was removed with Windows support.

## 2. Pre-flight before any LIVE window (checklist)

1. `git status` clean; `git rev-parse HEAD` recorded; the branch and HEAD are
   the ones named in the approval (all work is in `develop` since 2026-11-26).
   The engine fingerprint of the checkout matches the approval.
2. PostgreSQL 55461 identity: §1.4 on the local cluster, §6.2 on a server.
3. SQL: 0 jobs in `queued`/`running`; `source_products` mapped count = 1282.
4. Window accounting from the last approved window's session report
   (for example 597 COMMITTED / 353 quarantined / 320 intervesp
   NOT_REQUESTED for the 2026-10-29 window). Recompute it from the session's
   hourly report; do not trust memory.
5. Intervesp job evidence: latest `reports/source-runner-evidence/intervesp/
   job-*/result.json` — expected stop reasons only
   (`ROBOTS_REQUIRES_SLOWER_PROFILE` / `SOURCE_ROBOTS_UNAVAILABLE`),
   frontier exactly 320, terminal 0.
6. Offline tests green (see QUALITY_GATES.md §robots exception).

## 3. LIVE launch conditions (Intervesp 5 s mode)

**Owner decision 2026-11-05: variant A** — 5 s with the signed robots
exception. The prepared successor window and its exact launch command live in
`../../reports/RC_INTERVESP_5S_ROBOTS_EXCEPTION_20261105/` (launch ONLY the
recorded SHA, via `INTERVESP_5S_START_AFTER_APPROVAL.txt`). The re-sign path
(commit 765ac15) permits changing a pacing policy ONLY for sources proven
NOT_REQUESTED (source-local robots stop, zero product dispatches); every
REUSE_TERMINAL source stays byte-frozen; the robots-exception engine change
stays pinned to commit 1ba4064.

**Conflict, not hidden**: intervesp.ru/robots.txt (captured 2026-10-29,
SHA256 `a6862161f2c07c36f0ecc789bf7d31cd48ef41b02c142c41d7f7c4e861d53f51`)
declares `Crawl-delay: 20` for `User-Agent: *`. The runtime guard stops any
profile faster than the declared minimum. 5 s < 20 s ⇒ a 5 s run needs an
explicit exception signed by the project owner.

Options that were considered (the owner chose A on 2026-11-05):
- **A. 5 s with signed exception** — new approval containing, for intervesp
  only: `min_request_interval_seconds: 5.0`, matching `host_policies` digest,
  and the block
  `{"format":"robots-policy-exception/v1","source":"intervesp","host":"intervesp.ru","robots_sha256":"a6862161…","declared_minimum_seconds":20.0,"applied_min_request_interval_seconds":5.0,"requires_operator_confirmation":true}`.
  Runtime accepts it only while the robots bytes are unchanged; intervesp
  site policy change ⇒ new STOP and a new decision.
- **B. 20 s robots-compliant** — no exception; 320 URLs ≈ 107 min pacing.
- **C. Obtain source permission** — external; then re-issue robots or a
  written allowance, reflected in a new approval.

Exact LIVE launch conditions (all mandatory, in order):
1. Owner's written choice of A/B/C (A, 2026-11-05; a site policy change
   requires a new choice).
2. New approval drafted against the NEW HEAD (code with the exception
   mechanism), SHA256 recorded; `requires_operator_confirmation` honored via
   the approval/confirm flow of the Linux deployment (the Windows launcher
   `start_supplier_system_once.ps1` was removed; see `README_SERVER.md`).
3. Preflight §2 fully green, executed against the new HEAD.
4. Execution window ≤24 h and time budget agreed (320 × 5 s ≈ 27 min pure
   pacing for A; ≈107 min for B) — the approval carries its own deadline.
5. During the run: session heartbeat under `reports/automation-runtime/`;
   STOP semantics below. 597 COMMITTED + 353 quarantined URLs are NEVER
   re-requested (durable receipts); the 320 proven NOT_REQUESTED URLs only.
6. Never: parallel requests to accelerate, silent robots bypass, retry of
   quarantined URLs, edits to historical checkpoints.

## 4. STOP semantics (operator)

- Cooperative stop: write `STOP_REQUESTED` file into the job's evidence dir
  (`reports/source-runner-evidence/intervesp/job-<id>/`) — takes effect
  between GETs, never mid-commit.
- Source-local stop (e.g. `ROBOTS_REQUIRES_SLOWER_PROFILE`) pauses that
  source only; session FINAL.json names the reason; no auto-restart.
- After any stop: inspect `result.json` + `FIRST_STOP.json`; resumption
  requires an explicit reviewed path (native RESUME or a signed
  continuation), never a blind rerun.

## 5. Daily operations

Scheduler/Orchestrator run under an approved session only; XML previews are
exported locally (`import_allowed=false`) after genuine succeeded jobs;
competitor collection runs its own bounded runner. `SCHEDULER_ENABLED=NO` is
the release default, so nothing runs on a schedule until an operator enables
it. PostgreSQL must be up (§1 locally, §6.1 on a server); after any reboot
verify it before the next scheduled window.

## 6. Server in deployment contract mode

Applies to `compose.release.yml` with PostgreSQL 17.11 as a separate host
service. Installation and rollback: [RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md),
"Linux deployment contract". Host names, paths, extra Compose override files
and credentials belong to the server's own notes, not to this repository.

Below, `C` is the Compose command of the server:
`docker compose --env-file .env.release -f compose.release.yml` plus every
override file that the server's notes name. If you omit an override file, the
settings in it are lost on the next `up`.

### 6.1 Status

1. `$C ps` — `web` is `healthy`. Its healthcheck reads `/ready`.
2. On the host: `curl -s http://127.0.0.1:58161/ready`.
3. Logs: `$C logs --tail 200 web`. Logs rotate at 10 MB × 5.
   Manual collection workers write to the same log (their stderr is inherited).
   Each line has UTC time, level, logger and pid. Lines carry codes and
   counters only, never URLs, page text or secrets.
4. One collection run: `$C logs web | grep -E 'job=<job id>( |$)'`. The lines
   are `manual_job_started`, `source_collection_finished` (status, stop reason,
   requests, committed, top request/card issue counters) and
   `manual_job_finished` (duration, peak RSS). A refused worker writes
   `manual_worker_refused` with the exception type and code.
5. Per-request and per-card lines are DEBUG. To see them, set
   `STERBRUST_LOG_LEVEL=DEBUG` in `.env.release` and restart `web` when no
   collection runs. Default is INFO.

### 6.2 Database identity

As the database owner on the host, run:

```sql
SELECT system_identifier FROM pg_control_system();
SHOW data_directory;
SELECT current_database(), current_setting('server_version');
```

The values must equal `deployment-contract.json`. If they differ, the
identity-checked connections (collection, approvals, commercial QA) refuse
with an identity mismatch (fail closed). Do not edit the contract to make it
pass; find out why the database changed.

### 6.3 Update

1. Check that no collection runs. The manual collection worker is a child
   process of `web`, so a restart of `web` stops it. SQL:
   `SELECT count(*) FROM crawl_jobs WHERE status IN ('queued','running');`
   must return 0.
2. Know the cost: new code changes the engine fingerprint. Pending jobs,
   approvals and "continue collection" links of the old code become invalid.
3. Make a backup (§6.4).
4. Deploy only the `production` branch (WORKING_RULES.md, "Branches and
   deployment"). First move `production` to the reviewed `develop` commit with
   green CI (fast-forward), push it, then put exactly that revision into the
   server checkout on its `production` branch. Write its full SHA into
   `RELEASE_GIT_SHA` in `.env.release`.
5. `$C build web`.
6. Only if the revision has new migrations: run
   `scripts/docker_postgres_migrate.py` as the database owner, from a one-off
   container or the host. `compose.release.yml` never migrates on start.
   Then grant `rc_runtime` (and `competitor_runtime` where relevant) the
   rights on the new tables, as in RELEASE_20261116.md steps 2–3.
7. `$C up -d web`. Check `/ready` (§6.1), a login, and one page per role.

Competitor collector rights. `RUNTIME_GRANTS_REFERENCE.json` from the
27.11.2026 package gives `competitor_runtime` only SELECT/INSERT. The
collector also needs UPDATE: it writes the run result and uses
`ON CONFLICT DO UPDATE`. Without it every manual run fails with
`execution/report InsufficientPrivilege` (HTTP 503 in the panel) and leaves a
`RUNNING` row that blocks the next start (`START_BLOCKED_ORPHAN`). Grant once
after a restore:

```sql
GRANT UPDATE ON competitor.competitor_runs, competitor.competitor_pages,
  competitor.competitor_page_versions, competitor.competitor_source_surfaces,
  competitor.competitor_ai_analysis TO competitor_runtime;
```

No DELETE and no DDL are needed.

### 6.3a Publisher and supply channels (migrations 028, 029, 030; off by default)

Both are off until the owner switches them on. Steps, switches, grants and rollback: [docs/PUBLISHER.md](docs/PUBLISHER.md).

1. Migrations 028, 029 and 030 run as the database owner like any other (§6.3 step 6). They grant only to roles that exist.
2. Create the roles once: `config/runtime_grants_publisher.json`, key `create_roles_sql`. `rc_runtime` becomes a member of
   `publisher_app` and `channels_worker`. Then repeat the `GRANT` blocks of the two migrations (or apply `statements` of the file).
   Check: `SELECT has_table_privilege('publisher_app','publisher.apply_log','SELECT');` must return `false`.
3. Create `runtime-data/supply-channels` (owner uid 10001, mode 0750). The volume is in `compose.release.yml`.
4. `PUBLISHER_ENABLED=YES` shows `/publisher/channels` to ADMIN only. `SUPPLY_CHANNELS_ENABLED=YES` starts the loop in `web`.
   `PUBLISHER_WRITE_ENABLE` stays `NO`: this release cannot write to a site.
5. Alerts: until Dozor reads the channel states, grep the web log for `supply_channel_alert` and look at the status column of
   `/publisher/channels` (`STRUCTURE_CHANGED`, `AWAITING_DECISION`, "источник устарел", `ERROR:<code>`).
6. Disk: `SUPPLY_CHANNELS_STORAGE_DIR` is cleaned of files older than 90 days by the loop itself (once a day). Check free space with the VM disk check of §6.4a.
7. MCP server (stage E1): compose profile `publisher`, service `publisher-mcp`, port 58171. It needs the login role `publisher_mcp`, the file
   `runtime-secrets/publisher-mcp-db.password`, `PUBLISHER_MCP_HOST` (the NetBird address) and, for the site tools, `PUBLISHER_SITE_READ_WEBHOOK_FILE`.
   The ADMIN issues tokens at `/publisher/clients`. A token is shown once. Disable a client there to stop it at once. Details: [docs/PUBLISHER.md](docs/PUBLISHER.md), "Э1".
8. Rollback: stop `publisher-mcp`, set both switches to `NO` and restart `web`. Tables and files stay.

### 6.4 Backup

`scripts/server_backup.py` does not apply: it works only with the old
`docker-compose.server.yml` topology. In contract mode:

1. As the database owner: `pg_dump -Fc -h 127.0.0.1 -p 55461 -d rc_verify_vi_20261019 -f <file>.dump`.
2. Record the SHA256 of the dump.
3. Copy `runtime-data/` (reports, captures, competitor data, Content Studio
   media) together with the dump.
4. Back up `runtime-secrets/` separately and encrypted.
5. Prove the backup: restore it into a new empty database
   ([RESTORE_GUIDE.md](docs/unified-rc/RESTORE_GUIDE.md)) and compare counts.

### 6.4a Disk and logs (VM 103, since 15.12.2026)

- Evidence: `sku-prune-evidence.timer` (daily 04:30) runs
  `/usr/local/sbin/sku-prune-evidence` (copy of `scripts/prune_source_evidence.py`) with
  `--keep-days 7 --keep-latest 2 --apply`. Dry run: run the script without `--apply`.
  Policy: [DATA_RETENTION_POLICY.md](DATA_RETENTION_POLICY.md).
- Web logs: the `web` service uses the `journald` log driver (VM-local `compose.vm.yml`),
  tag `sku-web`. Logs survive container re-creation. Read them with
  `sudo journalctl CONTAINER_TAG=sku-web --since "-1d"` or `docker logs`. The journal is capped by
  `/etc/systemd/journald.conf.d/sku.conf` (1 GB, 30 days).
- Docker images: keep `:local`, the 3 newest `rollback-*` tags and the build cache
  (the cache speeds up the next build). Remove older `rollback-*` tags with `docker rmi`.

### 6.5 Never on a server

- `docker compose -f docker-compose.server.yml up` — second PostgreSQL on
  the same data volume ([README_SERVER.md](README_SERVER.md)).
- `docker compose down -v` — deletes volumes.
- Migrations from `web` or worker start.
- Overwriting the live database as a quick rollback; restore into a new
  database and re-pin the contract instead.

## 7. All11 matching proposals — STOP before mutation (since 16 Nov)

REPOSITORY-VERIFIED: accepted61pairs and source/target hashes are in workspace
reports/MATCHING_ALL11_20261116/PROPOSED_61_LINKS_NOT_AUTHORIZED.json. Do not execute
full-source reconcile/apply from an offline report or an old approval. Obtain exact
operator approval for this file SHA and integrated code first. Recheck readonly
DB identity/1282manual state/null links and hashes; drift stops. Use existing native
review/audit transactions for the approved pairs only; no new canonical products,
retargeting, ingestion, observations, news or XML/LKG replacement. Check expected
additive result separately. [Detailed procedure](docs/unified-rc/ALL11_MATCHING_COVERAGE.md).

## 8. XML preview continuity (since 16 Nov)

LIVE-VERIFIED LOCAL: http://127.0.0.1:58161/exports/previews has separate current
strict previews, preserved48/206, historical117/48/206, diagnostics and206candidate
JSON. Login with existing account; initial password change still mandatory. These
downloads grant no import permission. Stage6 contract remains blocked.

REPOSITORY-VERIFIED: use the SAME publisher and reports/xml-previews (or explicit
CONTROL_PLANE_EXPORT_ROOT). Preserve latest.json, latest_attempt.json, versions/,
history/, history_index.json, last_known_good.json, inventory_baseline.json and
historical_new_candidates.json with any file-only evidence backup. Do not reset
baseline or steal publish.lock on error. Copy supplied evidence only into a new
separately reviewed directory; never overwrite an installed runtime/export tree.
[Recovery, limitations and fresh-evidence requirements](docs/unified-rc/XML_CONTINUITY.md).
New code/engine invalidates old unconsumed contracts too; the executed canary grant
is already consumed. No new HTTP, matching apply, import or schedule authorized.
