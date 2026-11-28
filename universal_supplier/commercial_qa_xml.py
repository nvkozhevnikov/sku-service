"""Read-only Stage 5D commercial diagnostic XML rows.

The database projection reads the current passive-commercial observation only.
It does not run selection, create a Sterbrust identity, or produce an ESOL
payload.  The legacy report projection remains for offline regression fixtures.
The CLI lives in scripts/generate_stage5d_commercial_qa_xml.py.
"""
from __future__ import annotations

import json
from pathlib import Path


CURRENT_COMMERCIAL_ROWS_SQL = """
SELECT sp.id AS source_product_id, sp.external_id, s.code AS supplier_code,
       sp.source_url, sp.canonical_url, sp.sku, sp.name, sp.brand_raw,
       sp.manufacturer_raw, sp.first_seen_at, sp.last_seen_at,
       sp.last_success_at, sp.last_changed_at, sp.last_http_status, sp.active,
       o.price_type, o.availability_raw, o.availability_normalized, o.quantity,
       co.price_state AS price_source, co.price_raw,
       CASE WHEN co.price_state = 'numeric_public' THEN co.price ELSE NULL END AS price,
       CASE WHEN co.price_state = 'numeric_public' THEN co.old_price ELSE NULL END AS old_price,
       CASE WHEN co.price_state = 'numeric_public' THEN co.currency ELSE NULL END AS currency
FROM suppliers s
JOIN source_products sp ON sp.supplier_id = s.id
JOIN offers o ON o.supplier_id = s.id AND o.source_product_id = sp.id
JOIN LATERAL (
    SELECT co.*
    FROM offer_commercial_observations co
    WHERE co.supplier_id = s.id
      AND co.source_product_id = sp.id
      AND COALESCE(co.region_code, '') = COALESCE(sp.raw_data ->> '_commercial_projection_region', '')
    ORDER BY co.observed_at DESC, co.id DESC
    LIMIT 1
) co ON true
WHERE s.code IN (%s, %s, %s)
ORDER BY s.code, sp.external_id
"""


def rows_from_payloads(payloads: list[dict]) -> list[dict]:
    """Keep only persisted source observations, deduplicated by supplier/ID."""
    rows: dict[tuple[str, str], dict] = {}
    for payload in payloads:
        for item in payload.get("rows", []):
            if item.get("result") != "PERSISTED":
                continue
            external_id = str(item.get("external_id") or "").strip()
            site = str(item.get("site") or "").strip()
            if not site or not external_id:
                raise ValueError("persisted report row has no site/external ID")
            model = item.get("parsed_model") or item.get("expected_model") or ""
            rows[(site, external_id)] = {
                # Stage 5C reports deliberately do not export database primary
                # keys.  Leave this blank instead of inventing one.
                "source_product_id": "",
                "external_id": external_id,
                "supplier_code": site,
                "source_url": item.get("requested_url"),
                "name": model,
                "own_model": model,
                "price": item.get("price"),
                "currency": item.get("currency"),
                "price_source": item.get("price_state"),
                "availability_normalized": item.get("availability") or "unknown",
                "description_text": "",
                "category": "",
                "evidence_ref": item.get("evidence_ref"),
            }
    return [rows[key] for key in sorted(rows)]


def rows_from_reports(paths: list[Path]) -> list[dict]:
    return rows_from_payloads([json.loads(path.read_text(encoding="utf-8")) for path in paths])


def rows_from_database_records(records: list[dict]) -> list[dict]:
    """Project only the current commercial observation without an identity claim."""
    rows: list[dict] = []
    for item in records:
        row = dict(item)
        price_state = str(row.get("price_source") or "")
        if price_state != "numeric_public":
            row["price"] = None
            row["old_price"] = None
            row["currency"] = None
        # No query in this diagnostic path joins matches or Sterbrust registry.
        row["confirmed_sterbrust_id"] = None
        row["decision"] = None
        row["own_model"] = row.get("sku") or row.get("name") or ""
        row["description_text"] = ""
        row["category"] = ""
        rows.append(row)
    return rows
