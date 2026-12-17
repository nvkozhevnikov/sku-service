"""Record -> typed row, with explicit reasons for a rejected row (ТЗ 6.5 trial parse, 6.7 text is data).

The price grammar is the one of the price-list module (``parse_price``): no guessing between ``1.234`` and
``1,234``.  A price in an unknown currency is rejected: a number without a currency is worse than no row.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

from universal_supplier.price_lists.parse import (AMBIGUOUS, INVALID, NO_PRICE, VALID, ZERO_PRICE, article_key,
                                                  parse_price)

from .profiles.model import FileProfileSpec, normalize_header
from .readers.base import Reader, Record

REJECT_NO_KEY = "NO_KEY"
REJECT_NO_NAME = "NO_NAME"
REJECT_UNKNOWN_CURRENCY = "UNKNOWN_CURRENCY"
REJECT_DUPLICATE_KEY = "DUPLICATE_KEY"

PRICE_STATE = {VALID: "numeric_public", ZERO_PRICE: "zero_invalid", AMBIGUOUS: "ambiguous", INVALID: "parse_error"}
_APPROX = re.compile(r"^(?:[>≥]\s*=?\s*|более\s+|свыше\s+)(\d+)$|^(\d+)\s*\+$")
_PLAIN_QTY = re.compile(r"^(\d+(?:[.,]\d+)?)\s*(?:шт\.?|pcs\.?|ед\.?)?$")
_BARCODE = re.compile(r"^\d{8,14}$")


@dataclass(frozen=True)
class ParseContext:
    default_currency: str | None = None
    price_type: str = "unknown"


@dataclass(frozen=True)
class ParsedRow:
    number: int
    key: str
    article: str
    brand: str
    name: str
    price: Decimal | None
    price_state: str
    price_raw: str
    currency: str | None
    quantity: Decimal | None
    quantity_approx: bool
    availability: str
    availability_raw: str
    ship_days: int | None
    warehouse: str
    url: str
    barcode: str | None
    supplier_ext_id: str
    external_text: dict[str, str] = field(default_factory=dict)   # bounded copy of mapped cells: data, not instructions


@dataclass(frozen=True)
class RowReject:
    number: int
    code: str
    detail: str = ""


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"[ \t]+", " ", str(value).replace("\xa0", " ")).strip()


def parse_quantity(value: Any, spec: FileProfileSpec) -> tuple[Decimal | None, bool, str]:
    """Return (quantity, approximate, error).  ``None`` quantity with no error means "in stock, count unknown"."""
    if value is None or _text(value) == "":
        return None, False, "EMPTY"
    if isinstance(value, bool):
        return None, False, "QTY_INVALID"
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
        return (number, False, "") if number >= 0 else (None, False, "QTY_NEGATIVE")
    text = normalize_header(value)
    if text in spec.stock_text_map:
        mapped = spec.stock_text_map[text]
        return (None if mapped is None else Decimal(mapped)), mapped is not None and mapped > 0, ""
    approx = _APPROX.match(text)
    if approx:
        return Decimal(approx.group(1) or approx.group(2)), True, ""
    plain = _PLAIN_QTY.match(text.replace(" ", ""))
    if plain:
        return Decimal(plain.group(1).replace(",", ".")), False, ""
    return None, False, "QTY_INVALID"


def _cell(record: Record, spec: FileProfileSpec, name: str) -> Any:
    column = spec.column_for(name)
    return record.cells.get(normalize_header(column)) if column else None


def parse_record(record: Record, spec: FileProfileSpec, context: ParseContext) -> ParsedRow | RowReject:
    article = _text(_cell(record, spec, "article"))
    supplier_id = _text(_cell(record, spec, "supplier_id"))
    brand = _text(_cell(record, spec, "brand")) or _text(spec.constants.get("brand"))
    name = _text(_cell(record, spec, "name"))
    if not article and not supplier_id:
        return RowReject(record.number, REJECT_NO_KEY)
    if not name:
        return RowReject(record.number, REJECT_NO_NAME)
    key = f"id:{supplier_id}" if supplier_id else f"art:{article_key(brand)}:{article_key(article)}"

    raw_price = _cell(record, spec, "price")
    parsed = parse_price(raw_price, spec.price_on_request)
    price_raw = _text(raw_price)
    if parsed.state == NO_PRICE:
        state = "price_on_request" if price_raw else "missing"
    else:
        state = PRICE_STATE[parsed.state]
    price = parsed.value if parsed.state == VALID else None

    currency = None
    currency_cell = _text(_cell(record, spec, "currency"))
    if currency_cell:
        currency = spec.currency_map.get(currency_cell.upper())
    elif spec.constants.get("currency"):
        currency = str(spec.constants["currency"]).upper()
    else:
        currency = context.default_currency
    if price is not None and currency is None:
        return RowReject(record.number, REJECT_UNKNOWN_CURRENCY, currency_cell[:40])
    if price is None:
        currency = None  # observations store a currency only together with a numeric price

    quantity, approx, error = parse_quantity(_cell(record, spec, "stock"), spec)
    stock_present = spec.column_for("stock") is not None
    if error == "EMPTY" or not stock_present:
        availability, availability_raw = "unknown", ""
        quantity, approx = None, False
    elif error:
        availability, availability_raw, quantity = "unknown", _text(_cell(record, spec, "stock")), None
    else:
        availability_raw = _text(_cell(record, spec, "stock"))
        availability = "in_stock" if (quantity is None or quantity > 0) else "out_of_stock"

    ship = _text(_cell(record, spec, "ship_days")) or _text(spec.constants.get("ship_days"))
    try:
        ship_days = int(Decimal(ship.replace(",", "."))) if ship else None
    except (InvalidOperation, ValueError):
        ship_days = None
    barcode_text = re.sub(r"\D", "", _text(_cell(record, spec, "barcode")))
    barcode = barcode_text if _BARCODE.match(barcode_text) else None
    external = {name_: _text(record.cells.get(normalize_header(col)))[:300]
                for name_, col in spec.columns.items() if record.cells.get(normalize_header(col)) is not None}
    return ParsedRow(
        number=record.number, key=key, article=article, brand=brand, name=name[:500], price=price, price_state=state,
        price_raw=price_raw[:100], currency=currency, quantity=quantity, quantity_approx=approx,
        availability=availability, availability_raw=availability_raw[:100], ship_days=ship_days,
        warehouse=_text(_cell(record, spec, "warehouse")) or _text(spec.constants.get("warehouse")),
        url=_text(_cell(record, spec, "url")), barcode=barcode, supplier_ext_id=supplier_id, external_text=external)


@dataclass
class ScanStats:
    rows_total: int = 0
    rows_ok: int = 0
    rejected: Counter = field(default_factory=Counter)
    no_price: int = 0
    price_on_request: int = 0
    quantity_approx: int = 0

    @property
    def rows_rejected(self) -> int:
        return sum(self.rejected.values())

    def as_dict(self) -> dict[str, Any]:
        return {"rows_total": self.rows_total, "rows_ok": self.rows_ok, "rows_rejected": self.rows_rejected,
                "rejected": dict(self.rejected), "no_price": self.no_price, "price_on_request": self.price_on_request,
                "quantity_approx": self.quantity_approx}


def iter_rows(reader: Reader, spec: FileProfileSpec, context: ParseContext,
              stats: ScanStats | None = None) -> Iterator[ParsedRow | RowReject]:
    """Yield parsed rows and rejects.  A repeated key is rejected after the first row (ADR-029: owner decides later)."""
    stats = stats if stats is not None else ScanStats()
    seen: set[str] = set()
    for record in reader.records():
        stats.rows_total += 1
        item = parse_record(record, spec, context)
        if isinstance(item, ParsedRow):
            if item.key in seen:
                item = RowReject(record.number, REJECT_DUPLICATE_KEY, item.key[:80])
            else:
                seen.add(item.key)
        if isinstance(item, RowReject):
            stats.rejected[item.code] += 1
        else:
            stats.rows_ok += 1
            stats.no_price += item.price_state == "missing"
            stats.price_on_request += item.price_state == "price_on_request"
            stats.quantity_approx += item.quantity_approx
        yield item
