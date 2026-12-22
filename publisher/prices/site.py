"""Price rows of the site: the reader (read webhook) and the one-method writer (write webhook), ТЗ E2.1 §3, §7.

Reader: every price row of an element is read, not only BASE, so a write can prove that nothing else moved.  The site
skips unknown filter keys silently, therefore every answer is filtered again here.

Writer: one method, ``catalog.price.update``, one price record per call, two fields.  A write is never repeated by this
class; it reports what the site said and the executor reads the truth back.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable, Mapping

from universal_supplier.price_lists.site_reader import SiteReadError, Transport, _int, _value, form_pairs, validate_webhook

from ..domain import types as t
from ..sources.site import OFFER_IBLOCK, PRODUCT_IBLOCK, SiteClient, read_webhook_file
from .model import price_text

EXPECTED_BASE_GROUP = 1
CHUNK, PAGE, MAX_PAGES = 50, 50, 200
UPDATE_METHOD = "catalog.price.update"
SECRET_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
AUTH_WORDS = ("access denied", "accessdenied", "insufficient_scope", "no_auth", "invalid_credentials", "expired_token", "invalid_token",
              "user_access_error", "authorization", "2003400000", "20034030002", "20034030003", "method_not_found")
LIMIT_WORDS = ("query_limit", "operation_time_limit", "too many requests", "overload_limit")
# Answers given before the method runs, or by its own checks: the price was not changed by this request.
_TYPE_OF_STATUS = {401: "auth", 403: "auth", 404: "auth", 429: "limit"}


@dataclass(frozen=True)
class PriceRow:
    id: int
    product_id: int
    group_id: int
    price: Decimal | None
    currency: str
    ranged: bool                                 # a quantity range is set, or the site did not say

    @property
    def signature(self) -> tuple:
        return self.id, self.product_id, self.group_id, self.price, self.currency, self.ranged


@dataclass(frozen=True)
class Element:
    ref: t.TargetRef
    name: str
    active: bool
    parent_id: str | None
    has_offers: bool
    url: str = ""


@dataclass(frozen=True)
class BaseType:
    id: int | None
    name: str = ""
    problem: str = ""


def _number(raw) -> Decimal | None:
    from .model import MAX_PRICE
    try:
        value = Decimal(str(raw))
    except ArithmeticError:
        return None
    return value if value.is_finite() and abs(value) <= MAX_PRICE else None


class PriceReader(SiteClient):
    def _all_rows(self, method: str, payload: dict, key: str) -> list[dict]:
        rows: list[dict] = []
        for page in range(MAX_PAGES):
            answer = self._call(method, {**payload, "start": page * PAGE})
            result = answer.get("result")
            part = result.get(key) if isinstance(result, dict) else None
            if not isinstance(part, list):
                raise SiteReadError("SITE_BAD_RESPONSE", f"{method}: нет {key}")
            rows += [r for r in part if isinstance(r, dict)]
            total = _int(answer.get("total"))
            if len(part) < PAGE or (total is not None and len(rows) >= total):
                return rows
        raise SiteReadError("SITE_TOO_MANY_PAGES", method)

    def base_type(self) -> BaseType:
        rows = self._all_rows("catalog.priceType.list", {"select": ["id", "name", "base"], "order": {"id": "ASC"}}, "priceTypes")
        base = [r for r in rows if str(_value(r.get("base"))).upper() in ("Y", "TRUE", "1")]
        if len(base) != 1:
            return BaseType(None, problem="сайт не назвал ровно один базовый тип цены")
        found = _int(base[0].get("id"))
        if found != EXPECTED_BASE_GROUP:
            return BaseType(None, str(base[0].get("name") or ""), f"базовый тип цены — {found}, ожидался {EXPECTED_BASE_GROUP}")
        return BaseType(found, str(base[0].get("name") or ""))

    def price_rows(self, ids: Iterable[str]) -> dict[str, list[PriceRow]]:
        wanted = sorted({int(i) for i in ids if str(i).isdigit()})
        result: dict[str, list[PriceRow]] = {str(i): [] for i in wanted}
        for start in range(0, len(wanted), CHUNK):
            chunk = wanted[start:start + CHUNK]
            seen: set[int] = set()
            for row in self._all_rows("catalog.price.list", {
                    "select": ["id", "productId", "catalogGroupId", "price", "currency", "quantityFrom", "quantityTo"],
                    "filter": {"productId": chunk}, "order": {"id": "ASC"}}, "prices"):
                price_id, product_id, group = _int(row.get("id")), _int(row.get("productId")), _int(row.get("catalogGroupId"))
                if price_id is None or product_id is None or group is None:
                    raise SiteReadError("SITE_BAD_RESPONSE", "catalog.price.list: строка без id")
                if product_id not in chunk or price_id in seen:
                    continue
                seen.add(price_id)
                ranged = "quantityFrom" not in row or "quantityTo" not in row or any(
                    _value(row[k]) not in (None, "", 0, "0") for k in ("quantityFrom", "quantityTo"))
                result[str(product_id)].append(PriceRow(price_id, product_id, group, _number(row.get("price")),
                                                        str(row.get("currency") or "").upper(), ranged))
        return result

    def parents_with_offers(self) -> set[str]:
        rows = self._all_rows("catalog.product.offer.list", {"select": ["id", "iblockId", "parentId"], "filter": {"iblockId": OFFER_IBLOCK},
                                                              "order": {"id": "ASC"}}, "offers")
        return {str(p) for p in (_int(r.get("parentId")) for r in rows) if p is not None}

    def elements(self, refs: Iterable[t.TargetRef], parents_with_offers: set[str]) -> dict[t.TargetRef, Element]:
        refs = list(dict.fromkeys(refs))
        found: dict[t.TargetRef, Element] = {}
        for kind, method, key, iblock, extra in (
                (t.KIND_PRODUCT, "catalog.product.list", "products", PRODUCT_IBLOCK, ["type", "code"]),
                (t.KIND_OFFER, "catalog.product.offer.list", "offers", OFFER_IBLOCK, ["parentId"])):
            ids = [int(r.id) for r in refs if r.kind == kind and r.id.isdigit()]
            for start in range(0, len(ids), CHUNK):
                chunk = ids[start:start + CHUNK]
                for row in self._all_rows(method, {"select": ["id", "iblockId", "name", "active", *extra],
                                                   "filter": {"id": chunk, "iblockId": iblock}, "order": {"id": "ASC"}}, key):
                    item_id = _int(row.get("id"))
                    if item_id not in chunk or _int(row.get("iblockId")) != iblock:
                        continue
                    parent = _int(row.get("parentId")) if kind == t.KIND_OFFER else None
                    ref = t.TargetRef(kind, str(item_id))
                    found[ref] = Element(ref, str(row.get("name") or ""), str(row.get("active")).upper() in ("Y", "TRUE", "1"),
                                         str(parent) if parent is not None else None,
                                         kind == t.KIND_PRODUCT and (str(row.get("type")) == "3" or str(item_id) in parents_with_offers))
        return found


def base_row(rows: list[PriceRow], base_group: int) -> tuple[PriceRow | None, str]:
    """The single writable BASE row, or a code (ТЗ E2.1 §4.3)."""
    base = [r for r in rows if r.group_id == base_group]
    if not base:
        return None, "MISSING_BASE_PRICE"
    if len(base) > 1 or base[0].ranged or base[0].price is None:
        return None, "AMBIGUOUS_BASE_PRICE"
    if base[0].currency != "RUB":
        return None, "SITE_CURRENCY"
    return base[0], ""


def element_problem(element: Element | None, ref: t.TargetRef, parent_id: str | None) -> str:
    if element is None:
        return "TARGET_NOT_FOUND"
    if not element.active:
        return "TARGET_INACTIVE"
    if ref.kind == t.KIND_PRODUCT and element.has_offers:
        return "NEEDS_OFFER_MATCH"
    if ref.kind == t.KIND_OFFER and (element.parent_id is None or (parent_id is not None and element.parent_id != parent_id)):
        return "PARENT_MISMATCH"
    return ""


# ------------------------------------------------------------------ writer

@dataclass(frozen=True)
class WriteAnswer:
    kind: str                                    # ok | rejected | auth | limit | unknown
    status: int | None = None
    error: str = ""

    def as_dict(self) -> dict:
        return {"kind": self.kind, "http_status": self.status, "error": self.error}


# post(url, form pairs) -> (HTTP status, decoded JSON or None); a network failure raises
Post = Callable[[str, list], tuple[int, object]]


def requests_post(timeout: float = 30.0) -> Post:
    import requests

    def call(url: str, pairs: list) -> tuple[int, object]:
        response = requests.post(url, data=pairs, timeout=timeout, allow_redirects=False, headers={"Accept": "application/json"})
        try:
            body = response.json() if len(response.content) <= 1024 * 1024 else None
        except ValueError:
            body = None
        return response.status_code, body
    return call


def clean_error(*parts: object) -> str:
    """Error text of the site, short and without anything that looks like a link or a token."""
    text = " ".join(str(p) for p in parts if p not in (None, ""))
    text = re.sub(r"(https?://|/rest/)\S+", "[адрес скрыт]", text)
    return re.sub(r"\s+", " ", re.sub(r"[A-Za-z0-9]{16,}", "[скрыто]", text)).strip()[:200]


class PriceWriter:
    def __init__(self, webhook_url: str, post: Post | None = None, *, min_interval: float = 0.55, sleep=time.sleep, monotonic=time.monotonic):
        self._base = validate_webhook(webhook_url)
        self._post = post or requests_post()
        self._min_interval, self._sleep, self._monotonic, self._last = min_interval, sleep, monotonic, None
        self.writes = 0

    def _wait(self) -> None:
        if self._last is not None and (rest := self._min_interval - (self._monotonic() - self._last)) > 0:
            self._sleep(rest)
        self._last = self._monotonic()

    def update(self, price_id: int, price: Decimal) -> WriteAnswer:
        """Send one BASE price in rubles.  ``unknown`` means the site may or may not have stored it."""
        if not isinstance(price_id, int) or price_id < 1 or not price.is_finite() or price <= 0:
            raise ValueError("price update needs a record id and a positive price")
        self._wait()
        self.writes += 1
        try:
            status, body = self._post(self._base + UPDATE_METHOD + "/", form_pairs(
                {"id": price_id, "fields": {"price": price_text(price), "currency": "RUB"}}))
        except Exception as error:                   # noqa: BLE001 - the text of a transport error may hold the URL
            return WriteAnswer("unknown", None, type(error).__name__)
        return classify(status, body)

    def method_available(self, method: str = UPDATE_METHOD) -> bool | None:
        """``method.get`` only describes a method.  None: the site did not answer the question."""
        self._wait()
        try:
            status, body = self._post(self._base + "method.get/", form_pairs({"name": method}))
        except Exception:                            # noqa: BLE001
            return None
        result = body.get("result") if status == 200 and isinstance(body, dict) else None
        if not isinstance(result, Mapping) or "isAvailable" not in result:
            return None
        return bool(result.get("isExisting")) and bool(result["isAvailable"])


def classify(status: int, body: object) -> WriteAnswer:
    error = ""
    if isinstance(body, dict) and body.get("error") not in (None, ""):
        error = clean_error(body.get("error"), body.get("error_description"))
    elif isinstance(body, dict) and "error" in body:
        error = clean_error(body.get("error_description")) or "ошибка без кода"
    low = error.casefold()
    if any(word in low for word in LIMIT_WORDS):
        return WriteAnswer("limit", status, error)
    if any(word in low for word in AUTH_WORDS):
        return WriteAnswer("auth", status, error)
    if status in _TYPE_OF_STATUS:
        return WriteAnswer(_TYPE_OF_STATUS[status], status, error)
    if error and (status == 200 or 400 <= status < 500):
        return WriteAnswer("rejected", status, error)
    if status == 200 and isinstance(body, dict) and body.get("result"):
        return WriteAnswer("ok", status)
    return WriteAnswer("unknown", status, error)


# ------------------------------------------------------------------ secrets

class SecretError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def secrets_dir(env: Mapping[str, str] | None = None) -> Path:
    return Path((os.environ if env is None else env).get("PUBLISHER_SECRETS_DIR") or "/run/secrets")


def write_webhook(directory: Path, name: str | None, read_url: str | None, base_url: str | None) -> str:
    """The write webhook of the target.  It must exist, point at the target's fixed host and differ from the read one."""
    if not name or not SECRET_NAME.match(name) or name in (".", ".."):
        raise SecretError("SECRET_MISSING")
    try:
        url = read_webhook_file(str(directory / name))
    except OSError:
        raise SecretError("SECRET_MISSING") from None
    if not url:
        raise SecretError("SECRET_MISSING")
    try:
        url = validate_webhook(url)
    except SiteReadError:
        raise SecretError("SECRET_INVALID") from None
    if (base_url or "").rstrip("/") != "https://sterbrust.com":
        raise SecretError("SECRET_INVALID")
    if read_url and validate_webhook(read_url) == url:
        raise SecretError("SECRET_SAME_AS_READ")
    return url
