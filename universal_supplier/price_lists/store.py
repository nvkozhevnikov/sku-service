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

from .generic import load_profile
from .merge import MergedRow, SupplierItem
from .profile import PriceProfile

STALE_RUNNING = timedelta(minutes=30)
FILE_KINDS = {"source": "xlsx", "summary": "xlsx", "kda": "xlsx", "site_snapshot": "json", "report": "xlsx"}
SOURCE_EXTENSIONS = ("xlsx", "xls", "csv", "xml", "yml")
TERMINAL = {"READY", "BLOCKED", "FETCH_FAILED", "FAILED"}
# Runs that only check a draft: they never count as «the last successful result».
TEST_TRIGGERS = ("test",)


class ProfileBusy(RuntimeError):
    pass


class BrandExists(RuntimeError):
    pass


class ProfileExists(RuntimeError):
    pass


class FileStorage:
    """Run files under ``root/<run_id>/<kind>.<ext>``; names are generated, never user input."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    @staticmethod
    def storage_name(run_id: int, kind: str, ext: str | None = None) -> str:
        if kind not in FILE_KINDS or not isinstance(run_id, int) or run_id <= 0:
            raise ValueError("bad file kind or run id")
        if ext is not None and (kind != "source" or ext not in SOURCE_EXTENSIONS):
            raise ValueError("bad source extension")
        return f"{run_id}/{kind}.{ext or FILE_KINDS[kind]}"

    def write(self, run_id: int, kind: str, body: bytes, ext: str | None = None) -> tuple[str, str, int]:
        name = self.storage_name(run_id, kind, ext)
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
        if not re.fullmatch(r"[0-9]+/[a-z_]+\.(xlsx|xls|csv|xml|yml|json)", storage_name or ""):
            raise ValueError("bad storage name")
        path = (self.root / storage_name).resolve()
        if self.root.resolve() not in path.parents or path.is_symlink():
            raise ValueError("path outside storage")
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != sha256:
            raise ValueError("file checksum mismatch")
        return body

    # shared catalog snapshots: root/snapshots/<id>/{items,meta}.json
    def write_snapshot(self, snapshot_id: int, part: str, body: bytes) -> None:
        if part not in ("items", "meta") or not isinstance(snapshot_id, int) or snapshot_id <= 0:
            raise ValueError("bad snapshot part")
        path = self.root / "snapshots" / str(snapshot_id) / f"{part}.json"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if path.exists():
            raise FileExistsError(str(path.name))
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o640)
            os.link(tmp, path)
        finally:
            os.unlink(tmp)

    def read_snapshot(self, snapshot_id: int, part: str, sha256: str) -> bytes:
        if part not in ("items", "meta") or not isinstance(snapshot_id, int) or snapshot_id <= 0:
            raise ValueError("bad snapshot part")
        path = (self.root / "snapshots" / str(snapshot_id) / f"{part}.json").resolve()
        if self.root.resolve() not in path.parents or path.is_symlink():
            raise ValueError("path outside storage")
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != sha256:
            raise ValueError("snapshot checksum mismatch")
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


# «По запросу при цене на сайте»: a view of the KAMI rows, not a status.
ON_REQUEST = "ON_REQUEST"
RUN_ROWS_WHERE = f"""run_id=%s AND (%s='' OR status=%s
    OR (%s='{ON_REQUEST}' AND status='NO_PRICE' AND coalesce(site_price,0)<>0))"""


def _statuses(status: str | tuple[str, ...] | None) -> tuple[str, ...] | None:
    return (status,) if isinstance(status, str) else status


def _generic_where(run_id: int, status: str | tuple[str, ...] | None) -> tuple[str, tuple]:
    wanted = _statuses(status)
    return ("run_id=%s", (run_id,)) if wanted is None else ("run_id=%s AND status=ANY(%s)", (run_id, list(wanted)))


class InMemoryPriceListStore:
    def __init__(self, suppliers: dict[str, int] | None = None, supplier_items: dict[str, list[SupplierItem]] | None = None):
        self.suppliers = suppliers or {"kami": 1}
        self._supplier_items = supplier_items or {}
        self.profiles_by_code: dict[str, dict] = {}
        self.versions: dict[int, dict] = {}
        self.runs_by_id: dict[int, dict] = {}
        self.files: dict[tuple[int, str], dict] = {}
        self.rows: dict[int, list[dict]] = {}
        self._ids = {"profile": 0, "version": 0, "run": 0, "brand": 0, "recipe": 0, "link": 0, "snapshot": 0}
        self.audit_events: list[tuple] = []
        self.brands_by_id: dict[int, dict] = {}
        self.recipes_by_id: dict[int, dict] = {}
        self.links_list: list[dict] = []
        self.generic_rows_by_run: dict[int, list[dict]] = {}
        self.snapshots: dict[int, dict] = {}
        self.brand_alias_map: dict[str, str] = {}  # approved alias (normalized) -> brand (normalized), as brand_aliases + brands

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
                                                   "source_ref": source_ref, "current_version_id": None,
                                                   "brand_id": None, "brand_name": None}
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
        return RunStart(rid, vid, load_profile(self.versions[vid]["config"]))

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

    def last_with_status(self, profile_id: int, statuses: tuple[str, ...], *, exclude_triggers: tuple[str, ...] = ()) -> dict | None:
        rows = [r for r in self.runs_by_id.values() if r["profile_id"] == profile_id and r["status"] in statuses
                and r["trigger"] not in exclude_triggers]
        return dict(max(rows, key=lambda r: r["id"])) if rows else None

    def supplier_items(self, supplier_code: str) -> list[SupplierItem]:
        return list(self._supplier_items.get(supplier_code, []))

    # ---- price wizard: brands, profiles, recipes, links, generic rows, snapshots
    def approved_brand_aliases(self) -> dict[str, str]:
        return dict(self.brand_alias_map)

    def brands(self) -> list[dict]:
        return sorted((dict(b) for b in self.brands_by_id.values()), key=lambda b: b["display_name"].lower())

    def brand(self, brand_id: int) -> dict | None:
        row = self.brands_by_id.get(brand_id)
        return dict(row) if row else None

    def find_brand(self, normalized_name: str) -> dict | None:
        return next((dict(b) for b in self.brands_by_id.values() if b["normalized_name"] == normalized_name), None)

    def create_brand(self, display_name: str, normalized_name: str, user_id) -> int:
        if self.find_brand(normalized_name):
            raise BrandExists(display_name)
        bid = self._next("brand")
        self.brands_by_id[bid] = {"id": bid, "display_name": display_name, "normalized_name": normalized_name,
                                  "created_by": user_id, "created_at": datetime.now(timezone.utc)}
        return bid

    def create_profile(self, profile, brand_id: int, source_kind: str, source_ref: str, user_id) -> int:
        if profile.code in self.profiles_by_code:
            raise ProfileExists(profile.code)
        pid = self._next("profile")
        brand = self.brands_by_id[brand_id]
        self.profiles_by_code[profile.code] = {"id": pid, "code": profile.code, "supplier_id": None, "supplier_code": None,
                                               "source_kind": source_kind, "source_ref": source_ref, "current_version_id": None,
                                               "brand_id": brand_id, "brand_name": brand["display_name"]}
        self.save_version(pid, profile, user_id, "создан в мастере")
        return pid

    def update_profile_source(self, code: str, source_kind: str, source_ref: str) -> None:
        self.profiles_by_code[code].update(source_kind=source_kind, source_ref=source_ref)

    def profiles_of_brand(self, brand_id: int) -> list[dict]:
        return [self.profile(code) for code in sorted(self.profiles_by_code) if self.profiles_by_code[code]["brand_id"] == brand_id]

    def recipes(self, profile_id: int) -> list[dict]:
        return sorted((dict(r) for r in self.recipes_by_id.values() if r["profile_id"] == profile_id), key=lambda r: -r["version"])

    def recipe(self, recipe_id: int) -> dict | None:
        row = self.recipes_by_id.get(recipe_id)
        return dict(row) if row else None

    def _recipe_in_state(self, profile_id: int, state: str) -> dict | None:
        rows = [r for r in self.recipes_by_id.values() if r["profile_id"] == profile_id and r["state"] == state]
        return dict(rows[0]) if rows else None

    def active_recipe(self, profile_id: int) -> dict | None:
        return self._recipe_in_state(profile_id, "ACTIVE")

    def draft_recipe(self, profile_id: int) -> dict | None:
        return self._recipe_in_state(profile_id, "DRAFT")

    def save_recipe_draft(self, profile_id: int, body: dict, sha256: str, user_id) -> dict:
        for r in self.recipes_by_id.values():
            if r["profile_id"] == profile_id and r["state"] == "DRAFT":
                r["state"] = "RETIRED"
        version = max((r["version"] for r in self.recipes_by_id.values() if r["profile_id"] == profile_id), default=0) + 1
        rid = self._next("recipe")
        self.recipes_by_id[rid] = {"id": rid, "profile_id": profile_id, "version": version, "body": body, "sha256": sha256,
                                   "state": "DRAFT", "created_by": user_id, "created_at": datetime.now(timezone.utc),
                                   "tested_run_id": None, "activated_by": None, "activated_at": None}
        return dict(self.recipes_by_id[rid])

    def mark_recipe_tested(self, recipe_id: int, run_id: int) -> None:
        self.recipes_by_id[recipe_id]["tested_run_id"] = run_id

    def activate_recipe(self, profile_id: int, recipe_id: int, user_id) -> dict:
        for r in self.recipes_by_id.values():
            if r["profile_id"] == profile_id and r["state"] == "ACTIVE":
                r["state"] = "RETIRED"
        row = self.recipes_by_id[recipe_id]
        if row["profile_id"] != profile_id:
            raise KeyError(recipe_id)
        row.update(state="ACTIVE", activated_by=user_id, activated_at=datetime.now(timezone.utc))
        return dict(row)

    def deactivate_recipe(self, profile_id: int) -> None:
        for r in self.recipes_by_id.values():
            if r["profile_id"] == profile_id and r["state"] == "ACTIVE":
                r["state"] = "RETIRED"

    def links(self, profile_id: int) -> dict[str, dict]:
        return {l["code"]: dict(l) for l in self.links_list if l["profile_id"] == profile_id and l["active"]}

    def save_link(self, profile_id: int, code: str, target_kind: str, target_id: int, user_id) -> None:
        for l in self.links_list:
            if l["profile_id"] == profile_id and l["code"] == code and l["active"]:
                l["active"] = False
        self.links_list.append({"id": self._next("link"), "profile_id": profile_id, "code": code, "target_kind": target_kind,
                                "target_id": target_id, "confirmed_by": user_id, "confirmed_at": datetime.now(timezone.utc),
                                "active": True})

    def deactivate_link(self, profile_id: int, code: str) -> None:
        for l in self.links_list:
            if l["profile_id"] == profile_id and l["code"] == code:
                l["active"] = False

    def add_generic_rows(self, run_id: int, rows: list[dict]) -> None:
        self.generic_rows_by_run[run_id] = [dict(r) for r in rows]

    def generic_rows(self, run_id: int, status: str | tuple[str, ...] | None = None, limit: int | None = None, offset: int = 0) -> list[dict]:
        wanted = _statuses(status)
        rows = [dict(r) for r in self.generic_rows_by_run.get(run_id, []) if wanted is None or r["status"] in wanted]
        return rows[offset:None if limit is None else offset + limit]

    def generic_row_count(self, run_id: int, status: str | tuple[str, ...] | None = None) -> int:
        return len(self.generic_rows(run_id, status))

    def listed_cards(self, run_id: int) -> set[str]:
        out = set()
        for r in self.generic_rows(run_id):
            if r["status"] != "NOT_IN_PRICE":
                out |= {f"{r['target_kind']}:{r['target_id']}"} if r.get("target_id") and r.get("target_kind") else set()
                out |= set((r.get("values") or {}).get("_candidates", []))
        return out

    def add_snapshot(self, taken_at, property_ids, counts, items_body: bytes, meta_body: bytes, storage) -> int:
        sid = self._next("snapshot")
        storage.write_snapshot(sid, "items", items_body)
        storage.write_snapshot(sid, "meta", meta_body)
        self.snapshots[sid] = {"id": sid, "taken_at": taken_at, "property_ids": list(property_ids), "counts": counts,
                               "items_sha256": hashlib.sha256(items_body).hexdigest(), "items_size": len(items_body),
                               "meta_sha256": hashlib.sha256(meta_body).hexdigest(), "meta_size": len(meta_body)}
        return sid

    def latest_snapshot(self) -> dict | None:
        return dict(self.snapshots[max(self.snapshots)]) if self.snapshots else None

    def run_rows(self, run_id: int, view: str = "", limit: int | None = None, offset: int = 0) -> list[dict]:
        rows = [dict(r) for r in self.rows.get(run_id, []) if not view or r["status"] == view
                or (view == ON_REQUEST and r["status"] == "NO_PRICE" and r.get("site_price"))]
        return rows[offset:None if limit is None else offset + limit]

    def run_row_count(self, run_id: int, view: str = "") -> int:
        return len(self.run_rows(run_id, view))

    def has_run(self, profile_id: int, trigger: str, run_date) -> bool:
        return any(r["profile_id"] == profile_id and r["trigger"] == trigger and r["run_date"] == run_date
                   for r in self.runs_by_id.values())

    def audit(self, user_id, action, entity_id, after, entity_type: str = "price_run") -> None:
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
                             p.brand_id,b.display_name AS brand_name,v.config,v.config_sha256
                      FROM price_profiles p LEFT JOIN suppliers s ON s.id=p.supplier_id
                      LEFT JOIN price_brands b ON b.id=p.brand_id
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
        return RunStart(rid, vid, load_profile(config))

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

    def last_with_status(self, profile_id: int, statuses: tuple[str, ...], *, exclude_triggers: tuple[str, ...] = ()) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT * FROM price_runs WHERE profile_id=%s AND status = ANY(%s) AND NOT (trigger = ANY(%s))
                         ORDER BY id DESC LIMIT 1""", (profile_id, list(statuses), list(exclude_triggers)))
            return q.fetchone()

    def run_rows(self, run_id: int, view: str = "", limit: int | None = None, offset: int = 0) -> list[dict]:
        """Rows of a KAMI run; ``view`` is a row status or ON_REQUEST. Without ``limit`` all of them."""
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT * FROM price_run_rows WHERE {RUN_ROWS_WHERE} ORDER BY id LIMIT %s OFFSET %s",
                      (run_id, view, view, view, limit, offset))
            return list(q.fetchall())

    def run_row_count(self, run_id: int, view: str = "") -> int:
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT count(*) AS total FROM price_run_rows WHERE {RUN_ROWS_WHERE}", (run_id, view, view, view))
            return q.fetchone()["total"]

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

    # ---- price wizard: brands, profiles, recipes, links, generic rows, snapshots (migration 030)
    def approved_brand_aliases(self) -> dict[str, str]:
        """Approved synonyms of matching brands (brand_aliases -> brands.normalized_name), read only."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT a.normalized_alias, b.normalized_name FROM brand_aliases a JOIN brands b ON b.id=a.brand_id WHERE a.approved""")
            return {row["normalized_alias"]: row["normalized_name"] for row in q.fetchall()}

    def brands(self) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_brands ORDER BY lower(display_name)")
            return list(q.fetchall())

    def brand(self, brand_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_brands WHERE id=%s", (brand_id,))
            return q.fetchone()

    def find_brand(self, normalized_name: str) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_brands WHERE normalized_name=%s", (normalized_name,))
            return q.fetchone()

    def create_brand(self, display_name: str, normalized_name: str, user_id) -> int:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO price_brands(display_name,normalized_name,created_by) VALUES (%s,%s,%s)
                         ON CONFLICT (normalized_name) DO NOTHING RETURNING id""", (display_name, normalized_name, user_id))
            row = q.fetchone()
            if not row:
                raise BrandExists(display_name)
            return int(row["id"])

    def create_profile(self, profile, brand_id: int, source_kind: str, source_ref: str, user_id) -> int:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("""INSERT INTO price_profiles(code,supplier_id,brand_id,source_kind,source_ref) VALUES (%s,NULL,%s,%s,%s)
                         ON CONFLICT (code) DO NOTHING RETURNING id""", (profile.code, brand_id, source_kind, source_ref))
            row = q.fetchone()
            if not row:
                raise ProfileExists(profile.code)
            self._save_version(q, int(row["id"]), profile, user_id, "создан в мастере")
            return int(row["id"])

    def update_profile_source(self, code: str, source_kind: str, source_ref: str) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE price_profiles SET source_kind=%s, source_ref=%s, updated_at=now() WHERE code=%s",
                      (source_kind, source_ref, code))

    def profiles_of_brand(self, brand_id: int) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute(self._PROFILE_SQL + " WHERE p.brand_id=%s ORDER BY p.code", (brand_id,))
            return list(q.fetchall())

    def recipes(self, profile_id: int) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_profile_recipes WHERE profile_id=%s ORDER BY version DESC", (profile_id,))
            return list(q.fetchall())

    def recipe(self, recipe_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_profile_recipes WHERE id=%s", (recipe_id,))
            return q.fetchone()

    def _recipe_in_state(self, profile_id: int, state: str) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_profile_recipes WHERE profile_id=%s AND state=%s", (profile_id, state))
            return q.fetchone()

    def active_recipe(self, profile_id: int) -> dict | None:
        return self._recipe_in_state(profile_id, "ACTIVE")

    def draft_recipe(self, profile_id: int) -> dict | None:
        return self._recipe_in_state(profile_id, "DRAFT")

    def save_recipe_draft(self, profile_id: int, body: dict, sha256: str, user_id) -> dict:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM price_profiles WHERE id=%s FOR UPDATE", (profile_id,))
            q.execute("UPDATE price_profile_recipes SET state='RETIRED' WHERE profile_id=%s AND state='DRAFT'", (profile_id,))
            q.execute("SELECT COALESCE(max(version),0)+1 AS v FROM price_profile_recipes WHERE profile_id=%s", (profile_id,))
            version = int(q.fetchone()["v"])
            q.execute("""INSERT INTO price_profile_recipes(profile_id,version,body,sha256,state,created_by)
                         VALUES (%s,%s,%s::jsonb,%s,'DRAFT',%s) RETURNING *""", (profile_id, version, _json(body), sha256, user_id))
            return q.fetchone()

    def mark_recipe_tested(self, recipe_id: int, run_id: int) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE price_profile_recipes SET tested_run_id=%s WHERE id=%s", (run_id, recipe_id))

    def activate_recipe(self, profile_id: int, recipe_id: int, user_id) -> dict:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM price_profiles WHERE id=%s FOR UPDATE", (profile_id,))
            q.execute("UPDATE price_profile_recipes SET state='RETIRED' WHERE profile_id=%s AND state='ACTIVE'", (profile_id,))
            q.execute("""UPDATE price_profile_recipes SET state='ACTIVE', activated_by=%s, activated_at=now()
                         WHERE id=%s AND profile_id=%s RETURNING *""", (user_id, recipe_id, profile_id))
            row = q.fetchone()
            if not row:
                raise KeyError(recipe_id)
            return row

    def deactivate_recipe(self, profile_id: int) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE price_profile_recipes SET state='RETIRED' WHERE profile_id=%s AND state='ACTIVE'", (profile_id,))

    def links(self, profile_id: int) -> dict[str, dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_match_links WHERE profile_id=%s AND active", (profile_id,))
            return {row["code"]: row for row in q.fetchall()}

    def save_link(self, profile_id: int, code: str, target_kind: str, target_id: int, user_id) -> None:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("UPDATE price_match_links SET active=false WHERE profile_id=%s AND code=%s AND active", (profile_id, code))
            q.execute("""INSERT INTO price_match_links(profile_id,code,target_kind,target_id,confirmed_by) VALUES (%s,%s,%s,%s,%s)""",
                      (profile_id, code, target_kind, target_id, user_id))

    def deactivate_link(self, profile_id: int, code: str) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE price_match_links SET active=false WHERE profile_id=%s AND code=%s AND active", (profile_id, code))

    def add_generic_rows(self, run_id: int, rows: list[dict]) -> None:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.executemany("""INSERT INTO price_run_generic_rows(run_id,sheet,source_row,row_key,status,target_kind,target_id,parent_id,
                                 "values",source_values,reasons,warnings)
                             VALUES (%(run_id)s,%(sheet)s,%(source_row)s,%(row_key)s,%(status)s,%(target_kind)s,%(target_id)s,%(parent_id)s,
                                 %(values)s::jsonb,%(source_values)s::jsonb,%(reasons)s::jsonb,%(warnings)s::jsonb)""",
                          [{**r, "run_id": run_id, "values": _json(r["values"]), "source_values": _json(r["source_values"]),
                            "reasons": _json(r["reasons"]), "warnings": _json(r["warnings"])} for r in rows])

    def generic_rows(self, run_id: int, status: str | tuple[str, ...] | None = None, limit: int | None = None, offset: int = 0) -> list[dict]:
        """Rows of a wizard run with one of the statuses; without ``limit`` all of them."""
        where, params = _generic_where(run_id, status)
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT * FROM price_run_generic_rows WHERE {where} ORDER BY id LIMIT %s OFFSET %s", (*params, limit, offset))
            return list(q.fetchall())

    def generic_row_count(self, run_id: int, status: str | tuple[str, ...] | None = None) -> int:
        where, params = _generic_where(run_id, status)
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT count(*) AS total FROM price_run_generic_rows WHERE {where}", params)
            return q.fetchone()["total"]

    def listed_cards(self, run_id: int) -> set[str]:
        """``kind:id`` of every site card that the price list of the run names: targets and candidates."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT target_kind || ':' || target_id AS ref FROM price_run_generic_rows
                         WHERE run_id=%s AND status<>'NOT_IN_PRICE' AND target_id IS NOT NULL AND target_kind IS NOT NULL
                         UNION SELECT jsonb_array_elements_text("values"->'_candidates') FROM price_run_generic_rows
                         WHERE run_id=%s AND status<>'NOT_IN_PRICE' AND jsonb_typeof("values"->'_candidates')='array'""", (run_id, run_id))
            return {row["ref"] for row in q.fetchall()}

    def add_snapshot(self, taken_at, property_ids, counts, items_body: bytes, meta_body: bytes, storage) -> int:
        # One transaction: if a file cannot be written the row is rolled back (rc_runtime has no DELETE right).
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("""INSERT INTO price_catalog_snapshots(taken_at,property_ids,counts,items_sha256,items_size,meta_sha256,meta_size)
                         VALUES (%s,%s,%s::jsonb,%s,%s,%s,%s) RETURNING id""",
                      (taken_at, list(property_ids), _json(counts), hashlib.sha256(items_body).hexdigest(), len(items_body),
                       hashlib.sha256(meta_body).hexdigest(), len(meta_body)))
            sid = int(q.fetchone()["id"])
            storage.write_snapshot(sid, "items", items_body)
            storage.write_snapshot(sid, "meta", meta_body)
            return sid

    def latest_snapshot(self) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM price_catalog_snapshots ORDER BY id DESC LIMIT 1")
            return q.fetchone()

    def audit(self, user_id, action, entity_id, after, entity_type: str = "price_run") -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO audit_events(user_id,action,entity_type,entity_id,before_state,after_state)
                         VALUES (%s,%s,%s,%s,NULL,%s::jsonb)""", (user_id, action, entity_type, str(entity_id), _json(after)))
