"""Stage E1 without a database: price settings, compare, readiness, coverage, site client, MCP protocol and safety (ТЗ 13.1: 1, 5)."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from publisher import clients as clients_mod
from publisher import mcp_manifest as manifest
from publisher import mcp_server
from publisher.domain import compare as cmp
from publisher.domain import coverage as cov
from publisher.domain import readiness as ready
from publisher.domain import types as t
from publisher.domain.price_rule import PriceRule, SourcePrice, build_price, to_site_rub
from publisher.mcp_tools import ToolContext, registry
from publisher.sources.site import ALLOWED_METHODS
from publisher_e1_support import FakeChannels, FakeSku, WEBHOOK, card, mcp, product, rpc, site, tool
from universal_supplier.price_lists.site_reader import SiteReadError

TODAY = date(2026, 12, 17)
D = Decimal


# ------------------------------------------------------------------ owner decision 17.12: VAT rate and price type are settings

def src(value, *, kind=None, vat=None, supplier="s1"):
    return SourcePrice(supplier, "numeric_public", D(value), "RUB", vat, kind)


def price(sources, rule, **kw):
    return build_price(sources, rule, priority=kw.pop("priority", ["s1", "s2"]), current=None, site_wants_vat=kw.pop("vat", True),
                       fx={}, today=TODAY)


def test_the_vat_rate_comes_from_the_rule_not_from_the_code():
    for rate, expected in ((D("0.20"), D("1200")), (D("0.10"), D("1100")), (D("0"), D("1000"))):
        rule = PriceRule(vat_mode="add_vat", vat_rate=rate)
        value, reason, evidence = to_site_rub(src("1000", vat=False), rule, site_wants_vat=True, fx={}, today=TODAY)
        assert (value, reason, evidence["vat_rate"]) == (expected, "", str(rate))
    stripped, _, _ = to_site_rub(src("1100", vat=True), PriceRule(vat_rate=D("0.10")), site_wants_vat=False, fx={}, today=TODAY)
    assert stripped == D("1000")


def test_the_rule_picks_the_price_type_the_operator_chose():
    rrp, dealer = src("1500", kind="RRP"), src("1000", kind="dealer")
    assert price([rrp, dealer], PriceRule(price_type="RRP")).value == D("1500")
    assert price([rrp, dealer], PriceRule(price_type="dealer")).value == D("1000")


def test_a_supplier_with_only_a_dealer_price_gets_the_operators_own_markup():
    dealer = [src("1000", kind="dealer")]
    with_markup = price(dealer, PriceRule(price_type="RRP", dealer_markup=D("1.3")))
    assert with_markup.value == D("1300") and with_markup.evidence["price_type_used"] == "dealer"
    assert with_markup.evidence["dealer_markup"] == "1.3"
    # the rule's own markup and the dealer markup multiply; the sum is rounded once
    both = price(dealer, PriceRule(price_type="RRP", markup=D("1.1"), dealer_markup=D("1.3"), rounding=D("10")))
    assert both.value == D("1430")
    # no own markup set: no price is built, and the reason says why (never a silent dealer price as retail)
    none = price(dealer, PriceRule(price_type="RRP"))
    assert none.value is None and none.reason == "PRICE_TYPE_MISSING" and none.evidence["have"] == ["dealer"]
    # a dealer rule takes the dealer price as it is, the markup is only for the other types
    assert price(dealer, PriceRule(price_type="dealer", dealer_markup=D("2"))).value == D("1000")


def test_a_source_without_a_type_keeps_the_old_behaviour():
    assert price([src("500"), src("700", supplier="s2")], PriceRule(price_type="RRP")).value == D("500")


def test_migration_031_adds_the_settings_with_checks():
    sql = open("migrations/031_publisher_price_settings.sql", encoding="utf-8").read()
    assert "vat_rate" in sql and "dealer_markup" in sql and "CHECK (vat_rate >= 0 AND vat_rate < 1)" in sql
    assert "ALTER TABLE publisher.price_rules" in sql and "DROP" not in sql.upper()


# ------------------------------------------------------------------ compare

def test_compare_statuses_and_numeric_tolerance():
    diffs = {d.field: d for d in cmp.compare_fields(
        {"price": D("1000"), "quantity": D("5"), "name": "Дрель  X", "description": None, "main_image": "yes", "active": True},
        {"price": D("1003"), "quantity": D("4"), "name": "дрель x", "description": "yes", "main_image": None, "active": True})}
    assert diffs["price"].status == cmp.SAME                       # 0.3 % is below the 0.5 % noise
    assert diffs["quantity"].status == cmp.DIFF                    # stock must match exactly
    assert diffs["name"].status == cmp.SAME                        # case and spaces do not count
    assert diffs["description"].status == cmp.SITE_ONLY            # an empty SKU value never erases the site
    assert diffs["main_image"].status == cmp.SKU_ONLY and diffs["active"].status == cmp.SAME
    assert cmp.compare_fields({"price": "по запросу"}, {"price": D("5")})[0].status == cmp.NOT_COMPARABLE


def test_compare_flags_lock_foreign_writer_and_manual_edit():
    sku, site_values = {"price": D("1000"), "quantity": D("5")}, {"price": D("900"), "quantity": D("5")}
    diffs = {d.field: d for d in cmp.compare_fields(sku, site_values, locked=["quantity"], foreign=["price"],
                                                    published={"price": D("1000")})}
    assert set(diffs["price"].flags) == {t.FOREIGN_WRITER, t.MANUAL_EDIT}       # the site holds 900, we published 1000
    assert diffs["quantity"].flags == (t.LOCKED,)
    assert all(t.LOCKED in d.flags for d in cmp.compare_fields(sku, site_values, product_locked=True))
    assert not cmp.compare_fields(sku, {"price": D("1000"), "quantity": D("5")}, published={"price": D("1000")})[0].flags


# ------------------------------------------------------------------ readiness and coverage

GOOD = {"name": "Дрель", "section_mapped": True, "price": D("5"), "brand_on_site": True, "images": 2, "properties": 6,
        "description_len": 500, "article": "A-1"}


def test_readiness_colours_follow_the_requirements():
    assert ready.evaluate(GOOD).color == ready.GREEN
    assert ready.evaluate({**GOOD, "images": 0}).color == ready.RED
    assert ready.evaluate({**GOOD, "properties": 4}).color == ready.YELLOW
    worst = ready.evaluate({**GOOD, "description_len": 10, "price": 0})
    assert worst.color == ready.RED and {f["code"] for f in worst.failed} == {"PRICE", "DESCRIPTION"}


def test_an_unchecked_requirement_is_listed_and_never_counts_as_a_failure_or_a_pass():
    verdict = ready.evaluate({**GOOD, "section_mapped": None, "brand_on_site": None})
    assert verdict.color == ready.GREEN and verdict.unchecked == ("SECTION", "BRAND_ON_SITE")
    assert ready.evaluate({}).unchecked and ready.evaluate({}).color == ready.GREEN


def test_coverage_shares():
    out = cov.with_shares([{"key": "a", "total": 200, "matched": 5}, {"key": "b", "total": 0, "matched": 0}])
    assert out["rows"][0]["matched_pct"] == 2.5 and out["rows"][1]["matched_pct"] is None
    assert (out["total"], out["matched"], out["matched_pct"]) == (200, 5, 2.5)


# ------------------------------------------------------------------ site client

def test_the_site_client_sends_only_read_methods():
    calls = []
    client = site(calls=calls)
    result = client.read([t.TargetRef("product", "700"), t.TargetRef("product", "999"), t.TargetRef("product", "x")])
    assert set(calls) <= ALLOWED_METHODS and result[t.TargetRef("product", "999")] is None and result[t.TargetRef("product", "x")] is None
    found = result[t.TargetRef("product", "700")]
    assert (found.price, found.quantity, found.section_id, found.description_len, found.has_photo) == (D("1000"), D("5"), 12, 400, True)
    assert not any(word in m for m in ALLOWED_METHODS for word in (".add", ".update", ".delete", "set"))
    for method in ("catalog.product.update", "catalog.product.add", "catalog.price.update", "stb.content.news.add", "user.get"):
        with pytest.raises(SiteReadError) as error:
            client._call(method, {})
        assert error.value.code == "SITE_METHOD_NOT_ALLOWED"
    with pytest.raises(SiteReadError):
        client._call("batch", {"cmd": {"a": "catalog.product.list", "b": "catalog.product.update?id=1"}})


def test_the_site_client_caches_for_ten_minutes_and_live_skips_the_cache():
    calls, clock = [], [0.0]
    client = site(calls=calls)
    client._monotonic = lambda: clock[0]
    ref = t.TargetRef("product", "700")
    assert client.read([ref])[ref].from_cache is False
    first = len(calls)
    assert client.read([ref])[ref].from_cache is True and len(calls) == first
    assert client.read([ref], live=True)[ref].from_cache is False and len(calls) > first
    clock[0] = 601.0
    assert client.read([ref])[ref].from_cache is False


def test_the_site_client_retries_a_failing_transport_three_times_and_hides_the_url():
    attempts = []

    def broken(url, payload):
        attempts.append(url)
        raise OSError(f"connection to {url} failed")
    client = site(prices={})
    client._transport = broken
    with pytest.raises(SiteReadError) as error:
        client.read([t.TargetRef("product", "700")])
    assert len(attempts) == 3 and error.value.code == "SITE_UNAVAILABLE"
    assert "TESTTOKEN" not in str(error.value) and "sterbrust.com" not in str(error.value)


def test_a_bad_webhook_is_refused_without_echoing_it():
    for bad in ("http://sterbrust.com/rest/1/x/", "https://evil.example/rest/1/x/", WEBHOOK + "?a=1"):
        with pytest.raises(SiteReadError) as error:
            from publisher.sources.site import SiteClient
            SiteClient(bad)
        assert "TESTTOKEN" not in str(error.value)


# ------------------------------------------------------------------ MCP: protocol

def make(scopes=("read",), sku=None, **kw):
    sku = sku or FakeSku()
    ctx = ToolContext(sku=sku, channels=FakeChannels(), site=site())
    client, token = mcp(ctx, scopes, **kw)
    return client, token, sku


def test_initialize_ping_and_the_tool_list():
    client, token, _ = make()
    init = rpc(client, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}).json()["result"]
    assert init["protocolVersion"] == "2025-06-18" and "external_text" in init["instructions"] and init["capabilities"] == {"tools": {"listChanged": False}}
    assert rpc(client, token, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-06-18"
    assert rpc(client, token, "ping").json()["result"] == {}
    tools = rpc(client, token, "tools/list").json()["result"]["tools"]
    assert {x["name"] for x in tools} == {x.name for x in manifest.TOOLS if x.scope == "read" and x.name in registry()}
    assert all(x["annotations"]["readOnlyHint"] is True and x["inputSchema"]["type"] == "object" for x in tools)
    assert rpc(client, token, "resources/list").json()["error"]["code"] == -32601
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers={"Authorization": f"Bearer {token}"})
    assert note.status_code == 202


def test_authentication_origin_size_and_rate_limit():
    client, token, _ = make()
    assert client.post("/mcp", json={}).status_code == 401
    assert rpc(client, "stbmcp_wrong", "ping").status_code == 401
    assert client.post("/mcp", json={}, headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.get("/mcp").status_code == 405 and client.get("/healthz").json() == {"status": "ok"}
    assert rpc(client, token, "ping", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/mcp", content=b"{not json", headers={"Authorization": f"Bearer {token}"}).status_code == 400
    assert client.post("/mcp", content=b"x" * 70000, headers={"Authorization": f"Bearer {token}"}).status_code == 413
    assert client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers={"Authorization": f"Bearer {token}"}).status_code == 400
    allowed, atoken, _ = make(origins=["https://claude.ai"])
    assert rpc(allowed, atoken, "ping", headers={"Origin": "https://claude.ai"}).status_code == 200


def test_sixty_calls_a_minute_per_client():
    now = [0.0]
    limiter = mcp_server.RateLimiter(clock=lambda: now[0])
    client, token, _ = make(limiter=limiter)
    assert all(rpc(client, token, "ping").status_code == 200 for _ in range(60))
    assert rpc(client, token, "ping").status_code == 429
    now[0] = 61.0
    assert rpc(client, token, "ping").status_code == 200


def test_a_disabled_client_is_refused():
    token = "stbmcp_x"
    rows = {clients_mod.hash_token(token): {"id": 2, "name": "off", "scopes": ["read"], "enabled": False}}
    client, _ = mcp(ToolContext(sku=FakeSku()), clients=rows)
    assert rpc(client, token, "ping").status_code == 401


# ------------------------------------------------------------------ MCP: ТЗ 13.1.5 — no way to change the site, approve, upload or make a rule

def test_a_client_with_every_agent_scope_has_no_way_to_change_anything():
    sku = FakeSku()
    channels_calls = []

    class RecordingChannels(FakeChannels):
        def channels(self): channels_calls.append("channels"); return super().channels()
    site_calls = []
    ctx = ToolContext(sku=sku, channels=RecordingChannels(), site=site(calls=site_calls))
    client, token = mcp(ctx, ("read", "draft", "review_note"))
    listed = {x["name"] for x in rpc(client, token, "tools/list").json()["result"]["tools"]}
    by_name = {tool_.name: tool_ for tool_ in manifest.TOOLS}
    assert listed <= set(by_name) and listed == set(registry())
    for name in listed:                                           # every listed tool reads only
        assert by_name[name].writes == "" and by_name[name].read_only_hint
        verb, *words = name.split("_")
        assert verb not in manifest.FORBIDDEN_VERBS and not (set(words) & manifest.FORBIDDEN_WORDS), name
    for name in sorted(by_name):                                  # call every tool of the manifest, listed or not
        answer = rpc(client, token, "tools/call", {"name": name, "arguments": {"product_id": 5, "query": "ab", "supplier": "feedco",
                                                                               "channel_id": 7, "plan_id": 1, "run_id": 1, "kind": "no_images"}})
        assert answer.status_code == 200
        body = answer.json()
        assert "error" in body or "result" in body
    # tool names that a person might try: none exists
    for name in ("approve_plan", "apply_plan", "revert_run", "upload_file", "create_rule", "write_price", "enable_standing_rule",
                 "catalog.product.update", "run_channel"):
        assert rpc(client, token, "tools/call", {"name": name, "arguments": {}}).json()["error"]["code"] == -32602
    allowed_reads = {"search_products", "product", "target_state", "foreign_writers", "field_policies", "coverage", "facts_page",
                     "unmatched_site_products", "review_cases", "plans", "plan", "apply_run", "supplier", "supplier_cards", "supplier_totals"}
    assert set(sku.calls) <= allowed_reads
    assert set(site_calls) <= {"catalog.product.list", "catalog.price.list", "catalog.product.offer.list"}


def test_scopes_cut_the_tool_list_and_a_call_without_the_scope_is_denied():
    client, token, _ = make(scopes=("draft",))
    assert rpc(client, token, "tools/list").json()["result"]["tools"] == []        # no draft tool exists in E1
    denied = tool(client, token, "search_products", {"query": "дрель"})
    assert denied["result"]["isError"] is True and denied["result"]["structuredContent"]["error"] == "POLICY_DENIED"


def test_arguments_are_checked():
    client, token, _ = make()
    assert tool(client, token, "search_products", {"query": "a"})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
    assert tool(client, token, "search_products", {"query": "дрель", "limit": 500})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
    assert tool(client, token, "search_products", {"query": "дрель", "evil": 1})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
    assert tool(client, token, "get_product", {"product_id": "5"})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
    assert tool(client, token, "get_product", {})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
    assert rpc(client, token, "tools/call", {"name": "get_product", "arguments": []}).json()["result"]["isError"] is True


def test_a_failing_tool_tells_the_client_the_code_and_not_the_secret():
    class Boom(FakeSku):
        def product(self, product_id): raise RuntimeError("password=hunter2 host=db.internal")
    client, token, _ = make(sku=Boom())
    body = tool(client, token, "get_product", {"product_id": 5})["result"]
    assert body["isError"] and body["structuredContent"]["error"] == "INTERNAL" and "hunter2" not in json.dumps(body)


# ------------------------------------------------------------------ MCP: what the tools say

def structured(client, token, name, arguments=None):
    result = tool(client, token, name, arguments)["result"]
    assert result["isError"] is False, result
    return result["structuredContent"]


def test_supplier_text_travels_only_under_external_text():
    client, token, _ = make()
    hits = structured(client, token, "search_products", {"query": "дрель"})
    assert hits["items"][0]["external_text"]["name"] == "Дрель X" and "name" not in hits["items"][0] and hits["next_offset"] is None
    got = structured(client, token, "get_product", {"product_id": 5})
    assert "name" not in got and got["external_text"]["name"] == "Дрель X"
    card_ = got["cards"][0]
    assert card_["external_text"]["name"] == "Дрель <b>X</b>" and "name" not in card_ and "sku" not in card_
    assert card_["external_text"]["source_host"] == "s.example.com" and "SECRET" not in json.dumps(got)    # the query string never leaves
    assert structured(client, token, "readiness_report")["items"][0]["external_text"]["name"] == "Дрель X"


def test_pages_are_at_most_one_hundred_and_say_where_the_next_one_starts():
    class Many(FakeSku):
        def search_products(self, query, limit, offset): return [{"id": i, "name": "n", "brand": "b", "supplier_cards": 0, "site_product_id": None} for i in range(limit + 1)]
    client, token, _ = make(sku=Many())
    page = structured(client, token, "search_products", {"query": "nn", "limit": 100, "offset": 100})
    assert len(page["items"]) == 100 and page["next_offset"] == 200


def test_get_site_product_reads_the_site_and_labels_the_cache():
    client, token, _ = make()
    first = structured(client, token, "get_site_product", {"product_id": 5})
    assert (first["price"], first["quantity"], first["has_photo"]) == ("1000", "5", True) and first["external_text"]["name"] == "Дрель X"
    assert structured(client, token, "get_site_product", {"product_id": 5})["from_cache"] is True
    assert structured(client, token, "get_site_product", {"product_id": 5, "live": True})["from_cache"] is False
    assert tool(client, token, "get_site_product", {"product_id": 99})["result"]["structuredContent"]["error"] == "NOT_FOUND"
    unmatched = FakeSku({5: product(site=False)})
    c2, t2, _ = make(sku=unmatched)
    assert tool(c2, t2, "get_site_product", {"product_id": 5})["result"]["structuredContent"]["error"] == "NOT_MATCHED"


def test_without_a_webhook_the_site_tools_say_so():
    ctx = ToolContext(sku=FakeSku(), site=None)
    client, token = mcp(ctx)
    assert tool(client, token, "get_site_product", {"product_id": 5})["result"]["structuredContent"]["error"] == "SITE_NOT_CONFIGURED"
    assert tool(client, token, "compare_product", {"product_id": 5})["result"]["structuredContent"]["error"] == "SITE_NOT_CONFIGURED"


def test_compare_product_shows_the_difference_and_the_flags():
    sku = FakeSku({5: product([card(price="1100", qty="5")])})
    sku.state = {"locked": False, "locked_fields": ["quantity"], "published": {"price": D("1000")}}
    sku.writers = [{"writer": "kda:98", "scope": {"supplier": "feedco"}, "fields": ["price"], "source": "manual", "seen_at": None},
                   {"writer": "esol:1", "scope": {"supplier": "other"}, "fields": ["description"], "source": "manual", "seen_at": None}]
    client, token, _ = make(sku=sku)
    out = structured(client, token, "compare_product", {"product_id": 5})
    fields = {f["field"]: f for f in out["fields"]}
    assert fields["price"]["status"] == "DIFF" and (fields["price"]["sku"], fields["price"]["site"]) == ("1100", "1000")
    assert set(fields["price"]["flags"]) == {"foreign_writer"}            # the site still holds what we published: no manual edit
    assert fields["quantity"]["status"] == "SAME" and fields["quantity"]["flags"] == ["locked"]
    assert "foreign_writer" not in fields["description"]["flags"]         # that writer covers another supplier
    assert out["offers"][0]["price_vs_site"] == "DIFF" and out["summary"]["DIFF"] == 1 and out["site_read"]["from_cache"] is False


def test_compare_marks_manual_edit_and_source_conflict():
    two = [card(price="1000"), {**card(price="1200", supplier="other"), "id": 12}]
    sku = FakeSku({5: product(two)})
    sku.state = {"locked": False, "locked_fields": [], "published": {"price": D("950")}}
    client, token, _ = make(sku=sku)
    out = structured(client, token, "compare_product", {"product_id": 5})
    price_row = next(f for f in out["fields"] if f["field"] == "price")
    assert out["flags"] == ["source_conflict"] and price_row["sku"] is None and len(out["offers"]) == 2
    assert "manual_edit" in price_row["flags"]                            # the site holds 1000, we published 950


def test_compare_does_not_compare_price_of_a_product_with_offers():
    products = {700: {"id": "700", "name": "Дрель X", "active": "Y", "type": "3", "detailText": "x", "detailPicture": "1"}}
    ctx = ToolContext(sku=FakeSku(), site=site(products=products, prices={}))
    client, token = mcp(ctx)
    out = structured(client, token, "compare_product", {"product_id": 5})
    assert {f["field"] for f in out["fields"]}.isdisjoint({"price", "quantity"})
    assert {n["field"] for n in out["not_compared"]} == {"price", "quantity"}


def test_coverage_readiness_and_gaps():
    client, token, _ = make()
    coverage = structured(client, token, "coverage_report", {"group_by": "supplier"})
    assert coverage["rows"][0]["matched_pct"] == 4.0 and coverage["total"] == 100 and coverage["turnover"] is None
    assert coverage["truncated"] is False and coverage["totals_cover"] == "all groups"
    assert tool(client, token, "coverage_report", {"group_by": "weather"})["result"]["isError"]
    report = structured(client, token, "readiness_report")
    assert [i["color"] for i in report["items"]] == ["green", "red", "yellow"]
    assert report["page_counts"] == {"green": 1, "yellow": 1, "red": 1}
    assert report["items"][0]["unchecked"] == ["SECTION"] and report["items"][0]["failed"] == []     # green, but section not checked
    assert {f["code"] for f in report["items"][1]["failed"]} == {"PRICE", "PHOTO"}
    gaps = structured(client, token, "find_gaps", {"kind": "site_unmatched"})
    assert gaps["items"][0]["site_product_id"] == "9" and gaps["items"][0]["external_text"]["name"] == "Чужой"
    assert structured(client, token, "find_gaps", {"kind": "no_images"})["items"][0]["id"] == 5
    assert tool(client, token, "find_gaps", {"kind": "no_such"})["result"]["isError"]


def test_channels_never_leak_the_link_only_its_host():
    client, token, _ = make()
    listed = structured(client, token, "list_channels")
    assert listed["items"][0]["source_host"] == "f.example.com" and "SECRETKEY" not in json.dumps(listed)
    one = structured(client, token, "get_channel", {"channel_id": 7})
    assert one["files"][0]["status"] == "INGESTED" and "path" not in one["files"][0] and "SECRETKEY" not in json.dumps(one)
    assert tool(client, token, "get_channel", {"channel_id": 8})["result"]["structuredContent"]["error"] == "NOT_FOUND"


def test_reconcile_supplier_lists_the_differences():
    client, token, sku = make()
    out = structured(client, token, "reconcile_supplier", {"supplier": "feedco"})
    assert out["writer_mode"] == "external" and "KDA" in out["note"] and out["totals"] == {"total": 4, "linked": 3, "on_site": 2}
    statuses = {row["source_product_id"]: row["status"] for row in out["items"]}
    assert statuses == {11: "SAME", 12: "NOT_ON_SITE", 13: "NOT_MATCHED", 14: "NOT_ON_SITE"}          # 701 is not on the site
    assert out["page_counts"]["SAME"] == 1
    assert tool(client, token, "reconcile_supplier", {"supplier": "nobody"})["result"]["structuredContent"]["error"] == "NOT_FOUND"


def test_dwh_tool_says_it_is_not_built_yet():
    client, token, _ = make()
    assert tool(client, token, "get_product_signals", {"product_id": 5})["result"]["structuredContent"]["error"] == "DWH_DISABLED"


# ------------------------------------------------------------------ clients

def test_tokens_are_random_hashed_and_scopes_are_limited():
    first, second = clients_mod.new_token(), clients_mod.new_token()
    assert first != second and first.startswith("stbmcp_") and len(first) > 40
    assert clients_mod.hash_token(first) != first and len(clients_mod.hash_token(first)) == 64
    assert clients_mod.check_scopes(["draft", "read", "read"]) == ["draft", "read"]
    for bad in ([], ["approve"], ["read", "apply"], ["channels.upload"], ["admin"]):
        with pytest.raises(clients_mod.ClientError):
            clients_mod.check_scopes(bad)
    for name in ("Bad Name", "1abc", "", "a" * 60, "x"):
        with pytest.raises(clients_mod.ClientError):
            clients_mod.ClientStore(None).issue(name)


def test_the_server_starts_only_with_the_switch():
    with pytest.raises(SystemExit):
        mcp_server.build_from_environment({})
    with pytest.raises(SystemExit):
        mcp_server.build_from_environment({"PUBLISHER_ENABLED": "yes"})


def test_no_secret_in_the_new_files():
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parent.parent
    pattern = re.compile(r"/rest/\d+/[A-Za-z0-9]{16,}|stbmcp_[A-Za-z0-9_-]{30,}|password\s*=\s*['\"][^'\"]{6,}")
    for path in [*(root / "publisher").rglob("*.py"), *(root / "supply_channels").rglob("*.py"), root / "docs" / "PUBLISHER.md"]:
        assert not pattern.search(path.read_text(encoding="utf-8")), path


def test_compose_runs_the_mcp_server_only_on_request_and_without_a_secret_value():
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parent.parent
    compose = (root / "compose.release.yml").read_text(encoding="utf-8")
    block = compose[compose.index("  publisher-mcp:"):compose.index("  supplier-worker:")]
    assert "profiles: [publisher]" in block and 'command: ["python", "-m", "publisher.mcp_server"]' in block and "mem_limit: 512m" in block
    assert 'PUBLISHER_WRITE_ENABLE: "NO"' in block and 'PUBLISHER_DWH_ENABLED: "NO"' in block
    assert "PUBLISHER_MCP_DB_PASSWORD_FILE: /run/secrets/publisher-mcp-db.password" in block
    assert not re.search(r"(?i)(password|token|webhook)\w*:\s*[\"']?[A-Za-z0-9]{12,}", block.replace("/run/secrets/publisher-mcp-db.password", ""))
    assert "PUBLISHER_ENABLED: ${PUBLISHER_ENABLED:-NO}" in block
    assert "./deployment-contract.json:/run/config/deployment-contract.json:ro" in block      # found on VM 103: the import needs it
    assert "publisher.mcp_server" not in compose[:compose.index("  publisher-mcp:")]        # no other service starts it
    assert ".github" and "test_publisher_e1_db.py" in (root / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")


def test_the_mcp_database_settings_come_from_its_own_variables_and_a_password_file(tmp_path):
    secret = tmp_path / "pw"
    secret.write_text("not-a-real-password\n", encoding="utf-8")
    env = {"PUBLISHER_MCP_DB_USER": "publisher_mcp", "PUBLISHER_MCP_DB_PASSWORD_FILE": str(secret), "PUBLISHER_MCP_DB_NAME": "somedb",
           "PUBLISHER_MCP_DB_PORT": "55461"}
    config = mcp_server.database_config(env)
    assert (config.host, config.port, config.dbname, config.user, config.password, config.sslmode) == (
        "127.0.0.1", 55461, "somedb", "publisher_mcp", "not-a-real-password", "disable")
    for broken in ({**env, "PUBLISHER_MCP_DB_NAME": ""}, {**env, "PUBLISHER_MCP_DB_PASSWORD_FILE": str(tmp_path / "missing")}):
        with pytest.raises(SystemExit):
            mcp_server.database_config(broken)
    with pytest.raises(RuntimeError):                                          # no own login: the standard DB_* variables, and they are absent
        mcp_server.database_config({})


def test_a_cut_coverage_list_says_that_its_totals_cover_only_the_rows_it_returned():
    class Many(FakeSku):
        def coverage(self, group_by, limit):
            return [{"key": f"s{i}", "label": "x", "total": 10, "linked": 5, "matched": 1} for i in range(limit + 1)]
    client, token, _ = make(sku=Many())
    out = structured(client, token, "coverage_report", {"group_by": "supplier", "limit": 3})
    assert len(out["rows"]) == 3 and out["truncated"] is True and out["total"] == 30 and "only the returned rows" in out["totals_cover"]
    assert tool(client, token, "coverage_report", {"limit": 500})["result"]["structuredContent"]["error"] == "BAD_ARGUMENT"
