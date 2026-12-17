"""Price wizard on a real scratch PostgreSQL: migration 030 on a copy at 027, constraints, store, full run.

Same opt-in as the other scratch-DB suites (never RC): KAMI_LIFECYCLE_TEST_DB + loopback container.
"""
from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
import pytest

from price_wizard_support import FIX, FakeSite, make_service
from test_kami_lifecycle_db import DB, ScratchConfig, scratch_config
from test_price_lists_service import make_service as make_kami_service
from test_price_wizard_kami_regression import BASELINE_KDA_DIGEST
from universal_supplier.price_lists.generic import jet_profiles, maihong_profiles
from universal_supplier.price_lists.profile import KAMI_PROFILE
from universal_supplier.price_lists.store import BrandExists, FileStorage, PostgresPriceListStore, ProfileExists

ROOT = Path(__file__).resolve().parents[1]
DEREVO = (FIX / "jet_derevo_small.xls").read_bytes()
DEREVO_NAME = "ПРАЙС JET дерево 01.11.2026.xls"


def price_columns(connection):
    return connection.execute("""SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
                                 WHERE table_schema='public' AND table_name LIKE 'price\\_%' ORDER BY table_name, ordinal_position""").fetchall()


def need_scratch():
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    return scratch_config()


@pytest.fixture
def pg():
    config = need_scratch()
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        c.execute("INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES('kami','КАМИ','https://kami-stanki.ru/','kami') ON CONFLICT(code) DO NOTHING")
    return PostgresPriceListStore(config), config


def test_wizard_store_constraints_and_methods(pg, tmp_path):
    store, config = pg
    token = uuid.uuid4().hex[:8]
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        matching_brands = c.execute("SELECT count(*) FROM brands").fetchone()[0]
    assert store.approved_brand_aliases() is not None
    brand_id = store.create_brand(f"Бренд {token}", f"бренд {token}", None)
    with pytest.raises(BrandExists):
        store.create_brand(f"БРЕНД {token}", f"бренд {token}", None)
    wood = jet_profiles()[0][0].with_changes(code=f"jet-d-{token}")
    store.create_profile(wood, brand_id, "yandex_disk", "https://disk.yandex.ru/d/icwQOJTzzqoeM", None)
    with pytest.raises(ProfileExists):
        store.create_profile(wood, brand_id, "manual", "", None)
    row = store.profile(wood.code)
    assert row["supplier_id"] is None and row["supplier_code"] is None and row["brand_name"] == f"Бренд {token}"
    assert row["config"]["kind"] == "generic" and row["source_kind"] == "yandex_disk"
    assert wood.code in {p["code"] for p in store.profiles()}                       # KAMI (supplier) and brand profiles are listed together
    assert [p["code"] for p in store.profiles_of_brand(brand_id)] == [wood.code]
    pid = row["id"]
    # one ACTIVE and one DRAFT recipe per profile
    first = store.save_recipe_draft(pid, {"schema": "price-recipe/1"}, "a" * 64, None)
    second = store.save_recipe_draft(pid, {"schema": "price-recipe/1", "x": 1}, "b" * 64, None)
    assert (first["version"], second["version"]) == (1, 2) and store.draft_recipe(pid)["id"] == second["id"]
    assert store.recipe(first["id"])["state"] == "RETIRED"
    store.activate_recipe(pid, second["id"], None)
    third = store.save_recipe_draft(pid, {"schema": "price-recipe/1", "x": 2}, "c" * 64, None)
    assert store.active_recipe(pid)["id"] == second["id"] and store.draft_recipe(pid)["id"] == third["id"]
    store.activate_recipe(pid, third["id"], None)
    assert store.active_recipe(pid)["id"] == third["id"] and store.recipe(second["id"])["state"] == "RETIRED"
    store.activate_recipe(pid, second["id"], None)                                    # roll back to an older version
    assert store.active_recipe(pid)["id"] == second["id"]
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        with pytest.raises(psycopg.errors.UniqueViolation):
            c.execute("UPDATE price_profile_recipes SET state='ACTIVE', activated_at=now() WHERE id=%s", (third["id"],))
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("INSERT INTO price_profile_recipes(profile_id,version,body,sha256,state) VALUES (%s,99,'{}','d','BOGUS')", (pid,))
        with pytest.raises(psycopg.errors.CheckViolation):                            # a profile needs a brand or a supplier
            c.execute("INSERT INTO price_profiles(code,source_kind) VALUES (%s,'manual')", (f"orphan-{token}",))
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("INSERT INTO price_profiles(code,source_kind,brand_id) VALUES (%s,'ftp',%s)", (f"badsrc-{token}", brand_id))
    # links: one active link per code
    store.save_link(pid, "JR099", "product", 5001, None)
    store.save_link(pid, "JR099", "product", 5002, None)
    assert store.links(pid)["JR099"]["target_id"] == 5002
    store.deactivate_link(pid, "JR099")
    assert store.links(pid) == {}
    # runs: new trigger, report file, .xls source and generic rows
    start = store.start_run(pid, "test", None, date(2026, 12, 17))
    assert start.profile.kind == "generic"
    storage = FileStorage(tmp_path / "files")
    name, sha, size = storage.write(start.run_id, "source", b"BODY", "xls")
    store.add_file(start.run_id, "source", "a.xls", name, sha, size)
    name, sha, size = storage.write(start.run_id, "report", b"R")
    store.add_file(start.run_id, "report", "r.xlsx", name, sha, size)
    store.add_generic_rows(start.run_id, [{"sheet": "Лист1", "source_row": 14, "row_key": "JRM80712M", "status": "UPDATE", "target_kind": "product",
                                           "target_id": 118575, "parent_id": None, "values": {"price": "170000", "_candidates": ["product:118575"]},
                                           "source_values": {"name": "HVBS"}, "reasons": [], "warnings": ["ARTICLE_WAS_NUMBER"]}])
    store.finish_run(start.run_id, "READY", summary={"stage": "full"})
    rows = store.generic_rows(start.run_id)
    assert rows[0]["values"]["price"] == "170000" and rows[0]["warnings"] == ["ARTICLE_WAS_NUMBER"] and rows[0]["source_row"] == 14
    assert store.last_with_status(pid, ("READY",), exclude_triggers=("test",)) is None       # test runs never count
    assert store.last_with_status(pid, ("READY",))["id"] == start.run_id
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("INSERT INTO price_run_files(run_id,kind,filename,storage_name,sha256,size_bytes) VALUES (%s,'source','x','1/source.exe','e',1)", (start.run_id,))
    # snapshot
    sid = store.add_snapshot(datetime.now(timezone.utc), [1090, 1342], {"products": 1}, b"[]", b'{"properties":[],"brands":[]}', storage)
    latest = store.latest_snapshot()
    assert latest["id"] >= sid and latest["property_ids"] == [1090, 1342] or latest["id"] > sid
    assert storage.read_snapshot(sid, "items", __import__("hashlib").sha256(b"[]").hexdigest()) == b"[]"
    with psycopg.connect(**config.kwargs(), autocommit=True) as c:                       # a price brand never touches the matching `brands`
        assert c.execute("SELECT count(*) FROM brands").fetchone()[0] == matching_brands


def test_full_wizard_run_on_postgres(pg, tmp_path):
    store, config = pg
    token = uuid.uuid4().hex[:8]
    service, _, site = make_service(tmp_path)
    service.store = store
    service.snapshots.store = store
    brand, _ = service.create_brand(None, f"Jet {token}")
    wood = jet_profiles()[0][0].with_changes(code=f"jet-w-{token}", title=f"JET · Дерево {token}", brand_name=f"Jet {token}")
    row = service.create_profile(None, brand["id"], wood.title, profile=wood)
    run = service.upload_and_process(row["code"], DEREVO_NAME, DEREVO, None)
    assert run["status"] == "READY", run
    rows = {r["row_key"]: r for r in store.generic_rows(run["id"], limit=1000) if r["row_key"]}
    assert rows["JR043"]["status"] == "UPDATE" and rows["JR043"]["target_id"] == 1001
    assert rows["50000846T"]["status"] == "REVIEW" and sorted(rows["50000846T"]["values"]["_candidates"]) == ["product:3001", "product:3002", "product:3003"]
    assert set(store.run_files(run["id"])) == {"source", "report", "kda"}
    assert store.run_files(run["id"])["source"]["storage_name"].endswith("source.xls")
    name, body = service.file(run["id"], "kda")
    assert name.startswith("PROVERKA_") and len(body) > 100
    assert service.store.latest_snapshot()["counts"]["products"] == len(site.products)


def test_maihong_links_currency_and_stock_on_postgres(pg, tmp_path):
    """Stage 3 needs no migration: links, per-row currency, flags and numbers in the report go through the same tables."""
    from price_wizard_support import product
    from test_price_maihong import CARDS, NAME, PRICE, PRICES, A, B, Cbr
    store, config = pg
    token = uuid.uuid4().hex[:8]
    service, _, site = make_service(tmp_path, FakeSite(CARDS, prices=PRICES), cbr=Cbr())
    service.store = store
    service.snapshots.store = store
    brand, _ = service.create_brand(None, f"Майхонг {token}")
    mh = maihong_profiles()[0][0].with_changes(code=f"mh-{token}", title=f"Майхонг {token} · Прайс", brand_name=f"Майхонг {token}")
    row = service.create_profile(None, brand["id"], mh.title, source_kind="manual", source_ref="", profile=mh)
    first = service.upload_and_process(row["code"], NAME, PRICE, None)
    assert first["status"] == "READY" and first["summary"]["statuses"]["flag_LINK_REQUIRED"] == 7
    assert service.confirm_hints(row["code"], None, first["id"], [A, B])["saved"] == 2
    links = store.links(row["id"])
    assert {k: v["target_id"] for k, v in links.items()} == {A: 7001, B: 7002}
    second = service.upload_and_process(row["code"], NAME, PRICE, None)
    assert second["status"] == "READY" and second["fx"]["rates"][0]["currency"] == "CNY"       # jsonb round trip
    rows = {r["row_key"]: r for r in store.generic_rows(second["id"], limit=1000) if r["row_key"]}
    assert rows[A]["status"] == "UPDATE" and rows[A]["values"]["_price_rub"] == "3938750" and rows[A]["values"]["_currency"] == "CNY"
    assert rows[B]["source_values"]["wh_free"] == "5" and rows[B]["values"]["wh_free"] == "5"
    store.deactivate_link(row["id"], A)
    assert A not in store.links(row["id"]) and B in store.links(row["id"])


def test_migration_030_on_a_copy_at_027_keeps_kami_working(tmp_path):
    base = need_scratch()
    name = f"price_wizard_mig_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(**base.kwargs(), autocommit=True)
    admin.execute(f'CREATE DATABASE "{name}"')
    try:
        config = ScratchConfig(base.host, base.port, name, base.user, base.password, "disable")
        with psycopg.connect(**config.kwargs(), autocommit=True) as c:
            for path in sorted((ROOT / "migrations").glob("[0-9][0-9][0-9]_*.sql")):
                if path.name < "028":
                    c.execute(path.read_text(encoding="utf-8"))
            # KAMI data as it exists on production at 027
            c.execute("INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES('kami','КАМИ','https://kami-stanki.ru/','kami')")
            supplier = c.execute("SELECT id FROM suppliers WHERE code='kami'").fetchone()[0]
            profile = c.execute("INSERT INTO price_profiles(code,supplier_id,source_kind,source_ref) VALUES('kami-main',%s,'google_sheets','x') RETURNING id", (supplier,)).fetchone()[0]
            version = c.execute("INSERT INTO price_profile_versions(profile_id,config,config_sha256) VALUES(%s,%s::jsonb,%s) RETURNING id",
                                (profile, __import__("json").dumps(KAMI_PROFILE.as_dict()), KAMI_PROFILE.digest())).fetchone()[0]
            c.execute("UPDATE price_profiles SET current_version_id=%s WHERE id=%s", (version, profile))
            run = c.execute("INSERT INTO price_runs(profile_id,profile_version_id,trigger,status,run_date,finished_at) VALUES(%s,%s,'fetch','READY',now(),now()) RETURNING id", (profile, version)).fetchone()[0]
            c.execute("INSERT INTO price_run_rows(run_id,article_key,article,status,reserve,kimry) VALUES(%s,'МК437505','МК 437505','UPDATE',1,2)", (run,))
            c.execute((ROOT / "migrations" / "030_price_wizard.sql").read_text(encoding="utf-8"))
            # old rows are untouched and still readable; the new constraints allow what 027 forbade
            assert c.execute("SELECT count(*) FROM price_run_rows WHERE run_id=%s", (run,)).fetchone()[0] == 1
            assert c.execute("SELECT brand_id, supplier_id FROM price_profiles WHERE code='kami-main'").fetchone() == (None, supplier)
            c.execute("INSERT INTO price_runs(profile_id,profile_version_id,trigger,status,run_date,finished_at) VALUES(%s,%s,'test','FAILED',now(),now())", (profile, version))
            with pytest.raises(psycopg.errors.CheckViolation):
                c.execute("INSERT INTO price_runs(profile_id,profile_version_id,trigger,status,run_date,finished_at) VALUES(%s,%s,'bogus','FAILED',now(),now())", (profile, version))
            migrated = price_columns(c)
        # schema.sql applied to an empty database gives the same price tables as 001..030 applied one by one
        fresh = f"{name}_schema"
        admin.execute(f'CREATE DATABASE "{fresh}"')
        try:
            with psycopg.connect(**ScratchConfig(base.host, base.port, fresh, base.user, base.password, "disable").kwargs(), autocommit=True) as c2:
                c2.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
                assert price_columns(c2) == migrated and len(migrated) > 60
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{fresh}" WITH (FORCE)')
        # KAMI still runs end to end on the migrated copy and gives the pinned digest
        store = PostgresPriceListStore(config)
        service, _, _ = make_kami_service(tmp_path)
        service.store = store
        service.snapshots.store = store
        service.ensure_default_profiles()
        result = service.fetch_and_process("kami-main", None)
        assert result["status"] == "READY" and result["kda_content_sha256"] == BASELINE_KDA_DIGEST
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def test_a_snapshot_whose_files_cannot_be_written_leaves_no_row(pg, tmp_path):
    store, config = pg

    class BrokenStorage(FileStorage):
        def write_snapshot(self, snapshot_id, part, body):
            raise OSError("disk full")
    before = store.latest_snapshot()
    with pytest.raises(OSError):
        store.add_snapshot(datetime.now(timezone.utc), [1], {}, b"[]", b"{}", BrokenStorage(tmp_path / "x"))
    after = store.latest_snapshot()
    assert (before or {}).get("id") == (after or {}).get("id")
