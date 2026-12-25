"""Target «sterbrust.com»: the BASE price of an existing product or offer, over REST (ТЗ E2.1 §3, §4, §7).

One field.  An existing price record is changed; a card without any price record may get its first BASE, when the plan says
so (``creates``).  When the rule says so, the regional records (MSK, SPB) of the same
card follow BASE: ``parts`` splits a plan item into its price records.  Bitrix itself recalculates the parent of a written
offer; ``side_effects`` lets exactly that change through and names every other one.  ``snapshot_before`` reads the card live and remembers it, ``validate``
judges that reading, ``apply`` sends one update, ``verify`` reads the truth back.  Nothing here decides whether a price is
allowed: that is the executor's work.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable, Mapping

from ..domain import types as t
from ..prices.site import Element, ParentPrice, PriceReader, PriceRow, base_row, counted_variants, element_problem, parent_prices
from .bitrix_writer import PriceWriter


@dataclass(frozen=True)
class CardState:
    element: Element | None
    rows: tuple[PriceRow, ...]                   # every price record of the card
    parent_rows: tuple[PriceRow, ...]            # and of its parent, for an offer
    counted: tuple[str, ...] | None = None       # the offers that make the parent's price; None: not an offer, or unknown
    variant_rows: Mapping[str, list[PriceRow]] = field(default_factory=dict)

    def others(self, planned: set[int]) -> set[tuple]:
        return {r.signature for r in (*self.rows, *self.parent_rows) if r.id not in planned}


@dataclass(frozen=True)
class SideEffects:
    old: list                                    # unexpected: records as they were, and as they are now
    new: list
    followed: list[ParentPrice]                  # the parent's prices moved exactly as the site's own rule says
    waiting: list[ParentPrice]                   # and those that should have moved but did not


def parts(item: t.PlanItem) -> list[t.PlanItem]:
    """The price records of an item, each as an item of its own: regional first, BASE last.

    The order matters: when the site refuses a regional record, BASE has not been touched yet.
    """
    return [*(t.PlanItem(item.ref, t.PRICE, r["price"], r["new"], {"base": r}) for r in item.evidence.get("regional") or ()), item]


def record_id(part: t.PlanItem) -> int | None:
    """None: the record does not exist yet."""
    return part.evidence["base"]["id"]


def creates(item: t.PlanItem) -> bool:
    return record_id(item) is None


class SterbrustBitrix:
    code = "sterbrust_bitrix"

    def __init__(self, reader: PriceReader, writer: PriceWriter, base_group: int, writers: Iterable[t.ForeignWriter] = ()):
        self.reader, self.writer, self.base_group, self._writers = reader, writer, base_group, list(writers)
        self._parents: set[str] | None = None
        self.before: dict[t.TargetRef, CardState] = {}
        self.created: dict[t.TargetRef, int] = {}    # the id the site gave to a first price, known after ``verify``

    def capabilities(self) -> dict[str, set[str]]:
        return {t.KIND_PRODUCT: {t.PRICE}, t.KIND_OFFER: {t.PRICE}}

    def foreign_writers(self) -> list[t.ForeignWriter]:
        return list(self._writers)

    def look(self, ref: t.TargetRef, *, variants: bool = False) -> CardState:
        if self._parents is None:
            self._parents = self.reader.parents_with_offers()
        element = self.reader.elements([ref], self._parents).get(ref)
        parent = element.parent_id if element else None
        counted = counted_variants(self.reader.variants([parent])[parent]) if parent and variants else None
        rows = self.reader.price_rows([ref.id, *([parent] if parent else []), *(counted or ())])
        return CardState(element, tuple(rows.get(ref.id, ())), tuple(rows.get(parent, ())) if parent else (),
                         None if counted is None else tuple(counted), {i: rows.get(i, []) for i in counted or ()})

    def read(self, refs: list[t.TargetRef]) -> dict[t.TargetRef, t.TargetState]:
        result = {}
        for ref in refs:
            base, _ = base_row(list(self.look(ref).rows), self.base_group)
            result[ref] = t.TargetState(ref, {t.PRICE: base.price if base else None})
        return result

    def snapshot_before(self, items: list[t.PlanItem]) -> None:
        for item in items:
            self.before[item.ref] = self.look(item.ref, variants=True)

    def validate(self, item: t.PlanItem) -> list[t.Problem]:
        """The card is what the plan was built for: same kind, parent, price record, price type, rubles."""
        state = self.before[item.ref]
        code = element_problem(state.element, item.ref, item.evidence.get("parent_id"))
        if code:
            return [t.Problem(code)]
        if creates(item):                            # any price record, of any type, means that the card is no longer empty
            return [t.Problem("STALE_SITE", "после плана у карточки появилась цена")] if state.rows else []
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
        planned_parent = item.evidence.get("parent")
        if planned_parent and planned_parent["counted"] != (None if state.counted is None else list(state.counted)):
            return [t.Problem("PARENT_CHANGED", "у основной карточки другие варианты в наличии, чем в плане")]
        return []

    def price_before(self, item: t.PlanItem) -> Decimal | str:
        if creates(item):                            # ``validate`` has made sure of it
            return t.ABSENT
        return base_row(list(self.before[item.ref].rows), item.evidence["base"]["group"])[0].price

    def apply(self, items: list[t.PlanItem]) -> list[t.ApplyResult]:
        results = []
        for item in items:
            price_id, price = record_id(item), Decimal(item.new_value)
            answer = self.writer.add(int(item.ref.id), item.evidence["base"]["group"], price) if creates(item) else self.writer.update(price_id, price)
            results.append(t.ApplyResult(item.ref, t.PRICE, answer.kind == "ok", {"price_id": price_id, "price": item.new_value, "currency": "RUB"},
                                         answer.as_dict(), answer.error))
        return results

    def verify(self, items: list[t.PlanItem]) -> list[t.VerifyResult]:
        """``actual`` is the price record as it is now, or None when the record is not the one that was written.

        For a first price ``ABSENT`` says that the site answered and the card still has no BASE.
        """
        results = []
        rows = self.reader.price_rows({item.ref.id for item in items})
        for item in items:
            row, problem = base_row(rows[item.ref.id], item.evidence["base"]["group"])
            if creates(item):
                actual = row.price if row else t.ABSENT if problem == "MISSING_BASE_PRICE" else None
                if row:
                    self.created[item.ref] = row.id
            else:
                actual = row.price if row and row.id == record_id(item) else None
            results.append(t.VerifyResult(item.ref, t.PRICE, actual not in (None, t.ABSENT) and actual == Decimal(item.new_value), actual))
        return results

    def side_effects(self, item: t.PlanItem, written: list[t.PlanItem]) -> SideEffects:
        """Other price records of the card and its parent that moved.  ``written``: the records this run has sent."""
        planned, before = {self.created.get(item.ref) if creates(part) else record_id(part) for part in parts(item)}, self.before[item.ref]
        was, now = before.others(planned), self.look(item.ref).others(planned)
        old, new, followed, waiting = was - now, now - was, [], []
        for expected in self._parent_after(item, written):
            moved = [s for s in new if s[1:] == (int(before.element.parent_id), expected.group, expected.new, "RUB", False) and expected.id in (None, s[0])]
            if len(moved) == 1:
                new = new - set(moved)
                old = {s for s in old if s[0] != expected.id}
                followed.append(expected)
            elif expected.old != expected.new and not any(s[0] == expected.id for s in old):
                waiting.append(expected)
        return SideEffects(sorted(old, key=str), sorted(new, key=str), followed, waiting)

    def _parent_after(self, item: t.PlanItem, written: list[t.PlanItem]) -> list[ParentPrice]:
        """From the card as it was read just before the write: the same offers and prices the site counts itself."""
        state = self.before[item.ref]
        if state.counted is None:
            return []
        new = {(item.ref.id, p.evidence["base"]["group"]): Decimal(p.new_value) for p in written}
        return parent_prices(list(state.parent_rows), state.counted, state.variant_rows, [group for _, group in new], new) or []

    def revert(self, log: t.ApplyLogEntry) -> t.ApplyResult:
        """Write the previous price of one journal line back.  The executor runs it as an item of a revert plan."""
        base = {k: log.before[k] for k in ("id", "group")}
        return self.apply([t.PlanItem(log.ref, t.PRICE, log.after["price"], log.before["price"], {"base": base})])[0]
