"""Price-list run pages: exact totals, every row reachable, links stay on the chosen group and run."""
import html
import re
from types import SimpleNamespace

import pytest

from test_price_wizard_web import DEREVO, XLS, make_client, post, token
from universal_supplier.price_lists import generic_match as GM


def generic(count, target_status="REVIEW"):
    """Only the last row has the status that the operator looks for."""
    return [{"id": i, "sheet": "Л", "source_row": i, "row_key": f"K{i}", "status": target_status if i == count else "UPDATE",
             "target_kind": None, "target_id": None, "parent_id": None, "values": {}, "source_values": {}, "reasons": [], "warnings": []}
            for i in range(1, count + 1)]


def walk(client, url):
    keys = []
    while url:
        page = client.get(url)
        assert page.status_code == 200
        keys += re.findall(r"<td>(K\d+)</td>", page.text)
        nxt = re.search(r'<a href="([^"]*)">Далее', page.text)
        url = html.unescape(nxt[1]) if nxt else None
    return keys, page.text


@pytest.fixture
def wood(tmp_path, monkeypatch):
    client, _, store, _, _ = make_client(tmp_path, monkeypatch)
    post(client, "/prices/templates/jet")
    urls = [client.post("/prices/jet-derevo/upload", data={"csrf_token": token(client)}, files={"file": ("ПРАЙС JET дерево 01.11.2026.xls", DEREVO, XLS)},
                        follow_redirects=False).headers["location"] for _ in range(2)]
    return client, store, [int(re.search(r"runs/(\d+)", u)[1]) for u in urls]


@pytest.mark.parametrize("count", [501, 5001, 20001])
def test_last_row_is_found_and_every_page_is_reachable(wood, count):
    client, store, (run, _) = wood
    store.generic_rows_by_run[run] = generic(count)
    page = client.get(f"/prices/jet-derevo/runs/{run}?status=review").text
    assert f"<td>K{count}</td>" in page and "Показано 1–1 из 1 " in page
    keys, last = walk(client, f"/prices/jet-derevo/runs/{run}?status=import" if count > 501 else f"/prices/jet-derevo/runs/{run}")
    expected = count - 1 if count > 501 else count
    assert keys == [f"K{i}" for i in range(1, expected + 1)] and f"из {expected} " in last
    assert "Показано 0–0 из 0 " in client.get(f"/prices/jet-derevo/runs/{run}?status=skipped").text
    assert f"<td>K{expected}</td>" in client.get(f"/prices/jet-derevo/runs/{run}?status={'import' if count > 501 else ''}&page=9999").text


def test_step_5_links_stay_on_the_chosen_run(wood):
    client, store, (old, new) = wood
    store.generic_rows_by_run[old] = generic(1001, "UPDATE")
    page = client.get(f"/prices/jet-derevo/step/5?run={old}&status=import").text
    links = [html.unescape(u) for u in re.findall(r'href="((?:/prices/jet-derevo/step/5)?\?[^"]*)"', page)]
    assert links and all(f"run={old}" in u for u in links)
    assert f"run={new}" not in page
    keys, _ = walk(client, f"/prices/jet-derevo/step/5?run={old}&status=import")
    assert len(keys) == 1001


def test_kami_run_pages(tmp_path, monkeypatch):
    client, service, store, _, _ = make_client(tmp_path, monkeypatch)
    client.get("/prices")
    from datetime import date
    run = store.start_run(store.profile("kami-main")["id"], "upload", None, date(2026, 12, 24)).run_id
    base = {"target_kind": None, "target_id": None, "parent_id": None, "source_places": "", "price_source": None, "price_rub": None,
            "change_ratio": None, "reserve": None, "kimry": None, "reasons": [], "warnings": []}
    store.rows[run] = [{**base, "article": f"K{i}", "status": "CONFLICT" if i == 5001 else "NO_PRICE" if i % 2 else "UPDATE",
                        "site_price": 10 if i == 4999 else 0} for i in range(1, 5002)]
    store.finish_run(run, "READY", summary={"sheets": {"Л": {}}, "columns": {}, "statuses": {}})
    url = f"/prices/kami-main/runs/{run}"
    assert "<td>K5001</td>" in client.get(url + "?status=CONFLICT").text
    on_request, _ = walk(client, url + "?status=ON_REQUEST")
    assert on_request == ["K4999"]
    assert walk(client, url)[0] == [f"K{i}" for i in range(2, 5001, 2)]
    assert len(walk(client, url + "?status=")[0]) == 5001


def test_not_in_price_counts_every_card():
    items = [SimpleNamespace(kind="product", id=i) for i in range(1, 5003)]
    matcher = SimpleNamespace(_brand="jet", snapshot=SimpleNamespace(items=items), in_scope=lambda item: True)
    assert [i.id for i in GM.not_in_price(matcher, {("product", 1)})] == list(range(2, 5003))
