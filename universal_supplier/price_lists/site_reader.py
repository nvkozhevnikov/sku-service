"""Read-only snapshot of supplier-article items on the Sterbrust site (ТЗ V5 §10.1, source «С»).

Uses the read-only REST webhook user (19969).  Only *.list methods are called;
the method allowlist below is enforced before any request.  The webhook URL is
a secret: it is never logged or written to files.

The exact field shapes of the Bitrix catalog REST answers are verified against
the live site before the first production run (V5 §21.3); parsing here is
deliberately tolerant to scalar / {"value": ...} / list property shapes.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urlsplit

from .merge import SiteItem
from .profile import PriceProfile

ALLOWED_METHODS = frozenset({
    "catalog.product.list", "catalog.product.offer.list", "catalog.price.list", "catalog.productPropertyEnum.list",
})
ALLOWED_HOSTS = frozenset({"sterbrust.com"})
PAGE = 50
MAX_PAGES = 200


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


def requests_transport(timeout: float = 30.0) -> Transport:
    import requests

    def call(url: str, payload: dict) -> dict:
        response = requests.post(url, json=payload, timeout=timeout, allow_redirects=False)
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
        if method not in ALLOWED_METHODS:
            raise SiteReadError("SITE_METHOD_NOT_ALLOWED", method)
        if self._last is not None:
            wait = self.min_interval - (self.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.monotonic()
        self.requests += 1
        try:
            answer = self.transport(self.base + method + ".json", payload)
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

    def read(self) -> SiteSnapshot:
        p = self.profile
        product_prop = f"property{p.product_article_property_id}"
        offer_prop = f"property{p.offer_article_property_id}"
        avail_prop = f"property{p.availability_property_id}"
        products = self._paged("catalog.product.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "type", "quantity", product_prop, avail_prop],
            "filter": {"iblockId": p.product_iblock_id, f"!{product_prop}": False},
            "order": {"id": "ASC"}}, "products")
        offers = self._paged("catalog.product.offer.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "parentId", "quantity", offer_prop],
            "filter": {"iblockId": p.offer_iblock_id, f"!{offer_prop}": False},
            "order": {"id": "ASC"}}, "offers")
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
        parents_with_offers = {_int(o.get("parentId")) for o in offers}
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
        return SiteSnapshot(items, self.requests, {"products": len(products), "offers": len(offers), "prices": sum(map(len, prices.values()))})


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
