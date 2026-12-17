"""Join rows of a generic price list with the site catalog snapshot (ТЗ V2 step 4).

Pure functions over in-memory data.  Exact match of normalized text keys, conditions joined by AND;
a similar name is never a reason to update.  Inactive cards count when checking for duplicates.
A target is chosen with ``merge.resolve_target`` (product / offer / parent with offers), so an offer is
never replaced by its parent.  Nothing here reads the network or writes to the site.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from .catalog import OFFER_IBLOCK, PRODUCT_IBLOCK, CatalogItem, CatalogSnapshot, index_by_value
from .fx import FxRate, convert, round_price
from .generic import CURRENCIES, GenericProfile
from .merge import CONFLICT, PARENT_WITH_OFFERS, SiteItem, resolve_target
from .parse import AMBIGUOUS, INVALID, NO_PRICE as PRICE_NONE, VALID, ZERO_PRICE
from .profile import normalize_header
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
    "LINK_REQUIRED": "нужна связь: код ещё не связан с карточкой на сайте",
    "IN_REPAIR": "позиция в ремонте или для ремонта",
    "TARGET_SHARED": "несколько кодов прайса с разными ценами указывают на одну карточку сайта: записать нельзя",
    "CURRENCY_MISSING": "у цены нет валюты", "CURRENCY_UNKNOWN": "валюта цены не поддерживается",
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
    "PROMO": "акция", "ZERO_STOCK": "свободного остатка на складе нет",
    "SHARED_TARGET_SAME_PRICE": "эту карточку уже обновляет другая строка прайса с той же ценой",
}
# Flags shown as separate counters next to the statuses (ТЗ V2 §5.4): reason or warning -> label.
FLAG_LABELS = {"LINK_REQUIRED": "Нужна связь", "DUPLICATE_KEY_DIFFERENT": "Дубликат кода", "KEY_EMPTY": "Пустой код",
               "IN_REPAIR": "Ремонт", "ZERO_STOCK": "Нулевой остаток", "PROMO": "Акция",
               "TARGET_SHARED": "Одна карточка на несколько кодов"}
CURRENCY_ALIASES = {"РУБ": "RUB", "РУБ.": "RUB", "₽": "RUB", "RUR": "RUB", "ЮАНЬ": "CNY", "ЮАНИ": "CNY", "CNH": "CNY"}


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
    currency: str = ""  # currency of the price in the price list (one per profile, or per row when the profile has a currency field)
    hint_kind: str = ""  # link mode: "single" (one card, exact model) | "close" (one card, model + power variant) | "many" | "" (none)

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

    def hints(self, row: GRow) -> tuple[list[CatalogItem], str]:
        """Link mode: cards of the brand whose model equals a model-like word of the row (exact match only).
        A hint is a suggestion: it becomes a link only after a person confirms it."""
        config = self.match.get("hint")
        if not config:
            return [], ""
        words: set[str] = set()
        for name in config["fields"]:
            value = row.values.get(name)
            text = value if isinstance(value, str) else row.source.get(name, "")
            for raw in re.split(r"[\s,;()（）\[\]{}\"«»]+", text or ""):
                key = normalize_key(raw.strip(".,:;"))
                if len(key) >= 3 and any(c.isalpha() for c in key) and any(c.isdigit() for c in key):
                    words.add(key)
        found: dict[tuple[str, int], CatalogItem] = {}
        close: dict[tuple[str, int], tuple[CatalogItem, str]] = {}
        for prop in config["properties"]:
            index = self.index(int(prop["property_id"]))
            kind = "product" if prop["iblock"] == PRODUCT_IBLOCK else "offer"
            for word in words:
                for item in index.get(word, ()):
                    if item.kind == kind and self.in_scope(item):
                        found[(item.kind, item.id)] = item
            if found:
                continue
            for key, items in index.items():  # a model that continues the word or is continued by it: ML6015XF -> ML6015XF-6KW
                if any(key != w and (key.startswith(w + sep) or w.startswith(key + sep)) for w in words for sep in ("-", "/")):
                    for item in items:
                        if item.kind == kind and self.in_scope(item):
                            close[(item.kind, item.id)] = (item, key)
        if found:
            cards = [found[k] for k in sorted(found)]
            return cards, ("single" if len(cards) == 1 else "many")
        if len(close) > 1:  # «6000W» in the row picks «-6KW» among the variants of one model
            power = _kilowatts(" ".join(row.source.get(name, "") or "" for name in config["fields"]))
            narrowed = {k: v for k, v in close.items() if any(f"-{kw}KW" in v[1].replace(",", ".").upper() for kw in power)}
            if narrowed:
                close = narrowed
        cards = [close[k][0] for k in sorted(close)]
        return cards, ("close" if len(cards) == 1 else "many" if cards else "")


_POWER = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:W|Вт)\b", re.IGNORECASE)


def _kilowatts(text: str) -> set[str]:
    """«6000W» -> {"6"}, «1500 Вт» -> {"1.5"}: the way site models write the power of a machine."""
    found = set()
    for number in _POWER.findall(text):
        value = Decimal(number.replace(",", ".")) / 1000
        if value > 0:
            found.add(format(value.normalize(), "f"))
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
        apply_row_rules(item, profile)
        if not row.key:
            item.status = REVIEW
            item.reasons.append("KEY_EMPTY")
            continue
        link = links.get(row.key)
        if not link and profile.link_mode:
            _without_link(item, matcher)
            continue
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


def apply_row_rules(item: MatchedRow, profile: GenericProfile) -> None:
    """Flags of the profile (``row_rules``): «В ремонте», «Акция» in a text field, no free stock in a number field."""
    rules = profile.row_rules or {}
    row = item.row
    for flag in rules.get("flags", []):
        value = normalize_header(row.source.get(flag["field"], ""))
        if value and value in {normalize_header(w) for w in flag["equals"]}:
            if flag["action"] == "review":
                item.status = REVIEW
                item.reasons.append(flag["reason"])
            else:
                item.warnings.append(flag["reason"])
    stock = rules.get("zero_stock_field")
    if stock and stock in row.values and not row.values[stock]:  # empty and 0 are both «нет остатка»
        item.warnings.append("ZERO_STOCK")


def _price_reason(item: MatchedRow) -> tuple[str, str | None]:
    """(reason, warning) of a row whose price cannot be used; ("", None) when the price is usable."""
    price = item.row.values.get(PRICE_FIELD)
    state = price.state if price is not None else PRICE_NONE
    if state == VALID:
        return "", None
    reason = {ZERO_PRICE: "ZERO_PRICE", AMBIGUOUS: "AMBIGUOUS_PRICE_FORMAT", INVALID: "INVALID_PRICE"}.get(state, "NO_PRICE")
    return reason, ("ZERO_PRICE" if state == ZERO_PRICE else None)


def _without_link(item: MatchedRow, matcher: Matcher) -> None:
    """Link mode, no link saved for the code.  A row without a usable price needs no link (nothing to write);
    a row with a price asks for one and carries a hint by model.  A row that is already «На проверку»
    (repeated code, repair) keeps its reason and is not offered for a batch confirmation."""
    reason, warning = _price_reason(item)
    if reason:
        if item.status != REVIEW:
            item.status = NO_PRICE
            item.reasons.append(reason)
            if warning:
                item.warnings.append(warning)
        return
    item.candidates, item.hint_kind = matcher.hints(item.row)
    if item.status != REVIEW:
        item.status = REVIEW
        item.reasons.append("LINK_REQUIRED")


def row_currency(item: MatchedRow, profile: GenericProfile) -> tuple[str, str | None]:
    """(currency, problem): the profile's currency, or the one written in the row when the profile has a currency field."""
    if not profile.currency_field:
        return profile.currency, None
    text = (item.row.source.get(profile.currency_field) or "").strip().upper()
    text = CURRENCY_ALIASES.get(text, text)
    if not text:
        return "", "CURRENCY_MISSING"
    if text not in CURRENCIES:
        return text, "CURRENCY_UNKNOWN"
    return text, None


def currencies_needed(rows: list[MatchedRow], profile: GenericProfile) -> set[str]:
    """Foreign currencies of rows that have a usable price (their CBR rate is read once per run)."""
    found = set()
    for item in rows:
        price = item.row.values.get(PRICE_FIELD)
        if price is None or price.state != VALID:
            continue
        currency, problem = row_currency(item, profile)
        if not problem and currency != "RUB":
            found.add(currency)
    return found


def target_ids(rows: list[MatchedRow]) -> list[int]:
    return sorted({m.target.id for m in rows if m.target is not None and m.status != REVIEW})


def apply_prices(rows: list[MatchedRow], site_prices: dict[int, tuple[Decimal | None, str | None]], rate: "FxRate | dict | None",
                 profile: GenericProfile) -> list[tuple[str, str]]:
    """Statuses by price for rows that have a single target.  Returns run-level blockers.
    ``rate`` is one rate (profile with one currency) or a dict currency -> rate (a currency per row)."""
    step = Decimal(str(profile.price.get("rounding_step", "1")))
    min_change, jump = profile.decimal("min_change_ratio"), profile.decimal("jump_ratio")
    blockers: list[tuple[str, str]] = []
    rates = rate if isinstance(rate, dict) else ({rate.currency: rate} if rate is not None else {})
    for item in rows:
        price = item.row.values.get(PRICE_FIELD)
        currency, problem = row_currency(item, profile)
        item.currency = currency
        if price is not None and price.state == VALID:
            item.price_source = price.value
            if problem is None:
                if currency == "RUB":
                    item.price_exact = price.value
                elif currency in rates:
                    item.price_exact = convert(price.value, rates[currency])
            if item.price_exact is not None:
                item.price_rub = round_price(item.price_exact, step)
            if problem and item.target is not None and item.status != REVIEW:
                item.status = REVIEW
                item.reasons.append(problem)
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
    if profile.link_mode:
        resolve_shared_targets(rows)
    return blockers


def resolve_shared_targets(rows: list[MatchedRow]) -> None:
    """Link mode: several codes (variants of one machine) can be linked to one site card.  The import file must not carry
    two prices for one card.  Same price: the first row writes it, the others are «Без изменений».  Different prices:
    every such row goes «На проверку» — which price is right for the card is a decision of a person."""
    groups: dict[tuple[str, int], list[MatchedRow]] = {}
    for item in rows:
        if item.target is not None and item.price_rub is not None and item.status in (UPDATE, NO_CHANGE):
            groups.setdefault((item.target.kind, item.target.id), []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        if len({item.price_rub for item in group}) == 1:
            for item in group[1:]:
                item.status = NO_CHANGE
                item.warnings.append("SHARED_TARGET_SAME_PRICE")
        else:
            for item in group:
                item.status = REVIEW
                item.reasons.append("TARGET_SHARED")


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
    for code in FLAG_LABELS:
        count["flag_" + code] = sum(1 for r in rows if code in r.reasons or code in r.warnings)
    count["hint_single"] = sum(1 for r in rows if "LINK_REQUIRED" in r.reasons and r.hint_kind == "single")
    count["hint_close"] = sum(1 for r in rows if "LINK_REQUIRED" in r.reasons and r.hint_kind == "close")
    return count
