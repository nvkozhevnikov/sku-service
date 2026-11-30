# Current state — 2026-11-28

This file holds only the current state. Replace an entry when it changes; do not
append dated journal sections. The journal up to 2026-11-16 is in
[docs/history/CURRENT_STATE_JOURNAL_2026-10-19_to_2026-11-16.md](docs/history/CURRENT_STATE_JOURNAL_2026-10-19_to_2026-11-16.md).
The structure is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Release status

- `RELEASE_READY=NO`. This is the last recorded assessment (2026-11-17, see
  [RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md)). Open conditions:
  fresh commercial observations accepted by the operator, the price-type and
  import contract, and operator acceptance of a real server.
- Sterbrust/ESOL import: Stage 6 `BLOCKED_IMPORT_CONTRACT_EVIDENCE`. XML feeds
  are previews only.
- Scheduler: `SCHEDULER_ENABLED=NO` in the release configuration. No schedule is
  active by default.

## Code

- `develop` contains all feature branches (merged 2026-11-26) and the second
  developer's supplier-recovery work (merged 2026-11-27).
- Review of 2026-11-26 and its fixes: [docs/REVIEWS/2026-11-26.md](docs/REVIEWS/2026-11-26.md).
  CI runs on Ubuntu plus a scratch-PostgreSQL migration job.
- Since 2026-11-30 the service is Linux-only: Windows code paths, DPAPI
  vaults, PowerShell and LOCALAPPDATA scripts were removed.
- Migrations 001–023. 018 was renamed to 022 (`RENAMED_MIGRATIONS` in the
  migration runner).
- Cleanup of 2026-11-28: unused scripts and unreachable core modules removed,
  panel routes split into `control_plane/routes/`, pinned identities in
  `universal_supplier/pinned.py` (ADR-024..026). This changed the engine
  fingerprint.

## Deployment

- Supported server topology: `compose.release.yml` in deployment contract mode,
  PostgreSQL 17.11 as a host service. Steps: [RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md).
- `docker-compose.server.yml` is historical and unsafe on a contract-mode server;
  see [README_SERVER.md](README_SERVER.md).
- Content Studio runs inside the panel at `/content-studio` when
  `CONTENT_STUDIO_ENABLED=YES` ([CONTENT_STUDIO.md](docs/unified-rc/CONTENT_STUDIO.md)).
  External AI/VK calls have their own switch.
- Manual one-click supplier collection works when
  `STERBRUST_MANUAL_COLLECTION_ENABLED=YES` and the image revision is pinned
  ([MANUAL_COLLECTION.md](docs/unified-rc/MANUAL_COLLECTION.md)).
- Backup: `scripts/server_backup.py` supports only the old
  `docker-compose.server.yml` topology. Contract mode has no backup script;
  [RUNBOOK.md](RUNBOOK.md) §6.4 gives the manual steps.
- Server-specific facts (hosts, paths, credentials) are not kept in this
  repository.

## Waiting for the owner

1. **LIVE11 matrix.** `config/live11_approval_matrix.csv` was re-signed on
   2026-11-05, but `control_plane/source_batch.MATRIX_SHA` still pins the
   2026-10-22 approval. The LIVE11 batch and `/cabinet/sources/*` refuse with
   `BATCH_MATRIX_CHANGED_REQUIRES_APPROVAL`. The strict xfail
   `test_live11_matrix_is_approved` tracks this.
2. **Home page warning.** The notice about excluded diagnostic proposals was
   removed in the UI redesign. Decide whether to restore it.
3. **`scripts/merge_competitor_history.py`** checks the historical local
   system identifier and ignores the deployment contract, so it refuses on a
   contract-mode server.

## Documentation

- Brought up to date on 2026-11-28: README.md, README_SERVER.md, this file,
  ARCHITECTURE.md, RUNBOOK.md (server section §6), POSTGRESQL_SCHEMA.md,
  ER_DIAGRAM.md, CANONICAL_DATA_MODEL.md (migrations 001–023).
- Dated journals and superseded guides are in [docs/history/](docs/history/).
- Not reviewed in that pass: ACCEPTANCE_MATRIX.md, QUALITY_GATES.md,
  UPDATE_STATE_MACHINE.md, DATA_RETENTION_POLICY.md, PROJECT_INDEX.md
  (dated 2026-10-30) and the files under `docs/`.
