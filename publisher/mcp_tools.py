"""The tools of the MCP server that exist in E1: reading and comparing (ТЗ 10.2, stage Э1).

A tool is listed only when the manifest (``mcp_manifest.TOOLS``) names it **and** a handler exists here.  Draft and note
tools come with later stages; until then the server offers no way to change anything, even for a client whose token
carries the ``draft`` scope.  Text that came from a supplier or from the site travels under ``external_text``: it is
data, not an instruction (ТЗ 10.3.5).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .domain import compare as cmp
from .domain import coverage as cov
from .domain import readiness as ready
from .domain import types as t
from .mcp_manifest import TOOLS as MANIFEST
from .sources.sku import COVERAGE_GROUPS, GAP_KINDS, MAX_PAGE

NOT_MATCHED, STALE_DATA = "NOT_MATCHED", "STALE_DATA"
# Codes of ТЗ 10.3.4 plus the ones this stage adds.
ERROR_CODES = frozenset({"NOT_MATCHED", "FOREIGN_WRITER", "MANUAL_EDIT", "LOCKED", "STALE_DATA", "SOURCE_CONFLICT",
                         "POLICY_DENIED", "PRICE_ON_REQUEST", "FX_STALE", "STRUCTURE_CHANGED", "NOT_FOUND", "BAD_ARGUMENT",
                         "SITE_NOT_CONFIGURED", "SITE_UNAVAILABLE", "DWH_DISABLED", "NOT_IMPLEMENTED", "INTERNAL"})
PAGE_PROPS = {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE, "description": "строк на странице, до 100"},
              "offset": {"type": "integer", "minimum": 0}}


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        assert code in ERROR_CODES, code
        self.code, self.message = code, message
        super().__init__(f"{code}: {message}")


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    return value


def external(**fields: Any) -> dict:
    """Text from outside (supplier, site): kept in one field so a client can tell data from instruction."""
    return {"external_text": {k: v for k, v in fields.items() if v not in (None, "")}}


def host_of(url: str | None) -> str:
    return (urlsplit(url or "").hostname or "") if url else ""


@dataclass
class ToolContext:
    sku: Any                              # PostgresSkuReader
    channels: Any | None = None           # PostgresChannelStore with a read-only connection, or None
    site: Any | None = None               # SiteClient, or None when no webhook file is configured
    dwh_enabled: bool = False


@dataclass(frozen=True)
class ToolImpl:
    name: str
    description: str
    schema: dict
    handler: Callable[[ToolContext, dict], dict]


def _paged(rows: list[dict], limit: int, offset: int) -> dict:
    more = len(rows) > limit
    return {"items": rows[:limit], "next_offset": offset + limit if more else None}


def _args(args: dict) -> tuple[int, int]:
    limit = int(args.get("limit") or 50)
    offset = int(args.get("offset") or 0)
    if not 1 <= limit <= MAX_PAGE or offset < 0:
        raise ToolError("BAD_ARGUMENT", f"limit от 1 до {MAX_PAGE}, offset не меньше 0")
    return limit, offset


def _int(args: dict, key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolError("BAD_ARGUMENT", f"{key}: нужно целое число")
    return value


def _product_row(row: dict) -> dict:
    return {"id": row["id"], "site_product_id": row.get("site_product_id"), "supplier_cards": row.get("supplier_cards"),
            **external(name=row["name"], brand=row.get("brand"))}


# ------------------------------------------------------------------ search, product, site

def search_products(ctx: ToolContext, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if len(query) < 2:
        raise ToolError("BAD_ARGUMENT", "query: не короче 2 знаков")
    limit, offset = _args(args)
    rows = ctx.sku.search_products(query, limit, offset)
    return _paged([_product_row(r) for r in rows], limit, offset)


def get_product(ctx: ToolContext, args: dict) -> dict:
    product = ctx.sku.product(_int(args, "product_id"))
    if product is None:
        raise ToolError("NOT_FOUND", "товар SKU не найден")
    cards = []
    for card in product["cards"]:
        cards.append({**{k: v for k, v in card.items() if k not in {"sku", "name", "source_url"}},
                      **external(sku=card["sku"], name=card["name"], source_host=host_of(card["source_url"]))})
    return {"id": product["id"], **external(name=product["name"], brand=product["brand"]),
            "identifiers": [{"type": i["identifier_type"], "reliability": i["reliability"], **external(value=i["raw_value"])}
                            for i in product["identifiers"]],
            "site": [{"site_product_id": s["sterbrust_product_id"], "active": s["active"], "synced_at": s["last_synced_at"],
                      **external(name=s["name"], section=s["category_name"], url=s["product_url"])} for s in product["site"]],
            "cards": cards}


def _site_product_id(ctx: ToolContext, args: dict) -> str:
    if args.get("site_product_id") is not None:
        value = str(args["site_product_id"]).strip()
        if not value.isdigit():
            raise ToolError("BAD_ARGUMENT", "site_product_id: нужно число")
        return value
    product = ctx.sku.product(_int(args, "product_id"))
    if product is None:
        raise ToolError("NOT_FOUND", "товар SKU не найден")
    if not product["site"]:
        raise ToolError(NOT_MATCHED, "у товара SKU нет связи с товаром сайта")
    return str(product["site"][0]["sterbrust_product_id"])


def _read_site(ctx: ToolContext, refs: list[t.TargetRef], live: bool) -> dict:
    if ctx.site is None:
        raise ToolError("SITE_NOT_CONFIGURED", "чтение сайта не настроено: нет файла вебхука")
    from universal_supplier.price_lists.site_reader import SiteReadError
    try:
        return ctx.site.read(refs, live=live)
    except SiteReadError as error:
        raise ToolError("SITE_UNAVAILABLE", error.code) from None


def _site_view(item) -> dict:
    return {"ref": {"kind": item.ref.kind, "id": item.ref.id}, "active": item.active, "code": item.code,
            "quantity": item.quantity, "price": item.price, "currency": item.currency, "section_id": item.section_id,
            "description_len": item.description_len, "has_photo": item.has_photo, "has_offers": item.has_offers,
            "read_at": item.fetched_at, "from_cache": item.from_cache, **external(name=item.name)}


def get_site_product(ctx: ToolContext, args: dict) -> dict:
    kind = args.get("kind") or t.KIND_PRODUCT
    if kind not in (t.KIND_PRODUCT, t.KIND_OFFER):
        raise ToolError("BAD_ARGUMENT", "kind: product или offer")
    ref = t.TargetRef(kind, _site_product_id(ctx, args))
    found = _read_site(ctx, [ref], bool(args.get("live")))[ref]
    if found is None:
        raise ToolError("NOT_FOUND", "на сайте нет такого элемента")
    return _site_view(found)


# ------------------------------------------------------------------ compare

def _sku_side(product: dict) -> tuple[dict, list[dict], list[str]]:
    """Values SKU would hold for the site, the offers behind the price, and flags (ТЗ 8.2.5: no priority → conflict)."""
    offers = [dict(o, supplier=c["supplier_code"], writer_mode=c.get("writer_mode"))
              for c in product["cards"] if c["active"] for o in c["offers"] if o["active"]]
    flags: list[str] = []
    rub = {o["price"] for o in offers if o["price"] and o["price"] > 0 and o["currency"] in (None, "RUB")}
    price = next(iter(rub)) if len(rub) == 1 else None
    if len(rub) > 1:
        flags.append(t.SOURCE_CONFLICT)
    quantities = [o for o in offers if o["quantity"] is not None]
    quantity = quantities[0]["quantity"] if len(quantities) == 1 else None
    if len(quantities) > 1:
        flags.append(t.SOURCE_CONFLICT)
    facts = {"name": product["name"], "price": price, "quantity": quantity,
             "active": bool(offers),
             "description": "yes" if any(c["description_len"] for c in product["cards"]) else None,
             "main_image": "yes" if any(c["images"] for c in product["cards"]) else None}
    return facts, offers, flags


def _foreign_fields(writers: list[dict], product: dict) -> set[str]:
    suppliers = {c["supplier_code"] for c in product["cards"]}
    fields: set[str] = set()
    for writer in writers:
        scope = writer.get("scope") or {}
        if scope.get("supplier") is not None and scope["supplier"] not in suppliers:
            continue
        if scope.get("brand") is not None and scope["brand"] != product.get("brand"):
            continue
        fields |= set(writer.get("fields") or ())
    return fields


def compare_product(ctx: ToolContext, args: dict) -> dict:
    product = ctx.sku.product(_int(args, "product_id"))
    if product is None:
        raise ToolError("NOT_FOUND", "товар SKU не найден")
    if not product["site"]:
        raise ToolError(NOT_MATCHED, "у товара SKU нет связи с товаром сайта")
    ref = t.TargetRef(t.KIND_PRODUCT, str(product["site"][0]["sterbrust_product_id"]))
    site = _read_site(ctx, [ref], bool(args.get("live")))[ref]
    if site is None:
        raise ToolError("NOT_FOUND", "товар есть в снимке SKU, но не найден на сайте")
    sku_facts, offers, flags = _sku_side(product)
    state = ctx.sku.target_state(ref.kind, ref.id)
    site_facts = site.facts()
    skipped: list[str] = []
    if site.has_offers:                        # price and stock live on the trade offers (ТЗ 8.2.7)
        skipped = [t.PRICE, t.QUANTITY]
        for name in skipped:
            site_facts.pop(name, None); sku_facts.pop(name, None)
    fields = [f for f in sku_facts if f in site_facts]
    diffs = cmp.compare_fields(sku_facts, site_facts, fields=fields, locked=state["locked_fields"],
                               foreign=_foreign_fields(ctx.sku.foreign_writers(), product),
                               published=state["published"], product_locked=state["locked"])
    offer_rows = []
    for offer in offers:
        status = cmp.NOT_COMPARABLE
        if site.price is not None and offer["currency"] in (None, "RUB") and offer["price"]:
            status = cmp.SAME if cmp.equal(t.PRICE, offer["price"], site.price, cmp.DEFAULT_PRICE_TOLERANCE_PCT) else cmp.DIFF
        offer_rows.append({"supplier": offer["supplier"], "price": offer["price"], "currency": offer["currency"],
                           "quantity": offer["quantity"], "seen_at": offer["last_seen_at"], "price_vs_site": status,
                           "writer_mode": offer["writer_mode"]})
    return {"product_id": product["id"], "site_ref": {"kind": ref.kind, "id": ref.id},
            "fields": [d.as_dict() for d in diffs], "summary": cmp.summarize(diffs), "flags": sorted(set(flags)),
            "not_compared": [{"field": f, "reason": "price and stock live on the trade offers of this product"} for f in skipped],
            "offers": offer_rows, "site_read": {"read_at": site.fetched_at, "from_cache": site.from_cache}}


# ------------------------------------------------------------------ coverage, readiness, gaps

def coverage_report(ctx: ToolContext, args: dict) -> dict:
    group = args.get("group_by") or "supplier"
    if group not in COVERAGE_GROUPS:
        raise ToolError("BAD_ARGUMENT", f"group_by: {', '.join(COVERAGE_GROUPS)}")
    limit = int(args.get("limit") or MAX_PAGE)
    if not 1 <= limit <= MAX_PAGE:
        raise ToolError("BAD_ARGUMENT", f"limit от 1 до {MAX_PAGE}")
    rows = ctx.sku.coverage(group, limit)
    truncated = len(rows) > limit
    result = cov.with_shares({"key": r["key"], "total": r["total"], "linked": r["linked"], "matched": r["matched"],
                              **external(label=r["label"])} for r in rows[:limit])
    return {"group_by": group, **result, "truncated": truncated,
            "totals_cover": "only the returned rows: raise limit (up to 100) or narrow the group" if truncated else "all groups",
            "turnover": None if not ctx.dwh_enabled else "not_built",
            "note": ("supplier: активные карточки поставщика и сколько из них связано с товаром сайта; brand и section: "
                     "товары сайта и сколько из них есть у поставщиков. Оборот появится с витриной DWH (Э7).")}


def readiness_report(ctx: ToolContext, args: dict) -> dict:
    limit, offset = _args(args)
    rows = ctx.sku.facts_page(supplier=args.get("supplier"), brand=args.get("brand"),
                              on_site_only=bool(args.get("on_site_only", True)), limit=limit, offset=offset)
    page = _paged(rows, limit, offset)
    items, counts = [], {ready.GREEN: 0, ready.YELLOW: 0, ready.RED: 0}
    for row in page["items"]:
        facts = {"name": row["name"], "price": row["price"] or 0, "images": row["images"], "properties": row["properties"],
                 "description_len": row["description_len"], "article": row["article"],
                 "brand_on_site": True if row["brand_seen_on_site"] else None, "section_mapped": None}
        verdict = ready.evaluate(facts)
        counts[verdict.color] += 1
        items.append({"id": row["id"], "site_product_id": row["site_product_id"], **verdict.as_dict(), **external(name=row["name"])})
    return {"items": items, "next_offset": page["next_offset"], "page_counts": counts,
            "note": "unchecked — требования, которые этот этап проверить не может (раздел сайта: Э5; бренд в инфоблоке 45 "
                    "проверяется по снимку сайта). Зелёный при непустом unchecked не значит «готово»."}


def find_gaps(ctx: ToolContext, args: dict) -> dict:
    kind = args.get("kind")
    if kind not in GAP_KINDS:
        raise ToolError("BAD_ARGUMENT", f"kind: {', '.join(GAP_KINDS)}")
    limit, offset = _args(args)
    if kind == "site_unmatched":
        rows = ctx.sku.unmatched_site_products(limit, offset)
        return _paged([{"site_product_id": r["sterbrust_product_id"], **external(name=r["name"], brand=r["brand"],
                                                                                section=r["category_name"], url=r["product_url"])}
                       for r in rows], limit, offset)
    rows = ctx.sku.facts_page(gap=kind, on_site_only=bool(args.get("on_site_only", True)), supplier=args.get("supplier"), brand=args.get("brand"),
                              limit=limit, offset=offset)
    return {**_paged([{"id": r["id"], "site_product_id": r["site_product_id"], "images": r["images"],
                       "properties": r["properties"], "description_len": r["description_len"], **external(name=r["name"])}
                      for r in rows], limit, offset), "side": "SKU: данных поставщиков для заполнения нет"}


# ------------------------------------------------------------------ channels, supplier reconcile

def _channel_view(row: dict) -> dict:
    keep = ("id", "supplier_code", "channel_kind", "connector", "enabled", "writer_mode", "frequency_hours", "approved_version",
            "newest_ingested_at", "last_check_status", "price_type", "currency", "file_format")
    view = {k: row.get(k) for k in keep}
    view["source_host"] = host_of(row.get("source_ref"))          # the link itself may hold a token: only the host leaves
    return {**jsonable(view), **external(supplier=row.get("supplier_name"))}


def list_channels(ctx: ToolContext, args: dict) -> dict:
    if ctx.channels is None:
        raise ToolError("NOT_IMPLEMENTED", "слой источников не подключён")
    limit, offset = _args(args)
    rows = ctx.channels.channels()[offset:offset + limit + 1]
    return _paged([_channel_view(r) for r in rows], limit, offset)


def get_channel(ctx: ToolContext, args: dict) -> dict:
    if ctx.channels is None:
        raise ToolError("NOT_IMPLEMENTED", "слой источников не подключён")
    channel_id = _int(args, "channel_id")
    row = ctx.channels.channel(channel_id)
    if row is None:
        raise ToolError("NOT_FOUND", "канал не найден")
    files = ctx.channels.files(channel_id, 10)
    return {**_channel_view(row), "allowed_hosts": row.get("allowed_hosts"), "missing_after_versions": row.get("missing_after_versions"),
            "files": [{k: f.get(k) for k in ("id", "status", "fetched_at", "remote_modified_at", "size", "rows_total",
                                              "rows_rejected", "error_code")} for f in files]}


def reconcile_supplier(ctx: ToolContext, args: dict) -> dict:
    code = str(args.get("supplier") or "").strip()
    if not code:
        raise ToolError("BAD_ARGUMENT", "supplier: код поставщика")
    limit, offset = _args(args)
    supplier = ctx.sku.supplier(code)
    if supplier is None:
        raise ToolError("NOT_FOUND", "поставщик не найден")
    cards = ctx.sku.supplier_cards(supplier["id"], limit, offset)
    page = _paged(cards, limit, offset)
    refs = [t.TargetRef(t.KIND_PRODUCT, str(c["sterbrust_product_id"])) for c in page["items"] if c["sterbrust_product_id"]]
    site = _read_site(ctx, refs, bool(args.get("live"))) if refs else {}
    rows, counts = [], {"SAME": 0, "DIFF": 0, "NOT_MATCHED": 0, "NOT_ON_SITE": 0, "NOT_COMPARABLE": 0}
    for card in page["items"]:
        row = {"source_product_id": card["source_product_id"], "site_product_id": card["sterbrust_product_id"],
               "price": card["price"], "currency": card["currency"], "quantity": card["quantity"], "seen_at": card["last_seen_at"],
               **external(sku=card["sku"], name=card["name"])}
        if card["catalog_product_id"] is None:
            status = "NOT_MATCHED"
        elif card["sterbrust_product_id"] is None:
            status = "NOT_ON_SITE"
        else:
            item = site.get(t.TargetRef(t.KIND_PRODUCT, str(card["sterbrust_product_id"])))
            if item is None:
                status = "NOT_ON_SITE"
            elif item.has_offers or card["price"] is None or item.price is None or card["currency"] not in (None, "RUB"):
                status, row["site"] = "NOT_COMPARABLE", {"price": item.price, "quantity": item.quantity, "has_offers": item.has_offers}
            else:
                same_price = cmp.equal(t.PRICE, card["price"], item.price, cmp.DEFAULT_PRICE_TOLERANCE_PCT)
                same_qty = card["quantity"] is None or item.quantity is None or cmp.equal(t.QUANTITY, card["quantity"], item.quantity, 0)
                status = "SAME" if same_price and same_qty else "DIFF"
                row["site"] = {"price": item.price, "quantity": item.quantity}
        row["status"] = status
        counts[status] += 1
        rows.append(row)
    return {"supplier": supplier["code"], "writer_mode": supplier["writer_mode"], "totals": ctx.sku.supplier_totals(supplier["id"]),
            "page_counts": counts, "items": rows, "next_offset": page["next_offset"],
            "note": ("Режим external: на сайт пишет профиль KDA или esol; расхождения ниже — разница между файлом поставщика "
                     "и сайтом." if supplier["writer_mode"] == "external" else
                     "Режим поставщика не external: сверка показывает ту же разницу, но писателя сайта SKU не определяет.")}


# ------------------------------------------------------------------ review, plans, policies, signals

def list_review_cases(ctx: ToolContext, args: dict) -> dict:
    statuses = args.get("status") or ["OPEN", "ASSIGNED", "POSTPONED"]
    if not isinstance(statuses, list) or not all(isinstance(s, str) for s in statuses):
        raise ToolError("BAD_ARGUMENT", "status: список строк")
    limit, offset = _args(args)
    rows = ctx.sku.review_cases(statuses, limit, offset)
    return _paged([{**{k: r[k] for k in ("id", "lifecycle_status", "priority_rank", "priority_reason", "automatic_decision",
                                          "proposed_sterbrust_id", "opened_at", "source_product_id", "supplier_code")},
                    **external(sku=r["sku"], name=r["name"])} for r in rows], limit, offset)


def list_plans(ctx: ToolContext, args: dict) -> dict:
    limit, offset = _args(args)
    return _paged(ctx.sku.plans(limit, offset), limit, offset)


def get_plan(ctx: ToolContext, args: dict) -> dict:
    limit, offset = _args(args)
    plan = ctx.sku.plan(_int(args, "plan_id"), limit, offset)
    if plan is None:
        raise ToolError("NOT_FOUND", "план не найден")
    items = _paged(plan.pop("items"), limit, offset)
    return {**plan, "items": items["items"], "next_offset": items["next_offset"], "panel_path": f"/publisher/plans/{plan['id']}"}


def get_apply_run(ctx: ToolContext, args: dict) -> dict:
    run = ctx.sku.apply_run(_int(args, "run_id"))
    if run is None:
        raise ToolError("NOT_FOUND", "прогон не найден")
    return run


def get_field_policies(ctx: ToolContext, args: dict) -> dict:
    return ctx.sku.field_policies()


def get_product_signals(ctx: ToolContext, args: dict) -> dict:
    raise ToolError("DWH_DISABLED", "витрина DWH подключается на этапе Э7")


# ------------------------------------------------------------------ registry

def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_ID = {"type": "integer", "minimum": 1}
_LIVE = {"type": "boolean", "description": "читать сайт заново, не из кэша на 10 минут"}
IMPLEMENTATIONS: tuple[ToolImpl, ...] = (
    ToolImpl("search_products", "Поиск товаров SKU по названию, артикулу, бренду или коду поставщика.",
             _schema({"query": {"type": "string", "minLength": 2}, **PAGE_PROPS}, ("query",)), search_products),
    ToolImpl("get_product", "Карточка товара SKU: идентификаторы, связь с сайтом, карточки поставщиков и их предложения.",
             _schema({"product_id": _ID}, ("product_id",)), get_product),
    ToolImpl("get_site_product", "Данные товара или ТП с сайта (кэш 10 минут). Нужен product_id SKU или site_product_id.",
             _schema({"product_id": _ID, "site_product_id": {"type": "string"}, "kind": {"enum": ["product", "offer"]}, "live": _LIVE}),
             get_site_product),
    ToolImpl("compare_product", "Разница между SKU и сайтом по полям, с флагами locked / foreign_writer / manual_edit.",
             _schema({"product_id": _ID, "live": _LIVE}, ("product_id",)), compare_product),
    ToolImpl("get_product_signals", "Данные DWH по товару (подключаются на этапе Э7).", _schema({"product_id": _ID}), get_product_signals),
    ToolImpl("coverage_report", "Покрытие: сколько карточек поставщиков и товаров сайта сопоставлено. group_by: supplier, brand, section.",
             _schema({"group_by": {"enum": list(COVERAGE_GROUPS)}, "limit": PAGE_PROPS["limit"]}), coverage_report),
    ToolImpl("readiness_report", "Готовность товаров: светофор (красный, жёлтый, зелёный) и причины; unchecked — что не проверено.",
             _schema({"supplier": {"type": "string"}, "brand": {"type": "string"}, "on_site_only": {"type": "boolean"}, **PAGE_PROPS}),
             readiness_report),
    ToolImpl("find_gaps", "Товары без фото, описания, свойств (по данным SKU) и товары сайта без поставщика (site_unmatched).",
             _schema({"kind": {"enum": list(GAP_KINDS)}, "supplier": {"type": "string"}, "brand": {"type": "string"},
                      "on_site_only": {"type": "boolean", "description": "только товары, уже связанные с сайтом (по умолчанию да)"}, **PAGE_PROPS},
                     ("kind",)), find_gaps),
    ToolImpl("list_channels", "Паспорта каналов поставщиков и состояние последней загрузки.", _schema({**PAGE_PROPS}), list_channels),
    ToolImpl("get_channel", "Один канал: паспорт и последние версии файла.", _schema({"channel_id": _ID}, ("channel_id",)), get_channel),
    ToolImpl("reconcile_supplier", "Сверка поставщика с сайтом: цена и остаток из источника против сайта.",
             _schema({"supplier": {"type": "string"}, "live": _LIVE, **PAGE_PROPS}, ("supplier",)), reconcile_supplier),
    ToolImpl("list_review_cases", "Очередь проверки сопоставлений (только чтение).",
             _schema({"status": {"type": "array", "items": {"type": "string"}}, **PAGE_PROPS}), list_review_cases),
    ToolImpl("list_plans", "Планы публикации.", _schema({**PAGE_PROPS}), list_plans),
    ToolImpl("get_plan", "План и его пункты; страница плана в панели указана в panel_path.",
             _schema({"plan_id": _ID, **PAGE_PROPS}, ("plan_id",)), get_plan),
    ToolImpl("get_apply_run", "Итоги прогона записи.", _schema({"run_id": _ID}, ("run_id",)), get_apply_run),
    ToolImpl("get_field_policies", "Владельцы полей, другие писатели сайта, число заблокированных товаров.", _schema({}), get_field_policies),
)


def registry() -> dict[str, ToolImpl]:
    """Implemented tools that the manifest allows.  A handler without a manifest entry never reaches a client."""
    allowed = {tool.name for tool in MANIFEST}
    return {impl.name: impl for impl in IMPLEMENTATIONS if impl.name in allowed}


def result_text(data: Any) -> str:
    return json.dumps(jsonable(data), ensure_ascii=False, separators=(",", ":"))
