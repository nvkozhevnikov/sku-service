"""Target «sterbrust.com»: the BASE price of an existing product or offer, over REST (ТЗ E2.1 §3, §4, §7).

One field, one method, existing price records only.  When the rule says so, the regional records (MSK, SPB) of the same
card follow BASE: ``parts`` splits a plan item into its price records.  ``snapshot_before`` reads the card live and remembers it, ``validate``
judges that reading, ``apply`` sends one update, ``verify`` reads the truth back.  Nothing here decides whether a price is
allowed: that is the executor's work.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from ..domain import types as t
from ..prices.site import Element, PriceReader, PriceRow, base_row, element_problem
from .bitrix_writer import PriceWriter


@dataclass(frozen=True)
class CardState:
    element: Element | None
    rows: tuple[PriceRow, ...]                   # every price record of the card
    parent_rows: tuple[PriceRow, ...]            # and of its parent, for an offer

    def others(self, planned: set[int]) -> set[tuple]:
        return {r.signature for r in (*self.rows, *self.parent_rows) if r.id not in planned}


def parts(item: t.PlanItem) -> list[t.PlanItem]:
    """The price records of an item, each as an item of its own: regional first, BASE last.

    The order matters: when the site refuses a regional record, BASE has not been touched yet.
    """
    return [*(t.PlanItem(item.ref, t.PRICE, r["price"], r["new"], {"base": r}) for r in item.evidence.get("regional") or ()), item]


def record_id(part: t.PlanItem) -> int:
    return part.evidence["base"]["id"]


class SterbrustBitrix:
    code = "sterbrust_bitrix"

    def __init__(self, reader: PriceReader, writer: PriceWriter, base_group: int, writers: Iterable[t.ForeignWriter] = ()):
        self.reader, self.writer, self.base_group, self._writers = reader, writer, base_group, list(writers)
        self._parents: set[str] | None = None
        self.before: dict[t.TargetRef, CardState] = {}

    def capabilities(self) -> dict[str, set[str]]:
        return {t.KIND_PRODUCT: {t.PRICE}, t.KIND_OFFER: {t.PRICE}}

    def foreign_writers(self) -> list[t.ForeignWriter]:
        return list(self._writers)

    def look(self, ref: t.TargetRef) -> CardState:
        if self._parents is None:
            self._parents = self.reader.parents_with_offers()
        element = self.reader.elements([ref], self._parents).get(ref)
        parent = element.parent_id if element else None
        rows = self.reader.price_rows([ref.id, *([parent] if parent else [])])
        return CardState(element, tuple(rows.get(ref.id, ())), tuple(rows.get(parent, ())) if parent else ())

    def read(self, refs: list[t.TargetRef]) -> dict[t.TargetRef, t.TargetState]:
        result = {}
        for ref in refs:
            base, _ = base_row(list(self.look(ref).rows), self.base_group)
            result[ref] = t.TargetState(ref, {t.PRICE: base.price if base else None})
        return result

    def snapshot_before(self, items: list[t.PlanItem]) -> None:
        for item in items:
            self.before[item.ref] = self.look(item.ref)

    def validate(self, item: t.PlanItem) -> list[t.Problem]:
        """The card is what the plan was built for: same kind, parent, price record, price type, rubles."""
        state = self.before[item.ref]
        code = element_problem(state.element, item.ref, item.evidence.get("parent_id"))
        if code:
            return [t.Problem(code)]
        base, code = base_row(list(state.rows), self.base_group)
        if base is None:
            return [t.Problem(code)]
        planned = item.evidence["base"]
        if (base.id, base.group_id) != (planned["id"], planned["group"]):
            return [t.Problem("AMBIGUOUS_BASE_PRICE", "на сайте другая запись BASE, чем в плане")]
        for part in parts(item)[:-1]:
            row, _ = base_row(list(state.rows), part.evidence["base"]["group"])
            if row is None or row.id != record_id(part):
                return [t.Problem("AMBIGUOUS_REGIONAL_PRICE", "на сайте другая запись MSK или SPB, чем в плане")]
        if any(r.group_id in (item.evidence.get("regional_missing") or ()) for r in state.rows):
            return [t.Problem("AMBIGUOUS_REGIONAL_PRICE", "после плана появилась новая запись MSK или SPB")]
        return []

    def price_before(self, item: t.PlanItem) -> Decimal:
        return base_row(list(self.before[item.ref].rows), item.evidence["base"]["group"])[0].price

    def apply(self, items: list[t.PlanItem]) -> list[t.ApplyResult]:
        results = []
        for item in items:
            price_id = item.evidence["base"]["id"]
            answer = self.writer.update(price_id, Decimal(item.new_value))
            results.append(t.ApplyResult(item.ref, t.PRICE, answer.kind == "ok", {"price_id": price_id, "price": item.new_value, "currency": "RUB"},
                                         answer.as_dict(), answer.error))
        return results

    def verify(self, items: list[t.PlanItem]) -> list[t.VerifyResult]:
        """``actual`` is the price record as it is now, or None when the record is not the one that was written."""
        results = []
        rows = self.reader.price_rows({item.ref.id for item in items})
        for item in items:
            row, _ = base_row(rows[item.ref.id], item.evidence["base"]["group"])
            actual = row.price if row and row.id == record_id(item) else None
            results.append(t.VerifyResult(item.ref, t.PRICE, actual is not None and actual == Decimal(item.new_value), actual))
        return results

    def side_effects(self, item: t.PlanItem) -> tuple[list, list]:
        """Other price records of the card and its parent that moved: ``(before, after)``, both empty when nothing did."""
        planned = {record_id(part) for part in parts(item)}
        old, new = self.before[item.ref].others(planned), self.look(item.ref).others(planned)
        return sorted(old - new, key=str), sorted(new - old, key=str)

    def revert(self, log: t.ApplyLogEntry) -> t.ApplyResult:
        """Write the previous price of one journal line back.  The executor runs it as an item of a revert plan."""
        base = {k: log.before[k] for k in ("id", "group")}
        return self.apply([t.PlanItem(log.ref, t.PRICE, log.after["price"], log.before["price"], {"base": base})])[0]
