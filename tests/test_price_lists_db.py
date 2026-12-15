"""Price lists on a real scratch PostgreSQL (migration 027). Same opt-in as the other scratch-DB suites."""
from __future__ import annotations

import os
import uuid
from datetime import date

import psycopg
import pytest

from test_kami_lifecycle_db import DB, scratch_config
from test_price_lists_service import make_service, NOW
from universal_supplier.price_lists.profile import KAMI_PROFILE
from universal_supplier.price_lists.store import PostgresPriceListStore, ProfileBusy


@pytest.fixture
def pg_store():
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    config = scratch_config()
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        c.execute("INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES('kami','КАМИ','https://kami-stanki.ru/','kami') "
                  "ON CONFLICT(code) DO NOTHING")
        supplier = c.execute("SELECT id FROM suppliers WHERE code='kami'").fetchone()[0]
        token = uuid.uuid4().hex
        source = c.execute("""INSERT INTO source_products(supplier_id,external_id,external_id_is_stable,name,source_url,raw_data,
                                  first_seen_at,last_seen_at,last_success_at)
                              VALUES(%s,%s,true,'Станок у КАМИ','https://kami-stanki.ru/catalog/x/',
                                     '{"visible_supplier_codes":["МК 437505"]}'::jsonb,now(),now(),now()) RETURNING id""",
                           (supplier, "pl-" + token)).fetchone()[0]
        # Contract mode stores offers with active=false; an older crawl's price must not count.
        c.execute("""INSERT INTO offers(supplier_id,source_product_id,offer_kind,price,price_type,currency,
                         availability_normalized,first_seen_at,last_seen_at,last_success_at,active)
                     VALUES(%s,%s,'default',1600000,'retail','RUB','in_stock',now(),now(),now(),false),
                           (%s,%s,'variant',1500000,'retail','RUB','in_stock',now()-interval '9 days',
                            now()-interval '9 days',now()-interval '9 days',false)""", (supplier, source, supplier, source))
    yield PostgresPriceListStore(config), config, source


def test_full_run_on_postgres(pg_store, tmp_path):
    store, config, source = pg_store
    service, _, _ = make_service(tmp_path)
    service.store = store
    service.ensure_default_profiles()
    service.ensure_default_profiles()  # idempotent
    row = store.profile(KAMI_PROFILE.code)
    assert row["supplier_code"] == "kami" and row["config"]["code"] == KAMI_PROFILE.code
    items = [i for i in store.supplier_items("kami") if i.source_product_id == source]
    assert items and items[0].codes == ("МК 437505",) and str(items[0].price_rub) == "1600000.0000"

    run = service.fetch_and_process(KAMI_PROFILE.code, None)
    assert run["status"] == "READY", run
    assert run["fx"]["value"] == "12.3578" and run["summary"]["statuses"]["kda_products"] == 1
    assert set(store.run_files(run["id"])) == {"source", "summary", "kda", "site_snapshot"}
    rows = store.run_rows(run["id"])
    assert any(r["article"] == "МК 437505" and r["status"] == "UPDATE" and str(r["price_rub"]) == "1631230.00" for r in rows)
    assert store.has_run(row["id"], "fetch", run["run_date"])
    assert store.last_with_status(row["id"], ("READY",))["id"] == run["id"]

    again = service.reprocess(KAMI_PROFILE.code, run["id"], None)
    assert again["parent_run_id"] == run["id"] and again["fx"] == run["fx"]

    version = service.update_profile(KAMI_PROFILE.code, None, "тест", schedule_time="07:30")
    assert store.profile(KAMI_PROFILE.code)["current_version_id"] == version


def test_one_running_run_per_profile(pg_store, tmp_path):
    store, config, _ = pg_store
    profile_id = store.ensure_profile(KAMI_PROFILE, "google_sheets", "x")
    first = store.start_run(profile_id, "fetch", None, date(2026, 12, 14))
    with pytest.raises(ProfileBusy):
        store.start_run(profile_id, "fetch", None, date(2026, 12, 14))
    store.finish_run(first.run_id, "FAILED", error_code="TEST")
    second = store.start_run(profile_id, "upload", None, date(2026, 12, 14))
    store.finish_run(second.run_id, "FAILED", error_code="TEST")
    with pytest.raises(RuntimeError):
        store.finish_run(second.run_id, "READY")  # finished runs are not reopened
    with psycopg.connect(**config.kwargs(), autocommit=True) as c, pytest.raises(psycopg.errors.CheckViolation):
        c.execute("UPDATE price_runs SET status='READY', finished_at=NULL WHERE id=%s", (second.run_id,))
