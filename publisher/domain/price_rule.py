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
DEFAULT_VAT_RATE = Decimal("0.20")        # only the starting value of a rule; the owner changes the rate in the rule (15.13)


@dataclass(frozen=True)
class PriceRule:
    price_type: str = "RRP"
    selection: str = "source_priority"           # source_priority | max | min
    markup: Decimal = Decimal("1")
    vat_mode: str = "as_is"                       # as_is | add_vat | strip_vat
    vat_rate: Decimal = DEFAULT_VAT_RATE          # set in the rule, not in code (owner 17.12.2026)
    dealer_markup: Decimal | None = None          # own markup when the rule wants RRP and a supplier has only a Dealer price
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
    price_type: str | None = None                 # RRP | dealer | ...; None = the supplier gives one price of the rule's type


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
                today: date, extra_markup: Decimal = Decimal("1")) -> tuple[Decimal | None, str, dict]:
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
        amount = amount * (1 + rule.vat_rate) if site_wants_vat else amount / (1 + rule.vat_rate)
        evidence["vat_adjusted"] = "added" if site_wants_vat else "stripped"
        evidence["vat_rate"] = str(rule.vat_rate)
    amount = amount * rule.markup * extra_markup
    evidence["markup"] = str(rule.markup)
    if extra_markup != 1:                   # own markup on a dealer price (owner 17.12.2026)
        evidence.update(dealer_markup=str(extra_markup), price_type_used="dealer")
    return _round(amount, rule.rounding), "", evidence


def pick_typed(sources: Sequence[SourcePrice], rule: PriceRule) -> tuple[list[tuple[SourcePrice, Decimal]], list[tuple[str, dict]]]:
    """One price per supplier by the price type of the rule (owner 17.12.2026).

    The operator chooses the type (RRP or dealer).  A supplier with only a dealer price for a rule that wants another
    type gets the operator's own markup (``dealer_markup``); with no markup set, no price is built for that supplier.
    A source without a type is taken as it is.  Returns ``(source, extra markup)`` pairs and the problems.
    """
    chosen: list[tuple[SourcePrice, Decimal]] = [(s, Decimal("1")) for s in sources if s.price_type is None]
    problems: list[tuple[str, dict]] = []
    by_supplier: dict[str, list[SourcePrice]] = {}
    for source in sources:
        if source.price_type is not None:
            by_supplier.setdefault(source.supplier, []).append(source)
    for supplier, items in by_supplier.items():
        exact = [i for i in items if i.price_type == rule.price_type]
        if exact:
            chosen.append((exact[0], Decimal("1")))
            continue
        dealer = [i for i in items if i.price_type == "dealer"]
        if dealer and rule.dealer_markup is not None:
            chosen.append((dealer[0], rule.dealer_markup))
        else:
            problems.append(("PRICE_TYPE_MISSING", {"supplier": supplier, "wanted": rule.price_type,
                                                    "have": sorted({str(i.price_type) for i in items})}))
    return chosen, problems


def build_price(sources: Sequence[SourcePrice], rule: PriceRule, *, priority: Sequence[str], current: Decimal | None,
                site_wants_vat: bool, fx: Mapping[str, Fx], today: date) -> PriceResult:
    """The price for one product from every supplier that has it (ТЗ 8.3.1-8.3.5)."""
    converted: list[tuple[str, Decimal, dict]] = []
    typed, problems = pick_typed(sources, rule)
    for source, extra in typed:
        value, reason, evidence = to_site_rub(source, rule, site_wants_vat=site_wants_vat, fx=fx, today=today,
                                              extra_markup=extra)
        if value is None:
            problems.append((reason, evidence))
            continue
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
