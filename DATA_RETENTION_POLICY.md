# Data retention policy

## Keep indefinitely while referenced

- Suppliers, source products, offers, URL aliases and canonical relations.
- First/last seen and current hash/state fields.
- Actual commercial change history needed for price/availability analysis.
- Feed-run records and checksums required for traceability.

## Suggested operational retention

- Successful `crawl_runs`: 24 months; keep monthly aggregates thereafter if desired.
- `crawl_run_items`: 90 days for successful runs, 12 months for failed/partial/anomalous runs.
- `crawl_errors`: 12 months minimum; longer for unresolved parser defects.
- Non-commercial change history: 24 months, then archive; commercial history: retain according to business/legal needs (recommended at least 5 years).
- Raw adapter JSON on current entities: keep current value; archive superseded large payloads only when a real change is recorded and investigation value justifies it.

## Source-runner evidence on disk

`reports/source-runner-evidence/<source>/job-<id>/` holds raw HTML captures (`captures/`,
`responses/`) and small JSON files (input, checkpoint, result, manifests, transport errors).

- Raw captures and responses: keep for the 2 newest jobs of each source and for 7 days
  after a job finishes. Only the newest job of a source can be resumed, and a resume reads
  the captures of its parent. `scripts/prune_source_evidence.py` deletes the rest.
- JSON files: keep. A signed resume chain freezes input, checkpoint and result of every ancestor.
- Unfinished jobs (no `result.json`) and jobs with `STOP_REQUESTED` are never pruned.
- `supplier_http_captures.evidence_ref` keeps pointing to a pruned file; the SHA-256 stays in
  the database. Only a resume of that job reads the file, and such a resume is not allowed.

## Supplier files and feeds (supply channels, since migration 029)

`SUPPLY_CHANNELS_STORAGE_DIR/<channel id>/<sha256>.<xlsx|csv|xml>` holds each received version of a supplier file or feed.

- Files: 90 days after they were received (`supply_channels.source_files.fetched_at`). The loop deletes the file, sets `path` to NULL and
  `path_purged_at`. The SHA-256, size, status, row counts and the parsed rows in `offers` stay indefinitely.
- A file with the same bytes as a newer version still inside the window is kept until that version leaves the window.
- Versions that wait for a person (`PENDING`, `PROCESSING`) are never deleted. A version that waits longer than 90 days loses its file;
  the operator must ask for a new one.
- `supply_channels.source_files`, `file_profiles` (immutable) and `fx_rates`: keep indefinitely, they are small and are the origin of observations.
- `offer_commercial_observations` with a file origin follow the commercial-history rule above (at least 5 years). The row is written only when
  the commercial data of a card changes, not on every file.
- `publisher.mcp_clients` (migration 028, stage E1): the SHA-256 of a token, the scopes and the last call time. No token and no request text is stored. A disabled client row stays as history; the matching service user is inactive and has no password.
- MCP call log: one line per call in the container log (client name, tool name, error code; never the arguments, never a token or a supplier URL). The container log rotates at 5 × 10 MB.
- `publisher.apply_log` (migration 028): append-only, never purged by the application; the retention period is an owner decision (ТЗ 12.4, проверить).
- Photos of the publisher (ТЗ 8.6): incoming 30 days after publication, `before` copies 180 days. Not used in this release.

## Never retain by default

- Full unchanged HTML snapshots for every daily crawl.
- Image/document bodies at onboarding stage.
- Sensitive authentication/session data; Partner-ST audit is unauthenticated.

## Purge safety

Purge jobs operate by bounded date partitions/batches, never cascade-delete current catalog entities, and must preserve rows referenced by change/feed/error investigations. Retention values should be supplier/global configuration and reviewed before production.
