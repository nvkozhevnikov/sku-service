"""A stateful fake of the site's REST and a small world in the scratch database for the E2.1 tests."""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from publisher.config import Switches
from publisher.prices.store import PanelStore, WorkerStore
from publisher.prices.worker import PriceWorker, Site
from test_kami_lifecycle_db import DB, scratch_config
from universal_supplier.control_plane.security import hash_password

ROOT = Path(__file__).resolve().parents[1]
READ_URL = "https://sterbrust.com/rest/19969/TESTREADNOTREAL/"
WRITE_URL = "https://sterbrust.com/rest/19970/TESTWRITENOTREAL/"
SECRETS = ("TESTREADNOTREAL", "TESTWRITENOTREAL", "/rest/")
ON = Switches(enabled=True, write_enable=True, standing_rules_enabled=True, targets_enabled=frozenset({"sterbrust_bitrix"}))
LIMITS = {"freshness_hours": 48, "review_change_pct": Decimal(15), "max_changed_share": Decimal(1), "max_rows_drop_share": Decimal("0.3"),
          "max_items_per_run": 200, "plan_ttl_minutes": 60}


class FakeSite:
    """Products, offers and price records.  ``script`` holds the behaviour of the next updates, one name per update."""

    def __init__(self):
        self.products, self.offers, self.prices = {}, {}, {}
        self.other = {}                              # everything E2.1 must not touch: old price, stock, properties ...
        self.script, self.updates, self.calls = [], [], []
        self.base_type, self.read_down, self.on_update, self.read_failures = 1, False, None, 0
        self.update_available = True
        self.parent_rule = "bitrix"                  # "off": the parent stays; a number: the parent gets that price
        self._price_id = 5000

    def product(self, item_id, price="1000", *, active=True, type_="1", currency="RUB", extra=True):
        self.products[int(item_id)] = {"id": str(item_id), "iblockId": "48", "name": f"Товар {item_id}", "active": "Y" if active else "N", "type": type_, "code": f"p{item_id}"}
        self.other[int(item_id)] = {"OLD_PRICE": "1500", "xmlId": f"xml-{item_id}", "quantity": "7", "article": f"A{item_id}"}
        return self._prices(item_id, price, currency, extra)

    def offer(self, item_id, parent, price="1000", *, active=True, available=True, currency="RUB"):
        self.offers[int(item_id)] = {"id": str(item_id), "iblockId": "80", "name": f"ТП {item_id}", "active": "Y" if active else "N", "parentId": {"value": str(parent)},
                                     "available": "Y" if available else "N"}
        self.other[int(item_id)] = {"OLD_PRICE": "1600", "xmlId": f"xml-{item_id}", "quantity": "3"}
        return self._prices(item_id, price, currency, True)

    def _prices(self, item_id, price, currency, extra):
        base = self.price(item_id, 1, price, currency) if price is not None else None
        if extra:
            self.price(item_id, 2, "777", currency)
        return base

    def price(self, item_id, group, price, currency="RUB", quantity_from=None, quantity_to=None):
        self._price_id += 1
        self.prices[self._price_id] = {"id": self._price_id, "productId": int(item_id), "catalogGroupId": group, "price": price, "currency": currency,
                                       "quantityFrom": quantity_from, "quantityTo": quantity_to}
        return self._price_id

    def base(self, item_id):
        return next(r["price"] for r in self.prices.values() if r["productId"] == int(item_id) and r["catalogGroupId"] == 1)

    def picture(self):
        return json.loads(json.dumps([self.products, self.offers, self.prices, self.other]))

    def _recalculate_parent(self, row):
        """Catalog\\Product\\Sku of the live site (read 25.12.2026): the lowest price among active offers in stock, or among all of them."""
        if row["productId"] not in self.offers or self.parent_rule == "off":
            return
        parent, group = int(self.offers[row["productId"]]["parentId"]["value"]), row["catalogGroupId"]
        family = [i for i, o in self.offers.items() if int(o["parentId"]["value"]) == parent]
        family = [i for i in family if self.offers[i]["active"] == self.offers[i]["available"] == "Y"] or family
        values = [r["price"] for r in self.prices.values() if r["productId"] in family and r["catalogGroupId"] == group]
        if not values:
            return
        price = min(values, key=Decimal) if self.parent_rule == "bitrix" else self.parent_rule
        own = [r for r in self.prices.values() if r["productId"] == parent and r["catalogGroupId"] == group]
        if own:
            own[0]["price"] = price
        else:
            self.price(parent, group, price)

    # ---- transports
    def read(self, url, payload):
        from universal_supplier.price_lists.site_reader import SiteReadError
        assert url.startswith(READ_URL), "a read goes through the read webhook"
        method = url[len(READ_URL):].strip("/")
        self.calls.append(method)
        if self.read_down or self.read_failures > 0:
            self.read_failures -= 1
            raise SiteReadError("SITE_HTTP_ERROR", "503")
        start = int(payload.get("start") or 0)
        wanted = payload.get("filter") or {}
        if method == "catalog.priceType.list":
            rows, key = [{"id": 2, "name": "Опт", "base": "N"}, {"id": self.base_type, "name": "BASE", "base": "Y"}], "priceTypes"
        elif method == "catalog.price.list":
            ids = wanted.get("productId")
            rows, key = [r for r in self.prices.values() if ids is None or r["productId"] in ids], "prices"
        elif method in ("catalog.product.list", "catalog.product.offer.list"):
            source, key = (self.products, "products") if method == "catalog.product.list" else (self.offers, "offers")
            ids = wanted.get("id")
            parents = wanted.get("parentId")
            rows = [r for i, r in sorted(source.items()) if (ids is None or i in ids) and (parents is None or int(r["parentId"]["value"]) in parents)]
        else:
            raise AssertionError(method)
        return {"result": {key: [dict(r) for r in rows[start:start + 50]]}, "total": len(rows)}

    def post(self, url, pairs):
        assert url.startswith(WRITE_URL), "a write goes through the write webhook"
        method, form = url[len(WRITE_URL):].strip("/"), dict(pairs)
        if method == "method.get":
            return 200, {"result": {"isExisting": True, "isAvailable": self.update_available}}
        if method == "catalog.price.add":
            return self._add(form)
        assert method == "catalog.price.update" and set(form) == {"id", "fields[price]", "fields[currency]"}, (method, form)
        what = self.script.pop(0) if self.script else "ok"
        row, new = self.prices[int(form["id"])], form["fields[price]"]
        self.updates.append((row["productId"], new, what))
        if self.on_update:
            self.on_update(row, new)
        if what in ("401", "403", "429", "500", "503"):
            return int(what), {"error": {"401": "NO_AUTH_FOUND", "403": "insufficient_scope", "429": "OPERATION_TIME_LIMIT", "500": "INTERNAL", "503": "QUERY_LIMIT_EXCEEDED"}[what],
                               "error_description": f"see {WRITE_URL}catalog.price.update"}
        if what == "error200":
            return 200, {"error": "0", "error_description": "Price is not exists"}
        if what == "denied200":
            return 200, {"error": "200040300020", "error_description": "Access Denied"}
        if what == "timeout_lost":
            raise TimeoutError(url)
        if what == "ok_not_written":
            return 200, {"result": {"price": {"id": row["id"]}}}
        row["price"] = new
        self._recalculate_parent(row)
        if what == "recalc":
            for other in self.prices.values():
                if other["productId"] == row["productId"] and other["catalogGroupId"] != 1:
                    other["price"] = "888"
        if what == "timeout_written":
            raise TimeoutError(url)
        return 200, {"result": {"price": {"id": row["id"], "price": new}}}


    def _add(self, form):
        """The first price of a card.  Like the live limiter, it refuses anything but a BASE in rubles for a card without prices."""
        assert set(form) == {"fields[productId]", "fields[catalogGroupId]", "fields[price]", "fields[currency]"}, form
        item, new = int(form["fields[productId]"]), form["fields[price]"]
        what = self.script.pop(0) if self.script else "ok"
        self.updates.append((item, new, what))
        if what == "403":
            return 403, {"error": "insufficient_scope"}
        if what == "429":
            return 429, {"error": "OPERATION_TIME_LIMIT"}
        if what == "error200" or form["fields[catalogGroupId]"] != "1" or form["fields[currency]"] != "RUB" or any(r["productId"] == item for r in self.prices.values()):
            return 200, {"error": "0", "error_description": "refused"}
        if what == "timeout_lost":
            raise TimeoutError
        price_id = self.price(item, 1, new)
        if what == "extra_type":
            self.price(item, 3, new)
        if what == "timeout_written":
            raise TimeoutError
        return 200, {"result": {"price": {"id": price_id}}}


class Clock:
    def __init__(self):
        self.value = datetime.now(timezone.utc)

    def __call__(self):
        return self.value

    def move(self, **kw):
        self.value += timedelta(**kw)


@pytest.fixture(scope="module")
def scratch():
    """A connection to the scratch database with the roles of the publisher.

    The scratch database has no roles, so the conditional grants of the migrations did not run: their list is applied here
    and the roles go away afterwards (other suites create them themselves).
    """
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    grants = json.loads((ROOT / "config" / "runtime_grants_publisher.json").read_text(encoding="utf-8"))
    with psycopg.connect(**scratch_config().kwargs(), autocommit=True, row_factory=dict_row) as conn:
        created = [r for r in ("publisher_app", "publisher_worker") if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (r,)).fetchone() is None]
        try:
            for role in created:
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
                for statement in grants["roles"][role]["statements"]:
                    conn.execute(statement)
            yield conn
        finally:
            for role in created:
                conn.execute(f"DROP OWNED BY {role}")
                conn.execute(f"DROP ROLE {role}")


@pytest.fixture
def w(scratch, tmp_path):
    world = World(scratch, tmp_path)
    world.close()
    scratch.execute("UPDATE publisher.targets SET enabled = true")
    yield world
    world.close()


def as_role(role):
    def connect(config, **kw):
        connection = psycopg.connect(**config.kwargs(), **kw)
        connection.execute(f"SET ROLE {role}")
        return connection
    return connect


class World:
    def __init__(self, conn, tmp_path):
        self.conn, self.tag, self.clock, self.site = conn, uuid.uuid4().hex[:8], Clock(), FakeSite()
        self.at = self.clock() - timedelta(hours=1)
        self.number = int(self.tag[:6], 16) * 1000 + 10_000_000
        self.user = conn.execute("INSERT INTO app_users(username, display_name, password_hash, role, is_active) VALUES (%s,'Тест',%s,'ADMIN',true) RETURNING id",
                                 (f"e2{self.tag}", hash_password('not-a-real-login-1A'))).fetchone()["id"]
        self.target = conn.execute("UPDATE publisher.targets SET enabled = true WHERE code = 'sterbrust_bitrix' RETURNING id").fetchone()["id"]
        (tmp_path / "read").write_text(READ_URL, encoding="utf-8")
        (tmp_path / "sterbrust_publisher_webhook").write_text(WRITE_URL, encoding="utf-8")
        self.env = {"PUBLISHER_SITE_READ_WEBHOOK_FILE": str(tmp_path / "read"), "PUBLISHER_SECRETS_DIR": str(tmp_path)}
        self.secrets, self.slept = tmp_path, []
        self.panel = PanelStore(scratch_config(), now=self.clock)
        self.worker = self.make_worker()

    def make_worker(self, switches=ON, **kw) -> PriceWorker:
        site = Site(self.env, reader_transport=self.site.read, post=self.site.post, sleep=lambda s: None, interval=0.0)
        return PriceWorker(WorkerStore(scratch_config(), connection_factory=as_role("publisher_worker")), site, switches, now=self.clock, sleep=self.slept.append, **kw)

    def next_id(self) -> int:
        self.number += 1
        return self.number

    # ---- sources
    def supplier(self, *, writer_mode="external", price_type="RRP", vat=True, currency="RUB", passport=True, run_status="succeeded"):
        q = self.conn.execute
        code = f"e2s{uuid.uuid4().hex[:8]}"
        sid = q("INSERT INTO suppliers(code, name, base_url, adapter_name) VALUES (%s,%s,'https://e2.example.com','supply_channels') RETURNING id", (code, f"E2 <b>{code}</b>")).fetchone()["id"]
        if passport:
            q("""INSERT INTO supply_channels.supplier_channels(supplier_id, channel_kind, connector, source_ref, writer_mode, price_type, vat_included, currency)
                 VALUES (%s,'HTTP_FEED','http_feed','https://e2.example.com/f.csv',%s,%s,%s,%s)""", (sid, writer_mode, price_type, vat, currency))
        run = q("INSERT INTO crawl_runs(supplier_id, crawl_type, status, started_at, finished_at) VALUES (%s,'full',%s,%s,%s) RETURNING id",
                (sid, run_status, self.at - timedelta(minutes=30), self.at + timedelta(minutes=30))).fetchone()["id"]
        return {"id": sid, "code": code, "scope": f"supplier:{code}", "run": run}

    def card(self, supplier, price="1100", *, site="1000", status="EXACT_MATCH", site_id=None, currency="RUB", at=None, raw=None, accepted=None, active=True, catalog=None):
        """One source position; ``site`` is the price of its card on the site, None for no site card."""
        q, at = self.conn.execute, at or self.at
        item = site_id
        linked = status in ("EXACT_MATCH", "HIGH_CONFIDENCE_MATCH")
        if linked and catalog is None:
            item = item or self.next_id()
            catalog = q("INSERT INTO catalog_products(name) VALUES (%s) RETURNING id", (f"Товар {item}",)).fetchone()["id"]
            q("""INSERT INTO sterbrust_products(sterbrust_product_id, catalog_product_id, name, normalized_name, product_url, snapshot_hash, first_seen_at, last_seen_at,
                   last_synced_at, active) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
              (str(item), catalog, f"Товар {item}", f"tovar {item}", f"https://sterbrust.com/p/{item}", "h" * 64, at, at, at))
            if site is not None and item not in self.site.products:
                self.site.product(item, site)
        sku = f"SKU-{uuid.uuid4().hex[:10]}"
        sp = q("""INSERT INTO source_products(supplier_id, catalog_product_id, sku, name, source_url, active, first_seen_at, last_seen_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
               (supplier["id"], catalog if linked else None, sku, f"Карточка {sku}", f"https://e2.example.com/{sku}", active, at, at)).fetchone()["id"]
        if status:
            q("""INSERT INTO product_matches(source_product_id, catalog_product_id, status, match_method, confidence_score, evidence, rule_version, auto_accepted, accepted_at)
                 VALUES (%s,%s,%s,'test',1,'{"test":true}','t',%s,%s)""", (sp, catalog if linked else None, status, linked if accepted is None else accepted, at if linked and accepted is not False else None))
        if price is not None or raw is not None:
            q("""INSERT INTO offers(supplier_id, source_product_id, price, currency, price_raw, availability_normalized, first_seen_at, last_seen_at, last_success_at)
                 VALUES (%s,%s,%s,%s,%s,'in_stock',%s,%s,%s)""", (supplier["id"], sp, None if price is None else Decimal(price), currency, raw, at, at, at))
        return {"sp": sp, "site": item, "catalog": catalog, "sku": sku}

    def reprice(self, card, price):
        self.conn.execute("UPDATE offers SET price = %s WHERE source_product_id = %s", (Decimal(price), card["sp"]))

    def price_list(self, rows, *, at=None):
        """A brand price list with a READY run.  rows: (article, status, kind, target id, parent id, price, reasons)."""
        q, code = self.conn.execute, f"e2p{uuid.uuid4().hex[:8]}"
        brand = q("INSERT INTO price_brands(display_name, normalized_name) VALUES (%s,%s) RETURNING id", (f"Бренд {code}", code)).fetchone()["id"]
        profile = q("INSERT INTO price_profiles(code, brand_id, source_kind) VALUES (%s,%s,'manual') RETURNING id", (code, brand)).fetchone()["id"]
        version = q("INSERT INTO price_profile_versions(profile_id, config, config_sha256) VALUES (%s,'{}',%s) RETURNING id", (profile, "a" * 64)).fetchone()["id"]
        run = q("INSERT INTO price_runs(profile_id, profile_version_id, trigger, status, run_date, started_at, finished_at) VALUES (%s,%s,'upload','READY',%s,%s,%s) RETURNING id",
                (profile, version, (at or self.at).date(), at or self.at, at or self.at)).fetchone()["id"]
        for number, (article, status, kind, target, parent, price, reasons) in enumerate(rows, 1):
            q("""INSERT INTO price_run_generic_rows(run_id, sheet, source_row, row_key, status, target_kind, target_id, parent_id, "values", source_values, reasons)
                 VALUES (%s,'Лист1',%s,%s,%s,%s,%s,%s,%s,'{}',%s)""",
              (run, number, article, status, kind, target, parent, json.dumps({"_article": article, "_price_rub": price}), json.dumps(reasons)))
        return {"code": code, "scope": f"prices:{code}", "profile": profile, "run": run}

    def kami_list(self, rows):
        """A supplier price list of the first module (KAMI shape, table ``price_run_rows``).  rows: (article, status, target id, price[, reasons])."""
        source, q = self.price_list([]), self.conn.execute
        supplier = self.supplier(passport=False)
        q("UPDATE price_profiles SET supplier_id = %s, brand_id = NULL WHERE id = %s", (supplier["id"], source["profile"]))
        for article, status, target, price, *reasons in rows:
            q("INSERT INTO price_run_rows(run_id, article_key, article, status, target_kind, target_id, price_rub, reasons) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
              (source["run"], article, article, status, "product" if target else None, target, price, json.dumps(reasons)))
        return source

    # ---- profiles
    def rule(self, source, *, mode="rest_manual", owner=True, **values) -> int:
        rule_id = self.panel.create_rule(source["scope"], self.user)
        if source["scope"].startswith("prices:"):
            values = {"source_price_type": "RRP", "source_vat_included": True, **values}
        if owner:
            self.panel.set_owner(rule_id, "sku_rest", "Проверил тест: импорт не пишет BASE", True, self.user)
        self.panel.update_rule(rule_id, {**LIMITS, **values, "mode": mode}, self.user)
        return rule_id

    def check(self, rule_id, worker=None) -> dict:
        """«Проверить цены»: queue, worker, plan."""
        self.panel.request_plan(rule_id, self.user)
        job = self.work(worker)
        assert job["status"] == "succeeded", job
        return self.panel.plan(job["plan_id"])

    def work(self, worker=None) -> dict:
        assert (worker or self.worker).tick()
        return self.conn.execute("SELECT * FROM publisher.price_jobs WHERE finished_at IS NOT NULL AND status <> 'cancelled' ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()

    def approve(self, plan, ids=None) -> None:
        self.panel.approve(plan["id"], ids, plan["content_sha256"], self.user)

    def write(self, plan, ids=None, worker=None) -> dict:
        self.approve(plan, ids)
        self.work(worker)
        return self.panel.plan(plan["id"])

    def rows(self, plan, **filters) -> list[dict]:
        return list(self.panel.all_rows(plan["id"], filters))

    def results(self, plan) -> dict:
        return {int(i["target_ref_id"]): i["result_code"] for i in self.panel.items(plan["id"])}

    def journal(self, plan) -> list[dict]:
        return self.panel.journal(self.panel.plan(plan["id"])["run"]["id"])

    def close(self) -> None:
        self.conn.execute("UPDATE publisher.price_jobs SET status = 'cancelled', finished_at = now() WHERE status IN ('queued', 'running')")
        self.conn.execute("UPDATE publisher.price_rules SET schedule_kind = 'off', mode = 'stopped' WHERE mode <> 'external' OR schedule_kind <> 'off'")
        self.conn.execute("UPDATE publisher.targets SET enabled = false, rate_limit_rps = 2")
        self.conn.execute("DELETE FROM publisher.source_priority WHERE field_kind = 'price'")
        self.conn.execute("DELETE FROM publisher.foreign_writers WHERE writer LIKE 'e2test%'")


def leaked(text: str) -> bool:
    return any(secret in text for secret in ("TESTREADNOTREAL", "TESTWRITENOTREAL")) or bool(re.search(r"/rest/\d+/", text))
