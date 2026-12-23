"""Read public ЮМЗ cards independently from related and comparison blocks."""
import re
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from universal_supplier.commercial import PriceExtraction, PriceSourceKind, PriceState, ReadOnlySupplierProduct

CODE = "yumz"
HOST = "yumz.group"
BASE = "https://" + HOST
ROOT = "/catalog-sitemap.xml"
MIN_PAUSE = 2
DETAIL = re.compile(r"https://yumz\.group/catalog/[a-z0-9-]{1,240}/")


def checked_url(url, *, detail=False):
    if (DETAIL.fullmatch(url) if detail else url == BASE + ROOT):
        return url
    raise ValueError("YUMZ_UNSAFE_URL")


def decode_catalog(source_url, body):
    checked_url(source_url)
    if len(body) > 8000000 or b"<!" in body.replace(b"<!--", b"") or b"\x00" in body:
        raise ValueError("YUMZ_UNSAFE_XML")
    root = ElementTree.fromstring(body)
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    urls = {}
    for entry in root.findall(ns + "url"):
        url = (entry.findtext(ns + "loc") or "").strip()
        if url != BASE + "/catalog/":
            urls[checked_url(url, detail=True)] = None
    if not urls or root.tag != ns + "urlset":
        raise ValueError("YUMZ_BAD_SITEMAP")
    return [], [{"url": u, "discovery_evidence": "yumz_catalog_sitemap"} for u in urls]


def text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def parse_detail(html, *, source_url):
    url = checked_url(source_url, detail=True)
    dom = BeautifulSoup(html, "html.parser")
    cards = dom.select("body.single-catalog main .page-right")
    ids = [c[7:] for c in dom.body.get("class", []) if re.fullmatch(r"postid-[1-9]\d{0,11}", c)] if dom.body else []
    if (len(cards) != 1 or len(ids) != 1 or
            [a.get("href") for a in dom.select('head link[rel~="canonical"]')] != [url]):
        raise ValueError("YUMZ_OWN_CARD_NOT_CONFIRMED")
    card = cards[0]
    title = text(card.select_one(".cart__info h1, .umz-ph26__info h1"))
    if not title:
        raise ValueError("YUMZ_EMPTY_TITLE")
    props = []
    for row in card.select("#specifications tr"):
        cells = [text(c) for c in row.find_all(["th", "td"], recursive=False)]
        if len(cells) == 2 and all(cells) and cells[0] != "Наименование модели":
            props.append(tuple(cells))
    # Some models have only a comparison. Require a unique exact own URL.
    if not props:
        headers = card.select("#comparison thead tr th")
        own = [i for i, cell in enumerate(headers) if cell.a and cell.a.get("href") == url]
        if len(own) == 1 and own[0] > 0:
            for row in card.select("#comparison tbody tr"):
                cells = row.find_all("td", recursive=False)
                if len(cells) == len(headers) and not row.select("[colspan], [rowspan]"):
                    key, value = text(cells[0]), text(cells[own[0]])
                    if key and value and value not in ("-", "—"):
                        props.append((key, value))
    photos = {}
    for node in card.select(".cart-top img[src], img.umz-ph26__photo[src], #photo img[src]"):
        src = node["src"]
        if re.fullmatch(r"https://yumz\.group/wp-content/uploads/\d{4}/\d{2}/[\w.-]+\.(?:webp|png|jpe?g)", src, re.I):
            photos[src] = None
    raw = text(card.select_one(".price_single, .umz-ph26__price"))
    request = raw.casefold().startswith("цена по запросу") and not re.search(r"\d", raw)
    state = PriceState.PRICE_ON_REQUEST if request else PriceState.AMBIGUOUS if raw else PriceState.MISSING
    price = PriceExtraction(state, None, None, None, raw, PriceSourceKind.NONE, None,
                            ("quote_only" if request else "no_confirmed_price",), ids[0], url, ".price_single")
    crumbs = dom.select("#breadcrumbs a")[2:] or card.select(".tag-links a[href]")
    category = crumbs[-1].get("href", "") if crumbs else ""
    current = text(card.select_one(".umz-modifications__current, span.umz-ph26__mod"))
    match = re.search(r"\(([^()]+)\)$", current)
    model = match[1] if match and match[1] in title else None
    if not model:
        match = re.search(r"(?<!\w)[А-ЯЁA-Z]{1,7}-?\d[\w./-]*", title.split("(")[0])
        model = match[0] if match else None
    if model:
        model = model.removesuffix(" с ЧПУ")
    else:
        first = text(card.select_one("#description .cart__item__description")).split(". ")[0]
        match = re.search(r"\b[А-ЯЁ]{2,5}-\d{2,4}(?: CNC)?\b", first)
        if match:
            model = match[0]
    variants = [a["href"] for a in card.select(".umz-modifications a[href], a.umz-ph26__mod[href]") if DETAIL.fullmatch(a["href"])]
    equipment = card.select_one("#equipment .cart__item__description")
    parts = [text(n) for n in equipment.select("p, li, h3, h4") if text(n)] if equipment else []
    stock = text(card.select_one(".umz-ph26__stock"))
    availability = {"В наличии": "InStock", "Нет в наличии": "OutOfStock"}.get(stock)
    return ReadOnlySupplierProduct(
        supplier=CODE, source_url=url, name=title, supplier_model=model, manufacturer_article=None,
        site_internal_id=ids[0], availability=availability, price=price,
        description_text=text(card.select_one("#description .cart__item__description"))
        or text(card.select_one(".cart__description:not(.price_single)")),
        technical_properties=tuple(props), source_images=tuple(photos),
        source_category=text(crumbs[-1]) if crumbs else "",
        source_category_url=category if re.fullmatch(r"https://yumz\.group/(?:[a-z0-9-]+/)+", category) else None,
        raw_supplier_model=model, source_brand="ЮМЗ",
        enrichment_evidence={"stable_id_basis": "wordpress_post_id", "variant": current,
                             "siblings": variants, "categories": [text(a) for a in crumbs],
                             "equipment": "\n".join(parts) or text(equipment)},
    )
