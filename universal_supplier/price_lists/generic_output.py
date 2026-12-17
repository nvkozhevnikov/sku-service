"""Files of a generic price run: the import workbook, the report and the file name (ТЗ V2 step 5).

The import workbook has the FIXED layout KDA needs (sheet 1 «Товары», sheet 2 «ТП», columns as in
``output.build_kda``); the column editor never changes it.  The report follows the column order and
headers chosen in step 3.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook

from .fx import FxRate
from .generic import GenericProfile
from .generic_match import (FLAG_LABELS, NOT_FOUND, NOT_IN_PRICE, REASON_LABELS, REVIEW, STATUS_LABELS, UPDATE, WARNING_LABELS, MatchedRow, MatchResult)
from .output import _labels, _num, _pct, _save as _save_raw, _sheet
from .recipe import Extracted, PRICE_FIELD

IMPORT_PRODUCT_HEADER = ("ID элемента", "Артикул в прайсе", "Цена BASE", "Валюта BASE")
IMPORT_OFFER_HEADER = ("ID родителя", "Внешний код ТП", "Название ТП", "Артикул в прайсе", "Цена BASE", "Валюта BASE")
SKIP_LABELS = {"SECTION_ROW": "строка раздела", "TOTAL_ROW": "итоговая строка", "HEADER_ROW": "строка шапки",
               "DUPLICATE_SAME_DATA": "повтор с теми же данными"}


def _save(book: Workbook) -> bytes:
    """Supplier text is data: a cell that starts with «=» must never become a formula in the XLSX we hand out."""
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    return _save_raw(book)


def _safe(part: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", part.strip(), flags=re.UNICODE).strip("_") or "price"


def file_name(profile: GenericProfile, run_id: int, day: date, *, kind: str, proverka: bool) -> str:
    """JET_Металл_2026-12-17_run42.xlsx; the report adds «_otchet»; unconfirmed files start with PROVERKA_."""
    middle = "_otchet" if kind == "report" else ""
    prefix = "PROVERKA_" if proverka and kind == "kda" else ""
    return f"{prefix}{_safe(profile.brand_name)}_{_safe(profile.output_label())}{middle}_{day:%Y-%m-%d}_run{run_id}.xlsx"


def import_rows(rows: list[MatchedRow]) -> tuple[list[tuple], list[tuple]]:
    products, offers = [], []
    for row in rows:
        if not row.in_import_file:
            continue
        target = row.target
        if target.kind == "product":
            products.append((target.id, row.row.article, _num(row.price_rub), "RUB"))
        else:
            offers.append((target.parent_id, target.xml_id, target.name, row.row.article, _num(row.price_rub), "RUB"))
    return products, offers


def import_digest(rows: list[MatchedRow]) -> str:
    products, offers = import_rows(rows)
    raw = repr((sorted(products, key=repr), sorted(offers, key=repr))).encode()
    return hashlib.sha256(raw).hexdigest()


def build_import(rows: list[MatchedRow], profile: GenericProfile, *, confirmed: bool) -> bytes:
    book = Workbook()
    book.remove(book.active)
    products, offers = import_rows(rows)
    group = profile.price_group
    suffix = "BASE" if group == 1 else f"тип {group}"
    # KDA selects sheets by position: «Товары» is always sheet 1 and «ТП» sheet 2.
    _sheet(book, "Товары", (*IMPORT_PRODUCT_HEADER[:2], f"Цена {suffix}", f"Валюта {suffix}"), products, text_columns=("B",), widths=[12, 26, 14, 12])
    _sheet(book, "ТП", (*IMPORT_OFFER_HEADER[:4], f"Цена {suffix}", f"Валюта {suffix}"), offers, text_columns=("B", "D"),
           widths=[12, 20, 50, 20, 14, 12])
    if not confirmed:
        notice = book.create_sheet("Внимание")
        notice.append(["На проверку: постоянный профиль KDA для этого прайса не подтверждён. Сверьте колонки перед импортом."])
        notice.append(["Лист «Товары»: A — ID товара, C — цена, D — валюта. Лист «ТП»: A — ID родителя, B — внешний код ТП, E — цена, F — валюта."])
        notice.column_dimensions["A"].width = 120
    return _save(book)


def _place(row: MatchedRow) -> str:
    return f"{row.row.sheet}:{row.row.row}"


def build_report(*, profile: GenericProfile, extracted: Extracted, result: MatchResult, dropped, rate: "FxRate | list | None", run_id: int,
                 run_status: str, created_at: datetime, source_label: str, snapshot_label: str, recipe_label: str,
                 blockers: list[tuple[str, str]], warnings: list[tuple[str, str]], confirmed: bool,
                 sibling_note: str = "") -> bytes:
    book = Workbook()
    book.remove(book.active)
    counters = result.counters
    rates = rate if isinstance(rate, list) else ([rate] if rate else [])
    lines = [
        ("Запуск", str(run_id)), ("Статус", run_status), ("Профиль", f"{profile.title} · версия {profile.digest()[:12]}"),
        ("Файл для импорта", "подтверждён" if confirmed else "На проверку: профили KDA не подтверждены (префикс PROVERKA_)"),
        ("Источник", source_label), ("Правила обработки", recipe_label), ("Снимок сайта", snapshot_label),
        ("Создан (МСК)", created_at.strftime("%d.%m.%Y %H:%M")),
        ("Курс ЦБ", "; ".join(f"{r.currency} {r.value} за {r.nominal}, установлен {r.rate_date:%d.%m.%Y}" for r in rates) or "—"),
        ("Прочитано строк с кодом", len(result.rows) + len(dropped)),
    ]
    for status in (UPDATE, "NO_CHANGE", REVIEW, NOT_FOUND, "NO_PRICE", NOT_IN_PRICE):
        lines.append((STATUS_LABELS[status], counters.get(status, 0)))
    lines.append(("В файле для импорта: товары / ТП", f"{counters.get('import_products', 0)} / {counters.get('import_offers', 0)}"))
    # Separate counters (ТЗ V2 §5.4): they overlap the statuses, a row can carry several.
    for code, label in FLAG_LABELS.items():
        if counters.get("flag_" + code) or code in ("LINK_REQUIRED",) and profile.link_mode:
            lines.append((label, counters.get("flag_" + code, 0)))
    if profile.link_mode:
        lines.append(("Нужна связь: точная подсказка по модели", counters.get("hint_single", 0)))
        lines.append(("Нужна связь: приблизительная подсказка (модель и мощность)", counters.get("hint_close", 0)))
    for block in extracted.blocks:
        place = ", ".join(f"{k}={v}" for k, v in block.columns.items())
        lines.append((f"Шапка в строке {block.header_row}", f"{place}" + (f" (по позиции: {', '.join(block.by_position)})" if block.by_position else "")))
    if sibling_note:
        lines.append(("«Нет в прайсе»", sibling_note))
    for code, detail in blockers:
        lines.append(("БЛОКИРОВКА", f"{code}: {detail}"))
    for code, detail in warnings:
        lines.append(("Предупреждение", f"{code}: {detail}"))
    _sheet(book, "Сводка", ("Показатель", "Значение"), lines, widths=[40, 110])

    columns = [c for c in profile.report_columns() if not c["hidden"]]
    export = set(profile.export.get("fields", ["price"]))
    show_id, show_currency = "id" in export, "currency" in export
    header = ["Лист:строка", *[c["label"] for c in columns], "Статус", "Причина", "Предупреждения"]
    if show_id:
        header += ["Тип на сайте", "ID на сайте", "ID родителя"]
    header += ["Цена в прайсе", "Цена к записи, ₽"]
    if show_currency:
        header += ["Валюта прайса"]
    header += ["Цена на сайте, ₽", "Изменение, %", "Другие строки с этим кодом", "Контрольное поле на сайте"]
    if profile.link_mode:
        header += ["Подсказка по модели (ID на сайте)"]

    def values(row: MatchedRow) -> list:
        out = [_place(row)]
        for column in columns:
            key = column["key"]
            if key == "article":
                out.append(row.row.article)
            else:
                value = row.row.values.get(key)
                if isinstance(value, Decimal):
                    out.append(_num(value))  # a number field (stock): a number cell, so it can be filtered and summed
                else:
                    out.append(row.row.source.get(key, "") if key == PRICE_FIELD or not isinstance(value, str) else value)
        target = row.target
        out += [STATUS_LABELS.get(row.status, row.status), _labels(row.reasons, REASON_LABELS), _labels(row.warnings, WARNING_LABELS)]
        if show_id:
            out += [{"product": "товар", "offer": "ТП"}.get(target.kind, "") if target else "",
                    target.id if target else (", ".join(str(c.id) for c in row.candidates) if row.candidates else None),
                    target.parent_id if target else None]
        out += [_num(row.price_source), _num(row.price_rub)]
        if show_currency:
            out += [row.currency or profile.currency]
        out += [_num(row.site_price), _pct(row.change_ratio), "; ".join(p for p in row.duplicate_rows if p != _place(row)), row.control_value]
        if profile.link_mode:
            out += [", ".join(str(c.id) for c in row.candidates) if "LINK_REQUIRED" in row.reasons else ""]
        return out

    widths = [12] + [18] * len(columns) + [22, 40, 36] + ([10, 14, 12] if show_id else []) + [14, 14] + ([10] if show_currency else []) + [14, 10, 22, 20] + ([24] if profile.link_mode else [])
    text_cols = ("B",)
    _sheet(book, "Результат", header, [values(r) for r in result.rows], text_columns=text_cols, widths=widths)
    _sheet(book, "На проверку", header, [values(r) for r in result.rows if r.status == REVIEW], text_columns=text_cols, widths=widths)
    _sheet(book, "Не найдено", header, [values(r) for r in result.rows if r.status == NOT_FOUND], text_columns=text_cols, widths=widths)
    _sheet(book, "Нет в прайсе", ("Тип", "ID на сайте", "Название", "Активность"),
           [({"product": "товар", "offer": "ТП"}[i.kind], i.id, i.name, "да" if i.active else "нет") for i in result.not_in_price],
           widths=[10, 12, 70, 10])
    skipped = [(s.sheet, s.row, SKIP_LABELS.get(s.code, s.code), s.text) for s in extracted.skipped if s.code != "HEADER_ROW"]
    skipped += [(r.sheet, r.row, SKIP_LABELS.get(code, code), r.article) for r, code in dropped]
    _sheet(book, "Исключено", ("Лист", "Строка", "Причина", "Текст"), skipped, widths=[18, 8, 30, 70])
    return _save(book)
