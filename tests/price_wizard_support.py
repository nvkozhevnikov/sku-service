"""Shared fakes for the price wizard tests: a fake Bitrix catalog (read-only) and a service factory."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

from universal_supplier.price_lists.catalog import CatalogReader
from universal_supplier.price_lists.fetch import FetchError
from universal_supplier.price_lists.service import PriceListService
from universal_supplier.price_lists.site_reader import ALLOWED_METHODS
from universal_supplier.price_lists.store import FileStorage, InMemoryPriceListStore

FIX = Path(__file__).parent / "fixtures" / "price_lists"
WEBHOOK = "https://sterbrust.com/rest/19969/fixture-token/"
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)
JET_BRAND = {"property1140": {"value": "16857"}}
OTHER_BRAND = {"property1140": {"value": "999"}}


def product(item_id, article=None, ita=None, brand=JET_BRAND, name=None, active="Y", ptype=1):
    row = {"id": item_id, "iblockId": 48, "name": name or f"Карточка {item_id}", "active": active, "type": ptype, **brand}
    if article is not None:
        row["property1090"] = {"valueId": item_id, "value": article}
    if ita is not None:
        row["property1342"] = {"valueId": item_id, "value": ita}
    return row


DEFAULT_PRODUCTS = [
    product(1001, "JR043", "JR043"),                                  # wood: price differs -> UPDATE
    product(118575, "JRM80712M"), product(118567, "JRM80712T"),       # metal: only ARTNUMBER filled
    product(2001, "10000910SM", "10000910SX"),                        # ITA differs -> «На проверку»
    product(2002, "10000910ST", "10000910ST"),
    product(2003, "10000811"),                                        # numeric article in the file
    product(3001, "50000846T"), product(3002, "50000846T"), product(3003, "50000846T", active="N"),   # three cards
    product(4001, "SL150.2260.100G", brand=OTHER_BRAND),              # other brand only
    product(5001, "50000700T"), product(5002, "321442"), product(5003, "JRM1001M"), product(5004, "50000080M"),
    product(5005, "50000730T"),
    product(9001, "NOT-IN-ANY-PRICE"),                                # a Jet card no price lists
    product(9100, "FOREIGN-1", brand=OTHER_BRAND),
]
DEFAULT_PRICES = {1001: ("240000", "RUB"), 118575: ("160000", "RUB"), 118567: ("170000", "RUB"), 2002: ("72500", "RUB"),
                  5001: ("800000", "RUB")}
PROPERTIES = [{"id": 1090, "iblockId": 48, "code": "ARTNUMBER", "name": "Артикул Стербруст", "propertyType": "S", "multiple": "N", "active": "Y"},
              {"id": 1342, "iblockId": 48, "code": "ARTIKUL_ITA_SPB", "name": "Артикул ITA SPB", "propertyType": "S", "multiple": "N", "active": "Y"},
              {"id": 1140, "iblockId": 48, "code": "BRAND", "name": "Бренд", "propertyType": "E", "multiple": "N", "active": "Y"}]
BRANDS = [{"id": 16857, "iblockId": 45, "name": "Jet"}, {"id": 999, "iblockId": 45, "name": "Другой"}]


class FakeSite:
    """Read-only Bitrix REST fake.  ``calls`` records every method; writes are impossible (unknown method = failure)."""

    def __init__(self, products=None, offers=None, prices=None, brands=None):
        self.products = list(products if products is not None else DEFAULT_PRODUCTS)
        self.offers = list(offers or [])
        self.prices = dict(prices if prices is not None else DEFAULT_PRICES)
        self.brands = list(brands if brands is not None else BRANDS)
        self.calls: list[str] = []

    def _rows(self, method, payload):
        if method == "catalog.product.offer.list":
            return "offers", self.offers
        iblock = int((payload.get("filter") or {}).get("iblockId", 48))
        return "products", (self.brands if iblock == 45 else self.products)

    def _page(self, method, payload):
        start = int(payload.get("start", 0))
        key, rows = self._rows(method, payload)
        answer = {"result": {key: rows[start:start + 50]}, "total": len(rows)}
        if start + 50 < len(rows):
            answer["next"] = start + 50
        return answer

    def __call__(self, url, payload):
        method = url.rstrip("/").rsplit("/", 1)[1]
        self.calls.append(method)
        assert method in ALLOWED_METHODS | {"batch"}, f"write or unknown method {method}"
        if method in ("catalog.product.list", "catalog.product.offer.list"):
            return self._page(method, payload)
        if method == "batch":
            body = {"result": {}, "result_error": [], "result_total": {}, "result_next": {}}
            for name, command in payload["cmd"].items():
                sub, query = command.split("?", 1)
                parsed = parse_qs(query)
                answer = self._page(sub, {"start": parsed["start"][0], "filter": {"iblockId": parsed.get("filter[iblockId]", ["48"])[0]}})
                body["result"][name] = answer["result"]
                body["result_total"][name] = answer["total"]
            return {"result": body}
        if method == "catalog.productProperty.list":
            iblock = int(payload["filter"]["iblockId"])
            return {"result": {"productProperties": [p for p in PROPERTIES if p["iblockId"] == iblock]}}
        if method == "catalog.price.list":
            ids = {int(i) for i in payload["filter"]["productId"]}
            return {"result": {"prices": [{"productId": i, "price": p[0], "currency": p[1]} for i, p in self.prices.items() if i in ids]}}
        raise AssertionError(method)


def make_service(tmp_path, site: FakeSite | None = None, *, now=NOW, yandex=None, cbr=None):
    """(service, store, site).  ``yandex`` = {file name: bytes} for the fake public folder; None = no cloud."""
    site = site or FakeSite()
    store = InMemoryPriceListStore()
    clock = {"now": now}
    folder = yandex

    def y_list(ref):
        return [{"name": n, "path": "/" + n, "size": len(b) if isinstance(b, bytes) else 0, "modified": "2026-10-26T06:43:40+00:00"} for n, b in folder.items()]

    def y_fetch(ref, path=None):
        name = (path or "").lstrip("/")
        if name not in folder or isinstance(folder[name], Exception):
            raise folder.get(name) or FetchError("YANDEX_NOT_FOUND")
        return folder[name]

    service = PriceListService(
        store, FileStorage(tmp_path / "files"), google_fetch=lambda ref: b"", cbr_transport=cbr or (lambda url: b""),
        site_reader_factory=lambda profile: None, now=lambda: clock["now"],
        catalog_reader_factory=lambda: CatalogReader(WEBHOOK, site, min_interval=0),
        yandex_list=y_list if folder is not None else None, yandex_fetch=y_fetch if folder is not None else None,
        resolver=lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    service.clock = clock
    return service, store, site
