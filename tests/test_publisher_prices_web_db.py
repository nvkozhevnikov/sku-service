"""Pages «Публикации → Цены» on the scratch database: rights, CSRF, the operator's path, exports, no secret on any page."""
from __future__ import annotations

import io
import re

import pytest
from fastapi.testclient import TestClient

from publisher.prices import codes
from publisher_prices_support import leaked, scratch, w  # noqa: F401 - fixtures
from test_automation_admin import PASSWORD, Store as PanelStub
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import hash_password
from universal_supplier.control_plane.web import create_app

HASH = hash_password(PASSWORD)


@pytest.fixture
def login(w, monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLISHER_ENABLED", "YES")
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    monkeypatch.setattr("publisher.web.build_price_store", lambda ctx: w.panel)
    monkeypatch.setattr("publisher.web.build_channel_service", lambda ctx, switches: None)
    monkeypatch.setattr("publisher.web.build_client_store", lambda ctx: None)

    def go(*permissions, role="VIEWER"):
        user = {"id": w.user, "username": "operator", "display_name": "QA", "role": role, "is_active": True, "password_hash": HASH}
        if role != "ADMIN":
            user["permissions"] = frozenset(permissions)
        app = create_app(store=PanelStub(), admin_store=InMemoryAdminStore([user]), auth_required=True, session_secret="qa-publisher-session-secret-long-enough")
        client = TestClient(app, base_url="https://testserver", headers={"Origin": "https://testserver"})
        assert client.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
        return client
    return go


def token(client, path="/publisher/prices"):
    found = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    return found.group(1) if found else ""


def post(client, path, csrf, **data):
    return client.post(path, data={"csrf_token": csrf, **data}, follow_redirects=False)


FORM = {"title": "Пилот", "mode": "rest_manual", "price_type": "RRP", "markup": "1", "vat_rate": "20", "rounding": "0,01", "max_fx_age_days": "3", "freshness_hours": "48",
        "review_change_pct": "15", "min_change_pct": "0", "max_changed_share": "100", "max_rows_drop_share": "30", "max_items_per_run": "200", "plan_ttl_minutes": "60",
        "schedule_kind": "off", "schedule_time": ""}


def test_the_whole_path_of_the_administrator_through_the_pages(w, login):
    s = w.supplier(); good, jump = w.card(s, "1100"), w.card(s, "3000"); w.card(s, "10", status="REVIEW")
    client = login(role="ADMIN")
    csrf = token(client)
    made = post(client, "/publisher/prices/rules", csrf, scope=s["scope"])
    page = made.headers["location"].split("?")[0]
    rule = int(page.rsplit("/", 1)[1])
    first = client.get(page).text
    assert "Внешний импорт" in first and "действуют только после сохранения" in first and "&lt;b&gt;" in first and f"<b>{s['code']}" not in first
    refused = post(client, page + "/settings", csrf, **FORM)
    assert refused.status_code == 409 and "после передачи владения" in refused.text
    assert post(client, page + "/owner", csrf, owner="sku_rest", note="Проверили импорт в KDA").status_code == 409       # no tick
    assert post(client, page + "/owner", csrf, owner="sku_rest", note="Проверили импорт в KDA", confirmed="1").status_code == 303
    assert post(client, page + "/settings", csrf, **{**FORM, "freshness_hours": "много"}).status_code == 409
    assert post(client, page + "/settings", csrf, **{**FORM, "regional_3": "1", "regional_4": "1"}).status_code == 303 and not w.panel.rule(rule)["rule"].create_first_price
    assert post(client, page + "/settings", csrf, **{**FORM, "create_first_price": "1"}).status_code == 303 and w.panel.rule(rule)["rule"].create_first_price
    assert post(client, page + "/settings", csrf, **{**FORM, "regional_3": "1", "regional_4": "1"}).status_code == 303
    assert client.get(page).text.count('" value="1" checked') == 2 and w.panel.rule(rule)["rule"].regional_groups == (3, 4)
    assert post(client, page + "/settings", csrf, **FORM).status_code == 303 and w.panel.rule(rule)["rule"].regional_groups == ()
    assert post(client, page + "/check", csrf).status_code == 303
    plan = w.work()["plan_id"]
    url = f"/publisher/prices/plans/{plan}"
    text = client.get(url).text
    for piece in ("Требуют сопоставления", "Записать цены", "первый запуск профиля", "1 100,00", "Сопоставить"):
        assert piece in text, piece
    needs = client.get(url + "?bucket=needs_match").text
    assert "Позиции: 1" in needs and client.get(url + f"?q={good['sku']}").text.count("Карточка SKU-") == 1
    sha = re.search(r'name="content_sha256" value="([0-9a-f]{64})"', text).group(1)
    assert post(client, url + "/approve", csrf, content_sha256=sha, which="green").status_code == 409                      # no confirmation
    assert w.site.updates == []
    assert post(client, url + "/approve", csrf, content_sha256=sha, which="green", confirmed="1").status_code == 303
    run = w.work()["run_id"]
    result = client.get(f"/publisher/prices/runs/{run}").text
    assert "записано и проверено чтением" in result and "1100.00" in result and "Вернуть прежние цены" in result
    item = next(i["id"] for i in w.panel.items(plan) if i["result_code"] == "APPLIED_VERIFIED")
    back = post(client, f"/publisher/prices/runs/{run}/revert", csrf, which="selected", confirmed="1", **{f"item_{item}": "1"})
    w.work()
    assert "ОТКАТ" in client.get(back.headers["location"]).text and w.site.base(good["site"]) == "1000.00"
    overview = client.get("/publisher/prices").text
    assert "Пилот" in overview and "Цены на сайте" in overview
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(client.get(url + "/export").content))
    assert book["Результат применения"].max_row == 3 and book["Нужна связь"].max_row == 2                              # one written, one not selected
    csv = client.get(url + "/export?sheet=changes&code=THRESHOLD_REVIEW").content.decode("utf-8-sig")
    assert len(csv.splitlines()) == 2 and jump["sku"] in csv
    for page_url in ("/publisher/prices", page, url, f"/publisher/prices/runs/{run}"):
        assert not leaked(client.get(page_url).text), page_url


def test_regional_prices_are_shown_on_the_plan_and_the_run(w, login):
    s = w.supplier(); card = w.card(s, "1100", site="1000"); w.site.price(card["site"], 3, "950"); w.site.price(card["site"], 4, "1000")
    plan = w.check(w.rule(s, regional_groups=[3, 4]))
    client = login(role="ADMIN")
    text = client.get(f"/publisher/prices/plans/{plan['id']}").text
    assert "MSK: 950,00" in text and "SPB: 1 000,00" in text and "и MSK, SPB" in text and codes.text("REGIONAL_DIFFERS") in text
    lines = client.get(f"/publisher/prices/plans/{plan['id']}/export?sheet=changes").content.decode("utf-8-sig").splitlines()
    assert dict(zip(lines[0].split(";"), lines[1].split(";")))["MSK на сайте"] == "950.00"
    w.site.script = ["ok", "error200"]
    run = w.write(plan, [i["id"] for i in w.panel.items(plan["id"])])["run"]
    text = client.get(f"/publisher/prices/runs/{run['id']}").text
    assert codes.text("PARTIAL") in text and "MSK: 1100.00" in text and "Вернуть прежние цены" in text and 'name="item_' in text


def test_a_first_price_is_shown_and_has_no_rollback_button(w, login):
    s, item = w.supplier(), w.next_id()
    w.site.product(item, None, extra=False)
    w.card(s, "1100", site=None, site_id=item)
    rule = w.rule(s, create_first_price=True)
    client = login(role="ADMIN")
    assert 'name="create_first_price" value="1" checked' in client.get(f"/publisher/prices/rules/{rule}").text
    plan = w.check(rule)
    url = f"/publisher/prices/plans/{plan['id']}"
    text = client.get(url).text
    assert "нет цены" in text and codes.text("FIRST_PRICE") in text and 'name="item_' in text
    assert codes.text("FIRST_PRICE") in client.get(url + "/export?sheet=changes").content.decode("utf-8-sig")
    run = w.write(plan, [i["id"] for i in w.panel.items(plan["id"])])["run"]
    text = client.get(f"/publisher/prices/runs/{run['id']}").text
    assert "записано и проверено чтением" in text and "нет цены" in text and "новая" in text and "Вернуть прежние цены" not in text


def test_the_parent_of_an_offer_is_shown_on_the_plan_the_run_and_in_the_export(w, login):
    top, offer = w.next_id(), w.next_id()
    w.site.product(top, "1000", type_="3"); w.site.offer(offer, top, "1000")
    plan = w.check(w.rule(w.price_list([("O", "UPDATE", "offer", offer, top, "1100", [])])))
    client = login(role="ADMIN")
    url = f"/publisher/prices/plans/{plan['id']}"
    assert f"товар {top}: 1 000,00 → 1 100,00" in client.get(url).text
    lines = client.get(url + "/export?sheet=changes").content.decode("utf-8-sig").splitlines()
    cells = dict(zip(lines[0].split(";"), lines[1].split(";")))
    assert (cells["Основная карточка"], cells["Её цена сейчас"], cells["Её цена после записи"]) == (str(top), "1000.00", "1100.00")
    text = client.get(f"/publisher/prices/runs/{w.write(plan)['run']['id']}").text
    assert "PARENT_FOLLOWED" in text and f"товар {top}: 1 000,00 → 1 100,00" in text


def test_supplier_text_is_never_a_formula_or_markup(w, login):
    s = w.supplier(); card = w.card(s)
    w.conn.execute("UPDATE source_products SET name = %s WHERE id = %s", ('=HYPERLINK("http://x")<script>alert(1)</script>', card["sp"]))
    plan = w.check(w.rule(s))
    client = login("publisher.read")
    url = f"/publisher/prices/plans/{plan['id']}"
    text = client.get(url).text
    assert "<script>alert(1)" not in text
    from openpyxl import load_workbook
    cells = [c for row in load_workbook(io.BytesIO(client.get(url + "/export").content))["Изменения"].rows for c in row if str(c.value).startswith("=")]
    assert cells and all(c.data_type == "s" for c in cells)
    assert "'=HYPERLINK" in client.get(url + "/export?sheet=changes").content.decode("utf-8-sig")


def test_each_right_opens_only_its_own_buttons(w, login):
    s = w.supplier(); w.card(s)
    rule = w.rule(s)
    plan = w.write(w.check(rule))
    run, new = plan["run"]["id"], w.check(rule)["id"]
    base = "/publisher/prices"
    actions = {f"{base}/connection/check": "draft", f"{base}/rules/{rule}/check": "draft", f"{base}/plans/{new}/cancel": "draft",
               f"{base}/plans/{new}/approve": "approve", f"{base}/rules/{rule}/stop": "approve", f"{base}/target/disable": "approve", f"{base}/runs/{run}/reconcile": "approve",
               f"{base}/rows/1/accept": "approve", f"{base}/rules/{rule}/auto/revoke": "approve", f"{base}/runs/{run}/revert": "revert",
               f"{base}/rules/{rule}/auto": "standing_rules.manage", f"{base}/rules/{rule}/settings": "rules.manage", f"{base}/rules/{rule}/owner": "rules.manage",
               f"{base}/target/enable": "rules.manage", f"{base}/target/rate": "rules.manage", f"{base}/rules": "rules.manage", f"{base}/priority": "rules.manage",
               f"{base}/locks": "rules.manage", f"{base}/locks/1/remove": "rules.manage", f"{base}/something-new": "rules.manage"}
    for right in ("read", "draft", "approve", "revert", "rules.manage", "standing_rules.manage"):
        client = login("publisher.read", f"publisher.{right}")
        assert client.get(base).status_code == 200
        for path, needed in actions.items():                         # without a CSRF token: 403 «no right» differs from the CSRF refusal by its text
            answer = client.post(path, data={}, follow_redirects=False)
            assert answer.status_code in (400, 403, 404), (right, path, answer.status_code)
            refused_by_right = "Защитный токен" not in answer.text and answer.status_code == 403
            assert refused_by_right == (needed != right) or answer.status_code == 404, (right, path, answer.status_code)
    assert login("matching.read").get(base).status_code == 403
    assert w.conn.execute("SELECT count(*) AS n FROM publisher.price_jobs WHERE status = 'queued'").fetchone()["n"] == 0


def test_a_reader_sees_no_buttons(w, login):
    s = w.supplier(); w.card(s)
    rule = w.rule(s)
    plan = w.check(rule)
    client = login("publisher.read")
    for path in ("/publisher/prices", f"/publisher/prices/rules/{rule}", f"/publisher/prices/plans/{plan['id']}"):
        text = client.get(path).text
        for button in ("Проверить цены</button>", "Записать цены</button>", "Сохранить и утвердить</button>", "Стоп</button>", "Остановить всю запись", "Включить цель</button>"):
            assert button not in text, (path, button)
