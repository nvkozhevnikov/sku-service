"""CNC1 machine catalog. Parse only the own MetalCraft product card."""
import re
from collections import Counter
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from universal_supplier.commercial import (
    PriceExtraction, PriceSourceKind, PriceState, ReadOnlySupplierProduct,
)

CODE = "cnc1_metalcraft"
HOST = "cnc1.ru"
BASE = f"https://{HOST}"
ROOT = "/catalog/stanki/"
BRAND_PATH = "/company/brands/metalcraft/"
MIN_PAUSE = 2
MACHINE_FAMILIES = frozenset({
    "tokarnye_stanki", "frezernye_stanki", "elektroerozionnye_stanki",
    "lentochnopilnye_stanki", "shlifovalnye_stanki", "lazernye_stanki",
    "magnitnye_sverlilnye_stanki", "zatochnye_stanki", "stanki_dlya_snyatiya_faski",
    "markirovshchiki_lazernye_po_metallu",
})
MACHINE_NAME = re.compile(r"\b(?:станок|(?:токарный|токарно-револьверный) автомат|"
                          r"обрабатывающий центр|лазерный маркиратор|маркиратор лазерный)\b", re.I)
ACCESSORY_NAME = re.compile(r"^(?:оснастка|запчасть|патрон|цанга|щуп|насадка|сопло|фильтр|"
                            r"круг|тумба|люнет|датчик|комплект|лента|полотно|подставка|привод)\b", re.I)
PATH = re.compile(r"/catalog/stanki/(?:[a-z0-9_-]+/){0,5}")
MSL_SECTION = (ROOT + "tokarnye_stanki/tokarnye_avtomaty_shveytsarskogo_tipa_s_chpu/"
               "tokarnye_avtomaty_shveytsarskogo_tipa/")
BRAND = re.compile(r"\bMetalCraft\b", re.I)
MSL_NAME = re.compile(r"^Токарный автомат продольного точения MSL-\d+\b", re.I)
# The full execution code is printed in the last brackets of the own title:
# "... (VMC1160.F.11/15.10.20.T.D.P)". A dot is mandatory, so "(MetalCraft)" or
# a bare model is not a code. Every character is kept: ".", "/", "," are significant.
EXECUTION_CODE = re.compile(r"\(\s*([A-Z][A-Z0-9_-]{2,}\.[A-Z0-9.,/_+*-]+)\s*\)\s*$")
PROBES = {"TS27R": re.compile(r"\bTS27R\b", re.I), "OMP40": re.compile(r"\bOMP40\b", re.I)}
EXECUTION_LABELS = {
    "controller": ("Система ЧПУ", "Стойка и приводы"),
    "axis_count": ("Количество осей",),
    "spindle_taper": ("Конус шпинделя",),
    "spindle_speed": ("Макс. скорость вращения шпинделя, об/мин",),
}
SITE_ID = re.compile(r"[1-9][0-9]{0,11}")
MONEY = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?")
PRODUCT = 'div.catalog_detail[itemscope][itemtype$="/Product"]'
CARD_INFO = ".product-info"
LISTING = ".ajax_load"
SECTIONS = ".catalog_section_list"
STOCK = {
    "в наличии": "InStock", "в пути": "Incoming", "под заказ": "BackOrder",
    "временно отсутствует": "OutOfStock", "нет в наличии": "OutOfStock",
    "отсутствует на складе": "OutOfStock",
}


def checked_url(url, *, detail=False):
    parsed = urlsplit(url)
    if (url not in (BASE + parsed.path, BASE + ":443" + parsed.path)
            or not PATH.fullmatch(parsed.path)):
        raise ValueError("CNC1_INVALID_CATALOG_URL")
    segments = parsed.path[len(ROOT):].strip("/").split("/") if parsed.path != ROOT else []
    if segments and segments[0] not in MACHINE_FAMILIES:
        raise ValueError("CNC1_NOT_MACHINE_SECTION")
    if detail and len(segments) < 2:
        raise ValueError("CNC1_INVALID_DETAIL_URL")
    return url


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def _machine(name):
    return bool(MACHINE_NAME.search(name) and not ACCESSORY_NAME.search(name))


def _catalog_link(source_url, href, *, detail=False):
    target = urlsplit(urljoin(source_url, href))
    checked_url(target.geturl(), detail=detail)
    return BASE + target.path


def decode_catalog(source_url, body):
    """Return legal child sections, on-page candidates and a pagination warning."""
    checked_url(source_url)
    dom = BeautifulSoup(body, "html.parser")
    if dom.select_one(PRODUCT) or not dom.select_one("h1#pagetitle"):
        raise ValueError("CNC1_LISTING_NOT_RECOGNIZED")
    if not dom.select_one(f"{SECTIONS}, {LISTING}"):
        raise ValueError("CNC1_LISTING_STRUCTURE_MISSING")
    path = urlsplit(source_url).path
    children, products = set(), set()
    for link in dom.select(f"{SECTIONS} a.item_block_href[href]"):
        try:
            target = _catalog_link(source_url, link["href"])
        except ValueError:
            continue
        target_path = urlsplit(target).path
        if target_path != path and target_path.startswith(path):
            children.add(target)
    pagination_skipped = False
    for link in dom.select('a[rel~="next"][href], .module-pagination a[href], .ajax_load_btn[data-url]'):
        # CNC1 paginates via query URLs or AJAX. Keep only products already on
        # this page and ordinary category links; never enqueue a pager URL.
        if link.get("data-url"):
            pagination_skipped = True
            continue
        try:
            if _catalog_link(source_url, link.get("href") or source_url) != BASE + path:
                pagination_skipped = True
        except ValueError:
            pagination_skipped = True
    for link in dom.select(f"{LISTING} a.js-notice-block__title[href]"):
        # The catalog table can display only the model and code in the link
        # body. Its title carries the full name for each machine variant.
        title = link.get("title") or _text(link)
        brand_candidate = BRAND.search(title) or (path == MSL_SECTION and MSL_NAME.search(title))
        if not brand_candidate or not _machine(title):
            continue
        try:
            target = _catalog_link(source_url, link["href"], detail=True)
        except ValueError:
            continue
        if urlsplit(target).path != path and urlsplit(target).path.startswith(path):
            products.add(target)
    return sorted(children), [{"url": url, "discovery_evidence": "cnc1_metalcraft_machine_link"}
                              for url in sorted(products)], pagination_skipped


def _amount(raw):
    if raw and MONEY.fullmatch(raw):
        value = Decimal(raw)
        if value > 0:
            return value
    return None


def _price(info, identifier, source_url):
    groups = [group for group in info.select(".price_group")
              if _text(group.select_one(".price_name")).casefold() == "цена с ндс"]
    prices = [node for group in groups
              for node in group.select('.price[data-currency="RUB"][data-value]:not(.discount)')]
    previous = [node for group in groups
                for node in group.select('.price.discount[data-currency="RUB"][data-value]')]
    current = _amount(prices[0]["data-value"]) if len(prices) == 1 else None
    old = _amount(previous[0]["data-value"]) if len(previous) == 1 else None
    requested = any(_text(node).casefold() == "цена по запросу"
                    for node in info.select(".price_name, .price_value, .price, .price_group, .item-stock"))
    if current is not None and not requested:
        state, reason = PriceState.NUMERIC_PUBLIC, "explicit_vat"
    elif requested and not prices:
        state, reason = PriceState.PRICE_ON_REQUEST, "price_on_request"
    else:
        state, reason = (PriceState.AMBIGUOUS if prices else PriceState.MISSING), "unconfirmed_rub_gross"
        current = None
    return PriceExtraction(
        state, current, old if current is not None and old is not None and old > current else None,
        "RUB" if current is not None else None,
        ("Цена с НДС " + _text(prices[0])) if current is not None
        else "Цена по запросу" if state is PriceState.PRICE_ON_REQUEST else "",
        PriceSourceKind.PRODUCT_PRICE_DOM if current is not None else PriceSourceKind.NONE,
        ".product-info .price_group" if current is not None else None, (reason,),
        identifier, source_url, CARD_INFO,
        price_type_evidence={"classification": "unknown", "status": "NOT_STATED",
                             "vat_included": current is not None, "vat_basis": reason},
    )


def _images(card, source_url):
    images = {}
    for node in card.select('.product-detail-gallery link[itemprop="image"][href], '
                            '.product-detail-gallery a.detail-gallery-big__link[href]'):
        asset = urlsplit(urljoin(source_url, node["href"]))
        if (asset.scheme == "https" and asset.netloc in (HOST, HOST + ":443") and not asset.query
                and not asset.fragment and re.fullmatch(r"/upload/(?:[a-z0-9_-]+/)+[a-z0-9_.-]+\.(?:jpe?g|png|webp)", asset.path, re.I)):
            images.setdefault(asset.path.rsplit("/", 1)[-1], BASE + asset.path)
    return tuple(images.values())


def execution_code(title):
    """Manufacturer execution code from the own title, unchanged, or None.

    It is neither the seller code (``.product_code``) nor the site ID.
    """
    match = EXECUTION_CODE.search(title)
    return match.group(1) if match else None


def _execution_facts(title, properties):
    """Observed execution facts. An absent option stays absent, never "no"."""
    values = {}
    for label, value in properties:
        values.setdefault(label, []).append(value)
    facts = {}
    for field, labels in EXECUTION_LABELS.items():
        found = list(dict.fromkeys(value for label in labels for value in values.get(label, ())))
        if found:
            facts[field] = found
    probes = {}
    for probe, pattern in PROBES.items():
        stated = list(dict.fromkeys(value for label, found in values.items() if pattern.search(label)
                                    for value in found))
        in_title = bool(pattern.search(title))
        if stated or in_title:
            probes[probe] = {"in_title": in_title, "property_values": stated}
    if probes:
        facts["probes"] = probes
    return facts


def parse_detail(html, *, source_url):
    checked_url(source_url, detail=True)
    dom = BeautifulSoup(html, "html.parser")
    cards = dom.select(PRODUCT)
    heading = _text(dom.select_one("h1#pagetitle"))
    if len(cards) != 1 or not heading:
        raise ValueError("CNC1_OWN_CARD_NOT_RECOGNIZED")
    card = cards[0]
    infos = card.select(CARD_INFO)
    if len(infos) != 1:
        raise ValueError("CNC1_OWN_PRODUCT_INFO_MISSING")
    info = infos[0]
    ids = info.select('meta[itemprop="sku"][content]')
    identifier = ids[0]["content"] if len(ids) == 1 else ""
    urls = info.select(':scope > link[itemprop="url"][href]')
    identity = _catalog_link(source_url, urls[0]["href"], detail=True) if len(urls) == 1 else None
    if not SITE_ID.fullmatch(identifier) or identity != BASE + urlsplit(source_url).path:
        raise ValueError("CNC1_PRODUCT_ID_OR_URL_DISAGREES")
    brands = info.select(".brand_name a[href]")
    category = info.select_one('meta[itemprop="category"][content]')
    category_name = category["content"] if category else ""
    if (len(brands) != 1 or _text(brands[0]).casefold() != "metalcraft"
            or urljoin(BASE, brands[0]["href"]) not in {BASE + BRAND_PATH, BASE + ":443" + BRAND_PATH}
            or not category_name.startswith("Станки/") or not _machine(heading)):
        raise ValueError("CNC1_METALCRAFT_MACHINE_NOT_CONFIRMED")
    product_code = _text(info.select_one(".product_code .code"))
    properties = []
    for row in card.select(".properties-group__item[itemprop=additionalProperty]"):
        key, value = (_text(row.select_one(f'[itemprop="{field}"]')) for field in ("name", "value"))
        # Two different values of one property are both source facts.
        if key and value and (key, value) not in properties:
            properties.append((key, value))
    labels = Counter(key for key, _ in properties)
    conflicting = sorted(key for key, count in labels.items() if count > 1)
    models = [value for key, value in properties if key == "Модель"]
    model = models[0] if len(models) == 1 else None
    stock = _text(info.select_one(f'.quantity_block_wrapper[data-item-id="{identifier}"] .item-stock .value'))
    stock_label = re.split(r"\s*[(:]", stock.casefold(), maxsplit=1)[0]
    return ReadOnlySupplierProduct(
        supplier=CODE, source_url=source_url, name=heading, supplier_model=model,
        manufacturer_article=None, site_internal_id=identifier,
        availability=STOCK.get(stock_label), price=_price(info, identifier, source_url),
        description_text=_text(card.select_one("#desc")), technical_properties=tuple(properties),
        source_images=_images(info, source_url), source_category=category_name, source_brand="MetalCraft",
        raw_supplier_model=model, enrichment_evidence={"catalog_code": product_code or None,
                                                        "stock_label": stock or None,
                                                        "stable_id_basis": "own_product_microdata_sku",
                                                        "manufacturer_execution_code": execution_code(heading),
                                                        "execution_facts": _execution_facts(heading, properties),
                                                        "conflicting_properties": conflicting},
    )
