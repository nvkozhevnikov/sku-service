"""«Обновить каталог сайта»: rows, checks, reading and the page.  The site is a fake transport."""
from __future__ import annotations

import re
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from tests.test_price_lists_service import PASSWORD, PanelStore, csrf
from universal_supplier.control_plane.access_policy import request_permission
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import hash_password
from universal_supplier.control_plane.web import create_app
from universal_supplier.price_lists.catalog import CatalogReader
from universal_supplier.price_lists.site_reader import SiteReadError
from universal_supplier.site_catalog.reader import SiteCatalogReader
from universal_supplier.site_catalog.registry import Comparison, RowBuilder, assess, supplier_for_property
from universal_supplier.site_catalog.service import SiteCatalogService
from universal_supplier.site_catalog.store import RefreshRefused, SnapshotFiles

PROPERTIES = [{"id": i, "code": code, "name": name, "type": "S", "iblock": 48, "multiple": False, "active": True} for i, code, name in (
    (1090, "ARTNUMBER", "Артикул"), (1131, "MANUFACTURER", "Производитель"), (1140, "BRAND", "Бренд"), (1156, "MODEL", "Модель"),
    (1272, "ART2", "Артикул 2"), (1273, "ART3", "Артикул поставщика"), (1546, "ARTIKUL_PARTNER", "Артикул Partner"),
    (2367, "KAMI_ARTICLE", "Артикул КАМИ"), (900, "RAB_PONIZH_NAPRYAZH", "Работа на пониженном напряжении"),
    (901, "CHPU", "ЧПУ"), (902, "MASSA", "Масса, кг"))]
SECTIONS = [{"id": 1, "iblockId": 48, "name": "Станки", "code": "stanki", "iblockSectionId": None},
            {"id": 2, "iblockId": 48, "name": "Токарные", "code": "tokarnye", "iblockSectionId": 1}]
BRANDS = [{"id": 7, "name": "Alpha"}]


def product(number, **changes):
    return {"id": number, "iblockId": 48, "name": f"Станок A-{number}", "code": f"a-{number}", "active": "Y", "iblockSectionId": 2,
            "iblockSection": [2], "timestampX": "2026-12-24", "quantity": 1, "property1090": {"value": f"ART-{number}", "valueId": "5"},
            "property1140": {"value": "7", "valueId": "6"}, "property1156": {"value": f"A-{number}", "valueId": "7"}, "property1131": None,
            "property1272": None, "property1273": None, "property1546": None, "property2367": None, "property900": "N",
            "property901": {"value": "3", "valueEnum": "Y", "valueId": "8"}, "property902": {"value": "120", "valueId": "9"}, **changes}


def builder():
    return RowBuilder(PROPERTIES, SECTIONS, BRANDS)


def test_row_holds_what_matching_reads():
    row = builder().row(product(5, property1546=[{"value": "PS 1"}, {"value": "PS-2"}], property2367={"value": "МК 437505"}))
    assert (row["article_raw"], row["brand_raw"], row["model_raw"], row["active"]) == ("ART-5", "Alpha", "A-5", True)
    assert (row["category_path"], row["category_name"]) == ("Станки / Токарные", "Токарные")
    assert row["product_url"] == "https://sterbrust.com/catalog/tokarnye/a-5/"
    assert [(i["supplier_code"], i["raw_value"]) for i in row["identifiers"]] == [("partner_st", "PS 1"), ("partner_st", "PS-2"), ("kami", "МК 437505")]
    items = {i["property_code"]: i for i in row["properties"]["items"]}
    assert items["MASSA"]["value_flat"] == "120" and items["MASSA"]["unit"] == "кг"


def test_an_unset_checkbox_is_not_a_value_but_a_real_flag_is():
    row = builder().row(product(5))
    codes = {i["property_code"] for i in row["properties"]["items"]}
    assert "RAB_PONIZH_NAPRYAZH" not in codes and "property900" not in row["raw_data"] and "CHPU" in codes
    assert builder().row(product(5, name="N"))["name"] == "N"      # only properties are cleaned


def test_hash_ignores_what_changes_with_every_save():
    same = builder().row(product(5, timestampX="2027-01-01", quantity=9, property1090={"value": "ART-5", "valueId": "999"}))
    assert same["snapshot_hash"] == builder().row(product(5))["snapshot_hash"]
    assert builder().row(product(5, property902={"value": "121"}))["snapshot_hash"] != same["snapshot_hash"]


def test_missing_address_and_nul_do_not_break_a_row():
    row = builder().row(product(5, code=None, name="Станок\x00 A"))
    assert row["product_url"] == "https://sterbrust.com/" and row["name"] == "Станок A"


@pytest.mark.parametrize("code,supplier", [("ARTIKUL_VEKPROM", "vekprom"), ("ARTIKUL_PARTNER", "partner_st"), ("KAMI_ARTICLE", "kami"),
                                           ("ARTIKUL", None), ("ARTNUMBER", None), ("", None)])
def test_supplier_of_a_property(code, supplier):
    assert supplier_for_property(code) == supplier


def stored(row, **changes):
    return {**{k: row[k] for k in ("name", "article_raw", "brand_raw", "model_raw", "category_path", "active", "snapshot_hash")}, **changes}


def test_comparison_names_every_kind_of_change():
    rows = {n: builder().row(product(n)) for n in (1, 2, 3, 4, 6)}
    rows[3]["active"] = False
    current = {"1": stored(rows[1]), "2": stored(rows[2], article_raw="OLD", snapshot_hash="x"), "3": stored(rows[3], active=True),
               "4": stored(rows[4], active=False, model_raw=" A-4 "), "5": stored(rows[1]), "9": stored(rows[1], active=False)}
    comparison = Comparison(current, {"3": 2, "5": 1, "2": 1})
    for row in rows.values():
        comparison.add(row)
    report = comparison.finish()
    c = report["counts"]
    assert {k: c[k] for k in ("read", "new", "restored", "switched_off", "gone", "changed_key_fields", "unchanged", "linked_lost", "linked_changed")} == {
        "read": 5, "new": 1, "restored": 1, "switched_off": 1, "gone": 1, "changed_key_fields": 1, "unchanged": 1, "linked_lost": 3, "linked_changed": 1}
    assert report["fields"]["article_raw"] == 1 and report["samples"]["changed"][0]["fields"] == [{"label": "Артикул", "old": "OLD", "new": "ART-2"}]
    assert {s["id"] for s in report["samples"]["linked_lost"]} == {"3", "5"}
    with pytest.raises(ValueError, match="SITE_DUPLICATE_PRODUCT"):
        comparison.add(rows[1])


def report(**changes):
    base = {"counts": {"read": 1000, "active": 1000, "gone": 0, "switched_off": 0, "linked_lost": 0},
            "before": {"active": 1000, "article_raw": 900, "brand_raw": 900, "model_raw": 900},
            "coverage": {"article_raw": 900, "brand_raw": 900, "model_raw": 900}}
    for path, value in changes.items():
        part, key = path.split("__")
        base[part][key] = value
    return base


def test_assess_blocks_a_broken_snapshot_and_warns_about_a_doubtful_one():
    assert assess(report(), 0) == ([], [])
    assert assess(report(counts__active=0), 0)[0]
    assert assess(report(counts__active=899), 0)[0] and not assess(report(counts__active=901), 0)[0]
    assert assess(report(coverage__article_raw=700), 0)[0]
    assert assess(report(), 51)[0] and not assess(report(), 50)[0]
    assert assess(report(counts__gone=501), 0)[1] and assess(report(counts__linked_lost=1), 0)[1]
    first = report(before__active=0, before__article_raw=0, before__brand_raw=0, before__model_raw=0)
    assert assess(first, 0)[0] == []                    # the first load has nothing to compare with


class Site:
    """Bitrix answers; methods are recorded."""

    def __init__(self, products, fail=0):
        self.products, self.fail, self.calls, self.lock = {p["id"]: p for p in products}, fail, [], threading.Lock()

    def __call__(self, url, payload):
        method = url.rstrip("/").rsplit("/", 1)[1]
        with self.lock:
            self.calls.append((method, payload))
            if "*" in payload.get("select", []) and self.fail:
                self.fail -= 1
                raise SiteReadError("SITE_HTTP_ERROR", "502")
        if method == "catalog.productProperty.list":
            rows = [{**p, "iblockId": 48, "propertyType": "S"} for p in PROPERTIES] if payload["filter"]["iblockId"] == 48 else []
            return {"result": {"productProperties": rows}, "total": len(rows)}
        if method == "catalog.section.list":
            return {"result": {"sections": SECTIONS}, "total": 2}
        assert method == "catalog.product.list"
        if payload["filter"]["iblockId"] == 45:
            return {"result": {"products": BRANDS}, "total": 1}
        wanted = payload["filter"].get("id")
        rows = [p for key, p in sorted(self.products.items()) if wanted is None or key in wanted]
        return {"result": {"products": rows}, "total": len(rows)}


def site_reader(site, workers=2):
    return SiteCatalogReader(lambda: CatalogReader("https://sterbrust.com/rest/1/token/", site, min_interval=0), workers=workers, sleep=lambda s: None)


def test_reader_survives_an_error_and_only_lists():
    site = Site([product(n) for n in range(1, 41)], fail=2)
    reader = site_reader(site)
    properties, sections, brands = reader.metadata()
    pages = list(reader.products(reader.product_ids(), properties))
    assert [p["id"] for page in pages for p in page] == list(range(1, 41))
    assert all(method.endswith(".list") for method, _ in site.calls)
    select = site.calls[-1][1]["select"]
    assert {"*", "property1090", "property1272", "property1546", "property2367"} <= set(select) and "property902" not in select


def test_reader_stops_on_foreign_cards_and_missing_fields():
    site = Site([product(1), product(2)])
    with pytest.raises(SiteReadError, match="SITE_BAD_RESPONSE"):
        list(site_reader(lambda url, payload: site(url, {**payload, "filter": {"iblockId": 48}})).products([1], PROPERTIES))
    broken = product(1)
    del broken["property1156"]
    with pytest.raises(SiteReadError, match="SITE_BAD_RESPONSE"):
        list(site_reader(Site([broken])).products([1], PROPERTIES))


class MemoryStore:
    """Runs of the page and service tests; the registry write itself is tested on PostgreSQL."""

    def __init__(self, current=()):
        self.rows, self.now, self.stored = {}, datetime(2026, 12, 24, 9, tzinfo=timezone.utc), dict(current)

    def start(self, trigger, user_id):
        run_id = len(self.rows) + 1
        self.rows[run_id] = {"id": run_id, "started_at": self.now, "finished_at": None, "discovered_count": 0, "synced_count": 0,
                             "metadata": {"stage": "READING", "trigger": trigger}}
        return run_id

    def beat(self, run_id, **values):
        meta = self.rows[run_id]["metadata"]
        if meta["stage"] not in ("READING", "APPLYING"):
            return False
        meta.update(values)
        return True

    def finish(self, run_id, stage, *, discovered=None, **values):
        alive = self.beat(run_id, **values)
        if alive:
            self.rows[run_id]["metadata"]["stage"] = stage
            self.rows[run_id]["discovered_count"] = discovered or 0
        return alive

    def cancel(self, run_id):
        meta = self.rows[run_id]["metadata"]
        if meta["stage"] not in ("READING", "READY"):
            return False
        meta["stage"] = "CANCELLED"
        return True

    def begin_apply(self, run_id, max_age_hours):
        meta = self.rows[run_id]["metadata"]
        if meta["stage"] != "READY":
            raise RefreshRefused("Этот снимок нельзя загрузить")
        meta["stage"] = "APPLYING"
        return meta

    def apply_rows(self, run_id, rows, expected, progress):
        rows = list(rows)
        assert len(rows) == expected
        self.rows[run_id]["metadata"].update(stage="APPLIED", applied={"written": len(rows), "unchanged": 0, "created": 0, "gone": 0})
        return {"counts": {}, "lost_links": {"kami": ["x1"]}}

    def note(self, run_id, **values): self.rows[run_id]["metadata"].update(values)
    def run(self, run_id): return self.rows[run_id]
    def runs(self, limit=10): return sorted(self.rows.values(), key=lambda r: -r["id"])
    def current(self): return self.stored, {}
    def summary(self): return {"total": len(self.stored), "active": len(self.stored), "synced_at": None}
    def started_today(self, trigger): return any(r["metadata"]["trigger"] == trigger for r in self.rows.values())


def make(tmp_path, products=(), store=None, reader=None):
    site = Site(products or [product(n) for n in range(1, 6)])
    checked = []
    service = SiteCatalogService(store or MemoryStore(), SnapshotFiles(tmp_path / "files"), lambda: reader or site_reader(site),
                                 spawn=lambda target, *args: target(*args), link_check=lambda sources: checked.append(sources) or {})
    return service, service.store, checked


def test_read_then_load(tmp_path):
    service, store, checked = make(tmp_path)
    run_id = service.start_read(1)
    meta = store.run(run_id)["metadata"]
    assert meta["stage"] == "READY" and meta["report"]["counts"]["new"] == 5 and service.files.path(run_id).exists()
    service.start_apply(run_id)
    assert store.run(run_id)["metadata"]["stage"] == "APPLIED" and checked == [{"kami": ["x1"]}] and not service.files.path(run_id).exists()


def test_a_changed_file_is_not_loaded(tmp_path):
    service, store, checked = make(tmp_path)
    run_id = service.start_read()
    service.files.write(run_id, [{"sterbrust_product_id": "1"}])
    service.start_apply(run_id)
    meta = store.run(run_id)["metadata"]
    assert meta["stage"] == "FAILED" and "прежний каталог сохранён" in meta["error"] and not checked


def test_errors_and_cancel_leave_no_file_and_no_address(tmp_path):
    def broken(url, payload):
        raise RuntimeError(url)
    service, store, _ = make(tmp_path, reader=site_reader(broken))
    meta = store.run(service.start_read())["metadata"]
    assert meta["stage"] == "FAILED" and "Сайт не отвечает" in meta["error"] and "token" not in str(meta)
    service, store, _ = make(tmp_path)
    store.beat = lambda run_id, **values: False
    run_id = store.start("manual", None)
    assert service.read(run_id) == "CANCELLED" and not list((tmp_path / "files").glob("*"))


def test_a_fallen_catalogue_is_blocked(tmp_path):
    old = {str(n): stored(builder().row(product(n))) for n in range(1, 101)}
    service, store, _ = make(tmp_path, store=MemoryStore(old))
    run_id = service.start_read()
    assert store.run(run_id)["metadata"]["stage"] == "BLOCKED" and not service.files.path(run_id).exists()
    with pytest.raises(RefreshRefused):
        service.start_apply(run_id)


def test_the_schedule_loads_only_a_clean_snapshot_once_a_night(tmp_path):
    night = datetime(2026, 12, 25, 0, 40, tzinfo=timezone.utc)      # 03:40 in Moscow
    service, store, _ = make(tmp_path)
    assert service.tick(night.replace(hour=12)) is None and not store.rows
    assert service.tick(night) == "APPLIED" and service.tick(night) is None
    service, store, _ = make(tmp_path)
    store.current = lambda: ({str(n): stored(builder().row(product(n))) for n in range(1, 7)}, {"5": 1, "6": 1})
    service.reader_factory = lambda: site_reader(Site([product(n) for n in range(1, 7)][:5] + [product(6, active="N")] + [product(n) for n in range(10, 20)]))
    assert service.tick(night) == "READY"                           # a linked card is lost: a person decides


def client(tmp_path, monkeypatch, service, role="ADMIN", permissions=None):
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": role, "is_active": True, "password_hash": hash_password(PASSWORD)}
    if permissions is not None:
        user["permissions"] = permissions
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-site-catalog-session-secret-long-enough", site_catalog_service=service)
    web = TestClient(app, base_url="https://testserver")
    assert web.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return web


def test_page_from_read_to_load(tmp_path, monkeypatch):
    service, store, _ = make(tmp_path)
    web = client(tmp_path, monkeypatch, service)
    page = web.get("/site-catalog")
    assert "Обновить каталог сайта" in page.text and "каталог не загружен" in page.text and 'href="/site-catalog"' in page.text
    token = {"csrf_token": csrf(page)}
    assert web.post("/site-catalog/read", data={"csrf_token": "wrong"}, follow_redirects=False).status_code == 403
    assert web.post("/site-catalog/read", data=token, follow_redirects=False).status_code == 303
    page = web.get("/site-catalog")
    assert "готов, ждёт решения" in page.text and re.search(r"<td>Новые</td><td>5</td>", page.text)
    assert web.post("/site-catalog/1/load", data=token, follow_redirects=False).status_code == 400
    assert web.post("/site-catalog/1/load", data={**token, "confirm": "true"}, follow_redirects=False).status_code == 303
    assert "Записано карточек: 5" in web.get("/site-catalog").text
    assert web.post("/site-catalog/1/load", data={**token, "confirm": "true"}, follow_redirects=False).status_code == 409
    assert web.post("/site-catalog/1/cancel", data=token, follow_redirects=False).status_code == 409


def test_operator_reads_but_does_not_load(tmp_path, monkeypatch):
    service, store, _ = make(tmp_path)
    web = client(tmp_path, monkeypatch, service, role="OPERATOR")
    token = {"csrf_token": csrf(web.get("/site-catalog"))}
    assert web.post("/site-catalog/read", data=token, follow_redirects=False).status_code == 303
    page = web.get("/site-catalog")
    assert "может администратор" in page.text and "/load" not in page.text
    assert web.post("/site-catalog/1/load", data={**token, "confirm": "true"}, follow_redirects=False).status_code == 403
    assert store.run(1)["metadata"]["stage"] == "READY"
    assert request_permission("/site-catalog/1/load", "POST") == "accounts.admin" and request_permission("/site-catalog/new", "POST") == "accounts.admin"
    assert request_permission("/site-catalog/read", "POST") == "supplier.manage" and request_permission("/site-catalog", "GET") == "catalog.read"


def test_without_the_setting_there_is_no_page(tmp_path, monkeypatch):
    web = client(tmp_path, monkeypatch, None)
    assert web.get("/site-catalog").status_code == 404 and "/site-catalog" not in web.get("/suppliers").text
