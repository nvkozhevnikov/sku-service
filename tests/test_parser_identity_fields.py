"""Identity facts of the four P0 suppliers: article, model and execution stay separate."""
from pathlib import Path
import re

import pytest

from sterbrust_matching.normalization import normalize_model_strict
from test_cnc1_metalcraft import CATEGORY, URL, card as cnc1_card
from universal_supplier.adapters.cnc1_metalcraft import execution_code, parse_detail
from universal_supplier.adapters.uss_stanko import parse_uss_stanko_detail
from universal_supplier.adapters.vekprom import parse_vekprom_detail
from universal_supplier.automatic_matching import plan_card
from universal_supplier.commercial_persistence import HttpCapture, product_card_from_snapshot
from universal_supplier.matching_input import matching_product, observed_series_parent
from universal_supplier.matching_service import RegistryContext

VEKPROM = (Path(__file__).with_name("fixtures") / "commercial" / "real" / "vekprom_bmsy_440dgh_sanitized.html")


# --- CNC1 -----------------------------------------------------------------

VMC = "Фрезерный станок 3-х осевой MetalCraft VMC1160 с ЧПУ Fanuc 0i Mf(3) Plus"


@pytest.mark.parametrize("title,code", [
    (VMC + " (VMC1160.F.11/15.10.20.P)", "VMC1160.F.11/15.10.20.P"),
    (VMC + " с датчиками Renishaw TS27R и OMP40 (VMC1160.F.11/15.10.20.T.D.P)", "VMC1160.F.11/15.10.20.T.D.P"),
    (VMC + " c датчиком Renishaw TS27R ( VMC1160.F.11/15.10.20.T.P )", "VMC1160.F.11/15.10.20.T.P"),
    ("Токарный станок MetalCraft (TCK60DY-1000.H18,5.A2-6.12.10T)", "TCK60DY-1000.H18,5.A2-6.12.10T"),
    ("Магнитный сверлильный станок MBD-35 (MetalCraft)", None),
    ("Станок MetalCraft (VMC1160.F.11) с тумбой", None),
    ("Токарный автомат продольного точения MSL-265-F", None),
])
def test_cnc1_execution_code_is_kept_character_by_character(title, code):
    assert execution_code(title) == code


def prop(name, value):
    return (f'<div class="properties-group__item" itemprop="additionalProperty">'
            f'<span itemprop="name">{name}</span><div itemprop="value">{value}</div></div>')


def cnc1(title, *rows):
    html = cnc1_card(name=title, model="VMC1160", store_code="00102261")
    return parse_detail(html.replace('<div id="desc">', "".join(prop(*row) for row in rows) + '<div id="desc">'),
                        source_url=URL)


def test_cnc1_code_does_not_replace_seller_code_or_site_id():
    item = cnc1(VMC + " с датчиком Renishaw TS27R (VMC1160.F.11/15.10.20.T.P)",
                ("Датчик измерения инструмента Renishaw TS27R", "Есть"),
                ("Датчик измерения детали Renishaw OMP40", "Нет"),
                ("Система ЧПУ", "Fanuc"), ("Стойка и приводы", "Fanuc"), ("Конус шпинделя", "BT40"))
    evidence = item.enrichment_evidence
    assert item.site_internal_id == "69764" and item.manufacturer_article is None
    assert item.supplier_model == "VMC1160"
    assert evidence["catalog_code"] == "00102261"
    assert evidence["manufacturer_execution_code"] == "VMC1160.F.11/15.10.20.T.P"
    assert evidence["execution_facts"] == {
        "controller": ["Fanuc"], "spindle_taper": ["BT40"],
        "probes": {"TS27R": {"in_title": True, "property_values": ["Есть"]},
                   "OMP40": {"in_title": False, "property_values": ["Нет"]}}}
    assert evidence["conflicting_properties"] == []


def test_cnc1_absent_option_is_not_reported_as_no():
    assert "probes" not in cnc1(VMC).enrichment_evidence["execution_facts"]


def test_cnc1_two_values_of_one_property_are_both_kept():
    item = cnc1(VMC, ("Система ЧПУ", "Fanuc"), ("Система ЧПУ", "HNC"), ("Система ЧПУ", "HNC"))
    assert [v for k, v in item.technical_properties if k == "Система ЧПУ"] == ["Fanuc", "HNC"]
    assert item.enrichment_evidence["conflicting_properties"] == ["Система ЧПУ"]
    assert cnc1(VMC, ("Модель", "VMC1160L")).supplier_model is None


# --- USS-Stanko -------------------------------------------------------------

USS_URL = "https://uss-stanko.com/mach/sver/b14f.htm"


def uss(*rows, anchor=""):
    body = "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows)
    return parse_uss_stanko_detail(
        f'<h1>Станок вертикальный сверлильный OPTIMUM B14</h1><table class="data">{body}'
        f'<tr><td>Наличие</td><td>{anchor}под заказ</td></tr></table>', source_url=USS_URL)


@pytest.mark.parametrize("label", ["Номер арт.", "Номер артикула", "Артикул"])
def test_uss_every_plain_article_label_is_read_and_the_id_is_unchanged(label):
    item = uss((label, "300 8141"))
    assert item.manufacturer_article == "300 8141"
    assert item.site_internal_id == "uss:mach/sver/b14f.htm"


@pytest.mark.parametrize("rows,anchor", [
    ((("Номер арт.", "300 8141"), ("Артикул", "300 8142")), ""),
    ((("Номер арт. (380 В)", "330 0181"),), ""),
    ((("Номер арт.", "300 8141"),), '<a name="art3008999"></a>'),
    ((("Номер арт.", "по запросу"),), ""),
])
def test_uss_unproven_article_stays_empty(rows, anchor):
    assert uss(*rows, anchor=anchor).manufacturer_article is None


# --- Vekprom ----------------------------------------------------------------

def vekprom(title="BMSY 440 DGH Полуавтоматический ленточнопильный станок", article="BMSY 440 DGH", brand="Beka-Mak"):
    source = VEKPROM.read_text(encoding="utf-8")
    changed = source.replace("BMSY 440 DGH Полуавтоматический ленточнопильный станок", title)
    changed = re.sub(r">\s*BMSY 440 DGH\s*<", f">{article}<", changed)
    changed = re.sub(r">\s*Beka-Mak\s*<", f">{brand}<", changed)
    return parse_vekprom_detail(changed)


def test_vekprom_article_is_a_model_only_when_the_title_prints_it_as_the_name():
    assert vekprom().supplier_model == "BMSY 440 DGH"
    tool = vekprom("Корончатое сверло GOLD-LINE 23*110 арт. 20.1280N-023", "20.1280N-023", "Karnasch")
    assert tool.manufacturer_article == "20.1280N-023"
    assert tool.supplier_model is None and tool.raw_supplier_model is None
    assert vekprom("Сверлильно-фрезерный станок OPTImill BF 20LVario", "3338122", "Optimum").supplier_model is None


@pytest.mark.parametrize("stated,brand,country", [
    ("Karnasch", "Karnasch", None), ("Пр-во Китай", "", "Китай"), ("Мультибренд", "", None)])
def test_vekprom_country_is_not_a_brand(stated, brand, country):
    item = vekprom(brand=stated)
    assert item.source_brand == brand
    assert item.enrichment_evidence["country_of_origin"] == country
    assert item.enrichment_evidence["manufacturer_raw"] == stated


def test_vekprom_keeps_the_whole_category_path():
    item = vekprom()
    path = item.enrichment_evidence["category_path"]
    assert path and path[-1] == item.source_category


def branded_tool(article, brand):
    from datetime import datetime, timezone
    item = vekprom("Коронка MINI-CUT, длина 8 мм", article, brand)
    digest = "a" * 64
    capture = HttpCapture(requested_url=item.source_url, final_url=item.source_url, http_status=200,
                          content_type="text/html", observed_at=datetime(2026, 12, 24, tzinfo=timezone.utc),
                          response_sha256=digest, evidence_sha256=digest, evidence_ref="test")
    return product_card_from_snapshot(item, capture)


def test_branded_article_without_a_model_is_still_a_new_product():
    registry = RegistryContext({}, {}, {}, {}, {})
    assert plan_card(branded_tool("21.1000-007", "Karnasch"), registry)["bucket"] == "NEW"
    unbranded = plan_card(branded_tool("21.1000-007", "Пр-во Китай"), registry)
    assert (unbranded["bucket"], unbranded["reason"]) == ("REVIEW", "INSUFFICIENT_OWN_IDENTITY")


# --- KAMI ---------------------------------------------------------------------

BASE = "https://kami-stanki.ru/catalog/tokarnye/spectr_g5/"


def kami(name, model="", *, status="SOURCE_MODEL_OBSERVED", kind="SINGLE_PRODUCT", variants=(), url=BASE):
    return {"supplier_code": "kami", "external_id": "site:1", "name": name, "canonical_url": url, "sku": "",
            "brand": "Filato", "categories": [], "properties": [],
            "raw_data": {"card_kind": kind, "variant_evidence": [{"model": m, "url": u} for m, u in variants],
                         "source_identity": {"raw_model": model, "model_status": status}}}


@pytest.mark.parametrize("name,model", [
    ("Сверлильно-присадочный станок Filato FL-21 Double", "FL-21 Double"),
    ("Гидравлические вальцы Sahinler 3R HSS 40-550", "3R HSS 40-550"),
    ("Токарный станок с ЧПУ KMT KE50/2000 S+M (М)", "KE50/2000 S+M (М)"),
])
def test_kami_own_column_model_is_not_cut_to_a_title_span(name, model):
    assert matching_product(kami(name, model)).model == model
    # The same text without the parser's proof still goes through the title rule.
    cut = matching_product(kami(name, model, status="REVIEW_VARIANT_OR_MODEL_IDENTITY")).model
    assert normalize_model_strict(cut) != normalize_model_strict(model)


CHILDREN = (("G5 - 42Y", BASE + "g5_42y/"), ("G5 - 52Y", BASE + "g5_52y/"))


def test_kami_series_parent_needs_direct_children_not_an_id_prefix():
    parent = kami("Токарные центры SPECTR G5", kind="MULTI_VARIANT_WITH_EXPLICIT_IDENTITIES", variants=CHILDREN)
    assert observed_series_parent(parent) and matching_product(parent).model == ""
    elsewhere = (CHILDREN[0], ("G7", "https://kami-stanki.ru/catalog/tokarnye/other/g7/"))
    foreign_host = (CHILDREN[0], ("G5 - 52Y", CHILDREN[1][1].replace("kami-stanki.ru", "www.stanki.ru")))
    for variants in ((), CHILDREN[:1], elsewhere, foreign_host):
        card = kami("Токарный центр SPECTR G5", kind="MULTI_VARIANT_WITH_EXPLICIT_IDENTITIES", variants=variants)
        assert not observed_series_parent(card)
    assert not observed_series_parent(kami("Станок FL-21", "FL-21", variants=CHILDREN))


def test_kami_series_parent_is_reviewed_and_never_accepted():
    from universal_supplier.models import ProductCard
    raw = kami("", kind="MULTI_VARIANT_WITH_EXPLICIT_IDENTITIES", variants=CHILDREN)["raw_data"]
    parent = ProductCard("kami", "site:1", "", "Токарный центр SPECTR G5-42", BASE, BASE, BASE, 200, (), None, None,
                         "RUB", "", "unknown", None, "", "", brand="SPECTR", raw_data=raw)
    row = {"sterbrust_product_id": "10", "name": parent.name, "brand": "SPECTR", "model": "G5-42", "article": "",
           "category": "", "properties": {}, "supplier_identifiers": {}}
    registry = RegistryContext({"10": row}, {}, {"g542": ["10"]}, {"spectr": ["10"]}, {})
    for existing in (None, {"sterbrust_product_id": "10", "origin_match_method": "BRAND_MODEL"}):
        plan = plan_card(parent, registry, existing)
        assert (plan["bucket"], plan["reason"]) == ("REVIEW", "SOURCE_SERIES_PARENT")
    manual = plan_card(parent, registry, {"sterbrust_product_id": "10", "manual_or_human_confirmed": True})
    assert (manual["bucket"], manual["reason"]) == ("AUTO", "EXISTING_LINK_MANUAL")
