"""Read the public Delta-Tehno sitemap and own product cards."""
import json
import re
from dataclasses import replace
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from sterbrust_matching.normalization import normalize_brand
from universal_supplier.commercial import (
    PriceExtraction, PriceSourceKind, PriceState, ReadOnlySupplierProduct, parse_rub_money,
)
from universal_supplier.price_semantics import typed_extraction

CODE = "delta_tehno"
HOST = "delta-tehno.ru"
BASE = "https://" + HOST
ROOT = "/sitemap.xml"
CATALOG = "/sitemap-iblock-7.xml"
MIN_PAUSE = 2
REGION = "Ростов-на-Дону"
LIQUIDATION = "/catalog/likvidatsiya/"
DETAIL = re.compile(r"https://delta-tehno\.ru/product/[A-Za-z0-9_.-]+\.html")
CATEGORY = re.compile(r"https://delta-tehno\.ru/catalog/(?:[A-Za-z0-9_.-]+/)+")
SITE_ID = re.compile(r"[1-9][0-9]{0,11}")
IMAGE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)$", re.I)
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"

SERVICE_BLOCK_LEFT = "DELTA_DEBUG_BLOCK_NOT_REMOVED"
# <html>: a refused robots.txt must not read as an empty, all-allowing file.
REFUSED_BODY = f"<html><!-- {SERVICE_BLOCK_LEFT} --></html>".encode()
# The length limit keeps the search linear on a broken page; the rest check still covers a longer tag.
PRE_TAG = re.compile(rb"<(/?)pre\b[^>]{0,300}>", re.I)
SERVICE_HEAD = re.compile(rb"(?:\s++|\xef\xbb\xbf|&nbsp;|\xc2\xa0|<[^<>]{0,300}>){0,20}+array\s*(?:\(\d+\)\s*)?[({]", re.I)
QUOTE = rb"(?:[\"']|&quot;|&#0?39;)"
SERVICE_REST = re.compile(
    rb"=(?:>|&gt;)\s*Array\b"
    rb"|\[" + QUOTE + rb"?~?[A-Z][A-Z0-9_]*" + QUOTE + rb"?\]\s*=(?:>|&gt;)"
    rb"|" + QUOTE + rb"~?[A-Z][A-Z0-9_]{2,}" + QUOTE + rb"\s*=(?:>|&gt;)"
    rb"|\b[Aa]rray\s*\(\s*\[[^\]\n]{1,80}\]\s*=(?:>|&gt;)"
    rb"|\b[Aa]rray(?:\s++|<[^<>]{0,80}>){0,5}+\((?:size=)?\d+\)")

# The site prints its own words; normalize_availability() knows only schema.org tokens.
AVAILABILITY = {
    "instock": "InStock", "preorder": "PreOrder", "outofstock": "OutOfStock", "soldout": "OutOfStock",
    "backorder": "BackOrder", "discontinued": "Discontinued",
}
ON_REQUEST = re.compile(r"(?:цен[аы]\s+)?по\s+запросу|уточн\w+\s+цен\w+|цен\w+\s+уточн\w+", re.I)
DELIVERY_MASS = re.compile(r"Вес,\s*кг:\s*(\d+(?:[.,]\d+)?)")
TEXT_MASS = re.compile(r"\b(?:вес|масса)\s*:\s*(\d+(?:[.,]\d+)?)\s*кг\b", re.I)


def checked_url(url, *, detail=False):
    if isinstance(url, str) and len(url) <= 1500 and (
            DETAIL.fullmatch(url) if detail else url in (BASE + ROOT, BASE + CATALOG)):
        return url
    raise ValueError("DELTA_UNSAFE_URL")


def strip_service_block(body):
    """Cut the markup that is not a part of the card.

    It is a <pre> that starts with "Array (". Its text is not fully escaped, so
    tags are counted and the rest of the page is checked: a page with a trace
    of the block is refused and never stored.
    """
    kept, start, position, cut = [], 0, 0, False
    while tag := PRE_TAG.search(body, position):
        position = tag.end()
        if tag[1] or not SERVICE_HEAD.match(body, position):
            continue
        depth = 1
        while depth:
            inner = PRE_TAG.search(body, position)
            if inner is None:
                raise ValueError(SERVICE_BLOCK_LEFT)
            depth += -1 if inner[1] else 1
            position = inner.end()
        kept.append(body[start:tag.start()])
        start, cut = position, True
    rest = body[start:]
    # A </pre> without its pair after the cut means that the block ended later.
    depth = 0
    for tag in PRE_TAG.finditer(rest) if cut else ():
        depth += -1 if tag[1] else 1
        if depth < 0:
            raise ValueError(SERVICE_BLOCK_LEFT)
    public = b"".join((*kept, rest))
    if SERVICE_REST.search(public) or b"\x00" in public:
        raise ValueError(SERVICE_BLOCK_LEFT)
    return public


def public_body(body):
    """Response body that may be stored; a refused page leaves only its reason."""
    try:
        return strip_service_block(body)
    except ValueError:
        return REFUSED_BODY


def decode_catalog(source_url, body):
    checked_url(source_url)
    upper = body.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper or b"\x00" in body:
        raise ValueError("DELTA_UNSAFE_XML")
    if body == REFUSED_BODY:
        raise ValueError(SERVICE_BLOCK_LEFT)
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as error:
        raise ValueError("DELTA_BAD_SITEMAP") from error
    if source_url == BASE + ROOT:
        maps = [(n.text or "").strip() for n in root.findall(f"{SITEMAP_NS}sitemap/{SITEMAP_NS}loc")]
        if root.tag != SITEMAP_NS + "sitemapindex" or BASE + CATALOG not in maps:
            raise ValueError("DELTA_BAD_SITEMAP")
        return [BASE + CATALOG], []  # The other maps hold service pages and the journal.
    locations = [(n.text or "").strip() for n in root.findall(f"{SITEMAP_NS}url/{SITEMAP_NS}loc")]
    products = [u for u in dict.fromkeys(locations) if len(u) <= 1500 and DETAIL.fullmatch(u)]
    if root.tag != SITEMAP_NS + "urlset" or not products:
        raise ValueError("DELTA_BAD_SITEMAP")
    return [], [{"url": u, "discovery_evidence": "delta_tehno_sitemap"} for u in products]


def _text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node is not None else ""


def _plain(value):
    return " ".join(str(value or "").replace("\u2010", "-").replace("\u2011", "-").split())


def _records(value):
    if isinstance(value, list):
        for item in value:
            yield from _records(item)
    elif isinstance(value, dict):
        yield from _records(value.get("@graph"))
        kind = value.get("@type")
        if "Product" in (kind if isinstance(kind, list) else [kind]):
            yield value


def _own_json_ld(dom, title):
    """The only Product object, or the only one with the name of this card."""
    products = []
    for script in dom.select('script[type="application/ld+json"]'):
        try:
            products += _records(json.loads(script.string or "", strict=False))
        except (ValueError, RecursionError):
            continue
    if len(products) != 1:
        products = [p for p in products if _plain(p.get("name")) == title]
    return products[0] if len(products) == 1 else {}


def _own_id(top):
    ids = []
    for kind in ("compare-input", "fav-input"):
        found = {n.get("data-item-id", "") for n in top.select(f"input.{kind}")
                 if n.find_parent(class_="catalog-item__top") is None}
        if len(found) != 1:
            return None
        ids += found
    return ids[0] if ids[0] == ids[1] and SITE_ID.fullmatch(ids[0]) else None


def _rub(value):
    """A JSON-LD amount: a plain number, an empty string means no price."""
    try:
        return parse_rub_money(f"{value} RUB")
    except (TypeError, ValueError):
        return None


def _offers(json_ld):
    offers = json_ld.get("offers")
    return [o for o in (offers if isinstance(offers, list) else [offers]) if isinstance(o, dict)]


def _price(top, json_ld, identity, url):
    blocks = [n for n in top.select(".element-top__price-block") if n.find_parent(class_="catalog-item__top") is None]
    offers = _offers(json_ld)
    stated = {amount for o in offers if str(o.get("priceCurrency") or "RUB").upper() in ("RUB", "RUR")
              for key in ("price", "lowPrice", "highPrice") if (amount := _rub(o.get(key))) is not None}
    choice = [n for n in top.select("select") if len(n.select("option")) > 1]
    radios = {}
    for n in top.select('input[type="radio"]'):
        radios[n.get("name")] = radios.get(n.get("name"), 0) + 1

    def result(state, reason, raw="", amount=None, old=None, label="", **evidence):
        numeric = state is PriceState.NUMERIC_PUBLIC
        value = PriceExtraction(
            state, amount if numeric else None, old if numeric else None, "RUB" if numeric else None, raw,
            PriceSourceKind.PRODUCT_PRICE_DOM if raw else PriceSourceKind.NONE,
            ".price-current.rub" if numeric else None, tuple(reason), identity, url, ".element-top__price-block")
        value = typed_extraction(value, label, source_path=".element-top__price-block")
        return replace(value, price_type_evidence={**value.price_type_evidence, **evidence})

    if not blocks:
        return result(PriceState.MISSING, ("price_block_missing",)), None
    prices = [n for block in blocks for n in block.select(".price-current")]
    dollars = next((_text(n) for n in prices if "usd" in n.get("class", ())), None)
    roubles = list(dict.fromkeys(_text(n) for n in prices if "usd" not in n.get("class", ()) and _text(n)))
    raw = " | ".join(roubles)
    label = " ".join(_text(n) for block in blocks for n in block.select(".el-price-block__prices"))
    if dollars:
        label = label.replace(dollars, " ")
    evidence = {"vat": label if re.search(r"\bНДС\b", label) else "unknown"}
    if re.search(r"\bдо\s+\d{1,2}\.\d{1,2}\b|\b\d{1,2}\.\d{1,2}\.\d{2,4}\b|\bакци", label, re.I):
        evidence["promotion"] = label
    amounts = {amount for text in roubles if (amount := parse_rub_money(text)) is not None}
    if len(blocks) > 1 or len(roubles) > 1 or len(stated) > 1 or choice or max(radios.values(), default=0) > 1:
        return result(PriceState.AMBIGUOUS, ("multi_variant",), raw, label=label,
                      json_ld_prices=sorted(map(str, stated)), **evidence), dollars
    if not raw:
        return result(PriceState.MISSING, ("price_text_missing",), label=label, **evidence), dollars
    if re.match(r"от\b", raw, re.I):
        return result(PriceState.AMBIGUOUS, ("price_from",), raw, label=label, **evidence), dollars
    amount = next(iter(amounts), None)
    json_ld_price = next(iter(stated), None)
    if amount is None and (re.search(r"\d", raw) or not ON_REQUEST.search(raw)):
        return result(PriceState.PARSE_ERROR, ("price_text_not_recognized",), raw, label=label, **evidence), dollars
    if json_ld_price is not None and json_ld_price != (amount or 0):
        return result(PriceState.AMBIGUOUS, ("price_dom_jsonld_conflict",), raw, label=label,
                      dom_price=raw, json_ld_prices=[str(json_ld_price)], **evidence), dollars
    if amount is None:
        return result(PriceState.PRICE_ON_REQUEST, ("request_marker",), raw, label=label, **evidence), dollars
    if amount == 0:
        return result(PriceState.ZERO_INVALID, ("zero_price",), raw, label=label, **evidence), dollars
    crossed = {_text(n) for n in blocks[0].select(".price-old")} - {""}
    old = parse_rub_money(next(iter(crossed))) if len(crossed) == 1 else None
    reasons = ["public_rub_price"]
    if crossed and (old is None or old < amount):
        old = None
        reasons.append("old_price_conflict")
        evidence["old_price_raw"] = " | ".join(sorted(crossed))
    return result(PriceState.NUMERIC_PUBLIC, reasons, raw, amount, old, label=label, **evidence), dollars


def _availability(json_ld):
    values = {str(o.get("availability") or "").strip() for o in _offers(json_ld)} - {""}
    raw = " | ".join(sorted(values))
    token = re.sub(r"[\s-]+", "", raw).casefold()
    return AVAILABILITY.get(re.sub(r"^https?://(?:www\.)?schema\.org/", "", token)), raw


def _asset(url, href):
    """A public file of this site. Nothing is downloaded, only the address is kept."""
    try:
        target = urljoin(url, (href or "").strip())
        parsed = urlsplit(target)
    except ValueError:
        return None
    path = unquote(parsed.path)
    if (parsed.scheme != "https" or parsed.netloc != HOST or parsed.query or parsed.fragment
            or not path.startswith("/upload/") or "\\" in path or {".", ".."} & set(path.split("/"))):
        return None
    return target


def _videos(card):
    found = [n.get("data-src") for n in card.select(".element-top__slider a[data-fancybox][data-src]")]
    found += [n.get("src") for n in card.select("iframe[src]")]
    return [u for u in dict.fromkeys(filter(None, found)) if u.startswith("https://")]


def _description(card):
    node = card.select_one("#tab-desc")
    if node is None:
        return ""
    for hidden in node.select("script, style, pre, iframe, noscript, template, [hidden], [style]"):
        style = re.sub(r"\s+", "", hidden.get("style") or "").casefold() if hidden.attrs else ""
        if hidden.name in ("script", "style", "pre", "iframe", "noscript", "template") or hidden.has_attr("hidden") \
                or "display:none" in style or "visibility:hidden" in style:
            hidden.extract()
    return _text(node)


def ean_checksum_ok(value):
    """GS1 check digit of GTIN-8, 12, 13 and 14."""
    if not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", value):
        return False
    digits = [int(c) for c in reversed(value)]
    return (sum(digits[1::2]) * 3 + sum(digits[::2])) % 10 == 0


def _number(value):
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)(?:\s*кг)?", value or "")
    return float(match[1].replace(",", ".")) if match else None


def _masses(card, one, json_ld):
    """Every stated mass stays apart: the site gives different numbers for one machine."""
    delivery = DELIVERY_MASS.search(_text(card.select_one(".dimensions-grid")))
    stated = TEXT_MASS.search(_plain(BeautifulSoup(str(json_ld.get("description") or ""), "html.parser").get_text(" ")))
    return {k: v for k, v in {
        "gross_property": one("Вес (брутто), кг"), "net_property": one("Вес (нетто), кг"),
        "delivery_block": delivery and delivery[1], "json_ld_description": stated and stated[1],
    }.items() if v}


def parse_detail(html, *, source_url):
    url = checked_url(source_url, detail=True)
    if SERVICE_BLOCK_LEFT in html:
        raise ValueError(SERVICE_BLOCK_LEFT)
    # The collector stores only a clean body; the mirror check reads a fresh one.
    dom = BeautifulSoup(strip_service_block(html.encode()).decode(), "html.parser")
    cards = dom.select(".catalog-element")
    tops = cards[0].select(".catalog-element__top") if len(cards) == 1 else []
    heading = cards[0].select_one("h1") if tops else None
    title = _plain(_text(heading))
    own_id = _own_id(tops[0]) if len(tops) == 1 else None
    if (not title or own_id is None
            or [n.get("href") for n in dom.select('link[rel~="canonical"]')] != [url]):
        raise ValueError("DELTA_OWN_CARD_NOT_CONFIRMED")
    regions = [_plain(_text(n)) for n in dom.select("#headerCitySelect p")]
    if regions != [REGION]:
        raise ValueError("DELTA_REGION_MISMATCH")
    card, top = cards[0], tops[0]
    json_ld = _own_json_ld(dom, title)
    diagnostics = [] if json_ld else ["json_ld_product_missing"]

    properties = []
    for row in card.select(".tab-content__char-item"):
        name, value = _text(row.select_one("p")), _text(row.select_one("span"))
        if name and value:
            properties.append((name, value))
    properties = tuple(properties)

    def one(name, conflict=None):
        values = list(dict.fromkeys(v for n, v in properties if n == name))
        if len(values) > 1 and conflict:
            diagnostics.append(conflict)
        return values[0] if len(values) == 1 else None

    article, listed = _text(top.select_one(".element-article b")), one("Артикул", "article_conflict")
    if article and listed and article != listed:
        diagnostics.append("article_conflict")
    model = one("Модель", "model_conflict")
    if model is None and "model_conflict" not in diagnostics:
        diagnostics.append("model_missing")
    brand = one("Производитель", "brand_conflict")
    named = json_ld.get("brand")
    named = _plain(named.get("name") if isinstance(named, dict) else named)
    if brand and named and normalize_brand(brand) != normalize_brand(named):
        diagnostics.append("brand_conflict")
    ean = one("Код EAN", "ean_conflict")
    ean_ok = ean_checksum_ok(ean) if ean else None
    if ean_ok is False:
        diagnostics.append("ean_checksum_invalid")
    own_codes = {article, listed, ean} - {None, ""}
    if any(value in own_codes for name, value in properties if name not in ("Артикул", "Код EAN")):
        diagnostics.append("property_equals_article")
    masses = _masses(card, one, json_ld)
    if len({number for v in masses.values() if (number := _number(v)) is not None}) > 1:
        diagnostics.append("mass_conflict")

    crumbs = []
    for node in dom.select(".bx-breadcrumb a[href]"):
        target = urljoin(url, node["href"])
        if CATEGORY.fullmatch(target) and _text(node):
            crumbs.append((_text(node), target))
    if not crumbs:
        diagnostics.append("breadcrumbs_missing")
    price, dollars = _price(top, json_ld, own_id, url)
    diagnostics += [d for d in price.diagnostics if d in ("multi_variant", "price_from", "old_price_conflict",
                                                          "price_dom_jsonld_conflict")]
    availability, availability_raw = _availability(json_ld)
    photos = [_asset(url, n.get("href")) for n in card.select(".element-top__slider a[data-fancybox=gallery]")]
    documents = []
    for node in card.select(".documents-item[href]"):
        if target := _asset(url, node["href"]):
            documents.append((_text(node.select_one("p")) or _text(node), target))
    videos = _videos(card)
    diagnostics = tuple(dict.fromkeys(diagnostics))
    return ReadOnlySupplierProduct(
        supplier=CODE, source_url=url, name=title, supplier_model=model, manufacturer_article=None,
        site_internal_id=own_id, availability=availability, price=price, diagnostics=diagnostics,
        description_text=_description(card), technical_properties=properties,
        source_images=tuple(dict.fromkeys(p for p in photos if p and IMAGE.search(urlsplit(p).path))),
        source_category=crumbs[-1][0] if crumbs else "", source_category_url=crumbs[-1][1] if crumbs else None,
        raw_supplier_model=model, source_brand=brand or "", source_documents=tuple(dict.fromkeys(documents)),
        enrichment_evidence={
            "stable_id_basis": "bitrix_element_id_public", "raw_h1": heading.get_text().strip(),
            "supplier_article": article or listed, "listed_article": listed, "brand_json_ld": named or None,
            "country": one("Страна производства"), "ean": ean, "ean_checksum_ok": ean_ok,
            "categories": [{"name": name, "url": target} for name, target in crumbs],
            "liquidation": bool(crumbs) and urlsplit(crumbs[0][1]).path.startswith(LIQUIDATION),
            "region_label": regions[0], "availability_raw": availability_raw or None,
            "alt_price_usd_raw": dollars or None, "videos": videos, "masses_kg_raw": masses,
            "diagnostics": list(diagnostics),
        },
    )
