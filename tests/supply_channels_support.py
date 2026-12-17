"""Builders of test files for the supply-channel layer (no network, no database)."""
from __future__ import annotations

from pathlib import Path

import openpyxl

HEADERS = ["Артикул", "Бренд", "Наименование", "Цена", "Валюта", "Остаток", "Штрихкод"]
ROWS = [
    ["A-100", "Acme", "Станок токарный", 100000, "RUB", 5, "4006381333931"],
    ["A-200", "Acme", "Станок фрезерный", "250 000", "руб", ">10", ""],
    ["B-300", "Beta", "Тиски", "по запросу", "RUB", 0, ""],
]

PROFILE = {
    "format": "xlsx",
    "columns": {"article": "Артикул", "brand": "Бренд", "name": "Наименование", "price": "Цена",
                "currency": "Валюта", "stock": "Остаток", "barcode": "Штрихкод"},
}
CSV_PROFILE = {**PROFILE, "format": "csv"}


def write_xlsx(path: Path, rows=ROWS, headers=HEADERS, *, title_rows=0, sheet="Прайс") -> Path:
    book = openpyxl.Workbook()
    sheet_obj = book.active
    sheet_obj.title = sheet
    for index in range(title_rows):
        sheet_obj.append([f"Прайс-лист, строка {index + 1}"])
    sheet_obj.append(headers)
    for row in rows:
        sheet_obj.append(row)
    book.save(path)
    return path


def write_csv(path: Path, rows=ROWS, headers=HEADERS, *, encoding="utf-8", delimiter=";", blank_lines=False) -> Path:
    lines = [delimiter.join(headers)]
    for row in rows:
        lines.append(delimiter.join("" if v is None else str(v) for v in row))
        if blank_lines:
            lines.append("")
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode(encoding))
    return path


YML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE yml_catalog SYSTEM "shops.dtd">
<yml_catalog date="2026-12-17 10:00"><shop><offers>
<offer id="p1" available="true"><vendorCode>A-100</vendorCode><vendor>Acme</vendor><name>Станок</name><price>100000</price><currencyId>RUB</currencyId><barcode>4006381333931</barcode><picture>https://x.example/1.jpg</picture><param name="Мощность">2 кВт</param></offer>
<offer id="p2" available="false"><vendorCode>A-200</vendorCode><vendor>Acme</vendor><name>Фреза</name><price>250000</price><currencyId>RUB</currencyId></offer>
</offers></shop></yml_catalog>
"""
YML_PROFILE = {
    "format": "yml",
    "columns": {"article": "vendorCode", "brand": "vendor", "name": "name", "price": "price", "currency": "currencyId",
                "supplier_id": "@id", "barcode": "barcode"},
}
