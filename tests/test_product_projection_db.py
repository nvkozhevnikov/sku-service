"""One price, availability and site ID on the screen, in the files, in the filters and in the quality counts (CI postgres job only)."""
import csv
import io
from dataclasses import replace

import psycopg
import pytest

from tests.test_kami_lifecycle_db import fixture  # noqa: F401 - pytest fixture with the scratch guard
from tests.test_list_paging_db import SharedConnection
from universal_supplier.control_plane.presentation import price_label
from universal_supplier.control_plane.store import PostgresControlPlaneStore, ProductFilters
from universal_supplier.stage6e import PostgresStage6EService, csv_bytes, product_workbook

SUPPLIER = "vekprom"                 # collected passively: its current offers have active=false
FIELDS = ("price", "currency", "availability_normalized", "price_note", "confirmed_sterbrust_id", "candidate_sterbrust_id", "link_conflict")


class Shared(SharedConnection):
    def cursor(self, name=None, **options):
        return self.connection.cursor(row_factory=psycopg.rows.dict_row, **({"name": name} if name else {}), **options)
    def transaction(self): return self.connection.transaction()


class World:
    def __init__(self, f, monkeypatch):
        self.f, self.c = f, f["c"]
        self.supplier = self.c.execute("""INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES(%s,'V','https://example.invalid/','test')
                                          ON CONFLICT(code) DO UPDATE SET name='V' RETURNING id""", (SUPPLIER,)).fetchone()[0]
        self.store, self.quality = PostgresControlPlaneStore(f["config"]), PostgresStage6EService(f["config"])
        for service in (self.store, self.quality):
            monkeypatch.setattr(service, "_connect", lambda: Shared(self.c))
        self.number = 0
        self.filters = ProductFilters(supplier=SUPPLIER, page_size=100)

    def card(self, *, offer=(None, None, "unknown"), seen=None, catalog=None, active=True):
        """``offer`` = price, currency, availability of the saved offer; ``seen`` = state, price, currency, availability of the last visit."""
        self.number += 1
        name = f"card{self.number}"
        sp = self.c.execute("""INSERT INTO source_products(supplier_id,external_id,external_id_is_stable,name,source_url,active,catalog_product_id,first_seen_at,last_seen_at,last_success_at)
                               VALUES(%s,%s,true,%s,'https://example.invalid/c/',%s,%s,now(),now(),now()) RETURNING id""", (self.supplier, name, name, active, catalog)).fetchone()[0]
        offer_id = self.c.execute("""INSERT INTO offers(supplier_id,source_product_id,active,price,currency,old_price,price_type,availability_normalized,first_seen_at,last_seen_at,last_success_at)
                                     VALUES(%s,%s,false,%s,%s,%s,'unknown',%s,now(),now(),now()) RETURNING id""", (self.supplier, sp, *offer[:2], 999 if offer[0] else None, offer[2])).fetchone()[0]
        if seen:
            capture = self.c.execute("""INSERT INTO supplier_http_captures(supplier_id,source_product_id,requested_url,final_url,observed_at,capture_fingerprint,response_sha256,evidence_sha256,evidence_ref)
                VALUES(%s,%s,'https://example.invalid/','https://example.invalid/',now(),lpad(%s,64,'0'),repeat('0',64),repeat('0',64),'t') RETURNING id""", (self.supplier, sp, str(sp))).fetchone()[0]
            self.c.execute("""INSERT INTO offer_commercial_observations(supplier_id,source_product_id,offer_id,capture_id,observed_at,extraction_fingerprint,price_state,price,currency,availability_normalized,extraction_evidence)
                VALUES(%s,%s,%s,%s,now(),repeat('0',64),%s,%s,%s,%s,'{}')""", (self.supplier, sp, offer_id, capture, *seen))
        return sp

    def candidate(self, sp, site_id, decision="REVIEW_EXISTING"):
        self.c.execute("""INSERT INTO product_identity_decisions(source_product_id,decision,best_sterbrust_id,decision_reason,rule_version)
                          VALUES(%s,%s,%s,'T','t')""", (sp, decision, site_id))

    def link(self, sp):
        self.c.execute("""INSERT INTO product_matches(source_product_id,catalog_product_id,status,match_method,confidence_score,evidence,rule_version,auto_accepted,accepted_at)
                          VALUES(%s,%s,'EXACT_MATCH','T',1,'{"a":1}','t',true,now())""", (sp, self.f["catalog"]))

    def listed(self, **kw): return {r["external_id"]: r for r in self.store.products(replace(self.filters, **kw))["items"]}
    def exported(self, **kw): return {r["external_id"]: r for r in self.store.iter_export_rows(replace(self.filters, **kw))}


@pytest.fixture
def world(fixture, monkeypatch):  # noqa: F811
    w = World(fixture, monkeypatch)
    w.card(offer=(100, "RUB", "in_stock"), seen=("numeric_public", 100, "RUB", "in_stock"))
    w.card(offer=(100, "RUB", "in_stock"), seen=("numeric_public", 120, "RUB", "out_of_stock"))     # the saved offer is older
    w.card(offer=(100, "RUB", "in_stock"), seen=("price_on_request", None, None, "in_stock"))
    w.card(offer=(100, "RUB", "in_stock"), seen=("missing", None, None, "unknown"))
    w.card(offer=(None, None, "unknown"), seen=("parse_error", None, None, "unknown"))
    w.card(offer=(70, "EUR", "in_stock"))                                                            # never observed
    w.card(offer=(50, "RUB", "in_stock"), active=False)
    return w


def test_screen_card_and_export_agree(world):
    listed, exported = world.listed(), world.exported()
    assert set(listed) == set(exported) == {f"card{n}" for n in range(1, 7)}
    for name, row in listed.items():
        card = world.store.product(SUPPLIER, name)
        for field in FIELDS:
            assert row[field] == exported[name][field] == card[field], (name, field)
        assert price_label(row) == price_label(card)
    shown = {n: (r["price"], r["availability_normalized"], r["price_note"]) for n, r in listed.items()}
    assert shown == {"card1": (100, "in_stock", None), "card2": (120, "out_of_stock", None), "card3": (None, "in_stock", "По запросу"),
                     "card4": (None, "unknown", "Цена не указана"), "card5": (None, "unknown", "Цена не распознана"), "card6": (70, "in_stock", None)}
    assert exported["card1"]["old_price"] == 999 and exported["card2"]["old_price"] is None          # not the old price of another price


@pytest.mark.parametrize("filters,expected", [
    ({"availability": "in_stock"}, {"card1", "card3", "card6"}), ({"availability": "out_of_stock"}, {"card2"}),
    ({"quality_issue": "without_price"}, {"card3", "card4", "card5"}), ({"quality_issue": "without_availability"}, {"card4", "card5"})])
def test_filters_use_the_shown_values(world, filters, expected):
    assert set(world.listed(**filters)) == set(world.exported(**filters)) == expected


def test_quality_counts_equal_the_lists_they_open(world):
    counts = next(r for r in world.quality.quality() if r["supplier_code"] == SUPPLIER)
    assert counts["total"] == counts["active"] + 1
    for issue in ("without_price", "zero_price", "without_currency", "without_sku", "without_brand", "without_model", "without_description",
                  "without_properties", "without_images", "without_category", "without_availability"):
        assert counts[issue] == world.store.products(replace(world.filters, quality_issue=issue))["total"], issue


def test_a_candidate_is_never_the_confirmed_id(world):
    sid, catalog = world.f["sid"], world.f["catalog"]
    only_candidate = world.card(); world.candidate(only_candidate, sid)
    linked = world.card(catalog=catalog); world.candidate(linked, "777"); world.link(linked)
    stale = world.card(catalog=catalog); world.candidate(stale, sid, "EXACT_EXISTING")                # linked once, nothing proves it now
    held = world.card(catalog=catalog); world.link(held)
    world.c.execute("""INSERT INTO existing_link_checks(source_product_id,catalog_product_id,sterbrust_product_id,outcome,reason,finding_fingerprint,source_fingerprint,target_fingerprint,policy_version)
                       VALUES(%s,%s,%s,'CONFLICT','T',repeat('0',64),repeat('0',64),repeat('0',64),'t')""", (held, catalog, sid))
    listed, exported = world.listed(), world.exported()
    ids = {n: (r["confirmed_sterbrust_id"], r["candidate_sterbrust_id"], r["link_conflict"]) for n, r in listed.items() if int(n[4:]) > 7}
    assert ids == {"card8": (None, sid, False), "card9": (sid, "777", False), "card10": (None, sid, False), "card11": (sid, None, True)}
    assert [exported[f"card{n}"]["link_note"] for n in (8, 9, 10, 11)] == ["Не подтверждена", "Подтверждена автоматически", "Не подтверждена", "Противоречит свежим данным"]
    assert {"card9", "card11"} <= set(world.listed(search=sid))                                      # a linked card is found by its site ID
    matches = {r["external_id"]: r for r in world.store.export_details([only_candidate, linked, stale, held])["matches"]}
    assert {n: r["confirmed_sterbrust_id"] for n, r in matches.items()} == {n: v[0] for n, v in ids.items()}

    from openpyxl import load_workbook
    rows = list(world.store.iter_export_rows(world.filters))
    table = list(csv.DictReader(io.StringIO(csv_bytes(rows).decode("utf-8-sig"))))
    sheet = list(load_workbook(io.BytesIO(product_workbook(rows, {"matches": matches.values()}))) ["Товары"].values)
    for values in (table, [dict(zip(sheet[0], r)) for r in sheet[1:]]):
        by_id = {r["External ID"]: r for r in values}
        assert (by_id["card8"]["ID товара Sterbrust"] or "", by_id["card8"]["Кандидат Sterbrust (не подтверждён)"]) == ("", sid)
        assert by_id["card9"]["ID товара Sterbrust"] == sid and by_id["card3"]["Почему нет цены"] == "По запросу"
