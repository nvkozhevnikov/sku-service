"""Persistence for price-list profiles, runs and files (migration 027).

Two implementations with one interface: PostgreSQL for the service and an
in-memory store for tests and local previews.  Files are written by
``FileStorage`` outside the web root; the database keeps their SHA-256.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .merge import MergedRow, SupplierItem
from .profile import PriceProfile

STALE_RUNNING = timedelta(minutes=30)
FILE_KINDS = {"source": "xlsx", "summary": "xlsx", "kda": "xlsx", "site_snapshot": "json"}
TERMINAL = {"READY", "BLOCKED", "FETCH_FAILED", "FAILED"}


class ProfileBusy(RuntimeError):
    pass


class FileStorage:
    """Run files under ``root/<run_id>/<kind>.<ext>``; names are generated, never user input."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    @staticmethod
    def storage_name(run_id: int, kind: str) -> str:
        if kind not in FILE_KINDS or not isinstance(run_id, int) or run_id <= 0:
            raise ValueError("bad file kind or run id")
        return f"{run_id}/{kind}.{FILE_KINDS[kind]}"

    def write(self, run_id: int, kind: str, body: bytes) -> tuple[str, str, int]:
        name = self.storage_name(run_id, kind)
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if path.exists():
            raise FileExistsError(name)  # run files are immutable
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o640)
            os.link(tmp, path)  # fails if the target appeared meanwhile
        finally:
            os.unlink(tmp)
        return name, hashlib.sha256(body).hexdigest(), len(body)

    def read(self, storage_name: str, sha256: str) -> bytes:
        if not re.fullmatch(r"[0-9]+/[a-z_]+\.(xlsx|json)", storage_name or ""):
            raise ValueError("bad storage name")
        path = (self.root / storage_name).resolve()
        if self.root.resolve() not in path.parents or path.is_symlink():
            raise ValueError("path outside storage")
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != sha256:
            raise ValueError("file checksum mismatch")
        return body


def _row_record(row: MergedRow) -> dict:
    record, target = row.record, row.target
    return {
        "article_key": row.key, "article": row.article, "status": row.status,
        "target_kind": target.kind if target else None, "target_id": target.id if target else None,
        "parent_id": target.parent_id if target else None,
        "source_places": "; ".join(f"{r.sheet}:{r.row}" for r in record.rows) if record else "",
        "price_source": record.price if record else None, "price_exact": row.price_exact, "price_rub": row.price_rub,
        "site_price": target.price if target else None, "change_ratio": row.change_ratio,
        "reserve": record.reserve if record else None, "kimry": record.kimry if record else None,
        "missing_runs": row.missing_runs, "reasons": list(dict.fromkeys(row.reasons)),
        "warnings": list(dict.fromkeys(row.warnings)),
    }


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


@dataclass
class RunStart:
    run_id: int
    version_id: int
    profile: PriceProfile


class InMemoryPriceListStore:
    def __init__(self, suppliers: dict[str, int] | None = None, supplier_items: dict[str, list[SupplierItem]] | None = None):
        self.suppliers = suppliers or {"kami": 1}
        self._supplier_items = supplier_items or {}
        self.profiles_by_code: dict[str, dict] = {}
        self.versions: dict[int, dict] = {}
        self.runs_by_id: dict[int, dict] = {}
        self.files: dict[tuple[int, str], dict] = {}
        self.rows: dict[int, list[dict]] = {}
        self._ids = {"profile": 0, "version": 0, "run": 0}
        self.audit_events: list[tuple] = []

    def _next(self, name):
        self._ids[name] += 1
        return self._ids[name]

    def ensure_profile(self, profile: PriceProfile, source_kind: str, source_ref: str) -> int | None:
        if profile.supplier_code not in self.suppliers:
            return None
        if profile.code not in self.profiles_by_code:
            pid = self._next("profile")
            self.profiles_by_code[profile.code] = {"id": pid, "code": profile.code, "supplier_id": self.suppliers[profile.supplier_code],
                                                   "supplier_code": profile.supplier_code, "source_kind": source_kind,
                                                   "source_ref": source_ref, "current_version_id": None}
            self.save_version(pid, profile, None, "создан по умолчанию")
        return self.profiles_by_code[profile.code]["id"]

    def save_version(self, profile_id: int, profile: PriceProfile, user_id, reason: str) -> int:
        row = next(p for p in self.profiles_by_code.values() if p["id"] == profile_id)
        digest = profile.digest()
        for vid, version in self.versions.items():
            if version["profile_id"] == profile_id and version["config_sha256"] == digest:
                row["current_version_id"] = vid
                return vid
        vid = self._next("version")
        self.versions[vid] = {"id": vid, "profile_id": profile_id, "config": profile.as_dict(), "config_sha256": digest,
                              "created_by": user_id, "reason": reason, "created_at": datetime.now(timezone.utc)}
        row["current_version_id"] = vid
        return vid

    def profile(self, code: str) -> dict | None:
        row = self.profiles_by_code.get(code)
        if not row:
            return None
        version = self.versions[row["current_version_id"]]
        return {**row, "config": version["config"], "config_sha256": version["config_sha256"]}

    def profiles(self) -> list[dict]:
        return [self.profile(code) for code in sorted(self.profiles_by_code)]

    def version(self, version_id: int) -> dict:
        return self.versions[version_id]

    def start_run(self, profile_id: int, trigger: str, user_id, run_date, parent_run_id=None, now=None) -> RunStart:
        now = now or datetime.now(timezone.utc)
        for run in self.runs_by_id.values():
            if run["profile_id"] == profile_id and run["status"] == "RUNNING":
                if now - run["started_at"] > STALE_RUNNING:
                    run.update(status="FAILED", finished_at=now, error_code="STALE_RUNNING")
                else:
                    raise ProfileBusy("Профиль занят")
        profile_row = next(p for p in self.profiles_by_code.values() if p["id"] == profile_id)
        vid = profile_row["current_version_id"]
        rid = self._next("run")
        self.runs_by_id[rid] = {"id": rid, "profile_id": profile_id, "profile_version_id": vid, "parent_run_id": parent_run_id,
                                "trigger": trigger, "status": "RUNNING", "started_by": user_id, "run_date": run_date,
                                "started_at": now, "finished_at": None, "source_name": None, "source_sha256": None, "fx": None,
                                "summary": {}, "blockers": [], "warnings": [], "missing_runs": {}, "kda_content_sha256": None,
                                "error_code": None, "error_detail": None}
        return RunStart(rid, vid, PriceProfile.from_dict(self.versions[vid]["config"]))

    def finish_run(self, run_id: int, status: str, **fields) -> None:
        if status not in TERMINAL:
            raise ValueError(status)
        run = self.runs_by_id[run_id]
        run.update(fields, status=status, finished_at=datetime.now(timezone.utc))

    def set_source(self, run_id: int, name: str, sha256: str) -> None:
        self.runs_by_id[run_id].update(source_name=name, source_sha256=sha256)

    def add_file(self, run_id, kind, filename, storage_name, sha256, size) -> None:
        if (run_id, kind) in self.files:
            raise FileExistsError(kind)
        self.files[(run_id, kind)] = {"run_id": run_id, "kind": kind, "filename": filename, "storage_name": storage_name,
                                      "sha256": sha256, "size_bytes": size}

    def add_rows(self, run_id: int, rows: list[MergedRow]) -> None:
        self.rows[run_id] = [_row_record(row) for row in rows]

    def run(self, run_id: int) -> dict | None:
        run = self.runs_by_id.get(run_id)
        return dict(run) if run else None

    def runs(self, profile_id: int, limit: int = 50) -> list[dict]:
        rows = [r for r in self.runs_by_id.values() if r["profile_id"] == profile_id]
        return [dict(r) for r in sorted(rows, key=lambda r: -r["id"])[:limit]]

    def run_files(self, run_id: int) -> dict[str, dict]:
        return {kind: dict(row) for (rid, kind), row in self.files.items() if rid == run_id}

    def last_with_status(self, profile_id: int, statuses: tuple[str, ...]) -> dict | None:
        rows = [r for r in self.runs_by_id.values() if r["profile_id"] == profile_id and r["status"] in statuses]
        return dict(max(rows, key=lambda r: r["id"])) if rows else None

    def supplier_items(self, supplier_code: str) -> list[SupplierItem]:
        return list(self._supplier_items.get(supplier_code, []))

    def run_rows(self, run_id: int, limit: int = 1000) -> list[dict]:
        return [dict(r) for r in self.rows.get(run_id, [])][:limit]

    def has_run(self, profile_id: int, trigger: str, run_date) -> bool:
        return any(r["profile_id"] == profile_id and r["trigger"] == trigger and r["run_date"] == run_date
                   for r in self.runs_by_id.values())

    def audit(self, user_id, action, entity_id, after) -> None:
        self.audit_events.append((user_id, action, entity_id, after))


class PostgresPriceListStore:
    def __init__(self, config, *, connection_factory=None):
        self.config = config
        self.connection_factory = connection_factory

    def _connect(self):
        import psycopg
        from universal_supplier.partner_pilot import connect_postgres
        return (self.connection_factory or connect_postgres)(self.config, autocommit=True, row_factory=psycopg.rows.dict_row)

    def ensure_profile(self, profile: PriceProfile, source_kind: str, source_ref: str) -> int | None:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM suppliers WHERE code=%s", (profile.supplier_code,))
            supplier = q.fetchone()
            if not supplier:
                return None
            q.execute("""INSERT INTO price_profiles(code,supplier_id,source_kind,source_ref) VALUES (%s,%s,%s,%s)
                         ON CONFLICT (code) DO NOTHING RETURNING id""", (profile.code, supplier["id"], source_kind, source_ref))
            created = q.fetchone()
            if not created:
                q.execute("SELECT id FROM price_profiles WHERE code=%s", (profile.code,))
                return int(q.fetchone()["id"])
            self._save_version(q, int(created["id"]), profile, None, "создан по умолчанию")
            return int(created["id"])

    @staticmethod
    def _save_version(q, profile_id, profile: PriceProfile, user_id, reason) -> int:
        q.execute("""INSERT INTO price_profile_versions(profile_id,config,config_sha256,created_by,reason)
                     VALUES (%s,%s::jsonb,%s,%s,%s) ON CONFLICT (profile_id,config_sha256) DO NOTHING RETURNING id""",
                  (profile_id, _json(profile.as_dict()), profile.digest(), user_id, reason))
        row = q.fetchone()
        if not row:
            q.execute("SELECT id FROM price_profile_versions WHERE profile_id=%s AND config_sha256=%s", (profile_id, profile.digest()))
            row = q.fetchone()
        q.execute("UPDATE price_profiles SET current_version_id=%s, updated_at=now() WHERE id=%s", (row["id"], profile_id))
        return int(row["id"])

    def save_version(self, profile_id: int, profile: PriceProfile, user_id, reason: str) -> int:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            return self._save_version(q, profile_id, profile, user_id, reason)

    _PROFILE_SQL = """SELECT p.id,p.code,p.supplier_id,s.code AS supplier_code,p.source_kind,p.source_ref,p.current_version_id,
                             v.config,v.config_sha256
                      FROM price_profiles p JOIN suppliers s ON s.id=p.supplier_id
                      JOIN price_profile_versions v ON v.id=p.current_version_id"""

    def profile(self, code: str) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute(self._PROFILE_SQL + " WHERE p.code=%s", (code,))
            return q.fetchone()

    def profiles(self) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute(self._PROFILE_SQL + " ORDER BY p.code")
            return list(q.fetchall())

    def version(self, version_id: int) -> dict:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_profile_versions WHERE id=%s", (version_id,))
            return q.fetchone()

    def start_run(self, profile_id: int, trigger: str, user_id, run_date, parent_run_id=None, now=None) -> RunStart:
        import psycopg
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM price_profiles WHERE id=%s FOR UPDATE", (profile_id,))
            q.execute("""UPDATE price_runs SET status='FAILED', finished_at=now(), error_code='STALE_RUNNING'
                         WHERE profile_id=%s AND status='RUNNING' AND started_at < now() - %s::interval""",
                      (profile_id, f"{int(STALE_RUNNING.total_seconds())} seconds"))
            q.execute("SELECT current_version_id FROM price_profiles WHERE id=%s", (profile_id,))
            vid = int(q.fetchone()["current_version_id"])
            try:
                with c.transaction():
                    q.execute("""INSERT INTO price_runs(profile_id,profile_version_id,parent_run_id,trigger,status,started_by,run_date)
                                 VALUES (%s,%s,%s,%s,'RUNNING',%s,%s) RETURNING id""",
                              (profile_id, vid, parent_run_id, trigger, user_id, run_date))
                    rid = int(q.fetchone()["id"])
            except psycopg.errors.UniqueViolation:
                raise ProfileBusy("Профиль занят") from None
            q.execute("SELECT config FROM price_profile_versions WHERE id=%s", (vid,))
            config = q.fetchone()["config"]
        return RunStart(rid, vid, PriceProfile.from_dict(config))

    def finish_run(self, run_id: int, status: str, **fields) -> None:
        if status not in TERMINAL:
            raise ValueError(status)
        allowed = {"fx", "summary", "blockers", "warnings", "missing_runs", "kda_content_sha256", "error_code", "error_detail"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown run fields {unknown}")
        sets, values = ["status=%s", "finished_at=now()"], [status]
        for key, value in fields.items():
            if key in {"fx", "summary", "blockers", "warnings", "missing_runs"}:
                sets.append(f"{key}=%s::jsonb")
                values.append(_json(value))
            else:
                sets.append(f"{key}=%s")
                values.append(value)
        with self._connect() as c, c.cursor() as q:
            q.execute(f"UPDATE price_runs SET {', '.join(sets)} WHERE id=%s AND status='RUNNING'", (*values, run_id))
            if q.rowcount != 1:
                raise RuntimeError("run is not running")

    def set_source(self, run_id: int, name: str, sha256: str) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE price_runs SET source_name=%s, source_sha256=%s WHERE id=%s", (name[:200], sha256, run_id))

    def add_file(self, run_id, kind, filename, storage_name, sha256, size) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO price_run_files(run_id,kind,filename,storage_name,sha256,size_bytes)
                         VALUES (%s,%s,%s,%s,%s,%s)""", (run_id, kind, filename, storage_name, sha256, size))

    def add_rows(self, run_id: int, rows: list[MergedRow]) -> None:
        records = [_row_record(row) for row in rows]
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.executemany("""INSERT INTO price_run_rows(run_id,article_key,article,status,target_kind,target_id,parent_id,
                                 source_places,price_source,price_exact,price_rub,site_price,change_ratio,reserve,kimry,
                                 missing_runs,reasons,warnings)
                             VALUES (%(run_id)s,%(article_key)s,%(article)s,%(status)s,%(target_kind)s,%(target_id)s,%(parent_id)s,
                                 %(source_places)s,%(price_source)s,%(price_exact)s,%(price_rub)s,%(site_price)s,%(change_ratio)s,
                                 %(reserve)s,%(kimry)s,%(missing_runs)s,%(reasons)s::jsonb,%(warnings)s::jsonb)""",
                          [{**r, "run_id": run_id, "reasons": _json(r["reasons"]), "warnings": _json(r["warnings"])} for r in records])

    def run(self, run_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_runs WHERE id=%s", (run_id,))
            return q.fetchone()

    def runs(self, profile_id: int, limit: int = 50) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_runs WHERE profile_id=%s ORDER BY id DESC LIMIT %s", (profile_id, limit))
            return list(q.fetchall())

    def run_files(self, run_id: int) -> dict[str, dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_run_files WHERE run_id=%s", (run_id,))
            return {row["kind"]: row for row in q.fetchall()}

    def last_with_status(self, profile_id: int, statuses: tuple[str, ...]) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_runs WHERE profile_id=%s AND status = ANY(%s) ORDER BY id DESC LIMIT 1",
                      (profile_id, list(statuses)))
            return q.fetchone()

    def run_rows(self, run_id: int, limit: int = 1000) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_run_rows WHERE run_id=%s ORDER BY id LIMIT %s", (run_id, limit))
            return list(q.fetchall())

    def has_run(self, profile_id: int, trigger: str, run_date) -> bool:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT 1 FROM price_runs WHERE profile_id=%s AND trigger=%s AND run_date=%s LIMIT 1",
                      (profile_id, trigger, run_date))
            return q.fetchone() is not None

    def supplier_items(self, supplier_code: str) -> list[SupplierItem]:
        """Source «К»: active supplier-site cards from the SKU parse (read only)."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""
                SELECT sp.id, sp.name, COALESCE(sp.canonical_url, sp.source_url) AS url, sp.sku,
                       sp.raw_data->'visible_supplier_codes' AS codes,
                       -- offers.active is always false in contract mode (rc_catalog_refresh), so the current
                       -- supplier-site price is the RUB price of the card's latest crawl, at most 30 days old.
                       ARRAY(SELECT DISTINCT o.price FROM offers o
                              WHERE o.source_product_id=sp.id AND o.currency='RUB' AND o.price > 0
                                AND o.last_seen_at > now() - interval '30 days'
                                AND o.last_seen_at = (SELECT max(o2.last_seen_at) FROM offers o2
                                                      WHERE o2.source_product_id=sp.id)) AS prices,
                       ARRAY(SELECT sb.sterbrust_product_id FROM sterbrust_products sb
                              WHERE sp.catalog_product_id IS NOT NULL AND sb.catalog_product_id=sp.catalog_product_id) AS site_ids
                FROM source_products sp JOIN suppliers s ON s.id=sp.supplier_id
                WHERE s.code=%s AND sp.active""", (supplier_code,))
            items = []
            for row in q.fetchall():
                codes = row["codes"] if isinstance(row["codes"], list) else []
                codes = [str(code).strip() for code in codes if str(code).strip()] or ([row["sku"]] if row["sku"] else [])
                if not codes:
                    continue
                prices = [Decimal(str(p)) for p in row["prices"] or []]
                site_ids = tuple(int(x) for x in row["site_ids"] or [] if str(x).isdigit())
                items.append(SupplierItem(int(row["id"]), tuple(codes), row["name"] or "", row["url"] or "",
                                          prices[0] if len(prices) == 1 else None, site_ids))
            return items

    def audit(self, user_id, action, entity_id, after) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO audit_events(user_id,action,entity_type,entity_id,before_state,after_state)
                         VALUES (%s,%s,'price_run',%s,NULL,%s::jsonb)""", (user_id, action, str(entity_id), _json(after)))
