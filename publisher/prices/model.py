"""Typed price rule and source position.  Pure: no database, no network."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping

from ..domain import types as t
from ..domain.price_rule import ALLOWED_CURRENCIES, Fx, PriceRule, SourcePrice, pick_typed, to_site_rub

KOPECK = Decimal("0.01")
MAX_PRICE = Decimal("1000000000")
SCOPE_RE = re.compile(r"^(supplier:[a-z][a-z0-9_]{0,63}|prices:[a-z][a-z0-9_-]{1,63})$")
REST_MODES = ("rest_manual", "rest_auto")
FINAL_PRICE_TYPES = ("RRP", "retail")
REGIONAL_GROUPS = {3: "MSK", 4: "SPB"}           # price types of the site that a rule may keep equal to BASE
# «от 1000», «1000–2000», «по запросу», «договорная»: text that is not one exact price
NOT_EXACT = re.compile(r"(^|[^а-яёa-z])(от|до|from)(?=[\s\d])|запрос|договор|уточня|звоните|\d\s*(?:-|–|—|\.\.+)\s*\d", re.I)


def money(value: Any) -> Decimal | None:
    """A site or source number as kopecks, or None when it is not an exact kopeck amount."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or abs(amount) > MAX_PRICE:
        return None
    rounded = amount.quantize(KOPECK, rounding=ROUND_HALF_UP)
    return rounded if rounded == amount else None


def price_text(value: Decimal) -> str:
    return format(value.quantize(KOPECK), "f")


def change_pct(old: Decimal, new: Decimal) -> Decimal | None:
    return None if old <= 0 else ((new - old) / old * 100).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str, sort_keys=True).encode()).hexdigest()


def not_exact(raw: str | None) -> bool:
    return bool(raw) and bool(NOT_EXACT.search(raw))


@dataclass(frozen=True)
class Candidate:
    """One source position as SKU holds it now: price evidence, link evidence, nothing decided about the site."""
    scope: str
    source_ref: str                              # stable id inside the scope: 'sp:123' or 'row:<key>'
    article: str = ""
    model: str = ""
    name: str = ""
    brand: str = ""
    source_url: str = ""
    source_product_id: int | None = None
    price: Decimal | None = None
    currency: str | None = None
    price_code: str = ""                         # a problem the source itself reports: NO_PRICE, PRICE_NOT_EXACT, ...
    observed_at: datetime | None = None
    complete: bool = True                        # seen in a complete run
    ref: t.TargetRef | None = None
    parent_id: str | None = None                 # expected parent of an offer
    match_code: str = ""                         # '' = proven link; otherwise NEEDS_MATCH / MATCH_AMBIGUOUS / NEEDS_OFFER_MATCH
    match_status: str = ""
    review_url: str = ""
    candidates: tuple[dict, ...] = ()
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """Changes when the price, its observation, the link or its evidence changes."""
        return fingerprint(self.scope, self.source_ref, self.price, self.currency, self.price_code, self.observed_at, self.complete,
                           self.ref, self.parent_id, self.match_code, self.match_status, dict(self.evidence))


@dataclass(frozen=True)
class RuleSettings:
    """A row of ``publisher.price_rules`` with the passport of its supplier channel."""
    id: int
    scope: str
    title: str
    mode: str
    owner: str
    version: int
    price: PriceRule
    source_price_type: str | None
    source_vat_included: bool | None
    allow_fx: bool
    allow_partial: bool
    freshness_hours: int | None
    review_change_pct: Decimal | None
    max_changed_share: Decimal | None
    max_rows_drop_share: Decimal | None
    max_items_per_run: int | None
    plan_ttl_minutes: int | None
    schedule_kind: str
    schedule_time: str | None
    approved: bool
    regional_groups: tuple[int, ...] = ()        # price types written together with BASE
    create_first_price: bool = False             # a simple product without any price record may get its first BASE
    writer_mode: str | None = None               # supplier channel passport; None = no passport or a price list

    @property
    def is_supplier(self) -> bool:
        return self.scope.startswith("supplier:")

    @property
    def code(self) -> str:
        return self.scope.split(":", 1)[1]

    @property
    def effective_owner(self) -> str:
        """The stricter of the rule and the channel passport wins (ТЗ E2.1 §6)."""
        if self.is_supplier:
            if self.writer_mode is None:
                return "external" if self.owner == "external" else "hold"
            if self.writer_mode != "publisher":
                return "external"
        return self.owner

    @property
    def missing(self) -> list[str]:
        """Settings without which no price may be computed."""
        gaps = []
        if self.source_price_type is None:
            gaps.append("тип цены источника")
        if self.source_vat_included is None:
            gaps.append("НДС в цене источника")
        for name, value in (("срок свежести", self.freshness_hours), ("порог изменения", self.review_change_pct),
                            ("доля массовых изменений", self.max_changed_share), ("падение числа строк", self.max_rows_drop_share),
                            ("лимит записей", self.max_items_per_run), ("срок плана", self.plan_ttl_minutes)):
            if value is None:
                gaps.append(name)
        return gaps

    def as_dict(self) -> dict:
        """What the plan keeps about the rule."""
        p = self.price
        return {"id": self.id, "scope": self.scope, "version": self.version, "price_type": p.price_type,
                "source_price_type": self.source_price_type, "vat_included": self.source_vat_included, "vat_rate": str(p.vat_rate),
                "markup": str(p.markup), "dealer_markup": None if p.dealer_markup is None else str(p.dealer_markup),
                "rounding": str(p.rounding), "min_change_pct": str(p.min_change_pct), "allow_fx": self.allow_fx,
                "allow_partial": self.allow_partial, "freshness_hours": self.freshness_hours,
                "review_change_pct": str(self.review_change_pct), "max_changed_share": str(self.max_changed_share),
                "max_rows_drop_share": str(self.max_rows_drop_share), "max_items_per_run": self.max_items_per_run,
                "regional_groups": list(self.regional_groups), "create_first_price": self.create_first_price}


def rule_from_row(row: Mapping[str, Any]) -> RuleSettings:
    supplier = row["scope"].startswith("supplier:")
    channel_type = row.get("channel_price_type")
    # A supplier's price type and VAT come from its channel passport; a price list has them on the rule.
    price_type = (None if channel_type in (None, "unknown") else channel_type) if supplier else row["source_price_type"]
    vat = row.get("channel_vat_included") if supplier else row["source_vat_included"]
    return RuleSettings(
        id=row["id"], scope=row["scope"], title=row["title"] or row["scope"], mode=row["mode"], owner=row["owner"], version=row["version"],
        price=PriceRule(price_type=row["price_type"], markup=row["markup"], vat_rate=row["vat_rate"], dealer_markup=row["dealer_markup"],
                        rounding=row["rounding"], min_change_pct=row["min_change_pct"], max_fx_age_days=row["max_fx_age_days"]),
        source_price_type=price_type, source_vat_included=vat, allow_fx=row["allow_fx"], allow_partial=row["allow_partial"],
        freshness_hours=row["freshness_hours"], review_change_pct=row["review_change_pct"], max_changed_share=row["max_changed_share"],
        max_rows_drop_share=row["max_rows_drop_share"], max_items_per_run=row["max_items_per_run"], plan_ttl_minutes=row["plan_ttl_minutes"],
        schedule_kind=row["schedule_kind"], schedule_time=row["schedule_time"], approved=row["approved_at"] is not None,
        regional_groups=tuple(sorted(row["regional_groups"])), create_first_price=row["create_first_price"],
        writer_mode=row.get("writer_mode"))


def final_price(c: Candidate, rule: RuleSettings, *, now: datetime, today: date, fx: Mapping[str, Fx]) -> tuple[Decimal | None, str, dict]:
    """The BASE price in rubles for one position: ``(value, code, evidence)``.  ``code`` is '' when the value is usable."""
    if c.price_code:
        return None, c.price_code, {}
    if c.price is None or not c.price.is_finite() or c.price <= 0 or c.price > MAX_PRICE:
        return None, "NO_PRICE", {}
    if rule.missing:
        return None, "NO_PRICE_RULE", {"missing": rule.missing}
    if c.observed_at is None or c.observed_at > now + timedelta(minutes=10) or now - c.observed_at > timedelta(hours=rule.freshness_hours):
        return None, "STALE_SOURCE", {"observed_at": c.observed_at.isoformat() if c.observed_at else None}
    if not c.complete and not rule.allow_partial:
        return None, "PARTIAL_SOURCE", {}
    if c.currency not in ALLOWED_CURRENCIES or (c.currency != "RUB" and not rule.allow_fx):
        return None, "UNKNOWN_CURRENCY", {"currency": c.currency}
    source = SourcePrice(c.scope, "numeric_public", c.price, c.currency, rule.source_vat_included, rule.source_price_type)
    if not rule.is_supplier:
        # The price-list module has already converted, taxed and rounded the price: it is taken as it is.
        if rule.source_price_type not in FINAL_PRICE_TYPES or rule.source_vat_included is not True or c.currency != "RUB":
            return None, "NO_PRICE_RULE", {"missing": ["прайс даёт не конечную розничную цену с НДС"]}
        value = money(c.price)
        return (value, "", {"source_price": str(c.price), "currency": "RUB"}) if value else (None, "NO_PRICE", {})
    chosen, _ = pick_typed([source], rule.price)
    if not chosen or rule.price.price_type not in FINAL_PRICE_TYPES:
        return None, "NO_PRICE_RULE", {"wanted": rule.price.price_type, "have": rule.source_price_type}
    value, reason, evidence = to_site_rub(source, rule.price, site_wants_vat=True, fx=fx, today=today, extra_markup=chosen[0][1])
    if value is None:
        return None, {"FX_STALE": "FX_STALE", "CURRENCY_NOT_ALLOWED": "UNKNOWN_CURRENCY"}.get(reason, "NO_PRICE"), dict(evidence)
    value = value.quantize(KOPECK, rounding=ROUND_HALF_UP)
    return (value, "", dict(evidence)) if value > 0 else (None, "NO_PRICE", dict(evidence))
