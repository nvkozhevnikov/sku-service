"""Bounded HTTPS download: host list, no cross-host redirect, size limit, 3 attempts (ТЗ 5.5, 6.4, 6.7)."""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urljoin

from ..config import Limits
from ..errors import ChannelError
from ..safety import Resolver, check_size, check_url, sniff_format
from ..storage import FileStore
from .base import Fetched

MAX_REDIRECTS = 5
RETRY_STATUS = (429, 500, 502, 503, 504)


@dataclass(frozen=True)
class Downloaded:
    status: int
    headers: Mapping[str, str]
    size: int = 0
    sha256: str = ""
    temp_path: Path | None = None


def http_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def new_session():
    import requests
    session = requests.Session()
    session.trust_env = False  # no proxy from the environment: the host list is the only way out
    return session


def get_json(session, url: str, *, allowed_hosts: Iterable[str], params: Mapping[str, str], limits: Limits,
             sleep: Callable[[float], None] = time.sleep, resolver: Resolver | None = None) -> Any:
    """GET a small JSON answer (API metadata).  Same host rules and retries as a file download."""
    import requests
    last = "UNAVAILABLE"
    for attempt in range(limits.http_attempts):
        check_url(url, allowed_hosts, resolver=resolver)
        try:
            response = session.get(url, params=dict(params), timeout=limits.http_timeout_seconds,
                                   allow_redirects=False, headers={"Accept": "application/json"})
        except requests.RequestException as error:
            last = type(error).__name__
        else:
            if response.status_code in RETRY_STATUS:
                last = f"HTTP_{response.status_code}"
            elif response.status_code in (401, 403):
                raise ChannelError("ACCESS_DENIED", str(response.status_code))
            elif response.status_code == 404:
                raise ChannelError("SOURCE_NOT_FOUND")
            elif response.status_code != 200:
                raise ChannelError("HTTP_ERROR", str(response.status_code))
            else:
                if len(response.content) > 2 * 1024 * 1024:
                    raise ChannelError("RESPONSE_TOO_LARGE", "api answer")
                try:
                    return response.json()
                except ValueError:
                    raise ChannelError("API_BAD_JSON") from None
        if attempt + 1 < limits.http_attempts:
            sleep(2.0 * (attempt + 1))
    raise ChannelError("SOURCE_UNAVAILABLE", last)


def download(session, url: str, *, store: FileStore, limits: Limits, allowed_hosts: Iterable[str],
             redirect_hosts: Iterable[str] = (), headers: Mapping[str, str] | None = None,
             sleep: Callable[[float], None] = time.sleep, resolver: Resolver | None = None) -> Downloaded:
    """GET ``url`` into a temp file of ``store``.  304 returns without a file.  Redirects only inside the lists."""
    import requests
    permitted = {*allowed_hosts, *redirect_hosts}
    last = "UNAVAILABLE"
    for attempt in range(limits.http_attempts):
        current = url
        retry = False
        for _ in range(MAX_REDIRECTS + 1):
            check_url(current, permitted, resolver=resolver)
            try:
                response = session.get(current, headers=dict(headers or {}), timeout=limits.http_timeout_seconds,
                                       allow_redirects=False, stream=True)
            except requests.RequestException as error:
                last, retry = type(error).__name__, True
                break
            with response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    current = urljoin(current, response.headers.get("Location", ""))
                    continue
                if status == 304:
                    return Downloaded(304, response.headers)
                if status in RETRY_STATUS:
                    last, retry = f"HTTP_{status}", True
                    break
                if status in (401, 403):
                    raise ChannelError("ACCESS_DENIED", str(status))
                if status == 404:
                    raise ChannelError("SOURCE_NOT_FOUND")
                if status != 200:
                    raise ChannelError("HTTP_ERROR", str(status))
                if "text/html" in response.headers.get("Content-Type", "").lower():
                    raise ChannelError("HTML_INSTEAD_OF_FILE", "login or error page")
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > limits.max_file_bytes:
                    raise ChannelError("FILE_TOO_LARGE", declared)
                handle, temp = store.new_temp()
                digest, size = hashlib.sha256(), 0
                try:
                    with handle:
                        try:
                            for chunk in response.iter_content(64 * 1024):
                                size += len(chunk)
                                if size > limits.max_file_bytes:
                                    raise ChannelError("FILE_TOO_LARGE", f">{limits.max_file_bytes}")
                                digest.update(chunk)
                                handle.write(chunk)
                        except requests.RequestException as error:  # connection cut in the middle: try again
                            last, retry = type(error).__name__, True
                    if retry:
                        temp.unlink(missing_ok=True)
                        break
                except BaseException:
                    temp.unlink(missing_ok=True)
                    raise
                return Downloaded(200, response.headers, size, digest.hexdigest(), temp)
        else:
            raise ChannelError("TOO_MANY_REDIRECTS")
        if retry and attempt + 1 < limits.http_attempts:
            sleep(2.0 * (attempt + 1))
    raise ChannelError("SOURCE_UNAVAILABLE", last)


def finish(downloaded: Downloaded, limits: Limits, *, hint: str | None, original_name: str = "",
           remote_modified_at: datetime | None = None, extra: dict | None = None) -> Fetched:
    """Check size and format of a downloaded temp file by its content; drop the temp file on any refusal."""
    assert downloaded.temp_path is not None
    try:
        check_size(downloaded.size, limits)
        with open(downloaded.temp_path, "rb") as source:
            fmt = sniff_format(source.read(8192))
        if hint:
            expected = "xml" if hint in ("yml", "xml") else hint
            if fmt != expected:
                raise ChannelError("FORMAT_MISMATCH", f"passport says {hint}, content is {fmt}")
    except BaseException:
        downloaded.temp_path.unlink(missing_ok=True)
        raise
    headers = downloaded.headers
    return Fetched(downloaded.temp_path, downloaded.size, downloaded.sha256, fmt, etag=headers.get("ETag"),
                   remote_modified_at=remote_modified_at or http_date(headers.get("Last-Modified")),
                   original_name=original_name, extra=extra or {})
