"""Stage E1 on a real scratch PostgreSQL: migration 030, the read-only SKU reader, MCP clients, every tool against real rows."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row

from publisher import clients as clients_mod
from publisher.mcp_tools import ToolContext, registry
from publisher.sources.sku import PostgresSkuReader, like_pattern
from publisher_e1_support import mcp, rpc, site, tool
from supply_channels.store import PostgresChannelStore
from test_kami_lifecycle_db import DB, scratch_config

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn():
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    with psycopg.connect(**scratch_config().kwargs(), autocommit=True, row_factory=dict_row) as c:
        yield c


def refused(conn, sql, *params):
    with pytest.raises(psycopg.errors.Error):
        with conn.transaction():
            conn.execute(sql, params)


class World:
    """Two products of one supplier: ``linked`` (on the site, a card with a price, a photo, 6 properties) and ``loose`` (no site)."""

    def __init__(self, conn):
        self.tag = uuid.uuid4().hex[:8]
        self.code = f"e1s{self.tag}"
        q = conn.execute
        self.supplier = q("INSERT INTO suppliers(code, name, base_url, adapter_name) VALUES (%s,%s,'https://e1.example.com','supply_channels') RETURNING id",
                          (self.code, f"E1 <i>{self.tag}</i>")).fetchone()["id"]
        self.brand = q("INSERT INTO brands(normalized_name) VALUES (%s) RETURNING id", (f"acme{self.tag}",)).fetchone()["id"]
        self.linked = q("INSERT INTO catalog_products(name, brand_id) VALUES (%s,%s) RETURNING id", (f"Дрель {self.tag}", self.brand)).fetchone()["id"]
        self.loose = q("INSERT INTO catalog_products(name, brand_id) VALUES (%s,%s) RETURNING id", (f"Пила {self.tag}", self.brand)).fetchone()["id"]
        q("INSERT INTO catalog_product_identifiers(catalog_product_id, identifier_type, normalized_value, raw_value, brand_id, source_kind) "
          "VALUES (%s,'manufacturer_article',%s,%s,%s,'test')", (self.linked, f"art{self.tag}", f"ART-{self.tag}", self.brand))
        self.card = self._card(conn, self.linked, f"SKU-{self.tag}-1", "1000", 5, photos=1, props=6, desc=400)
        self.card2 = self._card(conn, self.loose, f"SKU-{self.tag}-2", "900", 1, photos=0, props=0, desc=0)
        self.card3 = self._card(conn, None, f"SKU-{self.tag}-3", "800", 2, photos=0, props=0, desc=0)
        self.site_id = f"9{int(self.tag[:6], 16)}"
        q("""INSERT INTO sterbrust_products(sterbrust_product_id, catalog_product_id, name, normalized_name, product_url, snapshot_hash,
                 first_seen_at, last_seen_at, last_synced_at, normalized_brand, category_name, active)
             VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
          (self.site_id, self.linked, f"Дрель {self.tag}", f"drel {self.tag}", f"https://sterbrust.com/p/{self.site_id}", "h" * 64, NOW, NOW, NOW,
           f"acme{self.tag}", f"Дрели {self.tag}"))
        q("""INSERT INTO sterbrust_products(sterbrust_product_id, catalog_product_id, name, normalized_name, product_url, snapshot_hash,
                 first_seen_at, last_seen_at, last_synced_at, normalized_brand, category_name, active)
             VALUES (%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
          (f"8{self.site_id}", f"Чужой {self.tag}", f"chuzhoy {self.tag}", f"https://sterbrust.com/p/8{self.site_id}", "h" * 64, NOW, NOW, NOW,
           f"zz{self.tag}", f"Разное {self.tag}"))
        q("""INSERT INTO supply_channels.supplier_channels(supplier_id, channel_kind, connector, source_ref, writer_mode, enabled)
             VALUES (%s,'HTTP_FEED','http_feed','https://e1.example.com/feed.csv?key=SECRETKEY','external',false)""", (self.supplier,))
        self.channel = q("SELECT id FROM supply_channels.supplier_channels WHERE supplier_id=%s", (self.supplier,)).fetchone()["id"]

    def _card(self, conn, catalog_id, sku, price, qty, *, photos, props, desc):
        q = conn.execute
        card = q("""INSERT INTO source_products(supplier_id, catalog_product_id, sku, name, source_url, description_text, first_seen_at, last_seen_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                 (self.supplier, catalog_id, sku, f"Карточка {sku}", f"https://e1.example.com/{sku}?t=SECRETKEY", "d" * desc or None, NOW, NOW)).fetchone()["id"]
        q("""INSERT INTO offers(supplier_id, source_product_id, price, currency, availability_normalized, quantity, first_seen_at, last_seen_at)
             VALUES (%s,%s,%s,'RUB','in_stock',%s,%s,%s)""", (self.supplier, card, Decimal(price), qty, NOW, NOW))
        for position in range(photos):
            q("INSERT INTO product_media(source_product_id, media_type, source_url, position, first_seen_at, last_seen_at) "
              "VALUES (%s,'image',%s,%s,%s,%s)", (card, f"https://e1.example.com/{sku}/{position}.jpg", position, NOW, NOW))
        for position in range(props):
            q("INSERT INTO product_properties(source_product_id, raw_name, raw_value, position) VALUES (%s,%s,'v',%s)", (card, f"p{position}", position))
        return card


@pytest.fixture
def world(conn):
    return World(conn)


@pytest.fixture
def reader():
    return PostgresSkuReader(scratch_config())


# ------------------------------------------------------------------ migration 030

def test_migration_030_columns_defaults_and_checks(conn):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    scope = f"t{uuid.uuid4().hex[:6]}"
    row = conn.execute("INSERT INTO publisher.price_rules(target_id, scope, price_type) VALUES (%s,%s,'RRP') RETURNING vat_rate, dealer_markup, markup",
                       (target, scope)).fetchone()
    assert (row["vat_rate"], row["dealer_markup"]) == (Decimal("0.2000"), None)
    conn.execute("UPDATE publisher.price_rules SET vat_rate=0.10, dealer_markup=1.35 WHERE target_id=%s AND scope=%s", (target, scope))
    refused(conn, "UPDATE publisher.price_rules SET vat_rate=1 WHERE target_id=%s AND scope=%s", target, scope)
    refused(conn, "UPDATE publisher.price_rules SET vat_rate=-0.1 WHERE target_id=%s AND scope=%s", target, scope)
    refused(conn, "UPDATE publisher.price_rules SET dealer_markup=0 WHERE target_id=%s AND scope=%s", target, scope)
    conn.execute("DELETE FROM publisher.price_rules WHERE target_id=%s AND scope=%s", (target, scope))


# ------------------------------------------------------------------ the reader

def test_the_reader_connection_cannot_write(reader, world):
    with reader._connect() as c:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("INSERT INTO brands(normalized_name) VALUES ('nope')")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("UPDATE publisher.price_rules SET markup = 2")
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("DELETE FROM publisher.mcp_clients")
        assert c.execute("SHOW default_transaction_read_only").fetchone()["default_transaction_read_only"] == "on"


def test_search_finds_by_name_brand_article_supplier_and_escapes_wildcards(reader, world):
    for query in (f"Дрель {world.tag}", f"acme{world.tag}", f"ART-{world.tag}", f"SKU-{world.tag}-1", world.code):
        ids = {r["id"] for r in reader.search_products(query)}
        assert world.linked in ids, query
    assert {r["id"] for r in reader.search_products(f"acme{world.tag}")} == {world.linked, world.loose}
    assert reader.search_products("%") == [] and reader.search_products("_____________________") == []
    assert like_pattern("50%_x\\") == "%50\\%\\_x\\\\%"
    row = next(r for r in reader.search_products(f"Дрель {world.tag}") if r["id"] == world.linked)
    assert row["site_product_id"] == world.site_id and row["supplier_cards"] == 1


def test_product_card_has_identifiers_site_cards_and_offers(reader, world):
    product = reader.product(world.linked)
    assert product["brand"] == f"acme{world.tag}" and [i["raw_value"] for i in product["identifiers"]] == [f"ART-{world.tag}"]
    assert product["site"][0]["sterbrust_product_id"] == world.site_id
    card = product["cards"][0]
    assert (card["supplier_code"], card["properties"], card["images"], card["description_len"], card["writer_mode"]) == (world.code, 6, 1, 400, "external")
    assert card["offers"][0]["price"] == Decimal("1000.0000") and card["offers"][0]["quantity"] == Decimal("5.0000")
    assert reader.product(2 ** 40) is None


def test_facts_and_gaps(reader, world):
    rows = {r["id"]: r for r in reader.facts_page(supplier=world.code, on_site_only=False)}
    assert set(rows) == {world.linked, world.loose}
    linked = rows[world.linked]
    assert (linked["images"], linked["properties"], linked["description_len"], linked["price"], linked["article"]) == (1, 6, 400, Decimal("1000.0000"), f"ART-{world.tag}")
    assert linked["site_product_id"] == world.site_id and linked["brand_seen_on_site"] is True and rows[world.loose]["site_product_id"] is None
    assert [r["id"] for r in reader.facts_page(supplier=world.code, on_site_only=True)] == [world.linked]
    assert [r["id"] for r in reader.facts_page(supplier=world.code, on_site_only=False, gap="no_images")] == [world.loose]
    assert [r["id"] for r in reader.facts_page(supplier=world.code, on_site_only=False, gap="few_properties")] == [world.loose]
    assert [r["id"] for r in reader.facts_page(product_ids=[world.linked, world.loose], brand=f"acme{world.tag}", on_site_only=False, gap="no_description")] == [world.loose]
    assert [r["sterbrust_product_id"] for r in reader.unmatched_site_products(100, 0) if r["brand"] == f"zz{world.tag}"] == [f"8{world.site_id}"]


def test_coverage_by_supplier_brand_and_section(reader, world):
    supplier = next(r for r in reader.coverage("supplier", 100) if r["key"] == world.code)
    assert (supplier["total"], supplier["linked"], supplier["matched"]) == (3, 2, 1)            # three cards, two linked, one reaches the site
    brand = {r["key"]: r for r in reader.coverage("brand", 100)}
    assert brand[f"acme{world.tag}"]["total"] == 1 and brand[f"acme{world.tag}"]["matched"] == 1
    assert brand[f"zz{world.tag}"]["matched"] == 0
    section = {r["key"]: r for r in reader.coverage("section", 100)}
    assert section[f"Дрели {world.tag}"]["matched"] == 1 and section[f"Разное {world.tag}"]["matched"] == 0
    with pytest.raises(ValueError):
        reader.coverage("weather")


def test_supplier_cards_and_totals(reader, world):
    supplier = reader.supplier(world.code)
    assert supplier["writer_mode"] == "external" and reader.supplier("no-such-supplier") is None
    cards = {c["sku"]: c for c in reader.supplier_cards(supplier["id"], 100, 0)}
    assert cards[f"SKU-{world.tag}-1"]["sterbrust_product_id"] == world.site_id and cards[f"SKU-{world.tag}-1"]["price"] == Decimal("1000.0000")
    assert cards[f"SKU-{world.tag}-2"]["sterbrust_product_id"] is None and cards[f"SKU-{world.tag}-3"]["catalog_product_id"] is None
    assert reader.supplier_totals(supplier["id"]) == {"total": 3, "linked": 2, "on_site": 1}


def test_target_state_policies_and_client_lookup(conn, reader, world):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    user = conn.execute("SELECT id FROM app_users LIMIT 1").fetchone() or conn.execute(
        "INSERT INTO app_users(username, display_name, password_hash, role) VALUES ('e1user','T','scrypt$x','ADMIN') RETURNING id").fetchone()
    ref = f"7{world.tag[:5]}".replace("a", "1").replace("b", "2").replace("c", "3").replace("d", "4").replace("e", "5").replace("f", "6")
    assert reader.target_state("product", ref) == {"locked": False, "locked_fields": [], "published": {}}
    conn.execute("INSERT INTO publisher.product_locks(target_id, target_ref_kind, target_ref_id, fields, reason, user_id) VALUES (%s,'product',%s,'{}','test',%s)",
                 (target, ref, user["id"]))
    conn.execute("INSERT INTO publisher.published_state(target_id, target_ref_kind, target_ref_id, field_key, value_hash, value) VALUES (%s,'product',%s,'price',%s,'1000')",
                 (target, ref, "a" * 64))
    state = reader.target_state("product", ref)
    assert state["locked"] is True and state["published"] == {"price": 1000}
    policies = reader.field_policies()
    assert {p["field_kind"] for p in policies["policies"]} >= {"price", "quantity", "code", "seo"} and policies["locked_products"] >= 1
    assert reader.plans(10, 0) == [] or isinstance(reader.plans(10, 0), list)
    assert reader.plan(2 ** 40) is None and reader.apply_run(2 ** 40) is None and reader.review_cases(["OPEN"], 10, 0) is not None
    conn.execute("DELETE FROM publisher.published_state WHERE target_ref_id=%s", (ref,))
    conn.execute("DELETE FROM publisher.product_locks WHERE target_ref_id=%s", (ref,))


# ------------------------------------------------------------------ clients

def test_client_store_issues_a_hashed_token_and_an_inactive_service_user(conn, reader):
    store = clients_mod.ClientStore(scratch_config())
    name = f"agent-{uuid.uuid4().hex[:6]}"
    client_id, token = store.issue(name, ["read", "draft"])
    row = conn.execute("SELECT c.*, u.username, u.role, u.is_active, u.password_hash FROM publisher.mcp_clients c JOIN app_users u ON u.id=c.user_id WHERE c.id=%s",
                       (client_id,)).fetchone()
    assert row["token_hash"] == clients_mod.hash_token(token) and token not in str(row) and list(row["scopes"]) == ["draft", "read"]
    assert (row["username"], row["role"], row["is_active"]) == (f"mcp-{name}", "VIEWER", False) and row["password_hash"].startswith("scrypt$")
    from universal_supplier.control_plane.security import verify_password
    assert verify_password("anything", row["password_hash"]) is False
    assert reader.client_by_hash(clients_mod.hash_token(token))["name"] == name and reader.client_by_hash("0" * 64) is None
    with pytest.raises(clients_mod.ClientError):
        store.issue(name)
    with pytest.raises(clients_mod.ClientError):
        store.issue(f"x{uuid.uuid4().hex[:6]}", ["approve"])
    store.touch(client_id)
    assert conn.execute("SELECT last_used_at FROM publisher.mcp_clients WHERE id=%s", (client_id,)).fetchone()["last_used_at"] is not None
    store.set_enabled(client_id, False)
    assert reader.client_by_hash(clients_mod.hash_token(token))["enabled"] is False
    assert any(c["id"] == client_id for c in store.list())


# ------------------------------------------------------------------ every tool against real rows

def test_every_tool_runs_against_the_real_schema(conn, reader, world):
    products = {700: {"id": world.site_id, "name": "Дрель", "active": "Y", "code": "drel", "quantity": "5", "type": "1", "iblockSectionId": "3",
                      "detailText": "t" * 400, "detailPicture": {"id": 1}}}
    ctx = ToolContext(sku=reader, channels=PostgresChannelStore(scratch_config(), connection_factory=lambda cfg, **kw: psycopg.connect(
        **cfg.kwargs(), options="-c default_transaction_read_only=on", **kw)),
                      site=site(products={int(world.site_id): products[700]}, prices={int(world.site_id): "1000"}))
    client, token = mcp(ctx, ("read",))

    def call(name, args=None):
        body = tool(client, token, name, args or {})["result"]
        assert body["structuredContent"].get("error") != "INTERNAL", (name, body)
        return body["structuredContent"]

    assert call("search_products", {"query": world.code})["items"]
    got = call("get_product", {"product_id": world.linked})
    assert got["cards"][0]["offers"] and "SECRETKEY" not in str(got)
    assert call("get_site_product", {"product_id": world.linked})["price"] == "1000.0000" or call("get_site_product", {"product_id": world.linked})["price"] == "1000"
    compared = call("compare_product", {"product_id": world.linked})
    assert {f["field"]: f["status"] for f in compared["fields"]}["price"] == "SAME"
    assert call("coverage_report", {"group_by": "supplier"})["rows"]
    assert call("coverage_report", {"group_by": "brand"})["rows"] and call("coverage_report", {"group_by": "section"})["rows"]
    report = call("readiness_report", {"supplier": world.code, "on_site_only": False})
    assert {i["id"]: i["color"] for i in report["items"]}[world.loose] == "red"
    assert call("find_gaps", {"kind": "no_images", "supplier": world.code, "on_site_only": False})["items"][0]["id"] == world.loose
    assert call("find_gaps", {"kind": "no_images", "supplier": world.code})["items"] == []          # the linked product has a photo
    assert call("find_gaps", {"kind": "site_unmatched"})["items"] is not None
    listed = call("list_channels")
    assert any(c["id"] == world.channel and c["source_host"] == "e1.example.com" for c in listed["items"]) and "SECRETKEY" not in str(listed)
    assert call("get_channel", {"channel_id": world.channel})["writer_mode"] == "external"
    rec = call("reconcile_supplier", {"supplier": world.code})
    statuses = {row["external_text"]["sku"]: row["status"] for row in rec["items"]}
    assert statuses == {f"SKU-{world.tag}-1": "SAME", f"SKU-{world.tag}-2": "NOT_ON_SITE", f"SKU-{world.tag}-3": "NOT_MATCHED"}
    assert rec["totals"] == {"total": 3, "linked": 2, "on_site": 1}
    call("list_review_cases"); call("list_plans"); call("get_field_policies")
    assert call("get_plan", {"plan_id": 2 ** 30})["error"] == "NOT_FOUND" and call("get_apply_run", {"run_id": 2 ** 30})["error"] == "NOT_FOUND"
    assert {"search_products", "compare_product", "reconcile_supplier"} <= set(registry())


def test_the_whole_tool_run_changed_nothing(conn, world):
    """The tool database connection is read-only; count rows of the tables a write would touch before and after a full tool run."""
    tables = ("publisher.plans", "publisher.plan_items", "publisher.apply_log", "publisher.mcp_clients", "offers", "source_products", "catalog_products")
    before = {t: conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in tables}
    ctx = ToolContext(sku=PostgresSkuReader(scratch_config()), site=None)
    client, token = mcp(ctx, ("read", "draft", "review_note"))
    for name in sorted(registry()):
        rpc(client, token, "tools/call", {"name": name, "arguments": {"product_id": world.linked, "query": world.code, "supplier": world.code,
                                                                       "channel_id": world.channel, "plan_id": 1, "run_id": 1, "kind": "no_images",
                                                                       "group_by": "supplier"}})
    assert {t: conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in tables} == before
