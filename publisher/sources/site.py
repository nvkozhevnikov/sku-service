"""Read-only client of the site sterbrust.com for the MCP tools (ТЗ 10.2 ``get_site_product``, 5.5).

Only the read methods below can be sent: the allowlist is checked before every request, also inside ``batch``.  The
webhook URL is a secret: the caller reads it from a runtime-secrets file and it is never logged or stored.  Answers
are cached 10 minutes; ``live=True`` skips the cache.

Field names of ``catalog.product.list`` that this file relies on (``detailText``, ``detailPicture``,
``iblockSectionId``) are **to be checked on the site copy** (ТЗ 9.3): a name the site does not know comes back
missing, the field is then ``None`` and the tools list it as «не проверено», never as «пусто».
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Iterable, Mapping

from universal_supplier.price_lists.site_reader import (SiteReadError, Transport, _decimal, _int, _value,
                                                         requests_transport, validate_webhook)

from ..domain.types import KIND_OFFER, KIND_PRODUCT, TargetRef

ALLOWED_METHODS = frozenset({"catalog.product.get", "catalog.product.list", "catalog.product.offer.list",
                             "catalog.price.list", "catalog.productProperty.list", "catalog.productPropertyEnum.list",
                             "catalog.section.list", "catalog.priceType.list"})
PRODUCT_IBLOCK, OFFER_IBLOCK = 48, 80
BASE_PRICE_GROUP = 1
CACHE_TTL_SECONDS = 600
CACHE_LIMIT = 5000
CHUNK = 50
PRODUCT_SELECT = ["id", "iblockId", "name", "active", "code", "xmlId", "type", "quantity", "iblockSectionId",
                  "detailText", "detailPicture"]
OFFER_SELECT = ["id", "iblockId", "name", "active", "xmlId", "parentId", "quantity", "detailPicture"]


@dataclass(frozen=True)
class SiteProduct:
    ref: TargetRef
    name: str
    active: bool | None
    code: str
    quantity: Decimal | None
    price: Decimal | None
    currency: str | None
    section_id: int | None
    description_len: int | None
    has_photo: bool | None
    has_offers: bool
    fetched_at: str                        # ISO time of the read
    from_cache: bool = False

    def facts(self) -> dict:
        """Values for ``compare_fields``; ``None`` where the site answer did not carry the field."""
        return {"name": self.name, "active": self.active, "price": self.price, "quantity": self.quantity,
                "description": None if self.description_len is None else ("yes" if self.description_len else None),
                "main_image": None if self.has_photo is None else ("yes" if self.has_photo else None)}


class SiteClient:
    def __init__(self, webhook_url: str, transport: Transport | None = None, *, min_interval: float = 0.55,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._base = validate_webhook(webhook_url)
        self._transport = transport or requests_transport(30.0)
        self._min_interval, self._sleep, self._monotonic, self._now = min_interval, sleep, monotonic, now
        self._last: float | None = None
        self._cache: dict[TargetRef, tuple[float, SiteProduct]] = {}
        self._lock = threading.Lock()
        self.requests = 0

    # ------------------------------------------------------------------ transport

    def _call(self, method: str, payload: dict) -> dict:
        if method == "batch":
            commands = payload.get("cmd") or {}
            if not commands or any(str(c).split("?", 1)[0] not in ALLOWED_METHODS for c in commands.values()):
                raise SiteReadError("SITE_METHOD_NOT_ALLOWED", "batch")
        elif method not in ALLOWED_METHODS:
            raise SiteReadError("SITE_METHOD_NOT_ALLOWED", method)
        with self._lock:
            if self._last is not None:
                wait = self._min_interval - (self._monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = self._monotonic()
            self.requests += 1
        last_error: Exception | None = None
        for attempt in range(3):                       # ТЗ 5.5: 30 s timeout, up to 3 tries; a read is safe to repeat
            try:
                answer = self._transport(self._base + method + "/", payload)
                break
            except SiteReadError:
                raise
            except Exception as error:                 # noqa: BLE001 - the text of a transport error may hold the URL
                last_error = error
                self._sleep(min(2.0 * (attempt + 1), 6.0) if self._min_interval else 0)
        else:
            raise SiteReadError("SITE_UNAVAILABLE", type(last_error).__name__) from None
        if not isinstance(answer, dict):
            raise SiteReadError("SITE_BAD_RESPONSE", method)
        if "error" in answer:
            raise SiteReadError("SITE_API_ERROR", f"{method}: {str(answer.get('error'))[:80]}")
        return answer

    def _rows(self, method: str, payload: dict, key: str) -> list[dict]:
        result = self._call(method, payload).get("result")
        rows = result.get(key) if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет {key}")
        return [row for row in rows if isinstance(row, dict)]

    # ------------------------------------------------------------------ read

    def read(self, refs: Iterable[TargetRef], *, live: bool = False) -> dict[TargetRef, SiteProduct | None]:
        wanted = list(dict.fromkeys(refs))
        result: dict[TargetRef, SiteProduct | None] = {}
        missing: list[TargetRef] = []
        now = self._monotonic()
        for ref in wanted:
            cached = None if live else self._cache.get(ref)
            if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
                result[ref] = SiteProduct(**{**cached[1].__dict__, "from_cache": True})
            else:
                missing.append(ref)
        for kind, select, iblock, method, key in ((KIND_PRODUCT, PRODUCT_SELECT, PRODUCT_IBLOCK, "catalog.product.list", "products"),
                                                  (KIND_OFFER, OFFER_SELECT, OFFER_IBLOCK, "catalog.product.offer.list", "offers")):
            ids = [int(r.id) for r in missing if r.kind == kind and str(r.id).isdigit()]
            for start in range(0, len(ids), CHUNK):
                chunk = ids[start:start + CHUNK]
                rows = self._rows(method, {"select": select, "filter": {"id": chunk, "iblockId": iblock}}, key)
                prices = self._prices(chunk)
                found = {}
                for row in rows:
                    item = self._product(kind, row, prices)
                    if item is not None:
                        found[item.ref] = item
                for item_id in chunk:
                    ref = TargetRef(kind, str(item_id))
                    result[ref] = found.get(ref)
                    if ref in found:
                        self._remember(ref, found[ref])
        for ref in wanted:
            result.setdefault(ref, None)               # a ref that is not a number or of an unknown kind: not on the site
        return {ref: result[ref] for ref in wanted}

    def _prices(self, ids: list[int]) -> dict[int, tuple[Decimal | None, str | None]]:
        rows = self._rows("catalog.price.list", {"select": ["id", "productId", "catalogGroupId", "price", "currency"],
                                                  "filter": {"productId": ids, "catalogGroupId": BASE_PRICE_GROUP}}, "prices")
        prices: dict[int, tuple[Decimal | None, str | None]] = {}
        for row in rows:
            item_id = _int(row.get("productId"))
            if item_id is not None:
                if item_id in prices:
                    prices[item_id] = (None, None)     # two base prices: a conflict the tools must not hide
                else:
                    prices[item_id] = (_decimal(row.get("price")), row.get("currency"))
        return prices

    def _product(self, kind: str, row: Mapping, prices: Mapping[int, tuple]) -> SiteProduct | None:
        item_id = _int(row.get("id"))
        if item_id is None:
            return None
        price, currency = prices.get(item_id, (None, None))
        text = row.get("detailText")
        photo = row.get("detailPicture")
        return SiteProduct(
            TargetRef(kind, str(item_id)), str(row.get("name") or ""),
            None if "active" not in row else str(row.get("active")).upper() in {"Y", "TRUE", "1"},
            str(row.get("code") or ""), _decimal(row.get("quantity")), price, currency,
            _int(row.get("iblockSectionId")),
            None if "detailText" not in row else len(str(_value(text) or "")),
            None if "detailPicture" not in row else bool(_value(photo)),
            kind == KIND_PRODUCT and str(row.get("type")) == "3",
            self._now().isoformat(timespec="seconds"))

    def _remember(self, ref: TargetRef, item: SiteProduct) -> None:
        with self._lock:
            if len(self._cache) >= CACHE_LIMIT:
                self._cache.clear()
            self._cache[ref] = (self._monotonic(), item)


def read_webhook_file(path: str) -> str:
    """The webhook URL from a runtime-secrets file.  The path is the only thing the configuration holds."""
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()
