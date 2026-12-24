"""Queue and journal paging against a real scratch PostgreSQL (CI postgres job only)."""
import uuid

import psycopg
import pytest

from tests.test_kami_lifecycle_db import fixture  # noqa: F401 - pytest fixture with the scratch guard
from universal_supplier.control_plane.admin_store import PostgresAdminStore
from universal_supplier.control_plane.collection_filters import journal_rows_for_export
from universal_supplier.control_plane.store import PostgresControlPlaneStore, ProductFilters


class SharedConnection:
    """The rows live in the fixture transaction (rolled back after the test), so the stores must read it."""
    def __init__(self, connection): self.connection = connection
    def __enter__(self): return self
    def __exit__(self, *error): return False
    def cursor(self, **options): return self.connection.cursor(row_factory=psycopg.rows.dict_row, **options)


@pytest.fixture
def stores(fixture, monkeypatch):  # noqa: F811
    admin, panel = PostgresAdminStore(fixture["config"]), PostgresControlPlaneStore(fixture["config"])
    for store in (admin, panel):
        monkeypatch.setattr(store, "_connect", lambda: SharedConnection(fixture["c"]))
    code = fixture["c"].execute("SELECT code FROM suppliers WHERE id=%s", (fixture["other_supplier"],)).fetchone()[0]
    return fixture["c"], admin, panel, code, fixture["other_supplier"]


def add_cases(c, supplier, count):
    """Equal timestamps, mixed priorities, statuses and reasons."""
    c.execute("""WITH p AS (INSERT INTO source_products(supplier_id,external_id,external_id_is_stable,name,brand_raw,source_url,first_seen_at,last_seen_at,last_success_at)
          SELECT %s,'q'||n,true,'Queue '||n,'QBrand','https://example.invalid/q/'||n,now(),now(),now() FROM generate_series(1,%s) n RETURNING id,substr(external_id,2)::int AS n)
        INSERT INTO review_cases(source_product_id,priority_rank,priority_reason,automatic_decision,lifecycle_status,source_identity_fingerprint,source_identity_snapshot)
          SELECT id,1+n%%4,'r',CASE WHEN n%%2=0 THEN 'CONFLICT' ELSE 'REVIEW_EXISTING' END,CASE WHEN n%%5=0 THEN 'POSTPONED' ELSE 'OPEN' END,repeat('0',64),'{}' FROM p""", (supplier, count))


@pytest.mark.parametrize("count", [0, 199, 200, 201, 253])
def test_all_pages_equal_the_export(stores, count):
    c, admin, _, code, supplier = stores
    add_cases(c, supplier, count)
    for extra in ({}, {"decision": "CONFLICT"}, {"status": "POSTPONED"}):
        scope = {"supplier": code, **extra}
        export = [r["id"] for r in admin.review_cases(**scope)]
        first = admin.review_page(page=1, page_size=25, **scope)
        paged = [r["id"] for n in range(1, first["pages"] + 1) for r in admin.review_page(page=n, page_size=25, **scope)["items"]]
        assert paged == export and len(set(export)) == first["total"] == len(export)
        assert admin.review_page(page=9999, page_size=25, **scope)["page"] == first["pages"]
    assert len(admin.review_cases(supplier=code)) == count


def test_next_case_walks_the_whole_queue_once(stores):
    c, admin, _, code, supplier = stores
    add_cases(c, supplier, 253)
    order = [r["id"] for r in admin.review_cases(supplier=code, decision="CONFLICT") if r["lifecycle_status"] == "OPEN"]
    walked = [order[0]]
    while len(walked) <= len(order):
        walked.append(admin.next_review_case(walked[-1], supplier=code, decision="CONFLICT"))
    assert walked == order + order[:1]
    postponed = [r["id"] for r in admin.review_cases(supplier=code, status="POSTPONED")]
    assert admin.next_review_case(postponed[0], supplier=code, status="POSTPONED") == postponed[1]
    assert admin.next_review_case(order[0], supplier=code, status="RESOLVED") is None
    assert admin.next_review_case(order[0], supplier="absent") is None


@pytest.mark.parametrize("count", [99, 100, 101, 130])
def test_journal_pages_total_and_export_agree(stores, count):
    c, _, panel, code, supplier = stores
    c.execute("""INSERT INTO crawl_runs(supplier_id,crawl_type,status,started_at,finished_at)
        SELECT %s,'full',CASE WHEN n%%2=0 THEN 'succeeded' ELSE 'partial' END,'2026-12-01 00:00+00'::timestamptz+(n/10)*interval '1 minute',now() FROM generate_series(1,%s) n""", (supplier, count))
    c.execute("""INSERT INTO crawl_jobs(supplier_id,trigger_type,crawl_type,status,scheduled_for,settings_snapshot,created_at)
        VALUES(%s,'manual','full','cancelled',now(),'{}'::jsonb,'2026-12-01 00:01+00')""", (supplier,))
    for status, expected in (("", count + 1), ("partial", (count + 1) // 2), ("cancelled", 1)):
        assert panel.filtered_runs_total(status=status, supplier=code) == expected
        for order in ("oldest", "newest"):
            paged = [(r["entry_type"], r["id"]) for offset in range(0, expected, 50)
                     for r in panel.filtered_runs(status=status, supplier=code, oldest=order == "oldest", limit=50, offset=offset)]
            export = [(r["entry_type"], r["id"]) for r in journal_rows_for_export(panel, status=status, supplier=code, order=order)]
            assert paged == export and len(set(paged)) == expected


def test_search_finds_a_brand(stores):
    c, _, panel, code, supplier = stores
    c.execute("""INSERT INTO source_products(supplier_id,external_id,external_id_is_stable,name,brand_raw,source_url,first_seen_at,last_seen_at,last_success_at)
        VALUES(%s,'b1',true,'No marker','Zebrand','https://example.invalid/b',now(),now(),now())""", (supplier,))
    assert panel.products(ProductFilters(supplier=code, search="zebra"))["total"] == 1
    assert panel.products(ProductFilters(supplier=code, search=uuid.uuid4().hex))["total"] == 0
