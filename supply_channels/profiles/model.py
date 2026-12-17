"""Profile mapping of one file or feed of one supplier.

A profile version is data only (JSON).  It never holds a formula, a URL to fetch or a secret.
Validation is strict: an unknown key is an error, so a typo cannot silently drop a column.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from ..errors import ChannelError

FORMATS = ("xlsx", "csv", "yml", "xml")
FIELDS = ("article", "brand", "name", "price", "currency", "vat_included", "stock", "warehouse", "ship_days",
          "url", "barcode", "supplier_id")
KNOWN_KEYS = {"format", "sheet", "header_row", "expected_columns", "encoding", "delimiter", "columns", "constants",
              "price_on_request", "stock_text_map", "currency_map", "offer_path"}
ENCODINGS = ("auto", "utf-8", "cp1251")
CURRENCIES = ("RUB", "USD", "EUR", "CNY")
DEFAULT_ON_REQUEST = ("по запросу", "под заказ", "звоните", "уточняйте", "договорная", "-", "—")
DEFAULT_CURRENCY_MAP = {
    "RUB": "RUB", "RUR": "RUB", "₽": "RUB", "РУБ": "RUB", "РУБ.": "RUB", "РУБЛЬ": "RUB", "РУБЛЕЙ": "RUB",
    "USD": "USD", "$": "USD", "US$": "USD", "ДОЛЛ": "USD", "ДОЛЛАР": "USD", "ДОЛЛ.": "USD",
    "EUR": "EUR", "€": "EUR", "ЕВРО": "EUR",
    "CNY": "CNY", "RMB": "CNY", "¥": "CNY", "ЮАНЬ": "CNY", "ЮАНЕЙ": "CNY",
}
# Text stock values.  The table of a profile extends or replaces these; ">10" is read by a rule, not by a table.
DEFAULT_STOCK_TEXT = {"нет": 0, "нет в наличии": 0, "отсутствует": 0, "в наличии": None, "есть": None,
                      "много": 10, "мало": 1}


def normalize_header(value: Any) -> str:
    text = "" if value is None else str(value)
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip().lower().replace("ё", "е")


@dataclass(frozen=True)
class FileProfileSpec:
    format: str
    columns: Mapping[str, str]
    sheet: str | None = None
    header_row: int | str = "auto"
    expected_columns: tuple[str, ...] = ()
    encoding: str = "auto"
    delimiter: str = "auto"
    constants: Mapping[str, str] = field(default_factory=dict)
    price_on_request: tuple[str, ...] = DEFAULT_ON_REQUEST
    stock_text_map: Mapping[str, int | None] = field(default_factory=lambda: dict(DEFAULT_STOCK_TEXT))
    currency_map: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_CURRENCY_MAP))
    offer_path: str = "yml_catalog/shop/offers/offer"

    def as_mapping(self) -> dict[str, Any]:
        """Canonical JSON form stored in ``file_profiles.mapping`` (round-trips through :func:`parse_profile`)."""
        return {"format": self.format, "sheet": self.sheet, "header_row": self.header_row,
                "expected_columns": list(self.expected_columns), "encoding": self.encoding,
                "delimiter": self.delimiter, "columns": dict(self.columns), "constants": dict(self.constants),
                "price_on_request": list(self.price_on_request), "stock_text_map": dict(self.stock_text_map),
                "currency_map": dict(self.currency_map), "offer_path": self.offer_path}

    def column_for(self, name: str) -> str | None:
        return self.columns.get(name)


def parse_profile(mapping: Mapping[str, Any]) -> FileProfileSpec:
    if not isinstance(mapping, Mapping):
        raise ChannelError("PROFILE_INVALID", "mapping must be an object")
    unknown = sorted(set(mapping) - KNOWN_KEYS)
    if unknown:
        raise ChannelError("PROFILE_UNKNOWN_KEY", ", ".join(map(str, unknown))[:200])
    fmt = mapping.get("format")
    if fmt not in FORMATS:
        raise ChannelError("PROFILE_FORMAT", str(fmt)[:40])
    columns = mapping.get("columns")
    if not isinstance(columns, Mapping) or not columns:
        raise ChannelError("PROFILE_NO_COLUMNS")
    bad = sorted(set(columns) - set(FIELDS))
    if bad:
        raise ChannelError("PROFILE_UNKNOWN_FIELD", ", ".join(map(str, bad))[:200])
    if not all(isinstance(value, str) and value.strip() for value in columns.values()):
        raise ChannelError("PROFILE_COLUMN_NAME", "column names are non-empty strings")
    constants = dict(mapping.get("constants") or {})
    allowed_constants = {"currency", "brand", "vat_included", "warehouse", "ship_days"}
    if not set(constants) <= allowed_constants:
        raise ChannelError("PROFILE_CONSTANT", ", ".join(sorted(set(constants) - allowed_constants))[:200])
    if "currency" in constants and str(constants["currency"]).upper() not in CURRENCIES:
        raise ChannelError("PROFILE_CURRENCY", str(constants["currency"])[:20])
    if not ("article" in columns or "supplier_id" in columns):
        raise ChannelError("PROFILE_NO_KEY", "article or supplier_id column is required")
    if "name" not in columns:
        raise ChannelError("PROFILE_NO_NAME")
    header_row = mapping.get("header_row", "auto")
    if header_row != "auto" and not (isinstance(header_row, int) and not isinstance(header_row, bool) and header_row >= 1):
        raise ChannelError("PROFILE_HEADER_ROW", str(header_row)[:20])
    encoding = mapping.get("encoding", "auto")
    if encoding not in ENCODINGS:
        raise ChannelError("PROFILE_ENCODING", str(encoding)[:20])
    delimiter = mapping.get("delimiter", "auto")
    if delimiter not in ("auto", ";", ",", "\t", "|"):
        raise ChannelError("PROFILE_DELIMITER")
    stock_map = dict(DEFAULT_STOCK_TEXT)
    for key, value in (mapping.get("stock_text_map") or {}).items():
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
            raise ChannelError("PROFILE_STOCK_MAP", str(key)[:40])
        stock_map[normalize_header(key)] = value
    currency_map = dict(DEFAULT_CURRENCY_MAP)
    for key, value in (mapping.get("currency_map") or {}).items():
        if str(value).upper() not in CURRENCIES:
            raise ChannelError("PROFILE_CURRENCY_MAP", str(key)[:40])
        currency_map[str(key).strip().upper()] = str(value).upper()
    phrases = tuple(normalize_header(item) for item in (mapping.get("price_on_request") or DEFAULT_ON_REQUEST))
    expected = tuple(str(item) for item in (mapping.get("expected_columns") or ()))
    sheet = mapping.get("sheet")
    if sheet is not None and not isinstance(sheet, str):
        raise ChannelError("PROFILE_SHEET")
    return FileProfileSpec(
        format=fmt, columns=dict(columns), sheet=sheet, header_row=header_row, expected_columns=expected,
        encoding=encoding, delimiter=delimiter, constants=constants, price_on_request=phrases,
        stock_text_map=stock_map, currency_map=currency_map,
        offer_path=str(mapping.get("offer_path") or "yml_catalog/shop/offers/offer"))


def structure_fingerprint(fmt: str, columns: list[tuple[str, str]]) -> str:
    """Hash of the list of headers and their types (ТЗ 6.5).  Order matters: a moved column is a new structure."""
    payload = json.dumps({"format": fmt, "columns": [[normalize_header(n), t] for n, t in columns]},
                         ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def is_numeric_cell(value: Any) -> bool | None:
    """True for a number, False for text, None for an empty cell.  Stored values only: a formula text is text."""
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        return True
    try:
        Decimal(str(value).replace(" ", "").replace("\xa0", "").replace(",", "."))
        return True
    except InvalidOperation:
        return False


def type_from_counts(non_empty: int, numeric: int) -> str:
    """``number`` when most non-empty cells are numbers, ``text`` otherwise, ``empty`` with no cells."""
    if non_empty == 0:
        return "empty"
    return "number" if numeric * 2 > non_empty else "text"
