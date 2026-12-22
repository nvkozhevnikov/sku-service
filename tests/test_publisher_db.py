"""Migration 028 (schema publisher) on a real scratch PostgreSQL, and the runtime grants of both migrations."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from publisher.domain import policies as pol
from test_kami_lifecycle_db import DB, scratch_config

ROOT = Path(__file__).resolve().parents[1]
GRANTS = json.loads((ROOT / "config" / "runtime_grants_publisher.json").read_text(encoding="utf-8"))


def normalized_statements(sql: str) -> dict[str, list[str]]:
    """GRANT and REVOKE statements of the ``$grants$`` blocks, grouped by role, in file order."""
    result: dict[str, list[str]] = {}
    for block in re.findall(r"\$grants\$(.*?)\$grants\$", sql, re.S):
        for statement in block.split(";"):
            text = re.sub(r"\s+", " ", statement).strip()
            start = min((text.find(word) for word in ("GRANT ", "REVOKE ") if word in text), default=-1)
            match = re.search(r"\b(?:TO|FROM) (\w+)$", text)
            if start >= 0 and match:
                result.setdefault(match.group(1), []).append(text[start:])
    return result


def test_runtime_grants_reference_equals_the_migrations():
    found: dict[str, list[str]] = {}
    for name in GRANTS["migrations"]:
        for role, statements in normalized_statements((ROOT / "migrations" / name).read_text(encoding="utf-8")).items():
            found.setdefault(role, []).extend(statements)
    assert set(found) == set(GRANTS["roles"]) == {"publisher_app", "publisher_worker", "channels_worker"}
    for role, spec in GRANTS["roles"].items():
        assert found[role] == spec["statements"], role


def test_the_audit_journal_is_not_granted_for_update_or_delete_to_anyone():
    inserted = []
    for role, spec in GRANTS["roles"].items():
        for statement in spec["statements"]:
            head = re.match(r"GRANT (.*?) ON (.*?) TO ", statement)
            if not head or "apply_log" not in statement.replace("apply_log_v", ""):
                continue
            privileges = {p.strip().split(" ")[0] for p in head.group(1).split(",")}
            objects = {o.strip() for o in head.group(2).split(",")}
            if "publisher.apply_log" in objects:
                assert not privileges & {"UPDATE", "DELETE", "TRUNCATE", "ALL"}, (role, statement)
                inserted.append((role, sorted(privileges)))
    assert inserted == [("publisher_worker", ["INSERT"])]
    assert "REVOKE SELECT ON publisher.apply_log FROM publisher_app" in GRANTS["roles"]["publisher_app"]["statements"]


def test_no_secret_value_in_the_grants_or_the_seed():
    for name in ("028_publisher.sql", "029_supply_channels.sql"):
        sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
        assert not re.search(r"(?i)password\s+'|token\s*=\s*'|BEGIN (RSA )?PRIVATE KEY|/rest/\d+/", sql), name
    assert "sterbrust_publisher_webhook" in (ROOT / "migrations" / "028_publisher.sql").read_text(encoding="utf-8")   # a name, not a value


@pytest.fixture
def conn():
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    with psycopg.connect(**scratch_config().kwargs(), autocommit=True, row_factory=dict_row) as c:
        yield c


def refused(conn, sql, *params, error=psycopg.errors.Error):
    with pytest.raises(error):
        with conn.transaction():
            conn.execute(sql, params)


def make_plan(conn, readiness="green"):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    plan = conn.execute("INSERT INTO publisher.plans(target_id, kind, source) VALUES (%s,'price_stock','agent') RETURNING id", (target,)).fetchone()["id"]
    item = conn.execute("""INSERT INTO publisher.plan_items(plan_id, target_ref_kind, target_ref_id, field_key, readiness, idempotency_key)
                           VALUES (%s,'product','1','price',%s,%s) RETURNING id""", (plan, readiness, f"k-{plan}-{readiness}")).fetchone()["id"]
    return target, plan, item


def test_target_and_field_owners_are_seeded_and_the_target_is_off(conn):
    target = conn.execute("SELECT * FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()
    assert target["kind"] == "site" and target["enabled"] is False and target["secret_file"] == "sterbrust_publisher_webhook"
    rows = conn.execute("SELECT * FROM publisher.field_policies WHERE target_id=%s", (target["id"],)).fetchall()
    in_db = {r["field_kind"]: (r["policy"], r["first_publish_mode"], r["min_match_level"], r["needs_review"]) for r in rows}
    assert in_db == {k: (v.owner, v.first_publish_mode, v.min_match_level, v.needs_review) for k, v in pol.INITIAL_FIELD_POLICIES.items()}


def test_the_site_owned_fields_cannot_be_made_writable(conn):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    refused(conn, "UPDATE publisher.field_policies SET first_publish_mode='overwrite' WHERE target_id=%s AND field_kind='code'", target)
    refused(conn, "UPDATE publisher.field_policies SET policy='sku' WHERE target_id=%s AND field_kind='seo'", target)


def test_apply_log_is_append_only_even_for_the_owner(conn):
    _, plan, item = make_plan(conn)
    run = conn.execute("INSERT INTO publisher.apply_runs(plan_id, mode) VALUES (%s,'dry_run') RETURNING id", (plan,)).fetchone()["id"]
    entry = conn.execute("INSERT INTO publisher.apply_log(run_id, item_id, before, after) VALUES (%s,%s,'1','2') RETURNING id", (run, item)).fetchone()["id"]
    refused(conn, "UPDATE publisher.apply_log SET verified=true WHERE id=%s", entry)
    refused(conn, "DELETE FROM publisher.apply_log WHERE id=%s", entry)
    refused(conn, "TRUNCATE publisher.apply_log")
    assert conn.execute("SELECT count(*) AS n FROM publisher.apply_log_v WHERE id=%s", (entry,)).fetchone()["n"] == 1


def test_a_red_item_is_never_approved_and_only_approved_items_carry_a_rule(conn):
    target, plan, item = make_plan(conn, "red")
    refused(conn, "UPDATE publisher.plan_items SET decision='approved' WHERE id=%s", item)
    user = conn.execute("SELECT id FROM app_users LIMIT 1").fetchone()
    if user is None:
        user = conn.execute("INSERT INTO app_users(username, display_name, password_hash, role) VALUES ('pubtest','T','scrypt$x','ADMIN') RETURNING id").fetchone()
    rule = conn.execute("INSERT INTO publisher.standing_rules(target_id, field_kind, condition, approved_by) VALUES (%s,'price','{}',%s) RETURNING id",
                        (target, user["id"])).fetchone()["id"]
    _, _, green = make_plan(conn, "green")
    refused(conn, "UPDATE publisher.plan_items SET standing_rule_id=%s WHERE id=%s", rule, green)          # still pending
    conn.execute("UPDATE publisher.plan_items SET decision='approved', standing_rule_id=%s WHERE id=%s", (rule, green))


def test_standing_rules_cover_prices_and_stock_only_and_expire(conn):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    user = conn.execute("SELECT id FROM app_users LIMIT 1").fetchone()
    if user is None:
        user = conn.execute("INSERT INTO app_users(username, display_name, password_hash, role) VALUES ('pubtest2','T','scrypt$x','ADMIN') RETURNING id").fetchone()
    refused(conn, "INSERT INTO publisher.standing_rules(target_id, field_kind, condition, approved_by) VALUES (%s,'description','{}',%s)", target, user["id"])
    row = conn.execute("""INSERT INTO publisher.standing_rules(target_id, field_kind, condition, approved_by)
                          VALUES (%s,'price','{}',%s) RETURNING enabled, expires_at - approved_at AS span""", (target, user["id"])).fetchone()
    assert row["enabled"] is False and row["span"].days == 90        # off until a person enables it; 90 days by default


def test_an_mcp_client_cannot_hold_approve_or_apply_rights(conn):
    user = conn.execute("SELECT id FROM app_users LIMIT 1").fetchone() or conn.execute(
        "INSERT INTO app_users(username, display_name, password_hash, role) VALUES ('pubtest3','T','scrypt$x','ADMIN') RETURNING id").fetchone()
    for scopes in (["approve"], ["read", "apply"], ["channels.upload"], []):
        refused(conn, "INSERT INTO publisher.mcp_clients(name, token_hash, scopes, user_id) VALUES ('agent_x', %s, %s, %s)", "a" * 64, scopes, user["id"])
    conn.execute("INSERT INTO publisher.mcp_clients(name, token_hash, scopes, user_id) VALUES ('agent_ok', %s, %s, %s) ON CONFLICT DO NOTHING",
                 ("b" * 64, ["read", "draft", "review_note"], user["id"]))


def test_plan_statuses_follow_the_diagram(conn):
    target, plan, _ = make_plan(conn)
    for status in ("in_review", "approved", "applying", "applied", "partially_failed", "verified", "reverted", "rejected"):
        conn.execute("UPDATE publisher.plans SET status=%s WHERE id=%s", (status, plan))
    refused(conn, "UPDATE publisher.plans SET status='published' WHERE id=%s", plan)
    refused(conn, "INSERT INTO publisher.plans(target_id, kind, source) VALUES (%s,'price_stock','mcp')", target)


def test_trade_offer_and_product_refs_are_both_allowed_and_nothing_else(conn):
    target = conn.execute("SELECT id FROM publisher.targets WHERE code='sterbrust_bitrix'").fetchone()["id"]
    for kind in ("product", "offer"):
        conn.execute("INSERT INTO publisher.published_state(target_id, target_ref_kind, target_ref_id, field_key, value_hash) VALUES (%s,%s,'t-1','price',%s) ON CONFLICT DO NOTHING",
                     (target, kind, "c" * 64))
    refused(conn, "INSERT INTO publisher.published_state(target_id, target_ref_kind, target_ref_id, field_key, value_hash) VALUES (%s,'section','t-1','price',%s)", target, "c" * 64)


# ------------------------------------------------------------------ real privileges, rolled back

ROLES = ("publisher_app", "publisher_worker", "channels_worker")


@pytest.fixture
def roles(conn):
    """Create the three roles in a transaction, run the grant blocks of both migrations, roll everything back."""
    conn.autocommit = False
    try:
        for role in ROLES:
            conn.execute(f"CREATE ROLE {role} NOLOGIN")
    except psycopg.errors.InsufficientPrivilege:
        conn.rollback()
        pytest.skip("the scratch role cannot create roles")
    for name in GRANTS["migrations"]:
        sql = (ROOT / "migrations" / name).read_text(encoding="utf-8")
        for block in re.findall(r"DO \$grants\$.*?\$grants\$;", sql, re.S):
            conn.execute(block)
    yield conn
    conn.rollback()
    conn.autocommit = True


def has(conn, role, privilege, obj, kind="table"):
    function = {"table": "has_table_privilege", "schema": "has_schema_privilege"}[kind]
    return conn.execute(f"SELECT {function}(%s, %s, %s) AS ok", (role, obj, privilege)).fetchone()["ok"]


def test_apply_log_privileges(roles):
    assert has(roles, "publisher_worker", "INSERT", "publisher.apply_log") and has(roles, "publisher_worker", "SELECT", "publisher.apply_log")
    for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
        for role in ROLES:
            assert not has(roles, role, privilege, "publisher.apply_log"), (role, privilege)
    assert not has(roles, "publisher_app", "SELECT", "publisher.apply_log") and not has(roles, "publisher_app", "INSERT", "publisher.apply_log")
    assert has(roles, "publisher_app", "SELECT", "publisher.apply_log_v")                    # the panel reads the journal through the view


def test_panel_role_writes_plans_but_not_the_executor_state(roles):
    assert has(roles, "publisher_app", "INSERT", "publisher.plans") and has(roles, "publisher_app", "UPDATE", "publisher.standing_rules")
    for table in ("published_state", "apply_runs", "media_assets"):
        assert not has(roles, "publisher_app", "INSERT", f"publisher.{table}"), table
        assert has(roles, "publisher_worker", "INSERT", f"publisher.{table}"), table
    # E2.1: a price plan is a dry run against the live site, and only the executor may talk to the site: it saves the plan itself.
    assert has(roles, "publisher_worker", "INSERT", "publisher.plans") and has(roles, "publisher_worker", "UPDATE", "publisher.plans")
    for table in ("price_rules", "targets", "source_priority", "product_locks", "plan_decisions"):
        assert not has(roles, "publisher_worker", "INSERT", f"publisher.{table}") and not has(roles, "publisher_worker", "UPDATE", f"publisher.{table}"), table
    assert not has(roles, "publisher_app", "INSERT", "publisher.price_plan_rows") and not has(roles, "publisher_app", "INSERT", "publisher.worker_state")
    assert not has(roles, "publisher_worker", "INSERT", "publisher.standing_rules")


def test_channels_worker_has_no_door_into_the_publisher_and_cannot_rewrite_history(roles):
    assert not has(roles, "channels_worker", "USAGE", "publisher", "schema")
    assert has(roles, "channels_worker", "INSERT", "public.offer_commercial_observations")
    assert not has(roles, "channels_worker", "UPDATE", "public.offer_commercial_observations")
    assert not has(roles, "channels_worker", "DELETE", "public.offers") and has(roles, "channels_worker", "UPDATE", "public.offers")
    assert not has(roles, "channels_worker", "INSERT", "public.suppliers")
    assert not has(roles, "channels_worker", "INSERT", "supply_channels.supplier_channels")       # passports are an operator's act


def test_only_the_approval_stamp_of_a_profile_is_writable_by_the_panel_role(roles):
    column = lambda c: roles.execute("SELECT has_column_privilege('publisher_app', 'supply_channels.file_profiles', %s, 'UPDATE') AS ok", (c,)).fetchone()["ok"]
    assert column("approved_by") and column("approved_at") and not column("mapping") and not column("structure_fingerprint")
    assert has(roles, "publisher_app", "INSERT", "supply_channels.file_profiles") and not has(roles, "publisher_app", "DELETE", "supply_channels.file_profiles")


def test_the_mcp_role_reads_sku_tables_and_writes_none_of_them(roles):
    """E1: the MCP server runs as publisher_app.  It must read every table a tool reads, and change none of them."""
    tables = ("catalog_products", "brands", "catalog_product_identifiers", "sterbrust_products", "source_products", "offers",
              "product_media", "product_properties", "product_matches", "review_cases", "suppliers")
    for table in tables:
        assert has(roles, "publisher_app", "SELECT", f"public.{table}"), table
        for privilege in ("INSERT", "DELETE", "TRUNCATE") + (() if table == "suppliers" else ("UPDATE",)):
            assert not has(roles, "publisher_app", privilege, f"public.{table}"), (table, privilege)
    assert has(roles, "publisher_app", "SELECT", "supply_channels.supplier_channels") and has(roles, "publisher_app", "UPDATE", "publisher.mcp_clients")
    assert not has(roles, "publisher_app", "SELECT", "public.app_users")        # the token issue runs in the panel, not in the MCP server
