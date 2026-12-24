"""Snapshot runs and the registry write (tables of migrations 006 and 008).

The run row keeps the stage, the progress and the difference in ``metadata``.  The rows themselves wait in a
gzip JSONL file.  ``apply_rows`` is one transaction: on any error the old catalog stays as it was.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from itertools import islice
from pathlib import Path
from typing import Iterable, Iterator

from .registry import SITE

READING, READY, BLOCKED, APPLYING, APPLIED = "READING", "READY", "BLOCKED", "APPLYING", "APPLIED"
FAILED, CANCELLED = "FAILED", "CANCELLED"
STATUS = {READING: "running", READY: "partial", BLOCKED: "blocked", APPLYING: "running", APPLIED: "succeeded",
          FAILED: "failed", CANCELLED: "blocked"}
STALE = "10 minutes"
JOB = "site_catalog"          # marks our rows in the shared run table
BATCH = 500
LOCK = 4810260901             # advisory lock: one refresh per database

COLUMNS = ("name", "normalized_name", "article_raw", "supplier_article_raw", "normalized_supplier_article", "brand_raw",
           "normalized_brand", "manufacturer_raw", "model_raw", "normalized_model", "category_id", "category_name",
           "category_path", "category_metadata", "properties", "product_url", "active", "raw_data", "snapshot_hash")
JSON_COLUMNS = {"category_metadata", "properties", "raw_data"}


class RefreshBusy(RuntimeError):
    pass


class RefreshRefused(RuntimeError):
    pass


class SnapshotFiles:
    """Rows of one run: ``root/<run id>.jsonl.gz``."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def path(self, run_id: int) -> Path:
        return self.root / f"{int(run_id)}.jsonl.gz"

    def write(self, run_id: int, rows: Iterable[dict]) -> str:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o750)
        path, part = self.path(run_id), self.path(run_id).with_suffix(".part")
        try:
            with gzip.open(part, "wt", encoding="utf-8", compresslevel=5) as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
        return self.digest(run_id)

    def digest(self, run_id: int) -> str:
        with self.path(run_id).open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def rows(self, run_id: int) -> Iterator[dict]:
        with gzip.open(self.path(run_id), "rt", encoding="utf-8") as handle:
            for line in handle:
                yield json.loads(line)

    def keep_only(self, run_id: int | None) -> None:
        if self.root.is_dir():
            for path in self.root.iterdir():
                if re.fullmatch(r"\d+\.jsonl\.(gz|part)", path.name) and path.name.split(".")[0] != str(run_id):
                    path.unlink(missing_ok=True)


class SiteCatalogStore:
    def __init__(self, config, connection_factory=None):
        self.config, self.connection_factory = config, connection_factory

    def _connect(self):
        import psycopg
        from universal_supplier.partner_pilot import connect_postgres
        return (self.connection_factory or connect_postgres)(self.config, autocommit=True, row_factory=psycopg.rows.dict_row)

    # -- runs ----------------------------------------------------------------------------------------------
    def _fail_stale(self, c) -> None:
        """A run whose process died keeps no heartbeat: close it, or the button stays blocked for ever."""
        c.execute(f"""UPDATE sterbrust_snapshot_runs SET status='failed',finished_at=now(),
                        metadata=metadata||jsonb_build_object('stage','{FAILED}','error','Задание прервано: сервис перезапущен.')
                      WHERE status='running' AND metadata->>'job'='{JOB}'
                        AND COALESCE((metadata->>'heartbeat_at')::timestamptz,started_at)<now()-interval '{STALE}'""")

    def start(self, trigger: str, user_id: int | None) -> int:
        with self._connect() as c, c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            self._fail_stale(c)
            if c.execute("SELECT 1 FROM sterbrust_snapshot_runs WHERE status='running' AND metadata->>'job'=%s", (JOB,)).fetchone():
                raise RefreshBusy("Каталог уже обновляется.")
            meta = {"job": JOB, "stage": READING, "trigger": trigger, "user_id": user_id}
            return c.execute("""INSERT INTO sterbrust_snapshot_runs(source_kind,source_url,metadata)
                                VALUES('rest_api_get',%s,%s::jsonb||jsonb_build_object('heartbeat_at',now())) RETURNING id""",
                             (SITE, json.dumps(meta))).fetchone()["id"]

    def beat(self, run_id: int, **values) -> bool:
        """Store progress.  False: the run was cancelled or closed, stop."""
        with self._connect() as c:
            return bool(c.execute("""UPDATE sterbrust_snapshot_runs SET metadata=metadata||%s::jsonb||jsonb_build_object('heartbeat_at',now())
                                     WHERE id=%s AND status='running' RETURNING id""",
                                  (json.dumps(values, ensure_ascii=False), run_id)).fetchone())

    def finish(self, run_id: int, stage: str, *, discovered: int | None = None, **values) -> bool:
        with self._connect() as c:
            return bool(c.execute("""UPDATE sterbrust_snapshot_runs SET status=%s,finished_at=now(),discovered_count=COALESCE(%s,discovered_count),
                                       metadata=metadata||%s::jsonb WHERE id=%s AND status='running' RETURNING id""",
                                  (STATUS[stage], discovered, json.dumps({"stage": stage, **values}, ensure_ascii=False), run_id)).fetchone())

    def cancel(self, run_id: int) -> bool:
        """Stop a read, or drop a snapshot nobody applied.  A write in progress is never cut."""
        with self._connect() as c:
            return bool(c.execute("""UPDATE sterbrust_snapshot_runs SET status='blocked',finished_at=now(),
                                       metadata=metadata||jsonb_build_object('stage',%s::text)
                                     WHERE id=%s AND metadata->>'job'=%s AND metadata->>'stage' IN (%s,%s) RETURNING id""",
                                  (CANCELLED, run_id, JOB, READING, READY)).fetchone())

    def runs(self, limit: int = 10) -> list[dict]:
        with self._connect() as c, c.transaction():
            self._fail_stale(c)
            return c.execute("""SELECT id,status,started_at,finished_at,discovered_count,synced_count,metadata
                                FROM sterbrust_snapshot_runs WHERE metadata->>'job'=%s ORDER BY id DESC LIMIT %s""", (JOB, limit)).fetchall()

    def run(self, run_id: int) -> dict | None:
        with self._connect() as c:
            return c.execute("SELECT id,status,metadata FROM sterbrust_snapshot_runs WHERE id=%s AND metadata->>'job'=%s", (run_id, JOB)).fetchone()

    def note(self, run_id: int, **values) -> None:
        with self._connect() as c:
            c.execute("UPDATE sterbrust_snapshot_runs SET metadata=metadata||%s::jsonb WHERE id=%s", (json.dumps(values, ensure_ascii=False), run_id))

    def started_today(self, trigger: str) -> bool:
        with self._connect() as c:
            return bool(c.execute("""SELECT 1 FROM sterbrust_snapshot_runs WHERE metadata->>'job'=%s AND metadata->>'trigger'=%s
                                       AND (started_at AT TIME ZONE 'Europe/Moscow')::date=(now() AT TIME ZONE 'Europe/Moscow')::date""",
                                  (JOB, trigger)).fetchone())

    def summary(self) -> dict:
        with self._connect() as c:
            return c.execute("""SELECT count(*) total,count(*) FILTER (WHERE active IS DISTINCT FROM false) active,
                                  max(last_synced_at) synced_at FROM sterbrust_products""").fetchone()

    # -- registry ------------------------------------------------------------------------------------------
    @staticmethod
    def _current(c) -> dict[str, dict]:
        return {row["sterbrust_product_id"]: row for row in c.execute("""SELECT sterbrust_product_id,name,article_raw,brand_raw,model_raw,
                    category_path,active,snapshot_hash FROM sterbrust_products""")}

    def current(self) -> tuple[dict[str, dict], dict[str, int]]:
        with self._connect() as c:
            links = c.execute("""SELECT sb.sterbrust_product_id id,count(*) n FROM source_products sp
                                 JOIN sterbrust_products sb ON sb.catalog_product_id=sp.catalog_product_id
                                 WHERE sp.active GROUP BY 1""").fetchall()
            return self._current(c), {row["id"]: row["n"] for row in links}

    def begin_apply(self, run_id: int, max_age_hours: int) -> dict:
        """READY -> APPLYING.  Refuses an old snapshot, or one older than what is already loaded."""
        with self._connect() as c, c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            self._fail_stale(c)
            row = c.execute("""SELECT r.metadata,r.started_at<now()-make_interval(hours=>%s) AS old,
                                 EXISTS(SELECT 1 FROM sterbrust_snapshot_runs n WHERE n.id>r.id AND n.status='succeeded') AS superseded,
                                 EXISTS(SELECT 1 FROM sterbrust_snapshot_runs n WHERE n.status='running' AND n.metadata->>'job'=%s) AS busy
                               FROM sterbrust_snapshot_runs r WHERE r.id=%s AND r.metadata->>'job'=%s FOR UPDATE OF r""",
                            (max_age_hours, JOB, run_id, JOB)).fetchone()
            if row is None or row["metadata"]["stage"] != READY:
                raise RefreshRefused("Этот снимок нельзя загрузить: он уже загружен, отменён или не готов.")
            if row["busy"]:
                raise RefreshBusy("Каталог уже обновляется.")
            if row["old"] or row["superseded"]:
                raise RefreshRefused("Снимок устарел. Прочитайте каталог заново.")
            c.execute("""UPDATE sterbrust_snapshot_runs SET status='running',finished_at=NULL,
                           metadata=metadata||jsonb_build_object('stage',%s::text,'heartbeat_at',now()) WHERE id=%s""", (APPLYING, run_id))
            return row["metadata"]

    def apply_rows(self, run_id: int, rows: Iterable[dict], expected: int, progress=lambda done: None) -> dict:
        assignments = ",".join(f"{name}=EXCLUDED.{name}" for name in COLUMNS if name != "product_url")
        record = ",".join(f"{name} {'jsonb' if name in JSON_COLUMNS else 'boolean' if name == 'active' else 'text'}" for name in COLUMNS)
        upsert = f"""INSERT INTO sterbrust_products AS old (sterbrust_product_id,{','.join(COLUMNS)},first_seen_at,last_seen_at,last_synced_at)
            SELECT sterbrust_product_id,{','.join(COLUMNS)},%(at)s,%(at)s,%(at)s
            FROM jsonb_to_recordset(%(rows)s::jsonb) AS r(sterbrust_product_id text,{record})
            ON CONFLICT (sterbrust_product_id) DO UPDATE SET {assignments},
              product_url=CASE WHEN EXCLUDED.product_url=%(root)s THEN old.product_url ELSE EXCLUDED.product_url END,
              last_seen_at=GREATEST(old.last_seen_at,EXCLUDED.last_seen_at),last_synced_at=EXCLUDED.last_synced_at,updated_at=now()"""
        counts = {"written": 0, "unchanged": 0, "gone": 0, "created": 0}  # gone: absent from the site
        iterator = iter(rows)
        with self._connect() as c, c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            at = c.execute("SELECT started_at FROM sterbrust_snapshot_runs WHERE id=%s", (run_id,)).fetchone()["started_at"]
            current, seen = self._current(c), set()
            lost = []
            while batch := list(islice(iterator, BATCH)):
                changed, same = [], []
                for row in batch:
                    key = row["sterbrust_product_id"]
                    if key in seen:
                        raise ValueError(f"SITE_DUPLICATE_PRODUCT:{key}")
                    seen.add(key)
                    old = current.get(key)
                    if old and old["active"] is not False and not row["active"]:
                        lost.append(key)
                    if old and old["snapshot_hash"] == row["snapshot_hash"] and old["active"] == row["active"]:
                        same.append(key)
                    else:
                        changed.append(row)
                if same:
                    c.execute("""UPDATE sterbrust_products SET last_seen_at=GREATEST(last_seen_at,%s),last_synced_at=%s
                                 WHERE sterbrust_product_id=ANY(%s)""", (at, at, same))
                if changed:
                    body = json.dumps([{k: v for k, v in row.items() if k != "identifiers"} for row in changed], ensure_ascii=False)
                    c.execute(upsert, {"rows": body, "at": at, "root": SITE + "/"})
                    self._identifiers(c, changed, at)
                counts["written"] += len(changed)
                counts["unchanged"] += len(same)
                progress(len(seen))
            if len(seen) != expected:
                raise ValueError(f"SNAPSHOT_ROWS:{len(seen)}!={expected}")
            gone = [key for key, old in current.items() if key not in seen and old["active"] is not False]
            c.execute("UPDATE sterbrust_products SET active=false,updated_at=now() WHERE sterbrust_product_id=ANY(%s)", (gone,))
            counts["gone"] = len(gone)
            counts["created"] = self._bootstrap(c)
            counts["identifiers"] = c.execute("SELECT count(*) n FROM sterbrust_product_supplier_identifiers WHERE active").fetchone()["n"]
            # The result is part of the same transaction: the catalog cannot be new while the run says otherwise.
            if not c.execute("""UPDATE sterbrust_snapshot_runs SET status='succeeded',finished_at=now(),synced_count=%s,
                                  metadata=metadata||jsonb_build_object('stage',%s::text,'applied',%s::jsonb,'applied_at',now())
                                WHERE id=%s AND status='running' RETURNING id""", (len(seen), APPLIED, json.dumps(counts), run_id)).fetchone():
                raise RefreshRefused("Задание закрыто во время загрузки.")
            linked = c.execute("""SELECT s.code,sp.external_id FROM source_products sp JOIN suppliers s ON s.id=sp.supplier_id
                                  JOIN sterbrust_products sb ON sb.catalog_product_id=sp.catalog_product_id
                                  WHERE sp.active AND sb.sterbrust_product_id=ANY(%s) ORDER BY 1,2""", (gone + lost,)).fetchall()
        sources: dict[str, list[str]] = {}
        for row in linked:
            sources.setdefault(row["code"], []).append(row["external_id"])
        return {"counts": counts, "lost_links": sources}

    @staticmethod
    def _identifiers(c, rows: list[dict], at) -> None:
        """Supplier articles of the changed cards.  A value the card lost is switched off, not deleted."""
        found = {}
        for row in rows:
            for item in row["identifiers"]:
                key = (row["sterbrust_product_id"], item["property_id"], item["normalized_value"])
                found.setdefault(key, {"sterbrust_product_id": row["sterbrust_product_id"], **item})
        params = {"ids": [row["sterbrust_product_id"] for row in rows], "at": at, "rows": json.dumps(list(found.values()), ensure_ascii=False)}
        record = "r(sterbrust_product_id text,supplier_code text,property_id bigint,property_code text,raw_value text,normalized_value text)"
        c.execute(f"""UPDATE sterbrust_product_supplier_identifiers i SET active=false,updated_at=now()
                      WHERE i.active AND i.sterbrust_product_id=ANY(%(ids)s) AND NOT EXISTS (
                        SELECT 1 FROM jsonb_to_recordset(%(rows)s::jsonb) AS {record} WHERE r.sterbrust_product_id=i.sterbrust_product_id
                          AND r.property_id=i.property_id AND r.normalized_value=i.normalized_value)""", params)
        if found:
            c.execute(f"""INSERT INTO sterbrust_product_supplier_identifiers AS old (sterbrust_product_id,catalog_product_id,supplier_id,
                            supplier_code,property_id,property_code,raw_value,normalized_value,first_seen_at,last_seen_at)
                          SELECT r.sterbrust_product_id,p.catalog_product_id,s.id,r.supplier_code,r.property_id,r.property_code,r.raw_value,
                            r.normalized_value,%(at)s,%(at)s
                          FROM jsonb_to_recordset(%(rows)s::jsonb) AS {record}
                          JOIN sterbrust_products p ON p.sterbrust_product_id=r.sterbrust_product_id
                          LEFT JOIN suppliers s ON s.code=r.supplier_code
                          ON CONFLICT (sterbrust_product_id,property_id,normalized_value) DO UPDATE SET active=true,raw_value=EXCLUDED.raw_value,
                            supplier_code=EXCLUDED.supplier_code,supplier_id=EXCLUDED.supplier_id,property_code=EXCLUDED.property_code,
                            catalog_product_id=EXCLUDED.catalog_product_id,last_seen_at=GREATEST(old.last_seen_at,EXCLUDED.last_seen_at),
                            updated_at=now()""", params)

    @staticmethod
    def _bootstrap(c) -> int:
        """One canonical product per new card, as scripts/bootstrap_sterbrust_catalog.sql does."""
        c.execute("""INSERT INTO catalog_products(name,normalized_data)
                     SELECT sp.name,jsonb_build_object('bootstrap_source','sterbrust','sterbrust_product_id',sp.sterbrust_product_id)
                     FROM sterbrust_products sp WHERE sp.catalog_product_id IS NULL AND NOT EXISTS (
                       SELECT 1 FROM catalog_products cp WHERE cp.normalized_data->>'bootstrap_source'='sterbrust'
                         AND cp.normalized_data->>'sterbrust_product_id'=sp.sterbrust_product_id)""")
        linked = [r["sterbrust_product_id"] for r in c.execute("""UPDATE sterbrust_products sp SET catalog_product_id=cp.id,updated_at=now()
                     FROM catalog_products cp WHERE sp.catalog_product_id IS NULL AND cp.normalized_data->>'bootstrap_source'='sterbrust'
                       AND cp.normalized_data->>'sterbrust_product_id'=sp.sterbrust_product_id RETURNING sp.sterbrust_product_id""")]
        c.execute("""INSERT INTO catalog_product_identifiers(catalog_product_id,identifier_type,normalized_value,raw_value,source_kind,
                       source_record_id,reliability)
                     SELECT catalog_product_id,'sterbrust_id',sterbrust_product_id,sterbrust_product_id,'sterbrust_registry',
                       sterbrust_product_id,'supporting' FROM sterbrust_products WHERE sterbrust_product_id=ANY(%s) ON CONFLICT DO NOTHING""", (linked,))
        c.execute("""UPDATE sterbrust_product_supplier_identifiers i SET catalog_product_id=p.catalog_product_id,updated_at=now()
                     FROM sterbrust_products p WHERE p.sterbrust_product_id=i.sterbrust_product_id AND i.sterbrust_product_id=ANY(%s)""", (linked,))
        if c.execute("SELECT 1 FROM sterbrust_products WHERE catalog_product_id IS NULL LIMIT 1").fetchone():
            raise ValueError("canonical bootstrap incomplete")
        return len(linked)
