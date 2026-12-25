"""Price rows of the site, read through the read webhook (ТЗ E2.1 §3, §7).  The writer lives in ``targets/bitrix_writer.py``.

Reader: every price row of an element is read, not only BASE, so a write can prove that nothing else moved.  The site
skips unknown filter keys silently, therefore every answer is filtered again here.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Mapping

from universal_supplier.price_lists.site_reader import SiteReadError, _int, _value

from ..domain import types as t
from ..sources.site import OFFER_IBLOCK, PRODUCT_IBLOCK, SiteClient
from .model import MAX_PRICE, REGIONAL_GROUPS

EXPECTED_BASE_GROUP = 1
CHUNK, PAGE, MAX_PAGES = 50, 50, 200


@dataclass(frozen=True)
class PriceRow:
    id: int
    product_id: int
    group_id: int
    price: Decimal | None
    currency: str
    ranged: bool                                 # a quantity range is set, or the site did not say

    @property
    def signature(self) -> tuple:
        return self.id, self.product_id, self.group_id, self.price, self.currency, self.ranged


@dataclass(frozen=True)
class Element:
    ref: t.TargetRef
    name: str
    active: bool
    parent_id: str | None
    has_offers: bool
    url: str = ""


@dataclass(frozen=True)
class Variant:
    """An offer as the site counts it for the price of its parent."""
    id: str
    active: bool
    available: bool | None                       # None: the site did not say


@dataclass(frozen=True)
class ParentPrice:
    """What the site itself will make of one price of the parent after an offer is written."""
    group: int
    id: int | None                               # None: the parent has no such record yet, the site adds it
    old: Decimal | None
    new: Decimal


@dataclass(frozen=True)
class BaseType:
    id: int | None
    name: str = ""
    problem: str = ""


def _yes(raw) -> bool | None:
    value = str(_value(raw)).upper()
    return True if value in ("Y", "TRUE", "1") else False if value in ("N", "FALSE", "0") else None


def _number(raw) -> Decimal | None:
    try:
        value = Decimal(str(raw))
    except ArithmeticError:
        return None
    return value if value.is_finite() and abs(value) <= MAX_PRICE else None


class PriceReader(SiteClient):
    def _all_rows(self, method: str, payload: dict, key: str) -> list[dict]:
        rows: list[dict] = []
        for page in range(MAX_PAGES):
            answer = self._call(method, {**payload, "start": page * PAGE})
            result = answer.get("result")
            part = result.get(key) if isinstance(result, dict) else None
            if not isinstance(part, list):
                raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет {key}")
            rows += [r for r in part if isinstance(r, dict)]
            total = _int(answer.get("total"))
            if len(part) < PAGE or (total is not None and len(rows) >= total):
                return rows
        raise SiteReadError("SITE_TOO_MANY_PAGES", method)

    def base_type(self) -> BaseType:
        rows = self._all_rows("catalog.priceType.list", {"select": ["id", "name", "base"], "order": {"id": "ASC"}}, "priceTypes")
        base = [r for r in rows if str(_value(r.get("base"))).upper() in ("Y", "TRUE", "1")]
        if len(base) != 1:
            return BaseType(None, problem="сайт не назвал ровно один базовый тип цены")
        found = _int(base[0].get("id"))
        if found != EXPECTED_BASE_GROUP:
            return BaseType(None, str(base[0].get("name") or ""), f"базовый тип цены — {found}, ожидался {EXPECTED_BASE_GROUP}")
        return BaseType(found, str(base[0].get("name") or ""))

    def price_rows(self, ids: Iterable[str]) -> dict[str, list[PriceRow]]:
        wanted = sorted({int(i) for i in ids if str(i).isdigit()})
        result: dict[str, list[PriceRow]] = {str(i): [] for i in wanted}
        for start in range(0, len(wanted), CHUNK):
            chunk = wanted[start:start + CHUNK]
            seen: set[int] = set()
            for row in self._all_rows("catalog.price.list", {
                    "select": ["id", "productId", "catalogGroupId", "price", "currency", "quantityFrom", "quantityTo"],
                    "filter": {"productId": chunk}, "order": {"id": "ASC"}}, "prices"):
                price_id, product_id, group = _int(row.get("id")), _int(row.get("productId")), _int(row.get("catalogGroupId"))
                if price_id is None or product_id is None or group is None:
                    raise SiteReadError("SITE_BAD_RESPONSE", "catalog.price.list: строка без id")
                if product_id not in chunk or price_id in seen:
                    continue
                seen.add(price_id)
                ranged = "quantityFrom" not in row or "quantityTo" not in row or any(
                    _value(row[k]) not in (None, "", 0, "0") for k in ("quantityFrom", "quantityTo"))
                result[str(product_id)].append(PriceRow(price_id, product_id, group, _number(row.get("price")),
                                                        str(row.get("currency") or "").upper(), ranged))
        return result

    def parents_with_offers(self) -> set[str]:
        rows = self._all_rows("catalog.product.offer.list", {"select": ["id", "iblockId", "parentId"], "filter": {"iblockId": OFFER_IBLOCK},
                                                              "order": {"id": "ASC"}}, "offers")
        return {str(p) for p in (_int(r.get("parentId")) for r in rows) if p is not None}

    def variants(self, parents: Iterable[str]) -> dict[str, list[Variant]]:
        wanted = sorted({int(p) for p in parents if str(p).isdigit()})
        result: dict[str, list[Variant]] = {str(p): [] for p in wanted}
        for start in range(0, len(wanted), CHUNK):
            chunk, seen = wanted[start:start + CHUNK], set()
            for row in self._all_rows("catalog.product.offer.list", {
                    "select": ["id", "iblockId", "parentId", "active", "available"],
                    "filter": {"iblockId": OFFER_IBLOCK, "parentId": chunk}, "order": {"id": "ASC"}}, "offers"):
                item_id, parent = _int(row.get("id")), _int(row.get("parentId"))
                if item_id is None or parent not in chunk or item_id in seen or _int(row.get("iblockId")) != OFFER_IBLOCK:
                    continue
                seen.add(item_id)
                result[str(parent)].append(Variant(str(item_id), _yes(row.get("active")) is True, _yes(row.get("available"))))
        return result

    def elements(self, refs: Iterable[t.TargetRef], parents_with_offers: set[str]) -> dict[t.TargetRef, Element]:
        refs = list(dict.fromkeys(refs))
        found: dict[t.TargetRef, Element] = {}
        for kind, method, key, iblock, extra in (
                (t.KIND_PRODUCT, "catalog.product.list", "products", PRODUCT_IBLOCK, ["type", "code"]),
                (t.KIND_OFFER, "catalog.product.offer.list", "offers", OFFER_IBLOCK, ["parentId"])):
            ids = [int(r.id) for r in refs if r.kind == kind and r.id.isdigit()]
            for start in range(0, len(ids), CHUNK):
                chunk = ids[start:start + CHUNK]
                for row in self._all_rows(method, {"select": ["id", "iblockId", "name", "active", *extra],
                                                   "filter": {"id": chunk, "iblockId": iblock}, "order": {"id": "ASC"}}, key):
                    item_id = _int(row.get("id"))
                    if item_id not in chunk or _int(row.get("iblockId")) != iblock:
                        continue
                    parent = _int(row.get("parentId")) if kind == t.KIND_OFFER else None
                    ref = t.TargetRef(kind, str(item_id))
                    found[ref] = Element(ref, str(row.get("name") or ""), str(row.get("active")).upper() in ("Y", "TRUE", "1"),
                                         str(parent) if parent is not None else None,
                                         kind == t.KIND_PRODUCT and (str(row.get("type")) == "3" or str(item_id) in parents_with_offers))
        return found


def base_row(rows: list[PriceRow], base_group: int) -> tuple[PriceRow | None, str]:
    """The single writable BASE row, or a code (ТЗ E2.1 §4.3)."""
    base = [r for r in rows if r.group_id == base_group]
    if not base:
        return None, "MISSING_BASE_PRICE"
    if len(base) > 1 or base[0].ranged or base[0].price is None:
        return None, "AMBIGUOUS_BASE_PRICE"
    if base[0].currency != "RUB":
        return None, "SITE_CURRENCY"
    return base[0], ""


def regional_rows(rows: list[PriceRow], groups: Iterable[int]) -> tuple[list[PriceRow], str, str]:
    """The writable regional rows of a card: ``(rows, code, detail)``.  A type without a row is left out, it is never created."""
    found = []
    for group in groups:
        row, problem = base_row(rows, group)
        if row:
            found.append(row)
        elif problem != "MISSING_BASE_PRICE":
            return [], "AMBIGUOUS_REGIONAL_PRICE", REGIONAL_GROUPS[group]
    return found, "", ""


def counted_variants(variants: Iterable[Variant]) -> list[str] | None:
    """The offers whose prices make the price of the parent: active and in stock, or all of them when none is.  None: unknown."""
    variants = list(variants)
    if not variants or any(v.available is None for v in variants):
        return None
    return sorted([v.id for v in variants if v.active and v.available] or [v.id for v in variants], key=int)


def parent_prices(parent_rows: list[PriceRow], counted: Iterable[str], rows: Mapping[str, list[PriceRow]], groups: Iterable[int],
                  new: Mapping[tuple[str, int], Decimal]) -> list[ParentPrice] | None:
    """The prices Bitrix gives the parent by itself (``Catalog\\Product\\Sku``): per price type, the lowest among the counted offers.

    ``new`` holds the prices being written, by offer and type.  None: a record is double, ranged or not in rubles, so no
    prediction is made and any move of the parent stays unexpected.
    """
    counted, result = list(counted), []
    for group in groups:
        values = []
        for offer in counted:
            row, problem = base_row(rows.get(offer, []), group)
            if row:
                values.append(new.get((offer, group), row.price))
            elif problem != "MISSING_BASE_PRICE":
                return None
        own, problem = base_row(parent_rows, group)
        if not values or problem not in ("", "MISSING_BASE_PRICE"):
            return None
        result.append(ParentPrice(group, own.id if own else None, own.price if own else None, min(values)))
    return result


def element_problem(element: Element | None, ref: t.TargetRef, parent_id: str | None) -> str:
    if element is None:
        return "TARGET_NOT_FOUND"
    if not element.active:
        return "TARGET_INACTIVE"
    if ref.kind == t.KIND_PRODUCT and element.has_offers:
        return "NEEDS_OFFER_MATCH"
    if ref.kind == t.KIND_OFFER and (element.parent_id is None or (parent_id is not None and element.parent_id != parent_id)):
        return "PARENT_MISMATCH"
    return ""
