# Server installation — read this first

**Do not follow the old instructions that used to be in this file.**

The current server topology is `compose.release.yml` plus PostgreSQL 17.11 as a
separate host service (deployment contract mode). The installation, update and
rollback steps are in
[docs/unified-rc/RELEASE_20261116.md](docs/unified-rc/RELEASE_20261116.md),
section "Linux deployment contract".

## Why `docker-compose.server.yml` is dangerous

`docker-compose.server.yml` is the FINAL RC topology of 2026-10-02. It starts
its own PostgreSQL container on the Docker volume
`universal_supplier_server_pgdata` (default name, set by `SERVER_PGDATA_VOLUME`).

A server that moved from that topology to contract mode can still keep its
database files on the same volume, now used by the host PostgreSQL service.
If you start `docker-compose.server.yml` there, a second PostgreSQL opens the
same data directory. This can corrupt the live database.

Before you run any Compose command on a server:

1. Check which Compose project owns the running services: `docker compose ls`.
2. Check which service uses the data volume:
   `docker ps --filter volume=universal_supplier_server_pgdata`.
3. Use only `compose.release.yml` and the files that the server's own runbook
   names. Never run `docker compose -f docker-compose.server.yml up`.

The file is kept because tests and the general `Dockerfile` still read it.

## Old instructions

The previous text of this file is in
[docs/history/README_SERVER_FINAL_RC_20261002.md](docs/history/README_SERVER_FINAL_RC_20261002.md).
It is historical and is not an installation guide.
