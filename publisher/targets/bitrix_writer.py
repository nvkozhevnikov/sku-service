"""The only code that changes a price on the site, through the write webhook (ТЗ E2.1 §3, §7).

``catalog.price.update`` changes an existing record; ``catalog.price.add`` creates the first BASE of a card without prices
(ADR-037).  Nothing here deletes.  One price record per call.  A write is never repeated by this class; it reports what the site said and the
executor reads the truth back.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable, Mapping

from universal_supplier.price_lists.site_reader import SiteReadError, form_pairs, validate_webhook

from ..prices.model import price_text
from ..sources.site import read_webhook_file

UPDATE_METHOD, ADD_METHOD = "catalog.price.update", "catalog.price.add"
SECRET_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
AUTH_WORDS = ("access denied", "accessdenied", "insufficient_scope", "no_auth", "invalid_credentials", "expired_token", "invalid_token",
              "user_access_error", "authorization", "2003400000", "20034030002", "20034030003", "method_not_found")
LIMIT_WORDS = ("query_limit", "operation_time_limit", "too many requests", "overload_limit")
# Answers given before the method runs, or by its own checks: the price was not changed by this request.
_TYPE_OF_STATUS = {401: "auth", 403: "auth", 404: "auth", 429: "limit"}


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
        return self._send(UPDATE_METHOD, {"id": price_id, "fields": {"price": price_text(price), "currency": "RUB"}})

    def add(self, product_id: int, group: int, price: Decimal) -> WriteAnswer:
        """Create one price record in rubles.  ``unknown`` means the site may or may not have created it."""
        if any(not isinstance(i, int) or i < 1 for i in (product_id, group)) or not price.is_finite() or price <= 0:
            raise ValueError("a new price needs a product id, a price type and a positive price")
        return self._send(ADD_METHOD, {"fields": {"productId": product_id, "catalogGroupId": group, "price": price_text(price), "currency": "RUB"}})

    def _send(self, method: str, payload: dict) -> WriteAnswer:
        self._wait()
        self.writes += 1
        try:
            status, body = self._post(self._base + method + "/", form_pairs(payload))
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
