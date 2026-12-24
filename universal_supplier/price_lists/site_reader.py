"""Read-only snapshot of supplier-article items on the Sterbrust site (ТЗ V5 §10.1, source «С»).

Uses the read-only REST webhook user (19969).  Only *.list methods are called;
the method allowlist below is enforced before any request.  The webhook URL is
a secret: it is never logged or written to files.

Checked against the live site on 15.12.2026:
- `catalog.product.list` on iblock 48 ignores any filter on `property<ID>`, so
  products are read in full (~60k rows, ~25 `batch` calls) and KAMI rows are
  selected here.  Offers (iblock 80, ~250 rows) are read in full the same way.
- `catalog.product.offer.list` works with `iblockId=80`; `parentId` comes as
  {"value": "<id>", "valueId": ...}; a parent of offers has `type = 3`.
- no ".json" suffix (404 from the site front); POST needs the trailing slash.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urlencode, urlsplit

from .merge import SiteItem
from .profile import PriceProfile

ALLOWED_METHODS = frozenset({
    "catalog.product.list", "catalog.product.offer.list", "catalog.price.list", "catalog.productPropertyEnum.list",
    "catalog.productProperty.list",  # property metadata for the price wizard (V2 §0); read-only like the rest
    "catalog.section.list",  # sections for the product registry (site_catalog)
})
SCAN_METHODS = frozenset({"catalog.product.list", "catalog.product.offer.list"})
ALLOWED_HOSTS = frozenset({"sterbrust.com"})
PAGE = 50
MAX_PAGES = 200
BATCH = 50          # sub-commands per batch call, the Bitrix maximum
MAX_SCAN_ROWS = 300_000


class SiteReadError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


# transport(url, payload) -> decoded JSON object
Transport = Callable[[str, dict], dict]


def validate_webhook(url: str) -> str:
    parts = urlsplit(url or "")
    if parts.scheme != "https" or (parts.hostname or "").lower() not in ALLOWED_HOSTS or parts.query or parts.fragment:
        raise SiteReadError("SITE_WEBHOOK_INVALID", "нужен https://sterbrust.com/rest/<user>/<token>/")
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) != 3 or segments[0] != "rest" or not segments[1].isdigit():
        raise SiteReadError("SITE_WEBHOOK_INVALID", "нужен https://sterbrust.com/rest/<user>/<token>/")
    return url if url.endswith("/") else url + "/"


def form_pairs(payload: dict, prefix: str = "") -> list[tuple[str, str]]:
    """PHP-style form fields: {"filter": {"id": [1, 2]}} -> filter[id][]=1, filter[id][]=2.

    The site answers POST with a JSON body inconsistently; the site's own guide
    (local/tools/REST-API-SYNC-GUIDE.md) uses form fields, so do we.
    """
    pairs: list[tuple[str, str]] = []
    for key, value in payload.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            pairs.extend(form_pairs(value, name))
        elif isinstance(value, (list, tuple)):
            pairs.extend((f"{name}[]", _scalar(item)) for item in value)
        else:
            pairs.append((name, _scalar(value)))
    return pairs


def _scalar(value) -> str:
    if value is None or value is False:
        return ""
    if value is True:
        return "Y"
    return str(value)


def requests_transport(timeout: float = 120.0) -> Transport:
    import requests

    def call(url: str, payload: dict) -> dict:
        # The trailing slash matters: without it the site answers 301 and a POST loses its body.
        response = requests.post(url, data=form_pairs(payload), timeout=timeout, allow_redirects=False,
                                 headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise SiteReadError("SITE_HTTP_ERROR", str(response.status_code))
        if len(response.content) > 20 * 1024 * 1024:
            raise SiteReadError("SITE_RESPONSE_TOO_LARGE")
        return response.json()
    return call


def _value(raw):
    """Bitrix property value: scalar, {"value": x}, {"valueEnum": x} or a list of those."""
    if isinstance(raw, list):
        values = [_value(item) for item in raw]
        values = [v for v in values if v not in (None, "")]
        return values[0] if len(values) == 1 else (values or None)
    if isinstance(raw, dict):
        for key in ("value", "valueEnum", "VALUE", "id"):
            if key in raw:
                return _value(raw[key])
        return None
    return raw


def _has_text(raw) -> bool:
    value = _value(raw)
    return isinstance(value, (str, int)) and bool(str(value).strip())


def _decimal(raw) -> Decimal | None:
    if raw in (None, ""):
        return None
    try:
        return Decimal(str(raw))
    except InvalidOperation:
        return None


def _int(raw) -> int | None:
    raw = _value(raw)
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None


@dataclass
class SiteSnapshot:
    items: list[SiteItem]
    requests: int
    raw_counts: dict


class BitrixSiteReader:
    def __init__(self, webhook_url: str, transport: Transport, profile: PriceProfile, *,
                 min_interval: float = 0.55, sleep=time.sleep, monotonic=time.monotonic):
        self.base = validate_webhook(webhook_url)
        self.transport = transport
        self.profile = profile
        self.min_interval = min_interval
        self.sleep = sleep
        self.monotonic = monotonic
        self.requests = 0
        self._last = None

    def _call(self, method: str, payload: dict) -> dict:
        if method == "batch":
            commands = payload.get("cmd") or {}
            if not commands or any(str(c).split("?", 1)[0] not in ALLOWED_METHODS for c in commands.values()):
                raise SiteReadError("SITE_METHOD_NOT_ALLOWED", "batch")
        elif method not in ALLOWED_METHODS:
            raise SiteReadError("SITE_METHOD_NOT_ALLOWED", method)
        if self._last is not None:
            wait = self.min_interval - (self.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.monotonic()
        self.requests += 1
        try:
            # No ".json" suffix: the site front answers 404 to it.
            answer = self.transport(self.base + method + "/", payload)
        except SiteReadError:
            raise
        except Exception as error:
            raise SiteReadError("SITE_UNAVAILABLE", type(error).__name__) from None
        if not isinstance(answer, dict):
            raise SiteReadError("SITE_BAD_RESPONSE", method)
        if "error" in answer:
            raise SiteReadError("SITE_API_ERROR", f"{method}: {answer.get('error')}")
        return answer

    def _paged(self, method: str, payload: dict, result_key: str) -> list[dict]:
        items: list[dict] = []
        start = 0
        for _ in range(MAX_PAGES):
            answer = self._call(method, {**payload, "start": start})
            result = answer.get("result")
            page = result.get(result_key) if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет {result_key}")
            items.extend(page)
            if answer.get("next") is None:
                return items
            start = int(answer["next"])
        raise SiteReadError("SITE_TOO_MANY_PAGES", method)

    def _scan(self, method: str, payload: dict, result_key: str) -> list[dict]:
        """Read a whole list: first page directly, the rest through `batch` (50 pages per call)."""
        if method not in SCAN_METHODS:
            raise SiteReadError("SITE_METHOD_NOT_ALLOWED", method)
        first = self._call(method, {**payload, "start": 0})
        rows = self._page(first.get("result"), method, result_key)
        total = _int(first.get("total"))
        if total is None:
            raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет total")
        if total > MAX_SCAN_ROWS:
            raise SiteReadError("SITE_TOO_MANY_PAGES", method)
        offsets = list(range(PAGE, total, PAGE))
        last_total = total
        for chunk_start in range(0, len(offsets), BATCH):
            chunk = offsets[chunk_start:chunk_start + BATCH]
            commands = {f"c{i}": method + "?" + urlencode(form_pairs({**payload, "start": offset}))
                        for i, offset in enumerate(chunk)}
            answer = self._call("batch", {"halt": 0, "cmd": commands})
            body = answer.get("result")
            if not isinstance(body, dict) or not isinstance(body.get("result"), dict):
                raise SiteReadError("SITE_BAD_RESPONSE", "batch")
            if body.get("result_error"):
                raise SiteReadError("SITE_API_ERROR", f"batch {method}: {str(body['result_error'])[:200]}")
            for name in commands:
                rows.extend(self._page(body["result"].get(name), method, result_key))
            totals = body.get("result_total") or {}
            if isinstance(totals, dict) and _int(totals.get(f"c{len(chunk) - 1}")) is not None:
                last_total = _int(totals[f"c{len(chunk) - 1}"])
        unique = {_int(row.get("id")) for row in rows}
        if len(unique) != len(rows) or len(unique) != last_total:
            # The catalog changed during the scan (rows shifted between pages): retry later.
            raise SiteReadError("SITE_SNAPSHOT_INCOMPLETE", f"{method}: {len(unique)} из {last_total}")
        return rows

    @staticmethod
    def _page(result, method: str, result_key: str) -> list[dict]:
        page = result.get(result_key) if isinstance(result, dict) else None
        if not isinstance(page, list):
            raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет {result_key}")
        return page

    def read(self) -> SiteSnapshot:
        p = self.profile
        product_prop = f"property{p.product_article_property_id}"
        offer_prop = f"property{p.offer_article_property_id}"
        avail_prop = f"property{p.availability_property_id}"
        # The site ignores property filters on products, so both lists are read whole
        # and only rows with a supplier article are kept.
        all_products = self._scan("catalog.product.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "type", "quantity", product_prop, avail_prop],
            "filter": {"iblockId": p.product_iblock_id}, "order": {"id": "ASC"}}, "products")
        all_offers = self._scan("catalog.product.offer.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "parentId", "quantity", offer_prop],
            "filter": {"iblockId": p.offer_iblock_id}, "order": {"id": "ASC"}}, "offers")
        products = [row for row in all_products if _has_text(row.get(product_prop))]
        offers = [row for row in all_offers if _has_text(row.get(offer_prop))]
        parents_with_offers = {_int(o.get("parentId")) for o in all_offers}
        enums = {}
        for enum in self._paged("catalog.productPropertyEnum.list",
                                {"filter": {"propertyId": p.availability_property_id}}, "productPropertyEnums"):
            enums[str(enum.get("id"))] = str(enum.get("value") or "").strip()
        ids = [int(x["id"]) for x in products + offers if _int(x.get("id")) is not None]
        prices: dict[int, list[tuple[Decimal | None, str | None]]] = {}
        for chunk_start in range(0, len(ids), PAGE):
            chunk = ids[chunk_start:chunk_start + PAGE]
            for price in self._paged("catalog.price.list", {
                    "select": ["id", "productId", "catalogGroupId", "price", "currency"],
                    "filter": {"productId": chunk, "catalogGroupId": 1}}, "prices"):
                pid = _int(price.get("productId"))
                if pid is not None:
                    prices.setdefault(pid, []).append((_decimal(price.get("price")), price.get("currency")))
        items: list[SiteItem] = []
        for kind, rows, prop in (("product", products, product_prop), ("offer", offers, offer_prop)):
            for row in rows:
                item_id = _int(row.get("id"))
                article = _value(row.get(prop))
                if item_id is None or not isinstance(article, (str, int)) or not str(article).strip():
                    continue
                price_rows = prices.get(item_id, [])
                if len(price_rows) > 1:
                    raise SiteReadError("SITE_PRICE_NOT_UNIQUE", f"{kind} {item_id}")
                price, currency = price_rows[0] if price_rows else (None, None)
                avail = _value(row.get(avail_prop)) if kind == "product" else None
                items.append(SiteItem(
                    kind, item_id, str(article).strip(), name=str(row.get("name") or ""),
                    parent_id=_int(row.get("parentId")) if kind == "offer" else None,
                    xml_id=str(row.get("xmlId") or ""), active=str(row.get("active") or "Y").upper() in {"Y", "TRUE", "1"},
                    price=price, currency=currency, availability=enums.get(str(avail), "") if avail is not None else "",
                    quantity=_decimal(row.get("quantity")),
                    has_offers=kind == "product" and (str(row.get("type")) == "3" or item_id in parents_with_offers)))
        return SiteSnapshot(items, self.requests, {
            "products": len(products), "offers": len(offers), "prices": sum(map(len, prices.values())),
            "catalog_products": len(all_products), "catalog_offers": len(all_offers)})


def snapshot_to_json(items: list[SiteItem]) -> bytes:
    rows = [{"kind": i.kind, "id": i.id, "article": i.article, "name": i.name, "parent_id": i.parent_id, "xml_id": i.xml_id,
             "active": i.active, "price": None if i.price is None else str(i.price), "currency": i.currency,
             "availability": i.availability, "quantity": None if i.quantity is None else str(i.quantity), "url": i.url,
             "has_offers": i.has_offers} for i in items]
    return json.dumps(rows, ensure_ascii=False, indent=1).encode()


def snapshot_from_json(body: bytes) -> list[SiteItem]:
    items = []
    for row in json.loads(body.decode()):
        items.append(SiteItem(row["kind"], int(row["id"]), row["article"], name=row.get("name", ""),
                              parent_id=row.get("parent_id"), xml_id=row.get("xml_id", ""), active=bool(row.get("active", True)),
                              price=_decimal(row.get("price")), currency=row.get("currency"),
                              availability=row.get("availability", ""), quantity=_decimal(row.get("quantity")),
                              url=row.get("url", ""), has_offers=bool(row.get("has_offers"))))
    return items
