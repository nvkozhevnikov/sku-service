"""Join price-list records with the Sterbrust site and the supplier parse (ТЗ V5 §10).

Pure function over in-memory data.  The site snapshot is read fresh for every
processing by the caller; this module never talks to the network or SQL.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .fx import FxRate, convert, round_price
from .parse import (DIFFERENT_MODELS, MODEL_BY_CARD, VALID, ZERO_PRICE, ArticleRecord, article_key, build_records, model_of, names_model,
                    split_articles)
from .profile import PriceProfile

UPDATE = "UPDATE"
NO_CHANGE = "NO_CHANGE"
NO_PRICE = "NO_PRICE"
NEW_CANDIDATE = "NEW_CANDIDATE"
PRICE_ONLY = "PRICE_ONLY"
PARENT_WITH_OFFERS = "PARENT_WITH_OFFERS"
CONFLICT = "CONFLICT"
NOT_IN_PRICE = "NOT_IN_PRICE"

# reasons and warnings of a link
LINK_ELSEWHERE = "SUPPLIER_LINK_POINTS_ELSEWHERE"      # the saved link of the supplier card leads to another site card
TWO_MACHINES = "SITE_CARD_TWO_MACHINES"                # one site card carries the articles of two separate price rows

STATUS_LABELS = {
    UPDATE: "Обновить цену", NO_CHANGE: "Без изменений", NO_PRICE: "Нет цены в прайсе",
    NEW_CANDIDATE: "Новый: нет на сайте, есть у поставщика", PRICE_ONLY: "Только в прайсе",
    PARENT_WITH_OFFERS: "Товар с ТП: нет ТП с этим артикулом", CONFLICT: "Конфликт", NOT_IN_PRICE: "Нет в прайсе",
}


@dataclass(frozen=True)
class SiteItem:
    kind: str  # "product" (iblock 48) or "offer" (iblock 80)
    id: int
    article: str
    name: str = ""
    parent_id: int | None = None
    xml_id: str = ""
    active: bool = True
    price: Decimal | None = None
    currency: str | None = None
    availability: str = ""
    quantity: Decimal | None = None
    url: str = ""
    has_offers: bool = False

    @property
    def key(self) -> str:
        return article_key(self.article)

    def keys(self, pattern: str) -> tuple[str, ...]:
        """Every article of the field: one card may carry «МК 490590 / МС 506225»."""
        return tuple(map(article_key, split_articles(self.article, pattern))) or (self.key,)


@dataclass(frozen=True)
class SupplierItem:
    """One supplier-site card from the SKU parse."""
    source_product_id: int
    codes: tuple[str, ...]
    name: str = ""
    url: str = ""
    price_rub: Decimal | None = None
    linked_site_ids: tuple[int, ...] = ()


@dataclass
class MergedRow:
    key: str
    article: str
    status: str
    record: ArticleRecord | None = None
    target: SiteItem | None = None
    parent: SiteItem | None = None  # parent product when the target is an offer
    site_matches: list[SiteItem] = field(default_factory=list)
    supplier: SupplierItem | None = None
    supplier_matches: list[SupplierItem] = field(default_factory=list)
    price_exact: Decimal | None = None
    price_rub: Decimal | None = None
    change_ratio: Decimal | None = None
    supplier_ratio: Decimal | None = None
    missing_runs: int = 0
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def in_kda_file(self) -> bool:
        return self.status == UPDATE

    @property
    def lists(self) -> set[str]:
        result = set()
        if self.status == NO_PRICE and self.target and self.target.price:
            result.add("on_request_with_site_price")
        if "PRICE_JUMP" in self.warnings:
            result.add("price_jumps")
        return result


@dataclass
class MergeResult:
    rows: list[MergedRow]
    blockers: list[tuple[str, str]]
    run_warnings: list[tuple[str, str]]
    counters: dict
    missing_runs: dict  # key -> consecutive runs absent (for the next run)

    def by_status(self, *statuses: str) -> list[MergedRow]:
        return [row for row in self.rows if row.status in statuses]


def _index(items, key_func) -> dict[str, list]:
    index: dict[str, list] = {}
    for item in items:
        for key in key_func(item):
            if key:
                index.setdefault(key, []).append(item)
    return index


def _matches(index: dict[str, list], keys) -> list:
    """What any of the articles leads to, each item once."""
    found = []
    for key in keys:
        found.extend(item for item in index.get(key, []) if not any(item is seen for seen in found))
    return found


def resolve_target(matches: list[SiteItem]) -> tuple[str | None, SiteItem | None, str]:
    """(status override or None, target, reason)."""
    if not matches:
        return None, None, ""
    if len(matches) == 1:
        item = matches[0]
        if item.kind == "product" and item.has_offers:
            return PARENT_WITH_OFFERS, None, "TARGET_PARENT_HAS_OFFERS"
        return None, item, ""
    products = [m for m in matches if m.kind == "product"]
    offers = [m for m in matches if m.kind == "offer"]
    if len(matches) == 2 and len(products) == 1 and len(offers) == 1 and offers[0].parent_id == products[0].id:
        return None, offers[0], "PARENT_PRICE_UNCHANGED"
    return CONFLICT, None, "SITE_ARTICLE_NOT_UNIQUE"


def record_of_card(record: ArticleRecord, target: SiteItem, profile: PriceProfile) -> ArticleRecord | None:
    """Two machines share an article: the rows of the one the site card names, as a record of their own.

    None when that is not proven: a row without a readable model, or not exactly one model that the card names in full.
    """
    models = [model_of(row.name) for row in record.rows]
    named = {model for model in models if names_model(target.name, model)}
    if "" in models or len(named) != 1:
        return None
    chosen = build_records([[row for row, model in zip(record.rows, models) if model in named]], profile)[0]
    chosen.key, chosen.keys = record.key, record.keys
    chosen.warnings = list(dict.fromkeys(["DUPLICATE_ARTICLE", MODEL_BY_CARD, *chosen.warnings]))
    return chosen


def merge(records: list[ArticleRecord], site_items: list[SiteItem], supplier_items: list[SupplierItem],
          rate: FxRate | None, profile: PriceProfile, previous_missing: dict[str, int] | None = None) -> MergeResult:
    previous_missing = previous_missing or {}
    step = profile.decimal("rounding_step")
    min_change = profile.decimal("min_change_ratio")
    jump = profile.decimal("jump_ratio")
    mismatch = profile.decimal("supplier_site_mismatch_ratio")
    site_keys = {id(item): item.keys(profile.article_pattern) for item in site_items}
    site_index = _index(site_items, lambda item: site_keys[id(item)])
    by_id = {(item.kind, item.id): item for item in site_items}
    supplier_index = _index(supplier_items, lambda item: {article_key(code) for code in item.codes})
    blockers: list[tuple[str, str]] = []
    rows: list[MergedRow] = []
    price_keys = set()
    compared = mismatched = 0

    if rate is None and any(r.price_state == VALID for r in records) and profile.price_currency != "RUB":
        blockers.append(("FX_RATE_MISSING", profile.price_currency))

    for record in records:
        price_keys.update(record.keys)
        row = MergedRow(record.key, record.article, "", record=record)
        row.warnings.extend(record.warnings)
        row.site_matches = _matches(site_index, record.keys)
        row.supplier_matches = _matches(supplier_index, record.keys)
        if len(row.supplier_matches) == 1:
            row.supplier = row.supplier_matches[0]
            if len(row.supplier.codes) > 1:
                row.warnings.append("SUPPLIER_CARD_MULTIPLE_CODES")
        elif len(row.supplier_matches) > 1:
            row.warnings.append("SUPPLIER_ARTICLE_AMBIGUOUS")

        status, target, reason = resolve_target(row.site_matches)
        if reason:
            (row.warnings if status is None else row.reasons).append(reason)
        if target is not None:
            row.target = target
            if target.kind == "offer" and target.parent_id is not None:
                row.parent = by_id.get(("product", target.parent_id))
            allowed = {target.id} | ({target.parent_id} if target.parent_id else set())
            links = [set(supplier.linked_site_ids) for supplier in row.supplier_matches if supplier.linked_site_ids]
            if links and not any(link & allowed for link in links):
                # The article on the site card is the stronger proof (ADR-038).  A person approves each such price.
                row.warnings.append(LINK_ELSEWHERE)
        if status is None and row.target is not None and DIFFERENT_MODELS in record.warnings:
            if chosen := record_of_card(record, row.target, profile):
                row.warnings = chosen.warnings + [w for w in row.warnings if w not in record.warnings]
                row.record = record = chosen
        if status is None and target is None:
            status = NEW_CANDIDATE if row.supplier_matches else PRICE_ONLY

        if record.price_state == VALID and rate is not None and profile.price_currency != "RUB":
            row.price_exact = convert(record.price, rate)
        elif record.price_state == VALID and profile.price_currency == "RUB":
            row.price_exact = record.price
        if row.price_exact is not None:
            row.price_rub = round_price(row.price_exact, step)

        if row.supplier and row.supplier.price_rub and row.price_rub:
            row.supplier_ratio = (row.price_rub - row.supplier.price_rub) / row.supplier.price_rub
            compared += 1
            if abs(row.supplier_ratio) > mismatch:
                mismatched += 1
                row.warnings.append("SUPPLIER_SITE_PRICE_MISMATCH")

        if status is None:  # a single target exists
            target = row.target
            if target.currency and target.currency.upper() != "RUB":
                blockers.append(("SITE_CURRENCY_NOT_RUB", f"{record.article}: {target.kind} {target.id} {target.currency}"))
            if not target.active:
                row.warnings.append("TARGET_INACTIVE")
            if DIFFERENT_MODELS in record.warnings:
                # The name of the site card does not say which machine it sells: neither price is safe.  The card stays in the report.
                status = CONFLICT
                row.price_exact = row.price_rub = None
                row.reasons.append(DIFFERENT_MODELS)
            elif row.price_rub is None:
                status = NO_PRICE
                row.reasons.append(record.price_state)
            else:
                old = target.price
                if old is None or old <= 0:
                    status = UPDATE
                    row.reasons.append("SITE_PRICE_EMPTY")
                else:
                    row.change_ratio = (row.price_rub - old) / old
                    status = UPDATE if abs(row.change_ratio) >= min_change else NO_CHANGE
                    if row.price_rub / old > jump or old / row.price_rub > jump:
                        row.warnings.append("PRICE_JUMP")
        if record.price_state == ZERO_PRICE and "ZERO_PRICE" not in row.warnings:
            row.warnings.append("ZERO_PRICE")
        row.status = status
        rows.append(row)

    # A site card with the articles of two separate machines: neither price is safe.
    owners: dict[tuple[str, int], list[MergedRow]] = {}
    for row in rows:
        if row.target is not None:
            owners.setdefault((row.target.kind, row.target.id), []).append(row)
    for shared in owners.values():
        if len(shared) > 1:
            for row in shared:
                row.status, row.price_exact, row.price_rub, row.change_ratio = CONFLICT, None, None, None
                row.reasons.append(TWO_MACHINES)

    missing_runs: dict[str, int] = {}
    seen_missing = set()
    for item in site_items:
        if not item.key or price_keys.intersection(site_keys[id(item)]):
            continue
        runs = previous_missing.get(item.key, 0) + 1
        missing_runs[item.key] = runs
        row = MergedRow(item.key, item.article, NOT_IN_PRICE, target=item, missing_runs=runs)
        if item.kind == "offer" and item.parent_id is not None:
            row.parent = by_id.get(("product", item.parent_id))
        if (item.key, item.kind, item.id) not in seen_missing:
            rows.append(row)
            seen_missing.add((item.key, item.kind, item.id))

    run_warnings: list[tuple[str, str]] = []
    if compared >= profile.supplier_site_min_compared and mismatched * 2 >= compared:
        run_warnings.append(("SUPPLIER_SITE_PRICE_MISMATCH_MASS",
                             f"РРЦ расходится с ценой на сайте поставщика у {mismatched} из {compared} товаров: проверьте курс"))
    counters: dict[str, int] = {}
    for row in rows:
        counters[row.status] = counters.get(row.status, 0) + 1
    counters["supplier_compared"] = compared
    counters["supplier_mismatched"] = mismatched
    counters["kda_products"] = sum(1 for r in rows if r.in_kda_file and r.target.kind == "product")
    counters["kda_offers"] = sum(1 for r in rows if r.in_kda_file and r.target.kind == "offer")
    return MergeResult(rows, blockers, run_warnings, counters, missing_runs)


def disappeared(result: MergeResult, threshold: int) -> list[MergedRow]:
    return [row for row in result.rows if row.status == NOT_IN_PRICE and row.missing_runs >= threshold]
