"""Whole product cards of the site through the read-only webhook.  Only ``*.list`` methods.

Two passes.  The list of IDs is read first and checked against the site's own total.  Then the cards are
asked for by those IDs, 50 at a time, so a product added or deleted meanwhile cannot shift the pages.
A page takes the site about 3 s (it returns ~940 properties per card): the whole catalog is 20-30 minutes.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterator

from universal_supplier.price_lists.catalog import PRODUCT_IBLOCK, CatalogReader
from universal_supplier.price_lists.site_reader import PAGE, SiteReadError

from .registry import KEY_PROPERTIES, P_ARTICLE_HIDDEN, P_MANUFACTURER, P_SUPPLIER_ARTICLE, supplier_for_property

RETRY_CODES = frozenset({"SITE_UNAVAILABLE", "SITE_HTTP_ERROR", "SITE_API_ERROR"})
ATTEMPTS = 5


class SiteCatalogReader:
    def __init__(self, reader_factory: Callable[[], CatalogReader], *, workers: int = 2, sleep=time.sleep):
        self.reader_factory, self.workers, self.sleep = reader_factory, max(1, min(4, workers)), sleep
        self.local = threading.local()  # a reader keeps its own pause between requests: one per thread

    def _reader(self) -> CatalogReader:
        if not hasattr(self.local, "reader"):
            self.local.reader = self.reader_factory()
        return self.local.reader

    def _retry(self, action):
        for attempt in range(ATTEMPTS):
            try:
                return action()
            except SiteReadError as error:
                if error.code not in RETRY_CODES | {"SITE_SNAPSHOT_INCOMPLETE"} or attempt == ATTEMPTS - 1:
                    raise
                self.sleep(min(2.0 * 2 ** attempt, 30.0))

    def metadata(self) -> tuple[list[dict], list[dict], list[dict]]:
        reader = self._reader()
        properties = [p for p in self._retry(reader.read_properties) if p["iblock"] == PRODUCT_IBLOCK]
        sections = self._retry(lambda: reader._paged("catalog.section.list", {
            "select": ["id", "iblockId", "name", "code", "iblockSectionId"], "filter": {"iblockId": PRODUCT_IBLOCK}}, "sections"))
        brands = self._retry(reader.read_brands)
        if not properties or not sections or not brands:
            raise SiteReadError("SITE_BAD_RESPONSE", "нет свойств, разделов или брендов")
        missing = set(KEY_PROPERTIES) - {p["id"] for p in properties}
        if missing:
            raise SiteReadError("SITE_BAD_RESPONSE", f"нет свойств {sorted(missing)}")
        return properties, sections, brands

    def product_ids(self) -> list[int]:
        rows = self._retry(lambda: self._reader()._scan("catalog.product.list", {
            "select": ["id", "iblockId"], "filter": {"iblockId": PRODUCT_IBLOCK}, "order": {"id": "ASC"}}, "products"))
        return sorted(int(row["id"]) for row in rows)

    def _page(self, ids: list[int], select: list[str]) -> list[dict]:
        def read():
            answer = self._reader()._call("catalog.product.list", {
                "select": select, "filter": {"iblockId": PRODUCT_IBLOCK, "id": ids}, "order": {"id": "ASC"}, "start": 0})
            return self._reader()._page(answer.get("result"), "catalog.product.list", "products")
        rows = self._retry(read)
        got = [int(row["id"]) for row in rows]
        # An ignored filter or a repeated row must stop the read, not fill the registry with other products.
        if len(set(got)) != len(got) or not set(got) <= set(ids):
            raise SiteReadError("SITE_BAD_RESPONSE", "сайт вернул не те карточки")
        if any(f"property{number}" not in row for row in rows for number in KEY_PROPERTIES):
            raise SiteReadError("SITE_BAD_RESPONSE", "в карточке нет поля артикула, бренда или модели")
        return rows

    def products(self, ids: list[int], properties: list[dict]) -> Iterator[list[dict]]:
        """Pages in ID order.  At most two pages per worker wait in memory."""
        explicit = {*KEY_PROPERTIES, P_ARTICLE_HIDDEN, P_SUPPLIER_ARTICLE, P_MANUFACTURER}
        explicit |= {p["id"] for p in properties if supplier_for_property(p["code"])}
        # "*" leaves out some hidden properties, so the identity ones are named as well.
        select = ["id", "iblockId", "*", *(f"property{number}" for number in sorted(explicit))]
        chunks = [ids[i:i + PAGE] for i in range(0, len(ids), PAGE)]
        with ThreadPoolExecutor(self.workers, thread_name_prefix="site-catalog") as pool:
            waiting: deque = deque()
            try:
                for chunk in chunks:
                    waiting.append(pool.submit(self._page, chunk, select))
                    if len(waiting) >= self.workers * 2:
                        yield waiting.popleft().result()
                while waiting:
                    yield waiting.popleft().result()
            finally:
                for future in waiting:
                    future.cancel()


