from decimal import Decimal

import pytest

from universal_supplier.adapters.cnc1_metalcraft import BASE, CODE, MSL_SECTION, ROOT, decode_catalog, parse_detail
from universal_supplier.commercial import PriceState
from universal_supplier.commercial_persistence import normalize_availability
from universal_supplier.control_plane.adapter_registry import default_adapter_registry
from universal_supplier.control_plane.source_discovery import decode_node, root_urls, validate_node
from universal_supplier.control_plane.source_jobs import FROZEN_LIVE11_SOURCES, parse_existing, validate_url
from universal_supplier.postgres import PASSIVE_COMMERCIAL_SUPPLIERS, SUPPLIER_CONFIGS


CATEGORY = BASE + ROOT + "tokarnye_stanki/"
URL = CATEGORY + "tokarniy_stanok_16k20/"


def card(url=URL, *, identifier="69764", model="16К20-1000", store_code="00084355",
         name="Токарно-винторезный станок 16К20", brand="MetalCraft", stock="В наличии",
         price=(
             '<div class="price_group"><div class="price_name">Цена с НДС</div>'
             '<div class="price" data-currency="RUB" data-value="1833767.05">1 833 767 ₽</div>'
             '<div class="price discount" data-currency="RUB" data-value="2157373">2 157 373 ₽</div>'
             '<div class="price" data-currency="CNY" data-value="150255">150 255 ¥</div></div>'
         )):
    return f"""
    <h1 id="pagetitle">{name}</h1>
    <div class="product-container catalog_detail" itemscope itemtype="http://schema.org/Product">
      <div class="product-info">
        <link itemprop="url" href="{url}">
        <meta itemprop="sku" content="{identifier}">
        <meta itemprop="category" content="Станки/Токарные станки">
        <div class="product_code"><span class="code">{store_code}</span></div>
        <div class="brand_name"><a href="/company/brands/metalcraft/">{brand}</a></div>
        <div class="product-detail-gallery">
          <link itemprop="image" href="/upload/iblock/a1/real.png">
          <a class="detail-gallery-big__link" href="/upload/resize_cache/iblock/a1/large/real.png">Фото</a>
          <a class="detail-gallery-big__link" href="/upload/iblock/a1/side.jpg">Второе фото</a>
          <a class="detail-gallery-big__link" href="https://evil.invalid/upload/foreign.jpg">Чужое фото</a>
        </div>
        {price}
        <div class="quantity_block_wrapper" data-item-id="{identifier}">
          <div class="item-stock"><span class="value">{stock}</span></div>
        </div>
      </div>
      <div id="desc">Станок для обработки металла.</div>
      <div class="properties-group__item" itemprop="additionalProperty">
        <span itemprop="name">Модель</span><div itemprop="value">{model}</div>
      </div>
    </div>
    <div class="price" data-currency="RUB" data-value="300">Чужое предложение</div>
    """


def listing(url=URL):
    return f"""<h1 id="pagetitle">Станки</h1><div class="ajax_load">
      <a class="js-notice-block__title" href="{url}" title="Токарный станок MetalCraft 16К20">16К20</a>
      <a class="js-notice-block__title" href="{url}" title="Токарный станок MetalCraft 16К20">Дубль ссылки</a>
      <a class="js-notice-block__title" href="{CATEGORY}chuck/" title="Патрон MetalCraft для станка">Патрон</a>
      <a class="js-notice-block__title" href="{CATEGORY}lathe/" title="Токарный станок Oree">Oree</a>
      <a class="js-notice-block__title" href="https://evil.invalid/catalog/stanki/tokarnye_stanki/model/" title="Токарный станок MetalCraft">Чужой</a>
    </div>"""


def test_detail_keeps_model_and_supplier_identity_separate():
    first = parse_existing(CODE, card(), URL)
    second_url = CATEGORY + "tokarno_vintoreznyy_stanok_16k20_1500/"
    second = parse_detail(card(second_url, identifier="66862", model="16К20-1500", store_code="00103376"),
                          source_url=second_url)
    assert (first.site_internal_id, second.site_internal_id) == ("69764", "66862")
    assert (first.supplier_model, second.supplier_model) == ("16К20-1000", "16К20-1500")
    assert first.manufacturer_article is None
    assert first.enrichment_evidence["catalog_code"] == "00084355"
    assert first.price.current_price == Decimal("1833767.05")
    assert first.price.old_price == Decimal("2157373")
    assert first.price.price_type_evidence["vat_included"] is True
    assert normalize_availability(first.availability) == "in_stock" and first.source_quantity is None
    assert first.source_images == (BASE + "/upload/iblock/a1/real.png", BASE + "/upload/iblock/a1/side.jpg")


@pytest.mark.parametrize(("stock", "normalized"), [
    ("В пути (28.02.2027)", "incoming"), ("Временно отсутствует", "out_of_stock"),
    ("В резерве", "unknown"),
])
def test_stock_and_price_on_request_are_distinct(stock, normalized):
    item = parse_detail(card(stock=stock, price='<div class="price_name">Цена по запросу</div>'), source_url=URL)
    assert item.price.state is PriceState.PRICE_ON_REQUEST and item.price.current_price is None
    assert normalize_availability(item.availability) == normalized


@pytest.mark.parametrize("price", [
    '<div class="price_group"><div class="price_name">Цена без НДС</div>'
    '<div class="price" data-currency="RUB" data-value="7">7 ₽</div></div>',
    '<div class="price_group"><div class="price_name">Цена с НДС</div>'
    '<div class="price" data-currency="CNY" data-value="7">7 ¥</div></div>',
    '<div class="price_group"><div class="price_name">Цена с НДС</div>'
    '<div class="price" data-currency="RUB" data-value="7">7 ₽</div>'
    '<div class="price" data-currency="RUB" data-value="8">8 ₽</div></div>',
])
def test_price_requires_one_current_rouble_amount_with_vat(price):
    item = parse_detail(card(price=price), source_url=URL)
    assert item.price.current_price is None and item.price.state is not PriceState.NUMERIC_PUBLIC


@pytest.mark.parametrize("changes", [
    {"name": "Патрон MetalCraft для токарного станка"},
    {"brand": "Oree Laser"},
    {"identifier": ""},
    {"url": CATEGORY + "another-model/"},
])
def test_detail_rejects_wrong_product(changes):
    with pytest.raises(ValueError):
        parse_detail(card(**changes), source_url=URL)


def test_discovery_is_limited_to_machine_catalog_without_query_pagination():
    root, = root_urls(CODE)
    html = f"""<h1 id="pagetitle">Станки</h1><div class="catalog_section_list">
      <a class="item_block_href" href="{CATEGORY}">Токарные</a>
      <a class="item_block_href" href="/catalog/stanki/promyshlennye_roboty/">Роботы</a>
      <a class="item_block_href" href="/catalog/osnastka/">Оснастка</a></div>"""
    assert decode_node(CODE, root, html.encode()) == ([CATEGORY], [])
    children, products = decode_node(CODE, CATEGORY, listing().encode())
    assert children == []
    assert [product["url"] for product in products] == [URL]
    for bad in (CATEGORY + "?SESSID=test", URL + "?PAGEN_2=2", "http://cnc1.ru/catalog/stanki/",
                CATEGORY.replace("cnc1.ru", "cnc1.ru.evil.invalid"), BASE + "/catalog/tool/"):
        with pytest.raises(ValueError):
            (validate_url if bad.startswith(URL) else validate_node)(CODE, bad)


@pytest.mark.parametrize("pager", [
    '<a rel="next" href="?PAGEN_2=2">2</a>',
    '<a class="ajax_load_btn" href="#" data-url="/ajax/items.php">Показать ещё</a>',
    '<a rel="next" href="https://evil.invalid/catalog/stanki/pages/">2</a>',
])
def test_disallowed_pagination_preserves_visible_products_and_is_recorded(pager):
    children, products, skipped = decode_catalog(CATEGORY, (listing() + pager).encode())
    assert not children
    assert [item["url"] for item in products] == [URL]
    assert skipped


def test_msl_series_can_be_discovered_with_unbranded_listing_title():
    url = BASE + MSL_SECTION + "tokarnyy_avtomat_prodolnogo_tocheniya_mtc_205/"
    name = "Токарный автомат продольного точения MSL-205"
    html = f'<h1 id="pagetitle">Автоматы</h1><div class="ajax_load"><a class="js-notice-block__title" href="{url}" title="{name}">MSL-205</a></div>'
    assert [row["url"] for row in decode_node(CODE, BASE + MSL_SECTION, html.encode())[1]] == [url]
    actual = parse_detail(card(url=url, name=name, model="MSL-205", identifier="70117"), source_url=url)
    assert actual.source_brand == "MetalCraft"


def test_registration_uses_passive_pipeline_outside_the_frozen_scope():
    assert CODE not in FROZEN_LIVE11_SOURCES and len(FROZEN_LIVE11_SOURCES) == 11
    assert CODE in PASSIVE_COMMERCIAL_SUPPLIERS
    assert SUPPLIER_CONFIGS[CODE][1:] == (BASE + "/", CODE)
    assert default_adapter_registry().supports(CODE, "full")
