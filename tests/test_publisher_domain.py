"""Publisher base (E0): field owners, match levels, thresholds, flags, price rule, standing rules, switches, interface.

ТЗ 13.1 item 1.  Pure rules, no database and no network.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from publisher import config as switches
from publisher.domain import policies as pol
from publisher.domain import rules
from publisher.domain import types as t
from publisher.domain.price_rule import Fx, PriceRule, SourcePrice, build_price, to_site_rub
from publisher.domain.thresholds import DEFAULT, Thresholds, brand_share_exceeded, is_big_delta, run_size_allowed
from publisher.targets import SITE_TARGET_METHODS, SiteTarget

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 17)


# ------------------------------------------------------------------ switches (ТЗ 5.2)

def test_every_switch_is_off_by_default():
    sw = switches.load({})
    assert (sw.enabled, sw.write_enable, sw.standing_rules_enabled, sw.dwh_enabled, sw.supply_channels_enabled) == (False,) * 5
    assert sw.targets_enabled == frozenset()
    assert sw.may_write("sterbrust_bitrix") is False and sw.may_apply_standing_rules("sterbrust_bitrix") is False


@pytest.mark.parametrize("value", ["yes", "TRUE", "1", "Y", " no", "", "YES "])
def test_only_the_exact_text_yes_turns_a_switch_on(value):
    on = switches.load({"PUBLISHER_ENABLED": value}).enabled
    assert on is (value.strip() == "YES")


def test_writing_needs_the_section_the_write_switch_and_a_listed_target():
    env = {"PUBLISHER_ENABLED": "YES", "PUBLISHER_WRITE_ENABLE": "YES", "PUBLISHER_TARGETS_ENABLED": "sterbrust_bitrix, other"}
    sw = switches.load(env)
    assert sw.may_write("sterbrust_bitrix") and sw.may_write("other") and not sw.may_write("third")
    for drop in ("PUBLISHER_ENABLED", "PUBLISHER_WRITE_ENABLE", "PUBLISHER_TARGETS_ENABLED"):
        assert not switches.load({k: v for k, v in env.items() if k != drop}).may_write("sterbrust_bitrix")


def test_standing_rules_need_their_own_switch():
    env = {"PUBLISHER_ENABLED": "YES", "PUBLISHER_WRITE_ENABLE": "YES", "PUBLISHER_TARGETS_ENABLED": "sterbrust_bitrix"}
    assert not switches.load(env).may_apply_standing_rules("sterbrust_bitrix")
    assert switches.load({**env, "PUBLISHER_STANDING_RULES_ENABLED": "YES"}).may_apply_standing_rules("sterbrust_bitrix")


def test_the_old_stage7_write_switch_does_not_open_the_publisher():
    sw = switches.load({"STERBRUST_WRITE_ENABLE": "YES", "STERBRUST_IMPORT_ENABLE": "YES"})
    assert sw.enabled is False and sw.write_enable is False and not sw.may_write("sterbrust_bitrix")
    assert "STERBRUST_WRITE_ENABLE" not in (ROOT / "publisher" / "config.py").read_text(encoding="utf-8").split('"""')[2]


# ------------------------------------------------------------------ field owners and match levels (ТЗ 8.1)

def test_initial_field_policies_follow_the_table():
    p = pol.INITIAL_FIELD_POLICIES
    assert (p[t.PRICE].owner, p[t.PRICE].first_publish_mode, p[t.PRICE].min_match_level) == ("sku", "overwrite", "auto_strict")
    assert p[t.PROPERTIES].first_publish_mode == "only_empty" and p[t.PROPERTIES].min_match_level == "auto_strict"
    for kind in (t.DESCRIPTION, t.MAIN_IMAGE, t.GALLERY, t.NAME, t.BRAND, t.ACTIVE):
        assert p[kind].needs_review is True and p[kind].min_match_level == "operator"
    assert p[t.NAME].first_publish_mode == "do_not_touch"
    assert (p[t.SECTION].owner, p[t.SECTION].first_publish_mode) == ("human", "new_only")
    for kind in (t.CODE, t.SEO):                          # the site owns them: never written
        assert (p[kind].owner, p[kind].first_publish_mode, p[kind].min_match_level) == ("site", "never", None)
    assert set(p) == set(t.FIELD_KINDS)


def test_policies_equal_the_rows_that_migration_028_inserts():
    sql = (ROOT / "migrations" / "028_publisher.sql").read_text(encoding="utf-8")
    block = sql[sql.index("INSERT INTO publisher.field_policies"):sql.index("WHERE t.code = 'sterbrust_bitrix';")]
    rows_in_sql = {}
    for match in re.finditer(r"\('(\w+)',\s*'(\w+)',\s*(NULL|'\w+'),\s*(NULL|'\w+'),\s*(true|false)\)", block):
        kind, owner, mode, level, review = match.groups()
        rows_in_sql[kind] = (owner, None if mode == "NULL" else mode.strip("'"), None if level == "NULL" else level.strip("'"), review == "true")
    expected = {k: (v.owner, v.first_publish_mode, v.min_match_level, v.needs_review) for k, v in pol.INITIAL_FIELD_POLICIES.items()}
    assert rows_in_sql == expected


def test_match_statuses_are_the_ones_the_database_allows():
    sql = (ROOT / "migrations" / "006_sterbrust_registry_and_matching.sql").read_text(encoding="utf-8")
    allowed = set(re.search(r"product_matches_status_ck CHECK \(status IN \(([^)]*)\)", sql).group(1).replace("'", "").replace(" ", "").split(","))
    assert allowed == pol.RELIABLE_STATUSES | pol.NEVER_PUBLISHED_STATUSES
    assert pol.RELIABLE_STATUSES == {"EXACT_MATCH", "HIGH_CONFIDENCE_MATCH"}


@pytest.mark.parametrize("status", ["REVIEW", "CONFLICT", "NEW_CANDIDATE"])
def test_unreliable_statuses_never_publish_without_an_operator(status):
    match = pol.MatchEvidence(status, equal_brand_and_article=True, equal_supplier_id_or_ean=True)
    assert pol.match_level_ok(pol.AUTO_STRICT, match) is False and pol.match_level_ok(pol.OPERATOR, match) is False


def test_auto_strict_needs_a_reliable_status_and_equal_keys():
    assert pol.match_level_ok(pol.AUTO_STRICT, pol.MatchEvidence("EXACT_MATCH", equal_brand_and_article=True))
    assert pol.match_level_ok(pol.AUTO_STRICT, pol.MatchEvidence("HIGH_CONFIDENCE_MATCH", equal_supplier_id_or_ean=True))
    assert not pol.match_level_ok(pol.AUTO_STRICT, pol.MatchEvidence("EXACT_MATCH"))               # brand or article differ
    assert not pol.match_level_ok(pol.AUTO_STRICT, None)


def test_operator_level_is_only_an_operator_decision():
    strong = pol.MatchEvidence("EXACT_MATCH", True, True)
    assert pol.match_level_ok(pol.OPERATOR, strong) is False
    assert pol.match_level_ok(pol.OPERATOR, pol.MatchEvidence("REVIEW", operator_decision=True)) is True
    assert pol.match_level_ok(pol.AUTO_STRICT, pol.MatchEvidence("CONFLICT", operator_decision=True)) is True
    assert pol.match_level_ok(None, None) is True                                                   # a field with no level


@pytest.mark.parametrize("mode,empty,new,enabled,expected", [
    (pol.OVERWRITE, False, False, False, True), (pol.ONLY_EMPTY, True, False, False, True),
    (pol.ONLY_EMPTY, False, False, False, False), (pol.NEW_ONLY, False, True, False, True),
    (pol.NEW_ONLY, True, False, False, False), (pol.DO_NOT_TOUCH, True, True, False, False),
    (pol.DO_NOT_TOUCH, True, True, True, True), (pol.NEVER, True, True, True, False), (None, False, False, False, True)])
def test_first_publication_modes(mode, empty, new, enabled, expected):
    assert pol.write_allowed_first_time(mode, site_value_empty=empty, is_new_product=new, enabled_for_product=enabled) is expected


def test_unknown_first_publication_mode_is_an_error():
    with pytest.raises(ValueError):
        pol.write_allowed_first_time("sometimes", site_value_empty=True, is_new_product=True)


# ------------------------------------------------------------------ flags (ТЗ 8.2)

def flags(**kw):
    base = dict(field_key=t.PRICE, old_value=100, new_value=101, site_value=100, published_hash=rules.value_hash(100),
                lock=None, writers=[], product={"supplier": "kami", "brand": "Acme"})
    return rules.item_flags(**{**base, **kw})


def test_a_clean_item_has_no_flags_and_may_apply():
    assert flags() == frozenset() and rules.may_apply(flags())


def test_manual_edit_is_a_site_value_that_differs_from_what_sku_wrote():
    assert t.MANUAL_EDIT in flags(site_value=120)
    assert t.MANUAL_EDIT not in flags(published_hash=None, site_value=120)        # never published: nothing to protect
    assert not rules.may_apply(flags(site_value=120))                              # not applied by default


def test_foreign_writer_covers_a_field_inside_its_scope_only():
    kda = t.ForeignWriter("kda:98", {"supplier": "tecna", "brand": ["Acme", "Beta"]}, frozenset({t.PRICE, t.QUANTITY}))
    assert t.FOREIGN_WRITER in flags(writers=[kda], product={"supplier": "tecna", "brand": "Acme"})
    assert t.FOREIGN_WRITER not in flags(writers=[kda], product={"supplier": "kami", "brand": "Acme"})   # another supplier
    assert t.FOREIGN_WRITER not in flags(writers=[kda], field_key=t.DESCRIPTION, product={"supplier": "tecna", "brand": "Acme"})
    everything = t.ForeignWriter("esol", {}, frozenset({t.PRICE}))                                       # empty scope = all
    assert t.FOREIGN_WRITER in flags(writers=[everything])
    assert t.FOREIGN_WRITER in flags(supplier_mode_external=True)                  # writer mode «external» always owns the field


def test_a_locked_product_is_not_touched():
    assert t.LOCKED in flags(lock=rules.Lock(frozenset()))                         # whole product
    assert t.LOCKED in flags(lock=rules.Lock(frozenset({t.PRICE})))
    assert t.LOCKED not in flags(lock=rules.Lock(frozenset({t.DESCRIPTION})))
    assert not rules.may_apply(flags(lock=rules.Lock(frozenset())))


def test_big_delta_flag_on_price_only():
    assert t.BIG_DELTA in flags(old_value=100, new_value=116)
    assert t.BIG_DELTA not in flags(old_value=100, new_value=115)                  # exactly 15% is not above the threshold
    assert t.BIG_DELTA not in flags(field_key=t.QUANTITY, old_value=1, new_value=1000)
    assert rules.may_apply({t.BIG_DELTA})                                          # applies after one-by-one approval
    assert not rules.may_apply({t.BELOW_COST})


def test_idempotency_key_follows_target_item_field_and_new_value():
    ref = t.TargetRef(t.KIND_OFFER, "11")
    key = rules.idempotency_key("sterbrust_bitrix", ref, t.PRICE, 100)
    assert key == rules.idempotency_key("sterbrust_bitrix", t.TargetRef("offer", "11"), "price", 100)
    assert key != rules.idempotency_key("sterbrust_bitrix", ref, t.PRICE, 101)
    assert key != rules.idempotency_key("sterbrust_bitrix", t.TargetRef(t.KIND_PRODUCT, "11"), t.PRICE, 100)
    assert key.startswith("sterbrust_bitrix:offer:11:price:")


def test_target_ref_names_product_or_trade_offer():
    ref = t.TargetRef("offer", "80-1")
    assert ref.kind == "offer" and ref.id == "80-1" and ref == ("offer", "80-1")
    assert {t.KIND_PRODUCT, t.KIND_OFFER} == {"product", "offer"}


# ------------------------------------------------------------------ source priority (ТЗ 8.2.5)

def test_source_priority_picks_the_first_supplier_with_a_value():
    assert rules.choose_by_source_priority({"a": 10, "b": 12}, ["b", "a"]) == (12, frozenset())
    assert rules.choose_by_source_priority({"a": 10, "b": None}, ["b", "a"]) == (10, frozenset())   # empty never wins


def test_without_priority_equal_values_pass_and_different_ones_conflict():
    assert rules.choose_by_source_priority({"a": 10, "b": 10}, []) == (10, frozenset())
    assert rules.choose_by_source_priority({"a": 10, "b": 12}, []) == (None, frozenset({t.SOURCE_CONFLICT}))
    assert rules.choose_by_source_priority({"a": None, "b": ""}, []) == (None, frozenset())


# ------------------------------------------------------------------ thresholds (ТЗ 12.3)

def test_default_thresholds_are_the_table():
    d = DEFAULT
    assert (d.first_run_items, d.single_run_items, d.standing_rule_items_per_day, d.price_change_pct) == (10, 2000, 3000, 15.0)
    assert (d.brand_price_share_per_day, d.new_products_per_day, d.file_rejected_share, d.file_rows_change_share) == (0.5, 200, 0.05, 0.30)


def test_run_size_and_brand_share():
    assert run_size_allowed(10, first_run=True) and not run_size_allowed(11, first_run=True)
    assert run_size_allowed(2000, first_run=False) and not run_size_allowed(2001, first_run=False)
    assert brand_share_exceeded(51, 100) and not brand_share_exceeded(50, 100) and not brand_share_exceeded(5, 0)
    assert is_big_delta(0, 10) is False and is_big_delta(100, 80, Thresholds(price_change_pct=25)) is False


def test_channel_layer_defaults_equal_the_publisher_thresholds():
    from supply_channels.config import Limits
    limits = Limits()
    assert (limits.max_rejected_share, limits.max_rows_change_share) == (DEFAULT.file_rejected_share, DEFAULT.file_rows_change_share)


# ------------------------------------------------------------------ price rule (ТЗ 8.3)

def price(value, currency="RUB", state="numeric_public", vat=None, supplier="kami"):
    return SourcePrice(supplier, state, None if value is None else Decimal(str(value)), currency, vat)


FX = {"USD": Fx(Decimal("92.5"), TODAY), "CNY": Fx(Decimal("12.4"), TODAY - timedelta(days=1))}


def build(sources, rule=PriceRule(), **kw):
    args = dict(priority=[], current=None, site_wants_vat=True, fx=FX, today=TODAY)
    return build_price(sources, rule, **{**args, **kw})


def test_rub_price_is_rounded_to_whole_rubles_half_up():
    assert build([price("1000.5")]).value == Decimal("1001")
    assert build([price("1000.49")]).value == Decimal("1000")
    assert build([price("1234.5")], PriceRule(rounding=Decimal("10"))).value == Decimal("1230")


def test_foreign_currency_uses_the_course_and_keeps_it_in_the_evidence():
    result = build([price("100", "USD")])
    assert result.value == Decimal("9250") and result.evidence["fx_rate"] == "92.5" and result.evidence["fx_date"] == "2026-12-17"
    assert result.evidence["source_price"] == "100" and result.evidence["currency"] == "USD"


def test_a_stale_course_builds_no_item():
    old = {"USD": Fx(Decimal("92.5"), TODAY - timedelta(days=4))}
    result = build([price("100", "USD")], fx=old)
    assert result.value is None and result.reason == "FX_STALE"
    assert build([price("100", "USD")], PriceRule(max_fx_age_days=5), fx=old).value == Decimal("9250")
    assert build([price("100", "EUR")]).reason == "FX_STALE"                      # no course at all
    assert build([price("100", "USD")], fx={}).reason == "FX_STALE"


def test_a_currency_outside_the_list_builds_no_item():
    assert build([price("100", "GBP")]).reason == "CURRENCY_NOT_ALLOWED" and build([price("100", None)]).reason == "CURRENCY_NOT_ALLOWED"


@pytest.mark.parametrize("supplier_vat,site_vat,expected", [(False, True, "1200"), (True, False, "833"), (True, True, "1000"),
                                                            (False, False, "1000"), (None, True, "1000")])
def test_vat_is_recalculated_only_when_supplier_and_site_differ(supplier_vat, site_vat, expected):
    result = build([price("1000", vat=supplier_vat)], site_wants_vat=site_vat)
    assert result.value == Decimal(expected)
    if supplier_vat is not None and supplier_vat != site_vat:
        assert result.evidence["vat_adjusted"] in ("added", "stripped")


def test_markup_multiplies_before_rounding():
    assert build([price("1000")], PriceRule(markup=Decimal("1.155"))).value == Decimal("1155")


def test_price_on_request_zero_and_missing_build_no_item_and_never_write_zero():
    on_request = build([price(None, state="price_on_request")])
    assert on_request.value is None and t.PRICE_ON_REQUEST in on_request.flags
    for src in (price(0), price(None, state="missing"), price(-5), price(None, state="parse_error")):
        assert build([src]).value is None
    assert build([price(None, state="price_on_request"), price("500")]).value == Decimal("500")   # another supplier has a price


def test_noise_below_the_minimum_change_builds_no_item():
    assert build([price("1005")], current=Decimal("1000")).reason == "BELOW_NOISE"                # 0.5% < 1%
    assert build([price("1010")], current=Decimal("1000")).value == Decimal("1010")               # exactly 1%
    assert build([price("1005")], PriceRule(min_change_pct=Decimal("0")), current=Decimal("1000")).value == Decimal("1005")


def test_several_suppliers_by_priority_max_min_or_conflict():
    two = [price("100", supplier="a"), price("120", supplier="b")]
    assert build(two, priority=["b", "a"]).value == Decimal("120")
    assert build(two, PriceRule(selection="max")).value == Decimal("120")      # the owner's rule for KAMI: the higher price
    assert build(two, PriceRule(selection="min")).value == Decimal("100")
    conflict = build(two)
    assert conflict.value is None and t.SOURCE_CONFLICT in conflict.flags
    assert build([price("100", supplier="a"), price("100", supplier="b")]).value == Decimal("100")
    assert build(two, priority=["other"]).flags == frozenset({t.SOURCE_CONFLICT})   # a list without these suppliers is no list


def test_chosen_supplier_is_in_the_evidence():
    assert build([price("100", supplier="a"), price("120", supplier="b")], PriceRule(selection="max")).evidence["chosen_supplier"] == "b"


def test_to_site_rub_does_not_convert_rub_through_a_course():
    value, reason, _ = to_site_rub(price("100"), PriceRule(), site_wants_vat=False, fx={}, today=TODAY)
    assert (value, reason) == (Decimal("100"), "")


# ------------------------------------------------------------------ standing rules (ТЗ 11.1)

RULE = rules.StandingRule(1, t.PRICE, {"supplier": "kami", "max_change_pct": 5, "matched": True}, 100, NOW + timedelta(days=30))
FACTS = {"supplier": "kami", "change_pct": 3.2, "matched": True}


def applies(rule=RULE, *, kind=t.PRICE, flags=frozenset(), now=NOW, done=0, facts=FACTS):
    return rules.standing_rule_applies(rule, field_kind=kind, flags=flags, now=now, applied_today=done, facts=facts)


def test_a_standing_rule_approves_a_matching_item():
    assert applies() is True


@pytest.mark.parametrize("flag", sorted(t.SINGLE_APPROVAL_FLAGS | t.BLOCKING_FLAGS))
def test_no_standing_rule_covers_a_flag_that_needs_a_person(flag):
    assert applies(flags={flag}) is False


def test_a_standing_rule_stops_at_the_limit_the_expiry_and_a_disabled_state():
    assert applies(done=99) is True and applies(done=100) is False
    assert applies(now=RULE.expires_at) is False and applies(now=RULE.expires_at - timedelta(seconds=1)) is True
    assert applies(rules.StandingRule(2, t.PRICE, {}, 10, NOW + timedelta(days=1), enabled=False)) is False


def test_a_standing_rule_is_for_its_field_kind_and_its_condition_only():
    assert applies(kind=t.QUANTITY) is False
    assert applies(facts={**FACTS, "change_pct": 5.0}) is True and applies(facts={**FACTS, "change_pct": -5.01}) is False
    assert applies(facts={**FACTS, "supplier": "other"}) is False and applies(facts={**FACTS, "matched": False}) is False
    assert applies(facts={"supplier": "kami", "matched": True}) is False                    # no change figure: not approved
    assert applies(rules.StandingRule(3, t.PRICE, {}, 5, NOW + timedelta(days=1))) is True  # empty condition = every item


def test_quantity_approx_does_not_block_a_standing_rule():
    assert applies(rules.StandingRule(4, t.QUANTITY, {}, 5, NOW + timedelta(days=1)), kind=t.QUANTITY, flags={t.QUANTITY_APPROX}) is True


# ------------------------------------------------------------------ interface (ТЗ 5.4)

class _Complete:
    code = "fake"

    def capabilities(self): return {"product": {t.PRICE}}
    def read(self, refs): return {}
    def foreign_writers(self): return []
    def validate(self, item): return []
    def snapshot_before(self, items): return None
    def apply(self, items): return []
    def verify(self, items): return []
    def revert(self, log): return None


def test_site_target_interface_lists_every_method_of_the_tz():
    assert SITE_TARGET_METHODS == ("capabilities", "read", "foreign_writers", "validate", "snapshot_before", "apply", "verify", "revert")
    assert isinstance(_Complete(), SiteTarget)
    incomplete = type("Incomplete", (), {"code": "x", "read": lambda self, refs: {}})()
    assert not isinstance(incomplete, SiteTarget)


def test_publisher_never_imports_engine_code_except_through_the_hook_and_scripts_never():
    for package in ("publisher", "supply_channels"):
        for path in (ROOT / package).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert not re.search(r"^\s*(from|import)\s+scripts\b", text, re.M), path
