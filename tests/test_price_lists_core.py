"""Price-list module core: CBR rate, safe XLSX, KAMI parsing, merge, outputs (ТЗ V5)."""
from __future__ import annotations

import io
import zipfile
from dataclasses import replace
from datetime import date
from decimal import Decimal

import openpyxl
import pytest

from universal_supplier.price_lists import fx
from universal_supplier.price_lists.merge import (CONFLICT, NEW_CANDIDATE, NO_CHANGE, NO_PRICE, NOT_IN_PRICE,
                                                  PARENT_WITH_OFFERS, PRICE_ONLY, UPDATE, SiteItem, SupplierItem,
                                                  disappeared, merge)
from universal_supplier.price_lists.output import KDA_OFFER_HEADER, KDA_PRODUCT_HEADER, build_kda, build_summary, kda_rows
from universal_supplier.price_lists.parse import (AMBIGUOUS, INVALID, NO_PRICE as P_NO_PRICE, VALID, ZERO_PRICE,
                                                  BatchBlocked, article_key, names_model, parse_price, parse_qty, parse_sheets, split_articles)
from universal_supplier.price_lists.profile import KAMI_PROFILE, PriceProfile, normalize_sheet_name
from universal_supplier.price_lists.workbook import WorkbookError, check_xlsx_bytes, read_sheets

RUN = date(2026, 12, 14)


def cbr_xml(date_text="12.12.2026", rows=(("CNY", "1", "12,3578"), ("JPY", "100", "51,0000"))) -> bytes:
    valutes = "".join(f'<Valute ID="x"><NumCode>1</NumCode><CharCode>{c}</CharCode><Nominal>{n}</Nominal>'
                      f'<Name>Валюта</Name><Value>{v}</Value><VunitRate>1</VunitRate></Valute>' for c, n, v in rows)
    return (f'<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="{date_text}" name="Foreign Currency Market">'
            f'{valutes}</ValCurs>').encode("cp1251")


def rate(value="12.3578", nominal=1):
    return fx.parse_cbr_daily(cbr_xml(rows=(("CNY", str(nominal), value.replace(".", ",")),)), "CNY", RUB_RUN)


RUB_RUN = RUN

# ---------------------------------------------------------------- fx


def test_monday_rate_set_on_saturday_is_accepted():
    r = fx.parse_cbr_daily(cbr_xml(), "CNY", RUN)
    assert r.value == Decimal("12.3578") and r.nominal == 1 and r.rate_date == date(2026, 12, 12)
    assert r.requested_for == RUN and len(r.response_sha256) == 64


def test_rate_date_after_run_date_is_refused():
    with pytest.raises(fx.FxError) as error:
        fx.parse_cbr_daily(cbr_xml("15.12.2026"), "CNY", RUN)
    assert error.value.code == "CBR_DATE_AFTER_RUN"


def test_nominal_is_respected_and_missing_currency_blocks():
    r = fx.parse_cbr_daily(cbr_xml(), "JPY", RUN)
    assert fx.convert(Decimal("1000"), r) == Decimal("510.000000")
    with pytest.raises(fx.FxError) as error:
        fx.parse_cbr_daily(cbr_xml(), "USD", RUN)
    assert error.value.code == "CBR_CURRENCY_MISSING"


def test_xml_entities_are_not_resolved():
    body = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><ValCurs Date="12.12.2026">&e;</ValCurs>'
    with pytest.raises(fx.FxError):
        fx.parse_cbr_daily(body, "CNY", RUN)


def test_provider_requests_once_per_run_and_wraps_network_errors():
    calls = []

    def transport(url):
        calls.append(url)
        return cbr_xml()
    provider = fx.CbrRateProvider(transport, RUN)
    assert provider.rate("CNY").value == provider.rate("cny").value
    provider.rate("JPY")
    assert provider.requests == 1 and calls == ["https://www.cbr.ru/scripts/XML_daily.asp?date_req=14/12/2026"]

    def broken(url):
        raise OSError("down")
    with pytest.raises(fx.FxError) as error:
        fx.CbrRateProvider(broken, RUN).rate("CNY")
    assert error.value.code == "CBR_UNAVAILABLE"


@pytest.mark.parametrize("amount,step,expected", [
    ("1680660.80", "1", "1680661"), ("100.5", "1", "101"), ("100.49", "1", "100"),
    ("100.005", "0.01", "100.01"), ("1234", "10", "1230"), ("1235", "10", "1240"),
])
def test_rounding_half_up(amount, step, expected):
    assert fx.round_price(Decimal(amount), Decimal(step)) == Decimal(expected)


# ---------------------------------------------------------------- workbook safety


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_zip_bomb_macros_and_non_xlsx_are_refused():
    with pytest.raises(WorkbookError, match="NOT_XLSX"):
        check_xlsx_bytes(b"not a zip at all")
    with pytest.raises(WorkbookError, match="ZIP_TOO_LARGE_UNCOMPRESSED"):
        check_xlsx_bytes(zip_bytes({"[Content_Types].xml": b"x", "xl/workbook.xml": b"x", "big": b"0" * (201 * 1024 * 1024)}))
    with pytest.raises(WorkbookError, match="MACROS_NOT_ALLOWED"):
        check_xlsx_bytes(zip_bytes({"[Content_Types].xml": b"x", "xl/workbook.xml": b"x", "xl/vbaProject.bin": b"x"}))
    with pytest.raises(WorkbookError, match="FILE_TOO_LARGE"):
        check_xlsx_bytes(b"PK\x03\x04" + b"0" * (20 * 1024 * 1024))


# ---------------------------------------------------------------- KAMI-like workbook

HEADER = [None, "Артикул", "Номенклатура", "РРЦ\nСАЙТ\n CNY", "РЕЗЕРВ", "Кимры", "Заказано", "ДАТА",
          "Распродажа \n\nДЕКАБРЯ\nДилерская цена!!!"]


def kami_book(sheets=None, order=("БРОНИРОВАНИЕ", "Листообработка", "ТФГ", "Отрезные станки", "ГАБАРИТЫ")) -> bytes:
    sheets = sheets or default_sheets()
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name in order:
        sheet = book.create_sheet(name)
        rows, hidden = sheets.get(name, ([["служебный лист"]], ()))
        for values in rows:
            sheet.append(values)
        for number in hidden:
            sheet.row_dimensions[number].hidden = True
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def default_sheets():
    sheet1 = [HEADER,
              [None, "Лазерные станки открытые", None, None, None, None],
              [None, "МК 437505", "Станок A", 132000, None, 1, 5, "01.12", 90000],
              [None, "ЛО 512689", "Станок B", 427545, 1, 0],
              [None, "ЛО 512689", "Станок B", "468 000", None, None],
              [None, "ЛО 496181 / 504262", "Составной", 1000, None, None],
              [None, 508336.0, "Без префикса", 2000, None, None],
              [None, "ЛО 100001", "Скрытый", 50000, None, 2],
              [None, "МК 497825", "Дубль по запросу", 74000, None, None],
              [None, "ЛО 100002", "Неоднозначная", "95.800", None, None],
              ]
    sheet2 = [HEADER, [None, "ОБРАБАТЫВАЮЩИЕ ЦЕНТРЫ", None, None], [None, "МТ 200001", "Центр", "по запросу", None, None],
              [None, "МТ 200002", "Центр 2", "Уточняйте", 3, None], [None, "МТ 200003", "Центр 3", 0, None, None]]
    sheet3 = [HEADER, [None, "МК 437505", "Станок A", 130000, None, 1], [None, "МК 497825", "Дубль", "по запросу", None, None],
              [None, "МС 300001", "Ленточная", 10000, None, "1 СПб"]]
    return {"Листообработка": (sheet1, (8,)), "ТФГ": (sheet2, ()), "Отрезные станки": (sheet3, ())}


def parse(body=None, profile=KAMI_PROFILE):
    wanted = set(profile.sheets)
    sheets, names = read_sheets(body or kami_book(), wanted, normalize=normalize_sheet_name)
    return parse_sheets(sheets, names, profile)


def test_kami_workbook_is_parsed_by_header_not_by_position():
    result = parse()
    assert result.skipped_sheets == ["БРОНИРОВАНИЕ", "ГАБАРИТЫ"]
    assert result.columns["Листообработка"] == {"article": "B", "name": "C", "price": "D", "reserve": "E", "kimry": "F"}
    counters = result.sheets["Листообработка"]
    assert counters["header_row"] == 1 and counters["group_rows"] == 1 and counters["hidden_products"] == 1
    errors = {(e.sheet, e.row): e.code for e in result.errors}
    assert ("Листообработка", 6) not in errors                                   # «ЛО 496181 / 504262»: two articles of one machine
    assert errors[("Листообработка", 7)] == "ARTICLE_NO_PREFIX"
    assert errors[("Листообработка", 10)] == AMBIGUOUS
    assert errors[("Отрезные станки", 4)] == "QTY_INVALID"


def test_duplicates_take_the_higher_valid_price_and_keep_known_stock():
    records = {r.key: r for r in parse().records}
    a = records["МК437505"]
    assert a.price == Decimal("132000") and a.price_row.sheet == "Листообработка"
    assert "DUPLICATE_PRICE_MAX_TAKEN" in a.warnings and a.kimry == 1  # same stock on both sheets
    b = records["ЛО512689"]
    assert b.price == Decimal("468000") and b.reserve == 1 and b.kimry == 0  # empty does not conflict
    c = records["МК497825"]
    assert c.price == Decimal("74000") and c.price_state == VALID
    assert records["МС300001"].kimry is None
    assert records["ЛО100001"].hidden_only and "HIDDEN_ROW" in records["ЛО100001"].warnings
    assert records["МТ200001"].price_state == P_NO_PRICE and records["МТ200002"].price_state == P_NO_PRICE
    assert records["МТ200003"].price_state == ZERO_PRICE


@pytest.mark.parametrize("first,second,same", [
    # rows of the KAMI price list: one machine described in two ways stays one machine
    ("CUT-500CSAF Ленточнопильный станок (TOPWAY)", "CUT-500CSAF (Аналог METALTEC BS500CZ) Ленточнопильный станок", True),
    ("CUT-330CHA (ChenLong) станок", "CUT-330CHA Станок ленточнопильный полуавтомат", True),
    ("KD700ZL станок (май 2026)", "KD700ZL станок", True),
    ("Станок CUT-430 CHA", "СUT-430CHА ленточный станок", True),                 # Cyrillic С and А, a space, a leading word
    ("Гидравлический пресс", "PBC 135-3200-6VL пресс", True),                    # a row without a model proves nothing
    ("PBC 135-3200-6VL гидравлический пресс", "PBC 170-3200-6VR гидравлический пресс", False),
    ("KD700ZL станок", "KD700ZL PRO станок", False)])
def test_two_machines_under_one_article_stop_the_card(first, second, same):
    sheets = {"Листообработка": ([HEADER, [None, "ЛО 512689", first, 427545, 1, 0], [None, "ЛО 512689", second, 468000, None, None]], ()),
              "ТФГ": ([HEADER], ()), "Отрезные станки": ([HEADER], ())}
    records = parse(kami_book(sheets)).records
    result = merge(records, [SiteItem("product", 148806, "ЛО 512689", price=Decimal("400000"), currency="RUB")], [],
                   None, replace(KAMI_PROFILE, price_currency="RUB"))
    row = result.rows[0]
    assert ("DUPLICATE_DIFFERENT_MODELS" in row.warnings) is not same
    if same:
        assert row.status == UPDATE and row.price_rub == Decimal("468000") and kda_rows(result)[0]
    else:
        assert row.status == CONFLICT and row.reasons == ["DUPLICATE_DIFFERENT_MODELS"] and row.price_rub is None
        assert row.target.id == 148806 and kda_rows(result) == ([], [])


CARD = "Гидравлический листогибочный пресс SMD PBC-135/3200-6VL (DELEM DA-58Tx)"      # card 148806 of the live site
VL, VR = "PBC 135-3200-6VL Листогибочный гидравлический пресс (ЧПУ DELEM DA-58Tx)", "PBC 170-3200-6VR Листогибочный гидравлический пресс (DELEM DA-58Tx)"


def shared_article(card, *rows):
    """One article on several rows ``(name, price, reserve)`` and its site card.  Returns the merge result."""
    sheets = {"Листообработка": ([HEADER, *([None, "ЛО 512689", name, price, reserve, None] for name, price, reserve in rows)], ()),
              "ТФГ": ([HEADER], ()), "Отрезные станки": ([HEADER], ())}
    return merge(parse(kami_book(sheets)).records, [SiteItem("offer", 148806, "ЛО 512689", card, 148766, price=Decimal("400000"), currency="RUB")], [],
                 None, replace(KAMI_PROFILE, price_currency="RUB"))


@pytest.mark.parametrize("rows", [((VL, 427545, 1), (VR, 468000, 5)), ((VR, 468000, 5), (VL, 427545, 1))])
def test_the_name_of_the_card_picks_its_machine_among_two_under_one_article(rows):
    result = shared_article(CARD, *rows)
    row = result.rows[0]
    assert row.status == UPDATE and row.price_rub == Decimal("427545") and row.reasons == []           # not the higher price of the other machine
    assert row.record.reserve == 1 and [r.name for r in row.record.rows] == [VL]                       # nor its stock
    assert "DUPLICATE_MODEL_BY_CARD" in row.warnings and "DUPLICATE_ARTICLE" in row.warnings
    assert not {"DUPLICATE_DIFFERENT_MODELS", "DUPLICATE_PRICE_MAX_TAKEN"} & set(row.warnings)
    assert [line[4] for line in kda_rows(result)[1]] == [427545]


def test_two_rows_of_the_machine_of_the_card_keep_the_higher_price():
    row = shared_article(CARD, (VL, 427545, 1), (VR, 468000, 5), ("PBC 135-3200-6VL пресс", 430000, 1)).rows[0]
    assert row.price_rub == Decimal("430000") and {"DUPLICATE_PRICE_MAX_TAKEN", "DUPLICATE_MODEL_BY_CARD"} <= set(row.warnings)


@pytest.mark.parametrize("card,first,second", [
    ("", VL, VR),                                                                                     # the site gave no name
    ("Гидравлический листогибочный пресс SMD PBC-135/3200", VL, VR),                                  # the card does not name the execution
    ("Гидравлический листогибочный пресс SMD PBC-135/3200-6VR (DELEM DA-58Tx)", VL, VR),              # a third machine
    ("Станок KD700ZL MAX", "KD700ZL станок", "KD700ZL PRO станок"),                                   # a longer model is another model
    ("Станок HBS 500 CZ", "BS 500 CZ станок", "BS 500 CH станок")])
def test_a_card_that_names_no_single_row_stays_blocked(card, first, second):
    result = shared_article(card, (first, 427545, 1), (second, 468000, 5))
    row = result.rows[0]
    assert row.status == CONFLICT and row.reasons == ["DUPLICATE_DIFFERENT_MODELS"] and row.price_rub is None and kda_rows(result) == ([], [])


def test_a_row_without_a_model_among_two_machines_keeps_the_card_blocked():
    row = shared_article(CARD, (VL, 427545, 1), (VR, 468000, 5), ("Гидравлический пресс", 500000, 1)).rows[0]
    assert row.status == CONFLICT and row.price_rub is None


@pytest.mark.parametrize("card,model,same", [
    (CARD, "PBC13532006VL", True), ("Станок MetalTec BS 500 CZ ленточнопильный", "BS500CZ", True), ("СUT-430CHА", "CUT430CHA", True),
    ("Станок KD700ZL PRO", "KD700ZL", False), ("Станок KD700ZL", "KD700ZLPRO", False), ("Станок HBS 500 CZ", "BS500CZ", False),
    ("Станок 1530B 1500W", "1500W", False), ("Пресс", "", False), ("", "BS500CZ", False)])
def test_a_card_names_a_model_only_in_full(card, model, same):
    assert names_model(card, model) is same


def test_reordered_sheets_and_columns_give_the_same_records():
    base = {r.key: (r.price, r.reserve, r.kimry) for r in parse().records}
    moved = {}
    for name, (rows, hidden) in default_sheets().items():
        padded = [list(row) + [None] * (9 - len(row)) for row in rows]
        # A service, B dealer price, C article, D extra, E reserve, F name, G kimry, H site price
        moved[name] = ([["служебное", r[8], r[1], "лишнее", r[4], r[2], r[5], r[3]] for r in padded], hidden)
    body = kami_book(moved, order=("ГАБАРИТЫ", "Отрезные станки", "ТФГ", "Новый лист", "Листообработка"))
    assert {r.key: (r.price, r.reserve, r.kimry) for r in parse(body).records} == base


@pytest.mark.parametrize("mutate,code", [
    (lambda s: s["ТФГ"][0][0].__setitem__(5, "Кимры склад"), "REQUIRED_COLUMN_MISSING"),
    (lambda s: s["ТФГ"][0][0].__setitem__(6, "КИМРЫ"), "COLUMN_AMBIGUOUS"),
    (lambda s: s["ТФГ"][0][0].__setitem__(7, "РРЦ САЙТ RUB"), "PRICE_CURRENCY_AMBIGUOUS"),
])
def test_structure_problems_block_the_batch(mutate, code):
    sheets = default_sheets()
    sheets["ТФГ"] = ([list(r) for r in sheets["ТФГ"][0]], ())
    mutate(sheets)
    with pytest.raises(BatchBlocked) as error:
        parse(kami_book(sheets))
    assert error.value.code == code


def test_missing_sheet_blocks_the_batch():
    with pytest.raises(BatchBlocked) as error:
        parse(kami_book(order=("Листообработка", "Отрезные станки")))
    assert error.value.code == "SHEET_MISSING" and "тфг" in error.value.detail


def test_header_normalization_handles_case_spaces_and_line_breaks():
    sheets = default_sheets()
    sheets["ТФГ"] = ([[None, "  АРТИКУЛ ", "номенклатура", "ррц сайт\r\ncny", "Резерв", " кимры"]] + sheets["ТФГ"][0][1:], ())
    assert parse(kami_book(sheets)).columns["ТФГ"]["price"] == "D"


@pytest.mark.parametrize("value,state,amount", [
    (132000, VALID, "132000"), (132000.5, VALID, "132000.5"), ("61 500", VALID, "61500"), ("95800,50", VALID, "95800.50"),
    ("По запросу", P_NO_PRICE, None), ("по  запросу", P_NO_PRICE, None), (None, P_NO_PRICE, None), ("", P_NO_PRICE, None),
    (0, ZERO_PRICE, None), ("95.800", AMBIGUOUS, None), ("-5", INVALID, None), ("abc", INVALID, None), (True, INVALID, None),
])
def test_price_parsing(value, state, amount):
    parsed = parse_price(value, KAMI_PROFILE.no_price_phrases)
    assert parsed.state == state and parsed.value == (Decimal(amount) if amount else None)


def test_quantity_parsing():
    assert parse_qty(None).value is None and parse_qty(0).value == 0 and parse_qty(3.0).value == 3
    assert parse_qty("1 СПб").error == "QTY_INVALID" and parse_qty(-1).error == "QTY_NEGATIVE"
    assert parse_qty(1.5).error == "QTY_FRACTIONAL"


def test_article_key_normalization():
    assert article_key("МК 437505") == article_key("мк437505") == article_key("МК 437505") == "МК437505"
    assert article_key("ЛО 0012") == "ЛО0012"


# ---------------------------------------------------------------- merge

def site(kind, id_, article, price=None, **extra):
    return SiteItem(kind, id_, article, name=extra.pop("name", f"{kind} {id_}"), price=None if price is None else Decimal(price),
                    currency=extra.pop("currency", "RUB" if price is not None else None), **extra)


def run_merge(site_items, supplier_items=(), profile=KAMI_PROFILE, previous=None, r=None):
    return merge(parse().records, list(site_items), list(supplier_items), r or rate(), profile, previous)


def test_statuses_targets_and_offers():
    items = [
        site("product", 1, "МК 437505", "1500000"),  # 132000*12.3578=1631229.6 -> 1631230 (+8.7%)
        site("product", 2, "ЛО 512689", "5783530"),  # 468000*12.3578=5783450.4 -> 5783450 (-0.001%) no change
        site("product", 3, "МК 497825", None, has_offers=True),  # parent without matching offer
        site("product", 10, "ЛО 100001", "1", has_offers=True), site("offer", 11, "ЛО 100001", "600000", parent_id=10, xml_id="X-11"),
        site("product", 20, "МТ 200002", "200000"),  # no price in list but site price -> list
        site("product", 30, "МС 300001", "1"), site("product", 31, "МС 300001", "2"),  # conflict
        site("product", 40, "ДП 999999", "100000"),  # not in price
    ]
    supplier = [SupplierItem(7, ("МТ 200001",), name="Центр у поставщика")]
    result = run_merge(items, supplier)
    rows = {r.key: r for r in result.rows}
    assert rows["МК437505"].status == UPDATE and rows["МК437505"].price_rub == Decimal("1631230")
    assert rows["ЛО512689"].status == NO_CHANGE
    assert rows["МК497825"].status == PARENT_WITH_OFFERS
    offer = rows["ЛО100001"]
    assert offer.status == UPDATE and offer.target.kind == "offer" and offer.parent.id == 10
    assert "PARENT_PRICE_UNCHANGED" in offer.warnings
    assert rows["МТ200002"].status == NO_PRICE and "on_request_with_site_price" in rows["МТ200002"].lists
    assert rows["МС300001"].status == CONFLICT
    assert rows["МТ200001"].status == NEW_CANDIDATE and rows["МТ200003"].status == PRICE_ONLY
    assert rows["ДП999999"].status == NOT_IN_PRICE and rows["ДП999999"].missing_runs == 1
    assert result.counters["kda_products"] == 1 and result.counters["kda_offers"] == 1
    assert not result.blockers


def test_threshold_jump_currency_and_inactive():
    items = [site("product", 1, "МК 437505", "1000000", active=False)]
    row = run_merge(items).rows[0]
    assert row.status == UPDATE and "PRICE_JUMP" in row.warnings and "TARGET_INACTIVE" in row.warnings
    blocked = run_merge([site("product", 1, "МК 437505", "1000", currency="EUR")])
    assert blocked.blockers[0][0] == "SITE_CURRENCY_NOT_RUB"
    small = run_merge([site("product", 1, "МК 437505", "1620000")])  # +0.69% < 1%
    assert small.rows[0].status == NO_CHANGE
    empty = run_merge([site("product", 1, "МК 437505", None)])
    assert empty.rows[0].status == UPDATE and "SITE_PRICE_EMPTY" in empty.rows[0].reasons


def test_the_article_of_the_card_wins_over_the_saved_link_and_supplier_price_is_compared():
    items = [site("product", 1, "МК 437505", "1500000")]
    other = run_merge(items, [SupplierItem(5, ("МК 437505",), linked_site_ids=(99,))]).rows[0]
    assert other.status == UPDATE and other.target.id == 1 and "SUPPLIER_LINK_POINTS_ELSEWHERE" in other.warnings and not other.reasons
    # two supplier cards, the series and the machine: one of them confirms the target
    pair = [SupplierItem(5, ("МК 437505", "МК 1"), linked_site_ids=(99,)), SupplierItem(6, ("МК 437505",), linked_site_ids=(1,))]
    assert "SUPPLIER_LINK_POINTS_ELSEWHERE" not in run_merge(items, pair).rows[0].warnings
    ok = run_merge(items, [SupplierItem(5, ("МК 437505", "МК 1"), price_rub=Decimal("1400000"), linked_site_ids=(1,))])
    row = ok.rows[0]
    assert row.status == UPDATE and "SUPPLIER_SITE_PRICE_MISMATCH" in row.warnings
    assert "SUPPLIER_CARD_MULTIPLE_CODES" in row.warnings


@pytest.mark.parametrize("raw,expected", [
    ("МК 490590 / МС 506225", ("МК 490590", "МС 506225")), ("МС 480745\nМС 503116", ("МС 480745", "МС 503116")),
    ("МС 347186, 517028", ("МС 347186", "МС 517028")), ("МК 490800 \\ 501771", ("МК 490800", "МК 501771")),
    ("МК 1 / МК 1", ("МК 1",)), ("МК 490590 / 12", ()), ("508336 / МК 490590", ()), ("МК 490590 / аналог", ()), ("МК 490590 /", ()), ("", ())])
def test_several_articles_in_one_cell(raw, expected):
    assert split_articles(raw, KAMI_PROFILE.article_pattern) == expected


def several(rows, cards, **kwargs):
    """Rows ``(article, name, price)`` of the first sheet against site cards ``(id, article, price)``; prices are rubles."""
    sheets = {"Листообработка": ([HEADER, *([None, a, name, price, None, None] for a, name, price in rows)], ()),
              "ТФГ": ([HEADER], ()), "Отрезные станки": ([HEADER], ())}
    return merge(parse(kami_book(sheets)).records, [site("product", i, a, price) for i, a, price in cards], [], None,
                 replace(KAMI_PROFILE, price_currency="RUB"), **kwargs)


@pytest.mark.parametrize("printed,card", [("МК 490590", "МК 490590 / МС 506225"), ("МС 506225", "МК 490590 / МС 506225"),
                                          ("МК 490590 / МС 506225", "МС 506225"), ("МК 490590 \\ 506225", "МК 490590 / МК 506225")])
def test_any_article_of_the_cell_finds_the_card(printed, card):
    result = several([(printed, "BS 220FH станок", 195782)], [(102006, card, 206981)], previous_missing={"МК490590/МС506225": 4})
    [row] = result.rows                                                            # the card is not reported as missing as well
    assert row.status == UPDATE and row.target.id == 102006 and row.price_rub == Decimal(195782) and result.missing_runs == {}


def test_rows_joined_by_a_double_article_are_one_machine():
    rows = [("МС 347186", "CUT-400CSAF станок (TOPWAY)", 117000), ("МС 517028", "CUT-400CSAF станок", 100), ("МС 347186, 517028", "CUT-400CSAF станок", 138050)]
    for order in (rows, rows[::-1]):
        [row] = several(order, [(116911, "МС 347186", 1)]).rows
        assert row.price_rub == Decimal(138050) and {"SEVERAL_ARTICLES", "DUPLICATE_PRICE_MAX_TAKEN"} <= set(row.warnings)
        assert len(row.record.rows) == 3
    mixed = several([rows[0], ("МС 347186, 517028", "CUT-500CSAF станок", 138050)], [(116911, "МС 347186", 1)]).rows[0]
    assert mixed.status == CONFLICT and mixed.price_rub is None and mixed.reasons == ["DUPLICATE_DIFFERENT_MODELS"]


def repeated(*rows, card="Станок KD700ZL"):
    """Rows ``(name, price, hidden)`` of one article against one site card; prices are rubles."""
    sheets = {"Листообработка": ([HEADER, *([None, "ЛО 1", name, price, None, None] for name, price, _ in rows)],
                                 [number for number, row in enumerate(rows, start=2) if row[2]]),
              "ТФГ": ([HEADER], ()), "Отрезные станки": ([HEADER], ())}
    return merge(parse(kami_book(sheets)).records, [site("product", 7, "ЛО 1", 90, name=card)], [], None, replace(KAMI_PROFILE, price_currency="RUB"))


K = "KD700ZL станок"


@pytest.mark.parametrize("rows,price,ignored", [
    ([(K, 100, False), (K, 150, True)], 100, True),                               # the hidden row is dearer and still loses
    ([(K, 150, True), (K, 100, False)], 100, True),                               # the order means nothing
    ([(K, 100, False), (K, 80, True)], 100, True),
    ([(K, 100, False), (K, 120, False), (K, 150, True)], 120, True),              # the higher of the visible ones
    ([(K, 100, False), (K, 100, True)], 100, False),
    ([(K, 100, True), (K, 150, True)], 150, False),                               # nothing visible: the higher hidden price
    ([(K, 100, True)], 100, False)])
def test_a_visible_row_wins_over_a_hidden_one(rows, price, ignored):
    [row] = repeated(*rows).rows
    assert row.status == UPDATE and row.price_rub == Decimal(price)
    assert ("HIDDEN_PRICE_IGNORED" in row.warnings) is ignored and len(row.record.rows) == len(rows)
    assert ("DUPLICATE_PRICE_MAX_TAKEN" in row.warnings) is (price in (120, 150))


@pytest.mark.parametrize("printed,reason", [("по запросу", P_NO_PRICE), (0, ZERO_PRICE), (None, P_NO_PRICE)])
def test_a_visible_row_without_a_price_is_not_filled_from_a_hidden_one(printed, reason):
    result = repeated((K, 150, True), (K, printed, False))
    [row] = result.rows
    assert row.status == NO_PRICE and row.price_rub is None and row.reasons == [reason] and "HIDDEN_PRICE_IGNORED" in row.warnings
    assert row.record.price_rows[0].price.raw != 150 and kda_rows(result) == ([], [])


def test_a_hidden_row_of_another_machine_still_stops_the_card():
    rows = [(K, 100, False), ("KD900 станок", 150, True)]
    [row] = repeated(*rows, card="Станок").rows
    assert row.status == CONFLICT and row.price_rub is None and row.reasons == ["DUPLICATE_DIFFERENT_MODELS"]
    assert repeated(*rows).rows[0].price_rub == Decimal(100)
    assert repeated(*rows, card="Станок KD900").rows[0].price_rub == Decimal(150)          # its only row is the hidden one


def test_a_double_article_never_guesses_between_cards_or_machines():
    [two_cards] = several([("МК 1 / МК 2", "A1 станок", 100)], [(1, "МК 1", 90), (2, "МК 2", 90)]).rows
    assert two_cards.status == CONFLICT and two_cards.target is None and two_cards.reasons == ["SITE_ARTICLE_NOT_UNIQUE"]
    result = several([("МК 1", "A1 станок", 100), ("МК 2", "A1 станок", 200)], [(1, "МК 1 / МК 2", 90)])
    assert [(r.status, r.price_rub, r.reasons) for r in result.rows] == [(CONFLICT, None, ["SITE_CARD_TWO_MACHINES"])] * 2
    assert kda_rows(result) == ([], []) and result.counters["kda_products"] == 0


def test_mass_supplier_mismatch_is_a_run_warning():
    articles = ["МК 437505", "ЛО 512689", "МК 497825", "ЛО 100001", "МС 300001"]
    items = [site("product", i, a, "1") for i, a in enumerate(articles, 1)]
    supplier = [SupplierItem(i, (a,), price_rub=Decimal("10")) for i, a in enumerate(articles, 1)]
    result = run_merge(items, supplier)
    assert result.run_warnings and result.run_warnings[0][0] == "SUPPLIER_SITE_PRICE_MISMATCH_MASS"


def test_missing_runs_accumulate():
    items = [site("product", 40, "ДП 999999", "100000")]
    result = run_merge(items, previous={"ДП999999": 2})
    assert result.missing_runs == {"ДП999999": 3} and len(disappeared(result, 3)) == 1


def test_no_rate_blocks():
    result = merge(parse().records, [], [], None, KAMI_PROFILE)
    assert ("FX_RATE_MISSING", "CNY") in result.blockers


# ---------------------------------------------------------------- outputs

def test_kda_file_layout_text_articles_and_notice_position():
    items = [site("product", 1, "МК 437505", "1500000"), site("product", 10, "ЛО 100001", None, has_offers=True),
             site("offer", 11, "ЛО 100001", "600000", parent_id=10, xml_id="X-11", name="ТП 11")]
    merged = run_merge(items)
    book = openpyxl.load_workbook(io.BytesIO(build_kda(merged, profiles_confirmed=False)))
    assert book.sheetnames == ["Товары", "ТП", "Внимание"]  # KDA reads sheets by position
    products = list(book["Товары"].iter_rows(values_only=True))
    assert products[0] == KDA_PRODUCT_HEADER and products[1] == (1, "МК 437505", 1631230, "RUB")
    assert book["Товары"]["B2"].number_format == "@"
    offers = list(book["ТП"].iter_rows(values_only=True))
    assert offers[0] == KDA_OFFER_HEADER and offers[1] == (10, "X-11", "ТП 11", "ЛО 100001", 617890, "RUB")
    confirmed = openpyxl.load_workbook(io.BytesIO(build_kda(merged, profiles_confirmed=True)))
    assert confirmed.sheetnames == ["Товары", "ТП"]


def test_summary_has_all_operator_sheets():
    from datetime import datetime
    result = parse()
    merged = run_merge([site("product", 1, "МК 437505", "1500000")])
    body = build_summary(profile=KAMI_PROFILE, parsed=result, merged=merged, rate=rate(), run_id=1, run_status="ГОТОВ",
                         created_at=datetime(2026, 12, 14, 8, 0), source_label="тест", blockers=[], warnings=[])
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book.sheetnames == ["Сводка", "Обновление", "Без изменений", "По запросу при цене на сайте", "Нет цены",
                               "Новые", "Проверить", "Конфликты", "Скачки цены", "Пропал из прайса", "Нет в прайсе",
                               "Ошибки прайса", "Прайс", "Курс"]
    assert book["Обновление"].max_row == 2


def test_profile_round_trip_and_validation():
    data = KAMI_PROFILE.as_dict()
    assert PriceProfile.from_dict(data) == KAMI_PROFILE and len(KAMI_PROFILE.digest()) == 64
    with pytest.raises(ValueError):
        KAMI_PROFILE.with_changes(duplicate_price_policy="last")
    with pytest.raises(ValueError):
        KAMI_PROFILE.with_changes(kda_profiles_confirmed=True)
    with pytest.raises(ValueError):
        PriceProfile.from_dict({**data, "script": "x"})
