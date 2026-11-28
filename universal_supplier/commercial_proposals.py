"""Diagnostic-only commercial matching proposals and proposal files.

Read-only matching proposals against a pinned GET-only registry, and
reproducible diagnostic XML/CSV/JSON built from that pinned evidence.
No PostgreSQL write, ESOL import, canonical selection or Bitrix request.
CLIs: scripts/generate_proposed_matching.py, scripts/generate_proposed_supplier_files.py.
"""

from __future__ import annotations

import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from universal_supplier.full_supplier_collection import FullManifest
from universal_supplier.matching_service import load_registry_from_csv
from universal_supplier.pinned import (
    STAGE4_DATABASE, STAGE4_HOST, STAGE4_PG_VERSION, STAGE4_PORT, STAGE4_ROLE, STAGE4_SYSTEM_ID,
)
from universal_supplier.proposal_export import build_proposal_tables, capture_review_rows
from universal_supplier.proposed_matching import classify_persisted_sources
from universal_supplier.stage6e import spreadsheet_safe_text, strip_xml_illegal
from sterbrust_matching.normalization import model_tokens, normalize_model


EXPECTED_REGISTRY_SHA256 = "aac0d70fea301468972bb652af7d264c690f25e2d5d0b72862925d19ae1402d0"
SOURCE_SQL = """
SELECT sp.id AS source_product_id, o.id AS offer_id, s.code AS supplier_code,
       sp.external_id, sp.name, sp.sku, sp.source_url, sp.canonical_url,
       sp.raw_data, sp.description_text, sp.last_http_status,
       o.availability_raw, o.availability_normalized,
       co.price_state, co.price, co.currency, co.observed_at
FROM source_products sp
JOIN suppliers s ON s.id=sp.supplier_id
JOIN offers o ON o.supplier_id=s.id AND o.source_product_id=sp.id AND o.offer_kind='default'
LEFT JOIN LATERAL (
    SELECT co.* FROM offer_commercial_observations co
    WHERE co.supplier_id=s.id AND co.source_product_id=sp.id
      AND COALESCE(co.region_code,'')=COALESCE(sp.raw_data->>'_commercial_projection_region','')
    ORDER BY co.observed_at DESC,co.id DESC LIMIT 1
) co ON true
WHERE s.code IN ('intervesp','beka_mak','beka_mak_tr')
ORDER BY s.code,sp.external_id
"""


def read_qa_rows(config=None, *, expected_system_identifier: int | None = None) -> tuple[dict, list[dict]]:
    import psycopg

    if config is None:
        kwargs = {"host": STAGE4_HOST, "port": STAGE4_PORT, "dbname": STAGE4_DATABASE,
                  "user": STAGE4_ROLE, "sslmode": "disable"}
        expected = (STAGE4_DATABASE, STAGE4_ROLE, STAGE4_PG_VERSION, False, STAGE4_SYSTEM_ID)
    else:
        if expected_system_identifier is None:
            raise ValueError("server read requires pinned system identifier")
        kwargs = config.kwargs()
        expected = (config.dbname, config.user, "17.11", False, expected_system_identifier)
    with psycopg.connect(**kwargs, autocommit=True,
                         options="-c default_transaction_read_only=on") as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(),current_user,current_setting('server_version'),"
                           "pg_is_in_recovery(),system_identifier FROM pg_control_system()")
            identity = cursor.fetchone()
            if identity != expected:
                raise RuntimeError("supplier database identity changed")
            cursor.execute(SOURCE_SQL)
            columns = [column.name for column in cursor.description]
            rows = [dict(zip(columns, values)) for values in cursor.fetchall()]
    return {"database": identity[0], "role": identity[1], "version": identity[2],
            "system_identifier": identity[4]}, rows


def prior_unresolved_urls(paths: list[Path], *, manifest_sha256: str | None = None) -> set[tuple[str, str]]:
    """A later stable parse cannot silently approve an earlier REVIEW identity."""
    unresolved: set[tuple[str, str]] = set()
    for path in paths:
        report = json.loads(path.read_text(encoding="utf-8"))
        if manifest_sha256 is not None and report.get("manifest_sha256") != manifest_sha256:
            raise RuntimeError(f"prior REVIEW report manifest changed: {path}")
        for row in report.get("rows", []):
            key = (str(row.get("source") or ""), str(row.get("url") or ""))
            if all(key) and row.get("status") in {"REVIEW", "AMBIGUOUS"}:
                unresolved.add(key)
    return unresolved


def classify_with_manifest(records: list[dict], manifest: FullManifest, registry,
                           *, prior_review_urls: set[tuple[str, str]] | None = None) -> tuple[list[dict], int]:
    """Quarantine persisted QA pilots not covered by the pinned full manifest."""
    expected_by_url = {(item.source, item.url): item.expected_model for item in manifest.candidates}
    in_manifest = []
    quarantined = []
    out_of_manifest = 0
    for record in records:
        key = (record["supplier_code"], record["source_url"])
        expected = expected_by_url.get(key)
        if expected is not None and key not in (prior_review_urls or set()):
            record["expected_model"] = expected
            in_manifest.append(record)
            continue
        if expected is None:
            out_of_manifest += 1
        # Historical QA pilots can be real captures without belonging to the
        # currently pinned full-run manifest. Preserve them as REVIEW, never
        # silently promote them to EXISTING or NEW.
        raw = record.get("raw_data") or {}
        model = str((raw.get("source_identity") or {}).get("raw_model") or record.get("sku") or "")
        quarantined.append({"source": record["supplier_code"], "external_id": record["external_id"],
                            "source_product_id": record["source_product_id"], "offer_id": record["offer_id"],
                            "source_url": record["source_url"], "name": record["name"],
                            "model": model, "execution": model, "model_key": normalize_model(model),
                            "new_candidate_id": "", "classification": "REVIEW", "sterbrust_product_id": "",
                            "proposed_sterbrust_id": "", "match_status": ("OUTSIDE_PINNED_MANIFEST" if expected is None
                                                                       else "PRIOR_REVIEW_PENDING_OPERATOR"),
                            "match_method": "none", "full_model_confirmed": False, "target_model_keys": [],
                            "match_conflicts": (["source_url_not_in_pinned_full_manifest"] if expected is None
                                                else ["prior_review_requires_manual_identity_confirmation"]),
                            "match_warnings": [], "price_state": record.get("price_state") or "",
                            "price": str(record["price"]) if record.get("price") is not None else None,
                            "currency": record.get("currency"),
                            "availability": record.get("availability_normalized") or "unknown",
                            "observed_at": str(record.get("observed_at") or "")})
    rows = classify_persisted_sources(in_manifest, registry) + quarantined
    rows.sort(key=lambda item: (item["source"], str(item["external_id"])))
    return rows, out_of_manifest


EXPECTED_SECTIONS_SHA256 = "a99ad9cb0a295b6a5d087095d56d7298f6a2c3d468e7066a8c085199bffd7355"
MATCHING_COLUMNS = ("source", "external_id", "model", "execution", "model_key", "new_candidate_id", "classification",
                    "sterbrust_product_id", "proposed_sterbrust_id", "match_status", "match_method",
                    "price_state", "price", "currency", "availability", "observed_at", "source_url",
                    "source_category", "match_conflicts", "match_warnings")


def _csv_cell(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, str):
        return spreadsheet_safe_text(strip_xml_illegal(value))
    return value


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _all_registry_model_keys(path: Path) -> set[str]:
    """Absence proof checks active *and inactive* canonical cards."""
    keys: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            model = normalize_model(row.get("model_raw") or "")
            if model:
                keys.add(model)
            if "beka" in str(row.get("brand_raw") or "").lower() or "beka" in str(row.get("name") or "").lower():
                keys.update(model_tokens(str(row.get("name") or "")))
    return keys


def _xml(kind: str, rows: list[dict], *, manifest_sha: str, registry_sha: str) -> bytes:
    root = ET.Element("UniversalSupplierProposal", {
        "kind": kind, "diagnosticOnly": "true", "esolPayload": "false",
        "manifestSha256": manifest_sha, "registrySha256": registry_sha,
    })
    for row in rows:
        product = ET.SubElement(root, "Product")
        fields = ("sterbrust_product_id", "new_candidate_id", "sterbrust_name", "model", "execution", "model_key",
                  "selected_source_proposed", "source_external_id", "price", "currency",
                  "availability", "observed_at", "source_url", "section_id", "section_path",
                  "source", "external_id", "proposed_name", "absence_evidence", "selection_status")
        for key in fields:
            value = row.get(key)
            if value not in (None, ""):
                ET.SubElement(product, key).text = str(value)
        for offer in row.get("all_source_offers", row.get("source_offers", [])):
            source = ET.SubElement(product, "SourceOffer")
            for key in ("source", "external_id", "model", "price_state", "price",
                        "currency", "availability", "observed_at", "source_url"):
                value = offer.get(key)
                if value not in (None, ""):
                    ET.SubElement(source, key).text = str(value)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def generate(*, matching_path: Path, registry_path: Path, sections_path: Path,
             run1_report_path: Path, output_dir: Path,
             manifest_path: Path | None = None,
             capture_report_paths: list[Path] | None = None) -> dict:
    if _sha(registry_path) != EXPECTED_REGISTRY_SHA256 or _sha(sections_path) != EXPECTED_SECTIONS_SHA256:
        raise RuntimeError("fresh GET-only Sterbrust registry or sections changed")
    matching = json.loads(matching_path.read_text(encoding="utf-8"))
    run1 = json.loads(run1_report_path.read_text(encoding="utf-8"))
    if (matching.get("manifest_sha256") != run1.get("manifest_sha256") or
            matching.get("registry_sha256") != EXPECTED_REGISTRY_SHA256):
        raise RuntimeError("matching, run and registry evidence do not agree")
    if not run1.get("started_at"):
        raise RuntimeError("RUN1 start time missing")
    freshness_after = datetime.fromisoformat(run1["started_at"])
    if freshness_after.tzinfo is None:
        raise RuntimeError("RUN1 start time has no timezone")
    registry = load_registry_from_csv(registry_path)
    sections = {int(item["id"]): item for item in json.loads(sections_path.read_text(encoding="utf-8"))}
    tables = build_proposal_tables(matching["rows"], registry.products,
                                   registry_model_keys=_all_registry_model_keys(registry_path),
                                   sections=sections, freshness_after=freshness_after)
    if manifest_path is not None:
        manifest = FullManifest.from_jsonable(json.loads(manifest_path.read_text(encoding="utf-8")))
        if manifest.sha256 != matching["manifest_sha256"]:
            raise RuntimeError("capture REVIEW manifest does not match matching evidence")
        capture_reports = [json.loads(path.read_text(encoding="utf-8"))
                           for path in capture_report_paths or [] if path.is_file()]
        if any(report.get("manifest_sha256") != manifest.sha256 for report in capture_reports):
            raise RuntimeError("capture REVIEW report manifest changed")
        tables["review"].extend(capture_review_rows(
            allowed_urls={(item.source, item.url) for item in manifest.candidates},
            discovery_reviews=list(manifest.review_urls), reports=capture_reports))
        tables["review"].sort(key=lambda row: (str(row.get("source")),
                                               str(row.get("external_id")), str(row.get("source_url"))))
    if any(row.get("sterbrust_product_id") for row in tables["new"]):
        raise RuntimeError("NEW proposal invented a Sterbrust product ID")
    output_dir.mkdir(parents=True, exist_ok=True)
    new_path = output_dir / "STERBRUST_CREATE_NEW_CANDIDATES.xml"
    existing_path = output_dir / "STERBRUST_UPDATE_EXISTING_PROPOSED.xml"
    csv_path = output_dir / "MATCHING_REPORT.csv"
    json_path = output_dir / "PROPOSAL_TABLES.json"
    existing_path.write_bytes(_xml("update_existing_proposed", tables["existing"],
                                   manifest_sha=matching["manifest_sha256"], registry_sha=EXPECTED_REGISTRY_SHA256))
    new_path.write_bytes(_xml("create_new_candidates", tables["new"],
                              manifest_sha=matching["manifest_sha256"], registry_sha=EXPECTED_REGISTRY_SHA256))
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MATCHING_COLUMNS)
        writer.writeheader()
        for row in sorted(matching["rows"], key=lambda item: (item["source"], item["external_id"])):
            writer.writerow({key: _csv_cell(row.get(key)) for key in MATCHING_COLUMNS})
    json_path.write_text(json.dumps({"diagnostic_only": True, "esol_payload": False,
                                     "manifest_sha256": matching["manifest_sha256"],
                                     "registry_sha256": EXPECTED_REGISTRY_SHA256,
                                     "sections_sha256": EXPECTED_SECTIONS_SHA256,
                                     "tables": tables}, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {"existing": len(tables["existing"]), "new": len(tables["new"]),
               "review": len(tables["review"]), "matching_rows": len(matching["rows"]),
               "files": {path.name: _sha(path) for path in (existing_path, new_path, csv_path, json_path)}}
    (output_dir / "PROPOSAL_SUMMARY.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
