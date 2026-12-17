"""Price rule of a target (ТЗ 8.3): currency, course, VAT, rounding, noise, price on request.  Pure.

Money is ``Decimal`` end to end.  The course comes from the caller (CBR, one per currency); a course older than
``max_fx_age_days`` builds no item for a foreign-currency supplier.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Mapping, Sequence

from . import types as t

ALLOWED_CURRENCIES = ("RUB", "USD", "EUR", "CNY")
VAT_RATE = Decimal("0.20")


@dataclass(frozen=True)
class PriceRule:
    price_type: str = "RRP"
    selection: str = "source_priority"           # source_priority | max | min
    markup: Decimal = Decimal("1")
    vat_mode: str = "as_is"                       # as_is | add_vat | strip_vat
    rounding: Decimal = Decimal("1")
    min_change_pct: Decimal = Decimal("1")
    max_fx_age_days: int = 3


@dataclass(frozen=True)
class SourcePrice:
    supplier: str
    state: str                                    # numeric_public | price_on_request | missing | ...
    value: Decimal | None
    currency: str | None
    vat_included: bool | None


@dataclass(frozen=True)
class Fx:
    rate_per_unit: Decimal                        # rubles for one unit of the currency
    rate_date: date


@dataclass(frozen=True)
class PriceResult:
    value: Decimal | None
    flags: frozenset[str]
    reason: str = ""                              # why no item was built
    evidence: Mapping[str, object] | None = None


def _round(amount: Decimal, step: Decimal) -> Decimal:
    return ((amount / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step)


def to_site_rub(source: SourcePrice, rule: PriceRule, *, site_wants_vat: bool, fx: Mapping[str, Fx],
                today: date) -> tuple[Decimal | None, str, dict]:
    """One supplier price -> rubles for the site, or ``(None, reason, evidence)``."""
    if source.state == "price_on_request":
        return None, t.PRICE_ON_REQUEST, {"supplier": source.supplier}
    if source.state != "numeric_public" or source.value is None or source.value <= 0:
        return None, "NO_PRICE", {"supplier": source.supplier, "state": source.state}
    if source.currency not in ALLOWED_CURRENCIES:
        return None, "CURRENCY_NOT_ALLOWED", {"supplier": source.supplier, "currency": source.currency}
    amount, evidence = source.value, {"supplier": source.supplier, "source_price": str(source.value),
                                     "currency": source.currency}
    if source.currency != "RUB":
        rate = fx.get(source.currency)
        if rate is None or (today - rate.rate_date).days > rule.max_fx_age_days:
            return None, "FX_STALE", {**evidence, "fx_date": None if rate is None else rate.rate_date.isoformat()}
        amount = amount * rate.rate_per_unit
        evidence.update(fx_rate=str(rate.rate_per_unit), fx_date=rate.rate_date.isoformat())
    if source.vat_included is not None and site_wants_vat != source.vat_included:
        amount = amount * (1 + VAT_RATE) if site_wants_vat else amount / (1 + VAT_RATE)
        evidence["vat_adjusted"] = "added" if site_wants_vat else "stripped"
    amount = amount * rule.markup
    evidence["markup"] = str(rule.markup)
    return _round(amount, rule.rounding), "", evidence


def build_price(sources: Sequence[SourcePrice], rule: PriceRule, *, priority: Sequence[str], current: Decimal | None,
                site_wants_vat: bool, fx: Mapping[str, Fx], today: date) -> PriceResult:
    """The price for one product from every supplier that has it (ТЗ 8.3.1-8.3.5)."""
    converted: list[tuple[str, Decimal, dict]] = []
    problems: list[tuple[str, dict]] = []
    for source in sources:
        value, reason, evidence = to_site_rub(source, rule, site_wants_vat=site_wants_vat, fx=fx, today=today)
        if value is None:
            problems.append((reason, evidence))
        else:
            converted.append((source.supplier, value, evidence))
    if not converted:
        reason, evidence = problems[0] if problems else ("NO_PRICE", {})
        flags = frozenset({t.PRICE_ON_REQUEST}) if reason == t.PRICE_ON_REQUEST else frozenset()
        return PriceResult(None, flags, reason, evidence)
    if rule.selection == "max":
        supplier, value, evidence = max(converted, key=lambda item: item[1])
    elif rule.selection == "min":
        supplier, value, evidence = min(converted, key=lambda item: item[1])
    else:
        ranked = sorted((c for c in converted if c[0] in priority), key=lambda item: priority.index(item[0]))
        if ranked:
            supplier, value, evidence = ranked[0]
        elif len({v for _, v, _ in converted}) > 1:     # no usable priority and the values differ (ТЗ 8.2.5)
            return PriceResult(None, frozenset({t.SOURCE_CONFLICT}), "SOURCE_CONFLICT",
                               {"candidates": {s: str(v) for s, v, _ in converted}})
        else:
            supplier, value, evidence = converted[0]
    if value <= 0:
        return PriceResult(None, frozenset(), "PRICE_NOT_POSITIVE", evidence)
    if current is not None and current > 0:
        change = abs(value - current) / current * 100
        if change < rule.min_change_pct:
            return PriceResult(None, frozenset(), "BELOW_NOISE", {**evidence, "change_pct": str(change.quantize(Decimal("0.01")))})
    return PriceResult(value, frozenset(), "", {**evidence, "chosen_supplier": supplier})
