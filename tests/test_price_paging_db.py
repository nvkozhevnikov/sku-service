"""Price-list run rows on a real scratch PostgreSQL (CI postgres job only)."""
import uuid
from datetime import date

import psycopg

from test_price_wizard_db import pg  # noqa: F401 - pytest fixture with the scratch guard
from universal_supplier.price_lists.generic import jet_profiles

ROWS = 100_001  # one more than the former limit


def start(store, title):
    name = f"{title} {uuid.uuid4().hex[:8]}"
    profile = jet_profiles()[0][0].with_changes(code=name.replace(" ", "-").lower())
    store.create_profile(profile, store.create_brand(name, name.lower(), None), "manual", "", None)
    return store.start_run(store.profile(profile.code)["id"], "upload", None, date(2026, 12, 24)).run_id


def test_generic_rows_are_filtered_before_the_page_is_cut(pg):  # noqa: F811
    store, config = pg
    run = start(store, "Paging")
    try:
        with psycopg.connect(**config.kwargs(), autocommit=True) as c:
            c.execute("""INSERT INTO price_run_generic_rows(run_id,row_key,status,target_kind,target_id,"values")
                SELECT %s,'K'||n,CASE WHEN n=%s THEN 'REVIEW' WHEN n%%4=0 THEN 'NOT_IN_PRICE' ELSE 'UPDATE' END,
                       CASE WHEN n<%s THEN 'product' END,CASE WHEN n<%s THEN n END,
                       CASE WHEN n=%s THEN '{"_candidates":["offer:900001","product:1"]}'::jsonb ELSE '{}'::jsonb END
                FROM generate_series(1,%s) n""", (run, ROWS, ROWS, ROWS, ROWS, ROWS))
        assert [r["row_key"] for r in store.generic_rows(run, "REVIEW")] == [f"K{ROWS}"]
        assert store.generic_row_count(run) == ROWS and store.generic_row_count(run, ("UPDATE", "NO_CHANGE")) == 75_000
        assert [r["row_key"] for r in store.generic_rows(run, limit=500, offset=100_000)] == [f"K{ROWS}"]
        pages = [r["id"] for offset in range(0, 2000, 500) for r in store.generic_rows(run, ("UPDATE",), limit=500, offset=offset)]
        assert len(set(pages)) == 2000 and pages == sorted(pages)
        cards = store.listed_cards(run)
        assert len(cards) == 75_001 and "offer:900001" in cards and "product:99999" in cards and "product:4" not in cards
    finally:
        store.finish_run(run, "FAILED", error_code="TEST")
        with psycopg.connect(**config.kwargs(), autocommit=True) as c:
            c.execute("DELETE FROM price_run_generic_rows WHERE run_id=%s", (run,))


def test_kami_views(pg):  # noqa: F811
    store, config = pg
    run = start(store, "Kami")
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        c.execute("""INSERT INTO price_run_rows(run_id,article_key,article,status,site_price)
            SELECT %s,n,n,CASE WHEN n=5001 THEN 'CONFLICT' WHEN n%%2=0 THEN 'UPDATE' ELSE 'NO_PRICE' END,
                   CASE WHEN n=4999 THEN 10 WHEN n%%3=0 THEN 0 END FROM generate_series(1,5001) n""", (run,))
    store.finish_run(run, "FAILED", error_code="TEST")
    for view, expected in (("", 5001), ("UPDATE", 2500), ("CONFLICT", 1), ("ON_REQUEST", 1), ("absent", 0)):
        rows = store.run_rows(run, view)
        assert len(rows) == store.run_row_count(run, view) == expected, view
        assert [r["id"] for r in rows][500:1000] == [r["id"] for r in store.run_rows(run, view, limit=500, offset=500)]
    assert store.run_rows(run, "ON_REQUEST")[0]["article"] == "4999" and store.run_rows(run, "CONFLICT")[0]["article"] == "5001"
