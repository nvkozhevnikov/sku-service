"""USS-Stanko pages that sell several own articles (product families).

One static USS page can sell several articles: a model matrix (Airstar
503/50 and 503/100), voltage versions (TU2506 CNC 220 V / 380 V) or a listing
of separate tools (pneumatic grinders). The single-card parser rejects such a
page. This module returns one product per own article instead.

Ownership rules (fail closed, never guess):
- Only tables before the "Рекомендуемые дополнительные принадлежности" block
  belong to the page. Accessories after it are sold on their own pages.
- A row whose name links to another page is owned by that page.
- A member needs its own article text, one price cell and one stock cell in
  the same row (column table) or the same column (label table).
- Identity is ``uss:<page path>#art<article>``: page-scoped, so the same
  article on two pages never collides, and never equal to a single-card ID.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urljoin, urlparse

from universal_supplier.commercial import ReadOnlySupplierProduct

from .ltt_uss_html import price_value, settle_currency, soup, source_evidence, source_model, text

FAMILY_FORMAT = "uss-family/v1"
_ACCESSORY_MARKER_RE = re.compile(r"^\s*(?:Рекомендуемые\s+)?дополнительные\s+принадлежности\s*:?\s*$", re.I)
_ARTICLE_LABEL_RE = re.compile(r"^(?:номер\s*арт\.?|артикул)(?:\s*\(([^)]{1,40})\))?\s*:?$", re.I)
_ARTICLE_VALUE_RE = re.compile(r"^([0-9][0-9 A-Za-z\-/.]{2,30}?)\s*(?:\(([^)]{1,40})\))?$")
_PRICE_LABEL_RE = re.compile(r"^цена", re.I)
_STOCK_LABEL_RE = re.compile(r"^наличие$", re.I)
_MODEL_LABEL_RE = re.compile(r"^модель$", re.I)
_DISCONTINUED_RE = re.compile(r"снят[оа]?\s+с\s+производства", re.I)
_TILE_RE = re.compile(r"^(?P<name>.+?)\s+Номер\s+арт\.\s*(?P<art>[0-9][0-9 A-Za-z]{2,20}?)\s*,?\s*"
                      r"(?P<label>цена[^:]{0,30}):\s*(?P<price>[0-9][0-9  ]*(?:[.,][0-9]{1,2})?\s*руб\.?|по\s+запросу)"
                      r"(?:\s+за\s+(?P<unit>[а-яё]{2,20}))?\s+Наличие:\s*(?P<stock>.+?)"
                      r"(?:\s+(?:В корзину|Заказать))?\s*$", re.I)
_OVERVIEW_NAMES = ("index.htm", "catalog.htm")


@dataclass(frozen=True)
class _Member:
    article: str
    qualifier: str
    model: str
    title: str
    price_label: str
    price_raw: str
    stock_raw: str
    properties: tuple[tuple[str, str], ...]


def _norm_article(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", value).upper()


def family_id(source_url: str) -> str | None:
    """The page identity; equal to the single-card ID of the same URL."""
    path = urlparse(source_url or "").path.lstrip("/")
    if path.endswith("index.htm"):
        path = path[: -len("index.htm")]
    path = path.rstrip("/")
    return f"uss:{path}" if path else None


def member_id(source_url: str, article: str) -> str | None:
    page = family_id(source_url)
    norm = _norm_article(article)
    return f"{page}#art{norm}" if page and norm else None


def is_member_id(value: str | None) -> bool:
    return bool(value) and value.startswith("uss:") and "#art" in value


def family_of(member: str) -> str:
    return member.split("#art", 1)[0]


def _cells(tr):
    return tr.find_all(["td", "th"], recursive=False)


def _rows(table):
    return [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]


def _stock(raw: str) -> str | None:
    wording = raw.lower()
    if _DISCONTINUED_RE.search(wording) or "нет" in wording:
        return "OutOfStock"
    if "заказ" in wording:
        return "PreOrder"
    if "в наличии" in wording or "склад" in wording:
        return "InStock"
    return None


def _split_article(value: str) -> tuple[str, str] | None:
    match = _ARTICLE_VALUE_RE.match(" ".join(value.split()))
    if not match:
        return None
    return match.group(1).strip(), (match.group(2) or "").strip()


def _foreign_link(cell, page_url: str) -> bool:
    page = urlparse(page_url).path
    for anchor in cell.find_all("a", href=True):
        href = anchor["href"]
        if href.startswith(("mailto:", "javascript:")):
            continue
        target = urlparse(urljoin(page_url, href)).path
        if target and target != page:
            return True
    return False


def _blank(value: str) -> bool:
    """An empty cell or a dash: the column has no product in this block."""
    return value.strip() in {"", "-", "\u2013", "\u2014"}


def _aligned(open_block: list[dict], values: list[str]) -> bool:
    """Every article column has its own cell and no cell stands without an article."""
    columns = {block["column"] for block in open_block}
    if any(index >= len(values) or _blank(values[index]) for index in columns):
        return False
    return all(_blank(value) for index, value in enumerate(values) if index not in columns)


def _label_table(table, title: str) -> list[_Member]:
    """Label column first: Модель / Номер арт. / Цена / Наличие rows."""
    members: list[dict] = []
    models: list[str] = []
    open_block: list[dict] = []
    article_rows = 0
    shared: list[tuple[str, str]] = []
    per_column: list[tuple[str, list[str]]] = []
    for tr in _rows(table):
        cells = _cells(tr)
        if len(cells) < 2:
            continue
        label = text(cells[0])
        values = [text(c) for c in cells[1:]]
        if _MODEL_LABEL_RE.match(label):
            models = values
            continue
        article_label = _ARTICLE_LABEL_RE.match(label)
        if article_label:
            open_block = []
            article_rows += 1
            for index, value in enumerate(values):
                if _blank(value):
                    # A narrower block under a wider header, or a dash: nothing is sold here.
                    continue
                split = _split_article(value)
                if split is None:
                    return []
                article, qualifier = split
                model = models[index] if len(models) == len(values) else (models[0] if len(models) == 1 else "")
                block = {"article": article, "qualifier": qualifier or (article_label.group(1) or "").strip(),
                         "model": model, "price_label": "", "price_raw": None, "stock_raw": None, "column": index}
                open_block.append(block)
                members.append(block)
            continue
        if open_block and _PRICE_LABEL_RE.match(label):
            if not _aligned(open_block, values):
                return []
            for block in open_block:
                block["price_label"], block["price_raw"] = label, values[block["column"]]
            continue
        if open_block and _STOCK_LABEL_RE.match(label):
            if not _aligned(open_block, values):
                return []
            for block in open_block:
                block["stock_raw"] = values[block["column"]]
            continue
        if not members or not label or not any(values):
            continue
        if label.lower().startswith(("цена", "наличие", "номер арт", "артикул")):
            continue
        width = max(len(models), max(b["column"] for b in members) + 1)
        if len(values) == 1:
            shared.append((label, values[0]))
        elif len(values) == width and article_rows == 1:
            # With several article blocks the specification columns cannot be
            # tied to a block column, so only shared values are kept.
            per_column.append((label, values))
    result = []
    for block in members:
        if block["price_raw"] is None or block["stock_raw"] is None:
            return []
        props = list(shared)
        props.extend((label, values[block["column"]]) for label, values in per_column)
        if block["model"]:
            props.insert(0, ("Модель", block["model"]))
        props.append(("Номер арт.", block["article"]))
        result.append(_Member(block["article"], block["qualifier"], block["model"], title,
                              block["price_label"], block["price_raw"], block["stock_raw"], tuple(props)))
    return result


def _column_table(table, page_url: str) -> list[_Member] | None:
    """Header row Наименование | Номер арт. | Цена | Наличие; one row per item."""
    rows = _rows(table)
    header = None
    for index, tr in enumerate(rows):
        values = [text(c) for c in _cells(tr)]
        art = [i for i, v in enumerate(values) if _ARTICLE_LABEL_RE.match(v)]
        price = [i for i, v in enumerate(values) if _PRICE_LABEL_RE.match(v)]
        stock = [i for i, v in enumerate(values) if _STOCK_LABEL_RE.match(v)]
        if len(art) == len(price) == len(stock) == 1:
            header = (index, art[0], price[0], stock[0], values)
            break
    if header is None:
        return None
    start, ai, pi, si, labels = header
    name_index = next((i for i, v in enumerate(labels) if v.lower() == "наименование"), 0)
    members = []
    for tr in rows[start + 1:]:
        cells = _cells(tr)
        if len(cells) != len(labels):
            continue
        values = [text(c) for c in cells]
        if not values[ai] or not values[name_index]:
            continue
        if _foreign_link(cells[name_index], page_url):
            continue
        split = _split_article(values[ai])
        if split is None:
            continue
        article, qualifier = split
        members.append(_Member(article, qualifier, "", values[name_index], labels[pi], values[pi], values[si],
                               (("Номер арт.", article),)))
    return members


def _tile_table(table, page_url: str) -> list[_Member] | None:
    """Accessory tiles: one cell = name, article, price, stock and one buy button."""
    cells = [c for tr in _rows(table) for c in _cells(tr)
             if c.find("a", attrs={"name": re.compile(r"^art")}) is not None]
    if not cells:
        return None
    members = []
    for cell in cells:
        if (len(cell.select('a[name^="art"]')) != 1 or len(cell.select("a.bnt_to_cart,a.bnt_zak")) != 1
                or len(cell.select("span.itemprice")) > 1 or _foreign_link(cell, page_url)):
            return None
        match = _TILE_RE.match(text(cell))
        if not match:
            return None
        # The full lead text: the bold part alone drops sizes and purpose.
        name = re.sub(r"\s+([,.;:])", r"\1", match.group("name")).strip(" ,.")
        article = match.group("art").strip()
        props = [("Номер арт.", article)]
        if match.group("unit"):
            # "600 руб. за упаковку": the unit is evidence, never arithmetic.
            props.append(("Цена указана за", match.group("unit")))
        members.append(_Member(article, "", "", name.strip(" ,"), match.group("label"), match.group("price"),
                               match.group("stock"), tuple(props)))
    return members


def _heading_before(table) -> str:
    node = table.find_previous(["h1", "h2"])
    return text(node) if node is not None and node.name == "h2" else ""


def _table_title(table) -> str:
    rows = _rows(table)
    if rows:
        cells = _cells(rows[0])
        if len(cells) == 1 and cells[0].get("colspan"):
            value = text(cells[0])
            if value and not value.lower().startswith(("основные", "технические")):
                return value
    return ""


def _heading_prefix(h1: str, models) -> str | None:
    """The heading words before the first model it names ("… Optimum" of "… Optimum MH50V / MH50G")."""
    positions = [h1.lower().find(m.lower().split()[0]) for m in models if m and m.split()]
    positions = [p for p in positions if p > 0]
    return h1[:min(positions)].strip(" ,/") if positions else None


def _model_name(h1: str, model: str, prefix: str | None) -> str:
    if not model:
        return h1.rstrip(" .")
    if prefix:
        return f"{prefix} {model}"
    return model if model.lower() in h1.lower() and len(h1) <= len(model) + 2 else f"{h1.rstrip(' .')} {model}"


def _is_accessory_marker(node) -> bool:
    if node.name == "div":
        return any(c.startswith("zag_dop") for c in node.get("class", [])) and bool(_ACCESSORY_MARKER_RE.match(text(node)))
    return node.name == "h3" and bool(_ACCESSORY_MARKER_RE.match(text(node)))


def family_members(source: str, source_url: str) -> list[_Member]:
    dom = soup(source)
    body = dom.find(id="div_body") or dom.find(id="div_print") or dom.body or dom
    # Headings after the accessory marker belong to the accessories, not to the page.
    h1s = []
    for node in body.find_all(["h1", "h3", "div"]):
        if _is_accessory_marker(node):
            break
        if node.name == "h1":
            h1s.append(node)
    if len(h1s) > 1:
        return []
    members: list[_Member] = []
    for node in body.find_all(["div", "table", "h3"]):
        if node.name in ("div", "h3"):
            if _is_accessory_marker(node):
                break
            continue
        if node.find("table"):
            continue
        if not node.select('a.bnt_to_cart,a.bnt_zak,a[name^="art"]'):
            continue
        column = _column_table(node, source_url)
        if column is not None:
            members.extend(column)
            continue
        tiles = _tile_table(node, source_url)
        if tiles is not None:
            members.extend(tiles)
            continue
        members.extend(_label_table(node, _table_title(node) or _heading_before(node)))
    unique: dict[str, _Member] = {}
    for member in members:
        unique.setdefault(_norm_article(member.article), member)
    return list(unique.values())


def parse_uss_stanko_family(source: str, *, source_url: str) -> tuple[ReadOnlySupplierProduct, ...]:
    """All own articles of one family page; empty when ownership is unproven."""
    from .uss_stanko import _brand_and_category, _canonical, _text, _H1_RE, _H1_ANY_RE

    url = _canonical(source, source_url)
    if family_id(url) is None or urlparse(url).path.rsplit("/", 1)[-1] in _OVERVIEW_NAMES:
        # Overview pages repeat items owned by their section pages.
        return ()
    h1 = _H1_RE.search(source) or _H1_ANY_RE.search(source)
    heading = _text(h1.group(1)) if h1 else ""
    members = family_members(source, url)
    if not members:
        return ()
    brand, category, category_url = _brand_and_category(url)
    prefix = _heading_prefix(heading, [m.model for m in members])
    products = []
    for member in members:
        identity = member_id(url, member.article)
        if identity is None:
            return ()
        base = (member.title or _model_name(heading, member.model, prefix)).rstrip(" .")
        name = f"{base} ({member.qualifier})" if member.qualifier and member.qualifier not in base else base
        if not name:
            return ()
        # The ruble sign may stand in the column label or in the price itself ("1 800 руб.").
        price = settle_currency(price_value(
            member.price_raw, identity=identity, url=url, path="uss-family:Цена",
            currency="RUB" if "руб" in member.price_label.lower() else None))
        model = member.model or source_model(name, member.properties)
        availability = _stock(member.stock_raw)
        diagnostics = ["uss_stanko_static_parser", "identity_is_page_path_plus_article", FAMILY_FORMAT]
        if availability is None:
            diagnostics.append("uss_family_availability_unknown")
        products.append(ReadOnlySupplierProduct(
            supplier="uss_stanko", source_url=url, name=name, supplier_model=model,
            manufacturer_article=member.article, site_internal_id=identity,
            availability=availability, price=price, diagnostics=tuple(diagnostics),
            description_text="", technical_properties=member.properties, source_images=(),
            source_category=category, source_category_url=category_url,
            raw_supplier_model=model, source_brand=brand,
            enrichment_evidence=source_evidence(name, category, member.properties, member.stock_raw, brand),
        ))
    return tuple(products)
