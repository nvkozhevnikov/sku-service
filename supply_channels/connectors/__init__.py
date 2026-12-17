"""Connectors: ``http_feed``, ``yandex_disk``, ``google_sheet``; ``manual_upload`` is a receiver, not a poller."""
from __future__ import annotations

from ..config import Limits
from .base import ChannelRef, Connector, Fetched, PreviousVersion
from .google_sheet import GoogleSheetConnector
from .http_feed import HttpFeedConnector
from .manual_upload import receive_upload
from .yandex_disk import YandexDiskConnector

POLLING = ("http_feed", "yandex_disk", "google_sheet")


def build_connector(name: str, limits: Limits, **kwargs) -> Connector:
    if name == "http_feed":
        return HttpFeedConnector(limits, **kwargs)
    if name == "yandex_disk":
        return YandexDiskConnector(limits, **kwargs)
    if name == "google_sheet":
        kwargs.pop("resolver", None)
        return GoogleSheetConnector(limits, **kwargs)
    raise ValueError(f"no polling connector {name!r}")


__all__ = ["ChannelRef", "Connector", "Fetched", "PreviousVersion", "GoogleSheetConnector", "HttpFeedConnector",
           "YandexDiskConnector", "receive_upload", "build_connector", "POLLING"]
