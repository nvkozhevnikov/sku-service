"""Stage E2.1 end to end: scratch PostgreSQL, the worker under its own role, a stateful fake of the site (ТЗ E2.1 §10)."""
from __future__ import annotations

import io
import json
import threading
from datetime import timedelta
from decimal import Decimal

import psycopg
import pytest

from publisher.config import Switches
from publisher.domain import types as t
from publisher.prices import export
from publisher.prices.store import PriceStageError
from publisher_prices_support import LIMITS, READ_URL, leaked, scratch, w  # noqa: F401 - fixtures


def one(w, price="1100", **kw):
    """A handed-over supplier with one linked card."""
    supplier = w.supplier()
    card = w.card(supplier, price, **kw)
    return w.rule(supplier), card, supplier


# ------------------------------------------------------------------ the simple path

def test_a_product_and_an_offer_change_only_their_existing_base_price(w):
    parent = w.next_id(); offer = w.next_id(); simple = w.next_id()
    w.site.product(parent, "1000", type_="3"); w.site.offer(offer, parent, "1000"); w.site.product(simple, "2000")
    source = w.price_list([("O-1", "UPDATE", "offer", offer, parent, "1100", []), ("P-1", "UPDATE", "product", simple, None, "2100.50", [])])
    before = w.site.picture()
    plan = w.check(w.rule(source))
    assert plan["summary"]["targets_ready"] == 2 and w.site.updates == [] and w.site.picture() == before      # the dry run wrote nothing
    plan = w.write(plan)
    assert plan["status"] == "verified" and plan["run"]["items_applied"] == 2 and plan["run"]["mode"] == "canary"
    for row in before[2].values():                          # the only difference: two amounts, and the parent the site moves itself
        if row["catalogGroupId"] == 1 and row["productId"] in (offer, simple, parent):
            row["price"] = {offer: "1100.00", simple: "2100.50", parent: "1100.00"}[row["productId"]]
    assert w.site.picture() == before
    line = [l for l in w.journal(plan) if l["event"] == "RESULT"][0]
    assert line["code"] == "APPLIED_VERIFIED" and line["verified"] and line["before"]["price"] == "1000.00" and line["after"]["price"] == "1100.00"
    assert line["before"]["group"] == 1 and line["before"]["id"] == line["after"]["id"] and line["actor_user_id"] == w.user
    assert [l["event"] for l in w.journal(plan)] == ["INTENT", "RESULT", "PARENT", "INTENT", "RESULT"]


def test_the_same_source_again_writes_nothing(w):
    rule, card, _ = one(w)
    w.write(w.check(rule))
    again = w.check(rule)
    assert again["summary"]["buckets"]["unchanged"] == 1 and again["summary"]["targets_ready"] == 0 and len(w.site.updates) == 1


def test_a_b_a_is_three_changes(w):
    rule, card, _ = one(w)
    for price in ("1100", "1050", "1100"):
        w.reprice(card, price)
        assert w.write(w.check(rule))["status"] == "verified"
        assert Decimal(w.site.base(card["site"])) == Decimal(price)
    assert len(w.site.updates) == 3


def test_kopecks_are_compared_and_small_changes_are_not_hidden(w):
    rule, card, _ = one(w, "1000.01")
    assert w.check(rule)["summary"]["targets_ready"] == 1
    w.panel.update_rule(rule, {"min_change_pct": Decimal(1)}, w.user)
    assert w.check(rule)["summary"]["codes"] == {"BELOW_NOISE": 1}


# ------------------------------------------------------------------ 1000 mixed rows

def test_a_thousand_mixed_rows_add_up_and_the_export_is_complete(w):
    s = w.supplier()
    ready = [w.card(s, "1100") for _ in range(60)]
    for _ in range(20): w.card(s, "1000")                                     # unchanged
    for _ in range(10): w.card(s, "2000")                                     # +100 %: separate approval
    double = w.card(s, "1100"); w.card(s, "1100", catalog=double["catalog"])    # same final price: one write, one duplicate
    shared = w.card(s, "1100"); w.card(s, "1200", catalog=shared["catalog"])    # different prices on one card
    for status in ("REVIEW", "CONFLICT", "NEW_CANDIDATE", None): 
        for _ in range(200): w.card(s, "1100", status=status)
    for _ in range(40): w.card(s, None)                                       # linked, no price
    for _ in range(20): w.card(s, "1100", at=w.at - timedelta(days=10))       # stale
    for _ in range(46): w.card(s, "1100", active=False)                       # not in the snapshot at all
    for _ in range(46): w.card(s, "1100", site=None)                          # the card is gone from the site
    rule = w.rule(s)
    plan = w.check(rule)
    b, codes = plan["summary"]["buckets"], plan["summary"]["codes"]
    assert plan["summary"]["rows"] == 1000 == sum(b.values())
    assert b == {"needs_match": 800, "blocked": 108, "unchanged": 20, "review": 10, "ready": 62}
    assert codes == {"NEEDS_MATCH": 600, "MATCH_AMBIGUOUS": 200, "NO_PRICE": 40, "STALE_SOURCE": 20, "TARGET_NOT_FOUND": 46, "TARGET_SHARED": 2,
                     "SKIP_UNCHANGED": 20, "THRESHOLD_REVIEW": 10, "READY": 62}
    assert plan["summary"]["matched"] == 200 and plan["summary"]["targets_ready"] == 61 and plan["summary"]["duplicates"] == 2
    page, total = w.panel.plan_rows(plan["id"], {"bucket": "needs_match"}, limit=100)
    assert len(page) == 100 and total == 800
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(export.xlsx(w.rows(plan)).read()), read_only=True)
    assert {n: sum(1 for _ in book[n].rows) - 1 for n in book.sheetnames} == {
        "Изменения": 72, "Нужна связь": 800, "Заблокировано": 108, "Результат применения": 0, "Без изменений": 20}
    only = b"".join(export.csv_lines(w.rows(plan, q=ready[0]["sku"]), "changes")).decode("utf-8-sig").splitlines()
    assert len(only) == 2 and ready[0]["sku"] in only[1]
    with pytest.raises(PriceStageError, match="предел 10"):
        w.approve(plan)                                                       # the first run is ten cards, not 61
    items = [i["id"] for i in w.panel.items(plan["id"]) if i["readiness"] == "green"][:10]
    done = w.write(plan, items)
    assert done["run"]["items_applied"] == 10 and len(w.site.updates) == 10
    assert sum(1 for r in w.results(plan).values() if r == "NOT_SELECTED") == 61


# ------------------------------------------------------------------ links

@pytest.mark.parametrize("status,accepted,code", [("REVIEW", None, "NEEDS_MATCH"), ("NEW_CANDIDATE", None, "NEEDS_MATCH"), ("CONFLICT", None, "MATCH_AMBIGUOUS"),
                                                  (None, None, "NEEDS_MATCH"), ("EXACT_MATCH", False, "MATCH_AMBIGUOUS")])
def test_an_unproven_link_never_becomes_an_item(w, status, accepted, code):
    s = w.supplier()
    w.card(s, "1100", status=status, accepted=accepted)
    good = w.card(s, "1100")
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {code: 1, "READY": 1}
    assert w.write(plan)["run"]["items_applied"] == 1 and [u[0] for u in w.site.updates] == [good["site"]]


def test_a_parent_with_offers_an_inactive_card_and_a_moved_offer_are_blocked(w):
    s = w.supplier()
    parent, inactive = w.card(s, "1100"), w.card(s, "1100")
    w.site.offer(w.next_id(), parent["site"])
    w.site.products[inactive["site"]]["active"] = "N"
    assert w.check(w.rule(s))["summary"]["codes"] == {"NEEDS_OFFER_MATCH": 1, "TARGET_INACTIVE": 1}
    p1, p2, offer = w.next_id(), w.next_id(), w.next_id()
    w.site.product(p1); w.site.product(p2); w.site.offer(offer, p2)
    lst = w.price_list([("O", "UPDATE", "offer", offer, p1, "1100", []), ("N", "NOT_FOUND", None, None, None, "10", [])])
    assert w.check(w.rule(lst))["summary"]["codes"] == {"PARENT_MISMATCH": 1, "NEEDS_MATCH": 1}
    assert w.site.updates == []


def test_a_link_removed_after_the_plan_stops_the_item(w):
    rule, card, _ = one(w)
    plan = w.check(rule)
    w.approve(plan)
    w.conn.execute("UPDATE product_matches SET is_current = false WHERE source_product_id = %s", (card["sp"],))
    w.work()
    assert w.results(plan) == {card["site"]: "STALE_PLAN"} and w.site.updates == []


def test_the_first_price_module_and_a_removed_link_of_a_price_list(w):
    a = w.next_id(); w.site.product(a)
    source = w.kami_list([("A", "UPDATE", a, "1100"), ("N", "NEW_CANDIDATE", None, "50"), ("P", "PARENT_WITH_OFFERS", None, "50"), ("C", "CONFLICT", None, "50"),
                          ("X", "NOT_IN_PRICE", a, None)])
    plan = w.check(w.rule(source))
    assert plan["summary"]["codes"] == {"READY": 1, "NEEDS_MATCH": 1, "NEEDS_OFFER_MATCH": 1, "MATCH_AMBIGUOUS": 1} and plan["summary"]["rows"] == 4
    assert w.write(plan)["status"] == "verified"
    b = w.next_id(); w.site.product(b)
    linked = w.price_list([("L", "UPDATE", "product", b, None, "1100", [])])
    w.conn.execute("UPDATE price_run_generic_rows SET warnings = '[\"LINKED_IN_SKU\"]' WHERE run_id = %s", (linked["run"],))
    link = w.conn.execute("INSERT INTO price_match_links(profile_id, code, target_kind, target_id) VALUES (%s,'L','product',%s) RETURNING id", (linked["profile"], b)).fetchone()["id"]
    rule = w.rule(linked)
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"READY": 1}
    w.approve(plan)
    w.conn.execute("UPDATE price_match_links SET active = false WHERE id = %s", (link,))
    w.work()
    assert w.results(plan) == {b: "STALE_PLAN"} and w.check(rule)["summary"]["codes"] == {"NEEDS_MATCH": 1}


# ------------------------------------------------------------------ two machines under one article

def test_an_article_of_two_machines_is_blocked_and_never_written(w):
    shared, good = w.next_id(), w.next_id(); w.site.product(shared); w.site.product(good)
    source = w.kami_list([("ЛО512689", "CONFLICT", shared, None, "DUPLICATE_DIFFERENT_MODELS"), ("A", "UPDATE", good, "1100")])
    plan = w.check(w.rule(source))
    assert plan["summary"]["codes"] == {"DUPLICATE_DIFFERENT_MODELS": 1, "READY": 1} and plan["summary"]["buckets"]["blocked"] == 1
    assert next(r for r in w.rows(plan) if r["bucket"] == "blocked")["target_id"] == str(shared)
    assert w.write(plan)["status"] == "verified" and [u[0] for u in w.site.updates] == [good]


def test_a_card_found_by_article_against_the_saved_link_needs_its_own_tick(w):
    """ADR-038: the article on the site card wins, but a person sees that the saved link leads elsewhere."""
    odd, good = w.next_id(), w.next_id()
    w.site.product(odd); w.site.product(good)
    source = w.kami_list([("МТ487496", "UPDATE", odd, "1100"), ("A", "UPDATE", good, "1100")])
    w.conn.execute("UPDATE price_run_rows SET warnings = '[\"SUPPLIER_LINK_POINTS_ELSEWHERE\"]' WHERE run_id = %s AND article_key = 'МТ487496'", (source["run"],))
    rule = w.rule(source)
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"LINK_DIFFERS": 1, "READY": 1} and plan["summary"]["buckets"]["review"] == 1
    item = next(i for i in w.panel.items(plan["id"]) if i["target_ref_id"] == str(odd))
    assert item["readiness"] == "yellow" and item["flags"] == ["link_differs"]
    assert w.write(plan)["status"] == "verified" and [u[0] for u in w.site.updates] == [good]          # «все готовые» leaves it out
    plan = w.check(rule)
    assert w.write(plan, [i["id"] for i in w.panel.items(plan["id"])])["status"] == "verified" and w.site.base(odd) == "1100.00"


# ------------------------------------------------------------------ BASE, MSK and SPB together

def regional(w, base="1000", msk="1000", spb="1000", price="1100", **values):
    supplier = w.supplier()
    card = w.card(supplier, price, site=base)
    for group, amount in ((3, msk), (4, spb)):
        if amount is not None:
            w.site.price(card["site"], group, amount)
    return w.rule(supplier, **{"regional_groups": [3, 4], **values}), card


def prices(w, card):
    return {r["catalogGroupId"]: Decimal(r["price"]) for r in w.site.prices.values() if r["productId"] == card["site"]}


def every(w, plan):
    return [i["id"] for i in w.panel.items(plan["id"])]


def test_regional_prices_follow_base_and_nothing_else_moves(w):
    rule, card = regional(w)
    before = w.site.picture()
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"READY": 1} and w.site.picture() == before
    done = w.write(plan)
    assert done["status"] == "verified" and done["run"]["items_applied"] == 1 and done["run"]["items_total"] == 1       # one card, not three
    assert prices(w, card) == {1: 1100, 3: 1100, 4: 1100, 2: 777}
    ids = {r["id"]: r["catalogGroupId"] for r in w.site.prices.values()}
    assert w.site.calls.count("catalog.price.list") and len(w.site.updates) == 3
    journal = w.journal(plan)
    assert [l["event"] for l in journal] == ["INTENT", "RECORD", "RECORD", "RESULT"]
    assert [ids[r["id"]] for r in journal[0]["request"]["records"]] == [3, 4, 1]                                       # BASE goes last
    assert {r["group"]: r["price"] for r in journal[-1]["after"]["regional"]} == {3: "1100.00", 4: "1100.00"} and journal[-1]["after"]["price"] == "1100.00"
    assert w.check(rule)["summary"]["codes"] == {"SKIP_UNCHANGED": 1}


def test_without_the_setting_regional_prices_stay(w):
    rule, card = regional(w, regional_groups=[])
    plan = w.check(rule)
    assert "regional" not in w.panel.items(plan["id"])[0]["evidence"] and w.write(plan)["status"] == "verified"
    assert prices(w, card) == {1: 1100, 3: 1000, 4: 1000, 2: 777}
    only_msk, other = regional(w, regional_groups=[3])
    assert w.write(w.check(only_msk))["status"] == "verified" and prices(w, other) == {1: 1100, 3: 1100, 4: 1000, 2: 777}


def test_a_regional_price_that_differed_from_base_needs_its_own_tick(w):
    rule, card = regional(w, base="1000", msk="950", spb="950", price="1010")
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"REGIONAL_DIFFERS": 1} and plan["summary"]["targets_ready"] == 0 and plan["summary"]["targets_review"] == 1
    with pytest.raises(PriceStageError):
        w.approve(plan)
    assert w.write(plan, every(w, plan))["status"] == "verified" and prices(w, card) == {1: 1010, 3: 1010, 4: 1010, 2: 777}


def test_lagging_regional_prices_are_not_called_unchanged(w):
    rule, card = regional(w, base="1100", msk="1000", spb="1100", price="1100")
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"REGIONAL_DIFFERS": 1}
    assert w.write(plan, every(w, plan))["status"] == "verified" and len(w.site.updates) == 1                           # only MSK was sent
    assert prices(w, card)[3] == 1100
    far, _ = regional(w, base="1100", msk="500", spb="1100", price="1100")
    assert w.check(far)["summary"]["codes"] == {"THRESHOLD_REVIEW": 1}                                                  # the largest change decides
    near, _ = regional(w, base="1100", msk="1101", spb="1100", price="1100", min_change_pct=Decimal(1))
    assert w.check(near)["summary"]["codes"] == {"BELOW_NOISE": 1}


def test_missing_regional_records_are_not_created_and_unclear_ones_block(w):
    rule, card = regional(w, msk=None, spb="1000")
    plan = w.check(rule)
    assert w.write(plan)["status"] == "verified" and prices(w, card) == {1: 1100, 4: 1100, 2: 777}
    for kw in ({"price": "900"}, {"price": "900", "currency": "USD"}, {"price": "900", "quantity_from": 1, "quantity_to": 5}):
        rule, card = regional(w, msk="1000" if len(kw) == 1 else None)
        w.site.price(card["site"], 3, **kw)
        plan = w.check(rule)
        assert plan["summary"]["codes"] == {"AMBIGUOUS_REGIONAL_PRICE": 1} and w.rows(plan)[0]["detail"] == "MSK" and w.panel.items(plan["id"]) == []


def test_a_regional_price_changed_after_the_plan_stops_the_card(w):
    rule, card = regional(w)
    plan = w.check(rule); w.approve(plan)
    next(r for r in w.site.prices.values() if r["productId"] == card["site"] and r["catalogGroupId"] == 4)["price"] = "990"
    w.work()
    assert w.results(plan) == {card["site"]: "STALE_SITE"} and w.site.updates == []
    rule, card = regional(w, msk=None)
    plan = w.check(rule); w.approve(plan)
    w.site.price(card["site"], 3, "1000")
    w.work()
    assert w.results(plan) == {card["site"]: "AMBIGUOUS_REGIONAL_PRICE"} and w.site.updates == []


def test_a_refusal_of_the_first_regional_record_leaves_the_card_as_it_was(w):
    """This is what today's limiter of the site webhook does: it lets only BASE through."""
    rule, card = regional(w)
    w.site.script = ["error200"]
    plan = w.write(w.check(rule))
    assert w.results(plan) == {card["site"]: "REST_ERROR"} and len(w.site.updates) == 1
    assert prices(w, card) == {1: 1000, 3: 1000, 4: 1000, 2: 777}


@pytest.mark.parametrize("script,stop", [(["ok", "error200"], "PARTIAL"), (["ok", "403"], "AUTH_ERROR"), (["ok", "ok", "429", "429", "429"], "RATE_LIMIT")])
def test_a_half_written_card_is_named_stops_the_run_and_can_be_returned(w, script, stop):
    rule, card = regional(w)
    w.site.script = list(script)
    plan = w.write(w.check(rule))
    assert w.results(plan) == {card["site"]: "PARTIAL"} and plan["run"]["stop_code"] == stop and plan["run"]["items_applied"] == 0
    assert prices(w, card)[1] == 1000 and prices(w, card)[3] == 1100
    back = w.panel.request_revert(plan["run"]["id"], None, w.user)
    w.work()
    assert w.panel.plan(back)["status"] == "verified" and prices(w, card) == {1: 1000, 3: 1000, 4: 1000, 2: 777}


def test_a_half_written_card_can_be_finished_by_a_new_plan(w):
    rule, card = regional(w)
    w.site.script = ["ok", "error200"]
    w.write(w.check(rule))
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"REGIONAL_DIFFERS": 1}
    assert w.write(plan, every(w, plan))["status"] == "verified" and prices(w, card) == {1: 1100, 3: 1100, 4: 1100, 2: 777}


def test_a_rollback_returns_each_record_to_its_own_price(w):
    rule, card = regional(w, base="1000", msk="950", spb="960", price="1010")
    plan = w.check(rule)
    plan = w.write(plan, every(w, plan))
    back = w.panel.request_revert(plan["run"]["id"], None, w.user)
    w.work()
    assert w.panel.plan(back)["status"] == "verified" and prices(w, card) == {1: 1000, 3: 950, 4: 960, 2: 777}


def test_a_rollback_does_not_touch_a_card_whose_regional_price_somebody_changed(w):
    rule, card = regional(w)
    plan = w.write(w.check(rule))
    next(r for r in w.site.prices.values() if r["productId"] == card["site"] and r["catalogGroupId"] == 3)["price"] = "1234"
    back = w.panel.request_revert(plan["run"]["id"], None, w.user)
    w.work()
    assert w.results({"id": back}) == {card["site"]: "ROLLBACK_CONFLICT"} and prices(w, card) == {1: 1100, 3: 1234, 4: 1100, 2: 777}


def test_a_site_that_recalculates_regional_prices_is_noticed(w):
    rule, card = regional(w)
    w.site.script = ["ok", "ok", "recalc"]
    plan = w.write(w.check(rule))
    assert w.results(plan) == {card["site"]: "SIDE_EFFECT"} and plan["run"]["stop_code"] == "SIDE_EFFECT" and prices(w, card)[3] == 888
    ours = w.conn.execute("SELECT value FROM publisher.published_state WHERE field_key = 'price' AND target_ref_id = %s", (str(card["site"]),)).fetchone()
    assert ours["value"] == "1100.00"                       # BASE is ours, so the next check does not call it a foreign change


@pytest.mark.parametrize("written,code", [((), "NOT_APPLIED"), ((3,), "PARTIAL"), ((3, 4, 1), "APPLIED_VERIFIED")])
def test_an_unknown_answer_is_settled_by_reading_every_record(w, written, code):
    rule, card = regional(w)
    w.site.script = ["500"]
    plan = w.write(w.check(rule))
    assert w.results(plan) == {card["site"]: "UNCERTAIN"} and plan["run"]["stop_code"] == "UNCERTAIN" and len(w.site.updates) == 1
    for row in w.site.prices.values():
        if row["productId"] == card["site"] and row["catalogGroupId"] in written:
            row["price"] = "1100"
    w.panel.request_reconcile(plan["run"]["id"], w.user)
    w.work()
    assert w.results(plan) == {card["site"]: code} and len(w.site.updates) == 1


def test_only_msk_and_spb_may_follow_base(w):
    rule, _ = regional(w)
    with pytest.raises(PriceStageError, match="только MSK и SPB"):
        w.panel.update_rule(rule, {"regional_groups": [78]}, w.user)
    with pytest.raises(psycopg.errors.CheckViolation):
        w.conn.execute("UPDATE publisher.price_rules SET regional_groups = '{80}' WHERE id = %s", (rule,))


# ------------------------------------------------------------------ the price record on the site

def test_missing_double_ranged_and_foreign_currency_base_prices_are_blocked(w):
    s = w.supplier()
    cards = [w.card(s, "1100", site=None) for _ in range(4)]
    w.site.product(cards[0]["site"], None)
    w.site.product(cards[1]["site"]); w.site.price(cards[1]["site"], 1, "1000")
    w.site.product(cards[2]["site"], None); w.site.price(cards[2]["site"], 1, "1000", quantity_from=1, quantity_to=10)
    w.site.product(cards[3]["site"], currency="USD")
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {"MISSING_BASE_PRICE": 1, "AMBIGUOUS_BASE_PRICE": 2, "SITE_CURRENCY": 1} and w.panel.items(plan["id"]) == []


# ------------------------------------------------------------------ the first price of a card (ADR-037)

def empty(w, price="1100", **values):
    """A linked card without any price record, and a rule that may create the first one."""
    supplier = w.supplier()
    item = w.next_id()
    w.site.product(item, None, extra=False)
    card = w.card(supplier, price, site=None, site_id=item)
    return w.rule(supplier, **{"create_first_price": True, **values}), card


def tick(w, plan):
    return [i["id"] for i in w.panel.items(plan["id"])]


def test_a_card_without_prices_gets_its_first_base_only_by_its_own_tick(w):
    rule, card = empty(w, regional_groups=[3, 4])
    plan = w.check(rule)
    row = w.rows(plan)[0]
    assert (row["code"], row["bucket"], row["old_price"], row["new_price"], row["change_pct"]) == ("FIRST_PRICE", "review", None, Decimal("1100.00"), None)
    assert plan["summary"]["targets_ready"] == 0 and w.site.updates == []
    with pytest.raises(PriceStageError):
        w.approve(plan)                                      # «все готовые» never covers a first price
    plan = w.write(plan, tick(w, plan))
    assert plan["status"] == "verified" and w.results(plan) == {card["site"]: "APPLIED_VERIFIED"}
    records = [r for r in w.site.prices.values() if r["productId"] == card["site"]]
    assert [(r["catalogGroupId"], r["price"], r["currency"]) for r in records] == [(1, "1100.00", "RUB")]      # BASE only, once
    intent, result = w.journal(plan)
    assert (intent["event"], result["event"]) == ("INTENT", "RESULT") and intent["request"]["method"] == "catalog.price.add"
    assert intent["before"]["absent"] and result["before"]["price"] is None and result["after"] == {"id": records[0]["id"], "group": 1, "price": "1100.00", "currency": "RUB"}
    assert w.rows(w.check(rule))[0]["code"] == "SKIP_UNCHANGED"
    w.reprice(card, "1150")
    assert w.write(w.check(rule))["status"] == "verified" and w.site.base(card["site"]) == "1150.00"           # from now on an ordinary card


def test_without_the_setting_no_price_is_created(w):
    rule, _ = empty(w, create_first_price=False)
    plan = w.check(rule)
    assert w.rows(plan)[0]["code"] == "MISSING_BASE_PRICE" and w.panel.items(plan["id"]) == []


def test_another_price_type_an_offer_or_a_bad_source_price_gives_no_first_price(w):
    parent, offer, partly = w.next_id(), w.next_id(), w.next_id()
    w.site.product(parent, "1000", type_="3"); w.site.offer(offer, parent, None); w.site.prices = {k: r for k, r in w.site.prices.items() if r["productId"] != offer}
    w.site.product(partly, None, extra=False); w.site.price(partly, 3, "900")
    source = w.price_list([("O", "UPDATE", "offer", offer, parent, "1100", []), ("P", "UPDATE", "product", partly, None, "1100", [])])
    assert {r["code"] for r in w.rows(w.check(w.rule(source, create_first_price=True)))} == {"MISSING_BASE_PRICE"}
    rule, _ = empty(w, price=None)
    assert w.rows(w.check(rule))[0]["code"] == "NO_PRICE"


def test_a_price_that_appeared_after_the_plan_is_left_alone(w):
    rule, card = empty(w)
    for group in (1, 4):
        plan = w.check(rule)
        w.site.price(card["site"], group, "5000")
        before = w.site.picture()
        assert w.results(w.write(plan, tick(w, plan))) == {card["site"]: "STALE_SITE"} and w.site.updates == [] and w.site.picture() == before
        w.site.prices = {k: r for k, r in w.site.prices.items() if r["productId"] != card["site"]}


@pytest.mark.parametrize("script, result, stop, created", [
    (["error200"], "REST_ERROR", None, 0), (["403"], "REST_ERROR", "AUTH_ERROR", 0), (["429", "ok"], "APPLIED_VERIFIED", None, 1),
    (["429"] * 3, "REST_ERROR", "RATE_LIMIT", 0), (["timeout_written"], "APPLIED_VERIFIED", None, 1), (["timeout_lost"], "UNCERTAIN", "UNCERTAIN", 0),
    (["extra_type"], "APPLIED_VERIFIED", "SIDE_EFFECT", 2)])
def test_every_answer_to_a_first_price_is_named_by_reading(w, script, result, stop, created):
    rule, card = empty(w)
    w.site.script = list(script)
    plan = w.check(rule)
    plan = w.write(plan, tick(w, plan))
    assert w.results(plan) == {card["site"]: result} and plan["run"]["stop_code"] == stop
    assert sum(r["productId"] == card["site"] for r in w.site.prices.values()) == created and len(w.site.updates) == len(script)


@pytest.mark.parametrize("arrived, code", [(True, "APPLIED_VERIFIED"), (False, "NOT_APPLIED")])
def test_an_uncertain_first_price_is_settled_by_reading(w, arrived, code):
    rule, card = empty(w)
    w.site.script = ["timeout_lost"]
    plan = w.check(rule)
    plan = w.write(plan, tick(w, plan))
    if arrived:
        w.site.price(card["site"], 1, "1100.00")
    w.panel.request_reconcile(plan["run"]["id"], w.user)
    w.work()
    assert w.results(plan) == {card["site"]: code} and len(w.site.updates) == 1


def test_a_first_price_is_not_rolled_back_and_not_created_again_after_it_was_removed(w):
    rule, card = empty(w)
    plan = w.check(rule)
    plan = w.write(plan, tick(w, plan))
    for ids in (None, tick(w, plan)):
        with pytest.raises(PriceStageError, match="Прежней цены не было"):
            w.panel.request_revert(plan["run"]["id"], ids, w.user)
    w.site.prices = {k: r for k, r in w.site.prices.items() if r["productId"] != card["site"]}      # a person removed it in Bitrix
    again = w.check(rule)
    row = w.rows(again)[0]
    assert row["code"] == "SITE_DRIFT" and "цены на сайте нет" in row["detail"] and w.panel.items(again["id"]) == []
    with pytest.raises(PriceStageError, match="сейчас нет"):
        w.panel.request_accept_site_price(row["id"], w.user)


def test_a_mixed_run_returns_only_the_prices_that_had_a_previous_one(w):
    supplier = w.supplier()
    item = w.next_id(); w.site.product(item, None, extra=False)
    w.card(supplier, "1100", site=None, site_id=item)
    old = w.card(supplier, "1100", site="1000")
    plan = w.check(w.rule(supplier, create_first_price=True))
    plan = w.write(plan, tick(w, plan))
    w.panel.request_revert(plan["run"]["id"], None, w.user)
    w.work()
    assert w.site.base(old["site"]) == "1000.00" and w.site.base(item) == "1100.00"


def test_the_base_price_type_must_be_the_expected_one(w):
    rule, _, _ = one(w)
    plan = w.check(rule)
    w.approve(plan)
    w.site.base_type = 7
    assert w.work()["error_code"] == "BASE_TYPE_UNCONFIRMED" and w.site.updates == []
    w.panel.request_plan(rule, w.user)
    assert w.work()["error_code"] == "BASE_TYPE_UNCONFIRMED"


# ------------------------------------------------------------------ the source price

@pytest.mark.parametrize("kw,code", [
    ({"price": None}, "NO_PRICE"), ({"price": "0"}, "NO_PRICE"), ({"raw": "от 1 100 ₽"}, "PRICE_NOT_EXACT"), ({"price": None, "raw": "по запросу"}, "PRICE_NOT_EXACT"),
    ({"raw": "1000–1200"}, "PRICE_NOT_EXACT"), ({"currency": "USD"}, "UNKNOWN_CURRENCY"), ({"currency": "GBP"}, "UNKNOWN_CURRENCY")])
def test_a_price_that_is_not_one_exact_ruble_amount_is_blocked(w, kw, code):
    s = w.supplier()
    w.card(s, **{"price": "1100", **kw})
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {code: 1} and w.panel.items(plan["id"]) == []


def test_partial_stale_and_unknown_type_sources_are_blocked(w):
    s = w.supplier(run_status="partial"); w.card(s)
    rule = w.rule(s)
    assert w.check(rule)["summary"]["codes"] == {"PARTIAL_SOURCE": 1}
    w.panel.update_rule(rule, {"allow_partial": True}, w.user)
    plan = w.check(rule)
    assert plan["summary"]["codes"] == {"READY": 1}
    for passport in ({"price_type": "unknown"}, {"vat": None}, {"price_type": "dealer"}):
        s = w.supplier(**passport); w.card(s)
        rule = w.panel.create_rule(s["scope"], w.user)
        w.panel.set_owner(rule, "sku_rest", "проверено тестом", True, w.user)
        w.panel.update_rule(rule, {**LIMITS, "mode": "preview"}, w.user)
        assert w.check(rule)["summary"]["codes"] == {"NO_PRICE_RULE": 1}, passport


def test_a_foreign_currency_needs_permission_and_a_fresh_rate(w):
    body = ("<?xml version='1.0' encoding='windows-1251'?><ValCurs Date='{d}' name='x'><Valute ID='R01235'><NumCode>840</NumCode><CharCode>USD</CharCode>"
            "<Nominal>10</Nominal><Name>USD</Name><Value>800,0000</Value></Valute></ValCurs>")
    from universal_supplier.price_lists.fx import moscow_today
    s = w.supplier(); card = w.card(s, "14", currency="USD")
    rule = w.rule(s, allow_fx=True)
    assert "FX_UNAVAILABLE" in w.check(rule)["summary"]["blockers"]            # no rate: nothing is computed
    day = moscow_today(w.clock())
    w.worker.cbr_transport = lambda url: body.format(d=day.strftime("%d.%m.%Y")).encode("cp1251")
    plan = w.check(rule)
    item = w.panel.items(plan["id"])[0]
    assert item["new_value"] == "1120.00" and item["evidence"]["fx"]["nominal"] == 10         # 14 × 800 / 10, converted once
    assert w.write(plan)["status"] == "verified" and w.site.base(card["site"]) == "1120.00"
    w.worker.cbr_transport = lambda url: body.format(d=(day - timedelta(days=9)).strftime("%d.%m.%Y")).encode("cp1251")
    old = w.check(rule)["summary"]
    assert old["codes"].get("READY") is None and (old["codes"].get("FX_STALE") or old["blockers"])


# ------------------------------------------------------------------ owners, priority, locks

def test_every_profile_starts_external_and_writes_nothing(w):
    s = w.supplier(); w.card(s)
    rule = w.panel.create_rule(s["scope"], w.user)
    row = w.panel.rule(rule)["row"]
    assert (row["mode"], row["owner"], row["schedule_kind"]) == ("external", "hold", "off")
    assert w.check(rule)["summary"]["codes"] == {"EXTERNAL_WRITER": 1}
    with pytest.raises(PriceStageError, match="после передачи владения"):
        w.panel.update_rule(rule, {**LIMITS, "mode": "rest_manual"}, w.user)
    with pytest.raises(PriceStageError, match="подтверждение"):
        w.panel.set_owner(rule, "sku_rest", "да", False, w.user)
    assert w.conn.execute("SELECT writer_mode FROM supply_channels.supplier_channels WHERE supplier_id = %s", (s["id"],)).fetchone()["writer_mode"] == "external"


def test_a_preview_shows_the_change_but_cannot_be_approved(w):
    s = w.supplier(writer_mode="external"); w.card(s)
    plan = w.check(w.rule(s, mode="preview", owner=False))
    assert plan["summary"]["codes"] == {"READY": 1}
    with pytest.raises(PriceStageError, match="только для просмотра"):
        w.approve(plan)


def test_a_card_also_priced_by_an_external_import_is_left_alone(w):
    s = w.supplier(); card = w.card(s, "1100"); free = w.card(s, "1100")
    w.price_list([("K", "UPDATE", "product", card["site"], None, "990", [])])            # a KDA price list without a profile here
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {"EXTERNAL_WRITER": 1, "READY": 1}
    assert w.write(plan)["run"]["items_applied"] == 1 and w.site.updates[0][0] == free["site"]


def test_a_registered_foreign_writer_and_a_manual_lock_give_zero_writes(w):
    rule, card, s = one(w)
    w.conn.execute("INSERT INTO publisher.foreign_writers(target_id, writer, scope, fields, source) VALUES (%s,'e2test:esol',%s,'{price}','manual')", (w.target, json.dumps({"supplier": s["code"]})))
    assert w.check(rule)["summary"]["codes"] == {"EXTERNAL_WRITER": 1}
    w.conn.execute("DELETE FROM publisher.foreign_writers WHERE writer = 'e2test:esol'")
    plan = w.check(rule)
    w.panel.lock("product", str(card["site"]), "акция", w.user)                          # after the plan, before the run
    assert w.results(w.write(plan)) == {card["site"]: "MANUAL_LOCK"} and w.site.updates == []
    assert w.check(rule)["summary"]["codes"] == {"MANUAL_LOCK": 1}
    w.panel.unlock(w.panel.locks()[0]["id"], w.user)
    assert w.check(rule)["summary"]["codes"] == {"READY": 1}


def test_two_sku_sources_conflict_until_the_order_is_set_and_never_fall_back(w):
    s1, s2 = w.supplier(), w.supplier()
    a = w.card(s1, "1100"); b = w.card(s2, "1050", catalog=a["catalog"])
    r1, r2 = w.rule(s1), w.rule(s2)
    assert w.check(r1)["summary"]["codes"] == {"SOURCE_CONFLICT": 1} == w.check(r2)["summary"]["codes"]
    w.panel.set_priority([s2["scope"], s1["scope"]], w.user)
    assert w.check(r1)["summary"]["codes"] == {"LOWER_PRIORITY": 1} and w.check(r2)["summary"]["codes"] == {"READY": 1}
    w.conn.execute("UPDATE offers SET price = NULL WHERE source_product_id = %s", (b["sp"],))
    assert w.check(r1)["summary"]["codes"] == {"PRIORITY_SOURCE_NO_PRICE": 1}


def test_an_approved_price_list_goes_before_a_crawled_price(w):
    s = w.supplier(); card = w.card(s, "1100")
    lst = w.price_list([("K", "UPDATE", "product", card["site"], None, "1090", [])])
    crawl, prices = w.rule(s), w.rule(lst)
    assert w.check(crawl)["summary"]["codes"] == {"LOWER_PRIORITY": 1} and w.check(prices)["summary"]["codes"] == {"READY": 1}


# ------------------------------------------------------------------ gates

def test_switches_target_rule_and_secrets_each_stop_the_write(w):
    rule, _, _ = one(w)

    def refused(change, code, restore=None, worker=None):
        plan = w.check(rule)
        w.approve(plan)
        change()
        job = w.work(worker)
        assert job["status"] == "failed" and job["error_code"] == code, job
        assert set(w.results(plan).values()) == {"NOT_ATTEMPTED"} and w.site.updates == []
        if restore:
            restore()
    nothing = lambda: None                                                                # noqa: E731
    refused(nothing, "WRITE_DISABLED", worker=w.make_worker(Switches()))
    refused(nothing, "WRITE_DISABLED", worker=w.make_worker(Switches(enabled=True, write_enable=True)))
    refused(lambda: w.panel.set_target_enabled(False, w.user), "TARGET_DISABLED", lambda: w.conn.execute("UPDATE publisher.targets SET enabled = true"))
    refused(lambda: w.panel.stop_rule(rule, w.user), "RULE_STOPPED", lambda: w.panel.update_rule(rule, {"mode": "rest_manual"}, w.user))
    refused(lambda: w.panel.update_rule(rule, {"title": "x"}, w.user), "RULE_CHANGED")
    refused(lambda: w.clock.move(minutes=61), "PLAN_EXPIRED")
    secret = w.secrets / "sterbrust_publisher_webhook"
    good = secret.read_text()
    refused(secret.unlink, "SECRET_MISSING", lambda: secret.write_text(good))
    refused(lambda: secret.write_text("https://evil.example.com/rest/1/NOTREAL/"), "SECRET_INVALID", lambda: secret.write_text(good))
    refused(lambda: secret.write_text(READ_URL), "SECRET_SAME_AS_READ", lambda: secret.write_text(good))
    refused(lambda: w.conn.execute("UPDATE publisher.targets SET base_url = 'https://evil.example.com'"), "SECRET_INVALID",
            lambda: w.conn.execute("UPDATE publisher.targets SET base_url = 'https://sterbrust.com'"))
    refused(lambda: w.panel.set_owner(rule, "external", "вернули импорту", True, w.user), "RULE_NOT_REST")


def test_an_expired_changed_or_used_plan_is_refused_in_the_panel(w):
    rule, _, _ = one(w)
    plan = w.check(rule)
    with pytest.raises(PriceStageError, match="не совпадает"):
        w.panel.approve(plan["id"], None, "0" * 64, w.user)
    with pytest.raises(psycopg.errors.RaiseException), w.conn.transaction():
        w.conn.execute("UPDATE publisher.plan_items SET new_value = '\"1.00\"' WHERE plan_id = %s", (plan["id"],))
    w.approve(plan)
    with pytest.raises(PriceStageError, match="уже использован"):
        w.approve(plan)
    w.panel.cancel(plan["id"], w.user)
    assert not w.worker.tick()
    plan = w.check(rule)
    w.clock.move(hours=2)
    with pytest.raises(PriceStageError, match="истёк"):
        w.approve(plan)


def test_a_yellow_item_needs_its_own_tick(w):
    rule, card, _ = one(w, "2000")
    plan = w.check(rule)
    with pytest.raises(PriceStageError, match="Не выбран"):
        w.approve(plan)
    item = w.panel.items(plan["id"])[0]
    assert item["readiness"] == "yellow" and w.write(plan, [item["id"]])["status"] == "verified"


def test_mass_change_and_a_drop_of_rows_block_the_plan(w):
    s = w.supplier(); cards = [w.card(s, "1100") for _ in range(12)]
    rule = w.rule(s, max_changed_share=Decimal("0.5"))
    plan = w.check(rule)
    assert plan["summary"]["blockers"] == ["MASS_CHANGE"]
    with pytest.raises(PriceStageError, match="заблокирован"):
        w.approve(plan)
    w.conn.execute("UPDATE source_products SET active = false WHERE id = ANY(%s)", ([c["sp"] for c in cards[:6]],))
    assert w.check(rule)["summary"]["blockers"] == ["ROWS_DROP"]
    assert w.check(rule)["summary"]["blockers"] == ["ROWS_DROP"]                          # the short list does not become the new normal


# ------------------------------------------------------------------ answers of the site

@pytest.mark.parametrize("answer,stop", [("401", "AUTH_ERROR"), ("403", "AUTH_ERROR"), ("denied200", "AUTH_ERROR")])
def test_an_authorization_error_stops_the_run_at_once(w, answer, stop):
    s = w.supplier(); [w.card(s) for _ in range(3)]
    plan = w.check(w.rule(s))
    w.site.script = [answer]
    run = w.write(plan)["run"]
    assert (run["status"], run["stop_code"], run["items_failed"], run["items_skipped"]) == ("failed", stop, 1, 2) and len(w.site.updates) == 1


def test_a_rate_limit_is_retried_twice_and_then_stops(w):
    s = w.supplier(); [w.card(s) for _ in range(2)]
    rule = w.rule(s)
    w.site.script = ["429", "503", "ok"]
    assert w.write(w.check(rule))["run"]["items_applied"] == 2
    [w.conn.execute("UPDATE offers SET price = 1150 WHERE supplier_id = %s", (s["id"],))]
    w.site.script = ["429"] * 3
    run = w.write(w.check(rule))["run"]
    assert (run["stop_code"], run["items_failed"], run["items_skipped"]) == ("RATE_LIMIT", 1, 1)


def test_the_stop_button_works_between_two_tries(w):
    rule, _, _ = one(w)
    plan = w.check(rule)
    w.site.script = ["429", "ok"]
    w.site.on_update = lambda row, new: w.panel.stop_rule(rule, w.user)
    assert w.write(plan)["run"]["stop_code"] == "RULE_STOPPED" and len(w.site.updates) == 1


def test_rest_errors_with_http_200_fail_the_item_and_three_in_a_row_stop(w):
    s = w.supplier(); [w.card(s) for _ in range(5)]
    rule = w.rule(s)
    w.site.script = ["error200", "ok", "error200", "ok", "ok"]
    run = w.write(w.check(rule))["run"]
    assert (run["status"], run["stop_code"], run["items_applied"], run["items_failed"]) == ("partially_failed", None, 3, 2)
    w.conn.execute("UPDATE offers SET price = 1120 WHERE supplier_id = %s", (s["id"],))
    w.site.script = ["error200"] * 5
    run = w.write(w.check(rule))["run"]
    assert (run["stop_code"], run["items_failed"], run["items_skipped"]) == ("TOO_MANY_ERRORS", 3, 2)


def test_a_timeout_after_the_write_is_found_by_reading_and_not_repeated(w):
    rule, card, _ = one(w)
    w.site.script = ["timeout_written"]
    assert w.write(w.check(rule))["run"]["items_applied"] == 1 and len(w.site.updates) == 1


@pytest.mark.parametrize("answer", ["timeout_lost", "500", "ok_not_written"])
def test_an_unknown_outcome_stops_the_run_and_waits_for_a_check(w, answer):
    s = w.supplier(); cards = [w.card(s) for _ in range(2)]
    rule = w.rule(s)
    w.site.script = [answer]
    plan = w.write(w.check(rule))
    first = cards[0]["site"]
    assert w.results(plan) == {first: "UNCERTAIN", cards[1]["site"]: "NOT_ATTEMPTED"} and len(w.site.updates) == 1
    assert plan["run"]["stop_code"] == "UNCERTAIN" and plan["run"]["items_uncertain"] == 1
    assert w.check(rule)["summary"]["codes"] == {"UNCERTAIN_PENDING": 1, "READY": 1}
    w.panel.request_reconcile(plan["run"]["id"], w.user)
    w.work()
    assert w.results(plan)[first] == "NOT_APPLIED" and w.check(rule)["summary"]["targets_ready"] == 2 and len(w.site.updates) == 1


def test_a_site_that_goes_down_during_readback_leaves_uncertain_then_reconcile_confirms(w):
    rule, card, _ = one(w)
    plan = w.check(rule)
    w.site.on_update = lambda row, new: setattr(w.site, "read_down", True)
    done = w.write(plan)
    assert w.results(plan) == {card["site"]: "UNCERTAIN"}
    w.site.read_down = False
    w.panel.request_reconcile(done["run"]["id"], w.user); w.work()
    assert w.results(plan) == {card["site"]: "APPLIED_VERIFIED"} and w.panel.plan(plan["id"])["run"]["items_applied"] == 1


def test_a_changed_neighbour_price_stops_the_run(w):
    s = w.supplier(); [w.card(s) for _ in range(2)]
    w.site.script = ["recalc"]
    plan = w.write(w.check(w.rule(s)))
    assert plan["run"]["stop_code"] == "SIDE_EFFECT" and len(w.site.updates) == 1 and any(l["event"] == "ALERT" for l in w.journal(plan))


# ------------------------------------------------------------------ the parent of an offer: the site recalculates it (ADR-035)

def family(w, *offers, parent="1000", **rule):
    """A product with offers ``(price on the site, new price or None, in stock)``.  Returns ``(plan, parent id, offer ids)``."""
    top = w.next_id(); w.site.product(top, parent, type_="3")
    ids, rows = [], []
    for number, (old, new, stock) in enumerate(offers):
        ids.append(w.next_id()); w.site.offer(ids[-1], top, old, available=stock)
        if new:
            rows.append((f"V-{number}", "UPDATE", "offer", ids[-1], top, new, []))
    return w.check(w.rule(w.price_list(rows), **rule)), top, ids


def foreseen(w, plan):
    return {int(i["target_ref_id"]): i["evidence"]["parent"]["prices"] and [(p["group"], p["price"], p["new"]) for p in i["evidence"]["parent"]["prices"]] for i in w.panel.items(plan["id"])}


def test_the_parent_follows_its_offers_and_the_run_goes_on(w):
    plan, top, (a, b, sold_out) = family(w, ("1000", "1100", True), ("1050", "1120", True), ("900", None, False))
    assert foreseen(w, plan) == {a: [(1, "1000.00", "1100.00")], b: [(1, "1000.00", "1100.00")]} and plan["summary"]["targets_ready"] == 2
    plan = w.write(plan)
    assert plan["status"] == "verified" and plan["run"]["stop_code"] is None and plan["run"]["items_applied"] == 2
    lines = [l for l in w.journal(plan) if l["event"] == "PARENT"]      # 1000 -> 1050 after the first offer, -> 1100 after the second
    assert [(l["code"], l["before"]["prices"][0]["price"], l["after"]["prices"][0]["price"]) for l in lines] == [
        ("PARENT_FOLLOWED", "1000.00", "1050.00"), ("PARENT_FOLLOWED", "1050.00", "1100.00")]
    assert not lines[0]["verified"] and w.results(plan) == {a: "APPLIED_VERIFIED", b: "APPLIED_VERIFIED"}
    assert Decimal(w.site.base(top)) == 1100 and w.site.base(sold_out) == "900" and top not in [u[0] for u in w.site.updates]


def test_without_offers_in_stock_all_of_them_count(w):
    plan, top, (a, b) = family(w, ("1000", "1100", False), ("1040", None, False))
    assert foreseen(w, plan)[a] == [(1, "1000.00", "1040.00")]
    assert w.write(plan)["status"] == "verified" and Decimal(w.site.base(top)) == 1040


def test_an_offer_out_of_stock_does_not_move_the_parent(w):
    plan, top, (a, b) = family(w, ("900", "950", False), ("1000", None, True))
    assert foreseen(w, plan)[a] == [(1, "1000.00", "1000.00")]
    plan = w.write(plan)
    assert plan["status"] == "verified" and w.site.base(top) == "1000" and not [l for l in w.journal(plan) if l["event"] == "PARENT"]


def test_the_parent_regional_prices_follow_too(w):
    top, offer = w.next_id(), w.next_id()
    w.site.product(top, "1000", type_="3"); w.site.offer(offer, top, "1000")
    for item in (top, offer):
        w.site.price(item, 3, "1000"); w.site.price(item, 4, "1000")
    plan = w.check(w.rule(w.price_list([("O", "UPDATE", "offer", offer, top, "1100", [])]), regional_groups=[3, 4]))
    assert foreseen(w, plan)[offer] == [(g, "1000.00", "1100.00") for g in (1, 3, 4)]
    plan = w.write(plan)
    assert plan["status"] == "verified" and {r["catalogGroupId"]: Decimal(r["price"]) for r in w.site.prices.values() if r["productId"] == top} == {1: 1100, 2: 777, 3: 1100, 4: 1100}


def test_a_parent_without_a_price_gets_its_first_record(w):
    plan, top, (a,) = family(w, ("1000", "1100", True), parent=None)
    assert foreseen(w, plan)[a] == [(1, None, "1100.00")]
    assert w.write(plan)["status"] == "verified" and Decimal(w.site.base(top)) == 1100


@pytest.mark.parametrize("rule, stop, event", [("1099", "SIDE_EFFECT", "ALERT"), ("off", "PARENT_NOT_UPDATED", "PARENT")])
def test_any_other_price_of_the_parent_stops_the_run(w, rule, stop, event):
    w.site.parent_rule = rule
    plan, top, (a, b) = family(w, ("1000", "1100", True), ("1050", "1120", True))
    plan = w.write(plan)
    assert plan["run"]["stop_code"] == stop and len(w.site.updates) == 1 and w.journal(plan)[-1]["event"] == event
    assert w.results(plan) == {a: "APPLIED_VERIFIED", b: "NOT_ATTEMPTED"}


def test_another_record_of_the_parent_still_stops_the_run(w):
    plan, top, _ = family(w, ("1000", "1100", True))
    wholesale = next(r for r in w.site.prices.values() if r["productId"] == top and r["catalogGroupId"] == 2)
    w.site.on_update = lambda row, new: wholesale.update(price="1")
    plan = w.write(plan)
    alert = w.journal(plan)[-1]
    assert plan["run"]["stop_code"] == "SIDE_EFFECT" and len(alert["before"]["rows"]) == len(alert["after"]["rows"]) == 1      # the expected move is not in it


def test_a_change_of_stock_after_the_plan_stops_the_card(w):
    plan, _, (a, b) = family(w, ("1000", "1100", True), ("1050", None, True))
    w.site.offers[b]["available"] = "N"
    assert w.results(w.write(plan)) == {a: "PARENT_CHANGED"} and w.site.updates == []


def test_a_large_jump_of_the_parent_needs_its_own_tick(w):
    plan, top, (a,) = family(w, ("1000", "1100", True), parent="500")
    row = w.rows(plan)[0]
    assert row["code"] == "THRESHOLD_REVIEW" and "основной карточки" in row["detail"] and row["parent"]["id"] == str(top)
    item = w.panel.items(plan["id"])[0]
    assert item["readiness"] == "yellow" and w.write(plan, [item["id"]])["status"] == "verified"


def test_an_unclear_neighbour_gives_no_prediction_and_the_old_guard(w):
    top, a, b = (w.next_id() for _ in range(3))
    w.site.product(top, "1000", type_="3"); w.site.offer(a, top, "1000"); w.site.offer(b, top, "1050", currency="USD")
    plan = w.check(w.rule(w.price_list([("O", "UPDATE", "offer", a, top, "1040", [])])))
    assert foreseen(w, plan)[a] is None and "посчитать нельзя" in w.rows(plan)[0]["detail"]
    assert w.write(plan)["run"]["stop_code"] == "SIDE_EFFECT"


def test_a_rollback_of_an_offer_returns_the_parent_as_well(w):
    plan, top, (a, b) = family(w, ("1000", "1100", True), ("1050", None, True))
    plan = w.write(plan)
    assert Decimal(w.site.base(top)) == 1050
    back = w.panel.request_revert(plan["run"]["id"], None, w.user)
    w.work()
    back = w.panel.plan(back)
    assert back["status"] == "verified" and back["run"]["stop_code"] is None and Decimal(w.site.base(top)) == Decimal(w.site.base(a)) == 1000


# ------------------------------------------------------------------ drift, parallel work, crash

def test_a_price_changed_by_someone_else_is_never_overwritten(w):
    s = w.supplier(); a, b = w.card(s), w.card(s)
    rule = w.rule(s)
    plan = w.check(rule)
    base = {i: next(r for r in w.site.prices.values() if r["productId"] == i and r["catalogGroupId"] == 1) for i in (a["site"], b["site"])}
    base[a["site"]]["price"], base[b["site"]]["price"] = "900", "1100.00"
    assert w.results(w.write(plan)) == {a["site"]: "STALE_SITE", b["site"]: "ALREADY_APPLIED"} and w.site.updates == []
    base[a["site"]]["price"] = base[b["site"]]["price"] = "1000"
    w.write(w.check(rule))
    base[a["site"]]["price"] = "1234"                                                     # a manual edit after our write
    drift = w.check(rule)
    assert drift["summary"]["codes"] == {"SITE_DRIFT": 1, "SKIP_UNCHANGED": 1}
    w.panel.request_accept_site_price(w.rows(drift, code="SITE_DRIFT")[0]["id"], w.user); w.work()
    assert "SITE_DRIFT" not in w.check(rule)["summary"]["codes"] and w.site.base(a["site"]) == "1234"


def test_two_workers_write_one_card_once(w):
    rule, card, _ = one(w)
    first, second = w.check(rule), w.check(rule)
    w.approve(first); w.approve(second)
    barrier, errors = threading.Barrier(2), []

    def go():
        try:
            worker = w.make_worker()
            barrier.wait()
            worker.tick(); worker.tick()
        except Exception as error:                                                        # noqa: BLE001
            errors.append(error)
    threads = [threading.Thread(target=go) for _ in range(2)]
    [x.start() for x in threads]; [x.join(60) for x in threads]
    while w.worker.tick():
        pass
    assert not errors and len(w.site.updates) == 1
    assert sorted([w.results(first)[card["site"]], w.results(second)[card["site"]]]) == ["ALREADY_APPLIED", "APPLIED_VERIFIED"]


@pytest.mark.parametrize("written", [True, False])
def test_a_crash_in_the_middle_is_settled_by_reading_and_does_not_continue(w, written):
    s = w.supplier(); a, b = w.card(s), w.card(s)
    rule = w.rule(s)
    plan = w.check(rule)
    w.approve(plan)

    class Died(BaseException):
        pass

    def die(row, new):
        if written:
            row["price"] = new
        raise Died()
    w.site.on_update = die
    real, w.worker.store.finish_job = w.worker.store.finish_job, lambda *x, **k: None       # a killed process finishes nothing
    # the fake "post" is wrapped by the writer, which turns an Exception into «unknown»; a BaseException is the kill
    with pytest.raises(Died):
        w.worker.tick()
    w.worker.store.finish_job, w.site.on_update = real, None
    assert not w.worker.tick()                                                            # the lease has not run out: nobody touches it
    w.clock.move(minutes=11)
    assert not w.make_worker().tick()
    assert w.results(plan) == {a["site"]: "APPLIED_VERIFIED" if written else "NOT_APPLIED", b["site"]: "NOT_ATTEMPTED"}
    run = w.panel.plan(plan["id"])["run"]
    assert run["stop_code"] == "INTERRUPTED" and run["status"] != "running" and len(w.site.updates) == 1


# ------------------------------------------------------------------ rollback

def test_a_rollback_restores_the_price_once_and_respects_a_later_edit(w):
    s = w.supplier(); a, b, c = w.card(s, "1100"), w.card(s, "1100"), w.card(s, "1100")
    rule = w.rule(s)
    run = w.write(w.check(rule))["run"]["id"]
    other = next(r for r in w.site.prices.values() if r["productId"] == b["site"] and r["catalogGroupId"] == 1)
    other["price"] = "1111"
    w.panel.stop_rule(rule, w.user)                                                       # a stopped profile can still be rolled back
    items = {i["target_ref_id"]: i["id"] for i in w.panel.items(w.panel._one("SELECT plan_id FROM publisher.apply_runs WHERE id=%s", (run,))["plan_id"])}
    back = w.panel.request_revert(run, [items[str(a["site"])], items[str(b["site"])]], w.user)
    w.work()
    assert w.results({"id": back}) == {a["site"]: "APPLIED_VERIFIED", b["site"]: "ROLLBACK_CONFLICT"}
    assert w.site.base(a["site"]) == "1000.00" and w.site.base(b["site"]) == "1111" and w.site.base(c["site"]) == "1100.00"
    writes = len(w.site.updates)
    assert w.panel.request_revert(run, [items[str(a["site"])]], w.user) is None and len(w.site.updates) == writes
    assert w.panel.request_revert(run, None, w.user) is not None                          # the rest of the run: b again and c
    w.work()
    assert w.site.base(c["site"]) == "1000.00" and w.site.base(b["site"]) == "1111" and len(w.site.updates) == writes + 1


# ------------------------------------------------------------------ schedule and automatic mode

def auto_profile(w, **kw):
    s = w.supplier(); cards = [w.card(s) for _ in range(3)]
    rule = w.rule(s, **kw)
    return s, cards, rule


def pilot(w, rule):
    run = w.write(w.check(rule))["run"]["id"]
    w.panel.request_revert(run, None, w.user); w.work()


def test_automatic_mode_needs_a_pilot_a_rollback_and_a_permission(w):
    s, cards, rule = auto_profile(w)
    with pytest.raises(PriceStageError, match="пилота"):
        w.panel.update_rule(rule, {"mode": "rest_auto"}, w.user)
    pilot(w, rule)
    w.panel.update_rule(rule, {"mode": "rest_auto", "schedule_kind": "after_success"}, w.user)
    w.clock.move(minutes=2)
    job = w.work()                                                                        # no permission yet: the plan waits for a person
    assert job["slot"] == f"after:run:{s['run']}" and job["result"]["auto"] == "PERMISSION_EXPIRED" and not w.worker.tick()
    w.panel.allow_auto(rule, 100, 30, w.user)
    run = w.conn.execute("INSERT INTO crawl_runs(supplier_id, crawl_type, status, started_at, finished_at) VALUES (%s,'full','succeeded',%s,%s) RETURNING id",
                         (s["id"], w.at + timedelta(minutes=31), w.at + timedelta(minutes=40))).fetchone()["id"]
    w.reprice(cards[0], "2000")                                                           # a jump stays for a person
    w.clock.move(minutes=2)
    writes = len(w.site.updates)
    job = w.work()
    assert job["slot"] == f"after:run:{run}" and job["result"]["auto"] == "QUEUED"
    w.work()
    done = w.panel.plan(job["plan_id"])
    assert done["run"]["items_applied"] == 2 and len(w.site.updates) == writes + 2 and w.site.base(cards[0]["site"]) == "1000.00"
    assert {l["actor_user_id"] for l in w.journal(done)} == {None}
    w.clock.move(minutes=2)
    assert not w.worker.tick()                                                            # the same snapshot starts nothing twice


def ready_auto(w, **kw):
    s, cards, rule = auto_profile(w)
    pilot(w, rule)
    w.panel.update_rule(rule, {"mode": "rest_auto", "schedule_kind": "after_success", **kw}, w.user)
    return cards, rule


def test_any_failure_or_a_limit_ends_the_automatic_mode(w):
    cards, rule = ready_auto(w)
    w.panel.allow_auto(rule, 2, 30, w.user)
    w.clock.move(minutes=2)
    writes = len(w.site.updates)
    assert w.work()["result"]["auto"] == "AUTO_LIMIT" and len(w.site.updates) == writes     # three changes, two allowed: none is written
    w.panel.allow_auto(rule, 100, 30, w.user)
    w.conn.execute("UPDATE publisher.price_jobs SET slot = NULL WHERE price_rule_id = %s", (rule,))
    w.site.script = ["403"]
    w.clock.move(minutes=2)
    assert w.work()["result"]["auto"] == "QUEUED"
    assert w.work()["result"]["stop_code"] == "AUTH_ERROR" and w.panel.rule(rule)["auto"] is None


def test_the_server_switch_for_automatic_writes_is_separate(w):
    cards, rule = ready_auto(w)
    w.panel.allow_auto(rule, 100, 30, w.user)
    w.clock.move(minutes=2)
    manual_only = w.make_worker(Switches(enabled=True, write_enable=True, targets_enabled=frozenset({"sterbrust_bitrix"})))
    assert w.work(manual_only)["result"]["auto"] == "PERMISSION_EXPIRED"


def test_a_daily_schedule_starts_one_check_a_day(w):
    s, cards, rule = auto_profile(w)
    from publisher.prices.worker import MOSCOW
    w.clock.value = w.clock().astimezone(MOSCOW).replace(hour=12, minute=0)
    w.panel.update_rule(rule, {"schedule_kind": "daily", "schedule_time": "08:30"}, w.user)
    assert not w.worker.tick()                                                            # missed by more than three hours: not today
    w.panel.update_rule(rule, {"schedule_time": "11:30"}, w.user)
    w.clock.move(minutes=2)
    assert w.work()["slot"] == f"daily:{w.clock().date()}"
    w.clock.move(minutes=2)
    assert not w.worker.tick()


# ------------------------------------------------------------------ connection and secrets

def test_the_connection_check_only_reads_and_the_target_needs_it(w):
    w.conn.execute("UPDATE publisher.targets SET enabled = false")
    w.conn.execute("UPDATE publisher.price_jobs SET status = 'cancelled' WHERE kind = 'check_connection'")
    with pytest.raises(PriceStageError):
        w.panel.set_target_enabled(True, w.user)
    w.panel.request_check(w.user)
    result = w.work()["result"]
    assert result["ok"] and result["write_ready"] and result["base_type"] == 1 and result["methods"]["catalog.price.update"] is True and w.site.updates == []
    w.panel.set_target_enabled(True, w.user)
    w.site.update_available = False
    w.panel.request_check(w.user)
    result = w.work()["result"]
    assert result["ok"] and not result["write_ready"] and "недоступен" in result["problems"][0]["text"]
    w.site.read_down = True
    w.panel.request_check(w.user)
    assert w.work()["result"]["ok"] is False
    w.site.read_down = False


def test_no_secret_reaches_the_database_the_export_or_the_log(w, caplog):
    caplog.set_level("DEBUG")
    s = w.supplier(); [w.card(s) for _ in range(5)]
    w.site.script = ["500"]
    plan = w.write(w.check(w.rule(s)))
    w.panel.request_check(w.user); w.work()
    dump = caplog.text
    for table in ("publisher.apply_log", "publisher.price_jobs", "publisher.plans", "publisher.plan_items", "publisher.price_plan_rows", "publisher.apply_runs", "audit_events", "publisher.worker_state"):
        dump += "\n".join(r["x"] or "" for r in w.conn.execute(f"SELECT row_to_json(q)::text AS x FROM {table} q").fetchall())
    dump += b"".join(export.csv_lines(w.rows(plan), "results")).decode()
    assert not leaked(dump)


def test_the_panel_role_cannot_write_the_journal_and_the_worker_cannot_change_rules(w):
    for role, sql in (("publisher_app", "INSERT INTO publisher.apply_log(run_id, item_id) VALUES (1, 1)"), ("publisher_app", "INSERT INTO publisher.price_plan_rows(plan_id, row_no, bucket, code) VALUES (1,1,'ready','READY')"),
                      ("publisher_worker", "UPDATE publisher.price_rules SET mode = 'rest_auto'"), ("publisher_worker", "UPDATE publisher.targets SET enabled = true"),
                      ("publisher_worker", "UPDATE product_matches SET is_current = true"), ("publisher_worker", "INSERT INTO publisher.standing_rules(target_id, field_kind, condition, approved_by) VALUES (1,'price','{}',1)")):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), w.conn.transaction():
            w.conn.execute(f"SET LOCAL ROLE {role}")
            w.conn.execute(sql)
    with pytest.raises(psycopg.errors.RaiseException), w.conn.transaction():
        w.conn.execute("DELETE FROM publisher.price_plan_rows WHERE id = (SELECT min(id) FROM publisher.price_plan_rows)")
