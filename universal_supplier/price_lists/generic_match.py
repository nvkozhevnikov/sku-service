"""Join rows of a generic price list with the site catalog snapshot (ТЗ V2 step 4).

Pure functions over in-memory data.  Exact match of normalized text keys, conditions joined by AND;
a similar name is never a reason to update.  Inactive cards count when checking for duplicates.
A target is chosen with ``merge.resolve_target`` (product / offer / parent with offers), so an offer is
never replaced by its parent.  Nothing here reads the network or writes to the site.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .catalog import OFFER_IBLOCK, PRODUCT_IBLOCK, CatalogItem, CatalogSnapshot, index_by_value
from .fx import FxRate, convert, round_price
from .generic import GenericProfile
from .merge import CONFLICT, PARENT_WITH_OFFERS, SiteItem, resolve_target
from .parse import AMBIGUOUS, INVALID, NO_PRICE as PRICE_NONE, VALID, ZERO_PRICE
from .recipe import GRow, KEY_FIELD, NAME_FIELD, PRICE_FIELD, normalize_key

UPDATE = "UPDATE"
NO_CHANGE = "NO_CHANGE"
NOT_FOUND = "NOT_FOUND"
REVIEW = "REVIEW"
NO_PRICE = "NO_PRICE"
NOT_IN_PRICE = "NOT_IN_PRICE"

STATUS_LABELS = {
    UPDATE: "Обновить цену", NO_CHANGE: "Без изменений", NOT_FOUND: "Не найдено на сайте", REVIEW: "На проверку",
    NO_PRICE: "Не обновляем (нет цены)", NOT_IN_PRICE: "Нет в прайсе",
}
# Groups shown on step 5: «Сопоставлено / Не найдено / На проверку / Не обновляем».
STATUS_GROUPS = {"matched": (UPDATE, NO_CHANGE), "not_found": (NOT_FOUND,), "review": (REVIEW,), "skipped": (NO_PRICE,),
                 "not_in_price": (NOT_IN_PRICE,)}

REASON_LABELS = {
    "DUPLICATE_KEY_DIFFERENT": "код повторяется в прайсе с разными названием или ценой",
    "KEY_EMPTY": "пустой код в строке с ценой",
    "SITE_KEY_NOT_UNIQUE": "на сайте несколько карточек с этим кодом",
    "TARGET_PARENT_HAS_OFFERS": "у товара есть ТП, но нет ТП с этим кодом",
    "CONTROL_MISMATCH": "контрольное поле на сайте другое",
    "LINK_BROKEN": "связь в SKU указывает на карточку, которой нет в снимке сайта или она неактивна",
    "NOT_FOUND_ON_SITE": "на сайте такого кода нет",
    "SITE_PRICE_EMPTY": "на сайте нет цены",
    "NO_PRICE": "в прайсе нет цены", "ZERO_PRICE": "в прайсе цена 0",
    "AMBIGUOUS_PRICE_FORMAT": "неоднозначный формат цены", "INVALID_PRICE": "неверная цена",
    "NO_SNAPSHOT": "снимок сайта недоступен",
}
WARNING_LABELS = {
    "ARTICLE_WAS_NUMBER": "артикул был числом в ячейке (ведущие нули могли потеряться)",
    "HIDDEN_ROW": "строка скрыта в прайсе",
    "TARGET_INACTIVE": "карточка на сайте неактивна",
    "PARENT_PRICE_UNCHANGED": "цель — ТП; цена родителя не меняется",
    "PRICE_JUMP": "скачок цены",
    "ZERO_PRICE": "цена 0 в прайсе",
    "DUPLICATE_SAME_DATA": "код повторяется с теми же данными; взята первая строка",
    "LINKED_IN_SKU": "карточка выбрана по связи, сохранённой в SKU",
}


@dataclass
class MatchedRow:
    row: GRow
    status: str = ""
    target: CatalogItem | None = None
    parent: CatalogItem | None = None
    candidates: list[CatalogItem] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    duplicate_rows: list[str] = field(default_factory=list)
    control_value: str = ""
    price_source: Decimal | None = None
    price_exact: Decimal | None = None
    price_rub: Decimal | None = None
    site_price: Decimal | None = None
    site_currency: str | None = None
    change_ratio: Decimal | None = None
    linked: bool = False

    @property
    def key(self) -> str:
        return self.row.key

    @property
    def in_import_file(self) -> bool:
        return self.status == UPDATE and self.target is not None and self.price_rub is not None and self.price_rub > 0


@dataclass
class MatchResult:
    rows: list[MatchedRow]
    not_in_price: list[CatalogItem]
    blockers: list[tuple[str, str]]
    warnings: list[tuple[str, str]]
    counters: dict
    scanned_properties: dict  # property id -> index size (for the report)


def field_key(row: GRow, name: str) -> str:
    if name == KEY_FIELD:
        return row.key
    value = row.values.get(name)
    return normalize_key(value) if isinstance(value, str) else normalize_key(row.source.get(name, ""))


def _site_item(item: CatalogItem, article: str) -> SiteItem:
    return SiteItem(item.kind, item.id, article, name=item.name, parent_id=item.parent_id, xml_id=item.xml_id,
                    active=item.active, has_offers=item.has_offers)


def _iblock(kind: str) -> int:
    return PRODUCT_IBLOCK if kind == "product" else OFFER_IBLOCK


def _kinds(scope: str) -> tuple[str, ...]:
    return {"product": ("product",), "offer": ("offer",), "both": ("product", "offer")}[scope]


class Matcher:
    def __init__(self, snapshot: CatalogSnapshot, profile: GenericProfile):
        self.snapshot, self.profile = snapshot, profile
        self.match = profile.match
        self._indexes: dict[int, dict[str, list[CatalogItem]]] = {}
        brand = self.match.get("brand")
        self._brand = (int(brand["property_id"]), str(brand["value"]).strip()) if brand else None

    def index(self, property_id: int) -> dict[str, list[CatalogItem]]:
        if property_id not in self._indexes:
            self._indexes[property_id] = index_by_value(self.snapshot.items, property_id)
        return self._indexes[property_id]

    def in_scope(self, item: CatalogItem) -> bool:
        if item.kind not in _kinds(self.match["scope"]):
            return False
        if self._brand is None:
            return True
        return self._brand[1] in self.snapshot.brand_of(item, self._brand[0])

    def candidates(self, row: GRow) -> list[CatalogItem]:
        found: list[CatalogItem] = []
        for kind in _kinds(self.match["scope"]):
            conditions = [c for c in self.match["conditions"] if c["iblock"] == _iblock(kind)]
            if not conditions:
                continue
            sets = []
            for cond in conditions:
                value = field_key(row, cond["field"])
                if not value:
                    sets = []
                    break
                sets.append({(i.kind, i.id): i for i in self.index(int(cond["property_id"])).get(value, ()) if i.kind == kind})
            if not sets:
                continue
            common = set(sets[0])
            for other in sets[1:]:
                common &= set(other)
            found.extend(sets[0][k] for k in sorted(common) if self.in_scope(sets[0][k]))
        return found


def _price_signature(row: GRow) -> tuple:
    price = row.values.get(PRICE_FIELD)
    return (row.source.get(NAME_FIELD, ""), getattr(price, "state", None), getattr(price, "value", None))


def split_duplicates(rows: list[GRow]) -> tuple[list[MatchedRow], list[tuple[GRow, str]]]:
    """One MatchedRow per source row.  A repeated key with different name or price puts EVERY such row
    «На проверку» (it can be two different machines under one code); an identical repeat is dropped with a note."""
    groups: dict[str, list[GRow]] = {}
    for row in rows:
        if row.key:
            groups.setdefault(row.key, []).append(row)
    matched: list[MatchedRow] = []
    dropped: list[tuple[GRow, str]] = []
    for row in rows:
        item = MatchedRow(row, warnings=list(row.warnings))
        group = groups.get(row.key, []) if row.key else []
        if len(group) > 1:
            if len({_price_signature(r) for r in group}) == 1:
                if row is not group[0]:
                    dropped.append((row, "DUPLICATE_SAME_DATA"))
                    continue
                item.warnings.append("DUPLICATE_SAME_DATA")
            else:
                item.status = REVIEW
                item.reasons.append("DUPLICATE_KEY_DIFFERENT")
                item.duplicate_rows = [f"{r.sheet}:{r.row}" for r in group]
        matched.append(item)
    return matched, dropped


def identify(rows: list[GRow], snapshot: CatalogSnapshot, profile: GenericProfile, links: dict[str, dict]) -> tuple[list[MatchedRow], list[tuple[GRow, str]], Matcher]:
    matcher = Matcher(snapshot, profile)
    matched, dropped = split_duplicates(rows)
    control = profile.match.get("control")
    for item in matched:
        row = item.row
        if not row.key:
            item.status = REVIEW
            item.reasons.append("KEY_EMPTY")
            continue
        link = links.get(row.key)
        if link:
            target = snapshot.by_id(link["target_kind"], int(link["target_id"]))
            if target is None or not target.active:
                if item.status != REVIEW:
                    item.status = REVIEW
                item.reasons.append("LINK_BROKEN")
                continue
            item.candidates, item.linked = [target], True
            item.warnings.append("LINKED_IN_SKU")
        else:
            item.candidates = matcher.candidates(row)
        if not item.candidates:
            item.reasons.append("NOT_FOUND_ON_SITE")
            if item.status != REVIEW:
                item.status = NOT_FOUND
            continue
        override, site_target, reason = resolve_target([_site_item(c, row.key) for c in item.candidates])
        if override == CONFLICT:
            item.reasons.append("SITE_KEY_NOT_UNIQUE")
            item.status = REVIEW
            continue
        if override == PARENT_WITH_OFFERS:
            item.reasons.append("TARGET_PARENT_HAS_OFFERS")
            item.status = REVIEW
            continue
        target = snapshot.by_id(site_target.kind, site_target.id)
        item.target = target
        if site_target.kind == "offer" and site_target.parent_id is not None:
            item.parent = snapshot.by_id("product", site_target.parent_id)
        if reason:
            item.warnings.append(reason)
        if not target.active:
            item.warnings.append("TARGET_INACTIVE")
        if control and control["field"] in profile.parse["fields"]:
            wanted = field_key(row, control["field"])
            have = [normalize_key(v) for v in target.values(int(control["property_id"]))]
            if wanted and have and wanted not in have:
                item.status = REVIEW
                item.reasons.append("CONTROL_MISMATCH")
                item.control_value = ", ".join(target.values(int(control["property_id"])))
    return matched, dropped, matcher


def target_ids(rows: list[MatchedRow]) -> list[int]:
    return sorted({m.target.id for m in rows if m.target is not None and m.status != REVIEW})


def apply_prices(rows: list[MatchedRow], site_prices: dict[int, tuple[Decimal | None, str | None]], rate: FxRate | None,
                 profile: GenericProfile) -> list[tuple[str, str]]:
    """Statuses by price for rows that have a single target.  Returns run-level blockers."""
    step = Decimal(str(profile.price.get("rounding_step", "1")))
    min_change, jump = profile.decimal("min_change_ratio"), profile.decimal("jump_ratio")
    blockers: list[tuple[str, str]] = []
    currency = profile.currency
    for item in rows:
        price = item.row.values.get(PRICE_FIELD)
        if price is not None and price.state == VALID:
            item.price_source = price.value
            if currency == "RUB":
                item.price_exact = price.value
            elif rate is not None:
                item.price_exact = convert(price.value, rate)
            if item.price_exact is not None:
                item.price_rub = round_price(item.price_exact, step)
        if item.status in (REVIEW, NOT_FOUND) or item.target is None:
            continue
        site_price, site_currency = site_prices.get(item.target.id, (None, None))
        item.site_price, item.site_currency = site_price, site_currency
        if site_currency and site_currency.upper() != "RUB":
            blockers.append(("SITE_CURRENCY_NOT_RUB", f"{item.row.article}: {item.target.kind} {item.target.id} {site_currency}"))
        state = price.state if price is not None else PRICE_NONE
        if item.price_rub is not None and item.price_rub <= 0:
            item.price_rub = None  # rounds to zero: never an import value, no division below
        if item.price_rub is None:
            item.status = NO_PRICE
            item.reasons.append({ZERO_PRICE: "ZERO_PRICE", AMBIGUOUS: "AMBIGUOUS_PRICE_FORMAT", INVALID: "INVALID_PRICE"}.get(state, "NO_PRICE"))
            if state == ZERO_PRICE:
                item.warnings.append("ZERO_PRICE")
            continue
        if site_price is None or site_price <= 0:
            item.status = UPDATE
            item.reasons.append("SITE_PRICE_EMPTY")
            continue
        item.change_ratio = (item.price_rub - site_price) / site_price
        item.status = UPDATE if abs(item.change_ratio) >= min_change else NO_CHANGE
        if item.price_rub / site_price > jump or site_price / item.price_rub > jump:
            item.warnings.append("PRICE_JUMP")
    return blockers


def not_in_price(matcher: Matcher, covered: set[tuple[str, int]], limit: int = 5000) -> list[CatalogItem]:
    """Site cards of the brand and scope that no profile of the brand lists (information only).
    Without a brand restriction the list would be the whole catalog, so it is empty."""
    if matcher._brand is None:
        return []
    out = []
    for item in matcher.snapshot.items:
        if (item.kind, item.id) in covered or not matcher.in_scope(item):
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


def counters(rows: list[MatchedRow], not_in: list[CatalogItem]) -> dict:
    count: dict[str, int] = {}
    for item in rows:
        count[item.status] = count.get(item.status, 0) + 1
    count[NOT_IN_PRICE] = len(not_in)
    count["import_products"] = sum(1 for r in rows if r.in_import_file and r.target.kind == "product")
    count["import_offers"] = sum(1 for r in rows if r.in_import_file and r.target.kind == "offer")
    for name, statuses in STATUS_GROUPS.items():
        count["group_" + name] = sum(count.get(s, 0) for s in statuses)
    return count
