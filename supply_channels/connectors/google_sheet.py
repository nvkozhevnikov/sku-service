"""Google Sheet export to XLSX.  Shares the fetch code of the price-list module (host list, redirects, limits)."""
from __future__ import annotations

import hashlib
import time
from typing import Callable

from universal_supplier.price_lists.fetch import FetchError, fetch_google_xlsx

from ..config import Limits
from ..errors import ChannelError
from ..storage import FileStore
from .base import ChannelRef, Fetched, PreviousVersion
from .http import Downloaded, finish, new_session

RETRY_CODES = ("GOOGLE_UNAVAILABLE", "GOOGLE_HTTP_ERROR", "GOOGLE_TOO_MANY_REDIRECTS")


class GoogleSheetConnector:
    """The export gives no modification time: freshness falls back to the fetch time, duplicates stop on sha256."""

    def __init__(self, limits: Limits, *, session=None, sleep: Callable[[float], None] = time.sleep):
        self.limits, self.session, self.sleep = limits, session or new_session(), sleep

    def fetch(self, channel: ChannelRef, previous: PreviousVersion | None, store: FileStore) -> Fetched | None:
        body = b""
        for attempt in range(self.limits.http_attempts):
            try:
                body = fetch_google_xlsx(channel.source_ref, session=self.session,
                                         timeout=self.limits.http_timeout_seconds, limit=self.limits.max_file_bytes)
                break
            except FetchError as error:
                if error.code not in RETRY_CODES or attempt + 1 == self.limits.http_attempts:
                    raise ChannelError(error.code, str(error)[:120]) from None
                self.sleep(2.0 * (attempt + 1))
        handle, temp = store.new_temp()
        with handle:
            handle.write(body)
        return finish(Downloaded(200, {}, len(body), hashlib.sha256(body).hexdigest(), temp), self.limits,
                      hint="xlsx", original_name=f"google-{channel.source_ref[:16]}.xlsx")
