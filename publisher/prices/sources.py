"""Read price positions and their links from SKU.  Every statement is a SELECT; nothing here makes or changes a link.

``load`` returns what SKU holds now, one ``Candidate`` per active source position.  The executor calls it again for the
positions of an item right before a write and compares fingerprints.

``offers.active`` is not used: in contract mode it is always false (see price_lists/store.py).  The current offers of a card
are those of its latest crawl, and the append-only observation of the same moment decides whether the price is real: a
price that survived in ``offers`` while the last visit found none is an old value, not a fresh one.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping

from universal_supplier.link_checks import link_conflict_sql
from universal_supplier.price_lists.merge import LINK_ELSEWHERE
from universal_supplier.price_lists.parse import DIFFERENT_MODELS

from ..domain import types as t
from ..domain.policies import RELIABLE_STATUSES, STATUS_CONFLICT
from .model import Candidate, money, not_exact

SITE_URL = "https://sterbrust.com"
OPEN_CASES = ("OPEN", "ASSIGNED", "POSTPONED", "REOPENED_SOURCE_CHANGED")
EXISTING_DECISIONS = ("EXACT_EXISTING", "HIGH_CONFIDENCE_EXISTING")
OBSERVED_CODES = {"price_on_request": "PRICE_NOT_EXACT", "ambiguous": "PRICE_NOT_EXACT", "missing": "NO_PRICE",
                  "parse_error": "NO_PRICE", "zero_invalid": "NO_PRICE"}


@dataclass(frozen=True)
class Snapshot:
    ref: str                                     # 'run:12', 'price_run:15', '' when there is none
    rows: int
    taken_at: datetime | None = None
    info: Mapping[str, Any] | None = None


SUPPLIER_SQL = """
SELECT sp.id, sp.external_id, sp.sku, sp.name, sp.brand_raw, coalesce(sp.canonical_url, sp.source_url) AS url,
  sp.catalog_product_id, s.code AS supplier_code,
  pm.id AS match_id, pm.status AS match_status, pm.match_method, pm.catalog_product_id AS match_catalog_id, pm.auto_accepted,
  pm.conflicts <> '{}'::jsonb AS match_conflicts,
  pid.decision AS identity_decision, pid.best_sterbrust_id, pid.own_model,
  rc.id AS case_id, rc.lifecycle_status AS case_status, rc.proposed_sterbrust_id, rc.priority_reason, rc.automatic_decision,
  lk.id AS link_conflict_id,
  rd.id AS decision_id, rd.decision_class, rd.sterbrust_product_id AS decided_site_id,
  coalesce(site.items, '[]'::json) AS site_items, coalesce(rej.ids, '{}') AS rejected_ids,
  coalesce(ofr.items, '[]'::json) AS offers,
  obs.price_state, obs.price AS obs_price, obs.currency AS obs_currency, obs.observed_at AS obs_at, obs.price_raw AS obs_raw
FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id
LEFT JOIN product_matches pm ON pm.source_product_id = sp.id AND pm.is_current
LEFT JOIN product_identity_decisions pid ON pid.source_product_id = sp.id
LEFT JOIN review_cases rc ON rc.source_product_id = sp.id
LEFT JOIN LATERAL {link_conflict} lk ON true
LEFT JOIN LATERAL (SELECT d.id, d.decision_class, d.sterbrust_product_id FROM review_decisions d
                   WHERE d.review_case_id = rc.id AND d.source_product_id = sp.id AND d.decision_class <> 'POSTPONED'
                   ORDER BY d.created_at DESC, d.id DESC LIMIT 1) rd ON true
LEFT JOIN LATERAL (SELECT json_agg(json_build_object('id', st.sterbrust_product_id, 'name', st.name, 'url', st.product_url)
                                   ORDER BY st.sterbrust_product_id) AS items
                   FROM sterbrust_products st WHERE st.catalog_product_id = sp.catalog_product_id) site ON true
LEFT JOIN LATERAL (SELECT array_agg(cr.sterbrust_product_id) AS ids FROM candidate_rejections cr WHERE cr.source_product_id = sp.id) rej ON true
LEFT JOIN LATERAL (SELECT json_agg(json_build_object('id', o.id, 'price', o.price::text, 'currency', o.currency, 'raw', o.price_raw,
                                                     'at', o.last_success_at, 'file', o.source_file_id, 'row', o.source_row_no) ORDER BY o.id) AS items
                   FROM offers o WHERE o.source_product_id = sp.id
                     AND o.last_seen_at = (SELECT max(o2.last_seen_at) FROM offers o2 WHERE o2.source_product_id = sp.id)) ofr ON true
LEFT JOIN LATERAL (SELECT b.price_state, b.price, b.currency, b.observed_at, b.price_raw FROM offer_commercial_observations b
                   WHERE b.source_product_id = sp.id ORDER BY b.observed_at DESC, b.id DESC LIMIT 1) obs ON true
WHERE s.code = %(code)s AND sp.active {ids}
ORDER BY sp.id
""".replace("{link_conflict}", link_conflict_sql("sp.id", "sp.catalog_product_id"))


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def supplier_link(row: Mapping[str, Any]) -> tuple[str, str | None, str]:
    """``(match_code, site product id, how)``: '' only for a link the acting matching policy proves (effective_identity)."""
    site = {item["id"]: item for item in row["site_items"]}
    if row.get("link_conflict_id") and row["decision_class"] not in ("MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY"):
        return "MATCH_AMBIGUOUS", None, "EXISTING_LINK_CONFLICT"   # a fresh check contradicts the saved link
    if row["case_status"] == "REOPENED_SOURCE_CHANGED":
        return "MATCH_AMBIGUOUS", None, "REOPENED"           # the card changed after the decision
    if row["decision_class"] == "MANUAL_CONFIRMED":
        target = row["decided_site_id"]
        if target in site:
            return "", target, "MANUAL_CONFIRMED"
        return "MATCH_AMBIGUOUS", None, "MANUAL_NOT_APPLIED"
    if row["decision_class"] in ("MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY"):
        return "NEEDS_MATCH", None, row["decision_class"]
    status = row["match_status"]
    if status == STATUS_CONFLICT:
        return "MATCH_AMBIGUOUS", None, status
    if status not in RELIABLE_STATUSES or row["catalog_product_id"] is None:
        return "NEEDS_MATCH", None, status or "UNLINKED"
    if row["match_catalog_id"] != row["catalog_product_id"] or not row["auto_accepted"] or row["match_conflicts"]:
        return "MATCH_AMBIGUOUS", None, status
    if row["case_status"] in OPEN_CASES:
        return "MATCH_AMBIGUOUS", None, "OPEN_REVIEW"
    if not site:
        return "NEEDS_MATCH", None, "NOT_ON_SITE"
    if len(site) > 1:
        return "MATCH_AMBIGUOUS", None, "SEVERAL_CARDS"
    target = next(iter(site))
    if target in row["rejected_ids"]:
        return "MATCH_AMBIGUOUS", None, "REJECTED_BY_OPERATOR"
    if row["identity_decision"] is not None and (row["identity_decision"] not in EXISTING_DECISIONS or row["best_sterbrust_id"] != target):
        return "MATCH_AMBIGUOUS", None, "IDENTITY_DISAGREES"
    return "", target, status


def supplier_price(row: Mapping[str, Any]) -> tuple[Any, str | None, str, datetime | None, dict]:
    """``(price, currency, problem code, observed at, evidence)`` of a card."""
    offers = row["offers"]
    evidence = {"offers": [o["id"] for o in offers], "file": next((o["file"] for o in offers if o["file"]), None),
                "file_row": next((o["row"] for o in offers if o["row"]), None)}
    seen = [x for x in (_time(o["at"]) for o in offers) if x is not None]
    at = max(seen) if seen else None
    observed = row["obs_at"] is not None and (at is None or row["obs_at"] >= at)
    if observed:
        at = row["obs_at"]
        if row["price_state"] != "numeric_public":
            return None, None, OBSERVED_CODES.get(row["price_state"], "NO_PRICE"), at, evidence
    if any(not_exact(raw) for raw in [*(o["raw"] for o in offers), row["obs_raw"] if observed else None]):
        return None, None, "PRICE_NOT_EXACT", at, evidence
    prices = {(money4(o["price"]), o["currency"]) for o in offers if o["price"] is not None}
    if not prices:
        return None, None, "NO_PRICE", at, evidence
    if observed:
        prices.add((row["obs_price"].normalize(), row["obs_currency"]))
    if len(prices) > 1:
        return None, None, "SOURCE_CONFLICT", at, evidence
    price, currency = next(iter(prices))
    return price, currency, "", at, evidence


def money4(text: str):
    from decimal import Decimal
    return Decimal(text).normalize()


class SupplierSource:
    """Cards and offers of one supplier (crawl or file channel)."""

    def __init__(self, q, code: str):
        self.q, self.code, self.scope = q, code, f"supplier:{code}"

    def _runs(self) -> list[dict]:
        self.q.execute("""SELECT r.id, r.status, r.started_at, r.finished_at FROM crawl_runs r JOIN suppliers s ON s.id = r.supplier_id
                          WHERE s.code = %s AND r.crawl_type <> 'identity_validation' ORDER BY r.started_at DESC LIMIT 500""", (self.code,))
        return list(self.q.fetchall())

    def snapshot(self) -> Snapshot:
        self.q.execute("SELECT count(*) AS n FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id WHERE s.code = %s AND sp.active",
                       (self.code,))
        rows = self.q.fetchone()["n"]
        last = next((r for r in self._runs() if r["finished_at"] is not None and r["status"] in ("succeeded", "partial")), None)
        return Snapshot(f"run:{last['id']}" if last else "", rows, last["finished_at"] if last else None,
                        {"run_status": last["status"]} if last else {})

    def load(self, refs: Iterable[str] | None = None) -> list[Candidate]:
        params: dict[str, Any] = {"code": self.code}
        if refs is not None:
            params["ids"] = [int(r.split(":", 1)[1]) for r in refs]
        self.q.execute(SUPPLIER_SQL.replace("{ids}", "" if refs is None else "AND sp.id = ANY(%(ids)s)"), params)
        rows = list(self.q.fetchall())
        runs = self._runs()
        files = {o["file"] for r in rows for o in r["offers"] if o["file"]}
        ingested: set[int] = set()
        if files:
            self.q.execute("SELECT id FROM supply_channels.source_files WHERE id = ANY(%s) AND status = 'INGESTED'", (list(files),))
            ingested = {r["id"] for r in self.q.fetchall()}
        return [self._candidate(row, runs, ingested) for row in rows]

    def load_targets(self, site_ids: Iterable[str]) -> list[Candidate]:
        """Positions of this supplier whose card is tied to the given site products."""
        self.q.execute("""SELECT DISTINCT sp.id FROM source_products sp JOIN suppliers s ON s.id = sp.supplier_id
                          JOIN sterbrust_products st ON st.catalog_product_id = sp.catalog_product_id
                          WHERE s.code = %s AND sp.active AND st.sterbrust_product_id = ANY(%s)""", (self.code, list(site_ids)))
        ids = [f"sp:{r['id']}" for r in self.q.fetchall()]
        return self.load(ids) if ids else []

    def _candidate(self, row: Mapping[str, Any], runs: list[dict], ingested: set[int]) -> Candidate:
        code, target, how = supplier_link(row)
        price, currency, problem, at, evidence = supplier_price(row)
        if evidence["file"]:
            complete, run_id = evidence["file"] in ingested, None
        else:
            run = next((r for r in runs if at and r["started_at"] <= at and (r["finished_at"] is None or at <= r["finished_at"])), None)
            complete, run_id = bool(run and run["status"] == "succeeded"), run["id"] if run else None
        hints = [{"kind": "product", "id": i["id"], "name": i["name"], "url": i["url"] or ""} for i in row["site_items"]] if code else []
        proposed = row["proposed_sterbrust_id"]
        if code and proposed and proposed not in {h["id"] for h in hints}:
            hints.append({"kind": "product", "id": proposed, "name": "", "url": "", "reason": row["priority_reason"] or row["automatic_decision"]})
        return Candidate(
            scope=self.scope, source_ref=f"sp:{row['id']}", article=row["sku"] or row["external_id"] or "", model=row["own_model"] or "",
            name=row["name"], brand=row["brand_raw"] or "", source_url=row["url"] or "", source_product_id=row["id"], price=price,
            currency=currency, price_code=problem, observed_at=at, complete=complete, ref=t.TargetRef(t.KIND_PRODUCT, target) if target else None,
            match_code=code, match_status=how, candidates=tuple(hints),
            review_url=f"/review/{row['case_id']}" if row["case_id"] else "/automatic-matching",
            evidence={**evidence, "run": run_id, "match_id": row["match_id"], "link_conflict_id": row.get("link_conflict_id"), "decision_id": row["decision_id"]})


PRICE_RUN_SQL = """
SELECT r.id, r.started_at, r.source_sha256, r.fx, r.parent_run_id, r.trigger, r.profile_version_id, p.id AS profile_id, p.brand_id,
       coalesce(b.display_name, '') AS brand
FROM price_runs r JOIN price_profiles p ON p.id = r.profile_id LEFT JOIN price_brands b ON b.id = p.brand_id
WHERE p.code = %s AND r.status = 'READY' AND r.trigger <> 'test' AND coalesce(r.summary->>'stage', 'full') = 'full'
ORDER BY r.id DESC LIMIT 1"""
# A re-processed run reads an old file: its prices are as old as the run that received the file.
RECEIVED_SQL = """
WITH RECURSIVE chain AS (
  SELECT id, parent_run_id, trigger, started_at FROM price_runs WHERE id = %s
  UNION ALL SELECT r.id, r.parent_run_id, r.trigger, r.started_at FROM price_runs r JOIN chain c ON r.id = c.parent_run_id
  WHERE c.trigger IN ('reprocess', 'reprocess_new_rate'))
SELECT min(started_at) AS received_at FROM chain"""

KAMI_CODES = {"NEW_CANDIDATE": "NEEDS_MATCH", "PRICE_ONLY": "NEEDS_MATCH", "PARENT_WITH_OFFERS": "NEEDS_OFFER_MATCH", "CONFLICT": "MATCH_AMBIGUOUS"}


class PriceListSource:
    """Rows of the last READY run of a price profile.  The price is already rubles, converted and rounded by that module."""

    def __init__(self, q, code: str):
        self.q, self.code, self.scope = q, code, f"prices:{code}"

    def _run(self) -> dict | None:
        self.q.execute(PRICE_RUN_SQL, (self.code,))
        run = self.q.fetchone()
        if run:
            self.q.execute(RECEIVED_SQL, (run["id"],))
            run["received_at"] = self.q.fetchone()["received_at"]
        return run

    def _rows(self, run: dict) -> list[dict]:
        """Both row tables as one shape; «Нет в прайсе» is a site card, not a position of the source."""
        if run["brand_id"] is None:
            self.q.execute("""SELECT article_key AS key, article, status, target_kind, target_id, parent_id, price_rub::text AS price, '' AS name,
                                reasons, warnings, '[]'::jsonb AS refs FROM price_run_rows WHERE run_id = %s AND status <> 'NOT_IN_PRICE' ORDER BY id""", (run["id"],))
        else:
            self.q.execute("""SELECT row_key AS key, coalesce("values"->>'_article', row_key) AS article, status, target_kind, target_id, parent_id,
                                "values"->>'_price_rub' AS price, coalesce(source_values->>'name', '') AS name, reasons, warnings,
                                coalesce("values"->'_candidates', '[]'::jsonb) AS refs, sheet, source_row
                              FROM price_run_generic_rows WHERE run_id = %s AND status <> 'NOT_IN_PRICE' ORDER BY id""", (run["id"],))
        return list(self.q.fetchall())

    def snapshot(self) -> Snapshot:
        run = self._run()
        if run is None:
            return Snapshot("", 0)
        return Snapshot(f"price_run:{run['id']}", len(self._rows(run)), run["received_at"], {"sha256": run["source_sha256"], "fx": run["fx"]})

    def load(self, refs: Iterable[str] | None = None) -> list[Candidate]:
        run = self._run()
        if run is None:
            return []
        self.q.execute("SELECT code, target_kind, target_id FROM price_match_links WHERE profile_id = %s AND active", (run["profile_id"],))
        links = {r["code"]: (r["target_kind"], r["target_id"]) for r in self.q.fetchall()}
        seen: dict[str, int] = {}
        result = []
        for row in self._rows(run):
            seen[row["key"]] = seen.get(row["key"], 0) + 1
            result.append(self._candidate(run, row, links, seen[row["key"]]))
        wanted = None if refs is None else set(refs)
        return result if wanted is None else [c for c in result if c.source_ref in wanted]

    def load_targets(self, site_ids: Iterable[str]) -> list[Candidate]:
        wanted = set(site_ids)
        return [c for c in self.load() if c.ref is not None and c.ref.id in wanted]

    def _candidate(self, run: dict, row: dict, links: dict, number: int) -> Candidate:
        status, reasons, linked = row["status"], set(row["reasons"] or []), "LINKED_IN_SKU" in (row["warnings"] or [])
        ref = t.TargetRef(row["target_kind"], str(row["target_id"])) if row["target_id"] and row["target_kind"] else None
        match_code = price_code = ""
        if status in ("UPDATE", "NO_CHANGE", "NO_PRICE"):
            price_code = "NO_PRICE" if status == "NO_PRICE" else ""
            if ref is None:
                match_code = "NEEDS_MATCH"
            elif linked and links.get(row["key"]) != (row["target_kind"], row["target_id"]):
                match_code = "NEEDS_MATCH"                    # the link was removed or changed after the run
        elif DIFFERENT_MODELS in reasons and ref is not None:
            price_code = DIFFERENT_MODELS                     # the link is proven, the price is not: two machines share the article
        elif status in KAMI_CODES:
            match_code = KAMI_CODES[status]
        elif status == "NOT_FOUND" or "LINK_REQUIRED" in reasons:
            match_code = "NEEDS_MATCH"
        elif "TARGET_PARENT_HAS_OFFERS" in reasons:
            match_code = "NEEDS_OFFER_MATCH"
        elif "TARGET_SHARED" in reasons and ref is not None:
            price_code = "TARGET_SHARED"
        elif reasons & {"CURRENCY_MISSING", "CURRENCY_UNKNOWN"} and ref is not None:
            price_code = "UNKNOWN_CURRENCY"
        elif "IN_REPAIR" in reasons and ref is not None:
            price_code = "NO_PRICE"
        else:
            match_code = "MATCH_AMBIGUOUS"
        how = "LINKED_IN_SKU" if linked else status
        if match_code and row["key"] in links:
            how = "LINK_SAVED_REPROCESS"                       # the link exists now: process the price list again
        generic = run["brand_id"] is not None
        return Candidate(
            scope=self.scope, source_ref=f"row:{row['key']}#{number}", article=row["article"], name=row["name"], brand=run["brand"],
            price=money4(row["price"]) if row["price"] else None, currency="RUB" if row["price"] else None,
            price_code=price_code or ("" if row["price"] else "NO_PRICE"), observed_at=run["received_at"],
            ref=None if match_code else ref, parent_id=str(row["parent_id"]) if row["parent_id"] else None, match_code=match_code, match_status=how,
            review_url=f"/prices/{self.code}/links" if generic else f"/prices/{self.code}/runs/{run['id']}",
            candidates=tuple({"kind": k, "id": i, "name": "", "url": ""} for k, _, i in (str(x).partition(":") for x in row["refs"]) if i),
            evidence={"price_run": run["id"], "sha256": run["source_sha256"], "profile_version": run["profile_version_id"], "fx": run["fx"],
                      "sheet": row.get("sheet", ""), "row": row.get("source_row"),
                      **({"link_differs": True} if LINK_ELSEWHERE in (row["warnings"] or []) else {})})


def source_for(q, scope: str):
    kind, _, code = scope.partition(":")
    return {"supplier": SupplierSource, "prices": PriceListSource}[kind](q, code)
