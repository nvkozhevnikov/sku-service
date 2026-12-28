"""Output workbooks (ТЗ V5 §11): summary for people and the KDA price file."""
from __future__ import annotations

import hashlib
import io
from datetime import datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from .fx import FxRate
from .merge import (CONFLICT, NEW_CANDIDATE, NO_CHANGE, NO_PRICE, NOT_IN_PRICE, PARENT_WITH_OFFERS, PRICE_ONLY,
                    STATUS_LABELS, UPDATE, MergedRow, MergeResult, disappeared)
from .parse import ParseResult
from .profile import PriceProfile

WARNING_LABELS = {
    "DUPLICATE_ARTICLE": "артикул встречается в прайсе несколько раз",
    "DUPLICATE_PRICE_MAX_TAKEN": "у дублей разные цены, взята бо́льшая",
    "DUPLICATE_STOCK_CONFLICT": "у дублей разные остатки, остаток не взят",
    "DUPLICATE_DIFFERENT_MODELS": "под одним артикулом разные модели",
    "DUPLICATE_MODEL_BY_CARD": "под одним артикулом разные модели: взята строка с моделью карточки сайта",
    "SEVERAL_ARTICLES": "у станка несколько артикулов",
    "SUPPLIER_LINK_POINTS_ELSEWHERE": "связь в SKU ведёт на другой товар: взята карточка с этим артикулом",
    "ZERO_PRICE": "цена 0 в прайсе",
    "HIDDEN_ROW": "строка скрыта в прайсе",
    "HIDDEN_PRICE_IGNORED": "в скрытой строке другая цена: взята видимая строка",
    "SUPPLIER_CARD_MULTIPLE_CODES": "у карточки поставщика несколько кодов",
    "SUPPLIER_ARTICLE_AMBIGUOUS": "артикул у нескольких карточек поставщика",
    "SUPPLIER_SITE_PRICE_MISMATCH": "РРЦ расходится с ценой на сайте поставщика",
    "PARENT_PRICE_UNCHANGED": "цель — ТП; цена родителя не меняется",
    "TARGET_INACTIVE": "товар на сайте неактивен",
    "PRICE_JUMP": "скачок цены",
}
REASON_LABELS = {
    "NO_PRICE": "в прайсе нет цены", "ZERO_PRICE": "в прайсе цена 0",
    "AMBIGUOUS_PRICE_FORMAT": "неоднозначный формат цены", "INVALID_PRICE": "неверная цена",
    "SITE_PRICE_EMPTY": "на сайте нет цены", "TARGET_PARENT_HAS_OFFERS": "у товара есть ТП, но нет ТП с этим артикулом",
    "DUPLICATE_DIFFERENT_MODELS": "под одним артикулом в прайсе разные модели, по названию карточки сайта станок не определён: цена не берётся",
    "SITE_ARTICLE_NOT_UNIQUE": "артикул у нескольких товаров сайта",
    "SITE_CARD_TWO_MACHINES": "у карточки сайта артикулы двух разных станков прайса",
    "SUPPLIER_LINK_POINTS_ELSEWHERE": "связь в SKU указывает на другой товар сайта",
}
ERROR_LABELS = {
    "ARTICLE_MISSING": "нет артикула", "ARTICLE_COMPOSITE": "в ячейке несколько значений, и не все они артикулы",
    "ARTICLE_NO_PREFIX": "артикул без буквенного префикса", "ARTICLE_FORMAT": "артикул не по формату",
    "AMBIGUOUS_PRICE_FORMAT": "неоднозначный формат цены", "INVALID_PRICE": "неверная цена",
    "QTY_INVALID": "остаток не число", "QTY_NEGATIVE": "отрицательный остаток", "QTY_FRACTIONAL": "дробный остаток",
}

ROW_COLUMNS = (
    "Тип цели", "ID сайта", "ID родителя", "Внешний код ТП", "Наименование на сайте", "Артикул",
    "Листы и строки прайса", "Скрыта в прайсе", "РРЦ в прайсе", "Курс ЦБ", "Цена к записи, ₽", "Цена на сайте, ₽",
    "Изменение, %", "Цена на сайте поставщика, ₽", "Расхождение с поставщиком, %", "Резерв", "Кимры",
    "Общее количество", "Наличие на сайте", "Количество на сайте", "Активность", "URL на сайте",
    "Статус", "Причина", "Предупреждения", "Нет в прайсе, запусков подряд",
)


def _num(value: Decimal | None):
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


def _pct(value: Decimal | None):
    return None if value is None else float((value * 100).quantize(Decimal("0.01")))


def _labels(codes, table) -> str:
    return "; ".join(dict.fromkeys(table.get(code, code) for code in codes))


def _row_values(row: MergedRow, rate: FxRate | None) -> list:
    target, record = row.target, row.record
    places = "; ".join(f"{r.sheet}:{r.row}" for r in record.rows) if record else ""
    return [
        {"product": "товар", "offer": "ТП"}.get(target.kind, "") if target else "",
        target.id if target else None,
        target.parent_id if target else None,
        target.xml_id if target and target.kind == "offer" else "",
        target.name if target else (row.supplier.name if row.supplier else (record.name if record else "")),
        row.article,
        places,
        ("все" if record.hidden_only else "часть") if record and any(r.hidden for r in record.rows) else "",
        _num(record.price) if record and record.price is not None else (record.price_rows[0].price.raw if record else None),
        _num(rate.per_unit) if rate and row.price_exact is not None else None,
        _num(row.price_rub),
        _num(target.price) if target else None,
        _pct(row.change_ratio),
        _num(row.supplier.price_rub) if row.supplier else None,
        _pct(row.supplier_ratio),
        record.reserve if record else None,
        record.kimry if record else None,
        record.total if record else None,
        target.availability if target else "",
        _num(target.quantity) if target else None,
        ("да" if target.active else "нет") if target else "",
        target.url if target else (row.supplier.url if row.supplier else ""),
        STATUS_LABELS.get(row.status, row.status),
        _labels(row.reasons, REASON_LABELS),
        _labels(row.warnings, WARNING_LABELS),
        row.missing_runs or None,
    ]


def _sheet(book: Workbook, title: str, header, rows, *, text_columns=(), widths=None):
    sheet = book.create_sheet(title)
    sheet.append(list(header))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    sheet.freeze_panes = "A2"
    for values in rows:
        sheet.append(list(values))
    for column in text_columns:
        for cell in sheet[column][1:]:
            if cell.value is not None:
                cell.value = str(cell.value)
            cell.number_format = "@"
    for index, width in enumerate(widths or [], start=1):
        sheet.column_dimensions[sheet.cell(1, index).column_letter].width = width
    return sheet


def _save(book: Workbook) -> bytes:
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def build_summary(*, profile: PriceProfile, parsed: ParseResult, merged: MergeResult, rate: FxRate | None,
                  run_id: int | str, run_status: str, created_at: datetime, source_label: str,
                  blockers: list[tuple[str, str]], warnings: list[tuple[str, str]]) -> bytes:
    book = Workbook()
    book.remove(book.active)
    lines = [
        ("Запуск", str(run_id)), ("Статус", run_status), ("Профиль", f"{profile.title} · версия {profile.digest()[:12]}"),
        ("Источник", source_label), ("Создан (МСК)", created_at.strftime("%d.%m.%Y %H:%M")),
        ("Курс ЦБ", f"{rate.currency} {rate.value} за {rate.nominal}, установлен {rate.rate_date:%d.%m.%Y}" if rate else "—"),
        ("Округление", f"шаг {profile.rounding_step} ₽"),
        ("Порог изменения цены для файла KDA", f"{Decimal(profile.min_change_ratio) * 100}%"),
    ]
    for sheet_name, counter in parsed.sheets.items():
        lines.append((f"Лист «{sheet_name}»",
                      f"товарных строк {counter['products']} (скрытых {counter['hidden_products']}), "
                      f"групп {counter['group_rows']}, ошибок {counter['errors']}, заголовки в строке {counter['header_row']}"))
    lines.append(("Пропущенные листы", ", ".join(parsed.skipped_sheets) or "—"))
    for status in (UPDATE, NO_CHANGE, NO_PRICE, NEW_CANDIDATE, PRICE_ONLY, PARENT_WITH_OFFERS, CONFLICT, NOT_IN_PRICE):
        lines.append((STATUS_LABELS[status], merged.counters.get(status, 0)))
    lines.append(("В файле KDA: товары / ТП", f"{merged.counters.get('kda_products', 0)} / {merged.counters.get('kda_offers', 0)}"))
    for code, detail in blockers:
        lines.append(("БЛОКИРОВКА", f"{code}: {detail}"))
    for code, detail in warnings:
        lines.append(("Предупреждение", f"{code}: {detail}"))
    _sheet(book, "Сводка", ("Показатель", "Значение"), lines, widths=[42, 110])

    def rows_of(*statuses):
        return [_row_values(r, rate) for r in merged.rows if r.status in statuses]

    widths = [9, 10, 10, 14, 40, 14, 24, 10, 12, 9, 14, 14, 10, 14, 10, 8, 8, 9, 14, 10, 9, 40, 22, 32, 40, 10]
    text_cols = ("D", "F")
    _sheet(book, "Обновление", ROW_COLUMNS, rows_of(UPDATE), text_columns=text_cols, widths=widths)
    _sheet(book, "Без изменений", ROW_COLUMNS, rows_of(NO_CHANGE), text_columns=text_cols, widths=widths)
    _sheet(book, "По запросу при цене на сайте", ROW_COLUMNS,
           [_row_values(r, rate) for r in merged.rows if "on_request_with_site_price" in r.lists],
           text_columns=text_cols, widths=widths)
    _sheet(book, "Нет цены", ROW_COLUMNS,
           [_row_values(r, rate) for r in merged.rows if r.status == NO_PRICE and "on_request_with_site_price" not in r.lists],
           text_columns=text_cols, widths=widths)
    _sheet(book, "Новые", ROW_COLUMNS, rows_of(NEW_CANDIDATE), text_columns=text_cols, widths=widths)
    _sheet(book, "Проверить", ROW_COLUMNS, rows_of(PRICE_ONLY, PARENT_WITH_OFFERS), text_columns=text_cols, widths=widths)
    _sheet(book, "Конфликты", ROW_COLUMNS, rows_of(CONFLICT), text_columns=text_cols, widths=widths)
    _sheet(book, "Скачки цены", ROW_COLUMNS,
           [_row_values(r, rate) for r in merged.rows if "price_jumps" in r.lists], text_columns=text_cols, widths=widths)
    gone = {id(r) for r in disappeared(merged, profile.missing_runs_threshold)}
    _sheet(book, "Пропал из прайса", ROW_COLUMNS,
           [_row_values(r, rate) for r in merged.rows if id(r) in gone], text_columns=text_cols, widths=widths)
    _sheet(book, "Нет в прайсе", ROW_COLUMNS, rows_of(NOT_IN_PRICE), text_columns=text_cols, widths=widths)
    _sheet(book, "Ошибки прайса", ("Лист", "Строка", "Скрыта", "Артикул (как в прайсе)", "Ошибка", "Значение"),
           [(e.sheet, e.row, "да" if e.hidden else "", e.raw_article, ERROR_LABELS.get(e.code, e.code), e.detail)
            for e in parsed.errors], text_columns=("D",), widths=[18, 8, 8, 28, 44, 20])
    _sheet(book, "Прайс", ("Лист", "Строка", "Скрыта", "Артикул", "Номенклатура", "РРЦ (исходно)", "Состояние цены",
                           "Резерв", "Кимры", "Общее количество"),
           [(r.sheet, r.row, "да" if r.hidden else "", r.article, r.name,
             _num(r.price.value) if r.price.value is not None else r.price.raw, r.price.state,
             r.reserve.value if r.reserve.value is not None else r.reserve.raw,
             r.kimry.value if r.kimry.value is not None else r.kimry.raw,
             (r.reserve.value + r.kimry.value) if r.reserve.value is not None and r.kimry.value is not None else None)
            for r in parsed.rows], text_columns=("D",), widths=[18, 8, 8, 14, 50, 14, 16, 8, 8, 10])
    _sheet(book, "Курс", ("Валюта", "Номинал", "Курс", "Дата установки (Date)", "Запрошен на дату", "Время запроса (UTC)", "SHA-256 ответа", "Адрес"),
           [(rate.currency, rate.nominal, float(rate.value), rate.rate_date.strftime("%d.%m.%Y"),
             rate.requested_for.strftime("%d.%m.%Y"), rate.fetched_at.strftime("%d.%m.%Y %H:%M:%S"),
             rate.response_sha256, rate.source_url)] if rate else [], widths=[8, 8, 10, 14, 14, 20, 66, 70])
    return _save(book)


KDA_PRODUCT_HEADER = ("ID элемента", "Артикул КАМИ [KAMI_ARTICLE]", "Цена BASE", "Валюта BASE")
KDA_OFFER_HEADER = ("ID родителя", "Внешний код ТП", "Название ТП", "Артикул КАМИ ТП", "Цена BASE", "Валюта BASE")


def kda_rows(merged: MergeResult) -> tuple[list[tuple], list[tuple]]:
    products, offers = [], []
    for row in merged.rows:
        if not row.in_kda_file or row.price_rub is None or row.price_rub <= 0:
            continue
        target = row.target
        if target.kind == "product":
            products.append((target.id, row.article, _num(row.price_rub), "RUB"))
        else:
            offers.append((target.parent_id, target.xml_id, target.name, row.article, _num(row.price_rub), "RUB"))
    return products, offers


def kda_content_digest(merged: MergeResult) -> str:
    products, offers = kda_rows(merged)
    raw = repr((sorted(products, key=repr), sorted(offers, key=repr))).encode()
    return hashlib.sha256(raw).hexdigest()


def build_kda(merged: MergeResult, *, profiles_confirmed: bool) -> bytes:
    book = Workbook()
    book.remove(book.active)
    products, offers = kda_rows(merged)
    # KDA selects sheets by position: «Товары» is always sheet 1 and «ТП» sheet 2.
    _sheet(book, "Товары", KDA_PRODUCT_HEADER, products, text_columns=("B",), widths=[12, 26, 14, 12])
    _sheet(book, "ТП", KDA_OFFER_HEADER, offers, text_columns=("B", "D"), widths=[12, 20, 50, 20, 14, 12])
    if not profiles_confirmed:
        notice = book.create_sheet("Внимание")
        notice.append(["Постоянный профиль KDA не создан. Сверьте колонки с профилем перед импортом."])
        notice.append(["Лист «Товары»: A — ID товара, C — цена BASE, D — валюта. Лист «ТП»: A — ID родителя, "
                       "B — внешний код ТП, E — цена BASE, F — валюта."])
        notice.column_dimensions["A"].width = 120
    return _save(book)
