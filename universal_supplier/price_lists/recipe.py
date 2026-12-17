"""Processing rules for supplier files: JSON recipes (ТЗ V2 §2, step 3 «Своя обработка»).

A recipe is DATA.  It is validated against a fixed schema and interpreted by the code below.
Nothing in it is ever executed: an unknown key or operation is an error with a path.

Operations (V2 §2, step 3):
  1. pick the sheet by name or by number                      ``sheet``
  2. find the header row by a set of headers (synonyms,       ``fields[*].headers``, ``header.required``
     exact match after ``normalize_header``)
  3. repeated headers: every header found below re-defines    ``header.repeat``
     the column map for the rows under it; header rows are never products
  4. column by position with a type check, when a block's     ``fields[*].position_fallback``
     header lacks the field                                    (error of the block if the check fails)
  6. skip section rows, totals and empty rows                 ``rows``
  7. choose, rename and type the fields                       ``fields[*].label``, ``type``
  8. the key rule (trim, drop NBSP, upper-case Latin only) is fixed in ``normalize_key``

  5. two-level header (``header.levels = 2``): the header row is the lower one, the row right above holds
     the group titles («Склад», «В пути»); a field may name its group (``fields[*].group``), so the three
     «Всего / В резерве / Доступно» of the three groups are told apart.  A group title spans the columns to
     its right until the next title (merged cells keep their text in the first cell only).
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from decimal import Decimal

from .parse import (AMBIGUOUS, INVALID, NO_PRICE, VALID, ZERO_PRICE, ParsedPrice, parse_price)
from .profile import normalize_header, normalize_sheet_name
from .workbook import SheetData

SCHEMA_ID = "price-recipe/1"
FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FIELD_TYPES = ("text", "number", "price")
CHECKS = ("number_positive", "number", "text")
MAX_HEADER_SEARCH = 200
NO_PRICE_PHRASES = ("по запросу", "уточняйте")
KEY_FIELD, NAME_FIELD, PRICE_FIELD = "article", "name", "price"

RECIPE_JSON_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": SCHEMA_ID,
    "type": "object",
    "additionalProperties": False,
    "required": ["schema", "fields"],
    "properties": {
        "schema": {"const": SCHEMA_ID},
        "sheet": {"type": "object", "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "index": {"type": "integer", "minimum": 1}}},
        "header": {"type": "object", "additionalProperties": False, "properties": {
            "row": {"type": "integer", "minimum": 1},
            "search_rows": {"type": "integer", "minimum": 1, "maximum": MAX_HEADER_SEARCH},
            "repeat": {"type": "boolean"},
            "required": {"type": "array", "items": {"type": "string"}},
            "levels": {"enum": [1, 2]}}},
        "fields": {"type": "object", "minProperties": 1, "propertyNames": {"pattern": FIELD_KEY_RE.pattern},
                   "additionalProperties": {"type": "object", "additionalProperties": False, "required": ["headers"], "properties": {
                       "headers": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                       "label": {"type": "string"},
                       "type": {"enum": list(FIELD_TYPES)},
                       "optional": {"type": "boolean"},
                       "group": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                       "position_fallback": {"type": "object", "additionalProperties": False, "required": ["column", "check"],
                                             "properties": {"column": {"type": "string", "pattern": "^[A-Z]{1,3}$"},
                                                            "check": {"enum": list(CHECKS)}}}}}},
        "rows": {"type": "object", "additionalProperties": False, "properties": {
            "skip_sections": {"type": "boolean"}, "skip_empty": {"type": "boolean"},
            "skip_totals": {"type": "array", "items": {"type": "string"}}}},
    },
}


class RecipeError(ValueError):
    """A recipe that does not match the schema; the text names the place."""


class RecipeBlocked(ValueError):
    """The file does not fit the recipe: no new result is produced (BLOCK_BATCH).  ``code`` + row in the detail."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# --------------------------------------------------------------------------- validation

def _fail(path: str, message: str):
    raise RecipeError(f"{path}: {message}")


def _only(obj: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        _fail(path, f"неизвестные ключи {unknown} (операция не поддерживается)")


DEFAULT_ARTICLE = ("артикул", "арт.", "код", "код товара", "артикул поставщика", "vendorcode", "sku", "article")
DEFAULT_NAME = ("наименование", "название", "номенклатура", "наименование товара", "name", "title")
DEFAULT_PRICE = ("руб", "руб.", "цена", "цена, руб", "цена руб", "цена с ндс", "цена, руб.", "price")


def default_spec(*, article=DEFAULT_ARTICLE, name=DEFAULT_NAME, price=DEFAULT_PRICE) -> dict:
    """The built-in recognition: one header row found by synonyms, section rows skipped."""
    return {
        "schema": SCHEMA_ID, "sheet": {},
        "header": {"search_rows": 40, "repeat": False, "required": [KEY_FIELD, NAME_FIELD], "levels": 1},
        "fields": {
            KEY_FIELD: {"headers": list(article), "label": "Артикул", "type": "text"},
            NAME_FIELD: {"headers": list(name), "label": "Наименование", "type": "text"},
            PRICE_FIELD: {"headers": list(price), "label": "Цена, ₽", "type": "price"},
        },
        "rows": {"skip_sections": True, "skip_empty": True, "skip_totals": []},
    }


def validate_spec(body) -> dict:
    """Return the normalized recipe or raise ``RecipeError``.  Never executes anything."""
    if not isinstance(body, dict):
        _fail("$", "рецепт должен быть объектом JSON")
    _only(body, {"schema", "sheet", "header", "fields", "rows"}, "$")
    if body.get("schema") != SCHEMA_ID:
        _fail("$.schema", f"нужно значение «{SCHEMA_ID}»")
    spec: dict = {"schema": SCHEMA_ID}
    sheet = body.get("sheet", {})
    if not isinstance(sheet, dict):
        _fail("$.sheet", "объект")
    _only(sheet, {"name", "index"}, "$.sheet")
    if "name" in sheet and "index" in sheet:
        _fail("$.sheet", "укажите или name, или index")
    if "name" in sheet and (not isinstance(sheet["name"], str) or not sheet["name"].strip()):
        _fail("$.sheet.name", "непустая строка")
    if "index" in sheet and (not isinstance(sheet["index"], int) or isinstance(sheet["index"], bool) or sheet["index"] < 1):
        _fail("$.sheet.index", "целое число от 1")
    spec["sheet"] = dict(sheet)

    header = body.get("header", {})
    if not isinstance(header, dict):
        _fail("$.header", "объект")
    _only(header, {"row", "search_rows", "repeat", "required", "levels"}, "$.header")
    levels = header.get("levels", 1)
    if levels not in (1, 2) or isinstance(levels, bool):
        _fail("$.header.levels", "1 или 2")
    row = header.get("row")
    if row is not None and (not isinstance(row, int) or isinstance(row, bool) or row < 1):
        _fail("$.header.row", "целое число от 1")
    search = header.get("search_rows", 40)
    if not isinstance(search, int) or isinstance(search, bool) or not 1 <= search <= MAX_HEADER_SEARCH:
        _fail("$.header.search_rows", f"целое число 1–{MAX_HEADER_SEARCH}")
    repeat = header.get("repeat", False)
    if not isinstance(repeat, bool):
        _fail("$.header.repeat", "true или false")

    fields = body.get("fields")
    if not isinstance(fields, dict) or not fields:
        _fail("$.fields", "нужен хотя бы один заголовок")
    normalized_fields: dict = {}
    for key, item in fields.items():
        path = f"$.fields.{key}"
        if not FIELD_KEY_RE.fullmatch(str(key)):
            _fail(path, "ключ поля: латиница, цифры и _, начинается с буквы")
        if not isinstance(item, dict):
            _fail(path, "объект")
        _only(item, {"headers", "label", "type", "optional", "position_fallback", "group"}, path)
        headers = item.get("headers")
        if not isinstance(headers, list) or not headers or not all(isinstance(h, str) and normalize_header(h) for h in headers):
            _fail(path + ".headers", "непустой список заголовков")
        kind = item.get("type", "price" if key == PRICE_FIELD else "text")
        if kind not in FIELD_TYPES:
            _fail(path + ".type", f"один из {list(FIELD_TYPES)}")
        optional = item.get("optional", False)
        if not isinstance(optional, bool):
            _fail(path + ".optional", "true или false")
        label = item.get("label", key)
        if not isinstance(label, str) or not label.strip() or len(label) > 100:
            _fail(path + ".label", "строка до 100 символов")
        entry = {"headers": [normalize_header(h) for h in headers], "label": label.strip(), "type": kind, "optional": optional}
        group = item.get("group")
        if group is not None:
            if levels != 2:
                _fail(path + ".group", "группа задаётся только при двухуровневой шапке (header.levels = 2)")
            if not isinstance(group, list) or not group or not all(isinstance(g, str) and normalize_header(g) for g in group):
                _fail(path + ".group", "непустой список названий группы")
            entry["group"] = [normalize_header(g) for g in group]
        fallback = item.get("position_fallback")
        if fallback is not None:
            if not isinstance(fallback, dict):
                _fail(path + ".position_fallback", "объект")
            _only(fallback, {"column", "check"}, path + ".position_fallback")
            column, check = fallback.get("column"), fallback.get("check")
            if not isinstance(column, str) or not re.fullmatch(r"[A-Z]{1,3}", column):
                _fail(path + ".position_fallback.column", "буква колонки, например M")
            if check not in CHECKS:
                _fail(path + ".position_fallback.check", f"один из {list(CHECKS)}")
            entry["position_fallback"] = {"column": column, "check": check}
        normalized_fields[str(key)] = entry
    if KEY_FIELD not in normalized_fields:
        _fail("$.fields", f"нужно поле «{KEY_FIELD}» (ключ строки)")
    if PRICE_FIELD not in normalized_fields:
        _fail("$.fields", f"нужно поле «{PRICE_FIELD}»")
    if normalized_fields[PRICE_FIELD]["type"] != "price":
        _fail("$.fields.price.type", "поле price должно иметь тип price")
    spec["fields"] = normalized_fields
    required = header.get("required", [KEY_FIELD] + ([NAME_FIELD] if NAME_FIELD in normalized_fields else []))
    if (not isinstance(required, list) or not required or any(r not in normalized_fields for r in required)
            or KEY_FIELD not in required):
        _fail("$.header.required", f"список полей из $.fields, обязательно «{KEY_FIELD}»")
    spec["header"] = {"search_rows": search, "repeat": repeat, "required": list(dict.fromkeys(required)), "levels": levels}
    if row is not None:
        spec["header"]["row"] = row

    rows = body.get("rows", {})
    if not isinstance(rows, dict):
        _fail("$.rows", "объект")
    _only(rows, {"skip_sections", "skip_empty", "skip_totals"}, "$.rows")
    for name in ("skip_sections", "skip_empty"):
        if not isinstance(rows.get(name, True), bool):
            _fail(f"$.rows.{name}", "true или false")
    totals = rows.get("skip_totals", [])
    if not isinstance(totals, list) or not all(isinstance(t, str) and t.strip() for t in totals):
        _fail("$.rows.skip_totals", "список слов")
    spec["rows"] = {"skip_sections": rows.get("skip_sections", True), "skip_empty": rows.get("skip_empty", True),
                    "skip_totals": [normalize_header(t) for t in totals]}
    return spec


def spec_from_text(text: str) -> dict:
    import json
    try:
        body = json.loads(text)
    except ValueError as error:
        raise RecipeError(f"$: не JSON ({error})") from None
    return validate_spec(body)


# --------------------------------------------------------------------------- key rule

_INVISIBLE = dict.fromkeys(map(ord, "   ​‌‍﻿"))
_LATIN = re.compile(r"[a-z]+")


def normalize_key(value) -> str:
    """V2 §2 op. 8: trim, drop NBSP, upper-case Latin.  Leading zeros, dashes, suffixes and
    letters of different alphabets stay as they are (Cyrillic «М» is not Latin «M»)."""
    text = key_text(value)
    return _LATIN.sub(lambda m: m.group().upper(), text.translate(_INVISIBLE).strip())


def key_text(value) -> str:
    """Cell value as text; a whole number from a numeric cell has no «.0»."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


# --------------------------------------------------------------------------- extraction

@dataclass
class GRow:
    sheet: str
    row: int
    hidden: bool
    block: int  # header row of the block the row belongs to
    key: str
    article: str  # display form of the key cell
    values: dict  # field -> typed value (str / ParsedPrice)
    source: dict  # field -> text as read
    warnings: list[str] = field(default_factory=list)


@dataclass
class Skipped:
    sheet: str
    row: int
    code: str  # SECTION_ROW | TOTAL_ROW | HEADER_ROW
    text: str = ""


@dataclass
class Block:
    sheet: str
    header_row: int
    columns: dict  # field -> column letter
    by_position: list[str]  # fields taken by position (the header lacked them)
    rows: int = 0
    last_row: int = 0


@dataclass
class Extracted:
    rows: list[GRow]
    skipped: list[Skipped]
    blocks: list[Block]
    sheet_names: list[str]
    used_sheets: list[str]
    price_date_text: str = ""


def _letter(index: int) -> str:
    from openpyxl.utils import get_column_letter
    return get_column_letter(index + 1)


def _index(letter: str) -> int:
    from openpyxl.utils import column_index_from_string
    return column_index_from_string(letter) - 1


def _cell(values: tuple, index: int):
    return values[index] if 0 <= index < len(values) else None


def _empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _display(value) -> str:
    text = key_text(value).translate(_INVISIBLE.__class__(_INVISIBLE)) if False else key_text(value)
    return re.sub(r"\s+", " ", text.replace(" ", " ").replace(" ", " ")).strip()


def _check(check: str, value) -> bool:
    if check == "text":
        return isinstance(value, str) and bool(value.strip())
    parsed = parse_price(value, NO_PRICE_PHRASES)
    if check == "number_positive":
        return parsed.state == VALID
    return parsed.state in (VALID, ZERO_PRICE)  # "number"


def _select_sheets(sheets: list[SheetData], all_names: list[str], spec: dict) -> list[SheetData]:
    by_name = {normalize_sheet_name(sheet.name): sheet for sheet in sheets}
    pick = spec["sheet"]
    if "name" in pick:
        key = normalize_sheet_name(pick["name"])
        if sum(1 for raw in all_names if normalize_sheet_name(raw) == key) > 1:
            raise RecipeBlocked("SHEET_AMBIGUOUS", pick["name"])
        if key not in by_name:
            raise RecipeBlocked("SHEET_MISSING", pick["name"])
        return [by_name[key]]
    if "index" in pick:
        if pick["index"] > len(all_names):
            raise RecipeBlocked("SHEET_MISSING", f"лист №{pick['index']} (в файле листов: {len(all_names)})")
        wanted = normalize_sheet_name(all_names[pick["index"] - 1])
        return [by_name[wanted]] if wanted in by_name else []
    return list(sheets[:1])


def _group_cells(values: tuple) -> list[str]:
    """Group title of every column of the row above the header: the nearest title at or to the left."""
    out, current = [], ""
    for value in values:
        text = normalize_header(value) if isinstance(value, str) else ""
        if text:
            current = text
        out.append(current)
    return out


def _detect_header(values: tuple, spec: dict, groups: list[str] | None = None) -> dict | None:
    """field -> [column indexes] if the row holds every required field's header, else None.
    A field with ``group`` matches only under that group title (``groups`` = titles of the row above)."""
    cells = [normalize_header(v) if isinstance(v, str) else "" for v in values]
    found: dict[str, list[int]] = {}
    for key, item in spec["fields"].items():
        wanted = item.get("group")
        hits = [i for i, text in enumerate(cells) if text and text in item["headers"]
                and (wanted is None or (groups is not None and i < len(groups) and groups[i] in wanted))]
        if hits:
            found[key] = hits
    if all(key in found for key in spec["header"]["required"]):
        return found
    return None


def extract(sheets: list[SheetData], all_names: list[str], spec: dict) -> Extracted:
    """Rows of the price list by the recipe.  Raises ``RecipeBlocked`` when the file does not fit it."""
    chosen = _select_sheets(sheets, all_names, spec)
    if not chosen:
        raise RecipeBlocked("SHEET_MISSING", "лист не прочитан")
    result = Extracted([], [], [], list(all_names), [sheet.name for sheet in chosen])
    for sheet in chosen:
        _extract_sheet(sheet, spec, result)
    if not result.blocks:
        raise RecipeBlocked("HEADER_ROW_NOT_FOUND", f"{chosen[0].name}: нет строки с заголовками "
                            f"{[spec['fields'][k]['headers'][0] for k in spec['header']['required']]}")
    return result


def _extract_sheet(sheet: SheetData, spec: dict, out: Extracted) -> None:
    fixed_row = spec["header"].get("row")
    window = spec["header"]["search_rows"]
    repeat = spec["header"]["repeat"]
    fields = spec["fields"]
    rules = spec["rows"]
    current: Block | None = None
    columns: dict[str, int] = {}
    fallbacks: dict[str, tuple[int, str]] = {}
    pending: list[tuple[str, int, object]] = []  # (field, row, raw) cells to check by position

    def close_block() -> None:
        nonlocal pending
        if current is None:
            return
        for name in current.by_position:
            index, check = fallbacks[name]
            cells = [(row, raw) for f, row, raw in pending if f == name and not _empty(raw)]
            if not cells:
                raise RecipeBlocked("POSITION_CHECK_FAILED", f"{sheet.name}, шапка в строке {current.header_row}: "
                                    f"в колонке {_letter(index)} нет значений для «{fields[name]['label']}»")
            bad = [(row, raw) for row, raw in cells if not _check(check, raw)]
            if bad:
                row, raw = bad[0]
                raise RecipeBlocked("POSITION_CHECK_FAILED", f"{sheet.name}, шапка в строке {current.header_row}: колонка "
                                    f"{_letter(index)} не прошла проверку «{check}» в строке {row} (значение {str(raw)[:30]!r})")
        pending = []

    two_level = spec["header"].get("levels", 1) == 2
    above = None
    for row in sheet.rows:
        prior, above = above, row
        if fixed_row:
            is_header_candidate = row.number == fixed_row or (repeat and current is not None)
        else:
            is_header_candidate = current is not None or row.number <= window
        groups = _group_cells(prior.values) if two_level and prior is not None and prior.number == row.number - 1 else None
        header = _detect_header(row.values, spec, groups) if is_header_candidate else None
        if header is not None:
            if current is not None and not repeat:
                raise RecipeBlocked("HEADER_REPEATED", f"{sheet.name}, строка {row.number}: повторная шапка; "
                                    "включите правило «повторные шапки» (header.repeat)")
            close_block()
            columns, fallbacks, by_position = {}, {}, []
            for name, hits in header.items():
                if len(hits) > 1:
                    raise RecipeBlocked("COLUMN_AMBIGUOUS", f"{sheet.name}, строка {row.number}: «{fields[name]['label']}» "
                                        f"в колонках {[_letter(i) for i in hits]}")
                columns[name] = hits[0]
            for name, item in fields.items():
                if name in columns:
                    continue
                fb = item.get("position_fallback")
                if fb is not None:
                    index = _index(fb["column"])
                    if index in columns.values():
                        raise RecipeBlocked("POSITION_COLUMN_TAKEN", f"{sheet.name}, строка {row.number}: колонка "
                                            f"{fb['column']} уже занята другим полем")
                    columns[name] = index
                    fallbacks[name] = (index, fb["check"])
                    by_position.append(name)
                elif not item["optional"]:
                    raise RecipeBlocked("REQUIRED_HEADER_MISSING", f"{sheet.name}, строка {row.number}: нет заголовка "
                                        f"«{item['headers'][0]}» для поля «{item['label']}»")
            current = Block(sheet.name, row.number, {n: _letter(i) for n, i in columns.items()}, by_position)
            out.blocks.append(current)
            out.skipped.append(Skipped(sheet.name, row.number, "HEADER_ROW"))
            continue
        if current is None:
            for value in row.values:
                if isinstance(value, str) and not out.price_date_text and re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}", value):
                    out.price_date_text = value.strip()
            continue
        _data_row(sheet, row, current, columns, fallbacks, spec, out, pending, rules)
    close_block()


def _data_row(sheet, row, block: Block, columns: dict, fallbacks: dict, spec: dict, out: Extracted, pending: list, rules: dict):
    fields = spec["fields"]
    key_cell = _cell(row.values, columns[KEY_FIELD])
    others = {name: _cell(row.values, index) for name, index in columns.items() if name != KEY_FIELD}
    key_empty = _empty(key_cell)
    others_empty = all(_empty(value) for value in others.values())
    if key_empty and others_empty:
        return  # empty row
    shown = _display(key_cell)
    if not key_empty and any(shown and normalize_header(shown).startswith(word) for word in rules["skip_totals"]):
        out.skipped.append(Skipped(sheet.name, row.number, "TOTAL_ROW", shown))
        return
    price_empty = _empty(others.get(PRICE_FIELD))
    name_empty = _empty(others.get(NAME_FIELD)) if NAME_FIELD in others else True
    # Section heading: text only in the key column; or a sub-heading without a key whose price cell is not a
    # number (JET rows 146 and 157 repeat the unit labels, «руб» included, without «Артикул»).
    price_state = parse_price(others.get(PRICE_FIELD), NO_PRICE_PHRASES).state if PRICE_FIELD in others else NO_PRICE
    numeric_price = price_state in (VALID, ZERO_PRICE)
    # Numbers next to a title are sums of a group (stock per group in Maihong), not a product.
    other_cells_empty = all(_empty(v) for k, v in others.items()
                            if k not in (PRICE_FIELD, NAME_FIELD) and fields[k]["type"] != "number")
    if rules["skip_sections"] and ((not key_empty and price_empty and name_empty and other_cells_empty)
                                   or (key_empty and not numeric_price)):
        out.skipped.append(Skipped(sheet.name, row.number, "SECTION_ROW", shown or _display(others.get(NAME_FIELD))))
        return
    for name in fallbacks:
        pending.append((name, row.number, others[name]))
    values: dict = {}
    source: dict = {}
    warnings: list[str] = []
    for name, item in fields.items():
        if name == KEY_FIELD or name not in columns:
            continue
        raw = others.get(name)
        source[name] = _display(raw)
        if item["type"] == "price":
            values[name] = parse_price(raw, NO_PRICE_PHRASES)
        elif item["type"] == "number":
            values[name] = _number(raw)
        else:
            values[name] = _display(raw)
    if isinstance(key_cell, (int, float)) and not isinstance(key_cell, bool):
        warnings.append("ARTICLE_WAS_NUMBER")
    if row.hidden:
        warnings.append("HIDDEN_ROW")
    block.rows += 1
    block.last_row = row.number
    out.rows.append(GRow(sheet.name, row.number, row.hidden, block.header_row, normalize_key(key_cell), shown, values, source, warnings))


def _number(raw):
    if _empty(raw):
        return None
    parsed = parse_price(raw, NO_PRICE_PHRASES)
    return parsed.value if parsed.state == VALID else (Decimal(0) if parsed.state == ZERO_PRICE else None)


# --------------------------------------------------------------------------- helpers for the UI and tests

def preview_rows(sheets: list[SheetData], limit: int = 20, width: int = 12) -> list[dict]:
    """First non-empty rows of the first sheet as plain text (for «что считано»)."""
    rows = []
    for sheet in sheets[:1]:
        for row in sheet.rows:
            cells = [_display(v) for v in row.values[:width]]
            if any(cells):
                rows.append({"sheet": sheet.name, "row": row.number, "cells": cells})
            if len(rows) >= limit:
                break
    return rows


def describe(spec: dict) -> str:
    return "; ".join(f"{k}: {' | '.join(v['headers'])}" for k, v in spec["fields"].items())


def clone(spec: dict) -> dict:
    return copy.deepcopy(spec)
