"""Fresh checks of saved links against a real scratch PostgreSQL (CI postgres job only)."""
import pytest

from tests.publisher_prices_support import scratch, w  # noqa: F401 - pytest fixtures
from tests.test_kami_lifecycle_db import fixture  # noqa: F401 - pytest fixture with the scratch guard
from tests.test_list_paging_db import SharedConnection
from universal_supplier import automatic_matching
from universal_supplier.control_plane.admin_store import PostgresAdminStore
from universal_supplier.control_plane.security import hash_password


class Shared(SharedConnection):
    def transaction(self): return self.connection.transaction()


class World:
    """A saved link in the fixture transaction; the pass and the panel both read that transaction."""

    def __init__(self, f):
        self.f, self.c, self.admin = f, f["c"], PostgresAdminStore(f["config"])
        self.user = self.c.execute("""INSERT INTO app_users(username,display_name,password_hash,role) VALUES('links_'||%s,'Links',%s,'ADMIN')
                                      RETURNING id""", (f["external"], hash_password("scratch-only-password"))).fetchone()[0]
        self.c.execute("UPDATE source_products SET brand_raw='Alpha' WHERE id=%s", (f["source"],))

    def target_brand(self, brand):
        self.c.execute("UPDATE sterbrust_products SET brand_raw=%s,normalized_brand=lower(%s) WHERE sterbrust_product_id=%s", (brand, brand, self.f["sid"]))

    def run(self):
        return automatic_matching.run_post_ingest(self.f["config"], "partner_st", [self.f["external"]])

    def checks(self):
        return [r[0] for r in self.c.execute("SELECT outcome FROM existing_link_checks WHERE source_product_id=%s ORDER BY id", (self.f["source"],)).fetchall()]

    def case(self):
        row = self.c.execute("""SELECT id,lifecycle_status,automatic_decision,proposed_sterbrust_id,resolved_decision_class FROM review_cases
                                WHERE source_product_id=%s""", (self.f["source"],)).fetchone()
        return row and dict(zip(("id", "status", "decision", "proposed", "resolved"), row))

    def decide(self, decision, target=None):
        done = self.admin.decide(self.case()["id"], self.user, decision, sterbrust_product_id=target, comment="проверено")
        # One transaction holds the whole test, so now() stands still; a real decision has its own later time.
        self.c.execute("UPDATE review_decisions SET created_at=clock_timestamp() WHERE id=%s", (done,))

    def untouched(self):
        return self.c.execute("""SELECT sp.catalog_product_id,(SELECT json_agg(pm ORDER BY pm.id)::text FROM product_matches pm WHERE pm.source_product_id=sp.id)
                                 FROM source_products sp WHERE sp.id=%s""", (self.f["source"],)).fetchone()


@pytest.fixture
def links(fixture, monkeypatch):  # noqa: F811
    monkeypatch.delenv("STERBRUST_UNIFIED_RC", raising=False)
    monkeypatch.setattr(fixture["repo"], "close", lambda: None)
    monkeypatch.setattr("universal_supplier.postgres.PostgresRepository", lambda config: fixture["repo"])
    monkeypatch.setattr(PostgresAdminStore, "_connect", lambda self: Shared(fixture["c"]))
    try:
        yield World(fixture)
    finally:
        monkeypatch.undo()                      # the fixture closes its own connection


def test_a_conflict_is_stored_queued_and_never_moves_the_link(links):
    links.target_brand("Beta")
    before = links.untouched()
    result = links.run()
    assert result["link_checks"] == {"CONFLICT": 1} and result["review_sync"]["inserted"] == 1
    assert links.checks() == ["CONFLICT"] and links.untouched() == before
    case = links.case()
    assert (case["status"], case["decision"], case["proposed"]) == ("OPEN", "CONFLICT", links.f["sid"])
    shown = links.admin.review_case(case["id"])
    assert "brand" in shown["conflicts"] and links.f["sid"] in shown["explanation"]["summary"]
    links.run()                                 # the same finding again adds nothing
    assert links.checks() == ["CONFLICT"] and links.case() == case


def test_a_dry_run_stores_nothing(links, monkeypatch):
    monkeypatch.setenv("STERBRUST_UNIFIED_RC", "YES")
    monkeypatch.setenv("STERBRUST_RC_MATCHING_APPLY_APPROVED", "NO")
    links.target_brand("Beta")
    assert links.run()["mode"] == "DRY_RUN_PENDING_INITIAL_APPROVAL"
    assert links.checks() == [] and links.case() is None


def test_a_clean_check_releases_the_link_and_closes_the_case(links):
    links.target_brand("Beta"); links.run()
    links.target_brand("Alpha"); links.run()
    assert links.checks() == ["CONFLICT", "CONFIRMED"]
    assert links.case()["status"] == "RESOLVED"


@pytest.mark.parametrize("decision,status", [("EXACT_EXISTING", "RESOLVED"), ("REVIEW_EXISTING", "OPEN")])
def test_after_a_release_the_case_follows_the_decision_that_stood_before(links, decision, status):
    links.c.execute("""INSERT INTO product_identity_decisions(source_product_id,decision,best_sterbrust_id,decision_reason,rule_version)
                       VALUES(%s,%s,%s,'TEST','test')""", (links.f["source"], decision, links.f["sid"]))
    links.target_brand("Beta"); links.run()
    assert (links.case()["status"], links.case()["decision"]) == ("OPEN", "CONFLICT")
    links.admin.generate_review_cases()         # the general sync of the queue must not close the case
    assert (links.case()["status"], links.case()["decision"]) == ("OPEN", "CONFLICT")
    links.target_brand("Alpha"); links.run()
    assert (links.case()["status"], links.case()["decision"]) == (status, decision)


def test_an_operator_answers_once_and_a_new_contradiction_asks_again(links):
    links.target_brand("Beta"); links.run()
    links.decide("MANUAL_CONFIRMED", links.f["sid"])
    links.run()
    assert links.checks() == ["CONFLICT"] and links.case()["resolved"] == "MANUAL_CONFIRMED"
    links.target_brand("Gamma"); links.run()
    assert links.checks() == ["CONFLICT", "CONFLICT"] and links.case()["status"] == "REOPENED_SOURCE_CHANGED"
    links.target_brand("Alpha"); links.run()    # the contradiction is gone: the manual decision stands again
    assert links.case()["resolved"] == "MANUAL_CONFIRMED"
    assert links.c.execute("SELECT count(*) FROM review_decisions WHERE source_product_id=%s", (links.f["source"],)).fetchone()[0] == 1


@pytest.mark.parametrize("decision", ["MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY"])
def test_a_decision_that_the_product_is_another_one_is_not_reopened(links, decision):
    links.target_brand("Beta"); links.run()
    links.decide(decision)
    links.target_brand("Gamma"); links.run()
    assert links.case()["resolved"] == decision


def test_a_postponed_conflict_stays_postponed(links):
    links.target_brand("Beta"); links.run()
    links.decide("POSTPONED"); links.run()
    assert links.case()["status"] == "POSTPONED"


def test_the_operator_may_move_only_a_contradicted_link(links):
    c = links.c
    other = c.execute("INSERT INTO catalog_products(name) VALUES('Other') RETURNING id").fetchone()[0]
    sid = str(90000000 + other)
    c.execute("""INSERT INTO sterbrust_products(sterbrust_product_id,catalog_product_id,name,normalized_name,product_url,active,snapshot_hash,first_seen_at,last_seen_at,last_synced_at)
                 VALUES(%s,%s,'Other','other','https://example.invalid/other/',true,'x',now(),now(),now())""", (sid, other))
    links.target_brand("Beta"); links.run()
    links.target_brand("Alpha"); links.run()
    with pytest.raises(ValueError, match="противоречивое"):
        links.decide("MANUAL_CONFIRMED", sid)
    links.target_brand("Gamma"); links.run()
    links.decide("MANUAL_CONFIRMED", sid)
    assert links.untouched()[0] == other
    links.run()                                 # the old finding belongs to the old product
    assert links.case()["status"] == "RESOLVED"


# ------------------------------------------------------------------ price publisher

def contradict(w, card, outcome="CONFLICT"):  # noqa: F811
    w.conn.execute("""INSERT INTO existing_link_checks(source_product_id,catalog_product_id,sterbrust_product_id,outcome,reason,
                        finding_fingerprint,source_fingerprint,target_fingerprint,policy_version)
                      SELECT id,catalog_product_id,%s,%s,'TEST',repeat('0',64),repeat('0',64),repeat('0',64),'test' FROM source_products WHERE id=%s""",
                   (card["site"], outcome, card["sp"]))


def test_a_contradicted_link_gets_no_price(w):  # noqa: F811
    s = w.supplier()
    held, weak, released = w.card(s, "1100"), w.card(s, "1100"), w.card(s, "1100")
    contradict(w, held)
    contradict(w, held, "REVIEW")               # a weaker later result does not release it
    contradict(w, weak, "REVIEW")
    contradict(w, released); contradict(w, released, "CONFIRMED")
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {"MATCH_AMBIGUOUS": 1, "READY": 2}
    assert w.write(plan)["run"]["items_applied"] == 2
    assert held["site"] not in [u[0] for u in w.site.updates]


def test_a_conflict_found_after_the_plan_stops_the_write(w):  # noqa: F811
    s = w.supplier()
    card = w.card(s, "1100")
    plan = w.check(w.rule(s))
    w.approve(plan)
    contradict(w, card)
    w.work()
    assert w.results(plan) == {card["site"]: "STALE_PLAN"} and w.site.updates == []


def test_only_a_later_confirmation_of_the_same_product_releases_the_price(w):  # noqa: F811
    s = w.supplier()
    before, after = w.card(s, "1100"), w.card(s, "1100")

    def confirm(card):
        case = w.conn.execute("""INSERT INTO review_cases(source_product_id,priority_rank,priority_reason,automatic_decision,lifecycle_status,resolved_decision_class,
                                   source_identity_fingerprint,source_identity_snapshot)
                                 VALUES(%s,3,'r','CONFLICT','RESOLVED','MANUAL_CONFIRMED',repeat('0',64),'{}') RETURNING id""", (card["sp"],)).fetchone()["id"]
        w.conn.execute("""INSERT INTO review_decisions(review_case_id,source_product_id,user_id,decision_class,sterbrust_product_id,source_identity_fingerprint,source_identity_snapshot)
                          VALUES(%s,%s,%s,'MANUAL_CONFIRMED',%s,repeat('0',64),'{}')""", (case, card["sp"], w.user, card["site"]))
    confirm(before); contradict(w, before)
    contradict(w, after); confirm(after)
    plan = w.check(w.rule(s))
    assert plan["summary"]["codes"] == {"MATCH_AMBIGUOUS": 1, "READY": 1}
    w.write(plan)
    assert [u[0] for u in w.site.updates] == [after["site"]]
