"""Compare what SKU holds with what the site shows (ТЗ 10.2 ``compare_product``).  Pure: no database, no network.

Every field gets a status and the flags of ТЗ 8.2: a locked product, another writer of the site, a value that a person
changed on the site after the last publication.  An empty SKU value never counts as «erase the site» (8.2.4): it is
``SITE_ONLY`` and nothing more.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Collection, Mapping

from . import types as t

SAME, DIFF, SKU_ONLY, SITE_ONLY, NOT_COMPARABLE = "SAME", "DIFF", "SKU_ONLY", "SITE_ONLY", "NOT_COMPARABLE"
NUMERIC_FIELDS = frozenset({t.PRICE, t.QUANTITY})
DEFAULT_PRICE_TOLERANCE_PCT = Decimal("0.5")


@dataclass(frozen=True)
class FieldDiff:
    field: str
    sku: Any
    site: Any
    status: str
    flags: tuple[str, ...] = ()
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "sku": _plain(self.sku), "site": _plain(self.site), "status": self.status,
                "flags": list(self.flags), "note": self.note}


def _plain(value: Any) -> Any:
    return str(value) if isinstance(value, Decimal) else value


def number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).replace(",", ".").replace(" ", "").replace(" ", ""))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def equal(field: str, sku: Any, site: Any, tolerance_pct: Decimal) -> bool | None:
    """True / False, or None when the two values cannot be compared (a number against a word)."""
    if field in NUMERIC_FIELDS:
        a, b = number(sku), number(site)
        if a is None or b is None:
            return None
        if field == t.QUANTITY or a == b:
            return a == b
        base = max(abs(a), abs(b))
        return base != 0 and abs(a - b) / base * 100 <= tolerance_pct
    if isinstance(sku, bool) or isinstance(site, bool):
        return bool(sku) == bool(site)
    return text(sku) == text(site)


def compare_fields(sku: Mapping[str, Any], site: Mapping[str, Any], *, fields: Collection[str] | None = None,
                   locked: Collection[str] = (), foreign: Collection[str] = (),
                   published: Mapping[str, Any] | None = None,
                   price_tolerance_pct: Decimal = DEFAULT_PRICE_TOLERANCE_PCT,
                   product_locked: bool = False) -> list[FieldDiff]:
    """One ``FieldDiff`` per field in ``fields`` (default: every field either side has)."""
    names = list(fields) if fields is not None else sorted(set(sku) | set(site))
    published = published or {}
    result: list[FieldDiff] = []
    for name in names:
        a, b = sku.get(name), site.get(name)
        flags: list[str] = []
        if product_locked or name in locked:
            flags.append(t.LOCKED)
        if name in foreign:
            flags.append(t.FOREIGN_WRITER)
        if name in published and not _empty(b) and equal(name, published[name], b, price_tolerance_pct) is False:
            flags.append(t.MANUAL_EDIT)          # the site no longer holds what we published (8.2.1)
        note = ""
        if _empty(a) and _empty(b):
            status = SAME
        elif _empty(a):
            status = SITE_ONLY
        elif _empty(b):
            status = SKU_ONLY
        else:
            same = equal(name, a, b, price_tolerance_pct)
            status, note = (NOT_COMPARABLE, "values have different kinds") if same is None else (SAME if same else DIFF, "")
        result.append(FieldDiff(name, a, b, status, tuple(flags), note))
    return result


def summarize(diffs: list[FieldDiff]) -> dict[str, int]:
    counts = {SAME: 0, DIFF: 0, SKU_ONLY: 0, SITE_ONLY: 0, NOT_COMPARABLE: 0}
    for item in diffs:
        counts[item.status] += 1
    return counts
