"""Price wizard core: XLS/XLSX reading by content, Yandex Disk / URL fetchers, recipes (ТЗ V2 §2, §3)."""
from __future__ import annotations

import io
import json
from pathlib import Path

import openpyxl
import pytest

from universal_supplier.price_lists import fetch as F
from universal_supplier.price_lists import recipe as R
from universal_supplier.price_lists import workbook as W

FIX = Path(__file__).parent / "fixtures" / "price_lists"


def derevo() -> bytes:
    return (FIX / "jet_derevo_small.xls").read_bytes()


def metall() -> bytes:
    return (FIX / "jet_metall_small.xls").read_bytes()


def xlsx_bytes(rows, title="Лист1") -> bytes:
    book = openpyxl.Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


WOOD_SPEC = {"schema": "price-recipe/1", "fields": {
    "article": {"headers": ["Артикул"]}, "name": {"headers": ["Наименование", "Модель станка"]}, "price": {"headers": ["руб"]}}}
METAL_SPEC = {"schema": "price-recipe/1", "sheet": {"index": 1}, "header": {"repeat": True}, "fields": {
    "article": {"headers": ["Артикул"]},
    "name": {"headers": ["Модель станка", "Модель станка, дополнительное оборудование"]},
    "price": {"headers": ["руб"], "position_fallback": {"column": "M", "check": "number"}}}}


# ---------------------------------------------------------------- formats

def test_format_is_detected_by_content_not_extension():
    assert W.detect_format(derevo()) == "xls"
    assert W.detect_format(xlsx_bytes([["a"]])) == "xlsx"
    assert W.detect_format(b'<?xml version="1.0"?><yml_catalog/>') == "xml"
    assert W.detect_format("Артикул;Цена\n1;2\n".encode()) == "text"
    assert W.detect_format(b"\x00\x01\x02\x03") == "unknown"
    with pytest.raises(W.WorkbookError) as error:
        W.read_workbook(derevo(), filename="price.xlsx")
    assert error.value.code == "EXTENSION_MISMATCH" and "XLS" in str(error.value)
    sheets, names, fmt = W.read_workbook(derevo(), filename="ПРАЙС JET дерево 01.11.2026.xls")
    assert fmt == "xls" and names == ["Деревообработка по образцу"]


def test_xls_reads_numbers_text_merged_and_limits(monkeypatch):
    sheets, _, _ = W.read_workbook(derevo())
    sheet = sheets[0]
    row12 = next(r for r in sheet.rows if r.number == 12)
    assert row12.values[0] == "JR043" and row12.values[5] == 250000.0
    assert next(r for r in sheet.rows if r.number == 18).values[0] == 10000811.0   # numeric cell stays a number here
    monkeypatch.setattr(W, "MAX_ROWS", 5)
    with pytest.raises(W.WorkbookError) as error:
        W.read_workbook(derevo())
    assert error.value.code == "SHEET_LIMIT_EXCEEDED"


def test_xls_refuses_macros_and_broken_files(monkeypatch):
    monkeypatch.setattr(W, "_xls_directory_names", lambda body: ["Root Entry", "Workbook", "_VBA_PROJECT_CUR"])
    with pytest.raises(W.WorkbookError) as error:
        W.read_workbook(derevo())
    assert error.value.code == "MACROS_NOT_ALLOWED"
    monkeypatch.setattr(W, "_xls_directory_names", lambda body: ["Root Entry", "Macros"])
    with pytest.raises(W.WorkbookError):
        W.read_workbook(derevo())
    monkeypatch.undo()
    with pytest.raises(W.WorkbookError) as error:
        W.read_workbook(derevo()[:700])
    assert error.value.code == "XLS_READ_FAILED"
    with pytest.raises(W.WorkbookError) as error:
        W.read_workbook(b"")
    assert error.value.code == "FILE_EMPTY"


# ---------------------------------------------------------------- fetchers

class Resp:
    def __init__(self, status=200, body=b"", headers=None, json_body=None):
        self.status_code, self.headers = status, headers or {}
        self._body = json.dumps(json_body).encode() if json_body is not None else body

    def iter_content(self, size):
        for i in range(0, len(self._body), size):
            yield self._body[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Session:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, **kw):
        self.calls.append((url, params, kw))
        assert kw.get("allow_redirects") is False
        return self.routes[url.split("?")[0]](params) if url.split("?")[0] in self.routes else Resp(404)


def test_yandex_chain_lists_and_downloads_with_host_checks():
    key = "https://disk.yandex.ru/d/icwQOJTzzqoeM"
    listing = {"type": "dir", "_embedded": {"items": [
        {"type": "file", "name": "ПРАЙС JET дерево 01.11.2026.xls", "path": "/a.xls", "size": 5, "modified": "2026-10-26T06:43:40+00:00"},
        {"type": "dir", "name": "sub"}]}}
    session = Session({
        F.YANDEX_API: lambda p: Resp(json_body=listing),
        F.YANDEX_API + "/download": lambda p: Resp(json_body={"href": "https://downloader.disk.yandex.ru/disk/abc"}),
        "https://downloader.disk.yandex.ru/disk/abc": lambda p: Resp(302, headers={"Location": "https://s1.storage.yandex.net/f"}),
        "https://s1.storage.yandex.net/f": lambda p: Resp(200, b"BODY", {"Content-Type": "application/vnd.ms-excel"}),
    })
    files = F.yandex_list_files(key, session=session)
    assert [f["name"] for f in files] == ["ПРАЙС JET дерево 01.11.2026.xls"]
    assert F.fetch_yandex_file(key, "/a.xls", session=session) == b"BODY"
    # every hop was checked; a redirect to a foreign host is refused
    session.routes["https://downloader.disk.yandex.ru/disk/abc"] = lambda p: Resp(302, headers={"Location": "https://evil.example.com/x"})
    with pytest.raises(F.FetchError) as error:
        F.fetch_yandex_file(key, "/a.xls", session=session)
    assert error.value.code == "YANDEX_REDIRECT_NOT_ALLOWED"
    session.routes[F.YANDEX_API + "/download"] = lambda p: Resp(json_body={"href": "http://downloader.disk.yandex.ru/x"})
    with pytest.raises(F.FetchError):
        F.fetch_yandex_file(key, None, session=session)


@pytest.mark.parametrize("link", ["http://disk.yandex.ru/d/abcdef", "https://disk.yandex.ru/client/disk", "https://evil.ru/d/abcdef",
                                  "https://disk.yandex.ru/d/abc?token=1", "OAuth y0_AgAAAA", ""])
def test_yandex_link_must_be_public_https(link):
    with pytest.raises(F.FetchError) as error:
        F.yandex_public_key(link)
    assert error.value.code == "YANDEX_LINK_INVALID"


def test_yandex_html_and_oversize_are_refused():
    key = "https://disk.yandex.ru/d/icwQOJTzzqoeM"
    base = {F.YANDEX_API + "/download": lambda p: Resp(json_body={"href": "https://downloader.disk.yandex.ru/x"})}
    html = Session({**base, "https://downloader.disk.yandex.ru/x": lambda p: Resp(200, b"<html>", {"Content-Type": "text/html"})})
    with pytest.raises(F.FetchError) as error:
        F.fetch_yandex_file(key, None, session=html)
    assert error.value.code == "YANDEX_ACCESS_DENIED"
    big = Session({**base, "https://downloader.disk.yandex.ru/x": lambda p: Resp(200, b"x" * 100, {})})
    with pytest.raises(F.FetchError) as error:
        F.fetch_yandex_file(key, None, session=big, limit=10)
    assert error.value.code == "RESPONSE_TOO_LARGE"


@pytest.mark.parametrize("url", ["http://example.com/a.xls", "https://127.0.0.1/a.xls", "https://[::1]/a.xls", "https://10.0.0.5/a",
                                 "https://user:pw@example.com/a", "https://localhost/a", "https://printer.local/a", "https://example.com:8443/a"])
def test_direct_url_refuses_local_and_literal_addresses(url):
    with pytest.raises(F.FetchError) as error:
        F.validate_public_url(url, resolver=lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    assert error.value.code == "URL_NOT_ALLOWED"


def test_direct_url_checks_resolved_addresses_and_each_redirect():
    public = lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))]
    private = lambda host, port, **kw: [(2, 1, 6, "", ("192.168.1.10", 443))]
    with pytest.raises(F.FetchError) as error:
        F.validate_public_url("https://intranet.example.com/a", resolver=private)
    assert error.value.code == "URL_NOT_ALLOWED"
    session = Session({"https://example.com/a": lambda p: Resp(302, headers={"Location": "https://other.example.com/b"}),
                       "https://other.example.com/b": lambda p: Resp(200, b"DATA", {"Content-Type": "application/octet-stream"})})
    assert F.fetch_url_file("https://example.com/a", session=session, resolver=public) == b"DATA"
    hops = {"https://other.example.com/b": private, "https://example.com/a": public}
    mixed = lambda host, port, **kw: hops[f"https://{host}/" + ("a" if host == "example.com" else "b")](host, port)
    with pytest.raises(F.FetchError):
        F.fetch_url_file("https://example.com/a", session=session, resolver=mixed)


def test_file_is_chosen_by_words_and_later_price_date():
    items = [{"name": "ПРАЙС JET по металлу руб 01.09.26..xls", "modified": "2026-08-31"},
             {"name": "ПРАЙС JET дерево 01.11.2026.xls", "modified": "2026-10-26"},
             {"name": "ПРАЙС JET дерево 01.06.2026.xls", "modified": "2026-05-01"}]
    chosen, candidates = F.choose_file(items, ("дерево", "деревообработка"))
    assert chosen["name"].endswith("01.11.2026.xls") and len(candidates) == 2
    assert F.choose_file(items, ("металл", "металлообработка"))[0]["name"].startswith("ПРАЙС JET по металлу")
    assert F.choose_file(items, ("майхонг",))[0] is None
    assert str(F.date_in_text("ПРАЙС JET по металлу руб 01.09.26..xls")) == "2026-09-01"


# ---------------------------------------------------------------- recipes

def test_recipe_schema_rejects_unknown_operations_and_bad_values():
    for bad, text in [
        ({**WOOD_SPEC, "script": "print(1)"}, "неизвестные ключи"),
        ({**WOOD_SPEC, "schema": "price-recipe/2"}, "schema"),
        ({**WOOD_SPEC, "header": {"levels": 3}}, "1 или 2"),
        ({**WOOD_SPEC, "fields": {**WOOD_SPEC["fields"], "price": {"headers": ["руб"], "group": ["Склад"]}}}, "двухуровневой"),
        ({**WOOD_SPEC, "header": {"eval": "x"}}, "неизвестные ключи"),
        ({"schema": "price-recipe/1", "fields": {"article": {"headers": ["a"]}}}, "price"),
        ({"schema": "price-recipe/1", "fields": {"price": {"headers": ["a"]}}}, "article"),
        ({**WOOD_SPEC, "fields": {**WOOD_SPEC["fields"], "price": {"headers": ["руб"], "position_fallback": {"column": "13", "check": "number"}}}}, "column"),
        ({**WOOD_SPEC, "fields": {**WOOD_SPEC["fields"], "Bad Key": {"headers": ["x"]}}}, "ключ поля"),
        ({**WOOD_SPEC, "header": {"required": ["nope"]}}, "required"),
    ]:
        with pytest.raises(R.RecipeError) as error:
            R.validate_spec(bad)
        assert text in str(error.value), (bad, str(error.value))
    with pytest.raises(R.RecipeError):
        R.spec_from_text("{not json")
    assert R.validate_spec(WOOD_SPEC)["fields"]["name"]["headers"] == ["наименование", "модель станка"]
    json.dumps(R.RECIPE_JSON_SCHEMA)  # the published schema is plain JSON


def test_key_rule_trims_drops_nbsp_uppercases_latin_only():
    assert R.normalize_key(" jrm80712m ") == "JRM80712M"
    assert R.normalize_key("50000080M ") == "50000080M"
    assert R.normalize_key("00123-ab") == "00123-AB"                 # leading zeros and dashes stay
    assert R.normalize_key("JRM80712М") != R.normalize_key("JRM80712M")  # Cyrillic М is not Latin M
    assert R.normalize_key(10000811.0) == "10000811" and R.normalize_key(None) == ""


def test_wood_xls_one_header_row_numeric_articles_and_sections():
    sheets, names, _ = W.read_workbook(derevo())
    out = R.extract(sheets, names, R.validate_spec(WOOD_SPEC))
    keys = [r.key for r in out.rows]
    assert out.blocks[0].header_row == 9 and out.blocks[0].columns == {"article": "A", "name": "B", "price": "F"}
    assert keys == ["JR043", "JR099", "10000910SM", "10000910ST", "10000811", "50000846T", "SL150.2260.100G", "ZZ-NOT-ON-SITE"]
    numeric = next(r for r in out.rows if r.key == "10000811")
    assert numeric.warnings == ["ARTICLE_WAS_NUMBER"] and numeric.article == "10000811"
    assert {s.code for s in out.skipped} == {"HEADER_ROW", "SECTION_ROW"}
    assert [s.text for s in out.skipped if s.code == "SECTION_ROW"].count("Высококачественные патроны компании JET") == 2
    assert "01.11.2026" in out.price_date_text


def test_metal_xls_repeated_headers_and_position_fallback():
    sheets, names, _ = W.read_workbook(metall())
    out = R.extract(sheets, names, R.validate_spec(METAL_SPEC))
    assert [b.header_row for b in out.blocks] == [12, 38, 52, 60, 101, 132]       # six headers
    block38 = out.blocks[1]
    assert block38.by_position == ["price"] and block38.columns["price"] == "M"     # no «руб» in the header
    assert all(not b.by_position for b in out.blocks if b.header_row != 38)
    by_key = {}
    for r in out.rows:
        by_key.setdefault(r.key, []).append(r)
    assert [r.row for r in by_key["JRM2001M"]] == [40, 133]                          # one code, two machines
    assert by_key["JRM80712M"][0].row == 14 and by_key["JRM80712T"][0].row == 15      # different rows
    assert by_key["JRM2001M"][0].values["price"].value == 52000 and by_key["JRM2001M"][1].values["price"].value == 53000
    assert by_key["321442"][0].warnings == ["ARTICLE_WAS_NUMBER"]
    assert "50000080M" in by_key                                                      # trailing space trimmed
    assert not any(r.source.get("name") == "макс.сверления" for r in out.rows)        # unit-label row is not a product
    assert out.skipped and not any(s.row in (12, 38) for s in out.skipped if s.code != "HEADER_ROW")


def test_repeated_header_without_the_rule_blocks_with_the_row():
    sheets, names, _ = W.read_workbook(metall())
    spec = R.validate_spec({**METAL_SPEC, "header": {"repeat": False}})
    with pytest.raises(R.RecipeBlocked) as error:
        R.extract(sheets, names, spec)
    assert error.value.code == "HEADER_REPEATED" and "строка 38" in str(error.value)


def test_position_fallback_check_failure_blocks_the_block():
    rows = [["Артикул", "Модель станка", "руб"], ["A1", "x", 10], [],
            ["Артикул", "Модель станка"], ["B1", "y", "не число"], ["B2", "z", "тоже текст"]]
    sheets, names, _ = W.read_workbook(xlsx_bytes(rows))
    spec = R.validate_spec({"schema": "price-recipe/1", "header": {"repeat": True}, "fields": {
        "article": {"headers": ["Артикул"]}, "name": {"headers": ["Модель станка"]},
        "price": {"headers": ["руб"], "position_fallback": {"column": "C", "check": "number"}}}})
    with pytest.raises(R.RecipeBlocked) as error:
        R.extract(sheets, names, spec)
    assert error.value.code == "POSITION_CHECK_FAILED" and "строке 5" in str(error.value)
    # the same block without any values in the column is also an error, not a guess
    sheets, names, _ = W.read_workbook(xlsx_bytes([["Артикул", "Модель станка"], ["A", "x"]]))
    with pytest.raises(R.RecipeBlocked):
        R.extract(sheets, names, spec)


def test_missing_required_header_and_ambiguous_columns_block():
    sheets, names, _ = W.read_workbook(xlsx_bytes([["Артикул", "Наименование", "Цена"], ["A", "x", 1]]))
    with pytest.raises(R.RecipeBlocked) as error:
        R.extract(sheets, names, R.validate_spec(WOOD_SPEC))
    assert error.value.code == "REQUIRED_HEADER_MISSING" or error.value.code == "HEADER_ROW_NOT_FOUND"
    sheets, names, _ = W.read_workbook(xlsx_bytes([["Артикул", "Наименование", "руб", "руб"], ["A", "x", 1, 2]]))
    with pytest.raises(R.RecipeBlocked) as error:
        R.extract(sheets, names, R.validate_spec(WOOD_SPEC))
    assert error.value.code == "COLUMN_AMBIGUOUS"


def test_a_new_column_and_a_header_moved_down_still_match_by_headers():
    # Acceptance 7: the supplier inserts a column A and moves the header three rows down.
    original = [["Артикул", "Модель станка", "руб"], ["X1", "Станок", 100]]
    moved = [[], [], ["lead"], [None, "Артикул", "Модель станка", "новая колонка", "руб"], [None, "X1", "Станок", "?", 100]]
    spec = R.validate_spec(WOOD_SPEC)
    a = R.extract(*W.read_workbook(xlsx_bytes(original))[:2], spec)
    b = R.extract(*W.read_workbook(xlsx_bytes(moved))[:2], spec)
    assert [(r.key, r.values["price"].value) for r in a.rows] == [(r.key, r.values["price"].value) for r in b.rows]
    assert b.blocks[0].header_row == 4 and b.blocks[0].columns == {"article": "B", "name": "C", "price": "E"}


def test_sheet_by_name_by_index_and_missing_sheet():
    sheets, names, _ = W.read_workbook(xlsx_bytes([["Артикул", "Наименование", "руб"], ["A", "x", 1]], title="Цены"))
    assert R.extract(sheets, names, R.validate_spec({**WOOD_SPEC, "sheet": {"name": "цены"}})).used_sheets == ["Цены"]
    assert R.extract(sheets, names, R.validate_spec({**WOOD_SPEC, "sheet": {"index": 1}})).used_sheets == ["Цены"]
    for pick in ({"name": "Нет такого"}, {"index": 4}):
        with pytest.raises(R.RecipeBlocked) as error:
            R.extract(sheets, names, R.validate_spec({**WOOD_SPEC, "sheet": pick}))
        assert error.value.code == "SHEET_MISSING"


def test_a_fixed_header_row_still_honours_repeated_headers():
    rows = [["Артикул", "Наименование", "руб"], ["A1", "x", 1], ["Артикул", "Наименование", "руб"], ["A2", "y", 2]]
    sheets, names, _ = W.read_workbook(xlsx_bytes(rows))
    out = R.extract(sheets, names, R.validate_spec({**WOOD_SPEC, "header": {"row": 1, "repeat": True}}))
    assert [r.key for r in out.rows] == ["A1", "A2"] and [b.header_row for b in out.blocks] == [1, 3]
    # without «repeat» a fixed header row is the only header: the second «Артикул» row is data, not a header (the operator chose the row)
    plain = R.extract(sheets, names, R.validate_spec({**WOOD_SPEC, "header": {"row": 1}}))
    assert [b.header_row for b in plain.blocks] == [1]


def test_yandex_folder_listing_pages_through_large_folders():
    key = "https://disk.yandex.ru/d/icwQOJTzzqoeM"
    seen = []

    def page(params):
        seen.append(params["offset"])
        start = params["offset"]
        items = [{"type": "file", "name": f"f{i}.xls", "path": f"/f{i}.xls", "size": 1, "modified": ""} for i in range(start, min(start + 3, 7))]
        return Resp(json_body={"type": "dir", "_embedded": {"items": items}})
    files = F.yandex_list_files(key, session=Session({F.YANDEX_API: page}), page=3)
    assert [f["name"] for f in files] == [f"f{i}.xls" for i in range(7)] and seen == [0, 3, 6]
