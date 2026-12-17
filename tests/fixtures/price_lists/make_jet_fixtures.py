"""Builds the small synthetic JET-like .xls fixtures (same structure as the real price lists, invented data).

Run by hand: ``pip install xlwt && python tests/fixtures/price_lists/make_jet_fixtures.py``.  xlwt is NOT a project
dependency; the generated binaries are committed.  The real files are never copied into the repository.
"""
from pathlib import Path

import xlwt

OUT = Path(__file__).parent


def put(sheet, row, col, value):
    sheet.write(row - 1, col, value)  # 1-based row, 0-based column


def wood():
    book = xlwt.Workbook(encoding="cp1251")
    sheet = book.add_sheet("Деревообработка по образцу")
    put(sheet, 8, 5, "все цены с НДС с 01.11.2026 г.")
    for col, text in enumerate(["Артикул", "Наименование ", "Размеры", "Максим. потребл. мощность, Вт", "Напряжение, Вольт", "руб"]):
        put(sheet, 9, col, text)
    put(sheet, 11, 0, "Форматно-раскроечные станки")                      # section row
    rows = [
        (12, "JR043", "JTSS-1600H Форматно-раскроечный станок", 250000.0),
        (13, "JR099", "JTSS-1600H Форматно-раскроечный станок", 260000.0),
        (15, "10000910SM", "JTS-315SP Строительная циркулярная пила", 72500.0),
        (16, "10000910ST", "JTS-315SP Строительная циркулярная пила", 72500.0),
        (18, 10000811.0, "Числовой артикул (ведущие нули потеряны в самом файле)", 41000.0),   # numeric cell
        (19, "50000846T", "Станок с тремя карточками на сайте", 99000.0),
        (20, "SL150.2260.100G", "Пильная лента (на сайте только у другого бренда)", 5200.0),
        (21, "ZZ-NOT-ON-SITE", "Нового кода нет на сайте", 1000.0),
    ]
    put(sheet, 14, 0, "Циркулярные пилы по дереву")
    put(sheet, 17, 0, "Высококачественные патроны компании JET")        # repeated section titles are not duplicates
    for row, art, name, price in rows:
        put(sheet, row, 0, art); put(sheet, row, 1, name); put(sheet, row, 5, price)
    put(sheet, 22, 1, "общие принадлежности:")                           # sub-heading in the name column, no key
    put(sheet, 23, 0, "Высококачественные патроны компании JET")
    book.save(str(OUT / "jet_derevo_small.xls"))


def metal():
    book = xlwt.Workbook(encoding="cp1251")
    sheet = book.add_sheet("Лист1")
    put(sheet, 11, 12, "прайс с НДС с 01.09.2026")
    full = ["Артикул", "Модель станка", "Ø обточки", "", "РМЦ", "", "мотор, Вт", "", "вольт", "", "масса,кг", "", "руб"]
    for col, text in enumerate(["Артикул", "Модель станка,  дополнительное оборудование", "Зона обработки", "поворот", "",
                                "размер полотна", "", "скорости", "", "Мотор вт", "Вольт", "Масса             кг", "руб"]):
        put(sheet, 12, col, text)
    put(sheet, 13, 0, "пилы американского типа с гидроразгрузкой, ручные тиски")
    for row, art, name, volt, price in [(14, "JRM80712M", "HVBS-712L, 230В", 230, 170000.0), (15, "JRM80712T", "HVBS-712L, 400В", 400, 170000.0)]:
        put(sheet, row, 0, art); put(sheet, row, 1, name); put(sheet, row, 10, volt); put(sheet, row, 12, price)
    # block 2: the header has NO «руб»; prices stand in column M anyway
    for col, text in enumerate(full[:11]):
        if text:
            put(sheet, 38, col, text)
    put(sheet, 39, 0, "Настольные токарно-винторезные станки")
    for row, art, name, price in [(40, "JRM2001M", "BD-1S", 52000.0), (41, "50000080M ", "BD-3", 63000.0)]:
        put(sheet, row, 0, art); put(sheet, row, 1, name); put(sheet, row, 12, price)
    for row in (52, 60, 101, 132):
        for col, text in enumerate(full):
            if text:
                put(sheet, row, col, text)
    put(sheet, 53, 0, "Средние токарно-винторезные станки")
    put(sheet, 54, 0, "50000700T"); put(sheet, 54, 1, "GHB-1330A DRO"); put(sheet, 54, 12, 885000.0)
    put(sheet, 59, 0, 321442.0); put(sheet, 59, 1, "Приспособление для обточки конусов"); put(sheet, 59, 12, 50000.0)  # numeric article
    put(sheet, 61, 0, "Тяжелые токарно-винторезные станки")
    put(sheet, 62, 0, "50000730T"); put(sheet, 62, 1, "GH-1640 ZX DRO"); put(sheet, 62, 12, 2135000.0)
    put(sheet, 102, 0, "JRM1001M"); put(sheet, 102, 1, "Сверлильный станок"); put(sheet, 102, 12, 31000.0)
    put(sheet, 133, 0, "JRM2001M"); put(sheet, 133, 1, "JMD-1S"); put(sheet, 133, 12, 53000.0)   # same code, another machine
    put(sheet, 146, 2, "макс.сверления"); put(sheet, 146, 12, "руб")     # unit labels without a key: not a product
    book.save(str(OUT / "jet_metall_small.xls"))


if __name__ == "__main__":
    wood()
    metal()
