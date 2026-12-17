"""Bounded HTTP fetchers with host allowlists (Google export, CBR, Yandex Disk, direct HTTPS URL)."""
from __future__ import annotations

import ipaddress
import re
import socket
from datetime import date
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


# ----------------------------------------------------------------------------- Yandex Disk (V2 §2.2)
# Checked 17.12.2026: cloud-api.yandex.net -> downloader.disk.yandex.ru -> 302 -> *.storage.yandex.net
YANDEX_API = "https://cloud-api.yandex.net/v1/disk/public/resources"
YANDEX_HOSTS = ("cloud-api.yandex.net", "downloader.disk.yandex.ru")
YANDEX_STORAGE_SUFFIX = ".storage.yandex.net"
YANDEX_PUBLIC_HOSTS = ("disk.yandex.ru", "disk.yandex.com", "yadi.sk")
YANDEX_KEY_RE = re.compile(r"^https://(?:disk\.yandex\.(?:ru|com)|yadi\.sk)/[di]/[A-Za-z0-9_-]{6,64}$")


def yandex_public_key(value: str) -> str:
    """A public link to a folder or a file.  Private links and tokens are not accepted."""
    text = (value or "").strip()
    if not YANDEX_KEY_RE.fullmatch(text):
        raise FetchError("YANDEX_LINK_INVALID", "нужна публичная ссылка вида https://disk.yandex.ru/d/…")
    return text


def _yandex_host_ok(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and parts.port in (None, 443) and not parts.username and (
        host in YANDEX_HOSTS or (host.endswith(YANDEX_STORAGE_SUFFIX) and host.count(".") >= 3))


def _get(session, url: str, *, params=None, timeout: float, stream: bool = False):
    import requests
    try:
        return session.get(url, params=params, timeout=timeout, allow_redirects=False, stream=stream)
    except requests.RequestException as error:
        raise FetchError("YANDEX_UNAVAILABLE", type(error).__name__) from None


def _yandex_json(session, url: str, params: dict, timeout: float) -> dict:
    if not _yandex_host_ok(url):
        raise FetchError("YANDEX_REDIRECT_NOT_ALLOWED", urlsplit(url).hostname or "")
    response = _get(session, url, params=params, timeout=timeout, stream=True)
    with response:
        if response.status_code in (401, 403):
            raise FetchError("YANDEX_ACCESS_DENIED", str(response.status_code))
        if response.status_code == 404:
            raise FetchError("YANDEX_NOT_FOUND", "ссылка или файл не найдены; ссылка должна быть публичной")
        if response.status_code != 200:
            raise FetchError("YANDEX_HTTP_ERROR", str(response.status_code))
        try:
            import json
            data = json.loads(_read_limited(response, 4 * 1024 * 1024).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise FetchError("YANDEX_BAD_RESPONSE", "ответ не JSON") from None
    if not isinstance(data, dict):
        raise FetchError("YANDEX_BAD_RESPONSE", "ответ не объект")
    return data


def yandex_list_files(public_key: str, *, session=None, timeout: float = 30.0, page: int = 200, max_pages: int = 10) -> list[dict]:
    """Files of a public folder (or the single file of a file link): name, path, size, modified.  Pages through the folder."""
    import requests
    session = session or requests.Session()
    key = yandex_public_key(public_key)
    files: list[dict] = []
    for index in range(max_pages):
        data = _yandex_json(session, YANDEX_API, {"public_key": key, "limit": page, "offset": index * page}, timeout)
        is_dir = data.get("type") == "dir"
        entries = (data.get("_embedded") or {}).get("items") if is_dir else [data]
        for entry in entries or []:
            if isinstance(entry, dict) and entry.get("type") == "file" and entry.get("name"):
                files.append({"name": str(entry["name"]), "path": str(entry.get("path") or "/" + str(entry["name"])),
                              "size": int(entry.get("size") or 0), "modified": str(entry.get("modified") or ""),
                              "is_root_file": not is_dir})
        if not is_dir or len(entries or []) < page:
            break
    return files


def fetch_yandex_file(public_key: str, path: str | None = None, *, session=None, timeout: float = 60.0,
                      limit: int = 20 * 1024 * 1024) -> bytes:
    import requests
    session = session or requests.Session()
    key = yandex_public_key(public_key)
    params = {"public_key": key}
    if path:
        params["path"] = path
    link = _yandex_json(session, YANDEX_API + "/download", params, timeout).get("href")
    if not isinstance(link, str):
        raise FetchError("YANDEX_BAD_RESPONSE", "нет ссылки на скачивание")
    url = link
    for _ in range(MAX_REDIRECTS + 1):
        if not _yandex_host_ok(url):
            raise FetchError("YANDEX_REDIRECT_NOT_ALLOWED", urlsplit(url).hostname or "")
        response = _get(session, url, timeout=timeout, stream=True)
        with response:
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get("Location", ""))
                continue
            if response.status_code in (401, 403):
                raise FetchError("YANDEX_ACCESS_DENIED", str(response.status_code))
            if response.status_code != 200:
                raise FetchError("YANDEX_HTTP_ERROR", str(response.status_code))
            if "text/html" in response.headers.get("Content-Type", ""):
                raise FetchError("YANDEX_ACCESS_DENIED", "страница вместо файла")
            return _read_limited(response, limit)
    raise FetchError("YANDEX_TOO_MANY_REDIRECTS")


# ----------------------------------------------------------------------------- direct HTTPS URL

def validate_public_url(url: str, *, resolver=socket.getaddrinfo) -> str:
    """HTTPS, no credentials, no IP literal, and every address of the host is public."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.username or parts.password or parts.port not in (None, 443):
        raise FetchError("URL_NOT_ALLOWED", "нужен адрес https:// без логина и пароля")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise FetchError("URL_NOT_ALLOWED", "адрес из цифр (IP) не разрешён")
    if host == "localhost" or "." not in host or host.endswith((".local", ".internal", ".localhost")):
        raise FetchError("URL_NOT_ALLOWED", "адрес локальной сети не разрешён")
    try:
        infos = resolver(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise FetchError("URL_UNAVAILABLE", "адрес не найден") from None
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise FetchError("URL_NOT_ALLOWED", "адрес ведёт в локальную сеть")
    return parts.geturl()


def fetch_url_file(url: str, *, session=None, resolver=socket.getaddrinfo, timeout: float = 60.0,
                   limit: int = 20 * 1024 * 1024) -> bytes:
    import requests
    session = session or requests.Session()
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        current = validate_public_url(current, resolver=resolver)
        try:
            response = session.get(current, timeout=timeout, allow_redirects=False, stream=True)
        except requests.RequestException as error:
            raise FetchError("URL_UNAVAILABLE", type(error).__name__) from None
        with response:
            if response.status_code in (301, 302, 303, 307, 308):
                current = urljoin(current, response.headers.get("Location", ""))
                continue
            if response.status_code in (401, 403):
                raise FetchError("URL_ACCESS_DENIED", str(response.status_code))
            if response.status_code != 200:
                raise FetchError("URL_HTTP_ERROR", str(response.status_code))
            if "text/html" in response.headers.get("Content-Type", ""):
                raise FetchError("URL_ACCESS_DENIED", "страница вместо файла")
            return _read_limited(response, limit)
    raise FetchError("URL_TOO_MANY_REDIRECTS")


# ----------------------------------------------------------------------------- choosing a file in a folder

def _fold(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").lower().replace("ё", "е")).strip()


def date_in_text(text: str) -> date | None:
    """Last dd.mm.yy[yy] date in a text («01.09.26.», «с 01.11.2026 г.»)."""
    found = None
    for day, month, year in re.findall(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})(?!\d)", str(text or "")):
        y = int(year) + (2000 if len(year) == 2 else 0)
        try:
            found = date(y, int(month), int(day))
        except ValueError:
            continue
    return found


def choose_file(items: list[dict], include_words: tuple[str, ...], exclude_words: tuple[str, ...] = ()) -> tuple[dict | None, list[dict]]:
    """Pick by words in the file name, never by position.  Several matches: the later price date wins.

    Returns (chosen or None, all candidates with their dates) so the operator can see the choice.
    """
    words = [_fold(w) for w in include_words if _fold(w)]
    stop = [_fold(w) for w in exclude_words if _fold(w)]
    candidates = []
    for item in items:
        name = _fold(item.get("name"))
        if words and not any(word in name for word in words):
            continue
        if any(word in name for word in stop):
            continue
        candidates.append({**item, "price_date": date_in_text(item.get("name", ""))})
    candidates.sort(key=lambda c: (c["price_date"] or date.min, c.get("modified", "")), reverse=True)
    return (candidates[0] if candidates else None), candidates
