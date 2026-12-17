"""Maihong stage 3 (ТЗ V2 §3, §5.4): two-level header, RUB and CNY in one file, stock kept apart, codes linked in SKU.

The workbook is synthetic: same layout as «Дилеры остатки РФ 30.11.2026» (merged group titles over the header,
a totals row, section rows with sums), made-up codes and names.  Nothing is written to the site: the fake site
rejects every method outside ``ALLOWED_METHODS``.
"""
from __future__ import annotations

import io
import re

import openpyxl
import pytest
from fastapi.testclient import TestClient

from price_wizard_support import NOW, FakeSite, make_service, product
from test_automation_admin import Store as PanelStore, PASSWORD
from universal_supplier.control_plane.access_policy import request_permission
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import hash_password
from universal_supplier.control_plane.web import create_app
from universal_supplier.price_lists import generic as G, generic_match as GM, recipe as R
from universal_supplier.price_lists.generic import GenericProfile, jet_profiles, load_profile, maihong_profiles
from universal_supplier.price_lists.generic_service import PriceWizardError
from universal_supplier.price_lists.profile import KAMI_PROFILE

MAIHONG = {"property1140": {"value": "115757"}}
OTHER = {"property1140": {"value": "999"}}
NAME = "Дилеры остатки РФ 30.11.2026..xlsx"
A, B, C, D, E = "ЦБ-00000001", "УТ000000002", "УТ000000003", "УТ000000004", "УТ000000005"
DUP, H, I, J, K = "УТ000000006", "УТ000000007", "УТ000000008", "УТ000000009", "УТ000000010"


def card(item_id, article=None, model=None, brand=MAIHONG, active="Y"):
    row = product(item_id, article, None, brand=brand, active=active)
    if model:
        row["property1156"] = {"valueId": item_id, "value": model}
    return row


CARDS = [card(7001, "ML6015XF"), card(7002, model="VMC855"), card(7003, model="CK6140"), card(7004, model="CK6140"),
         card(7005, "TCK50A", brand=OTHER), card(7006, "S-6"), card(7007, "S-7"), card(7008, "S-8"), card(7009, "UNRELATED")]
PRICES = {7001: ("2000000", "RUB"), 7002: ("900000", "RUB"), 7006: ("500", "RUB"), 7007: ("500", "RUB"), 7008: ("900", "RUB")}


def cbr_xml(rows=(("CNY", "1", "11,5000"),)) -> bytes:
    valutes = "".join(f'<Valute ID="x"><NumCode>1</NumCode><CharCode>{c}</CharCode><Nominal>{n}</Nominal>'
                      f'<Name>Валюта</Name><Value>{v}</Value><VunitRate>1</VunitRate></Valute>' for c, n, v in rows)
    return f'<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="17.12.2026" name="x">{valutes}</ValCurs>'.encode("cp1251")


class Cbr:
    def __init__(self, body=None):
        self.body, self.calls = body or cbr_xml(), 0

    def __call__(self, url):
        self.calls += 1
        return self.body


def make_price(extra=()) -> bytes:
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Лист_1"
    ws.append(["Группа номенклатуры", None, None, None, None, "Цена продажи", None, "Склад", None, None, "В пути", None, None, "Производство", None, None])
    for span in ("A1:E1", "F1:G1", "H1:J1", "K1:M1", "N1:P1"):
        ws.merge_cells(span)
    ws.append(["Код", "Артикул", "Номенклатура", "Статус закупа", "Описание", "Цена продажи", "Валюта цены",
               "Всего", "В резерве", "Доступно", "Всего", "В резерве", "Доступно", "Всего", "В резерве", "Доступно"])

    def put(code, name, price=None, currency=None, mfr=None, status=None, wh=(None, None, None), transit=(None, None, None), prod=(None, None, None)):
        ws.append([code, mfr, name, status, None, price, currency, *wh, *transit, *prod])

    put(None, None, wh=(40, None, 40), transit=(4, None, 4))                              # totals row: no code, only sums
    put(" 1. Лазерные станки", None, wh=(22, 5, 17), transit=(4, None, 4), prod=(8, None, 8))   # section row with group sums
    put(A, "Станок лазерной резки ML6015XF 6000W", 342500, "CNY", status="На склад", wh=(2, 1, 1))
    put(B, "Обрабатывающий центр VMC855 HT", 1000000, "RUB", status="На склад", wh=(5, 0, 5), transit=(3, None, 3), prod=(1, None, 1))
    put(C, "Токарный станок CK6140 M", 150000, "CNY", wh=(1, 0, 1))
    put(D, "Пресс HP125", 200000, "CNY", mfr="Акция", wh=(1, None, 1))
    put(E, "Станок TCK50A", 300000, "CNY", mfr="В ремонте", wh=(1, None, 1))
    put(DUP, "Дубль X1", 1000, "RUB", wh=(1, None, 1))
    put(DUP, "Дубль X1 другой", 2000, "RUB", wh=(1, None, 1))
    put(None, "Без кода Z9", 5000, "RUB", wh=(1, None, 1))
    put(H, "Запчасть без цены")
    put(I, "Товар без валюты", 1000, None, wh=(1, None, 1))
    put(J, "Товар в тенге", 1000, "KZT", wh=(1, None, 1))
    put(K, "Нулевой остаток", 1000, "RUB", wh=(0, 0, 0))
    for row in extra:
        put(*row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


PRICE = make_price()


@pytest.fixture
def maihong(tmp_path):
    cbr = Cbr()
    service, store, site = make_service(tmp_path, FakeSite(CARDS, prices=PRICES), cbr=cbr)
    service.create_from_templates(1, "maihong")
    return service, store, site, cbr


def by_key(store, run_id):
    return {(r["row_key"], r["source_row"]): r for r in store.generic_rows(run_id, limit=100000) if r["row_key"]}


def row(store, run_id, key):
    found = [r for (k, _), r in by_key(store, run_id).items() if k == key]
    assert len(found) == 1, key
    return found[0]


def sheet(body: bytes, name: str):
    return list(openpyxl.load_workbook(io.BytesIO(body))[name].iter_rows(values_only=True))


# ----------------------------------------------------------------------------- the file: two-level header and stock

def test_two_level_header_tells_the_three_stocks_apart_and_skips_group_rows(maihong):
    service, store, _, _ = maihong
    run = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert run["status"] == "READY", run
    block = run["summary"]["blocks"][0]
    assert block["header_row"] == 2 and block["columns"]["article"] == "A" and block["columns"]["price"] == "F" and block["columns"]["currency"] == "G"
    assert (block["columns"]["wh_total"], block["columns"]["wh_reserved"], block["columns"]["wh_free"]) == ("H", "I", "J")
    assert (block["columns"]["transit_free"], block["columns"]["prod_free"]) == ("M", "P")
    keys = {k for k, _ in by_key(store, run["id"])}
    assert not any(k.startswith("1.") for k in keys) and run["summary"]["rows"] == 12     # section and totals rows are not products
    first = row(store, run["id"], A)["source_values"]
    assert (first["wh_total"], first["wh_reserved"], first["wh_free"]) == ("2", "1", "1")  # «2 всего / 1 в резерве / 1 доступно»
    third = row(store, run["id"], B)["source_values"]
    assert (third["wh_free"], third["transit_free"], third["prod_free"]) == ("5", "3", "1")  # three groups never added up
    assert row(store, run["id"], D)["source_values"]["mfr"] == "Акция"                      # «Акция» is not a key


def test_a_grouped_field_needs_its_group_title_above_the_header(maihong):
    service, store, _, _ = maihong
    flat = openpyxl.load_workbook(io.BytesIO(PRICE))
    ws = flat.active
    ws.unmerge_cells("H1:J1")
    ws["H1"] = None                                                                    # the title «Склад» is gone
    out = io.BytesIO()
    flat.save(out)
    run = service.upload_and_process("maihong", NAME, out.getvalue(), 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] in ("REQUIRED_HEADER_MISSING", "COLUMN_AMBIGUOUS"), run["blockers"]


def test_group_in_a_one_level_recipe_is_refused():
    spec = {**G.MAIHONG_RECIPE, "header": {"search_rows": 10}}
    with pytest.raises(R.RecipeError, match="двухуровневой"):
        R.validate_spec(spec)


# ----------------------------------------------------------------------------- the first file: nothing is linked yet

def test_first_file_every_priced_row_needs_a_link_and_nothing_reaches_the_import_file(maihong):
    service, store, site, _ = maihong
    run = service.upload_and_process("maihong", NAME, PRICE, 1)
    counters = run["summary"]["statuses"]
    assert counters["import_products"] == 0 and counters.get("UPDATE", 0) == 0
    a, b, c = (row(store, run["id"], k) for k in (A, B, C))
    for item in (a, b, c):
        assert item["status"] == "REVIEW" and item["reasons"] == ["LINK_REQUIRED"] and item["target_id"] is None
    assert a["values"]["_candidates"] == ["product:7001"] and a["values"]["_hint"] == "single"           # ARTNUMBER = ML6015XF
    assert b["values"]["_candidates"] == ["product:7002"]                                                # MODEL = VMC855
    assert sorted(c["values"]["_candidates"]) == ["product:7003", "product:7004"] and c["values"]["_hint"] == "many"
    d, e = row(store, run["id"], D), row(store, run["id"], E)
    assert d["reasons"] == ["LINK_REQUIRED"] and "PROMO" in d["warnings"] and d["values"]["_candidates"] == []
    assert e["status"] == "REVIEW" and e["reasons"] == ["IN_REPAIR"] and e["values"]["_candidates"] == []   # TCK50A belongs to another brand
    dup = [r for (k, _), r in by_key(store, run["id"]).items() if k == DUP]
    assert len(dup) == 2 and all(r["status"] == "REVIEW" and r["reasons"] == ["DUPLICATE_KEY_DIFFERENT"] for r in dup)
    empty = [r for r in store.generic_rows(run["id"], limit=1000) if "KEY_EMPTY" in r["reasons"]]
    assert len(empty) == 1 and empty[0]["status"] == "REVIEW"
    nothing = row(store, run["id"], H)
    assert nothing["status"] == "NO_PRICE" and "ZERO_STOCK" in nothing["warnings"] and "LINK_REQUIRED" not in nothing["reasons"]   # no price, no link needed
    assert counters["flag_LINK_REQUIRED"] == 7 and counters["flag_DUPLICATE_KEY_DIFFERENT"] == 2 and counters["flag_KEY_EMPTY"] == 1
    assert counters["flag_IN_REPAIR"] == 1 and counters["flag_PROMO"] == 1 and counters["hint_single"] == 2
    kda = service.store.run_files(run["id"])["kda"]
    products = sheet(service.storage.read(kda["storage_name"], kda["sha256"]), "Товары")
    assert len(products) == 1                                                                  # only the header: nothing is written for unlinked rows
    assert all(c in ("batch",) or c.endswith(".list") for c in site.calls)


def test_batch_confirmation_saves_single_hints_only_and_the_next_file_follows_the_links(maihong):
    service, store, _, cbr = maihong
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    asked = service.link_requests("maihong")
    assert {r["key"] for r in asked["rows"] if r["single"]} == {A, B} and {r["key"] for r in asked["rows"]} >= {A, B, C, D}
    result = service.confirm_hints("maihong", 1, first["id"], [A, B, C, D, "НЕТ-ТАКОГО", E])
    assert result["saved"] == 2 and sorted(result["skipped"]) == sorted([C, D, "НЕТ-ТАКОГО", E])       # two cards, no card, unknown, repair
    links = store.links(service.profile_row("maihong")["id"])
    assert {k: (v["target_kind"], v["target_id"]) for k, v in links.items()} == {A: ("product", 7001), B: ("product", 7002)}
    audit = [e for e in store.audit_events if e[1] == "PRICE_LINKS_CONFIRMED"] if isinstance(store.audit_events[0], tuple) else \
        [e for e in store.audit_events if e.get("action") == "PRICE_LINKS_CONFIRMED"]
    assert len(audit) == 1
    cbr.calls = 0
    run = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert run["status"] == "READY" and cbr.calls == 1                                         # one request for CNY, none for RUB
    a, b = row(store, run["id"], A), row(store, run["id"], B)
    assert a["status"] == "UPDATE" and a["target_id"] == 7001 and "LINKED_IN_SKU" in a["warnings"]
    assert a["values"]["_price_rub"] == "3938750" and a["values"]["_currency"] == "CNY" and a["source_values"]["price"] == "342500"   # 342 500 CNY × 11.5
    assert "PRICE_JUMP" in a["warnings"]                                                       # 3.9 mln against 2 mln on the site
    assert b["status"] == "UPDATE" and b["values"]["_price_rub"] == "1000000" and b["values"]["_currency"] == "RUB"
    assert run["fx"]["rates"][0]["currency"] == "CNY" and len(run["fx"]["rates"]) == 1
    kda = service.store.run_files(run["id"])["kda"]
    products = sheet(service.storage.read(kda["storage_name"], kda["sha256"]), "Товары")
    assert [(r[0], r[2], r[3]) for r in products[1:]] == [(7001, 3938750, "RUB"), (7002, 1000000, "RUB")]   # prices in RUB, never CNY
    report = service.store.run_files(run["id"])["report"]
    body = service.storage.read(report["storage_name"], report["sha256"])
    result_rows = sheet(body, "Результат")
    header = list(result_rows[0])
    mine = next(r for r in result_rows[1:] if r[header.index("Код")] == B)
    assert (mine[header.index("Склад: всего")], mine[header.index("Склад: в резерве")], mine[header.index("Склад: доступно")]) == (5, 0, 5)
    assert mine[header.index("В пути: доступно")] == 3 and mine[header.index("Производство: доступно")] == 1
    first_row = next(r for r in result_rows[1:] if r[header.index("Код")] == A)
    assert first_row[header.index("Валюта прайса")] == "CNY" and first_row[header.index("Цена в прайсе")] == 342500
    summary = dict(sheet(body, "Сводка")[1:])
    assert "CNY 11.5" in summary["Курс ЦБ"] and summary["Нужна связь"] == 5 and summary["Ремонт"] == 1


def test_currency_problems_and_zero_stock_are_separate_flags(maihong):
    service, store, _, _ = maihong
    service.upload_and_process("maihong", NAME, PRICE, 1)
    for code, target in ((I, 7006), (J, 7007), (K, 7008)):
        service.save_link("maihong", 1, code, "product", target)
    run = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert row(store, run["id"], I)["status"] == "REVIEW" and row(store, run["id"], I)["reasons"] == ["CURRENCY_MISSING"]
    assert row(store, run["id"], J)["status"] == "REVIEW" and row(store, run["id"], J)["reasons"] == ["CURRENCY_UNKNOWN"]
    zero = row(store, run["id"], K)
    assert zero["status"] == "UPDATE" and "ZERO_STOCK" in zero["warnings"]                    # no stock does not stop a price update
    assert run["summary"]["statuses"]["flag_ZERO_STOCK"] == 2                               # this row and the one without a price
    assert [(7008)] == [r["target_id"] for r in store.generic_rows(run["id"], limit=1000) if r["status"] == "UPDATE"]


def test_a_missing_cbr_rate_blocks_the_run_and_the_old_result_stays(tmp_path):
    cbr = Cbr()
    service, store, _ = make_service(tmp_path, FakeSite(CARDS, prices=PRICES), cbr=cbr)
    service.create_from_templates(1, "maihong")
    good = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert good["status"] == "READY"
    cbr.body = cbr_xml((("JPY", "100", "7,0000"),))
    bad = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert bad["status"] == "BLOCKED" and ("FX_RATE_MISSING", "CBR_CURRENCY_MISSING: CNY") in [tuple(b) for b in bad["blockers"]] or \
        bad["blockers"][0][0] == "FX_RATE_MISSING"
    assert service.store.last_with_status(service.profile_row("maihong")["id"], ("READY",), exclude_triggers=())["id"] == good["id"]


def test_a_link_to_a_card_of_another_brand_is_refused(maihong):
    service, store, _, _ = maihong
    service.upload_and_process("maihong", NAME, PRICE, 1)
    with pytest.raises(PriceWizardError, match="другому бренду"):
        service.save_link("maihong", 1, B, "product", 7005)                                  # TCK50A is not a Maihong card
    assert store.links(service.profile_row("maihong")["id"]) == {}


def test_a_link_whose_card_left_the_site_goes_to_review_not_deleted(maihong):
    service, store, site, _ = maihong
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    service.confirm_hints("maihong", 1, first["id"], [A])
    site.products[:] = [p for p in site.products if p["id"] != 7001]
    service.clock["now"] = NOW.replace(minute=30)
    run = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert row(store, run["id"], A)["reasons"] == ["LINK_BROKEN"] and row(store, run["id"], A)["status"] == "REVIEW"
    assert A in store.links(service.profile_row("maihong")["id"])                            # the link stays, a person decides


# ----------------------------------------------------------------------------- close hints and shared cards

LASERS = [card(7010, model="ML3015XF-3kW"), card(7011, model="ML3015XF-6kW"), card(7012, model="ML3015XF-1,5kW")]
LASER_ROWS = [("УТ000000020", "Станок лазерной резки ML3015XF 6000W", 252600, "CNY", None, None, (1, None, 1)),
              ("УТ000000021", "Станок лазерной резки ML3015XF 1500 Вт", 100000, "CNY", None, None, (1, None, 1)),
              ("УТ000000022", "Станок лазерной резки ML3015XF", 90000, "CNY", None, None, (1, None, 1))]   # no power: three variants


def laser_service(tmp_path, extra):
    service, store, site = make_service(tmp_path, FakeSite(CARDS + LASERS, prices=PRICES), cbr=Cbr())
    service.create_from_templates(1, "maihong")
    return service, store, make_price(extra)


def test_close_hint_picks_the_power_variant_but_is_never_preselected(tmp_path):
    rows = [(code, name, price, cur, mfr, status, wh) for code, name, price, cur, mfr, status, wh in LASER_ROWS]
    service, store, body = laser_service(tmp_path, [(c, n, p, cur, m, s, w) for c, n, p, cur, m, s, w in rows])
    run = service.upload_and_process("maihong", NAME, body, 1)
    six, small, none = (row(store, run["id"], k) for k in ("УТ000000020", "УТ000000021", "УТ000000022"))
    assert six["values"]["_candidates"] == ["product:7011"] and six["values"]["_hint"] == "close"          # 6000W -> «-6kW»
    assert small["values"]["_candidates"] == ["product:7012"] and small["values"]["_hint"] == "close"      # 1500 Вт -> «-1,5kW»
    assert len(none["values"]["_candidates"]) == 3 and none["values"]["_hint"] == "many"                  # without power it stays open
    assert run["summary"]["statuses"]["hint_close"] == 2
    asked = {r["key"]: r for r in service.link_requests("maihong")["rows"]}
    assert asked["УТ000000020"]["single"] and asked["УТ000000020"]["hint"] == "close" and not asked["УТ000000022"]["single"]
    assert service.confirm_hints("maihong", 1, run["id"], ["УТ000000020"])["saved"] == 1                  # a person ticked it


def test_exact_model_wins_over_a_close_one(tmp_path):
    service, store, body = laser_service(tmp_path, [("УТ000000030", "Центр VMC855 6000W", 1000, "RUB", None, None, (1, None, 1))])
    run = service.upload_and_process("maihong", NAME, body, 1)
    assert row(store, run["id"], "УТ000000030")["values"]["_hint"] == "single"


def test_codes_linked_after_the_run_are_not_listed_again_and_not_shared_with_themselves(maihong):
    service, store, _, _ = maihong
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    assert service.confirm_hints("maihong", 1, first["id"], [A, B])["saved"] == 2
    again = {r["key"]: r for r in service.link_requests("maihong", first["id"])["rows"]}              # the old run, opened after the confirmation
    assert A not in again and B not in again and C in again and not any(r["shared"] for r in again.values())
    assert service.confirm_hints("maihong", 1, first["id"], [A, B]) == {"saved": 0, "skipped": [A, B]}  # nothing is saved twice


def test_two_codes_asking_for_one_card_are_never_confirmed_in_a_batch(tmp_path):
    service, store, body = laser_service(tmp_path, [("УТ000000040", "Обрабатывающий центр VMC855 DF", 1100000, "RUB", None, None, (1, None, 1))])
    run = service.upload_and_process("maihong", NAME, body, 1)                                              # B and the new row both hint card 7002
    asked = {r["key"]: r for r in service.link_requests("maihong")["rows"]}
    assert asked[B]["shared"] and asked["УТ000000040"]["shared"] and not asked[B]["single"] and not asked["УТ000000040"]["single"]
    assert service.confirm_hints("maihong", 1, run["id"], [B, "УТ000000040"]) == {"saved": 0, "skipped": [B, "УТ000000040"]}
    assert service.store.links(service.profile_row("maihong")["id"]) == {}


def test_variants_with_different_prices_on_one_card_go_to_review_and_equal_prices_write_once(tmp_path):
    extra = [("УТ000000050", "Вариант 1", 1000, "RUB", None, None, (1, None, 1)), ("УТ000000051", "Вариант 2", 2000, "RUB", None, None, (1, None, 1)),
             ("УТ000000052", "Вариант 3", 2000, "RUB", None, None, (1, None, 1)), ("УТ000000053", "Вариант 4", 2000, "RUB", None, None, (1, None, 1))]
    service, store, body = laser_service(tmp_path, extra)
    service.upload_and_process("maihong", NAME, body, 1)
    for code in ("УТ000000050", "УТ000000051"):
        service.save_link("maihong", 1, code, "product", 7006)                                              # one card, 1000 and 2000
    for code in ("УТ000000052", "УТ000000053"):
        service.save_link("maihong", 1, code, "product", 7007)                                              # one card, 2000 twice
    run = service.upload_and_process("maihong", NAME, body, 1)
    one, two = row(store, run["id"], "УТ000000050"), row(store, run["id"], "УТ000000051")
    assert one["status"] == two["status"] == "REVIEW" and one["reasons"] == two["reasons"] == ["TARGET_SHARED"]
    first, second = row(store, run["id"], "УТ000000052"), row(store, run["id"], "УТ000000053")
    assert first["status"] == "UPDATE" and second["status"] == "NO_CHANGE" and "SHARED_TARGET_SAME_PRICE" in second["warnings"]
    kda = service.store.run_files(run["id"])["kda"]
    lines = sheet(service.storage.read(kda["storage_name"], kda["sha256"]), "Товары")[1:]
    assert [r[0] for r in lines].count(7006) == 0 and [r[0] for r in lines].count(7007) == 1                # never two prices for one card


# ----------------------------------------------------------------------------- removing a link

def test_removing_a_link_frees_a_shared_card_and_keeps_the_history(tmp_path):
    extra = [("УТ000000050", "Вариант 1", 1000, "RUB", None, None, (1, None, 1)), ("УТ000000051", "Вариант 2", 2000, "RUB", None, None, (1, None, 1))]
    service, store, body = laser_service(tmp_path, extra)
    service.upload_and_process("maihong", NAME, body, 1)
    for code in ("УТ000000050", "УТ000000051"):
        service.save_link("maihong", 1, code, "product", 7006)
    shared = service.upload_and_process("maihong", NAME, body, 1)
    assert row(store, shared["id"], "УТ000000050")["reasons"] == ["TARGET_SHARED"]
    saved = {l["key"]: l for l in service.link_requests("maihong")["saved"]}
    assert saved["УТ000000050"]["id"] == 7006 and saved["УТ000000050"]["known"] and saved["УТ000000050"]["active"]
    service.remove_link("maihong", 1, "УТ000000050")
    assert "УТ000000050" not in store.links(service.profile_row("maihong")["id"])
    assert [l["active"] for l in store.links_list if l["code"] == "УТ000000050"] == [False]          # the row stays as history
    assert any(e for e in store.audit_events if "PRICE_LINK_REMOVED" in repr(e))
    after = service.upload_and_process("maihong", NAME, body, 1)
    assert row(store, after["id"], "УТ000000051")["status"] == "UPDATE"                                # the other code writes its price
    assert row(store, after["id"], "УТ000000050")["reasons"] == ["LINK_REQUIRED"]                      # the removed one asks for a link again
    with pytest.raises(PriceWizardError, match="связи нет"):
        service.remove_link("maihong", 1, "УТ000000050")
    with pytest.raises(PriceWizardError, match="связи нет"):
        service.remove_link("maihong", 1, "")


def test_a_link_can_be_removed_in_the_browser_but_not_by_an_operator(tmp_path, monkeypatch):
    client, service, store = make_client(tmp_path, monkeypatch)
    service.create_from_templates(1, "maihong")
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    service.confirm_hints("maihong", 1, first["id"], [A, B])
    page = client.get(f"/prices/maihong/links?run={first['id']}")
    assert "Сохранённые связи: 2" in page.text and "Снять связь" in page.text
    assert post(client, "/prices/maihong/links/remove", key="НЕТ-ТАКОЙ").status_code == 400
    done = post(client, "/prices/maihong/links/remove", key=A)
    assert done.status_code == 303 and done.headers["location"].endswith("removed=1")
    assert set(store.links(service.profile_row("maihong")["id"])) == {B}
    assert "Связь снята" in client.get("/prices/maihong/links?removed=1").text
    op, op_service, op_store = make_client(tmp_path / "op", monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    op_service.create_from_templates(1, "maihong")
    run = op_service.upload_and_process("maihong", NAME, PRICE, 1)
    op_service.confirm_hints("maihong", 1, run["id"], [A])
    assert "Снять связь" not in op.get(f"/prices/maihong/links?run={run['id']}").text
    assert op.post("/prices/maihong/links/remove", data={"csrf_token": token(op), "key": A}, follow_redirects=False).status_code == 403
    assert A in op_store.links(op_service.profile_row("maihong")["id"])
    assert request_permission("/prices/maihong/links/remove", "POST") == "prices.manage"


# ----------------------------------------------------------------------------- profile data

def test_maihong_profile_is_data_and_does_not_touch_the_other_profiles():
    profile, recipe = maihong_profiles()[0]
    assert recipe is None and profile.link_mode and profile.currency_field == "currency" and profile.match_ready
    assert profile.property_ids() == {1090, 1140, 1156}
    assert GenericProfile.from_dict(profile.as_dict()).digest() == profile.digest()
    for jet, _ in jet_profiles():                                                           # the optional keys are absent: stored JET digests stay the same
        assert "row_rules" not in jet.as_dict() and "mode" not in jet.match and "currency_field" not in jet.price
    assert load_profile(KAMI_PROFILE.as_dict()).__class__.__name__ == "PriceProfile"


@pytest.mark.parametrize("change", [
    {"match": {"scope": "product", "brand": None, "conditions": [], "control": None, "mode": "link"}},
    {"match": {"scope": "product", "brand": {"property_id": 1140, "value": "1"}, "conditions": [], "control": None, "mode": "other"}},
    {"price": {"currency": "RUB", "catalog_group_id": 1, "rounding_step": "1", "currency_field": "nope"}},
    {"row_rules": {"flags": [{"field": "mfr", "equals": ["x"], "reason": "SCRIPT", "action": "review"}]}},
    {"row_rules": {"flags": [{"field": "mfr", "equals": ["x"], "reason": "PROMO", "action": "delete"}]}},
    {"row_rules": {"flags": [{"field": "nope", "equals": ["x"], "reason": "PROMO", "action": "warn"}]}},
    {"row_rules": {"zero_stock_field": "mfr"}},
    {"row_rules": {"evil": 1}},
])
def test_bad_link_mode_settings_are_rejected(change):
    profile, _ = maihong_profiles()[0]
    with pytest.raises(ValueError):
        profile.with_changes(**change)


def test_template_creation_is_idempotent_and_manual(maihong):
    service, store, _, _ = maihong
    again = service.create_from_templates(1, "maihong")
    assert len(store.profiles()) == 1 and again[0]["code"] == "maihong" and again[0]["source_kind"] == "manual"
    assert service.store.brands()[0]["display_name"] == "Майхонг"
    with pytest.raises(PriceWizardError):
        service.create_from_templates(1, "nope")


# ----------------------------------------------------------------------------- web

def make_client(tmp_path, monkeypatch, *, role="ADMIN", permissions=None):
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    service, store, site = make_service(tmp_path, FakeSite(CARDS, prices=PRICES), cbr=Cbr())
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": role, "is_active": True, "password_hash": hash_password(PASSWORD)}
    if permissions is not None:
        user["permissions"] = permissions
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-price-maihong-session-secret-long-enough", price_list_service=service)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client, service, store


def token(client) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/prices").text).group(1)


def post(client, path, **data):
    return client.post(path, data={"csrf_token": token(client), **data}, follow_redirects=False)


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_browser_flow_template_upload_hints_and_batch_confirmation(tmp_path, monkeypatch):
    client, service, store = make_client(tmp_path, monkeypatch)
    made = post(client, "/prices/templates/maihong")
    assert made.status_code == 303 and made.headers["location"].startswith("/prices/maihong/step/2")
    assert "Майхонг" in client.get("/prices/new").text
    up = client.post("/prices/maihong/upload", data={"csrf_token": token(client), "wizard": "1"}, files={"file": (NAME, PRICE, XLSX)}, follow_redirects=False)
    assert up.status_code == 303
    assert post(client, "/prices/catalog/refresh", code="maihong").status_code == 303
    tested = post(client, "/prices/maihong/test")
    assert tested.status_code == 303
    run_id = int(re.search(r"run=(\d+)|runs/(\d+)", tested.headers["location"]).group(1) or re.search(r"runs/(\d+)", tested.headers["location"]).group(2))
    page = client.get(f"/prices/maihong/step/5?run={run_id}")
    assert page.status_code == 200 and "Нужна связь" in page.text and "Склад всего" not in page.text and "доступно" in page.text
    assert f"/prices/maihong/links?run={run_id}" in page.text and "PROVERKA" not in page.text.replace("PROVERKA_", "")
    links = client.get(f"/prices/maihong/links?run={run_id}")
    assert links.status_code == 200 and "Подтвердить отмеченные связи" in links.text and "подсказка неоднозначна" in links.text and "7001" in links.text
    picks = {name: value for name, value in re.findall(r'name="(pick_\d+)" value="([^"]+)"', links.text)}
    assert sorted(picks.values()) == sorted([A, B])                                         # only single hints carry a checkbox
    saved = post(client, "/prices/maihong/links/confirm", run_id=str(run_id), **picks)
    assert saved.status_code == 303 and "saved=2" in saved.headers["location"]
    assert len(store.links_list) == 2
    refused = post(client, "/prices/maihong/links/confirm", run_id=str(run_id))
    assert refused.status_code == 400                                                       # nothing chosen
    assert post(client, "/prices/maihong/links/confirm", run_id="abc").status_code == 400
    assert post(client, "/prices/maihong/links/confirm", run_id="999", pick_1=A).status_code == 400   # a run of nobody


def test_the_browser_cannot_name_a_target_for_a_batch_link(tmp_path, monkeypatch):
    client, service, store = make_client(tmp_path, monkeypatch)
    service.create_from_templates(1, "maihong")
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    post(client, "/prices/maihong/links/confirm", run_id=str(first["id"]), pick_1=A, target_id="7005", kind="product")
    assert [(l["code"], l["target_id"]) for l in store.links_list] == [(A, 7001)]           # the card comes from the stored run


def test_operator_with_process_only_cannot_confirm_links_or_create_the_template(tmp_path, monkeypatch):
    client, service, store = make_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    service.create_from_templates(1, "maihong")
    first = service.upload_and_process("maihong", NAME, PRICE, 1)
    page = client.get(f"/prices/maihong/links?run={first['id']}")
    assert page.status_code == 200 and "Подтвердить отмеченные связи" not in page.text and "prices.manage" in page.text
    for path, data in (("/prices/maihong/links/confirm", {"run_id": str(first["id"]), "pick_1": A}), ("/prices/templates/maihong", {})):
        response = client.post(path, data={"csrf_token": token(client), **data}, follow_redirects=False)
        assert response.status_code == 403, path
    assert store.links_list == []
    assert request_permission("/prices/maihong/links/confirm", "POST") == "prices.manage"
    assert request_permission("/prices/templates/maihong", "POST") == "prices.manage"
    assert request_permission("/prices/maihong/links", "GET") == "prices.read"


def test_the_link_page_exists_only_for_profiles_with_links(tmp_path, monkeypatch):
    client, service, _ = make_client(tmp_path, monkeypatch)
    service.create_from_templates(1, "jet")
    assert client.get("/prices/jet-derevo/links").status_code == 404
    assert client.get("/prices/kami-main/links").status_code == 404
