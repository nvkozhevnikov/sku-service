from fastapi.testclient import TestClient

from universal_supplier.control_plane.source_jobs import RUNTIME_SOURCES
from universal_supplier.control_plane.store import (
    PostgresControlPlaneStore,
    ProductFilters,
    UnavailableControlPlaneStore,
)
from universal_supplier.control_plane.web import create_app
from universal_supplier.stage6e import InMemoryStage6EService


class PanelStore(UnavailableControlPlaneStore):
    def suppliers(self):
        return [
            {"id": 1, "name": "Новый источник", "code": "newer", "products": 2,
             "last_status": "succeeded", "last_crawl": "2026-12-02T11:00:00+03:00"},
            {"id": 2, "name": "Старый источник", "code": "older", "products": 1,
             "last_status": "partial", "last_crawl": "2026-11-02T11:00:00+03:00"},
            {"id": 3, "name": "Без истории", "code": "never", "products": 0},
        ]

    def runs(self, limit=100, job_status=None):
        return [
            {"id": 51, "supplier_name": "Старый источник", "supplier_code": "older",
             "entry_type": "job", "status": "running", "manual_job_expired": True},
            *({"id": i, "supplier_name": "Новый источник", "supplier_code": "newer",
               "entry_type": "run", "status": "partial", "started_at": f"2026-12-02T11:{i:02d}:00+03:00"}
              for i in range(50, -1, -1)),
        ]


def test_source_status_and_age_sort():
    client = TestClient(create_app(store=PanelStore("fixture"), auth_required=False))
    html = client.get("/suppliers").text
    assert html.index("/suppliers/3") < html.index("/suppliers/2") < html.index("/suppliers/1")
    html = client.get("/suppliers", params={"status": "partial", "order": "newest"}).text
    assert "/suppliers/2" in html and "/suppliers/1" not in html and "/suppliers/3" not in html


def test_every_enabled_adapter_can_be_shown_with_a_supplier_history_link():
    class AllSourceStore(PanelStore):
        def suppliers(self):
            return [
                {"id": i, "name": code, "code": code, "products": 0, "enabled": True}
                for i, code in enumerate(RUNTIME_SOURCES, start=1)
            ]

    client = TestClient(create_app(store=AllSourceStore("fixture"), auth_required=False))
    html = client.get("/suppliers").text
    assert html.count('class="source-card"') == len(RUNTIME_SOURCES)
    for i, code in enumerate(RUNTIME_SOURCES, start=1):
        assert f'href="/suppliers/{i}"' in html
        assert f'href="/runs?supplier={code}&amp;order=newest"' in html


def test_runs_keeps_filter_and_order_after_paging():
    client = TestClient(create_app(store=PanelStore("fixture"), auth_required=False))
    path = "/runs?status=partial&supplier=newer&order=oldest"
    first = client.get(path).text
    assert first.index('id="run-0"') < first.index('id="run-49"')
    assert 'id="run-50"' not in first and 'id="job-51"' not in first
    assert "status=partial&amp;supplier=newer&amp;order=oldest&amp;page=2" in first
    second = client.get(path + "&page=2").text
    assert 'id="run-50"' in second and 'id="run-49"' not in second
    assert 'id="job-51"' not in client.get("/runs?status=running").text
    assert 'id="job-51"' in client.get("/runs?status=lease_expired").text


def test_runs_remembers_selected_order_across_navigation_and_refresh():
    client = TestClient(create_app(store=PanelStore("fixture"), auth_required=False))
    client.get("/runs?order=newest")
    newest = client.get("/runs").text
    assert newest.index('id="run-50"') < newest.index('id="run-49"')
    oldest = client.get("/runs?order=oldest").text
    assert oldest.index('id="run-0"') < oldest.index('id="run-48"')
    for path in ("/runs", "/runs?status=partial", "/runs?order=invalid", "/runs?job_status=running"):
        assert 'value="oldest" selected' in client.get(path).text
    assert 'value="newest" selected' in client.get("/runs?order=newest").text


def test_properties_paginates_the_page_and_retains_summary():
    mappings = [{"id": i, "source_name": f"Параметр {i:03d}", "status": "UNMAPPED"}
                for i in range(51)]
    service = InMemoryStage6EService()
    service.mappings = mappings
    client = TestClient(create_app(store=PanelStore("fixture"), stage6e_service=service, auth_required=False))
    assert "Параметр 050" not in client.get("/properties").text
    second = client.get("/properties?page=2").text
    assert "Параметр 050" in second and "Параметр 049" not in second
    assert "Страница 2 из 2" in second
    assert len(service.property_dashboard()["mappings"]) == 51


def test_catalogue_reads_display_details_only_after_page_selection():
    class Connection:
        def __init__(self):
            self.queries = []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def cursor(self):
            return self

        def execute(self, sql, params):
            self.queries.append((sql, params))

        def fetchone(self):
            return {"total": 123}

        def fetchall(self):
            return []

    db = Connection()
    store = PostgresControlPlaneStore(None, connection_factory=lambda *args, **kwargs: db)
    assert store.products(ProductFilters(page=2, media="missing"))["pages"] == 3
    (count, _), (page, params) = db.queries
    assert "product_media" in count and "offer_commercial_observations" not in count
    select_ids, details = page.split("SELECT sp.id,sp.external_id", 1)
    assert "LIMIT %s OFFSET %s" in select_ids and "offer_commercial_observations" not in select_ids
    assert "offer_commercial_observations" in details and params == [50, 50]
