"""Panel lists keep their filters in every link and never cut an export at the page size."""
import csv
import html
import io
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.queue import InMemoryJobQueue
from universal_supplier.control_plane.security import SessionSigner, hash_password
from universal_supplier.control_plane.store import DECISIONS, UnavailableControlPlaneStore
from universal_supplier.control_plane.web import create_app

SECRET = "list-paging-secret-value-at-least-32-bytes"
PASSWORD = "Correct-Horse-2026"
PASSWORD_HASH = hash_password(PASSWORD, salt=b"0123456789abcdef")
FILTERS = {"supplier": "kami", "brand": "JET & Co", "decision": "REVIEW_EXISTING", "search": "KMT", "quality_issue": "without_price"}


class ListStore(UnavailableControlPlaneStore):
    def __init__(self):
        super().__init__("fixture"); self.exported = []

    def suppliers(self): return [{"id": 1, "code": "kami", "name": "КАМИ"}, {"id": 2, "code": "optimum", "name": "Optimum"}]
    def filter_options(self): return {"suppliers": self.suppliers(), "brands": ["JET & Co"], "decisions": DECISIONS, "kinds": []}

    def products(self, filters):
        item = {"supplier_name": "КАМИ", "supplier_code": "kami", "external_id": "7", "name": "Станок"}
        return {"items": [item] * filters.page_size, "total": 253, "page": filters.page, "page_size": filters.page_size,
                "pages": -(-253 // filters.page_size)}

    def product(self, supplier, external): return {"supplier_name": "КАМИ", "external_id": external, "name": "Станок"}
    def iter_export_rows(self, filters, chunk_size=500): self.exported.append(filters); return iter(())

    def runs(self, limit=100, job_status=None):
        rows = [{"id": i, "entry_type": "run", "supplier_code": "kami" if i % 2 else "optimum", "supplier_name": "S", "status": "partial",
                 "started_at": "2026-12-02T11:00:00+03:00"} for i in range(130, 0, -1)]
        return rows if limit is None else rows[:limit]


def cases(count):
    return [{"id": i, "supplier_code": "kami" if i % 2 else "optimum", "supplier_name": "S", "external_id": str(i), "name": f"Товар {i}",
             "automatic_decision": "CONFLICT" if i % 3 else "REVIEW_EXISTING", "lifecycle_status": "OPEN", "priority_rank": 1,
             "priority_reason": "r", "brand_raw": "JET", "explanation": {}} for i in range(1, count + 1)]


def panel(count=0):
    admin = InMemoryAdminStore([{"id": 1, "username": "user1", "display_name": "U", "role": "ADMIN", "is_active": True, "password_hash": PASSWORD_HASH}], cases(count))
    store = ListStore()
    client = TestClient(create_app(store=store, queue=InMemoryJobQueue(), admin_store=admin, session_secret=SECRET, auth_required=True))
    assert client.post("/login", data={"username": "user1", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client, store, admin, SessionSigner(SECRET).read(client.cookies.get(SessionSigner.cookie_name))["csrf"]


def links(text, label):
    return [html.unescape(m) for m in re.findall(r'<a[^>]*href="([^"]*)"[^>]*>' + re.escape(label), text)]


def query(url): return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def post(client, url, csrf, **data):
    return client.post(url, data={"csrf_token": csrf, **data}, headers={"origin": "http://testserver"}, follow_redirects=False)


def test_product_links_keep_every_filter():
    client, store, _, _ = panel()
    page = client.get("/products", params={**FILTERS, "page": 2, "page_size": 25, "return_url": "https://evil.example"}).text
    for label, number in (("Первая", "1"), ("Назад", "1"), ("Далее", "3"), ("Последняя", "11")):
        assert query(links(page, label)[0]) == {**FILTERS, "page": number, "page_size": "25"}, label
    assert "Показано 26–50 из 253" in page and "evil.example" not in page
    assert '<option value="without_price" selected>' in page and links(page, "Сбросить") == ["/products"]
    assert query(links(page, "Скачать CSV")[0]) == FILTERS
    assert client.get(links(page, "Скачать CSV")[0]).status_code == 200
    assert store.exported[0].quality_issue == "without_price" and store.exported[0].brand == "JET & Co"
    card = client.get(links(page, "7")[0]).text
    assert query(links(card, "← Товары")[0]) == {**FILTERS, "page": "2", "page_size": "25"}


@pytest.mark.parametrize("total", [0, 199, 200, 201, 253])
def test_queue_pages_and_export_have_the_whole_filtered_set(total):
    client, _, _, _ = panel(total)
    seen, url = [], "/review?decision=CONFLICT&supplier=kami&page_size=25"
    while url:
        page = client.get(url).text
        assert '<option value="kami" selected>' in page and '<option value="CONFLICT" selected>' in page
        seen += re.findall(r'name="case_(\d+)"', page)
        url = next(iter(links(page, "Далее")), None)
    expected = [str(i) for i in range(1, total + 1) if i % 2 and i % 3]
    assert seen == expected
    body = client.get(links(page, "Скачать CSV")[0]).content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(body)))
    assert [r["id"] for r in rows if r.get("id")] == expected


def test_decision_opens_the_next_case_of_the_same_queue():
    client, _, admin, csrf = panel(253)
    scope = "supplier=optimum&decision=CONFLICT&page=2&page_size=25"
    page = client.get("/review?" + scope).text
    first = re.search(r'<a href="(/review/(\d+)\?[^"]*)"><strong>', page)
    card = client.get(html.unescape(first[1])).text
    assert query(links(card, "← Очередь проверки")[0]) == query("?" + scope)
    action = html.unescape(re.search(r'action="(/review/\d+/decision[^"]*)"', card)[1])
    answer = post(client, action, csrf, decision_class="POSTPONED")
    order = [c["id"] for c in cases(253) if c["supplier_code"] == "optimum" and c["automatic_decision"] == "CONFLICT"]
    target = urlsplit(answer.headers["location"])
    assert answer.status_code == 303 and target.path == f"/review/{order[order.index(int(first[2])) + 1]}"
    assert query(answer.headers["location"]) == {**query("?" + scope), "saved": "1"}
    assert len(admin._decisions) == 1


def test_last_case_returns_to_the_filtered_queue_and_bad_filter_writes_nothing():
    client, _, admin, csrf = panel(2)
    for bad in ("assignee=abc", "page=0", "page_size=7"):
        assert post(client, "/review/1/decision?" + bad, csrf, decision_class="POSTPONED").status_code == 400
        assert post(client, "/review/bulk?" + bad.replace("assignee=abc", "page=x"), csrf, bulk_action="postpone", case_1="1").status_code == 400
    assert admin._decisions == []
    answer = post(client, "/review/1/decision?supplier=kami&return_url=//evil.example", csrf, decision_class="POSTPONED")
    assert answer.headers["location"] == "/review?supplier=kami&saved=1"


def test_bulk_action_returns_to_the_same_page():
    client, _, _, csrf = panel(253)
    page = client.get("/review?supplier=kami&page=2").text
    action = html.unescape(re.search(r'action="(/review/bulk[^"]*)"', page)[1])
    answer = post(client, action, csrf, bulk_action="postpone", case_101="101")
    assert answer.headers["location"] == "/review?supplier=kami&page=2&bulk_saved=1"


def test_run_export_has_the_whole_filtered_journal():
    client, _, _, _ = panel()
    page = client.get("/runs?supplier=kami&order=oldest").text
    link = links(page, "CSV")[0]
    assert query(link) == {"supplier": "kami", "order": "oldest"}
    def ids(url): return [r["id"] for r in csv.DictReader(io.StringIO(client.get(url).content.decode("utf-8-sig")))]
    assert ids(link) == [str(i) for i in range(1, 131, 2)]
    assert ids("/exports/runs.csv") == [str(i) for i in range(130, 0, -1)]
