"""The registry write of «Обновить каталог сайта» on a real scratch PostgreSQL (CI postgres job only)."""
import psycopg
import pytest

from tests.test_kami_lifecycle_db import fixture  # noqa: F401 - pytest fixture with the scratch guard
from tests.test_site_catalog import builder, make, product
from universal_supplier import automatic_matching
from universal_supplier.control_plane.admin_store import PostgresAdminStore
from universal_supplier.site_catalog.store import RefreshBusy, RefreshRefused, SiteCatalogStore


class Shared:
    """The fixture transaction (rolled back after the test) seen as the store's own connection."""
    def __init__(self, connection): self.connection = connection
    def __enter__(self): return self
    def __exit__(self, *error): return False
    def transaction(self): return self.connection.transaction()
    def cursor(self, **options): return self.connection.cursor(row_factory=psycopg.rows.dict_row, **options)
    def execute(self, *args): return self.cursor().execute(*args)


class World:
    def __init__(self, f, tmp_path):
        self.c, self.f = f["c"], f
        # The scratch database keeps rows of other suites: here the registry starts with the linked fixture card only.
        self.c.execute("UPDATE sterbrust_products SET active=false WHERE sterbrust_product_id<>%s", (f["sid"],))
        self.store = SiteCatalogStore(f["config"])
        self.store._connect = lambda: Shared(self.c)
        self.tmp_path = tmp_path
        self.linked = int(f["sid"])

    def refresh(self, products, apply=True):
        service, _, self.checked = make(self.tmp_path, products, self.store)
        run_id = service.start_read(None)
        if apply:
            service.start_apply(run_id)
        self.service = service
        return self.store.run(run_id)

    def card(self, number):
        return self.q("SELECT * FROM sterbrust_products WHERE sterbrust_product_id=%s", str(number))[0]

    def articles(self, number):
        return {(r["supplier_code"], r["normalized_value"]): r for r in
                self.q("SELECT * FROM sterbrust_product_supplier_identifiers WHERE sterbrust_product_id=%s", str(number))}

    def q(self, sql, *args): return Shared(self.c).execute(sql, args).fetchall()


BASE = 80_000_000


@pytest.fixture
def world(fixture, tmp_path):  # noqa: F811
    return World(fixture, tmp_path)


def cards(world, *extra, linked=True):
    rows = [product(BASE + n) for n in range(1, 4)] + list(extra)
    return rows + ([product(world.linked)] if linked else [])


def test_a_new_card_becomes_a_catalogue_product(world):
    orphans = world.q("SELECT count(*) n FROM sterbrust_products WHERE catalog_product_id IS NULL")[0]["n"]     # of other suites
    run = world.refresh(cards(world, product(BASE + 9, property1546={"value": "PS-77"}, property2367={"value": "МК 1"})))
    assert (run["status"], run["metadata"]["stage"], run["metadata"]["applied"]["created"]) == ("succeeded", "APPLIED", 4 + orphans)
    card = world.card(BASE + 9)
    product_row = world.q("SELECT * FROM catalog_products WHERE id=%s", card["catalog_product_id"])[0]
    assert product_row["normalized_data"] == {"bootstrap_source": "sterbrust", "sterbrust_product_id": str(BASE + 9)}
    assert world.q("SELECT 1 FROM catalog_product_identifiers WHERE catalog_product_id=%s AND identifier_type='sterbrust_id'", product_row["id"])
    found = world.articles(BASE + 9)
    assert {k[0] for k in found} == {"partner_st", "kami"} and {r["catalog_product_id"] for r in found.values()} == {product_row["id"]}
    assert (card["normalized_brand"], card["article_raw"], card["model_raw"]) == ("alpha", f"ART-{BASE + 9}", f"A-{BASE + 9}")


def test_the_same_snapshot_twice_writes_nothing(world):
    world.refresh(cards(world))
    before = world.card(BASE + 1)
    run = world.refresh(cards(world))
    assert run["metadata"]["report"]["counts"]["unchanged"] == 4 and run["metadata"]["applied"]["written"] == 0
    after = world.card(BASE + 1)
    assert {**after, "last_seen_at": 0, "last_synced_at": 0} == {**before, "last_seen_at": 0, "last_synced_at": 0}


def test_a_lost_article_is_switched_off_and_comes_back(world):
    card = lambda *codes: product(BASE + 9, property1546=[{"value": c} for c in codes])  # noqa: E731
    active = lambda: {k[1] for k, r in world.articles(BASE + 9).items() if r["active"]}  # noqa: E731
    world.refresh(cards(world, card("PS1", "PS2")))
    world.refresh(cards(world, card("PS2")))
    assert active() == {"ps2"} and len(world.articles(BASE + 9)) == 2
    world.refresh(cards(world, card("PS1")))
    assert active() == {"ps1"}


def test_a_gone_card_keeps_its_link_and_returns(world):
    world.refresh(cards(world))
    link = "SELECT catalog_product_id FROM source_products WHERE id=%s"
    world.c.execute("UPDATE source_products SET catalog_product_id=%s WHERE id=%s", (world.f["catalog"], world.f["source"]))
    many = [product(BASE + n) for n in range(100, 130)]
    world.refresh(cards(world, *many))
    run = world.refresh(cards(world, *many, linked=False))
    assert run["metadata"]["report"]["counts"]["linked_lost"] == 1 and "связей" in run["metadata"]["warnings"][0]
    assert run["metadata"]["applied"]["gone"] == 1 and world.card(world.linked)["active"] is False
    assert world.q(link, world.f["source"])[0]["catalog_product_id"] == world.f["catalog"]
    assert world.checked == [{"partner_st": [world.f["external"]]}]
    run = world.refresh(cards(world, *many))
    assert run["metadata"]["report"]["counts"]["restored"] == 1 and world.card(world.linked)["active"] is True


def test_the_link_to_a_gone_card_goes_to_review(world, monkeypatch):
    world.c.execute("UPDATE source_products SET catalog_product_id=%s WHERE id=%s", (world.f["catalog"], world.f["source"]))
    world.c.execute("UPDATE sterbrust_products SET active=false WHERE sterbrust_product_id=%s", (world.f["sid"],))
    monkeypatch.delenv("STERBRUST_UNIFIED_RC", raising=False)
    with monkeypatch.context() as patched:                          # the fixture closes its own connection
        patched.setattr(world.f["repo"], "close", lambda: None)
        patched.setattr("universal_supplier.postgres.PostgresRepository", lambda config: world.f["repo"])
        patched.setattr(PostgresAdminStore, "_connect", lambda self: Shared(world.c))
        service, _, _ = make(world.tmp_path, store=world.store)
        done = service._check_links({"partner_st": [world.f["external"]]})
    assert done["partner_st"]["recorded"] == {"CONFLICT": 1}
    case = world.q("SELECT lifecycle_status,explanation FROM review_cases WHERE source_product_id=%s", world.f["source"])
    assert [r["lifecycle_status"] for r in case] == ["OPEN"] and "выключена или удалена" in case[0]["explanation"]["summary"]
    assert world.q("SELECT catalog_product_id id FROM source_products WHERE id=%s", world.f["source"])[0]["id"] == world.f["catalog"]


def test_an_error_in_the_middle_leaves_the_old_catalogue(world, monkeypatch):
    world.refresh(cards(world))
    before = world.q("SELECT * FROM sterbrust_products ORDER BY id")
    monkeypatch.setattr(SiteCatalogStore, "_bootstrap", staticmethod(lambda c: 1 / 0))
    run = world.refresh([product(BASE + n, name="Другое имя") for n in range(1, 4)] + [product(world.linked), product(BASE + 50)])
    assert (run["status"], run["metadata"]["stage"]) == ("failed", "FAILED") and "прежний каталог сохранён" in run["metadata"]["error"]
    assert world.q("SELECT * FROM sterbrust_products ORDER BY id") == before


def test_a_card_without_an_address_keeps_the_old_one(world):
    world.refresh(cards(world))
    old = world.card(BASE + 1)["product_url"]
    world.refresh([product(BASE + 1, code=None), *cards(world)[1:]])
    assert world.card(BASE + 1)["product_url"] == old and world.card(BASE + 1)["raw_data"].get("code") is None


def test_only_one_refresh_and_only_a_fresh_snapshot(world):
    waiting = world.refresh(cards(world), apply=False)
    running = world.store.start("manual", None)
    with pytest.raises(RefreshBusy):
        world.store.start("manual", None)
    with pytest.raises(RefreshBusy):
        world.store.begin_apply(waiting["id"], 24)
    world.c.execute("UPDATE sterbrust_snapshot_runs SET metadata=metadata||jsonb_build_object('heartbeat_at',now()-interval '11 minutes') WHERE id=%s", (running,))
    later = world.refresh(cards(world))                              # the dead run no longer blocks
    assert world.store.run(running)["status"] == "failed" and later["status"] == "succeeded"
    with pytest.raises(RefreshRefused, match="устарел"):
        world.store.begin_apply(waiting["id"], 24)
    old = world.refresh(cards(world), apply=False)
    world.c.execute("UPDATE sterbrust_snapshot_runs SET started_at=now()-interval '25 hours' WHERE id=%s", (old["id"],))
    with pytest.raises(RefreshRefused, match="устарел"):
        world.store.begin_apply(old["id"], 24)
    assert world.store.cancel(old["id"]) and not world.store.cancel(old["id"])
    assert world.store.beat(old["id"]) is False and world.store.summary()["active"] == 4


def test_current_reads_back_what_was_written(world):
    row = builder().row(product(BASE + 1))
    world.refresh(cards(world))
    stored, _ = world.store.current()
    assert stored[str(BASE + 1)]["snapshot_hash"] == row["snapshot_hash"] and stored[str(BASE + 1)]["category_path"] == "Станки / Токарные"
