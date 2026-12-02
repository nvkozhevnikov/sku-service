"""Read the public Stanko-Tech WooCommerce catalog and own product cards."""
import re
from decimal import Decimal
from urllib.parse import quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from universal_supplier.commercial import (
    PriceExtraction, PriceSourceKind, PriceState, ReadOnlySupplierProduct,
)

CODE = "stanko_tech"
HOST = "stanko-tech.ru"
BASE = f"https://{HOST}"
ROOT = "/catalog/"
MIN_PAUSE = 2
NETLOCS = {host + port for host in (HOST, "www." + HOST) for port in ("", ":443")}
SLUG = re.compile(r"[\w-]+")
SITE_ID = re.compile(r"product-([1-9][0-9]{0,11})")
MODEL = re.compile(r"(?=[^\s,]{1,50}$)(?=.*\d)[\w.+()/-]+")
PAGINATION = re.compile(r"/page/[1-9][0-9]{0,5}/$")
# WooCommerce empty-category notices; live 02.12.2026: "Товаров, соответствующих
# вашему запросу, не обнаружено."
EMPTY_LISTING = re.compile(r"товар\w*\b[^.]{0,80}?\bне\s+(?:найден|обнаружен)\w*|no products were found", re.I)
RUB_GROSS = re.compile(r"(?<![\d.,])(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d{1,2})?)\s*"
                       r"(?:₽|руб\.?|RUB)\s*(?:\(\s*с НДС\s*\)|с НДС\b)", re.I)
STOCK = {
    "в наличии": "InStock", "in stock": "InStock", "нет в наличии": "OutOfStock",
    "out of stock": "OutOfStock", "под заказ": "BackOrder", "available on backorder": "BackOrder",
}


def checked_url(url, *, detail=False):
    if not isinstance(url, str) or len(url) > 1500 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("STANKO_TECH_UNSAFE_URL")
    parsed = urlsplit(url)
    expected = "product" if detail else "catalog"
    if (parsed.scheme != "https" or parsed.netloc not in NETLOCS or "?" in url or "#" in url
            or not parsed.path.startswith(f"/{expected}/")):
        raise ValueError("STANKO_TECH_UNSAFE_URL")
    raw_segments = parsed.path.removeprefix("/").removesuffix("/").split("/")
    segments = [unquote(s, errors="strict") for s in raw_segments]
    if not all(SLUG.fullmatch(s) for s in segments) or len(segments) > 10 or (detail and len(segments) < 2):
        raise ValueError("STANKO_TECH_UNSAFE_URL")
    return BASE + "/" + "/".join(quote(s, safe="-_") for s in segments) + "/"


def robots_text(body):
    # The live file has ASCII directives and Windows-1251 inline comments.
    rules = b"\n".join(line.split(b"#", 1)[0] for line in body.splitlines())
    try:
        return rules.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("STANKO_TECH_ROBOTS_ENCODING_UNCONFIRMED") from error


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node is not None else ""


def _link(source_url, href, *, detail=False):
    try:
        return checked_url(urljoin(source_url, href), detail=detail)
    except ValueError:
        return None


def decode_catalog(source_url, body):
    page = checked_url(source_url)
    dom = BeautifulSoup(body, "html.parser")
    kind = set(dom.body.get("class", ())) if dom.body else set()
    if ("single-product" in kind or not kind.intersection({"post-type-archive-product", "tax-product_cat"})
            or not dom.select_one("h1.main-title__primary")):
        raise ValueError("STANKO_TECH_LISTING_NOT_RECOGNIZED")
    empty = _text(dom.select_one(".woocommerce-no-products-found .woocommerce-info, p.woocommerce-info"))
    if not dom.select_one("ul.products") and not EMPTY_LISTING.search(empty):
        raise ValueError("STANKO_TECH_LISTING_NOT_RECOGNIZED")
    section = PAGINATION.sub("/", page)
    path = urlsplit(section).path
    children = set()
    for link in dom.select("ul.products > li.product-category > a[href], "
                           ".widget_product_categories ul.product-categories a[href]"):
        category = _link(page, link["href"])
        if category is None or category == section or not category.startswith(section):
            continue
        candidate_path = urlsplit(category).path
        if (not PAGINATION.search(candidate_path)
                and candidate_path.count("/") == path.count("/") + 1):
            children.add(category)
    for link in dom.select('nav.woocommerce-pagination a[href], link[rel~="next"][href]'):
        target = _link(page, link["href"])
        if target is None or PAGINATION.sub("/", target) != section:
            raise ValueError("STANKO_TECH_UNSUPPORTED_PAGINATION")
        if target != page:
            children.add(target)
    products = set()
    for link in dom.select("ul.products > li.type-product > a.woocommerce-loop-product__link[href]"):
        product = _link(page, link["href"], detail=True)
        if product:
            products.add(product)
    return sorted(children), [{"url": u, "discovery_evidence": "stanko_tech_woocommerce_listing"}
                              for u in sorted(products)]


def _price(summary, identity, url):
    raw = _text(summary.select_one(":scope > .price"))
    quote_requested = any(_text(button).casefold() == "получить коммерческое предложение"
                          for button in summary.select("button.single_add_to_cart_button"))
    match = RUB_GROSS.fullmatch(raw)
    amount = Decimal(re.sub(r"\s", "", match[1]).replace(",", ".")) if match else None
    if amount is not None and amount > 0:
        state, reason = PriceState.NUMERIC_PUBLIC, "explicit_rub_vat"
    elif not raw and quote_requested:
        state, reason = PriceState.PRICE_ON_REQUEST, "request_quotation"
    else:
        state, reason = (PriceState.AMBIGUOUS if raw else PriceState.MISSING), "confirmed_vat_price_missing"
        amount = None
    return PriceExtraction(
        state, amount, None, "RUB" if amount is not None else None,
        raw or ("Получить коммерческое предложение" if quote_requested else ""),
        PriceSourceKind.PRODUCT_PRICE_DOM if amount is not None else PriceSourceKind.NONE,
        ".summary > .price" if amount is not None else None, (reason,), identity, url, ".summary",
        price_type_evidence={"vat_included": amount is not None, "vat_basis": reason},
    )


def _properties(card):
    result = []
    for row in card.select(".woocommerce-tabs .panel[id*='характеристик'] tr, "
                           ".woocommerce-product-attributes tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) != 2 or all(cell.name == "th" for cell in cells):
            continue
        name = _text(cells[0]).rstrip(":")
        value = " | ".join(dict.fromkeys(" ".join(part.split()) for part in cells[1].stripped_strings))
        if name and value and name.upper() != "НАИМЕНОВАНИЕ ПАРАМЕТРА, РАЗМЕРНОСТЬ":
            result.append((name, value))
    return tuple(result)


def _images(card, url):
    photos = []
    for anchor in card.select(".woocommerce-product-gallery a[href]"):
        try:
            asset = urlsplit(urljoin(url, anchor["href"]))
        except ValueError:
            continue
        if (asset.scheme == "https" and asset.netloc in NETLOCS and not asset.query and not asset.fragment
                and asset.path.startswith("/wp-content/uploads/")
                and re.search(r"\.(?:jpe?g|png|webp|avif)$", asset.path, re.I)
                and not any(part in (".", "..") for part in unquote(asset.path).split("/"))
                and "\\" not in unquote(asset.path)):
            photos.append(asset.geturl())
    return tuple(dict.fromkeys(photos))


def parse_detail(html, *, source_url):
    url = checked_url(source_url, detail=True)
    dom = BeautifulSoup(html, "html.parser")
    cards = dom.select("body.single-product div.product.type-product[id^='product-']")
    canonical = dom.select('head link[rel~="canonical"][href]')
    if (len(cards) != 1 or len(canonical) != 1
            or _link(url, canonical[0]["href"], detail=True) != url):
        raise ValueError("STANKO_TECH_OWN_CARD_NOT_CONFIRMED")
    card = cards[0]
    product_id = SITE_ID.fullmatch(card["id"])
    if (not product_id or f"post-{product_id[1]}" not in card.get("class", ())
            or f"postid-{product_id[1]}" not in dom.body.get("class", ())):
        raise ValueError("STANKO_TECH_PRODUCT_ID_DISAGREES")
    product_id = product_id[1]
    summary = card.select_one(":scope > .summary")
    title = _text(summary.select_one("h1.product_title")) if summary else ""
    if not title:
        raise ValueError("STANKO_TECH_OWN_CARD_NOT_CONFIRMED")
    category = summary.select_one(".product_meta .posted_in a[href]")
    category_url = _link(url, category["href"]) if category else None
    manufacturer = summary.select_one(".pwb-single-product-brands a")
    short_description = _text(summary.select_one(".woocommerce-product-details__short-description"))
    model_head = title.split(",", 1)[0].strip()
    model = model_head if MODEL.fullmatch(model_head) else None
    stock = {_text(node).casefold() for node in summary.select("p.stock") if _text(node)}
    availability = STOCK.get(next(iter(stock))) if len(stock) == 1 else None
    return ReadOnlySupplierProduct(
        supplier=CODE, source_url=url, name=title, supplier_model=model, manufacturer_article=None,
        site_internal_id=product_id, availability=availability, price=_price(summary, product_id, url),
        description_text=_text(card.select_one(".woocommerce-tabs #tab-description")),
        technical_properties=_properties(card), source_images=_images(card, url),
        source_category=_text(category), source_category_url=category_url,
        raw_supplier_model=model, source_brand=_text(manufacturer),
        enrichment_evidence={"stable_id_basis": "own_woocommerce_post_id",
                             "raw_short_description": short_description or None},
    )
