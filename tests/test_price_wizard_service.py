"""Price wizard service on synthetic JET-shaped files: profiles, recipes, matching, outputs (ТЗ V2 §3, §5)."""
from __future__ import annotations

import io
import json
from datetime import timedelta

import openpyxl
import pytest

from price_wizard_support import FIX, NOW, FakeSite, make_service, product
from universal_supplier.price_lists.fetch import FetchError
from universal_supplier.price_lists.generic import JET_METAL_RECIPE, GenericProfile, load_profile
from universal_supplier.price_lists.generic_service import PriceWizardError
from universal_supplier.price_lists.profile import KAMI_PROFILE

DEREVO = (FIX / "jet_derevo_small.xls").read_bytes()
METALL = (FIX / "jet_metall_small.xls").read_bytes()
DEREVO_NAME, METALL_NAME = "ПРАЙС JET дерево 01.11.2026.xls", "ПРАЙС JET по металлу руб 01.09.26..xls"
FOLDER = {DEREVO_NAME: DEREVO, METALL_NAME: METALL}


def sheet_rows(body: bytes, name: str):
    return list(openpyxl.load_workbook(io.BytesIO(body))[name].iter_rows(values_only=True))


def rows_by_key(store, run_id):
    return {(r["row_key"], r["source_row"]): r for r in store.generic_rows(run_id, limit=100000) if r["row_key"]}


def activated_metal(service, user=1):
    """Admin flow for the Metal profile: draft recipe -> test on the file -> apply."""
    service.upload_and_process("jet-metall", METALL_NAME, METALL, user)         # blocked: six headers need the recipe
    draft = service.store.draft_recipe(service.profile_row("jet-metall")["id"])
    service.test_recipe("jet-metall", user, draft["id"])
    return service.apply_recipe("jet-metall", user, draft["id"])


@pytest.fixture
def jet(tmp_path):
    service, store, site = make_service(tmp_path, yandex=dict(FOLDER))
    service.create_from_templates(1)
    return service, store, site


def test_templates_create_two_draft_profiles_and_the_metal_recipe_draft(jet):
    service, store, _ = jet
    rows = {r["code"]: r for r in store.profiles()}
    assert set(rows) == {"jet-derevo", "jet-metall"} and rows["jet-derevo"]["brand_name"] == "JET"
    assert rows["jet-derevo"]["source_kind"] == "yandex_disk" and rows["jet-derevo"]["supplier_id"] is None
    wood = load_profile(rows["jet-derevo"]["config"])
    assert wood.draft and wood.conditions[0]["property_code"] == "ARTNUMBER" and wood.match["control"]["property_code"] == "ARTIKUL_ITA_SPB"
    assert wood.match["brand"]["value"] == "16857"
    metal_recipes = store.recipes(rows["jet-metall"]["id"])
    assert [r["state"] for r in metal_recipes] == ["DRAFT"] and store.active_recipe(rows["jet-metall"]["id"]) is None
    assert service.create_from_templates(1)[0]["code"] == "jet-derevo" and len(store.profiles()) == 2   # idempotent


def test_wood_file_matches_by_artnumber_with_control_and_reports_statuses(jet):
    service, store, site = jet
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert run["status"] == "READY", run
    rows = rows_by_key(store, run["id"])
    st = lambda key, row: rows[(key, row)]["status"]
    assert st("JR043", 12) == "UPDATE" and rows[("JR043", 12)]["target_id"] == 1001
    assert st("JR099", 13) == "NOT_FOUND"                                                    # new code, not on the site
    assert st("10000910SM", 15) == "REVIEW" and "CONTROL_MISMATCH" in rows[("10000910SM", 15)]["reasons"]
    assert st("10000910ST", 16) == "NO_CHANGE"
    assert rows[("10000811", 18)]["target_id"] == 2003 and "ARTICLE_WAS_NUMBER" in rows[("10000811", 18)]["warnings"]
    triple = rows[("50000846T", 19)]
    assert triple["status"] == "REVIEW" and "SITE_KEY_NOT_UNIQUE" in triple["reasons"]
    assert sorted(triple["values"]["_candidates"]) == ["product:3001", "product:3002", "product:3003"]   # inactive card counted
    assert st("SL150.2260.100G", 20) == "NOT_FOUND"                                          # exists only under another brand
    counters = run["summary"]["statuses"]
    assert counters["group_matched"] == 3 and counters["import_products"] == 2   # JR043 (price differs) and 10000811 (site has no price)


def test_import_file_has_the_fixed_layout_and_is_marked_for_review(jet):
    service, store, _ = jet
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    name, body = service.file(run["id"], "kda")
    assert name == "PROVERKA_JET_Дерево_2026-12-17_run1.xlsx"                                # draft profile: «На проверку»
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book.sheetnames == ["Товары", "ТП", "Внимание"]
    assert sheet_rows(body, "Товары")[0] == ("ID элемента", "Артикул в прайсе", "Цена BASE", "Валюта BASE")
    assert sheet_rows(body, "Товары")[1:] == [(1001, "JR043", 250000, "RUB"), (2003, "10000811", 41000, "RUB")]
    report_name, report = service.file(run["id"], "report")
    assert report_name == "JET_Дерево_otchet_2026-12-17_run1.xlsx"
    assert {"Сводка", "Результат", "На проверку", "Не найдено", "Нет в прайсе", "Исключено"} <= set(openpyxl.load_workbook(io.BytesIO(report)).sheetnames)
    summary = dict(sheet_rows(report, "Сводка")[1:])
    assert "На проверку" in summary["Файл для импорта"]
    assert "снимок" in summary["Снимок сайта"] and "возраст" in summary["Снимок сайта"]


def test_confirmed_profile_drops_the_proverka_prefix(jet):
    service, store, _ = jet
    service.update_generic("jet-derevo", 1, "KDA профили созданы", draft=False, kda_profiles_confirmed=True,
                           kda_product_profile_id=11, kda_offer_profile_id=12)
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    name, body = service.file(run["id"], "kda")
    assert name == "JET_Дерево_2026-12-17_run1.xlsx" and openpyxl.load_workbook(io.BytesIO(body)).sheetnames == ["Товары", "ТП"]


def test_metal_needs_the_recipe_and_a_broken_header_keeps_the_previous_result(jet):
    service, store, _ = jet
    first = service.upload_and_process("jet-metall", METALL_NAME, METALL, 1)
    assert first["status"] == "BLOCKED" and first["blockers"][0][0] == "HEADER_REPEATED" and "строка 38" in first["blockers"][0][1]
    draft = store.draft_recipe(service.profile_row("jet-metall")["id"])
    with pytest.raises(PriceWizardError):                       # an untested version cannot be applied
        service.apply_recipe("jet-metall", 1, draft["id"])
    tested = service.test_recipe("jet-metall", 1, draft["id"])
    assert tested["status"] == "READY" and tested["trigger"] == "test" and tested["summary"]["stage"] == "recipe_test"
    assert [b["header_row"] for b in tested["summary"]["blocks"]] == [12, 38, 52, 60, 101, 132]
    assert tested["summary"]["blocks"][1]["by_position"] == ["price"]
    service.apply_recipe("jet-metall", 1, draft["id"])
    good = service.upload_and_process("jet-metall", METALL_NAME, METALL, 1)
    assert good["status"] == "READY"
    # the supplier breaks the header: no new result, the previous READY stays and is visible
    broken = METALL.replace("Артикул".encode("utf-16-le"), "Кодовое".encode("utf-16-le"))   # same length: the header row is not found
    bad = service.upload_and_process("jet-metall", METALL_NAME, broken, 1)
    assert bad["status"] == "BLOCKED"
    overview = service.overview("jet-metall")
    assert overview["last_ready"]["id"] == good["id"] and overview["latest"]["id"] == bad["id"]
    assert not any(k == "kda" for k in store.run_files(bad["id"]))


def test_metal_rows_duplicates_and_separate_variants(jet):
    service, store, _ = jet
    activated_metal(service)
    run = service.upload_and_process("jet-metall", METALL_NAME, METALL, 1)
    rows = rows_by_key(store, run["id"])
    dup = [rows[("JRM2001M", 40)], rows[("JRM2001M", 133)]]
    assert all(r["status"] == "REVIEW" and "DUPLICATE_KEY_DIFFERENT" in r["reasons"] and "NOT_FOUND_ON_SITE" in r["reasons"] for r in dup)
    assert dup[0]["values"]["_dups"] == ["Лист1:40", "Лист1:133"] and dup[0]["values"]["price"] == "52000" and dup[1]["values"]["price"] == "53000"
    m, t = rows[("JRM80712M", 14)], rows[("JRM80712T", 15)]
    assert (m["target_id"], t["target_id"]) == (118575, 118567) and m["row_key"] != t["row_key"]
    assert m["status"] == "UPDATE" and t["status"] == "NO_CHANGE"
    assert rows[("321442", 59)]["warnings"] == ["ARTICLE_WAS_NUMBER"] and rows[("50000080M", 41)]["target_id"] == 5004   # trailing space trimmed
    body = service.file(run["id"], "kda")[1]
    assert (118575, "JRM80712M", 170000, "RUB") in sheet_rows(body, "Товары")
    assert not any(r[1] == "JRM2001M" for r in sheet_rows(body, "Товары"))                     # review rows never reach the import file
    metal_name = service.file(run["id"], "kda")[0]
    assert metal_name.startswith("PROVERKA_JET_Металл_")


def test_two_profiles_two_files_and_not_in_price_uses_both(jet):
    service, store, _ = jet
    activated_metal(service)
    metal = service.upload_and_process("jet-metall", METALL_NAME, METALL, 1)
    wood = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    wood_kda, metal_kda = (sheet_rows(service.file(r["id"], "kda")[1], "Товары") for r in (wood, metal))
    assert {r[1] for r in wood_kda[1:]}.isdisjoint({r[1] for r in metal_kda[1:]}) and wood_kda != metal_kda   # two separate workbooks
    gone = {r["target_id"] for r in store.generic_rows(wood["id"], "NOT_IN_PRICE")}
    assert 9001 in gone                                                    # a Jet card in no price list
    assert not gone & {118575, 118567, 5001, 5002, 5003, 5004, 5005}       # the Metal list covers these: not «Нет в прайсе» of Wood
    assert "Металл" in wood["summary"]["sibling_note"]
    assert 9100 not in gone and 4001 not in gone                           # other brands are out of scope


def test_wood_not_in_price_lists_metal_items_when_metal_has_no_successful_run(jet):
    service, store, _ = jet
    wood = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    gone = {r["target_id"] for r in store.generic_rows(wood["id"], "NOT_IN_PRICE")}
    assert 118575 in gone and "нет успешного запуска" in wood["summary"]["sibling_note"]


def test_cloud_and_manual_give_the_same_result_and_one_failure_does_not_block_the_other(jet, tmp_path):
    service, store, _ = jet
    activated_metal(service)
    cloud = {c: service.fetch_and_process(c, 1) for c in ("jet-metall", "jet-derevo")}
    manual = {"jet-metall": service.upload_and_process("jet-metall", METALL_NAME, METALL, 1),
              "jet-derevo": service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)}
    for code in cloud:
        assert cloud[code]["status"] == manual[code]["status"] == "READY"
        assert cloud[code]["kda_content_sha256"] == manual[code]["kda_content_sha256"]
        without_info = lambda run: {k: v for k, v in run["summary"]["statuses"].items() if "NOT_IN_PRICE" not in k.upper()}   # depends on run order
        assert without_info(cloud[code]) == without_info(manual[code])
        assert cloud[code]["trigger"] == "yandex_fetch" and manual[code]["trigger"] == "upload"
    assert cloud["jet-derevo"]["summary"]["cloud"]["chosen"] == DEREVO_NAME
    # Metal cannot be downloaded: Wood still works
    other, ostore, _ = make_service(tmp_path / "b", yandex={DEREVO_NAME: DEREVO, METALL_NAME: FetchError("YANDEX_HTTP_ERROR", "500")})
    other.create_from_templates(1)
    metal = other.fetch_and_process("jet-metall", 1)
    wood = other.fetch_and_process("jet-derevo", 1)
    assert metal["status"] == "FETCH_FAILED" and metal["error_code"] == "YANDEX_HTTP_ERROR" and wood["status"] == "READY"


def test_cloud_folder_without_a_matching_file_is_a_clear_fetch_error(tmp_path):
    service, store, _ = make_service(tmp_path, yandex={"Другой прайс.xls": DEREVO})
    service.create_from_templates(1)
    run = service.fetch_and_process("jet-derevo", 1)
    assert run["status"] == "FETCH_FAILED" and run["error_code"] == "YANDEX_FILE_NOT_FOUND" and "вручную" in run["error_detail"]


def test_later_price_date_wins_among_two_matching_files(tmp_path):
    folder = {"ПРАЙС JET дерево 01.06.2026.xls": b"old", DEREVO_NAME: DEREVO}
    service, store, _ = make_service(tmp_path, yandex=folder)
    service.create_from_templates(1)
    run = service.fetch_and_process("jet-derevo", 1)
    assert run["summary"]["cloud"]["chosen"] == DEREVO_NAME and len(run["summary"]["cloud"]["candidates"]) == 2


def test_the_site_is_only_read_never_written(jet):
    service, store, site = jet
    activated_metal(service)
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert set(site.calls) <= {"batch", "catalog.product.list", "catalog.product.offer.list", "catalog.productProperty.list", "catalog.price.list"}
    assert all(c.endswith(".list") or c == "batch" for c in site.calls)


def test_snapshot_is_shared_and_its_age_limits(jet):
    service, store, site = jet
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    reads = site.calls.count("catalog.productProperty.list")
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)                  # 0 minutes old: reused
    assert site.calls.count("catalog.productProperty.list") == reads
    service.clock["now"] = NOW + timedelta(minutes=20)                                # older than 15 minutes: a run for a file reads again
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert site.calls.count("catalog.productProperty.list") == reads * 2 and run["summary"]["snapshot"]["age_seconds"] == 0
    service.clock["now"] = NOW + timedelta(minutes=40)
    test = service.test_run("jet-derevo", 1)                                          # a check accepts up to 60 minutes
    assert site.calls.count("catalog.productProperty.list") == reads * 2 and test["summary"]["snapshot"]["age_seconds"] == 20 * 60
    service.clock["now"] = NOW + timedelta(minutes=120)
    service.test_run("jet-derevo", 1)
    assert site.calls.count("catalog.productProperty.list") == reads * 3


def test_site_unavailable_blocks_but_parses(tmp_path):
    service, store, site = make_service(tmp_path)
    service.create_from_templates(1)
    service.catalog_reader_factory = lambda: None
    service.snapshots.reader_factory = lambda: None
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] == "SITE_SOURCE_NOT_CONFIGURED" and run["summary"]["rows"] == 8


def test_profile_without_match_settings_is_blocked_with_the_reason(tmp_path):
    service, store, _ = make_service(tmp_path)
    brand, _ = service.create_brand(1, "Тестовый бренд")
    row = service.create_profile(1, brand["id"], "Тест · Прайс")
    run = service.upload_and_process(row["code"], "price.xls", DEREVO, 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] == "MATCH_NOT_CONFIGURED" and run["summary"]["stage"] == "parsed"
    assert run["summary"]["preview"][0]["cells"] and run["summary"]["blocks"][0]["header_row"] == 9


def test_recipe_versions_history_rollback_and_isolation(jet):
    service, store, _ = jet
    activated_metal(service)
    pid = service.profile_row("jet-metall")["id"]
    wood_pid = service.profile_row("jet-derevo")["id"]
    assert store.active_recipe(wood_pid) is None                                      # Wood is untouched
    state = service.recipe_state("jet-metall")
    assert state["active"]["version"] == 1 and state["active"]["state"] == "ACTIVE"
    changed = json.loads(json.dumps(JET_METAL_RECIPE))
    changed["fields"]["name"]["label"] = "Модель"
    draft = service.save_recipe_draft("jet-metall", 1, json.dumps(changed, ensure_ascii=False))
    assert draft["version"] == 2 and service.recipe_state("jet-metall")["active"]["version"] == 1   # draft does not change the active one
    service.test_recipe("jet-metall", 1, draft["id"])
    service.apply_recipe("jet-metall", 1, draft["id"])
    assert service.recipe_state("jet-metall")["active"]["version"] == 2
    service.apply_recipe("jet-metall", 1, state["active"]["id"])                       # rollback to v1 without touching the source or links
    assert service.recipe_state("jet-metall")["active"]["version"] == 1
    service.disable_recipe("jet-metall", 1)
    assert store.active_recipe(pid) is None
    assert [e[1] for e in store.audit_events if e[1].startswith("PRICE_RECIPE")].count("PRICE_RECIPE_APPLIED") == 3
    with pytest.raises(PriceWizardError):
        service.save_recipe_draft("jet-metall", 1, '{"schema":"price-recipe/1","fields":{},"run":"rm -rf /"}')


def test_recipe_is_data_not_code(jet):
    service, store, _ = jet
    evil = {**JET_METAL_RECIPE, "eval": "__import__('os').system('true')"}
    with pytest.raises(PriceWizardError) as error:
        service.save_recipe_draft("jet-metall", 1, json.dumps(evil))
    assert "неизвестные ключи" in str(error.value)


def test_links_are_kept_in_sku_and_a_broken_link_goes_to_review(jet):
    service, store, site = jet
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)                   # loads the snapshot
    service.save_link("jet-derevo", 1, "JR099", "product", 5001)
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    row = rows_by_key(store, run["id"])[("JR099", 13)]
    assert row["status"] == "UPDATE" and row["target_id"] == 5001 and "LINKED_IN_SKU" in row["warnings"]
    with pytest.raises(PriceWizardError):
        service.save_link("jet-derevo", 1, "JR099", "product", 424242)                 # not in the snapshot
    with pytest.raises(PriceWizardError):
        service.save_link("jet-derevo", 1, "JR099", "product", 3003)                   # inactive
    site.products[:] = [p for p in site.products if p["id"] != 5001]                   # the card disappears from the site
    service.clock["now"] = NOW + timedelta(minutes=20)
    gone = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert rows_by_key(store, gone["id"])[("JR099", 13)]["status"] == "REVIEW"
    assert "LINK_BROKEN" in rows_by_key(store, gone["id"])[("JR099", 13)]["reasons"]
    assert all(c in ("batch",) or c.endswith(".list") for c in site.calls)


def test_site_currency_other_than_rub_blocks_the_run(tmp_path):
    site = FakeSite(prices={1001: ("2500", "USD")})
    service, store, _ = make_service(tmp_path, site)
    service.create_from_templates(1)
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] == "SITE_CURRENCY_NOT_RUB"
    assert "kda" not in store.run_files(run["id"]) and "report" in store.run_files(run["id"])


def test_brand_duplicates_are_found_by_normalized_name(tmp_path):
    service, store, _ = make_service(tmp_path)
    brand, created = service.create_brand(1, "JET")
    assert created
    same, created_again = service.create_brand(1, "  jet ")
    assert not created_again and same["id"] == brand["id"]
    mixed, created_mixed = service.create_brand(1, "JЕТ")                              # Cyrillic Е inside a Latin word
    assert not created_mixed and mixed["id"] == brand["id"]
    assert service.brand_check("Майхонг")["existing"] is None
    with pytest.raises(PriceWizardError):
        service.brand_check("   ")
    assert len(store.brands()) == 1


def test_duplicate_profile_copies_settings_but_not_rules_links_or_activation(jet):
    service, store, _ = jet
    activated_metal(service)
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    service.save_link("jet-metall", 1, "JRM2001M", "product", 5001)
    copy = service.duplicate_profile(1, "jet-metall", "JET · Металл (копия)")
    assert copy["code"] == "jet-metall-kopiya" and copy["brand_id"] == service.profile_row("jet-metall")["brand_id"]
    cid = copy["id"]
    assert store.active_recipe(cid) is None and store.draft_recipe(cid)["body"] == store.recipes(service.profile_row("jet-metall")["id"])[0]["body"]
    assert store.links(cid) == {} and load_profile(copy["config"]).draft and load_profile(copy["config"]).conditions
    assert store.runs(cid) == []


def test_assign_two_uploaded_files_to_profiles_by_words(jet):
    service, store, _ = jet
    brand_id = service.profile_row("jet-derevo")["brand_id"]
    out = service.assign_files(1, brand_id, [(DEREVO_NAME, DEREVO), ("Что-то.xls", DEREVO)])
    assert out[0]["code"] == "jet-derevo" and out[0]["run"]["status"] == "READY"
    assert "Не удалось выбрать профиль" in out[1]["error"]


def test_kami_profile_row_is_not_changed_by_the_wizard_store(tmp_path):
    from universal_supplier.price_lists.store import InMemoryPriceListStore
    store = InMemoryPriceListStore()
    store.ensure_profile(KAMI_PROFILE, "google_sheets", "x")
    row = store.profile("kami-main")
    assert row["brand_id"] is None and row["supplier_code"] == "kami" and load_profile(row["config"]) == KAMI_PROFILE


def test_report_follows_the_column_order_but_the_import_file_stays_fixed(jet):
    service, store, _ = jet
    service.update_generic("jet-derevo", 1, "порядок колонок", columns={"order": [
        {"key": "price", "label": "Цена в прайсе JET"}, {"key": "article", "label": "Код"}, {"key": "name", "label": "Название", "hidden": True}]},
        export={"fields": ["price"]})
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    report = service.file(run["id"], "report")[1]
    header = sheet_rows(report, "Результат")[0]
    assert header[:3] == ("Лист:строка", "Цена в прайсе JET", "Код") and "Название" not in header          # reordered, renamed, hidden
    assert "ID на сайте" not in header and "Валюта прайса" not in header                                      # export fields: price only
    assert sheet_rows(report, "Результат")[1][1:3] == ("250000", "JR043")
    kda = service.file(run["id"], "kda")[1]
    assert sheet_rows(kda, "Товары")[0] == ("ID элемента", "Артикул в прайсе", "Цена BASE", "Валюта BASE")  # KDA layout never changes
    with pytest.raises(PriceWizardError):
        service.update_generic("jet-derevo", 1, "x", columns={"order": [{"key": "article", "hidden": True}, {"key": "price"}]})
    with pytest.raises(PriceWizardError):
        service.update_generic("jet-derevo", 1, "x", export={"fields": ["price", "stock"]})                  # free stock is not exported yet


def metal_xlsx(*, insert_column: bool, header_shift: int, header38_without_rub: bool = False) -> bytes:
    """Metal-shaped XLSX: the supplier inserts a column A and/or moves everything down."""
    rows = [["Артикул", "Модель станка", "руб"], ["50000700T", "GHB-1330A DRO", 885000], ["Артикул", "Модель станка", None if header38_without_rub else "руб"],
            ["JRM80712M", "HVBS-712L, 230В", 170000], ["JRM80712T", "HVBS-712L, 400В", 170000]]
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Лист1"
    for _ in range(header_shift):
        sheet.append([])
    for row in rows:
        sheet.append(([None] if insert_column else []) + row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_rules_survive_a_new_column_and_a_moved_header_without_new_approval(jet):
    service, store, _ = jet
    activated_metal(service)                                              # approved once
    original = service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=False, header_shift=0), 1)
    shifted = service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=True, header_shift=3), 1)
    assert original["status"] == shifted["status"] == "READY"
    assert original["summary"]["blocks"][0]["columns"] == {"article": "A", "name": "B", "price": "C"}
    assert shifted["summary"]["blocks"][0]["columns"] == {"article": "B", "name": "C", "price": "D"} and shifted["summary"]["blocks"][0]["header_row"] == 4
    assert original["kda_content_sha256"] == shifted["kda_content_sha256"]
    assert service.recipe_state("jet-metall")["active"]["version"] == 1       # no second approval was needed


def test_a_header_without_rub_after_a_column_insert_blocks_until_the_rule_is_fixed(jet):
    service, store, _ = jet
    json_text = json.dumps({**JET_METAL_RECIPE, "fields": {**JET_METAL_RECIPE["fields"], "price": {
        **JET_METAL_RECIPE["fields"]["price"], "position_fallback": {"column": "C", "check": "number"}}}}, ensure_ascii=False)
    draft = service.save_recipe_draft("jet-metall", 1, json_text)
    service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=False, header_shift=0, header38_without_rub=True), 1)
    service.test_recipe("jet-metall", 1, draft["id"])
    service.apply_recipe("jet-metall", 1, draft["id"])
    good = service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=False, header_shift=0, header38_without_rub=True), 1)
    assert good["status"] == "READY" and good["summary"]["blocks"][1]["by_position"] == ["price"]
    broken = service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=True, header_shift=0, header38_without_rub=True), 1)
    assert broken["status"] == "BLOCKED" and broken["blockers"][0][0] in ("POSITION_COLUMN_TAKEN", "POSITION_CHECK_FAILED")
    assert "C" in broken["blockers"][0][1]                                              # the column of the rule is named in the message
    assert service.overview("jet-metall")["last_ready"]["id"] == good["id"]            # the previous result stays visible
    fixed = json_text.replace('"column": "C"', '"column": "D"')
    draft2 = service.save_recipe_draft("jet-metall", 1, fixed)
    assert service.test_recipe("jet-metall", 1, draft2["id"])["status"] == "READY"
    service.apply_recipe("jet-metall", 1, draft2["id"])
    assert service.upload_and_process("jet-metall", "metal.xlsx", metal_xlsx(insert_column=True, header_shift=0, header38_without_rub=True), 1)["status"] == "READY"


def test_a_composite_key_of_two_fields_joins_with_and(tmp_path):
    cards = [dict(product(7001, "KEY-1", name="A"), property1500={"value": "JTSS-1600H Форматно-раскроечный станок"}),
             dict(product(7002, "KEY-1", name="B"), property1500={"value": "ДРУГОЕ ИМЯ"}),
             dict(product(7003, "KEY-2", name="C"), property1500={"value": "НЕ ТО"})]
    site = FakeSite(products=cards, prices={7001: ("1000", "RUB")})
    site_props = [{"id": 1500, "iblockId": 48, "code": "MODEL", "name": "Модель", "propertyType": "S", "multiple": "N", "active": "Y"}]
    from price_wizard_support import PROPERTIES
    PROPERTIES.extend(site_props)
    try:
        service, store, _ = make_service(tmp_path, site)
        brand, _ = service.create_brand(1, "Составной")
        row = service.create_profile(1, brand["id"], "Составной · Прайс")
        cond = lambda field, pid: {"field": field, "property_id": pid, "property_code": "", "label": "", "iblock": 48}
        service.update_generic(row["code"], 1, "match", match={"scope": "product", "brand": None, "control": None,
                                                                "conditions": [cond("article", 1090), cond("name", 1500)]})
        book = io.BytesIO()
        wb = openpyxl.Workbook()
        wb.active.append(["Артикул", "Наименование", "руб"])
        for values in (["KEY-1", "JTSS-1600H Форматно-раскроечный станок", 2000], ["KEY-2", "Другое название", 3000], ["KEY-3", "Нет", 1]):
            wb.active.append(values)
        wb.save(book)
        run = service.upload_and_process(row["code"], "p.xlsx", book.getvalue(), 1)
        rows = {r["row_key"]: r for r in store.generic_rows(run["id"], limit=100)}
        assert rows["KEY-1"]["status"] == "UPDATE" and rows["KEY-1"]["target_id"] == 7001      # both fields agree with one card, the second card is ruled out
        assert rows["KEY-2"]["status"] == "NOT_FOUND"                                          # the article exists but the name does not agree: AND
        assert rows["KEY-3"]["status"] == "NOT_FOUND"
    finally:
        for item in site_props:
            PROPERTIES.remove(item)


def test_brand_aliases_from_matching_are_used_for_duplicates(tmp_path):
    service, store, _ = make_service(tmp_path)
    store.brand_alias_map = {"джет": "jet"}                      # an approved alias in brand_aliases
    brand, created = service.create_brand(1, "JET")
    assert created
    same, again = service.create_brand(1, "Джет")
    assert not again and same["id"] == brand["id"]


def test_scheduler_gets_cloud_profiles_once_per_day_but_only_when_switched_on(jet):
    from universal_supplier.price_lists.runtime import PriceListScheduler
    service, store, _ = jet
    service.clock["now"] = NOW.replace(hour=7)                    # 10:00 MSK, after 08:00
    scheduler = PriceListScheduler(service, now=lambda: service.clock["now"])
    assert scheduler.tick() == []                                 # new profiles have the schedule off by default
    service.update_generic("jet-derevo", 1, "включить расписание", schedule_enabled=True)
    started = scheduler.tick()
    assert len(started) == 1 and store.run(started[0])["trigger"] == "schedule" and store.run(started[0])["status"] == "READY"
    assert scheduler.tick() == []                                 # once per Moscow day


def test_overview_and_index_do_not_load_the_catalog_snapshot(jet):
    service, store, site = jet
    service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    service.snapshots._loaded = None
    loads = []
    original = service.storage.read_snapshot
    service.storage.read_snapshot = lambda *a, **k: (loads.append(a[1]), original(*a, **k))[1]
    service.overview("jet-derevo")
    assert loads == []
    info = service.snapshot_info(load_profile(service.profile_row("jet-derevo")["config"]))
    assert loads == ["meta"] and info["snapshot"].items_count == len(site.products) and info["covers"]


# ----------------------------------------------------------------------------- review findings

def test_an_untested_retired_recipe_cannot_be_applied_but_a_real_rollback_can(jet):
    service, store, _ = jet
    pid = service.profile_row("jet-metall")["id"]
    v1 = store.draft_recipe(pid)
    service.save_recipe_draft("jet-metall", 1, json.dumps(JET_METAL_RECIPE))            # v1 is retired without ever being tested
    with pytest.raises(PriceWizardError):
        service.apply_recipe("jet-metall", 1, v1["id"])
    service.upload_and_process("jet-metall", METALL_NAME, METALL, 1)
    v2 = store.draft_recipe(pid)
    service.test_recipe("jet-metall", 1, v2["id"])
    service.apply_recipe("jet-metall", 1, v2["id"])
    service.save_recipe_draft("jet-metall", 1, json.dumps(JET_METAL_RECIPE))
    with pytest.raises(PriceWizardError):
        service.apply_recipe("jet-metall", 1, v1["id"])                                   # still never tested


def test_wizard_actions_refuse_the_kami_profile(tmp_path):
    from price_wizard_support import make_service as make
    service, store, _ = make(tmp_path)
    service.ensure_default_profiles()
    before = len(store.runs(store.profile("kami-main")["id"]))
    for call in (lambda: service.test_run("kami-main", 1), lambda: service.test_recipe("kami-main", 1),
                 lambda: service.save_recipe_draft("kami-main", 1, "{}"), lambda: service.disable_recipe("kami-main", 1),
                 lambda: service.apply_recipe("kami-main", 1, 1), lambda: service.save_link("kami-main", 1, "A", "product", 1)):
        with pytest.raises(PriceWizardError):
            call()
    assert len(store.runs(store.profile("kami-main")["id"])) == before


def test_zero_after_rounding_is_not_a_price_and_does_not_crash(tmp_path):
    from universal_supplier.price_lists.generic import jet_profiles
    service, store, _ = make_service(tmp_path)
    service.create_from_templates(1)
    book = io.BytesIO()
    wb = openpyxl.Workbook()
    wb.active.append(["Артикул", "Наименование", "руб"])
    wb.active.append(["JR043", "Станок", 0.3])
    wb.save(book)
    run = service.upload_and_process("jet-derevo", "p.xlsx", book.getvalue(), 1)
    row = store.generic_rows(run["id"])[0]
    assert run["status"] == "READY" and row["status"] == "NO_PRICE"


def test_supplier_text_never_becomes_a_formula_in_our_files(jet):
    service, store, _ = jet
    book = io.BytesIO()
    wb = openpyxl.Workbook()
    wb.active.append(["Артикул", "Наименование", "руб"])
    wb.active.append(["JR043", '=HYPERLINK("http://evil","x")', 250000])
    wb.active.append(["=1+1", "x", 1])
    wb.save(book)
    run = service.upload_and_process("jet-derevo", "p.xlsx", book.getvalue(), 1)
    for kind in ("report", "kda"):
        sheets = openpyxl.load_workbook(io.BytesIO(service.file(run["id"], kind)[1]))
        for sheet in sheets.worksheets:
            assert not [c for row in sheet.iter_rows() for c in row if c.data_type == "f"], (kind, sheet.title)


def test_bad_numbers_in_profile_settings_are_operator_errors(jet):
    service, store, _ = jet
    for bad in ("abc", "NaN", "Infinity", "-1"):
        with pytest.raises(PriceWizardError):
            service.update_generic("jet-derevo", 1, "x", min_change_ratio=bad)
    with pytest.raises(PriceWizardError):
        service.update_generic("jet-derevo", 1, "x", price={"currency": "RUB", "catalog_group_id": 1, "rounding_step": "NaN"})


def test_a_scope_without_a_matching_condition_is_not_ready(jet):
    service, store, _ = jet
    profile = load_profile(service.profile_row("jet-derevo")["config"])
    assert profile.match_ready
    assert not profile.with_changes(match={**profile.match, "scope": "offer"}).match_ready          # only an iblock-48 condition
    offer_cond = {**profile.match["conditions"][0], "iblock": 80}
    both = profile.with_changes(match={**profile.match, "scope": "both"})
    assert not both.match_ready and both.with_changes(match={**both.match, "conditions": [*both.match["conditions"], offer_cond]}).match_ready
    service.update_generic("jet-derevo", 1, "x", match={**profile.match, "scope": "offer"})
    run = service.upload_and_process("jet-derevo", DEREVO_NAME, DEREVO, 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] == "MATCH_NOT_CONFIGURED"


def test_url_source_with_a_script_name_still_reads_by_content(tmp_path):
    service, store, _ = make_service(tmp_path)
    service.url_fetch = lambda url: DEREVO
    service.create_from_templates(1)
    service.set_source("jet-derevo", 1, "url", "https://example.com/export.php?id=1")
    run = service.fetch_and_process("jet-derevo", 1)
    assert run["status"] == "READY" and run["trigger"] == "url_fetch" and run["source_name"] == "file"
