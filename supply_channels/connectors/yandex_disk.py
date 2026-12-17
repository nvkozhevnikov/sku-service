"""Yandex.Disk public link: API ``public/resources`` (metadata) and ``public/resources/download`` (ТЗ 6.4).

No OAuth: a closed folder needs a token from runtime-secrets, which is not implemented (question 15.16 is open).
Hosts: the API host is fixed.  The download host in the answer is checked against a short list plus the passport
list.  The list in the ТЗ (``downloader.disk.yandex.ru``) does not match the documentation example
(``downloader.dst.yandex.ru``), so both are known and a new host must be added to the passport by a person (ADR-029).
"""
from __future__ import annotations

import fnmatch
import time
from datetime import datetime, timezone
from typing import Callable
from urllib.parse import urlsplit

from ..config import Limits
from ..errors import ChannelError
from ..safety import Resolver
from ..storage import FileStore
from .base import ChannelRef, Fetched, PreviousVersion
from .http import download, finish, get_json, new_session

API_HOST = "cloud-api.yandex.net"
API_BASE = f"https://{API_HOST}/v1/disk/public/resources"
PUBLIC_LINK_HOSTS = ("disk.yandex.ru", "disk.yandex.com", "yadi.sk")
DEFAULT_DOWNLOAD_HOSTS = ("downloader.disk.yandex.ru", "downloader.dst.yandex.ru")
FOLDER_PAGE = 100


def _modified(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class YandexDiskConnector:
    def __init__(self, limits: Limits, *, session=None, sleep: Callable[[float], None] = time.sleep,
                 resolver: Resolver | None = None):
        self.limits, self.session, self.sleep, self.resolver = limits, session or new_session(), sleep, resolver

    def _meta(self, link: str, path: str | None, offset: int = 0) -> dict:
        params = {"public_key": link, "limit": str(FOLDER_PAGE), "offset": str(offset), "sort": "-modified"}
        if path:
            params["path"] = path
        answer = get_json(self.session, API_BASE, allowed_hosts=[API_HOST], params=params, limits=self.limits,
                          sleep=self.sleep, resolver=self.resolver)
        if not isinstance(answer, dict):
            raise ChannelError("API_BAD_JSON")
        return answer

    def _pick_file(self, link: str, mask: str) -> tuple[dict, str | None]:
        """Return (file metadata, path inside the public folder or None for a public file)."""
        root = self._meta(link, None)
        if root.get("type") == "file":
            return root, None
        if root.get("type") != "dir":
            raise ChannelError("YANDEX_BAD_RESOURCE", str(root.get("type"))[:20])
        pattern = mask or "*"
        offset, best = 0, None
        while True:
            page = root if offset == 0 else self._meta(link, None, offset)
            embedded = page.get("_embedded") or {}
            items = embedded.get("items") or []
            for item in items:
                if item.get("type") != "file" or not fnmatch.fnmatch(str(item.get("name", "")).lower(), pattern.lower()):
                    continue
                if best is None or (_modified(item.get("modified")) or datetime.min.replace(tzinfo=timezone.utc)) > \
                        (_modified(best.get("modified")) or datetime.min.replace(tzinfo=timezone.utc)):
                    best = item
            offset += len(items)
            if not items or offset >= int(embedded.get("total") or 0):
                break
        if best is None:
            raise ChannelError("YANDEX_NO_MATCHING_FILE", pattern[:80])
        return best, "/" + str(best["name"])

    def fetch(self, channel: ChannelRef, previous: PreviousVersion | None, store: FileStore) -> Fetched | None:
        link = channel.source_ref
        if urlsplit(link).scheme != "https" or (urlsplit(link).hostname or "").lower() not in PUBLIC_LINK_HOSTS:
            raise ChannelError("YANDEX_LINK_NOT_ALLOWED", (urlsplit(link).hostname or "")[:80])
        meta, path = self._pick_file(link, channel.file_mask)
        modified = _modified(meta.get("modified"))
        size = int(meta.get("size") or 0)
        if size > self.limits.max_file_bytes:
            raise ChannelError("FILE_TOO_LARGE", str(size))
        meta_sha = str(meta.get("sha256") or "").lower()
        if previous and previous.sha256 and meta_sha == previous.sha256:
            return None  # Disk says the content is the one we already have
        if previous and previous.remote_modified_at and modified and modified <= previous.remote_modified_at \
                and (not meta_sha or meta_sha == previous.sha256):
            return None
        params = {"public_key": link}
        if path:
            params["path"] = path
        answer = get_json(self.session, API_BASE + "/download", allowed_hosts=[API_HOST], params=params,
                          limits=self.limits, sleep=self.sleep, resolver=self.resolver)
        href = answer.get("href") if isinstance(answer, dict) else None
        if not isinstance(href, str) or not href:
            raise ChannelError("YANDEX_NO_DOWNLOAD_LINK")
        hosts = (*DEFAULT_DOWNLOAD_HOSTS, *channel.allowed_hosts)
        host = (urlsplit(href).hostname or "").lower()
        if host not in hosts:
            raise ChannelError("YANDEX_DOWNLOAD_HOST_NOT_ALLOWED", host[:120])
        result = download(self.session, href, store=store, limits=self.limits, allowed_hosts=hosts,
                          sleep=self.sleep, resolver=self.resolver)
        return finish(result, self.limits, hint=channel.file_format, original_name=str(meta.get("name") or ""),
                      remote_modified_at=modified)
