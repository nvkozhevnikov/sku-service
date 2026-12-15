"""Price-list service, site reader, scheduler and web routes (no network, no SQL)."""
from __future__ import annotations

import io
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import openpyxl
import pytest
from fastapi.testclient import TestClient

from test_automation_admin import Store as PanelStore, PASSWORD
from test_price_lists_core import cbr_xml, kami_book
from universal_supplier.control_plane.access_policy import LEGACY_READ, allowed, request_permission
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import AuthUser, hash_password
from universal_supplier.control_plane.web import create_app
from universal_supplier.price_lists.fetch import FetchError, _google_host_ok, google_export_url
from universal_supplier.price_lists.merge import SupplierItem
from universal_supplier.price_lists.profile import KAMI_PROFILE
from universal_supplier.price_lists.runtime import PriceListScheduler
from universal_supplier.price_lists.service import PriceListService
from universal_supplier.price_lists.site_reader import (BitrixSiteReader, SiteReadError, snapshot_from_json,
                                                        snapshot_to_json, validate_webhook)
from universal_supplier.price_lists.store import FileStorage, InMemoryPriceListStore, ProfileBusy

NOW = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)  # 09:00 MSK
WEBHOOK = "https://sterbrust.com/rest/19969/fixture-token/"


def bitrix_answers(products=None, offers=None, prices=None):
    products = products if products is not None else [
        {"id": 1, "iblockId": 48, "name": "Станок A", "active": "Y", "type": 1, "quantity": 2,
         "property2367": {"valueId": 9, "value": "МК 437505"}, "property1569": {"value": "3435"}},
        {"id": 10, "iblockId": 48, "name": "Родитель", "active": "Y", "type": 3, "property2367": {"value": "ЛО 100001"}},
        {"id": 40, "iblockId": 48, "name": "Нет в прайсе", "active": "Y", "type": 1, "property2367": [{"value": "ДП 999999"}]},
    ]
    offers = offers if offers is not None else [
        {"id": 11, "iblockId": 80, "name": "ТП 11", "active": "Y", "xmlId": "X-11", "parentId": {"id": 10, "value": 10},
         "property2368": {"value": "ЛО 100001"}},
    ]
    prices = prices if prices is not None else [
        {"productId": 1, "price": "1500000", "currency": "RUB"}, {"productId": 11, "price": "600000", "currency": "RUB"},
        {"productId": 40, "price": "100000", "currency": "RUB"},
    ]
    calls = []

    def page(method, payload):
        start = int(payload.get("start", 0))
        rows = products if method == "catalog.product.list" else offers
        key = "products" if method == "catalog.product.list" else "offers"
        chunk = rows[start:start + 50]
        answer = {"result": {key: chunk}, "total": len(rows)}
        if start + 50 < len(rows):
            answer["next"] = start + 50
        return answer

    def transport(url, payload):
        calls.append((url, payload))
        assert url.endswith("/") and ".json" not in url
        method = url.rstrip("/").rsplit("/", 1)[1]
        if method in ("catalog.product.list", "catalog.product.offer.list"):
            return page(method, payload)
        if method == "batch":
            from urllib.parse import parse_qs
            body = {"result": {}, "result_error": [], "result_total": {}, "result_next": {}}
            for name, command in payload["cmd"].items():
                sub, query = command.split("?", 1)
                answer = page(sub, {"start": parse_qs(query)["start"][0]})
                body["result"][name] = answer["result"]
                body["result_total"][name] = answer["total"]
            return {"result": body}
        if method == "catalog.productPropertyEnum.list":
            return {"result": {"productPropertyEnums": [{"id": 3435, "value": "В наличии"}]}}
        if method == "catalog.price.list":
            ids = set(payload["filter"]["productId"])
            return {"result": {"prices": [p for p in prices if p["productId"] in ids]}}
        raise AssertionError(method)
    return transport, calls


def make_service(tmp_path, *, google=None, cbr=None, site=True, supplier_items=None, now=NOW):
    transport, calls = bitrix_answers()
    store = InMemoryPriceListStore(supplier_items={"kami": supplier_items or []})
    service = PriceListService(
        store, FileStorage(tmp_path / "files"),
        google_fetch=google or (lambda ref: kami_book()),
        cbr_transport=cbr or (lambda url: cbr_xml()),
        site_reader_factory=(lambda profile: BitrixSiteReader(WEBHOOK, transport, profile, min_interval=0)) if site else (lambda p: None),
        now=lambda: now)
    service.ensure_default_profiles()
    return service, store, calls


def test_full_run_is_ready_and_builds_both_files(tmp_path):
    service, store, calls = make_service(tmp_path)
    run = service.fetch_and_process("kami-main", 1)
    assert run["status"] == "READY", run
    assert run["fx"]["value"] == "12.3578" and run["fx"]["rate_date"] == "2026-12-12"
    assert run["summary"]["statuses"]["kda_products"] == 1 and run["summary"]["statuses"]["kda_offers"] == 1
    assert set(store.run_files(run["id"])) == {"source", "summary", "kda", "site_snapshot"}
    name, body = service.file(run["id"], "kda")
    assert name.startswith("PROVERKA_KAMI_ceny_KDA_2026-12-14")
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book.sheetnames == ["Товары", "ТП", "Внимание"]
    assert list(book["ТП"].iter_rows(values_only=True))[1] == (10, "X-11", "ТП 11", "ЛО 100001", 617890, "RUB")
    assert run["missing_runs"] == {"ДП999999": 1}
    assert all(method_url.startswith(WEBHOOK) for method_url, _ in calls)
    assert store.audit_events[-1][1] == "PRICE_RUN_FINISHED"


def test_missing_site_source_blocks_but_keeps_summary(tmp_path):
    service, store, _ = make_service(tmp_path, site=False)
    run = service.fetch_and_process("kami-main", 1)
    assert run["status"] == "BLOCKED" and run["blockers"][0][0] == "SITE_SOURCE_NOT_CONFIGURED"
    assert "kda" not in store.run_files(run["id"]) and "summary" in store.run_files(run["id"])
    with pytest.raises(Exception):
        service.file(run["id"], "kda")


def test_cbr_failure_blocks_and_previous_ready_stays(tmp_path):
    service, store, _ = make_service(tmp_path)
    ready = service.fetch_and_process("kami-main", 1)
    service.cbr_transport = lambda url: (_ for _ in ()).throw(OSError("down"))
    blocked = service.fetch_and_process("kami-main", 1)
    assert blocked["status"] == "BLOCKED" and blocked["blockers"][0][0] == "FX_RATE_MISSING"
    assert service.overview("kami-main")["last_ready"]["id"] == ready["id"]


def test_google_failure_is_fetch_failed(tmp_path):
    def denied(ref):
        raise FetchError("GOOGLE_ACCESS_DENIED", "403")
    service, store, _ = make_service(tmp_path, google=denied)
    run = service.fetch_and_process("kami-main", 1)
    assert run["status"] == "FETCH_FAILED" and run["error_code"] == "GOOGLE_ACCESS_DENIED"


def test_bad_upload_and_structure_problems(tmp_path):
    service, store, _ = make_service(tmp_path)
    assert service.upload_and_process("kami-main", "x.xlsx", b"not xlsx", 1)["error_code"] == "NOT_XLSX"
    blocked = service.upload_and_process("kami-main", "x.xlsx", kami_book(order=("ТФГ",)), 1)
    assert blocked["status"] == "BLOCKED" and blocked["blockers"][0][0] == "SHEET_MISSING"


def test_reprocess_keeps_rate_unless_asked(tmp_path):
    service, store, _ = make_service(tmp_path)
    first = service.fetch_and_process("kami-main", 1)
    service.cbr_transport = lambda url: cbr_xml("14.12.2026", rows=(("CNY", "1", "13,0000"),))
    same = service.reprocess("kami-main", first["id"], 1)
    assert same["fx"]["value"] == "12.3578" and same["parent_run_id"] == first["id"] and same["trigger"] == "reprocess"
    fresh = service.reprocess("kami-main", first["id"], 1, new_rate=True)
    assert fresh["fx"]["value"] == "13.0000" and fresh["trigger"] == "reprocess_new_rate"
    assert store.run_files(same["id"])["source"]["sha256"] == store.run_files(first["id"])["source"]["sha256"]


def test_missing_runs_count_only_ready_runs(tmp_path):
    service, store, _ = make_service(tmp_path)
    for _ in range(3):
        run = service.fetch_and_process("kami-main", 1)
    assert run["missing_runs"] == {"ДП999999": 3}
    _, body = service.file(run["id"], "summary")
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book["Пропал из прайса"].max_row == 2


def test_profile_busy_and_stale_running(tmp_path):
    service, store, _ = make_service(tmp_path)
    pid = service.profile_row("kami-main")["id"]
    store.start_run(pid, "fetch", 1, date(2026, 12, 14), now=NOW)
    with pytest.raises(ProfileBusy):
        service.fetch_and_process("kami-main", 1)
    later = store.start_run(pid, "fetch", 1, date(2026, 12, 14), now=NOW + timedelta(hours=1))
    assert store.run(later.run_id)["status"] == "RUNNING"
    assert any(r["error_code"] == "STALE_RUNNING" for r in store.runs_by_id.values())


def test_profile_versions_and_confirmed_kda(tmp_path):
    service, store, _ = make_service(tmp_path)
    first = service.profile_row("kami-main")["current_version_id"]
    with pytest.raises(ValueError):
        service.update_profile("kami-main", 1, "проверка", kda_profiles_confirmed=True)
    second = service.update_profile("kami-main", 1, "профили созданы", kda_profiles_confirmed=True,
                                    kda_product_profile_id=110, kda_offer_profile_id=111)
    assert second != first
    run = service.fetch_and_process("kami-main", 1)
    name, body = service.file(run["id"], "kda")
    assert not name.startswith("PROVERKA_") and openpyxl.load_workbook(io.BytesIO(body)).sheetnames == ["Товары", "ТП"]
    assert run["profile_version_id"] == second


def test_file_storage_is_immutable_and_checked(tmp_path):
    storage = FileStorage(tmp_path)
    name, sha, size = storage.write(5, "summary", b"abc")
    assert name == "5/summary.xlsx" and storage.read(name, sha) == b"abc"
    with pytest.raises(FileExistsError):
        storage.write(5, "summary", b"x")
    with pytest.raises(ValueError):
        storage.read("../etc/passwd", sha)
    (tmp_path / name).write_bytes(b"changed")
    with pytest.raises(ValueError):
        storage.read(name, sha)
    with pytest.raises(ValueError):
        storage.storage_name(5, "other")


# ---------------------------------------------------------------- site reader

def test_site_reader_parses_products_offers_prices_and_enums():
    transport, calls = bitrix_answers()
    snapshot = BitrixSiteReader(WEBHOOK, transport, KAMI_PROFILE, min_interval=0).read()
    items = {(i.kind, i.id): i for i in snapshot.items}
    assert items[("product", 1)].availability == "В наличии" and items[("product", 1)].price == Decimal("1500000")
    assert items[("product", 10)].has_offers and items[("offer", 11)].parent_id == 10
    assert items[("offer", 11)].xml_id == "X-11" and items[("product", 40)].article == "ДП 999999"
    assert snapshot_from_json(snapshot_to_json(snapshot.items)) == snapshot.items
    methods = [url.rstrip("/").rsplit("/", 1)[1] for url, _ in calls]
    assert set(methods) <= {"catalog.product.list", "catalog.product.offer.list", "catalog.price.list",
                            "catalog.productPropertyEnum.list"}
    assert all(url.endswith("/") for url, _ in calls)


def test_form_pairs_use_php_style_keys():
    from universal_supplier.price_lists.site_reader import form_pairs
    assert form_pairs({"select": ["id", "iblockId"], "filter": {"iblockId": 48, "productId": [1, 2], "!property2367": False},
                       "start": 0}) == [
        ("select[]", "id"), ("select[]", "iblockId"), ("filter[iblockId]", "48"), ("filter[productId][]", "1"),
        ("filter[productId][]", "2"), ("filter[!property2367]", ""), ("start", "0")]


def test_site_reader_pages_and_errors():
    pages = iter([{"result": {"products": [{"id": 1, "property2367": "МК 1"}]}, "next": 50},
                  {"result": {"products": [{"id": 2, "property2367": "МК 2"}]}}])
    reader = BitrixSiteReader(WEBHOOK, lambda url, p: next(pages), KAMI_PROFILE, min_interval=0)
    assert [r["id"] for r in reader._paged("catalog.product.list", {}, "products")] == [1, 2]
    failing = BitrixSiteReader(WEBHOOK, lambda url, p: {"error": "ACCESS_DENIED"}, KAMI_PROFILE, min_interval=0)
    with pytest.raises(SiteReadError, match="SITE_API_ERROR"):
        failing.read()
    with pytest.raises(SiteReadError, match="SITE_METHOD_NOT_ALLOWED"):
        reader._call("catalog.product.update", {})
    two_prices = bitrix_answers(prices=[{"productId": 1, "price": "1", "currency": "RUB"}, {"productId": 1, "price": "2", "currency": "RUB"}])[0]
    with pytest.raises(SiteReadError, match="SITE_PRICE_NOT_UNIQUE"):
        BitrixSiteReader(WEBHOOK, two_prices, KAMI_PROFILE, min_interval=0).read()


def test_site_reader_scans_whole_catalog_through_batch_and_keeps_supplier_rows():
    filler = [{"id": 1000 + i, "iblockId": 48, "name": f"Чужой {i}", "active": "Y", "type": 1, "property2367": None}
              for i in range(2600)]
    kami = {"id": 9999, "iblockId": 48, "name": "КАМИ в хвосте", "active": "Y", "type": 1, "property2367": {"value": "МК 1"}}
    transport, calls = bitrix_answers(products=filler + [kami], offers=[{"id": 11, "iblockId": 80, "parentId": {"value": "9999"},
                                                                        "property2368": None}], prices=[])
    snapshot = BitrixSiteReader(WEBHOOK, transport, KAMI_PROFILE, min_interval=0).read()
    assert [(i.kind, i.id) for i in snapshot.items] == [("product", 9999)]
    assert snapshot.items[0].has_offers  # a parent of an offer without a KAMI article is still a parent
    assert snapshot.raw_counts["catalog_products"] == 2601
    batches = [p for url, p in calls if url.endswith("/batch/")]
    assert len(batches) == 2 and len(batches[0]["cmd"]) == 50
    assert all(c.startswith("catalog.product.list?") for b in batches for c in b["cmd"].values())


def test_site_reader_refuses_shifted_scan_and_foreign_batch_commands():
    transport, _ = bitrix_answers(products=[{"id": 5, "iblockId": 48, "property2367": None}] * 60)
    with pytest.raises(SiteReadError, match="SITE_SNAPSHOT_INCOMPLETE"):
        BitrixSiteReader(WEBHOOK, transport, KAMI_PROFILE, min_interval=0).read()
    reader = BitrixSiteReader(WEBHOOK, transport, KAMI_PROFILE, min_interval=0)
    with pytest.raises(SiteReadError, match="SITE_METHOD_NOT_ALLOWED"):
        reader._call("batch", {"cmd": {"c0": "catalog.product.add?fields[name]=x"}})
    with pytest.raises(SiteReadError, match="SITE_METHOD_NOT_ALLOWED"):
        reader._call("batch", {"cmd": {}})


@pytest.mark.parametrize("url", ["http://sterbrust.com/rest/1/t/", "https://evil.com/rest/1/t/",
                                 "https://sterbrust.com/rest/x/t/", "https://sterbrust.com/rest/1/t/?a=1", ""])
def test_webhook_must_be_sterbrust_rest(url):
    with pytest.raises(SiteReadError):
        validate_webhook(url)


def test_sheet_link_is_built_only_from_a_valid_id(tmp_path):
    from universal_supplier.price_lists.fetch import google_sheet_url
    assert google_sheet_url("abc_-1") == "https://docs.google.com/spreadsheets/d/abc_-1/edit"
    with pytest.raises(FetchError):
        google_sheet_url('x"><script>')
    with pytest.raises(FetchError):
        google_sheet_url("таблица")
    service, store, _ = make_service(tmp_path)
    store.profiles_by_code["kami-main"]["source_ref"] = 'bad"id'
    assert service.overview("kami-main")["sheet_url"] is None


def test_google_hosts_are_allowlisted():
    assert google_export_url("abc_-1").startswith("https://docs.google.com/spreadsheets/d/abc_-1/export")
    assert _google_host_ok("https://doc-00-1c-sheets.googleusercontent.com/export/x")
    assert not _google_host_ok("https://googleusercontent.com.evil.com/x")
    assert not _google_host_ok("http://docs.google.com/x")
    with pytest.raises(FetchError):
        google_export_url("../x")


# ---------------------------------------------------------------- scheduler

def test_scheduler_runs_once_per_moscow_day_after_time(tmp_path):
    early = datetime(2026, 12, 14, 4, 59, tzinfo=timezone.utc)  # 07:59 MSK
    service, store, _ = make_service(tmp_path, now=early)
    assert PriceListScheduler(service, now=lambda: early).tick() == []
    service.now = lambda: NOW
    scheduler = PriceListScheduler(service, now=lambda: NOW)
    started = scheduler.tick()
    assert len(started) == 1 and store.run(started[0])["trigger"] == "schedule"
    assert scheduler.tick() == []
    service.update_profile("kami-main", 1, "выключить", schedule_enabled=False)
    next_day = NOW + timedelta(days=1)
    assert PriceListScheduler(service, now=lambda: next_day).tick() == []


# ---------------------------------------------------------------- permissions and web

def test_prices_permissions_are_explicit_only():
    assert not any(p.startswith("prices.") for p in LEGACY_READ)
    assert request_permission("/prices", "GET") == "prices.read"
    assert request_permission("/prices/kami-main/runs/1/files/kda", "GET") == "prices.read"
    assert request_permission("/prices/kami-main/fetch", "POST") == "prices.process"
    assert request_permission("/prices/kami-main/settings", "POST") == "prices.manage"
    viewer = AuthUser(2, "v", "V", "VIEWER")
    operator = AuthUser(3, "o", "O", "OPERATOR", permissions=frozenset({"prices.read", "prices.process"}))
    assert not allowed(viewer, "prices.read") and allowed(operator, "prices.process") and not allowed(operator, "prices.manage")


def web_client(tmp_path, monkeypatch, *, role="ADMIN", permissions=None):
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    service, store, _ = make_service(tmp_path)
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": role, "is_active": True,
            "password_hash": hash_password(PASSWORD)}
    if permissions is not None:
        user["permissions"] = permissions
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-price-lists-session-secret-long-enough", price_list_service=service)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client, service, store


def csrf(response):
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text).group(1)


def test_web_fetch_preview_download_and_upload(tmp_path, monkeypatch):
    client, service, store = web_client(tmp_path, monkeypatch)
    page = client.get("/prices/kami-main")
    assert page.status_code == 200 and "Получить из Google и обработать" in page.text
    sheet = "https://docs.google.com/spreadsheets/d/1mLI95MnHcELpaMSpQrHPehj6yYikb8jbJy6WeK5boOo/edit"
    assert f'href="{sheet}" target="_blank" rel="noopener noreferrer">Открыть таблицу в Google' in page.text
    assert sheet in client.get("/prices").text
    assert "Прайсы поставщиков" in client.get("/prices").text
    response = client.post("/prices/kami-main/fetch", data={"csrf_token": csrf(page)}, follow_redirects=False)
    assert response.status_code == 303
    run_page = client.get(response.headers["location"])
    assert "Готов" in run_page.text and "МК 437505" in run_page.text and "Скачать файл для KDA" in run_page.text
    run_id = int(response.headers["location"].rsplit("/", 1)[1])
    download = client.get(f"/prices/kami-main/runs/{run_id}/files/kda")
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    files = {"file": ("прайс.xlsx", kami_book(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
    uploaded = client.post("/prices/kami-main/upload", data={"csrf_token": csrf(page)}, files=files, follow_redirects=False)
    assert uploaded.status_code == 303 and store.run(int(uploaded.headers["location"].rsplit("/", 1)[1]))["trigger"] == "upload"
    bad = client.post("/prices/kami-main/fetch", data={"csrf_token": "wrong"}, follow_redirects=False)
    assert bad.status_code == 403


def test_web_operator_cannot_change_settings_and_viewer_sees_nothing(tmp_path, monkeypatch):
    client, service, store = web_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    page = client.get("/prices/kami-main")
    assert page.status_code == 200 and "Сохранить новую версию" not in page.text
    denied = client.post("/prices/kami-main/settings", data={"csrf_token": csrf(page), "reason": "x", "schedule_time": "07:00"},
                         follow_redirects=False)
    assert denied.status_code == 403
    viewer, _, _ = web_client(tmp_path / "v", monkeypatch, role="VIEWER")
    assert viewer.get("/prices").status_code == 403


def test_web_section_hidden_without_service(tmp_path, monkeypatch):
    monkeypatch.delenv("PRICE_LISTS_ENABLED", raising=False)
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": "ADMIN", "is_active": True,
            "password_hash": hash_password(PASSWORD)}
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-price-lists-session-secret-long-enough")
    client = TestClient(app, base_url="https://testserver")
    client.post("/login", data={"username": "operator", "password": PASSWORD})
    assert client.get("/prices").status_code == 404
