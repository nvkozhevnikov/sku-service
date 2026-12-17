"""PostgreSQL persistence of channels, profiles, file versions and the offers written from a file (migration 029).

All SQL of the layer is here.  ``PostgresRepository.ingest`` of the engine is not used (ADR-029): it needs a
supplier from ``SUPPLIER_CONFIGS``, page-crawl cards, and it deactivates cards missing from a crawl.
A file version must never do that.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable, Mapping

from .errors import ChannelError
from .parse import ParsedRow

BATCH = 1000
PROCESSING_TIMEOUT = timedelta(hours=1)
FILE_COLUMNS = ("id, channel_id, profile_id, crawl_run_id, trigger, original_name, remote_modified_at, fetched_at, etag, "
                "sha256, size, path, path_purged_at, status, rows_total, rows_ok, rows_rejected, error_code, "
                "error_detail, override_gate, processed_at")
CHANNEL_UPDATABLE = ("channel_kind", "connector", "source_ref", "file_mask", "file_format", "how_shared",
                     "frequency_hours", "price_type", "currency", "vat_included", "has_stock", "has_new_items",
                     "warehouses", "ship_days", "site_writer", "writer_mode", "owner_contact", "allowed_hosts",
                     "missing_after_versions", "enabled")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


@dataclass(frozen=True)
class IngestRun:
    file_id: int
    channel_id: int
    supplier_id: int
    crawl_run_id: int
    observed_at: datetime
    base_url: str
    price_type: str


@dataclass
class IngestCounts:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    missing: int = 0
    not_offered: int = 0


class PostgresChannelStore:
    def __init__(self, config, *, connection_factory=None):
        self.config = config
        self.connection_factory = connection_factory

    def _connect(self):
        import psycopg
        from universal_supplier.partner_pilot import connect_postgres
        return (self.connection_factory or connect_postgres)(self.config, autocommit=True,
                                                             row_factory=psycopg.rows.dict_row)

    # ---------------------------------------------------------------- suppliers and channels

    def ensure_file_supplier(self, code: str, name: str, base_url: str) -> int:
        """Create a supplier that has no page crawl: disabled, adapter ``supply_channels``.  Idempotent."""
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("""INSERT INTO suppliers (code, name, base_url, adapter_name, enabled)
                         VALUES (%s, %s, %s, 'supply_channels', false)
                         ON CONFLICT (code) DO UPDATE SET updated_at = suppliers.updated_at RETURNING id""",
                      (code, name, base_url))
            return int(q.fetchone()["id"])

    def supplier(self, supplier_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT id, code, name, base_url, channel_kind FROM suppliers WHERE id=%s", (supplier_id,))
            return q.fetchone()

    def supplier_by_code(self, code: str) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT id, code, name, base_url, channel_kind FROM suppliers WHERE code=%s", (code,))
            return q.fetchone()

    def has_page_origin_products(self, supplier_id: int) -> bool:
        """True when the supplier already has cards from a page crawl: a file channel would double them."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT EXISTS (SELECT 1 FROM source_products WHERE supplier_id=%s
                                        AND last_source_file_id IS NULL) AS found""", (supplier_id,))
            return bool(q.fetchone()["found"])

    def create_channel(self, supplier_id: int, fields: Mapping[str, Any]) -> int:
        unknown = set(fields) - set(CHANNEL_UPDATABLE)
        if unknown:
            raise ChannelError("CHANNEL_FIELD_UNKNOWN", ", ".join(sorted(unknown)))
        names = ["supplier_id", *fields]
        values = [supplier_id, *fields.values()]
        sql = f"INSERT INTO supply_channels.supplier_channels ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))}) RETURNING id"
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute(sql, values)
            channel_id = int(q.fetchone()["id"])
            if "channel_kind" in fields:
                q.execute("UPDATE suppliers SET channel_kind=%s, updated_at=now() WHERE id=%s",
                          (fields["channel_kind"], supplier_id))
            return channel_id

    def update_channel(self, channel_id: int, fields: Mapping[str, Any]) -> None:
        unknown = set(fields) - set(CHANNEL_UPDATABLE)
        if unknown or not fields:
            raise ChannelError("CHANNEL_FIELD_UNKNOWN", ", ".join(sorted(unknown)))
        assignments = ", ".join(f"{name}=%s" for name in fields)
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute(f"UPDATE supply_channels.supplier_channels SET {assignments}, updated_at=now() WHERE id=%s",
                      [*fields.values(), channel_id])
            if "channel_kind" in fields:
                q.execute("""UPDATE suppliers SET channel_kind=%s, updated_at=now()
                             WHERE id=(SELECT supplier_id FROM supply_channels.supplier_channels WHERE id=%s)""",
                          (fields["channel_kind"], channel_id))

    def channel(self, channel_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT ch.*, s.code AS supplier_code, s.name AS supplier_name, s.base_url
                         FROM supply_channels.supplier_channels ch JOIN suppliers s ON s.id=ch.supplier_id
                         WHERE ch.id=%s""", (channel_id,))
            return q.fetchone()

    def channels(self) -> list[dict]:
        """Passports with the newest version and the newest ingested version, for the panel list."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT ch.*, s.code AS supplier_code, s.name AS supplier_name,
                           (SELECT row_to_json(f) FROM (SELECT id, status, remote_modified_at, fetched_at, rows_total,
                                   rows_rejected, error_code FROM supply_channels.source_files
                                 WHERE channel_id=ch.id ORDER BY id DESC LIMIT 1) f) AS latest_file,
                           (SELECT max(COALESCE(remote_modified_at, fetched_at)) FROM supply_channels.source_files
                              WHERE channel_id=ch.id AND status='INGESTED') AS newest_ingested_at,
                           (SELECT max(version) FROM supply_channels.file_profiles
                              WHERE channel_id=ch.id AND approved_at IS NOT NULL) AS approved_version
                         FROM supply_channels.supplier_channels ch JOIN suppliers s ON s.id=ch.supplier_id
                         ORDER BY s.code""")
            return q.fetchall()

    def touch_checked(self, channel_id: int, now: datetime, status: str) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""UPDATE supply_channels.supplier_channels
                         SET last_checked_at=%s, last_check_status=%s, updated_at=now() WHERE id=%s""",
                      (now, status[:200], channel_id))

    # ---------------------------------------------------------------- profiles

    def profiles(self, channel_id: int) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM supply_channels.file_profiles WHERE channel_id=%s ORDER BY version DESC", (channel_id,))
            return q.fetchall()

    def profile(self, profile_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM supply_channels.file_profiles WHERE id=%s", (profile_id,))
            return q.fetchone()

    def approved_profile(self, channel_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT * FROM supply_channels.file_profiles
                         WHERE channel_id=%s AND approved_at IS NOT NULL ORDER BY version DESC LIMIT 1""", (channel_id,))
            return q.fetchone()

    def add_profile_version(self, channel_id: int, mapping: Mapping[str, Any], fingerprint: str,
                            is_complete: bool, user_id: int | None) -> int:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM supply_channels.supplier_channels WHERE id=%s FOR UPDATE", (channel_id,))
            q.execute("SELECT COALESCE(max(version), 0) + 1 AS next FROM supply_channels.file_profiles WHERE channel_id=%s",
                      (channel_id,))
            version = int(q.fetchone()["next"])
            q.execute("""INSERT INTO supply_channels.file_profiles
                           (channel_id, version, mapping, structure_fingerprint, is_complete, created_by)
                         VALUES (%s, %s, %s::jsonb, %s, %s, %s) RETURNING id""",
                      (channel_id, version, _json(mapping), fingerprint, is_complete, user_id))
            return int(q.fetchone()["id"])

    def approve_profile(self, profile_id: int, user_id: int) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""UPDATE supply_channels.file_profiles SET approved_by=%s, approved_at=now()
                         WHERE id=%s AND approved_by IS NULL""", (user_id, profile_id))
            if q.rowcount != 1:
                raise ChannelError("PROFILE_ALREADY_APPROVED_OR_MISSING")

    # ---------------------------------------------------------------- file versions

    def previous_version(self, channel_id: int) -> dict | None:
        """Newest version that carries content: what a conditional request compares against."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT etag, remote_modified_at, sha256 FROM supply_channels.source_files
                         WHERE channel_id=%s ORDER BY id DESC LIMIT 1""", (channel_id,))
            return q.fetchone()

    def register_file(self, channel_id: int, *, trigger: str, sha256: str, size: int, path: str, etag: str | None,
                      remote_modified_at: datetime | None, original_name: str, fetched_at: datetime) -> int:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO supply_channels.source_files
                           (channel_id, trigger, sha256, size, path, etag, remote_modified_at, original_name, fetched_at)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                      (channel_id, trigger, sha256, size, path, etag, remote_modified_at, original_name[:200], fetched_at))
            return int(q.fetchone()["id"])

    def file(self, file_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT {FILE_COLUMNS} FROM supply_channels.source_files WHERE id=%s", (file_id,))
            return q.fetchone()

    def files(self, channel_id: int, limit: int = 20) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT {FILE_COLUMNS} FROM supply_channels.source_files WHERE channel_id=%s ORDER BY id DESC LIMIT %s",
                      (channel_id, limit))
            return q.fetchall()

    def claim_pending(self, now: datetime) -> dict | None:
        """Take the oldest PENDING version (or a stuck PROCESSING one) for this worker; SKIP LOCKED keeps workers apart."""
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute(f"""SELECT {FILE_COLUMNS} FROM supply_channels.source_files
                          WHERE status='PENDING' OR (status='PROCESSING' AND processed_at < %s)
                          ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""", (now - PROCESSING_TIMEOUT,))
            row = q.fetchone()
            if not row:
                return None
            q.execute("UPDATE supply_channels.source_files SET status='PROCESSING', processed_at=%s WHERE id=%s",
                      (now, row["id"]))
            return row

    def finish_file(self, file_id: int, status: str, *, profile_id: int | None = None, rows_total: int = 0,
                    rows_ok: int = 0, rows_rejected: int = 0, error_code: str | None = None,
                    error_detail: str | None = None, crawl_run_id: int | None = None) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""UPDATE supply_channels.source_files SET status=%s, profile_id=COALESCE(%s, profile_id),
                           rows_total=%s, rows_ok=%s, rows_rejected=%s, error_code=%s, error_detail=%s,
                           crawl_run_id=COALESCE(%s, crawl_run_id), processed_at=now() WHERE id=%s""",
                      (status, profile_id, rows_total, rows_ok, rows_rejected, error_code,
                       (error_detail or "")[:500] or None, crawl_run_id, file_id))

    def requeue(self, file_id: int, *, override_gate: bool = False) -> None:
        """Operator action: process again (new profile approved, or accept a held version)."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""UPDATE supply_channels.source_files SET status='PENDING', error_code=NULL, error_detail=NULL,
                           override_gate = override_gate OR %s
                         WHERE id=%s AND status IN ('NEEDS_PROFILE','AWAITING_DECISION','STRUCTURE_CHANGED','FAILED')""",
                      (override_gate, file_id))
            if q.rowcount != 1:
                raise ChannelError("FILE_NOT_REQUEUEABLE")

    def last_ingested_rows(self, channel_id: int, before_file_id: int) -> int | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT rows_total FROM supply_channels.source_files
                         WHERE channel_id=%s AND status='INGESTED' AND id<%s ORDER BY id DESC LIMIT 1""",
                      (channel_id, before_file_id))
            row = q.fetchone()
            return None if row is None else int(row["rows_total"])

    def purge_candidates(self, cutoff: datetime) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT id, path FROM supply_channels.source_files
                         WHERE path IS NOT NULL AND fetched_at < %s AND status NOT IN ('PENDING', 'PROCESSING')
                         ORDER BY id""", (cutoff,))
            return q.fetchall()

    def path_in_use(self, path: str, cutoff: datetime) -> bool:
        """Another version with the same bytes (same path) that is still inside the retention window."""
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT EXISTS (SELECT 1 FROM supply_channels.source_files WHERE path=%s
                                        AND (fetched_at >= %s OR status IN ('PENDING', 'PROCESSING'))) AS used""",
                      (path, cutoff))
            return bool(q.fetchone()["used"])

    def mark_purged(self, file_id: int, now: datetime) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE supply_channels.source_files SET path=NULL, path_purged_at=%s WHERE id=%s", (now, file_id))

    # ---------------------------------------------------------------- CBR rates (shared with the price module)

    def save_fx_rate(self, currency: str, rate_date, nominal: int, rate: Decimal, fetched_at: datetime,
                     source_url: str = "", response_sha256: str | None = None) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""INSERT INTO supply_channels.fx_rates
                           (currency, rate_date, nominal, rate, fetched_at, source_url, response_sha256)
                         VALUES (%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT (currency, rate_date) DO NOTHING""",
                      (currency, rate_date, nominal, rate, fetched_at, source_url, response_sha256))

    def latest_fx_rate(self, currency: str) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT * FROM supply_channels.fx_rates WHERE currency=%s ORDER BY rate_date DESC LIMIT 1", (currency,))
            return q.fetchone()

    # ---------------------------------------------------------------- ingest into offers

    def begin_ingest(self, file_row: dict, channel: dict, observed_at: datetime) -> IngestRun:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("""INSERT INTO crawl_runs (supplier_id, crawl_type, status, metadata)
                         VALUES (%s, 'file_ingest', 'running', %s::jsonb) RETURNING id""",
                      (channel["supplier_id"], _json({"source_file_id": file_row["id"], "channel_id": channel["id"],
                                                      "sha256": file_row["sha256"]})))
            run_id = int(q.fetchone()["id"])
            q.execute("UPDATE supply_channels.source_files SET crawl_run_id=%s WHERE id=%s", (run_id, file_row["id"]))
        return IngestRun(file_row["id"], channel["id"], channel["supplier_id"], run_id, observed_at,
                         channel["base_url"], channel["price_type"])

    def write_rows(self, run: IngestRun, rows: Iterable[ParsedRow], counts: IngestCounts) -> None:
        batch: list[ParsedRow] = []
        for row in rows:
            batch.append(row)
            if len(batch) >= BATCH:
                self._write_batch(run, batch, counts)
                batch = []
        if batch:
            self._write_batch(run, batch, counts)

    def _write_batch(self, run: IngestRun, batch: list[ParsedRow], counts: IngestCounts) -> None:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            for row in batch:
                self._write_row(q, run, row, counts)

    @staticmethod
    def _source_url(run: IngestRun, row: ParsedRow) -> str:
        if re.match(r"^https?://\S+$", row.url or ""):
            return row.url[:2000]
        digest = hashlib.sha1(row.key.encode("utf-8")).hexdigest()[:20]
        return f"{run.base_url.rstrip('/')}/#channel-{run.channel_id}-{digest}"

    def _write_row(self, q, run: IngestRun, row: ParsedRow, counts: IngestCounts) -> None:
        identity = hashlib.sha256(_json([row.key, row.brand, row.article, row.name]).encode()).hexdigest()
        origin = {"kind": "file", "channel_id": run.channel_id, "file_id": run.file_id, "row": row.number}
        raw = {"origin": origin, "external_text": row.external_text}
        q.execute("""INSERT INTO source_products
                       (supplier_id, external_id, external_id_is_stable, sku, name, source_url, brand_raw, raw_data,
                        identity_hash, first_seen_at, last_seen_at, last_success_at, last_changed_at, active,
                        missed_crawls, barcode, last_source_file_id)
                     VALUES (%s,%s,true,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,true,0,%s,%s)
                     ON CONFLICT (supplier_id, external_id) WHERE external_id IS NOT NULL AND external_id_is_stable
                     DO UPDATE SET sku=EXCLUDED.sku, name=EXCLUDED.name, source_url=EXCLUDED.source_url,
                       brand_raw=EXCLUDED.brand_raw, raw_data=EXCLUDED.raw_data, identity_hash=EXCLUDED.identity_hash,
                       last_seen_at=GREATEST(source_products.last_seen_at, EXCLUDED.last_seen_at),
                       last_success_at=GREATEST(source_products.last_success_at, EXCLUDED.last_success_at),
                       last_changed_at=CASE WHEN source_products.identity_hash IS DISTINCT FROM EXCLUDED.identity_hash
                                            THEN EXCLUDED.last_changed_at ELSE source_products.last_changed_at END,
                       barcode=COALESCE(EXCLUDED.barcode, source_products.barcode),
                       last_source_file_id=EXCLUDED.last_source_file_id, missed_crawls=0, updated_at=now()
                     WHERE source_products.last_seen_at <= EXCLUDED.last_seen_at
                     RETURNING id""",
                  (run.supplier_id, row.key, row.article or None, row.name, self._source_url(run, row),
                   row.brand or None, _json(raw), identity, run.observed_at, run.observed_at, run.observed_at,
                   run.observed_at, row.barcode, run.file_id))
        written_product = q.fetchone()
        if written_product is None:  # an older file arrived after a newer one: it must not overwrite the newer card
            counts.unchanged += 1
            return
        product_id = int(written_product["id"])

        commercial = {"price": None if row.price is None else format(row.price, "f"), "currency": row.currency,
                      "availability": row.availability, "quantity": None if row.quantity is None else format(row.quantity, "f"),
                      "state": row.price_state}
        commercial_hash = hashlib.sha256(_json(commercial).encode()).hexdigest()
        q.execute("SELECT id, commercial_hash FROM offers WHERE source_product_id=%s AND offer_kind='default'", (product_id,))
        previous = q.fetchone()
        changed = previous is None or previous["commercial_hash"] != commercial_hash
        price_type = run.price_type if run.price_type in ("RRP", "retail", "wholesale", "dealer", "promo") else "unknown"
        offer_raw = {"source": "supply_channels", "origin": origin, "ship_days": row.ship_days, "warehouse": row.warehouse}
        q.execute("""INSERT INTO offers
                       (supplier_id, source_product_id, external_offer_id, external_id_is_stable, offer_kind, sku, title,
                        price, currency, availability_raw, availability_normalized, quantity, price_type, price_raw,
                        price_source, raw_data, commercial_hash, identity_hash, first_seen_at, last_seen_at,
                        last_success_at, last_changed_at, active, missed_crawls, source_file_id, source_row_no)
                     VALUES (%s,%s,%s,true,'default',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,true,0,%s,%s)
                     ON CONFLICT (source_product_id) WHERE offer_kind='default' DO UPDATE SET
                       sku=EXCLUDED.sku, title=EXCLUDED.title, price=EXCLUDED.price, currency=EXCLUDED.currency,
                       availability_raw=EXCLUDED.availability_raw, availability_normalized=EXCLUDED.availability_normalized,
                       quantity=EXCLUDED.quantity, price_type=EXCLUDED.price_type, price_raw=EXCLUDED.price_raw,
                       price_source=EXCLUDED.price_source, raw_data=EXCLUDED.raw_data,
                       commercial_hash=EXCLUDED.commercial_hash, last_seen_at=EXCLUDED.last_seen_at,
                       last_success_at=EXCLUDED.last_success_at,
                       last_changed_at=CASE WHEN offers.commercial_hash IS DISTINCT FROM EXCLUDED.commercial_hash
                                            THEN EXCLUDED.last_changed_at ELSE offers.last_changed_at END,
                       missed_crawls=0, source_file_id=EXCLUDED.source_file_id, source_row_no=EXCLUDED.source_row_no,
                       updated_at=now()
                     WHERE offers.last_seen_at <= EXCLUDED.last_seen_at
                     RETURNING id""",
                  (run.supplier_id, product_id, row.key, row.article or None, row.name, row.price, row.currency,
                   row.availability_raw or None, row.availability, row.quantity, price_type, row.price_raw or None,
                   f"file:{run.file_id}#{row.number}", _json(offer_raw), commercial_hash, identity,
                   run.observed_at, run.observed_at, run.observed_at, run.observed_at, run.file_id, row.number))
        written = q.fetchone()
        if written is None:  # an older file arrived after a newer one: it must not overwrite the newer values
            counts.unchanged += 1
            return
        offer_id = int(written["id"])
        if previous is None:
            counts.new += 1
        elif changed:
            counts.changed += 1
        else:
            counts.unchanged += 1
        if changed:
            fingerprint = hashlib.sha256(_json([run.file_id, row.number, commercial]).encode()).hexdigest()
            evidence = {"origin": origin, "price_raw": row.price_raw, "quantity_approx": row.quantity_approx}
            q.execute("""INSERT INTO offer_commercial_observations
                           (supplier_id, source_product_id, offer_id, capture_id, observed_at, extraction_fingerprint,
                            price_state, price, currency, availability_raw, availability_normalized, price_type, price_raw,
                            price_source, extraction_evidence, source_file_id, source_row_no)
                         VALUES (%s,%s,%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                         ON CONFLICT (source_product_id, source_file_id, extraction_fingerprint)
                           WHERE source_file_id IS NOT NULL DO NOTHING""",
                      (run.supplier_id, product_id, offer_id, run.observed_at, fingerprint, row.price_state, row.price,
                       row.currency, row.availability_raw or None, row.availability, price_type, row.price_raw or None,
                       f"file:{run.file_id}#{row.number}", _json(evidence), run.file_id, row.number))

    def apply_missing(self, run: IngestRun, threshold: int, counts: IngestCounts) -> None:
        """A complete version without a card: count it; after ``threshold`` in a row mark "not in the offer", stock 0.

        File-origin cards only (``source_file_id`` set).  ``active`` is never touched: deactivation is a person's act.
        """
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("""UPDATE offers SET missed_crawls = missed_crawls + 1, updated_at = now()
                         WHERE supplier_id=%s AND source_file_id IS NOT NULL AND source_file_id < %s""",
                      (run.supplier_id, run.file_id))
            counts.missing = q.rowcount
            q.execute("""UPDATE source_products sp SET missed_crawls = o.missed_crawls, updated_at = now()
                         FROM offers o WHERE o.source_product_id = sp.id AND o.supplier_id=%s
                           AND o.source_file_id IS NOT NULL AND o.source_file_id < %s""", (run.supplier_id, run.file_id))
            q.execute("""UPDATE offers SET availability_normalized='out_of_stock', quantity=0,
                           availability_raw='NOT_IN_COMPLETE_FILE', last_changed_at=%s, updated_at=now()
                         WHERE supplier_id=%s AND source_file_id IS NOT NULL AND source_file_id < %s
                           AND missed_crawls >= %s AND availability_raw IS DISTINCT FROM 'NOT_IN_COMPLETE_FILE'""",
                      (run.observed_at, run.supplier_id, run.file_id, threshold))
            counts.not_offered = q.rowcount

    def finish_ingest(self, run: IngestRun, counts: IngestCounts, stats: Mapping[str, Any], *, failed: bool = False) -> None:
        status = "failed" if failed else ("partial" if stats.get("rows_rejected") else "succeeded")
        with self._connect() as c, c.cursor() as q:
            q.execute("""UPDATE crawl_runs SET finished_at=GREATEST(now(), started_at), status=%s, discovered_count=%s,
                           fetched_count=%s, new_count=%s, changed_count=%s, unchanged_count=%s, missing_count=%s,
                           error_count=%s, metadata=metadata || %s::jsonb WHERE id=%s""",
                      (status, int(stats.get("rows_total", 0)), int(stats.get("rows_ok", 0)), counts.new, counts.changed,
                       counts.unchanged, counts.missing, int(stats.get("rows_rejected", 0)),
                       _json({"stats": dict(stats), "not_offered": counts.not_offered}), run.crawl_run_id))
