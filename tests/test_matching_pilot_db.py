"""Pilot of automatic matching on a real scratch PostgreSQL (CI postgres job only)."""
import pytest

from tests.test_kami_lifecycle_db import fixture  # noqa: F401 - pytest fixture with the scratch guard
from tests.test_site_catalog_db import Shared
from universal_supplier import automatic_matching
from universal_supplier.control_plane.admin_store import PostgresAdminStore
from universal_supplier.matching_pilot import PilotRefused, PilotStore


class World:
    def __init__(self, f):
        self.f, self.c = f, f["c"]
        self.store = PilotStore(lambda: Shared(self.c))
        self.supplier = self.one("SELECT supplier_id FROM source_products WHERE id=%s", f["source"])
        # A free product that matches the fixture card exactly.
        self.catalog = self.one("SELECT catalog_product_id FROM source_products WHERE id=%s", f["source"])
        self.c.execute("UPDATE source_products SET catalog_product_id=NULL WHERE id=%s", (f["source"],))

    def one(self, sql, *args): return self.c.execute(sql, args).fetchone()[0]

    def run(self): return automatic_matching.run_post_ingest(self.f["config"], "partner_st", [self.f["external"]])

    def link(self): return self.one("SELECT catalog_product_id FROM source_products WHERE id=%s", self.f["source"])

    def history(self): return self.one("SELECT count(*) FROM product_matches WHERE source_product_id=%s", self.f["source"])

    def view(self): return self.store.view(self.supplier)

    def save(self, active, *products):
        self.store.save(self.supplier, active=active, products=list(products), revision=self.view()["id"], user_id=None)


@pytest.fixture
def world(fixture, monkeypatch):  # noqa: F811
    monkeypatch.delenv("STERBRUST_UNIFIED_RC", raising=False)
    monkeypatch.setattr(fixture["repo"], "close", lambda: None)
    monkeypatch.setattr("universal_supplier.postgres.PostgresRepository", lambda config: fixture["repo"])
    monkeypatch.setattr(PostgresAdminStore, "_connect", lambda self: Shared(fixture["c"]))
    w = World(fixture)
    real = automatic_matching.plan_card

    def exact(card, registry, existing=None, **kw):
        plan = real(card, registry, existing, **kw)
        if existing:
            return plan
        return {**plan, "bucket": "AUTO", "reason": "BRAND_MODEL", "write_action": "ACCEPT_EXACT", "decision": {
            "source_external_id": card.external_id, "sterbrust_product_id": fixture["sid"], "status": "HIGH_CONFIDENCE_MATCH",
            "match_method": "BRAND_MODEL", "auto_accepted": "TRUE", "confidence_score": 0.99, "evidence": "{\"brand_equal\": true}", "conflicts": "{}", "warnings": "{}"}}
    monkeypatch.setattr(automatic_matching, "plan_card", exact)
    try:
        yield w
    finally:
        monkeypatch.undo()


def test_unlisted_product_is_shown_and_not_written(world):
    world.save(True)
    history = world.history()
    result = world.run()
    assert result["pilot"] == {"listed": 0, "held": 1} and result["persistence"] == {}
    assert world.link() is None and world.history() == history
    held = world.view()["held"]
    assert [(h["external_id"], h["found_id"], h["match_method"]) for h in held] == [(world.f["external"], world.f["sid"], "BRAND_MODEL")]
    world.run()
    assert len(world.view()["held"]) == 1


def test_listed_product_is_linked_by_the_next_matching(world):
    world.save(True)
    world.run()
    world.save(True, world.f["external"])
    assert world.run()["pilot"] == {"listed": 1, "held": 0}
    assert world.link() == world.catalog
    view = world.view()
    assert view["held"] == [] and [p["linked_id"] for p in view["listed"]] == [world.f["sid"]]


def test_end_of_the_pilot_lets_everything_through(world):
    world.save(True)
    world.run()
    world.save(False)
    assert world.run()["pilot"] is None
    assert world.link() == world.catalog
    assert world.one("SELECT count(*) FROM matching_pilot_held WHERE source_product_id=%s", world.f["source"]) == 0


def test_supplier_without_a_pilot_works_as_before(world):
    assert world.run()["pilot"] is None and world.link() == world.catalog


def test_dry_run_stores_nothing(world, monkeypatch):
    world.save(True)
    monkeypatch.setenv("STERBRUST_UNIFIED_RC", "YES")
    monkeypatch.setenv("STERBRUST_RC_MATCHING_APPLY_APPROVED", "NO")
    assert world.run()["pilot"]["held"] == 1
    assert world.view()["held"] == []


def test_list_is_checked_versioned_and_audited(world):
    url = f"https://example.invalid/{world.f['external']}/"
    world.c.execute("UPDATE source_products SET source_url=%s WHERE id=%s", (url, world.f["source"]))
    world.save(True, "  " + url + " ", world.f["external"], "")
    assert world.view()["external_ids"] == [world.f["external"]]
    with pytest.raises(PilotRefused, match="no-such-product"):
        world.save(True, "no-such-product")
    with pytest.raises(PilotRefused, match="Обновите страницу"):
        world.store.save(world.supplier, active=False, products=[], revision=0, user_id=None)
    assert world.view()["active"] is True
    assert world.one("SELECT count(*) FROM audit_events WHERE action='MATCHING_PILOT_CHANGED'") == 1
