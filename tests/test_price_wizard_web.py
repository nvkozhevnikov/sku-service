"""Price wizard web routes: the five steps without JavaScript, permissions of every new route, CSRF (ТЗ V2 §1, §5)."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from price_wizard_support import FIX, FakeSite, make_service
from test_automation_admin import Store as PanelStore, PASSWORD
from universal_supplier.control_plane.access_policy import request_permission
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import hash_password
from universal_supplier.control_plane.web import create_app

DEREVO = (FIX / "jet_derevo_small.xls").read_bytes()
METALL = (FIX / "jet_metall_small.xls").read_bytes()
XLS = "application/vnd.ms-excel"


def make_client(tmp_path, monkeypatch, *, role="ADMIN", permissions=None, yandex=None):
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    service, store, site = make_service(tmp_path, yandex=yandex)
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": role, "is_active": True, "password_hash": hash_password(PASSWORD)}
    if permissions is not None:
        user["permissions"] = permissions
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-price-wizard-session-secret-long-enough", price_list_service=service)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client, service, store, site, app


def token(client) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/prices").text).group(1)


def post(client, path, **data):
    return client.post(path, data={"csrf_token": token(client), **data}, follow_redirects=False)


def location_id(response) -> int:
    return int(re.search(r"run=(\d+)|runs/(\d+)", response.headers["location"]).group(1) or re.search(r"runs/(\d+)", response.headers["location"]).group(2))


def test_wizard_steps_1_to_5_for_a_test_brand_without_code_changes(tmp_path, monkeypatch):
    client, service, store, site, _ = make_client(tmp_path, monkeypatch)
    page = client.get("/prices/new")
    assert page.status_code == 200 and "Добавить бренд" in page.text and "Шаги мастера" in page.text
    # step 1: the brand, then the profile
    created = post(client, "/prices/brands", name="Тестовый бренд")
    assert created.status_code == 303 and "brand_created" in created.headers["location"]
    again = post(client, "/prices/brands", name="  тестовый БРЕНД ")
    assert "brand_exists" in again.headers["location"] and len(store.brands()) == 1
    brand_id = store.brands()[0]["id"]
    made = post(client, "/prices/new", brand_id=str(brand_id), title="Тест · Прайс")
    assert made.status_code == 303 and made.headers["location"].startswith("/prices/test-prais/step/2")
    code = "test-prais"
    # step 2: upload an .xls through the form
    step2 = client.get(f"/prices/{code}/step/2")
    assert step2.status_code == 200 and "Загрузить файл" in step2.text and "Подключить облако" in step2.text and "CSV, XML и YML" in step2.text
    up = client.post(f"/prices/{code}/upload", data={"csrf_token": token(client), "wizard": "1"},
                     files={"file": ("прайс.xls", DEREVO, XLS)}, follow_redirects=False)
    assert up.status_code == 303 and up.headers["location"].startswith(f"/prices/{code}/step/2?run=")
    read = client.get(f"/prices/{code}/step/2")
    assert "прайс.xls" in read.text and "Первые строки файла" in read.text and "Найденные шапки" in read.text and "MATCH_NOT_CONFIGURED" in read.text
    # step 3: skip the columns, the site stays untouched
    assert client.get(f"/prices/{code}/step/3").status_code == 200
    skipped = post(client, f"/prices/{code}/step/3", action="next")
    assert skipped.status_code == 303 and skipped.headers["location"].startswith(f"/prices/{code}/step/4")
    # step 4: read the catalog, pick a real Bitrix field from the list, then «Проверить на примерах»
    no_snapshot = client.get(f"/prices/{code}/step/4")
    assert "Снимка каталога пока нет" in no_snapshot.text and "cond_manual_1" in no_snapshot.text
    assert post(client, "/prices/catalog/refresh", code=code).status_code == 303
    step4 = client.get(f"/prices/{code}/step/4")
    assert "Артикул Стербруст [ARTNUMBER], 1090" in step4.text and "возраст" in step4.text and "Jet (16857)" in step4.text
    saved = post(client, f"/prices/{code}/step/4", scope="product", brand_value="16857", brand_property_id="1140", cond_field_1="article",
                 cond_prop_1="48:1090", control_field="article", control_prop="48:1342", price_group="1", currency="RUB", min_change_ratio="0.01")
    assert saved.status_code == 303
    tested = post(client, f"/prices/{code}/test")
    assert tested.status_code == 303 and tested.headers["location"].startswith(f"/prices/{code}/step/5?run=")
    # step 5: counts, groups, downloads, the «На проверку» mark
    result = client.get(tested.headers["location"])
    assert result.status_code == 200
    assert all(text in result.text for text in ("Сопоставлено", "Не найдено", "На проверку", "Не обновляем", "Скачать XLSX для импорта", "Скачать отчёт",
                                                "Скачать исходник", "PROVERKA_", "пробный", "возраст"))
    run_id = int(re.search(r"run=(\d+)", tested.headers["location"]).group(1))
    download = client.get(f"/prices/{code}/runs/{run_id}/files/kda")
    assert download.status_code == 200 and "filename*=UTF-8''PROVERKA_" in download.headers["content-disposition"]
    assert client.get(f"/prices/{code}/runs/{run_id}/files/report").status_code == 200
    # the same file again: no new set-up needed
    again = client.post(f"/prices/{code}/upload", data={"csrf_token": token(client)}, files={"file": ("прайс.xls", DEREVO, XLS)}, follow_redirects=False)
    rid = int(again.headers["location"].rsplit("/", 1)[1])
    assert store.run(rid)["status"] == "READY" and store.run(rid)["trigger"] == "upload"
    assert "Тест · Прайс" in client.get("/prices").text and "Тестовый бренд" in client.get("/prices").text


def test_script_mode_is_shown_as_unavailable_without_a_button(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    page = client.get("/prices/jet-metall/step/3")
    assert "Режим «Вставить скрипт»" in page.text and "Недоступен: нет изолированного исполнителя" in page.text
    assert not re.search(r"<(button|input)[^>]*>[^<]*скрипт", page.text, re.I)
    assert "Своя обработка" in page.text and "Задание для ИИ" in page.text and "<число>" not in page.text.replace("&lt;число&gt;", "")


def test_recipe_flow_in_the_browser_and_rollback(tmp_path, monkeypatch):
    client, service, store, site, _ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    client.post("/prices/jet-metall/upload", data={"csrf_token": token(client), "wizard": "1"}, files={"file": ("ПРАЙС JET по металлу руб 01.09.26..xls", METALL, XLS)})
    page = client.get("/prices/jet-metall/step/3")
    assert "Применить эту версию к профилю" in page.text and "не проверен на файле" in page.text
    assert post(client, "/prices/jet-metall/recipe/apply", recipe_id=str(store.draft_recipe(service.profile_row("jet-metall")["id"])["id"])).status_code == 400   # untested
    tested = post(client, "/prices/jet-metall/recipe/test")
    assert tested.status_code == 303
    after = client.get("/prices/jet-metall/step/3")
    assert "прошла" in after.text and "Взято по позиции" in after.text
    draft_id = service.recipe_state("jet-metall")["draft"]["id"]
    assert post(client, "/prices/jet-metall/recipe/apply", recipe_id=str(draft_id)).status_code == 303
    assert "версия v1" in client.get("/prices/jet-metall/step/3").text
    bad = post(client, "/prices/jet-metall/recipe/save", recipe='{"schema":"price-recipe/1","fields":{},"script":"x"}')
    assert bad.status_code == 400
    assert post(client, "/prices/jet-metall/recipe/disable").status_code == 303


def test_columns_editor_buttons_without_javascript(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    code = "jet-derevo"
    on = post(client, f"/prices/{code}/step/3", custom_columns="on", action="save")
    assert on.status_code == 303
    page = client.get(f"/prices/{code}/step/3")
    assert "Выше" in page.text and "Ниже" in page.text and 'name="label_name"' in page.text
    moved = post(client, f"/prices/{code}/step/3", custom_columns="on", action="up:price", **{"label_article": "Код", "label_name": "Название", "label_price": "Цена"})
    assert moved.status_code == 303
    order = [c["key"] for c in service.profile_row(code)["config"]["columns"]["order"]]
    assert order == ["article", "price", "name"] and service.profile_row(code)["config"]["columns"]["order"][0]["label"] == "Код"
    hide_key = post(client, f"/prices/{code}/step/3", custom_columns="on", action="save", hide_article="on")
    assert hide_key.status_code == 400                                              # the key column cannot be hidden
    reset = post(client, f"/prices/{code}/step/3", custom_columns="on", action="reset")
    assert reset.status_code == 303 and service.profile_row(code)["config"]["columns"] is None


def test_duplicate_profile_and_links_through_the_browser(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    client.post("/prices/jet-derevo/upload", data={"csrf_token": token(client)}, files={"file": ("ПРАЙС JET дерево 01.11.2026.xls", DEREVO, XLS)})
    copy = post(client, "/prices/jet-derevo/duplicate", title="JET · Дерево 2")
    assert copy.status_code == 303 and copy.headers["location"].startswith("/prices/jet-derevo-2/step/2")
    link = post(client, "/prices/jet-derevo/links", key="JR099", kind="product", target_id="5001")
    assert link.status_code == 303
    assert post(client, "/prices/jet-derevo/links", key="JR099", kind="product", target_id="abc").status_code == 400
    assert post(client, "/prices/jet-derevo/links", key="JR099", kind="product", target_id="424242").status_code == 400
    confirm = post(client, "/prices/jet-derevo/confirm", reason="KDA готов", kda_profiles_confirmed="on", kda_product_profile_id="11", kda_offer_profile_id="12")
    assert confirm.status_code == 303 and service.profile_row("jet-derevo")["config"]["draft"] is False


# ----------------------------------------------------------------------------- permissions of every route

MANAGE_POSTS = [
    "/prices/brands", "/prices/new", "/prices/templates/jet", "/prices/templates/maihong", "/prices/catalog/refresh",
    "/prices/jet-derevo/step/1", "/prices/jet-derevo/step/2", "/prices/jet-derevo/step/3", "/prices/jet-derevo/step/4",
    "/prices/jet-derevo/recipe/save", "/prices/jet-derevo/recipe/test", "/prices/jet-derevo/recipe/apply",
    "/prices/jet-derevo/recipe/rollback", "/prices/jet-derevo/recipe/disable",
    "/prices/jet-derevo/links", "/prices/jet-derevo/links/confirm", "/prices/jet-derevo/links/remove", "/prices/jet-derevo/confirm", "/prices/jet-derevo/duplicate",
    "/prices/kami-main/settings",
    "/prices/jet-derevo/anything-new",  # an unlisted POST route fails closed
]
PROCESS_POSTS = ["/prices/jet-derevo/fetch", "/prices/jet-derevo/upload", "/prices/jet-derevo/test", "/prices/jet-derevo/runs/1/reprocess",
                 "/prices/brands/1/upload", "/prices/brands/1/fetch"]


def test_every_new_post_route_needs_manage_and_the_policy_agrees():
    for path in MANAGE_POSTS:
        assert request_permission(path, "POST") == "prices.manage", path
    for path in PROCESS_POSTS:
        assert request_permission(path, "POST") == "prices.process", path
    assert request_permission("/prices/new", "GET") == "prices.read" and request_permission("/prices/jet-derevo/step/3", "GET") == "prices.read"


def test_the_policy_covers_every_post_route_registered_under_prices(tmp_path, monkeypatch):
    """Walk the real route table: only the file actions are operator routes, everything else needs prices.manage."""
    *_, app = make_client(tmp_path, monkeypatch)
    paths = sorted({r.path for r in app.routes if getattr(r, "methods", None) and "POST" in r.methods and r.path.startswith("/prices")})
    assert len(paths) >= 19
    sample = lambda p: p.replace("{code}", "jet-derevo").replace("{run_id}", "1").replace("{brand_id}", "1").replace("{action}", "save")
    by_permission = {}
    for path in paths:
        by_permission.setdefault(request_permission(sample(path), "POST"), set()).add(sample(path))
    assert set(by_permission) == {"prices.process", "prices.manage"}
    assert by_permission["prices.process"] == set(PROCESS_POSTS) - {"/prices/jet-derevo/runs/1/reprocess"} | {"/prices/jet-derevo/runs/1/reprocess"}
    assert by_permission["prices.process"] <= set(PROCESS_POSTS)
    assert {"/prices/brands", "/prices/new", "/prices/templates/jet", "/prices/templates/maihong", "/prices/jet-derevo/links/confirm",
            "/prices/catalog/refresh", "/prices/jet-derevo/links",
            "/prices/jet-derevo/duplicate", "/prices/jet-derevo/confirm", "/prices/jet-derevo/recipe/save"} <= by_permission["prices.manage"]


@pytest.mark.parametrize("path", MANAGE_POSTS[:-1])
def test_operator_with_process_only_cannot_use_a_manage_route(tmp_path, monkeypatch, path):
    client, service, store, *_ = make_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    service.create_from_templates(1)
    csrf_value = token(client)                                                      # opening /prices also creates the KAMI profile row
    before = (len(store.brands()), len(store.profiles()), [len(store.recipes(p["id"])) for p in store.profiles()], len(store.links_list), len(store.audit_events))
    response = client.post(path, data={"csrf_token": csrf_value, "name": "Чужой бренд", "title": "X", "brand_id": "1", "recipe": "{}",
                                       "key": "A", "target_id": "5001", "reason": "x", "recipe_id": "1"}, follow_redirects=False)
    assert response.status_code == 403, path
    after = (len(store.brands()), len(store.profiles()), [len(store.recipes(p["id"])) for p in store.profiles()], len(store.links_list), len(store.audit_events))
    assert before == after                                                         # nothing was created, changed or applied


@pytest.mark.parametrize("path", PROCESS_POSTS[:4])
def test_operator_can_still_process_files(tmp_path, monkeypatch, path):
    client, service, store, *_ = make_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"],
                                             yandex={"ПРАЙС JET дерево 01.11.2026.xls": DEREVO})
    service.create_from_templates(1)
    service.upload_and_process("jet-derevo", "ПРАЙС JET дерево 01.11.2026.xls", DEREVO, 1)
    files = {"file": ("ПРАЙС JET дерево 01.11.2026.xls", DEREVO, XLS)}
    response = client.post(path, data={"csrf_token": token(client)}, files=files if path.endswith("upload") else None, follow_redirects=False)
    assert response.status_code == 303, (path, response.status_code)


def test_operator_sees_the_pages_but_not_the_manage_buttons(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    service.create_from_templates(1)
    assert "Добавить прайс" not in client.get("/prices").text
    assert "prices.manage" in client.get("/prices/new").text
    step3 = client.get("/prices/jet-metall/step/3")
    assert step3.status_code == 200 and "disabled" in step3.text
    viewer, *_ = make_client(tmp_path / "v", monkeypatch, role="VIEWER")
    assert viewer.get("/prices/new").status_code == 403


@pytest.mark.parametrize("path", MANAGE_POSTS[:-1] + PROCESS_POSTS[:3])
def test_every_post_route_refuses_a_missing_csrf_token(tmp_path, monkeypatch, path):
    client, service, store, *_ = make_client(tmp_path, monkeypatch)
    service.create_from_templates(1)
    response = client.post(path, data={"csrf_token": "wrong", "name": "x"}, follow_redirects=False)
    assert response.status_code == 403
    assert len(store.brands()) == 1


def test_the_wizard_is_hidden_when_the_section_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv("PRICE_LISTS_ENABLED", raising=False)
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": "ADMIN", "is_active": True, "password_hash": hash_password(PASSWORD)}
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True, session_secret="qa-price-wizard-session-secret-long-enough")
    client = TestClient(app, base_url="https://testserver")
    client.post("/login", data={"username": "operator", "password": PASSWORD})
    assert client.get("/prices/new").status_code == 404


def test_profile_and_run_pages_of_a_wizard_profile_render_every_state(tmp_path, monkeypatch):
    client, service, store, site, _ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    blocked = client.post("/prices/jet-metall/upload", data={"csrf_token": token(client)},
                          files={"file": ("ПРАЙС JET по металлу руб 01.09.26..xls", METALL, XLS)}, follow_redirects=False)
    ok = client.post("/prices/jet-derevo/upload", data={"csrf_token": token(client)},
                     files={"file": ("ПРАЙС JET дерево 01.11.2026.xls", DEREVO, XLS)}, follow_redirects=False)
    ok_url, blocked_url = ok.headers["location"], blocked.headers["location"]
    page = client.get("/prices/jet-derevo")
    assert page.status_code == 200 and "черновик" in page.text and "На проверку" in page.text and "Скачать XLSX для импорта" in page.text
    assert "Дублировать профиль" in page.text and "Загрузить новый файл" in page.text
    for status in ("", "matched", "not_found", "review", "skipped", "not_in_price", "import"):
        run_page = client.get(f"{ok_url}?status={status}")
        assert run_page.status_code == 200, status
    review = client.get(f"{ok_url}?status=review").text
    assert "50000846T" in review and "на сайте несколько карточек с этим кодом" in review and "product:3003" in review
    assert "10000910SM" in review and "контрольное поле на сайте другое" in review and "10000910SX" in review
    blocked_page = client.get(blocked_url)
    assert "Результат не выдан" in blocked_page.text and "HEADER_REPEATED" in blocked_page.text
    index = client.get("/prices").text
    assert "JET" in index and "Яндекс Диск" in index and "2026-11-01" in index and "Заблокирован" in index
    kami = client.get("/prices/kami-main")
    assert kami.status_code == 200 and "Получить из Google и обработать" in kami.text           # КАМИ keeps its own page
    assert client.get("/prices/kami-main/step/2").status_code == 404                            # and is not a wizard profile


def test_brand_upload_reports_a_file_that_fits_no_profile(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    brand_id = service.profile_row("jet-derevo")["brand_id"]
    bad = client.post(f"/prices/brands/{brand_id}/upload", data={"csrf_token": token(client)},
                      files={"file": ("Неизвестный прайс.xls", DEREVO, XLS)}, follow_redirects=False)
    assert bad.status_code == 400 and "Не все файлы обработаны" in bad.text and "Неизвестный прайс.xls" in bad.text
    good = client.post(f"/prices/brands/{brand_id}/upload", data={"csrf_token": token(client)},
                       files={"file": ("ПРАЙС JET дерево 01.11.2026.xls", DEREVO, XLS)}, follow_redirects=False)
    assert good.status_code == 303 and good.headers["location"] == "/prices?notice=uploaded"


def test_kami_cannot_be_tested_through_the_wizard_route(tmp_path, monkeypatch):
    client, service, store, *_ = make_client(tmp_path, monkeypatch, role="OPERATOR", permissions=["prices.read", "prices.process"])
    csrf_value = token(client)
    pid = store.profile("kami-main")["id"]
    response = client.post("/prices/kami-main/test", data={"csrf_token": csrf_value}, follow_redirects=False)
    assert response.status_code == 400 and store.runs(pid) == []


def test_non_ascii_digits_in_forms_are_a_clean_error_not_a_crash(tmp_path, monkeypatch):
    client, *_ = make_client(tmp_path, monkeypatch)
    response = post(client, "/prices/new", brand_id="²", title="x")
    assert response.status_code == 400
