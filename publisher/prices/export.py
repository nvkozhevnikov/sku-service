"""XLSX and CSV of a plan: the whole filtered set, never one page of the screen (ТЗ E2.1 §8)."""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from decimal import Decimal
from tempfile import SpooledTemporaryFile
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from . import codes

MOSCOW = ZoneInfo("Europe/Moscow")
KINDS = {"product": "товар", "offer": "ТП"}
ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _hints(row: Mapping[str, Any]) -> str:
    return "; ".join(f"{KINDS.get(c.get('kind'), '')} {c.get('id', '')} {c.get('name', '')} {c.get('reason') or ''}".strip() for c in row["candidates"])


def _regional(row: Mapping[str, Any], group: int) -> Decimal | None:
    """The regional price as the dry run saw it; empty when the rule does not keep it or the card has no such record."""
    return next((Decimal(x["price"]) for x in row["regional"] if x["group"] == group), None)


def _parent(row: Mapping[str, Any], key: str) -> Decimal | None:
    """BASE of the parent of an offer: now, or as the site itself will make it after the write."""
    prices = (row["parent"] or {}).get("prices") or ()
    return next((Decimal(x[key]) for x in prices if x["group"] == 1 and x[key] is not None), None)


SOURCE: list[tuple[str, Callable[[Mapping[str, Any]], Any]]] = [
    ("Артикул", lambda r: r["article"]), ("Модель", lambda r: r["model"]), ("Название", lambda r: r["name"]), ("Бренд", lambda r: r["brand"]),
    ("Цена источника", lambda r: r["source_price"]), ("Валюта", lambda r: r["source_currency"]), ("Дата наблюдения (МСК)", lambda r: r["observed_at"]),
    ("Ссылка поставщика", lambda r: r["source_url"]), ("Позиция SKU", lambda r: r["source_ref"])]
CARD = [("Вид", lambda r: KINDS.get(r["target_kind"], "")), ("ID на сайте", lambda r: r["target_id"]), ("Карточка", lambda r: r["target_name"])]
PRICES = [("Цена на сайте", lambda r: r["old_price"]), ("MSK на сайте", lambda r: _regional(r, 3)), ("SPB на сайте", lambda r: _regional(r, 4)),
          ("Предлагаемая цена", lambda r: r["new_price"]),
          ("Разница, ₽", lambda r: r["new_price"] - r["old_price"] if r["new_price"] is not None and r["old_price"] is not None else None),
          ("Разница, %", lambda r: r["change_pct"])]
PARENT = [("Основная карточка", lambda r: (r["parent"] or {}).get("id")), ("Её цена сейчас", lambda r: _parent(r, "price")),
          ("Её цена после записи", lambda r: _parent(r, "new"))]
REASON = [("Код", lambda r: r["code"]), ("Причина", lambda r: codes.text(r["code"])), ("Подробности", lambda r: r["detail"])]
DOUBLE = [("Дубль той же карточки", lambda r: "да" if r["is_duplicate"] else "")]

SHEETS: dict[str, tuple[str, Callable[[Mapping[str, Any]], bool], list]] = {
    "changes": ("Изменения", lambda r: r["bucket"] in (codes.READY, codes.REVIEW), CARD + PRICES + PARENT + REASON + DOUBLE + SOURCE),
    "needs": ("Нужна связь", lambda r: r["bucket"] == codes.NEEDS, SOURCE + REASON + [("Статус связи", lambda r: r["match_status"]), ("Возможные карточки", _hints)]),
    "blocked": ("Заблокировано", lambda r: r["bucket"] == codes.BLOCKED, REASON + CARD + PRICES + SOURCE),
    "results": ("Результат применения", lambda r: r["result_code"] is not None and not r["is_duplicate"],
                CARD + PRICES + [("Результат", lambda r: r["result_code"]), ("Пояснение", lambda r: codes.text(r["result_code"])),
                                 ("Подтверждено чтением", lambda r: Decimal(r["confirmed_price"]) if r["confirmed_price"] else None), ("Артикул", lambda r: r["article"])]),
    "unchanged": ("Без изменений", lambda r: r["bucket"] == codes.UNCHANGED, CARD + PRICES + REASON + DOUBLE + SOURCE),
}


def _value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M")
    if isinstance(value, str):
        return ILLEGAL.sub("", value)[:32000]
    return value


def xlsx(rows: Iterable[Mapping[str, Any]]) -> SpooledTemporaryFile:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    book = Workbook(write_only=True)
    sheets = {}
    for key, (title, _, columns) in SHEETS.items():
        sheets[key] = sheet = book.create_sheet(title)
        sheet.freeze_panes = "A2"
        for number in range(len(columns)):
            sheet.column_dimensions[chr(65 + number)].width = 18
        header = []
        for name, _ in columns:
            cell = WriteOnlyCell(sheet, name)
            cell.font = Font(bold=True)
            header.append(cell)
        sheet.append(header)
    for row in rows:
        for key, (_, wanted, columns) in SHEETS.items():
            if wanted(row):
                cells = []
                for _, read in columns:
                    cell = WriteOnlyCell(sheets[key], _value(read(row)))
                    if cell.data_type == "f":        # supplier text that starts with «=» stays text
                        cell.data_type = "s"
                    cells.append(cell)
                sheets[key].append(cells)
    out = SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    book.save(out)
    out.seek(0)
    return out


def _csv_safe(value: Any) -> str:
    value = _value(value)
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    text = str(value)
    return "'" + text if text[:1] in "=+-@\t\r" and text else text


def csv_lines(rows: Iterable[Mapping[str, Any]], sheet: str) -> Iterable[bytes]:
    _, wanted, columns = SHEETS[sheet]

    def line(values) -> bytes:
        buffer = io.StringIO()
        csv.writer(buffer, delimiter=";", lineterminator="\r\n").writerow(values)
        return buffer.getvalue().encode("utf-8")
    yield b"\xef\xbb\xbf" + line([name for name, _ in columns])
    for row in rows:
        if wanted(row):
            yield line([_csv_safe(read(row)) for _, read in columns])
