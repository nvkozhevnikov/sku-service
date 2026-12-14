"""Bounded HTTP fetchers with host allowlists (Google export, CBR)."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

GOOGLE_EXPORT = "https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx"
GOOGLE_HOSTS = ("docs.google.com",)
GOOGLE_REDIRECT_SUFFIX = ".googleusercontent.com"
MAX_REDIRECTS = 5


class FetchError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def google_export_url(sheet_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sheet_id or ""):
        raise FetchError("GOOGLE_SHEET_ID_INVALID")
    return GOOGLE_EXPORT.format(sheet_id=sheet_id)


def google_sheet_url(sheet_id: str) -> str:
    """Human link to the sheet (opens in the browser; SKU never edits it)."""
    google_export_url(sheet_id)  # same ID validation
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def _google_host_ok(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and parts.port in (None, 443) and (
        host in GOOGLE_HOSTS or (host.endswith(GOOGLE_REDIRECT_SUFFIX) and host.count(".") >= 2))


def _read_limited(response, limit: int) -> bytes:
    chunks, total = [], 0
    for chunk in response.iter_content(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise FetchError("RESPONSE_TOO_LARGE", str(limit))
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_google_xlsx(sheet_id: str, *, session=None, timeout: float = 60.0, limit: int = 20 * 1024 * 1024) -> bytes:
    import requests
    session = session or requests.Session()
    url = google_export_url(sheet_id)
    for _ in range(MAX_REDIRECTS + 1):
        if not _google_host_ok(url):
            raise FetchError("GOOGLE_REDIRECT_NOT_ALLOWED", urlsplit(url).hostname or "")
        try:
            response = session.get(url, timeout=timeout, allow_redirects=False, stream=True)
        except requests.RequestException as error:
            raise FetchError("GOOGLE_UNAVAILABLE", type(error).__name__) from None
        with response:
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get("Location", ""))
                continue
            if response.status_code in (401, 403):
                raise FetchError("GOOGLE_ACCESS_DENIED", str(response.status_code))
            if response.status_code != 200:
                raise FetchError("GOOGLE_HTTP_ERROR", str(response.status_code))
            content_type = response.headers.get("Content-Type", "")
            if "text/html" in content_type:
                raise FetchError("GOOGLE_ACCESS_DENIED", "страница входа вместо файла")
            return _read_limited(response, limit)
    raise FetchError("GOOGLE_TOO_MANY_REDIRECTS")


def cbr_transport(url: str, *, session=None, timeout: float = 20.0) -> bytes:
    import requests
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "www.cbr.ru" or parts.path != "/scripts/XML_daily.asp":
        raise FetchError("CBR_URL_NOT_ALLOWED")
    session = session or requests.Session()
    response = session.get(url, timeout=timeout, allow_redirects=False, stream=True)
    with response:
        if response.status_code != 200:
            raise FetchError("CBR_HTTP_ERROR", str(response.status_code))
        return _read_limited(response, 256 * 1024)
