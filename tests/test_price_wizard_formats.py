"""Stage 2 formats: CSV, XML and YML readers (ТЗ V2 §2.1) and the whole wizard pipeline on them."""
from __future__ import annotations

import pytest

from price_wizard_support import FakeSite, make_service
from universal_supplier.price_lists import readers_text as RT
from universal_supplier.price_lists import recipe as R
from universal_supplier.price_lists.generic import JET_BRAND_PROPERTY, JET_CONTROL, JET_KEY
from universal_supplier.price_lists.sources import read_source, stored_extension
from universal_supplier.price_lists.workbook import WorkbookError, detect_format

CSV_TEXT = "Артикул;Наименование;Цена\nJR043;Станок «А»;250 000\n00123;Ведущие нули;1 234,50\nJR099;Ещё станок;260000\n"
YML = """<?xml version="1.0" encoding="utf-8"?>
<yml_catalog date="2026-12-17 10:00"><shop><name>Магазин</name><categories><category id="1">Станки</category><category id="2" parentId="1">Пилы</category></categories>
<offers>
<offer id="a1" available="true"><name>Станок A</name><vendorCode>JR043</vendorCode><price>250000</price><param name="Мощность">3000</param><param name="Вольт">230</param></offer>
<offer id="a2" available="false"><name>Станок B</name><vendorCode>JR099</vendorCode><price>260000</price><param name="Мощность">3100</param></offer>
<offer id="a3"><name>Станок C</name><vendorCode>10000910ST</vendorCode><price>72500</price></offer>
</offers></shop></yml_catalog>"""
PLAIN_XML = "<catalog><item><code>JR043</code><title>Станок A</title><cost>250000</cost></item><item><code>JR099</code><title>Станок B</title><cost>260000</cost></item></catalog>"


# ---------------------------------------------------------------- CSV

def cells(sheet):
    return [tuple(r.values) for r in sheet.rows]


def test_csv_encoding_and_delimiter_are_detected_and_returned():
    body = CSV_TEXT.encode("cp1251")
    assert detect_format(body) == "text" and stored_extension(body, "price.csv") == "csv"
    read = read_source(body, "price.csv", {})
    assert read.fmt == "csv" and read.info == {"delimiter": ";", "encoding": "cp1251", "detected": True}
    assert cells(read.sheets[0])[0] == ("Артикул", "Наименование", "Цена") and cells(read.sheets[0])[2][0] == "00123"      # zeros kept


@pytest.mark.parametrize("text,delimiter", [("a,b,c\n1,2,3\n", ","), ("a\tb\tc\n1\t2\t3\n", "tab"), ("a|b|c\n1|2|3\n", "|"), ("a;b;c\n1;2;3\n", ";")])
def test_csv_delimiters(text, delimiter):
    assert read_source(text.encode(), "x.csv", {}).info["delimiter"] == delimiter


def test_csv_quotes_bom_and_operator_override():
    body = ("﻿код,название\n" + '"A,1","Станок, большой"\n').encode("utf-8")
    read = read_source(body, "x.csv", {})
    assert read.info["encoding"] == "utf-8-sig" and cells(read.sheets[0])[1] == ("A,1", "Станок, большой")
    forced = read_source("a;b,c\n1;2,3\n".encode(), "x.csv", {"reader": {"type": "table", "delimiter": ","}})
    assert cells(forced.sheets[0])[0] == ("a;b", "c") and forced.info["delimiter"] == ","
    wrong = read_source("Артикул;Цена\nA;1\n".encode("cp1251"), "x.csv", {"reader": {"type": "table", "encoding": "cp866"}})
    assert cells(wrong.sheets[0])[0][0] != "Артикул"                      # the operator sees the mojibake and can change it back
    with pytest.raises(WorkbookError) as error:
        read_source("x".encode("cp1251") + bytes([0xff, 0xfe, 0xfd]), "x.csv", {"reader": {"encoding": "utf-8"}})
    assert error.value.code == "CSV_ENCODING_FAILED"


def test_reader_settings_accept_only_known_values():
    for bad in ({"delimiter": "\\x00"}, {"encoding": "../../etc/passwd"}, {"item_path": "//offer[@id]"}, {"item_path": "a b"}):
        with pytest.raises(ValueError):
            RT.validate_reader_settings(bad)
    assert RT.validate_reader_settings({"item_path": "shop/offers/offer", "encoding": "CP1251"}) == {"type": "table", "item_path": "shop/offers/offer", "encoding": "cp1251"}


def test_csv_limits_and_empty(monkeypatch):
    for body, code in ((b"", "FILE_EMPTY"), (b"\n\n\n", "FORMAT_UNKNOWN")):
        with pytest.raises(WorkbookError) as error:
            read_source(body, "x.csv", {})
        assert error.value.code == code
    monkeypatch.setattr(RT, "MAX_ROWS", 3)
    with pytest.raises(WorkbookError) as error:
        read_source(b"a;b\n1;2\n3;4\n5;6\n", "x.csv", {})
    assert error.value.code == "SHEET_LIMIT_EXCEEDED"


# ---------------------------------------------------------------- XML / YML

def test_yml_item_path_columns_attributes_and_params():
    read = read_source(YML.encode(), "feed.yml", {})
    assert read.fmt == "xml" and read.stored_ext == "yml" and read.info["item_path"] == "shop/offers/offer" and read.info["items"] == 3
    header = cells(read.sheets[0])[0]
    assert header[:2] == ("@id", "@available") and {"name", "vendorCode", "price", "param:Мощность", "param:Вольт"} <= set(header)
    row = dict(zip(header, cells(read.sheets[0])[1]))
    assert row["vendorCode"] == "JR043" and row["param:Мощность"] == "3000" and row["@id"] == "a1"
    assert [c["path"] for c in read.info["candidates"]][0] == "shop/offers/offer"


def test_yml_inside_dot_xml_and_plain_xml_are_found_by_the_repeating_element():
    assert read_source(YML.encode(), "feed.xml", {}).info["item_path"] == "shop/offers/offer"
    plain = read_source(PLAIN_XML.encode(), "price.xml", {})
    assert plain.info["item_path"] == "item" and cells(plain.sheets[0])[0] == ("code", "title", "cost") and plain.info["items"] == 2


def test_xml_item_path_can_be_chosen_and_a_wrong_one_is_an_error():
    read = read_source(YML.encode(), "feed.xml", {"reader": {"type": "table", "item_path": "shop/categories/category"}})
    assert read.info["items"] == 2 and cells(read.sheets[0])[0][:2] == ("@id", "@parentId")
    with pytest.raises(WorkbookError) as error:
        read_source(YML.encode(), "feed.xml", {"reader": {"type": "table", "item_path": "shop/nothing"}})
    assert error.value.code == "XML_ITEM_PATH_NOT_FOUND"
    with pytest.raises(WorkbookError) as error:
        read_source(b"<a><b>1</b></a>", "x.xml", {})
    assert error.value.code == "XML_ITEMS_NOT_FOUND"


def test_xml_entities_dtd_and_network_are_not_resolved(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    xxe = f'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file://{secret}">]><r><i><c>&x;</c><d>1</d></i><i><c>2</c><d>1</d></i></r>'
    with pytest.raises(WorkbookError) as error:
        read_source(xxe.encode(), "x.xml", {})
    assert error.value.code == "XML_ENTITIES_NOT_ALLOWED"
    laughs = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><r><i><c>&b;</c><d>1</d></i><i><c>2</c><d>1</d></i></r>'
    with pytest.raises(WorkbookError):
        read_source(laughs.encode(), "x.xml", {})
    http = '<?xml version="1.0"?><!DOCTYPE r SYSTEM "http://127.0.0.1:9/x.dtd"><r><i><c>1</c><d>1</d></i><i><c>2</c><d>1</d></i></r>'
    read = read_source(http.encode(), "x.xml", {})            # a DTD reference is not loaded (no_network, load_dtd=False)
    assert read.info["items"] == 2
    assert "TOPSECRET" not in repr(cells(read.sheets[0]))
    with pytest.raises(WorkbookError) as error:
        read_source(b"<a><b></a>", "x.xml", {})
    assert error.value.code == "XML_READ_FAILED"


def test_xml_limits(monkeypatch):
    monkeypatch.setattr(RT, "MAX_ROWS", 2)
    with pytest.raises(WorkbookError) as error:
        read_source(YML.encode(), "feed.yml", {})
    assert error.value.code == "SHEET_LIMIT_EXCEEDED"


# ---------------------------------------------------------------- the whole pipeline

def wizard_profile(tmp_path, *, article_header=None):
    service, store, site = make_service(tmp_path)
    brand, _ = service.create_brand(1, "JET")
    row = service.create_profile(1, brand["id"], "JET · Формат")
    service.update_generic(row["code"], 1, "match", match={"scope": "product", "brand": dict(JET_BRAND_PROPERTY), "conditions": [dict(JET_KEY)],
                                                            "control": dict(JET_CONTROL)})
    return service, store, row["code"]


def test_csv_runs_through_the_wizard_like_excel(tmp_path):
    service, store, code = wizard_profile(tmp_path)
    run = service.upload_and_process(code, "прайс.csv", CSV_TEXT.encode("cp1251"), 1)
    assert run["status"] == "READY" and run["summary"]["format"] == "csv" and run["summary"]["info"]["encoding"] == "cp1251"
    rows = {r["row_key"]: r for r in store.generic_rows(run["id"], limit=100)}
    assert rows["JR043"]["status"] == "UPDATE" and rows["JR043"]["values"]["price"] == "250000" and rows["JR043"]["target_id"] == 1001   # «250 000» is a number
    assert rows["00123"]["status"] == "NOT_FOUND" and rows["00123"]["values"]["price"] == "1234.5"
    assert store.run_files(run["id"])["source"]["storage_name"].endswith("/source.csv")


def test_yml_runs_through_the_wizard_with_a_recipe_for_its_columns(tmp_path):
    service, store, code = wizard_profile(tmp_path)
    first = service.upload_and_process(code, "feed.yml", YML.encode(), 1)
    assert first["status"] == "READY" and first["summary"]["info"]["item_path"] == "shop/offers/offer"      # vendorCode/name/price are known synonyms
    rows = {r["row_key"]: r for r in store.generic_rows(first["id"], limit=100)}
    assert rows["JR043"]["status"] == "UPDATE" and rows["10000910ST"]["status"] == "NO_CHANGE"
    assert store.run_files(first["id"])["source"]["storage_name"].endswith("/source.yml")
    plain = service.upload_and_process(code, "price.xml", PLAIN_XML.encode(), 1)                              # code/title/cost are not synonyms: a clear stop
    assert plain["status"] == "BLOCKED" and plain["blockers"][0][0] in ("HEADER_ROW_NOT_FOUND", "REQUIRED_HEADER_MISSING")
    recipe = {"schema": "price-recipe/1", "fields": {"article": {"headers": ["code"]}, "name": {"headers": ["title"]}, "price": {"headers": ["cost"]}}}
    import json
    draft = service.save_recipe_draft(code, 1, json.dumps(recipe))
    service.test_recipe(code, 1, draft["id"])
    service.apply_recipe(code, 1, draft["id"])
    fixed = service.upload_and_process(code, "price.xml", PLAIN_XML.encode(), 1)
    assert fixed["status"] == "READY" and fixed["summary"]["rows"] == 2


def test_a_file_that_is_not_a_price_list_fails_with_a_clear_code(tmp_path):
    service, store, code = wizard_profile(tmp_path)
    run = service.upload_and_process(code, "x.xlsx", b"\x00\x01\x02\x03binary", 1)
    assert run["status"] == "FAILED" and run["error_code"] == "FORMAT_UNKNOWN"
    mismatch = service.upload_and_process(code, "price.xlsx", CSV_TEXT.encode(), 1)
    assert mismatch["status"] == "FAILED" and mismatch["error_code"] == "EXTENSION_MISMATCH"
