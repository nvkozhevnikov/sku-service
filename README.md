# Universal Supplier

Internal control plane for supplier and competitor data. It collects supplier
catalogs, matches source products to the canonical catalog, keeps an operator
review queue, monitors competitors and hosts Content Studio. It never writes to
Sterbrust or ESOL.

> STERBRUST IMPORT DISABLED — IMPORT CONTRACT NOT PROVEN.
> Universal Supplier Stage 6 remains `BLOCKED_IMPORT_CONTRACT_EVIDENCE`;
> Stage 7 (import) is not started.

## Where to read

| Question | Document |
|---|---|
| What is true now | [CURRENT_STATE.md](CURRENT_STATE.md) |
| How the system is built | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Why it is built that way | [ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md) |
| Server installation and update | [docs/unified-rc/RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md), section "Linux deployment contract" |
| Database restore | [docs/unified-rc/RESTORE_GUIDE.md](docs/unified-rc/RESTORE_GUIDE.md) |
| One-click supplier collection | [docs/unified-rc/MANUAL_COLLECTION.md](docs/unified-rc/MANUAL_COLLECTION.md) |
| Rules for changes and approvals | [WORKING_RULES.md](WORKING_RULES.md), [QUALITY_GATES.md](QUALITY_GATES.md) |
| Where everything else is | [PROJECT_INDEX.md](PROJECT_INDEX.md) |
| Old notes (Stage 6D–6E, FINAL RC server) | [docs/history/](docs/history/) |

## Ветки и публикация

`develop` — рабочая ветка для разработки и проверок. `production` — конечная
ветка релиза. Публикация на GitHub выполняется только по прямому указанию
оператора. Для изменений `production` и развёртывания требуется отдельное
разрешение.

## Development

Python 3.12. The test suite uses fixtures and fakes; it makes no supplier HTTP
requests. Tests that need a real PostgreSQL skip when none is configured.

```sh
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

Run the suite serially: some tests are parametrized by timestamps and break
under `pytest -n`. CI (`.github/workflows/tests.yml`) runs it on Ubuntu and Windows
and also applies the migrations to a scratch PostgreSQL.

Any change to `*.py` under `universal_supplier/` or `sterbrust_matching/`
changes the engine fingerprint. Saved source approvals and pending manual jobs
then stop matching the code; see "Code identity" in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Server deployment

The server uses `compose.release.yml` with PostgreSQL 17.11 as a separate host
service, not inside Compose. Follow the deployment contract in
[RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md).

Do not use `docker-compose.server.yml` on a server. It is the older FINAL RC
topology with its own PostgreSQL container; see the warning in
[README_SERVER.md](README_SERVER.md).

`docker-compose.yml` is the historical local Windows setup. Its instructions are
in [docs/history/README_STAGE6E.md](docs/history/README_STAGE6E.md).
