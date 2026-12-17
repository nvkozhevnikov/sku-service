"""Fakes for the E1 tests: a SKU reader with canned rows, a site transport, an MCP client."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from publisher.mcp_server import create_app
from publisher.sources.site import SiteClient

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
WEBHOOK = "https://sterbrust.com/rest/19969/TESTTOKENNOTREAL/"


def card(sku="A-1", supplier="feedco", price="1000", qty="5", active=True, images=1, props=6, desc=400, writer="external"):
    return {"id": 11, "supplier_code": supplier, "sku": sku, "name": "Дрель <b>X</b>", "source_url": "https://s.example.com/p/1?token=SECRET",
            "active": active, "last_seen_at": NOW, "description_len": desc, "properties": props, "images": images,
            "match_status": "EXACT_MATCH", "writer_mode": writer,
            "offers": [{"id": 21, "source_product_id": 11, "price": Decimal(price), "old_price": None, "currency": "RUB",
                        "availability_normalized": "in_stock", "quantity": Decimal(qty), "active": True, "last_seen_at": NOW,
                        "source_file_id": 3}]}


def product(cards=None, site=True):
    return {"id": 5, "name": "Дрель X", "brand": "acme", "identifiers": [{"identifier_type": "supplier_article", "raw_value": "A-1", "reliability": "supplier_scoped"}],
            "site": [{"sterbrust_product_id": "700", "name": "Дрель X", "product_url": "https://sterbrust.com/p/700", "active": True,
                      "category_name": "Дрели", "last_synced_at": NOW}] if site else [],
            "cards": cards if cards is not None else [card()]}


class FakeSku:
    """Records every method name that is called: the tests assert none of them writes."""

    def __init__(self, products=None):
        self.calls, self.products = [], products if products is not None else {5: product()}
        self.state = {"locked": False, "locked_fields": [], "published": {}}
        self.writers = []

    def _log(self, name):
        self.calls.append(name)

    def search_products(self, query, limit, offset):
        self._log("search_products")
        return [{"id": 5, "name": "Дрель X", "brand": "acme", "supplier_cards": 1, "site_product_id": "700"}] * 2
    def product(self, product_id): self._log("product"); return self.products.get(product_id)
    def target_state(self, kind, ref_id): self._log("target_state"); return self.state
    def foreign_writers(self): self._log("foreign_writers"); return self.writers
    def field_policies(self): self._log("field_policies"); return {"policies": [], "foreign_writers": self.writers, "locked_products": 0}
    def coverage(self, group_by, limit):
        self._log("coverage")
        return [{"key": "feedco", "label": "Feed <b>Co</b>", "total": 100, "linked": 10, "matched": 4}]
    def facts_page(self, **kw):
        self._log("facts_page")
        base = {"id": 5, "name": "Дрель X", "brand": "acme", "has_brand": True, "images": 1, "properties": 6, "description_len": 400,
                "price": Decimal("1000"), "article": "A-1", "site_product_id": "700", "brand_seen_on_site": True}
        return [base, {**base, "id": 6, "images": 0, "price": None}, {**base, "id": 7, "properties": 2}]
    def unmatched_site_products(self, limit, offset):
        self._log("unmatched_site_products")
        return [{"sterbrust_product_id": "9", "name": "Чужой", "brand": "zz", "category_name": "Разное", "product_url": "https://sterbrust.com/p/9"}]
    def review_cases(self, statuses, limit, offset): self._log("review_cases"); return []
    def plans(self, limit, offset): self._log("plans"); return []
    def plan(self, plan_id, limit, offset): self._log("plan"); return None
    def apply_run(self, run_id): self._log("apply_run"); return None
    def supplier(self, code):
        self._log("supplier")
        return {"id": 3, "code": code, "name": "Feed", "writer_mode": "external", "channel_kind": "HTTP_FEED", "enabled": True} if code == "feedco" else None
    def supplier_cards(self, supplier_id, limit, offset):
        self._log("supplier_cards")
        base = {"source_product_id": 11, "sku": "A-1", "name": "Дрель", "catalog_product_id": 5, "sterbrust_product_id": "700",
                "price": Decimal("1000"), "currency": "RUB", "quantity": Decimal("5"), "availability_normalized": "in_stock", "last_seen_at": NOW}
        return [base, {**base, "source_product_id": 12, "sterbrust_product_id": "701", "price": Decimal("900")},
                {**base, "source_product_id": 13, "catalog_product_id": None, "sterbrust_product_id": None},
                {**base, "source_product_id": 14, "sterbrust_product_id": None}]
    def supplier_totals(self, supplier_id): self._log("supplier_totals"); return {"total": 4, "linked": 3, "on_site": 2}
    def client_by_hash(self, token_hash): self._log("client_by_hash"); return None


class FakeChannels:
    def channels(self):
        return [{"id": 7, "supplier_code": "feedco", "supplier_name": "Feed <b>Co</b>", "channel_kind": "HTTP_FEED", "connector": "http_feed",
                 "enabled": True, "writer_mode": "external", "frequency_hours": 24, "approved_version": 2, "newest_ingested_at": NOW,
                 "last_check_status": "OK", "price_type": "dealer", "currency": "RUB", "file_format": "csv",
                 "source_ref": "https://f.example.com/p.csv?key=SECRETKEY"}]
    def channel(self, channel_id): return {**self.channels()[0], "allowed_hosts": ["f.example.com"], "missing_after_versions": 3} if channel_id == 7 else None
    def files(self, channel_id, limit=20): return [{"id": 9, "status": "INGESTED", "fetched_at": NOW, "remote_modified_at": NOW, "size": 10,
                                                  "rows_total": 5, "rows_rejected": 0, "error_code": None, "path": "7/x.csv"}]


def site_transport(prices=None, products=None, calls=None):
    """A transport answering the read methods the way the reader expects (shape taken from the price-list module)."""
    products = products if products is not None else {700: {"id": "700", "name": "Дрель X", "active": "Y", "code": "drel-x", "quantity": "5",
                                                           "type": "1", "iblockSectionId": "12", "detailText": "t" * 400, "detailPicture": {"id": 1}}}
    prices = prices if prices is not None else {700: "1000"}

    def call(url, payload):
        method = url.split("/rest/")[1].split("/", 2)[2].rstrip("/")
        if calls is not None:
            calls.append(method)
        if method == "catalog.product.list":
            ids = [int(i) for i in payload["filter"]["id"]]
            return {"result": {"products": [products[i] for i in ids if i in products]}, "total": len(ids)}
        if method == "catalog.price.list":
            ids = [int(i) for i in payload["filter"]["productId"]]
            return {"result": {"prices": [{"id": i, "productId": i, "catalogGroupId": 1, "price": prices[i], "currency": "RUB"}
                                          for i in ids if i in prices]}}
        if method == "catalog.product.offer.list":
            return {"result": {"offers": []}}
        raise AssertionError(method)
    return call


def site(**kw) -> SiteClient:
    return SiteClient(WEBHOOK, site_transport(**kw), min_interval=0.0, sleep=lambda s: None, now=lambda: NOW)


def mcp(ctx, scopes=("read",), *, limiter=None, clients=None, origins=()):
    """(TestClient, token) for an app with one client."""
    from fastapi.testclient import TestClient
    from publisher.clients import hash_token
    token = "stbmcp_test-token-not-a-secret"
    rows = clients if clients is not None else {hash_token(token): {"id": 1, "name": "claude", "scopes": list(scopes), "enabled": True}}
    app = create_app(ctx, rows.get, limiter=limiter, allowed_origins=origins)
    return TestClient(app), token


def rpc(client, token, method, params=None, *, request_id=1, headers=None):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={"Authorization": f"Bearer {token}", **(headers or {})})


def tool(client, token, name, arguments=None):
    answer = rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert answer.status_code == 200, answer.text
    return answer.json()
