"""KAMI must not change (ТЗ V2 §5 item 6): same source -> same KDA content digest as before the wizard.

The pinned values were computed on origin/develop (db81e36) with the unchanged tests/fixtures of
test_price_lists_service.make_service, before any wizard code existed.
"""
from __future__ import annotations

import io

import openpyxl
import pytest

from test_price_lists_service import make_service
from universal_supplier.price_lists.catalog import CatalogReader
from universal_supplier.price_lists.generic import load_profile
from universal_supplier.price_lists.profile import KAMI_PROFILE, PriceProfile
from universal_supplier.price_lists.site_reader import ALLOWED_METHODS, BitrixSiteReader, SiteReadError

BASELINE_KDA_DIGEST = "ba1ecb3fedb4745131cad2e1509fddfe8b61ad33ff6c0fa196637d8f6cf3fa45"
BASELINE_PROFILE_DIGEST = "2da42da232d451233bb6e64e1af51067d8097756db3c397e0027a62193760cb3"


def test_kami_kda_content_digest_is_unchanged_on_the_same_source(tmp_path):
    service, store, _ = make_service(tmp_path)
    run = service.fetch_and_process("kami-main", 1)
    assert run["status"] == "READY"
    assert run["kda_content_sha256"] == BASELINE_KDA_DIGEST
    name, body = service.file(run["id"], "kda")
    book = openpyxl.load_workbook(io.BytesIO(body))
    assert book.sheetnames == ["Товары", "ТП", "Внимание"]                       # layout: KDA picks sheets by position
    assert list(book["Товары"].iter_rows(values_only=True)) == [
        ("ID элемента", "Артикул КАМИ [KAMI_ARTICLE]", "Цена BASE", "Валюта BASE"), (1, "МК 437505", 1631230, "RUB")]
    assert list(book["ТП"].iter_rows(values_only=True))[1] == (10, "X-11", "ТП 11", "ЛО 100001", 617890, "RUB")
    assert run["summary"]["statuses"]["UPDATE"] == 2 and run["missing_runs"] == {"ДП999999": 1}


def test_kami_profile_definition_schedule_and_columns_are_unchanged():
    assert KAMI_PROFILE.digest() == BASELINE_PROFILE_DIGEST
    assert "kind" not in KAMI_PROFILE.as_dict()                                  # no kind = KAMI
    assert isinstance(load_profile(KAMI_PROFILE.as_dict()), PriceProfile)
    assert KAMI_PROFILE.schedule_enabled and KAMI_PROFILE.schedule_time == "08:00"
    assert KAMI_PROFILE.sheets == ("листообработка", "тфг", "отрезные станки")
    assert KAMI_PROFILE.duplicate_price_policy == "max"                          # the «higher price» rule stays KAMI-only
    assert KAMI_PROFILE.product_article_property_id == 2367 and KAMI_PROFILE.offer_article_property_id == 2368


@pytest.mark.parametrize("reader_class", [BitrixSiteReader, CatalogReader])
def test_site_transport_refuses_any_method_outside_the_list_methods(reader_class):
    sent = []

    def transport(url, payload):
        sent.append(url)
        return {"result": {}}
    args = ("https://sterbrust.com/rest/19969/fixture-token/", transport)
    reader = reader_class(*args, KAMI_PROFILE) if reader_class is BitrixSiteReader else reader_class(*args)
    for method in ("catalog.product.add", "catalog.product.update", "catalog.price.add", "catalog.product.offer.delete",
                   "catalog.productProperty.add", "crm.deal.list", "user.get"):
        with pytest.raises(SiteReadError) as error:
            reader._call(method, {})
        assert error.value.code == "SITE_METHOD_NOT_ALLOWED"
    with pytest.raises(SiteReadError):
        reader._call("batch", {"cmd": {"a": "catalog.product.update?id=1"}})
    assert sent == []                                                            # nothing reached the transport
    assert all(m.endswith(".list") for m in ALLOWED_METHODS)
