"""Read side of SKU for the MCP tools (ТЗ 10.2).  Every SQL statement here is a SELECT.

The connection is opened read-only (``default_transaction_read_only=on``) with a statement timeout: even a coding
mistake in this file cannot change a row.  A test proves it by running every tool against a database and then trying a
write through the same connection factory.
"""
from __future__ import annotations

from typing import Callable

READ_ONLY_OPTIONS = "-c default_transaction_read_only=on -c statement_timeout=30000"
TARGET = "sterbrust_bitrix"
MAX_PAGE = 100

GAP_KINDS = ("no_images", "no_description", "few_properties", "site_unmatched")
COVERAGE_GROUPS = ("supplier", "brand", "section")


def read_only_connect(config, **kwargs):
    """The one way the MCP server opens a database connection."""
    import psycopg
    return psycopg.connect(**config.kwargs(), options=READ_ONLY_OPTIONS, **kwargs)


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def page(limit: int | None, offset: int | None) -> tuple[int, int]:
    limit = 50 if limit is None else max(1, min(int(limit), MAX_PAGE))
    return limit, max(0, int(offset or 0))


FACTS_SQL = """
SELECT cp.id, cp.name, b.normalized_name AS brand, cp.brand_id IS NOT NULL AS has_brand,
  (SELECT count(*) FROM product_media m JOIN source_products sp ON sp.id = m.source_product_id
    WHERE sp.catalog_product_id = cp.id AND m.media_type = 'image') AS images,
  (SELECT coalesce(max(c), 0) FROM (SELECT count(*) AS c FROM product_properties pp
    JOIN source_products sp ON sp.id = pp.source_product_id WHERE sp.catalog_product_id = cp.id GROUP BY sp.id) x) AS properties,
  (SELECT coalesce(max(length(sp.description_text)), 0) FROM source_products sp WHERE sp.catalog_product_id = cp.id) AS description_len,
  (SELECT min(o.price) FROM offers o JOIN source_products sp ON sp.id = o.source_product_id
    WHERE sp.catalog_product_id = cp.id AND o.active AND o.price > 0) AS price,
  (SELECT max(i.raw_value) FROM catalog_product_identifiers i
    WHERE i.catalog_product_id = cp.id AND i.identifier_type IN ('manufacturer_article', 'supplier_article')) AS article,
  (SELECT st.sterbrust_product_id FROM sterbrust_products st WHERE st.catalog_product_id = cp.id ORDER BY st.id LIMIT 1) AS site_product_id,
  EXISTS (SELECT 1 FROM sterbrust_products st JOIN brands bb ON bb.normalized_name = st.normalized_brand
    WHERE bb.id = cp.brand_id) AS brand_seen_on_site
FROM catalog_products cp LEFT JOIN brands b ON b.id = cp.brand_id
"""


class PostgresSkuReader:
    def __init__(self, config, *, connection_factory: Callable | None = None):
        self.config = config
        self.connection_factory = connection_factory

    def _connect(self):
        import psycopg
        return (self.connection_factory or read_only_connect)(self.config, autocommit=True,
                                                              row_factory=psycopg.rows.dict_row)

    def _all(self, sql: str, params: dict | tuple = ()) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute(sql, params)
            return list(q.fetchall())

    def _one(self, sql: str, params: dict | tuple = ()) -> dict | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ products

    def search_products(self, query: str, limit: int | None = None, offset: int | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        pattern = like_pattern(query.strip())
        return self._all("""
            WITH hits AS (
              SELECT cp.id FROM catalog_products cp
              WHERE cp.name ILIKE %(q)s
                 OR EXISTS (SELECT 1 FROM catalog_product_identifiers i WHERE i.catalog_product_id = cp.id AND i.raw_value ILIKE %(q)s)
                 OR EXISTS (SELECT 1 FROM brands b WHERE b.id = cp.brand_id AND b.normalized_name ILIKE %(q)s)
                 OR EXISTS (SELECT 1 FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id
                            WHERE sp.catalog_product_id = cp.id AND (sp.sku ILIKE %(q)s OR s.code = %(code)s))
              ORDER BY cp.id LIMIT %(limit)s OFFSET %(offset)s)
            SELECT cp.id, cp.name, b.normalized_name AS brand,
              (SELECT count(*) FROM source_products sp WHERE sp.catalog_product_id = cp.id) AS supplier_cards,
              (SELECT st.sterbrust_product_id FROM sterbrust_products st WHERE st.catalog_product_id = cp.id ORDER BY st.id LIMIT 1) AS site_product_id
            FROM hits h JOIN catalog_products cp ON cp.id = h.id LEFT JOIN brands b ON b.id = cp.brand_id ORDER BY cp.id""",
                         {"q": pattern, "code": query.strip(), "limit": limit + 1, "offset": offset})

    def product(self, product_id: int) -> dict | None:
        base = self._one("SELECT cp.id, cp.name, b.normalized_name AS brand FROM catalog_products cp "
                         "LEFT JOIN brands b ON b.id = cp.brand_id WHERE cp.id = %s", (product_id,))
        if base is None:
            return None
        base["identifiers"] = self._all("SELECT identifier_type, raw_value, reliability FROM catalog_product_identifiers "
                                        "WHERE catalog_product_id = %s ORDER BY identifier_type, id", (product_id,))
        base["site"] = self._all("SELECT sterbrust_product_id, name, product_url, active, category_name, last_synced_at "
                                 "FROM sterbrust_products WHERE catalog_product_id = %s ORDER BY id", (product_id,))
        cards = self._all("""
            SELECT sp.id, s.code AS supplier_code, sp.sku, sp.name, sp.source_url, sp.active, sp.last_seen_at,
              coalesce(length(sp.description_text), 0) AS description_len,
              (SELECT count(*) FROM product_properties p WHERE p.source_product_id = sp.id) AS properties,
              (SELECT count(*) FROM product_media m WHERE m.source_product_id = sp.id AND m.media_type = 'image') AS images,
              (SELECT m.status FROM product_matches m WHERE m.source_product_id = sp.id ORDER BY m.id DESC LIMIT 1) AS match_status,
              (SELECT ch.writer_mode FROM supply_channels.supplier_channels ch WHERE ch.supplier_id = sp.supplier_id) AS writer_mode
            FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id
            WHERE sp.catalog_product_id = %s ORDER BY sp.id""", (product_id,))
        offers = self._all("""
            SELECT o.id, o.source_product_id, o.price, o.old_price, o.currency, o.availability_normalized, o.quantity,
                   o.active, o.last_seen_at, o.source_file_id
            FROM offers o JOIN source_products sp ON sp.id = o.source_product_id
            WHERE sp.catalog_product_id = %s ORDER BY o.source_product_id, o.id""", (product_id,))
        by_card: dict[int, list] = {}
        for offer in offers:
            by_card.setdefault(offer["source_product_id"], []).append(offer)
        for card in cards:
            card["offers"] = by_card.get(card["id"], [])
        base["cards"] = cards
        return base

    def facts_page(self, *, supplier: str | None = None, brand: str | None = None, on_site_only: bool = True,
                   gap: str | None = None, limit: int | None = None, offset: int | None = None,
                   product_ids: list[int] | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        where, params = [], {"limit": limit + 1, "offset": offset}
        if product_ids is not None:
            where.append("cp.id = ANY(%(ids)s)"); params["ids"] = list(product_ids)
        if supplier:
            where.append("EXISTS (SELECT 1 FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id "
                         "WHERE sp.catalog_product_id = cp.id AND s.code = %(supplier)s)"); params["supplier"] = supplier
        if brand:
            where.append("b.normalized_name = %(brand)s"); params["brand"] = brand
        if on_site_only:
            where.append("EXISTS (SELECT 1 FROM sterbrust_products st WHERE st.catalog_product_id = cp.id)")
        sql = FACTS_SQL + (" WHERE " + " AND ".join(where) if where else "")
        gap_filter = {"no_images": "f.images = 0", "no_description": "f.description_len = 0",
                      "few_properties": "f.properties < 5"}.get(gap or "")
        outer = f"SELECT * FROM ({sql}) f" + (f" WHERE {gap_filter}" if gap_filter else "") + \
                " ORDER BY f.id LIMIT %(limit)s OFFSET %(offset)s"
        return self._all(outer, params)

    def unmatched_site_products(self, limit: int | None = None, offset: int | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        return self._all("""
            SELECT st.sterbrust_product_id, st.name, st.normalized_brand AS brand, st.category_name, st.product_url
            FROM sterbrust_products st
            WHERE NOT EXISTS (SELECT 1 FROM source_products sp WHERE sp.catalog_product_id = st.catalog_product_id)
            ORDER BY st.id LIMIT %s OFFSET %s""", (limit + 1, offset))

    # ------------------------------------------------------------------ coverage

    def coverage(self, group_by: str, limit: int | None = None) -> list[dict]:
        """Up to ``limit`` + 1 rows: the extra row tells the caller the list was cut."""
        limit, _ = page(limit, 0)
        if group_by == "supplier":
            return self._all("""
                SELECT s.code AS key, s.name AS label, count(*) AS total, count(sp.catalog_product_id) AS linked,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM sterbrust_products st
                                                 WHERE st.catalog_product_id = sp.catalog_product_id)) AS matched
                FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id WHERE sp.active
                GROUP BY s.code, s.name ORDER BY count(*) DESC, s.code LIMIT %s""", (limit + 1,))
        column = {"brand": "st.normalized_brand", "section": "st.category_name"}.get(group_by)
        if column is None:
            raise ValueError(group_by)
        return self._all(f"""
            SELECT coalesce({column}, '') AS key, coalesce({column}, '') AS label, count(*) AS total,
              count(*) AS linked,
              count(*) FILTER (WHERE EXISTS (SELECT 1 FROM source_products sp
                                             WHERE sp.catalog_product_id = st.catalog_product_id)) AS matched
            FROM sterbrust_products st WHERE coalesce(st.active, true)
            GROUP BY {column} ORDER BY count(*) DESC, 1 LIMIT %s""", (limit + 1,))

    # ------------------------------------------------------------------ review, channels, plans

    def review_cases(self, statuses: list[str], limit: int | None = None, offset: int | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        return self._all("""
            SELECT rc.id, rc.lifecycle_status, rc.priority_rank, rc.priority_reason, rc.automatic_decision,
                   rc.proposed_sterbrust_id, rc.opened_at, sp.id AS source_product_id, sp.name, sp.sku, s.code AS supplier_code
            FROM review_cases rc JOIN source_products sp ON sp.id = rc.source_product_id
            JOIN suppliers s ON s.id = sp.supplier_id
            WHERE rc.lifecycle_status = ANY(%s) ORDER BY rc.priority_rank, rc.id LIMIT %s OFFSET %s""",
                         (statuses, limit + 1, offset))

    def field_policies(self) -> dict:
        return {
            "policies": self._all("SELECT p.field_kind, p.policy, p.first_publish_mode, p.min_match_level, p.needs_review "
                                  "FROM publisher.field_policies p JOIN publisher.targets t ON t.id = p.target_id "
                                  "WHERE t.code = %s ORDER BY p.field_kind", (TARGET,)),
            "foreign_writers": self._all("SELECT w.writer, w.scope, w.fields, w.source, w.seen_at FROM publisher.foreign_writers w "
                                         "JOIN publisher.targets t ON t.id = w.target_id WHERE t.code = %s ORDER BY w.writer", (TARGET,)),
            "locked_products": (self._one("SELECT count(*) AS n FROM publisher.product_locks l JOIN publisher.targets t "
                                          "ON t.id = l.target_id WHERE t.code = %s", (TARGET,)) or {"n": 0})["n"],
        }

    def plans(self, limit: int | None = None, offset: int | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        return self._all("SELECT id, kind, status, risk_level, source, summary, created_at, valid_until FROM publisher.plans "
                         "ORDER BY id DESC LIMIT %s OFFSET %s", (limit + 1, offset))

    def plan(self, plan_id: int, limit: int | None = None, offset: int | None = None) -> dict | None:
        limit, offset = page(limit, offset)
        head = self._one("SELECT id, kind, status, risk_level, source, summary, created_at, valid_until FROM publisher.plans "
                         "WHERE id = %s", (plan_id,))
        if head is None:
            return None
        head["items"] = self._all("SELECT id, target_ref_kind, target_ref_id, field_key, old_value, new_value, evidence, readiness, "
                                  "flags, decision, apply_state FROM publisher.plan_items WHERE plan_id = %s ORDER BY id "
                                  "LIMIT %s OFFSET %s", (plan_id, limit + 1, offset))
        return head

    def apply_run(self, run_id: int) -> dict | None:
        return self._one("SELECT id, plan_id, mode, status, items_total, items_applied, items_failed, items_stale, items_skipped, "
                         "started_at, finished_at FROM publisher.apply_runs WHERE id = %s", (run_id,))

    # ------------------------------------------------------------------ supplier reconcile

    def supplier(self, code: str) -> dict | None:
        return self._one("""SELECT s.id, s.code, s.name, ch.writer_mode, ch.channel_kind, ch.enabled
                            FROM suppliers s LEFT JOIN supply_channels.supplier_channels ch ON ch.supplier_id = s.id
                            WHERE s.code = %s""", (code,))

    def supplier_cards(self, supplier_id: int, limit: int | None = None, offset: int | None = None) -> list[dict]:
        limit, offset = page(limit, offset)
        return self._all("""
            SELECT sp.id AS source_product_id, sp.sku, sp.name, sp.catalog_product_id, st.sterbrust_product_id,
                   o.price, o.currency, o.quantity, o.availability_normalized, o.last_seen_at
            FROM source_products sp
            LEFT JOIN LATERAL (SELECT o.price, o.currency, o.quantity, o.availability_normalized, o.last_seen_at FROM offers o
                               WHERE o.source_product_id = sp.id AND o.active ORDER BY o.last_seen_at DESC, o.id DESC LIMIT 1) o ON true
            LEFT JOIN LATERAL (SELECT st.sterbrust_product_id FROM sterbrust_products st
                               WHERE st.catalog_product_id = sp.catalog_product_id ORDER BY st.id LIMIT 1) st ON true
            WHERE sp.supplier_id = %s AND sp.active ORDER BY sp.id LIMIT %s OFFSET %s""", (supplier_id, limit + 1, offset))

    def supplier_totals(self, supplier_id: int) -> dict:
        return self._one("""
            SELECT count(*) AS total, count(sp.catalog_product_id) AS linked,
              count(*) FILTER (WHERE EXISTS (SELECT 1 FROM sterbrust_products st
                                             WHERE st.catalog_product_id = sp.catalog_product_id)) AS on_site
            FROM source_products sp WHERE sp.supplier_id = %s AND sp.active""", (supplier_id,)) or {}

    def target_state(self, kind: str, ref_id: str) -> dict:
        """Lock, published values and writers of other systems for one target reference (ТЗ 8.2.1-8.2.3)."""
        lock = self._one("SELECT l.fields FROM publisher.product_locks l JOIN publisher.targets t ON t.id = l.target_id "
                         "WHERE t.code = %s AND l.target_ref_kind = %s AND l.target_ref_id = %s", (TARGET, kind, ref_id))
        published = self._all("SELECT s.field_key, s.value FROM publisher.published_state s JOIN publisher.targets t "
                              "ON t.id = s.target_id WHERE t.code = %s AND s.target_ref_kind = %s AND s.target_ref_id = %s",
                              (TARGET, kind, ref_id))
        return {"locked": lock is not None and not lock["fields"], "locked_fields": list(lock["fields"]) if lock else [],
                "published": {row["field_key"]: row["value"] for row in published}}

    def foreign_writers(self) -> list[dict]:
        return self.field_policies()["foreign_writers"]

    # ------------------------------------------------------------------ clients

    def client_by_hash(self, token_hash: str) -> dict | None:
        return self._one("SELECT id, name, scopes, enabled FROM publisher.mcp_clients WHERE token_hash = %s", (token_hash,))
