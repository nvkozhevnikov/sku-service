"""Dry run: SKU positions + the site as it is now -> an immutable plan (ТЗ E2.1 §4, §5, §7.2).  Never writes to the site."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from universal_supplier.price_lists.fx import CbrRateProvider, FxError, moscow_today

from ..domain import types as t
from ..domain.price_rule import Fx
from ..domain.rules import value_hash
from ..domain.thresholds import DEFAULT
from . import codes
from .claims import Claims
from .model import REGIONAL_GROUPS, Candidate, RuleSettings, change_pct, final_price, fingerprint, price_text
from .site import PriceReader, PriceRow, base_row, counted_variants, element_problem, parent_prices, regional_rows
from .sources import Snapshot


@dataclass
class Row:
    candidate: Candidate
    code: str = ""
    detail: str = ""
    new: Decimal | None = None
    old: Decimal | None = None
    pct: Decimal | None = None
    duplicate: bool = False
    target_name: str = ""
    target_url: str = ""
    item: int | None = None                      # index in ``BuiltPlan.items``
    evidence: dict = field(default_factory=dict)
    regional: list[PriceRow] = field(default_factory=list)      # existing MSK / SPB records the rule keeps equal to BASE

    @property
    def regional_view(self) -> list[dict]:
        return [{"group": r.group_id, "name": REGIONAL_GROUPS[r.group_id], "price": price_text(r.price)} for r in self.regional]

    @property
    def bucket(self) -> str:
        return codes.bucket(self.code)


@dataclass
class Item:
    ref: t.TargetRef
    old: str | None                              # None: there is no price record yet
    new: str
    readiness: str
    flags: tuple[str, ...]
    evidence: dict
    base_fingerprint: str


@dataclass
class BuiltPlan:
    rows: list[Row]
    items: list[Item]
    summary: dict
    blockers: list[str]
    content_sha256: str = ""


def load_rates(candidates: list[Candidate], rule: RuleSettings, transport, now: datetime) -> tuple[dict[str, Fx], dict, bool]:
    """CBR rates for the currencies in use, one request.  ``(rates, evidence, failed)``."""
    wanted = {c.currency for c in candidates if not c.price_code and c.currency in ("USD", "EUR", "CNY")} if rule.allow_fx and rule.is_supplier else set()
    if not wanted:
        return {}, {}, False
    provider = CbrRateProvider(transport, moscow_today(now))
    rates, evidence, failed = {}, {}, False
    for currency in sorted(wanted):
        try:
            rate = provider.rate(currency)
        except FxError:
            failed = True
            continue
        rates[currency] = Fx(rate.per_unit, rate.rate_date)
        evidence[currency] = rate.as_dict()
    return rates, evidence, failed


WRITING = ("READY", "THRESHOLD_REVIEW", "REGIONAL_DIFFERS", "LINK_DIFFERS", "FIRST_PRICE")


def foresee_parents(reader: PriceReader, writing: Mapping[t.TargetRef, Row], base_group: int) -> dict[t.TargetRef, dict]:
    """The site recalculates the parent of a written offer.  What it will show once every offer of this plan is written."""
    offers = {ref: row for ref, row in writing.items() if ref.kind == t.KIND_OFFER}
    if not offers:
        return {}
    variants = reader.variants(row.evidence["parent_id"] for row in offers.values())
    counted = {parent: counted_variants(found) for parent, found in variants.items()}
    rows = reader.price_rows([*counted, *(i for ids in counted.values() for i in ids or ())])
    groups = {ref: [base_group, *(r.group_id for r in row.regional)] for ref, row in offers.items()}
    new = {(ref.id, group): row.new for ref, row in offers.items() for group in groups[ref]}
    result = {}
    for ref, row in offers.items():
        parent = row.evidence["parent_id"]
        ids = counted[parent]
        prices = None if ids is None else parent_prices(rows[parent], ids, rows, groups[ref], new)
        result[ref] = {"id": parent, "counted": ids, "prices": None if prices is None else [
            {"group": p.group, "price": None if p.old is None else price_text(p.old), "new": price_text(p.new)} for p in prices]}
    return result


def build(q, reader: PriceReader, rule: RuleSettings, rules: Mapping[str, RuleSettings], candidates: list[Candidate], snapshot: Snapshot, *,
          target_id: int, base_group: int, published: Mapping[t.TargetRef, str], uncertain: set[t.TargetRef], previous_rows: int | None,
          now: datetime, cbr_transport=None) -> BuiltPlan:
    today = moscow_today(now)
    blockers: list[str] = []
    if not snapshot.ref:
        blockers.append("NO_SNAPSHOT")
    if not candidates:
        blockers.append("NO_ROWS")
    if rule.missing:
        blockers.append("NO_PRICE_RULE")
    if previous_rows and rule.max_rows_drop_share is not None and Decimal(previous_rows - len(candidates)) / previous_rows > rule.max_rows_drop_share:
        blockers.append("ROWS_DROP")
    fx, fx_evidence, fx_failed = load_rates(candidates, rule, cbr_transport, now)
    if fx_failed:
        blockers.append("FX_UNAVAILABLE")

    rows = [Row(c) for c in candidates]
    # 1. link and price from SKU
    for row in rows:
        c = row.candidate
        if c.match_code:
            row.code, row.detail = c.match_code, c.match_status

    # 2. the site: what the linked card really is, its prices, and whether the parent has offers
    refs = {row.candidate.ref for row in rows if not row.code}
    parents = reader.parents_with_offers() if refs else set()
    elements = reader.elements(refs, parents) if refs else {}
    prices = reader.price_rows(r.id for r in refs) if refs else {}
    owner = rule.effective_owner
    claims = Claims(q, rules, target_id=target_id, now=now, today=today, fx=fx)
    claims.load(refs, {ref: e.parent_id for ref, e in elements.items()})

    by_ref: dict[t.TargetRef, list[Row]] = defaultdict(list)
    for row in rows:
        c = row.candidate
        if row.code:
            continue
        element = elements.get(c.ref)
        if element:
            row.target_name = element.name
        problem = element_problem(element, c.ref, c.parent_id)
        if problem:
            row.code = problem
            if problem == "NEEDS_OFFER_MATCH":
                row.detail = "у товара на сайте есть ТП"
            continue
        base, problem = base_row(prices.get(c.ref.id, []), base_group)
        if base:
            row.old = base.price
            row.evidence["base"] = {"id": base.id, "group": base.group_id, "price": str(base.price), "currency": base.currency}
            row.evidence["parent_id"] = element.parent_id
        elif rule.create_first_price and c.ref.kind == t.KIND_PRODUCT and not prices.get(c.ref.id):
            # no record of any price type: the only case where a record is created, not changed (ADR-037)
            problem = ""
            row.evidence.update(base={"id": None, "group": base_group, "price": None, "currency": "RUB"}, parent_id=None)
        row.regional, regional_problem, where = regional_rows(prices.get(c.ref.id, []), rule.regional_groups)
        value, code, evidence = final_price(c, rule, now=now, today=today, fx=fx)
        row.evidence["price"] = evidence
        row.new = value
        if owner != "sku_rest" and rule.mode != "preview":
            row.code = "EXTERNAL_WRITER" if owner == "external" else "OWNER_HOLD"
        elif problem or code:
            row.code = problem or code
            row.detail = ", ".join(evidence.get("missing", ())) if code == "NO_PRICE_RULE" and not problem else ""
        elif regional_problem:
            row.code, row.detail = regional_problem, where
        if not row.code:
            by_ref[c.ref].append(row)

    # 3. one final price per site card
    for ref, group in sorted(by_ref.items()):
        lead = group[0]
        values = {row.new for row in group}
        code = detail = ""
        if len(values) > 1:
            code, detail = "TARGET_SHARED", ", ".join(sorted(map(price_text, values)))
        elif ref in uncertain:
            code = "UNCERTAIN_PENDING"
        else:
            code, detail = claims.verdict(rule, ref, lead.evidence["parent_id"], lead.new, lead.candidate.brand)
        if not code and ref in published and (lead.old is None or published[ref] != price_text(lead.old)):
            code, detail = "SITE_DRIFT", f"мы записали {published[ref]}" + (", а теперь цены на сайте нет" if lead.old is None else "")
        pct = None if lead.old is None else change_pct(lead.old, lead.new)
        if not code and lead.old is None:
            code = "FIRST_PRICE"
        elif not code:
            # BASE and its regional records are judged together: the largest change of the card decides
            pcts = [pct, *(change_pct(r.price, lead.new) for r in lead.regional)]
            biggest = None if None in pcts else max(map(abs, pcts))
            differs = any(r.price != lead.old for r in lead.regional)
            if lead.new == lead.old and not differs:
                code = "SKIP_UNCHANGED"
            elif biggest is not None and biggest < rule.price.min_change_pct:
                code = "BELOW_NOISE"
            elif biggest is None or biggest > rule.review_change_pct:
                code = "THRESHOLD_REVIEW"
                detail = codes.text("REGIONAL_DIFFERS") if differs else ""
            elif differs:
                code = "REGIONAL_DIFFERS"
            elif _link_differs(group):
                code = "LINK_DIFFERS"
            else:
                code = "READY"
        for number, row in enumerate(group):
            row.code, row.detail, row.pct, row.duplicate = code, detail, pct, number > 0

    # 4. the items, and what the site will make of the parents of the offers
    items: list[Item] = []
    foreseen = foresee_parents(reader, {ref: group[0] for ref, group in by_ref.items() if group[0].code in WRITING}, base_group)
    for ref, group in sorted(by_ref.items()):
        lead, pct = group[0], group[0].pct
        if ref in foreseen:
            code, detail = _judge_parent(lead, foreseen[ref]["prices"], rule)
            for row in group:
                row.code, row.detail = code, detail
        code = lead.code
        if code in WRITING:
            evidence = {
                "scope": rule.scope, "rule_version": rule.version, "snapshot": snapshot.ref,
                "sources": [{"ref": r.candidate.source_ref, "fingerprint": r.candidate.fingerprint, "article": r.candidate.article} for r in group],
                "observed_at": lead.candidate.observed_at.isoformat(), "brand": lead.candidate.brand, "price": lead.evidence["price"],
                "base": lead.evidence["base"], "parent_id": lead.evidence["parent_id"], "change_pct": None if pct is None else str(pct),
                "fx": fx_evidence.get(lead.candidate.currency), "link": dict(lead.candidate.evidence), "match": lead.candidate.match_status}
            if ref in foreseen:
                evidence["parent"] = foreseen[ref]
            if rule.regional_groups:
                evidence["regional"] = [{"id": r.id, "group": r.group_id, "price": price_text(r.price), "currency": r.currency, "new": price_text(lead.new)}
                                        for r in lead.regional]
                evidence["regional_missing"] = sorted(set(rule.regional_groups) - {r.group_id for r in lead.regional})
            flags = {"READY": (), "THRESHOLD_REVIEW": (t.BIG_DELTA,), "REGIONAL_DIFFERS": (t.REGIONAL_DIFFERS,),
                     "LINK_DIFFERS": (), "FIRST_PRICE": (t.FIRST_PRICE,)}[code]
            if _link_differs(group):
                flags = (*flags, t.LINK_DIFFERS)
            items.append(Item(ref, None if lead.old is None else price_text(lead.old), price_text(lead.new), "green" if code == "READY" else "yellow", flags, evidence,
                              fingerprint(lead.evidence["base"], snapshot.ref, *evidence.get("regional", ()))))
            for row in group:
                row.item = len(items) - 1

    counts = {name: 0 for name in codes.BUCKETS}
    by_code: dict[str, int] = defaultdict(int)
    for row in rows:
        counts[row.bucket] += 1
        by_code[row.code] += 1
    matched = len(rows) - counts[codes.NEEDS]
    comparable = len({r.candidate.ref for r in rows if r.bucket in (codes.READY, codes.REVIEW, codes.UNCHANGED)})
    if rule.max_changed_share is not None and comparable and len(items) > DEFAULT.first_run_items and Decimal(len(items)) / comparable > rule.max_changed_share:
        blockers.append("MASS_CHANGE")
    summary: dict[str, Any] = {
        "scope": rule.scope, "rule": rule.as_dict(), "owner": owner, "mode": rule.mode, "snapshot": snapshot.ref,
        "snapshot_at": snapshot.taken_at.isoformat() if snapshot.taken_at else None, "site_read_at": now.isoformat(),
        "rows": len(rows), "matched": matched, "buckets": counts, "codes": dict(sorted(by_code.items())),
        "unique_models": len({r.candidate.model or r.candidate.article for r in rows if r.candidate.model or r.candidate.article}),
        "unique_targets": len({r.candidate.ref for r in rows if r.candidate.ref and not r.candidate.match_code}),
        "targets_ready": sum(1 for i in items if i.readiness == "green"), "targets_review": sum(1 for i in items if i.readiness == "yellow"),
        "targets_unchanged": len({r.candidate.ref for r in rows if r.bucket == codes.UNCHANGED}),
        "duplicates": sum(1 for r in rows if r.duplicate), "blockers": blockers, "fx": fx_evidence, "site_requests": reader.requests}
    plan = BuiltPlan(rows, items, summary, blockers)
    plan.content_sha256 = fingerprint([(i.ref, i.old, i.new, i.readiness, i.evidence) for i in items],
                                      [(r.candidate.source_ref, r.code, r.new, r.old) for r in rows], rule.as_dict(), blockers)
    return plan


def _link_differs(group: list[Row]) -> bool:
    """The card was found by its article while the saved link of the supplier card leads elsewhere (ADR-038)."""
    return any(row.candidate.evidence.get("link_differs") for row in group)


def _judge_parent(lead: Row, prices: list[dict] | None, rule: RuleSettings) -> tuple[str, str]:
    """A large jump of the parent needs its own tick too: the buyer sees that price first."""
    if prices is None:
        return lead.code, "; ".join(filter(None, (lead.detail, "цену основной карточки заранее посчитать нельзя: запуск остановится, если сайт её изменит")))
    changes = [change_pct(Decimal(p["price"]), Decimal(p["new"])) for p in prices if p["price"] is not None and p["price"] != p["new"]]
    if any(c is None or abs(c) > rule.review_change_pct for c in changes):
        return "THRESHOLD_REVIEW", "; ".join(filter(None, (lead.detail, "цена основной карточки тоже изменится больше порога")))
    return lead.code, lead.detail


def item_key(target_code: str, plan_id: int, item: Item) -> str:
    """Bound to the plan and to the price record it was computed from, so A -> B -> A is three changes, not two (ТЗ E2.1 §7)."""
    return f"{target_code}:{item.ref.kind}:{item.ref.id}:{t.PRICE}:plan{plan_id}:{item.base_fingerprint[:16]}:{value_hash(item.new)[:16]}"
