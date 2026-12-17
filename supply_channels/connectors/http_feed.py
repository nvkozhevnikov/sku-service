"""HTTP feed by link (YML, XML or CSV).  ``ETag`` / ``Last-Modified`` keep the request cheap (ТЗ 6.4)."""
from __future__ import annotations

import time
from typing import Callable

from ..config import Limits
from ..safety import Resolver
from ..storage import FileStore
from .base import ChannelRef, Fetched, PreviousVersion
from .http import download, finish, new_session


class HttpFeedConnector:
    def __init__(self, limits: Limits, *, session=None, sleep: Callable[[float], None] = time.sleep,
                 resolver: Resolver | None = None):
        self.limits, self.session, self.sleep, self.resolver = limits, session or new_session(), sleep, resolver

    def fetch(self, channel: ChannelRef, previous: PreviousVersion | None, store: FileStore) -> Fetched | None:
        headers = {"Accept": "*/*", "User-Agent": "sku-supply-channels/1"}
        if previous and previous.etag:
            headers["If-None-Match"] = previous.etag
        elif previous and previous.remote_modified_at:
            headers["If-Modified-Since"] = previous.remote_modified_at.strftime("%a, %d %b %Y %H:%M:%S GMT")
        result = download(self.session, channel.source_ref, store=store, limits=self.limits,
                          allowed_hosts=channel.allowed_hosts, headers=headers, sleep=self.sleep, resolver=self.resolver)
        if result.status == 304:
            return None
        return finish(result, self.limits, hint=channel.file_format)
