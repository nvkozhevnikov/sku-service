"""Shared read-only snapshot of the site catalog for the price wizard (ТЗ V2 §2.4, step 4).

The site ignores filters on ``property<ID>`` for products, so the whole catalog (~60k products,
~250 offers) is read once, with every property any profile needs, and kept as a snapshot with a time
stamp.  Steps of the wizard and runs reuse it: ≤ 60 minutes for «Проверить на примерах», ≤ 15 minutes
for a run that produces a file.  Only ``*.list`` methods are called (``site_reader.ALLOWED_METHODS``);
nothing is written to the site.  Prices are NOT part of the snapshot: they are read for the matched
targets only (a few requests) so «Было» is current.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .recipe import normalize_key
from .site_reader import (PAGE, BitrixSiteReader, SiteReadError, Transport, _decimal, _int, _value)

PRODUCT_IBLOCK = 48
OFFER_IBLOCK = 80
BRAND_IBLOCK = 45
PREVIEW_MAX_AGE = timedelta(minutes=60)
RUN_MAX_AGE = timedelta(minutes=15)


@dataclass(frozen=True)
class CatalogItem:
    kind: str  # "product" (iblock 48) | "offer" (iblock 80)
    id: int
    name: str = ""
    active: bool = True
    xml_id: str = ""
    parent_id: int | None = None
    has_offers: bool = False
    props: dict = field(default_factory=dict)  # property id -> tuple of raw string values

    def values(self, property_id: int) -> tuple[str, ...]:
        return self.props.get(property_id, ())


@dataclass
class SnapshotMeta:
    properties: list[dict]  # id, code, name, iblock, type, multiple, active
    brands: list[dict]  # id, name  (iblock 45)

    def property(self, property_id: int, iblock: int | None = None) -> dict | None:
        for item in self.properties:
            if item["id"] == property_id and (iblock is None or item["iblock"] == iblock):
                return item
        return None


@dataclass
class CatalogSnapshot:
    snapshot_id: int | None
    taken_at: datetime
    property_ids: tuple[int, ...]
    items: list[CatalogItem]
    meta: SnapshotMeta
    counts: dict = field(default_factory=dict)
    _by_id: dict | None = field(default=None, repr=False)

    def by_id(self, kind: str, item_id: int) -> CatalogItem | None:
        if self._by_id is None:
            self._by_id = {(i.kind, i.id): i for i in self.items}
        return self._by_id.get((kind, item_id))

    def age(self, now: datetime) -> timedelta:
        return now - self.taken_at

    def brand_of(self, item: CatalogItem, brand_property_id: int) -> tuple[str, ...]:
        """Brand values of an item; an offer without its own brand inherits the parent's."""
        own = item.values(brand_property_id)
        if own or item.kind != "offer" or item.parent_id is None:
            return own
        parent = self.by_id("product", item.parent_id)
        return parent.values(brand_property_id) if parent else ()


@dataclass
class SnapshotInfo:
    """Snapshot header and metadata without the 60k items: what step 4 needs to list properties and brands."""
    snapshot_id: int
    taken_at: datetime
    property_ids: tuple[int, ...]
    counts: dict
    meta: SnapshotMeta

    @property
    def items_count(self) -> int:
        return int(self.counts.get("products", 0)) + int(self.counts.get("offers", 0))

    def age(self, now: datetime) -> timedelta:
        return now - self.taken_at

    def covers(self, property_ids) -> bool:
        return {int(p) for p in property_ids} <= set(self.property_ids)


def _values(raw) -> tuple[str, ...]:
    """All non-empty values of a Bitrix property cell as stripped strings."""
    if raw is None:
        return ()
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            out.extend(_values(item))
        return tuple(out)
    value = _value(raw)
    if isinstance(value, list):
        return _values(value)
    if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
        return (str(value).strip(),)
    return ()


class CatalogReader(BitrixSiteReader):
    """Whole-catalog reader with arbitrary property ids.  Inherits the allowlist, throttle and batch scan."""

    def __init__(self, webhook_url: str, transport: Transport, **kwargs):
        super().__init__(webhook_url, transport, None, **kwargs)  # type: ignore[arg-type]

    def read_properties(self) -> list[dict]:
        found: list[dict] = []
        for iblock in (PRODUCT_IBLOCK, OFFER_IBLOCK):
            start = 0
            for _ in range(20):
                answer = self._call("catalog.productProperty.list", {
                    "select": ["id", "iblockId", "name", "code", "active", "propertyType", "multiple"],
                    "filter": {"iblockId": iblock}, "start": start})
                result = answer.get("result")
                rows = next((v for v in result.values() if isinstance(v, list)), None) if isinstance(result, dict) else None
                if rows is None:
                    raise SiteReadError("SITE_BAD_RESPONSE", "catalog.productProperty.list: нет списка")
                for row in rows:
                    pid = _int(row.get("id"))
                    if pid is None:
                        continue
                    found.append({"id": pid, "code": str(row.get("code") or ""), "name": str(row.get("name") or ""),
                                  "iblock": _int(row.get("iblockId")) or iblock, "type": str(row.get("propertyType") or ""),
                                  "multiple": str(row.get("multiple") or "N").upper() in {"Y", "TRUE", "1"},
                                  "active": str(row.get("active") or "Y").upper() in {"Y", "TRUE", "1"}})
                if answer.get("next") is None:
                    break
                start = int(answer["next"])
        return found

    def read_catalog(self, property_ids: set[int] | tuple[int, ...]) -> tuple[list[CatalogItem], dict]:
        ids = sorted({int(p) for p in property_ids})
        columns = [f"property{p}" for p in ids]
        products = self._scan("catalog.product.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "type", *columns],
            "filter": {"iblockId": PRODUCT_IBLOCK}, "order": {"id": "ASC"}}, "products")
        offers = self._scan("catalog.product.offer.list", {
            "select": ["id", "iblockId", "name", "active", "xmlId", "parentId", *columns],
            "filter": {"iblockId": OFFER_IBLOCK}, "order": {"id": "ASC"}}, "offers")
        parents = {_int(o.get("parentId")) for o in offers}
        items: list[CatalogItem] = []
        for kind, rows in (("product", products), ("offer", offers)):
            for row in rows:
                item_id = _int(row.get("id"))
                if item_id is None:
                    continue
                props = {}
                for pid in ids:
                    values = _values(row.get(f"property{pid}"))
                    if values:
                        props[pid] = values
                items.append(CatalogItem(
                    kind, item_id, str(row.get("name") or ""), str(row.get("active") or "Y").upper() in {"Y", "TRUE", "1"},
                    str(row.get("xmlId") or ""), _int(row.get("parentId")) if kind == "offer" else None,
                    kind == "product" and (str(row.get("type")) == "3" or item_id in parents), props))
        return items, {"products": len(products), "offers": len(offers)}

    def read_brands(self) -> list[dict]:
        rows = self._scan("catalog.product.list", {"select": ["id", "iblockId", "name"],
                                                    "filter": {"iblockId": BRAND_IBLOCK}, "order": {"id": "ASC"}}, "products")
        return [{"id": _int(r.get("id")), "name": str(r.get("name") or "")} for r in rows if _int(r.get("id")) is not None]

    def read_prices(self, item_ids: list[int], group_id: int) -> dict[int, tuple[Decimal | None, str | None]]:
        """BASE (or the chosen group) price of the given ids; more than one row per id is an error."""
        prices: dict[int, list[tuple[Decimal | None, str | None]]] = {}
        unique = sorted(set(item_ids))
        for start in range(0, len(unique), PAGE):
            chunk = unique[start:start + PAGE]
            for price in self._paged("catalog.price.list", {
                    "select": ["id", "productId", "catalogGroupId", "price", "currency"],
                    "filter": {"productId": chunk, "catalogGroupId": group_id}}, "prices"):
                pid = _int(price.get("productId"))
                if pid is not None:
                    prices.setdefault(pid, []).append((_decimal(price.get("price")), price.get("currency")))
        result = {}
        for pid, rows in prices.items():
            if len(rows) > 1:
                raise SiteReadError("SITE_PRICE_NOT_UNIQUE", f"{pid}")
            result[pid] = rows[0]
        return result


# --------------------------------------------------------------------------- (de)serialization

def items_to_json(items: list[CatalogItem]) -> bytes:
    rows = [{"k": "p" if i.kind == "product" else "o", "i": i.id, "n": i.name, "a": int(i.active), "x": i.xml_id,
             "pa": i.parent_id, "o": int(i.has_offers), "p": {str(k): list(v) for k, v in i.props.items()}} for i in items]
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()


def items_from_json(body: bytes) -> list[CatalogItem]:
    items = []
    for row in json.loads(body.decode()):
        items.append(CatalogItem("product" if row["k"] == "p" else "offer", int(row["i"]), row.get("n", ""), bool(row.get("a", 1)),
                                 row.get("x", ""), row.get("pa"), bool(row.get("o")),
                                 {int(k): tuple(v) for k, v in (row.get("p") or {}).items()}))
    return items


def meta_to_json(meta: SnapshotMeta) -> bytes:
    return json.dumps({"properties": meta.properties, "brands": meta.brands}, ensure_ascii=False, separators=(",", ":")).encode()


def meta_from_json(body: bytes) -> SnapshotMeta:
    data = json.loads(body.decode())
    return SnapshotMeta(list(data.get("properties", [])), list(data.get("brands", [])))


# --------------------------------------------------------------------------- cache

class SnapshotProvider:
    """Returns a fresh-enough snapshot or reads the site once (one reader at a time per process)."""

    def __init__(self, store, storage, reader_factory, now=lambda: datetime.now(timezone.utc)):
        self.store = store
        self.storage = storage
        self.reader_factory = reader_factory  # () -> CatalogReader | None
        self.now = now
        self._lock = threading.Lock()
        self._loaded: CatalogSnapshot | None = None

    def current(self, property_ids: set[int], max_age: timedelta, *, force: bool = False) -> CatalogSnapshot | None:
        """A snapshot with every wanted property, not older than ``max_age``; else read.  None = no reader configured."""
        wanted = {int(p) for p in property_ids}
        if not force:
            snap = self._cached(wanted)
            if snap is not None and snap.age(self.now()) <= max_age:
                return snap
        with self._lock:
            if not force:
                snap = self._cached(wanted)
                if snap is not None and snap.age(self.now()) <= max_age:
                    return snap
            reader = self.reader_factory()
            if reader is None:
                return None
            return self._read(reader, wanted | self._known_properties())

    def latest(self, property_ids: set[int] | None = None) -> CatalogSnapshot | None:
        """Newest stored snapshot (any age) for showing meta and age; None if there is none."""
        return self._cached({int(p) for p in property_ids or ()})

    def latest_info(self) -> SnapshotInfo | None:
        """Newest snapshot's header and metadata (any property set); reads only the small meta file."""
        record = self.store.latest_snapshot()
        if record is None:
            return None
        try:
            meta = meta_from_json(self.storage.read_snapshot(record["id"], "meta", record["meta_sha256"]))
        except (OSError, ValueError, KeyError):
            return None
        return SnapshotInfo(record["id"], record["taken_at"], tuple(record["property_ids"]), record["counts"], meta)

    def _known_properties(self) -> set[int]:
        record = self.store.latest_snapshot()
        return set(record["property_ids"]) if record else set()

    def _cached(self, wanted: set[int]) -> CatalogSnapshot | None:
        record = self.store.latest_snapshot()
        if record is None or not wanted <= set(record["property_ids"]):
            return None
        if self._loaded is not None and self._loaded.snapshot_id == record["id"]:
            return self._loaded
        try:
            items = items_from_json(self.storage.read_snapshot(record["id"], "items", record["items_sha256"]))
            meta = meta_from_json(self.storage.read_snapshot(record["id"], "meta", record["meta_sha256"]))
        except (OSError, ValueError, KeyError):
            return None
        self._loaded = CatalogSnapshot(record["id"], record["taken_at"], tuple(record["property_ids"]), items, meta, record["counts"])
        return self._loaded

    def _read(self, reader: CatalogReader, property_ids: set[int]) -> CatalogSnapshot:
        items, counts = reader.read_catalog(property_ids)
        meta = SnapshotMeta(reader.read_properties(), reader.read_brands())
        counts = {**counts, "brands": len(meta.brands), "properties": len(meta.properties), "requests": reader.requests}
        taken_at = self.now()
        items_body, meta_body = items_to_json(items), meta_to_json(meta)
        snapshot_id = self.store.add_snapshot(taken_at, sorted(property_ids), counts, items_body, meta_body, self.storage)
        self._loaded = CatalogSnapshot(snapshot_id, taken_at, tuple(sorted(property_ids)), items, meta, counts)
        return self._loaded


def index_by_value(items: list[CatalogItem], property_id: int) -> dict[str, list[CatalogItem]]:
    """Normalized property value -> items (every value of a multi-value property)."""
    index: dict[str, list[CatalogItem]] = {}
    for item in items:
        for value in item.values(property_id):
            key = normalize_key(value)
            if key:
                index.setdefault(key, []).append(item)
    return index
