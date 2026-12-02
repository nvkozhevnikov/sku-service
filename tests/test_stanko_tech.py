import pytest

from universal_supplier.adapters.stanko_tech import BASE, CODE, checked_url, parse_detail, robots_text
from universal_supplier.commercial import PriceState
from universal_supplier.control_plane.source_discovery import decode_node, root_urls

CATEGORY = BASE + "/catalog/tokarnoe-oborudovanie/"
URL = BASE + "/product/tokarnoe-oborudovanie/dmtg/cke6136iz/"


def listing(*, url=URL, child=None, pagination=None):
    cat = f'<li class="product-category"><a href="{child}">Раздел</a></li>' if child else ""
    card_link = (f'<li class="type-product product"><a class="woocommerce-loop-product__link"'
                 f' href="{url}">CKE6136i(Z)</a></li>') if url else ""
    pager = f'<nav class="woocommerce-pagination"><a href="{pagination}">2</a></nav>' if pagination else ""
    return (f'<body class="tax-product_cat"><h1 class="main-title__primary">Раздел</h1>'
            f'<ul class="products">{cat}{card_link}</ul>{pager}</body>')


def card(*, price="", stock="", own_id=3811, parent_id=3811, title="CKE6136i(Z)", canonical=URL):
    return f"""<!doctype html>
      <html><head><link rel="canonical" href="{canonical}"></head>
      <body class="single-product postid-{parent_id}">
      <div id="product-{own_id}" class="product type-product post-{own_id} instock">
        <div class="summary">
          <h1 class="product_title">{title}</h1><p class="price">{price}</p>{stock}
          <div class="woocommerce-product-details__short-description">Производитель: DGTM</div>
          <div class="product_meta"><span class="posted_in"><a href="{CATEGORY}">DMTG (Китай)</a></span></div>
          <div class="pwb-single-product-brands"><a>DMTG</a></div>
          <button class="single_add_to_cart_button">Получить коммерческое предложение</button>
        </div>
        <div class="woocommerce-tabs">
          <div id="tab-description">Токарный станок с ЧПУ</div>
          <div class="panel" id="tab-технические-характеристики">
             <table><tr><th>Параметр</th><th>Значение</th></tr>
             <tr><td>Длина обработки, мм</td><td><p>750</p><p>1000</p></td></tr></table>
          </div>
        </div>
        <div class="woocommerce-product-gallery">
           <a href="{BASE}/wp-content/uploads/2018/10/CKE6136iZ.jpg">Фото</a>
           <a href="https://other.invalid/photo.png">Чужое фото</a>
        </div>
        <section class="related"><div class="summary"><p class="price">100 000 ₽ с НДС</p></div></section>
      </div></body></html>"""


def test_detail_uses_own_id_and_keeps_quote_separate_from_stock():
    item = parse_detail(card(), source_url=URL)
    assert item.site_internal_id == "3811" and item.manufacturer_article is None
    assert item.supplier_model == "CKE6136i(Z)" and item.source_brand == "DMTG"
    assert "DGTM" in item.enrichment_evidence["raw_short_description"]
    assert item.price.state is PriceState.PRICE_ON_REQUEST and item.price.current_price is None
    assert item.availability is None and item.source_quantity is None
    assert item.source_category_url == CATEGORY
    assert item.technical_properties == (("Длина обработки, мм", "750 | 1000"),)
    assert item.source_images == (BASE + "/wp-content/uploads/2018/10/CKE6136iZ.jpg",)


@pytest.mark.parametrize("raw,status", [
    ("1 234 500 ₽ (с НДС)", PriceState.NUMERIC_PUBLIC),
    ("1 234 500 ₽", PriceState.AMBIGUOUS),
    ("1 234 500 ₽ без НДС", PriceState.AMBIGUOUS),
])
def test_only_an_explicit_own_vat_price_is_numeric(raw, status):
    item = parse_detail(card(price=raw, stock='<p class="stock">Под заказ</p>'), source_url=URL)
    assert item.price.state is status and item.availability == "BackOrder"
    assert item.price.current_price == (1234500 if status is PriceState.NUMERIC_PUBLIC else None)


def test_canonical_and_id_disagreement_fail_closed():
    with pytest.raises(ValueError, match="OWN_CARD"):
        parse_detail(card(canonical=URL.replace("cke6136iz", "another")), source_url=URL)
    with pytest.raises(ValueError, match="PRODUCT_ID"):
        parse_detail(card(parent_id=999), source_url=URL)


@pytest.mark.parametrize("bad", [
    URL + "?p=2", URL + "#hash", BASE + "/product/%252e%252e/slug/",
    BASE + "/product/%2fexample/", BASE + "/product/%2e%2e/slug/",
    "https://stanko-tech.ru.attacker.invalid/product/test/", "https://stanko-tech.ru:80/product/test/",
    "http://stanko-tech.ru/product/test/",
])
def test_detail_url_rejects_foreign_host_and_ambiguous_paths(bad):
    with pytest.raises(ValueError):
        checked_url(bad, detail=True)


def test_discovery_follows_categories_and_same_section_pagination_only():
    pagination = CATEGORY + "page/2/"
    assert root_urls(CODE) == [BASE + "/catalog/"]
    children, rows = decode_node(CODE, CATEGORY, listing(child=CATEGORY+"new/", pagination=pagination).encode())
    assert children == [CATEGORY + "new/", pagination]
    assert [r["url"] for r in rows] == [URL]
    with pytest.raises(ValueError, match="UNSUPPORTED_PAGINATION"):
        decode_node(CODE, CATEGORY, listing(pagination=CATEGORY + "?page=2").encode())
    assert checked_url(BASE + "/product/модель/", detail=True) == BASE + "/product/%D0%BC%D0%BE%D0%B4%D0%B5%D0%BB%D1%8C/"


def test_robots_ignores_legacy_encoded_comments_but_not_unknown_rules():
    from universal_supplier.robots_rules import RobotsRules

    raw = ("User-agent: * # Все роботы\nDisallow: /wp- # Служебное\n"
           "Disallow: /?   # параметры на главной\nDisallow: *?s=\n").encode("cp1251")
    policy = RobotsRules(robots_text(raw).splitlines(), "Sterbrust")
    # Live file 02.12.2026: "Disallow: /?" must not block the whole site.
    assert policy.can_fetch("Sterbrust", BASE + "/catalog/")
    assert not policy.can_fetch("Sterbrust", BASE + "/?p=1")
    assert not policy.can_fetch("Sterbrust", BASE + "/catalog/?s=x")
    assert policy.can_fetch("Sterbrust", URL)
    assert not policy.can_fetch("Sterbrust", BASE + "/wp-admin/")
    with pytest.raises(ValueError, match="ROBOTS_ENCODING"):
        robots_text("Disallow: /служебное/".encode("cp1251"))


def test_unrecognized_listing_does_not_become_an_empty_catalog():
    markup = ('<body class="tax-product_cat"><h1 class="main-title__primary">Раздел</h1>'
              '<p class="woocommerce-info">Каталог временно недоступен</p></body>')
    with pytest.raises(ValueError, match="LISTING_NOT_RECOGNIZED"):
        decode_node(CODE, CATEGORY, markup.encode())


@pytest.mark.parametrize("notice", ["Товаров, соответствующих вашему запросу, не обнаружено.",
                                    "Товары не найдены", "No products were found matching your selection."])
def test_empty_category_notices_are_an_empty_listing(notice):
    # Live 02.12.2026: /catalog/avtomaty-prodolnogo-tocheniya/ is an empty category.
    markup = ('<body class="archive tax-product_cat"><h1 class="main-title__primary">Автоматы</h1>'
              f'<div class="woocommerce-no-products-found"><div class="woocommerce-info" role="status">{notice}</div></div>'
              '</body>')
    children, rows = decode_node(CODE, CATEGORY, markup.encode())
    assert children == [] and rows == []
