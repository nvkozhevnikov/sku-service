"""Channel passport (ТЗ 6.9, appendix A): validation of the operator's form into table fields.

The form text is data; every value is checked against a closed list or a pattern before it reaches SQL.
"""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from .connectors.yandex_disk import PUBLIC_LINK_HOSTS
from .errors import ChannelError
from .safety import normalize_host

KINDS = ("SITE_CRAWL", "HTTP_FEED", "FILE_DRIVE", "FILE_EMAIL", "MANUAL_UPLOAD", "API")
CONNECTORS = {"HTTP_FEED": ("http_feed",), "FILE_DRIVE": ("yandex_disk", "google_sheet"), "MANUAL_UPLOAD": ("manual_upload",)}
FORMATS = ("xlsx", "csv", "yml", "xml")
PRICE_TYPES = ("RRP", "retail", "wholesale", "dealer", "promo", "unknown")
CURRENCIES = ("RUB", "USD", "EUR", "CNY")
WRITER_MODES = ("external", "file_target", "publisher")
FREQUENCY_HOURS = {"hourly": 1, "daily": 24, "weekly": 168, "biweekly": 336, "manual": None}
SHEET_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MASK = re.compile(r"^[^/\\\x00-\x1f]{0,200}$")


def _flag(values: Mapping[str, str], name: str) -> bool:
    return values.get(name, "") in ("on", "1", "yes", "true")


def _tri(values: Mapping[str, str], name: str) -> bool | None:
    raw = values.get(name, "")
    return {"yes": True, "no": False}.get(raw)


def build_passport(values: Mapping[str, str]) -> dict[str, Any]:
    """Return ``supplier_channels`` columns from a form.  Raises ``ChannelError`` with a stable code."""
    kind = values.get("channel_kind", "")
    if kind not in KINDS:
        raise ChannelError("PASSPORT_KIND", kind[:30])
    connector = values.get("connector", "") or None
    if kind in CONNECTORS:
        if connector not in CONNECTORS[kind]:
            raise ChannelError("PASSPORT_CONNECTOR", f"{kind}: {connector}")
    else:
        connector = None
    fmt = values.get("file_format", "") or None
    if fmt is not None and fmt not in FORMATS:
        raise ChannelError("PASSPORT_FORMAT", fmt[:20])
    price_type = values.get("price_type", "unknown") or "unknown"
    if price_type not in PRICE_TYPES:
        raise ChannelError("PASSPORT_PRICE_TYPE", price_type[:20])
    currency = values.get("currency", "") or None
    if currency is not None and currency not in CURRENCIES:
        raise ChannelError("PASSPORT_CURRENCY", currency[:10])
    writer_mode = values.get("writer_mode", "external") or "external"
    if writer_mode not in WRITER_MODES:
        raise ChannelError("PASSPORT_WRITER_MODE", writer_mode[:20])
    frequency = values.get("frequency", "manual") or "manual"
    if frequency not in FREQUENCY_HOURS:
        raise ChannelError("PASSPORT_FREQUENCY", frequency[:20])
    hosts = sorted({normalize_host(item) for item in re.split(r"[\s,;]+", values.get("allowed_hosts", "")) if item})
    source_ref = values.get("source_ref", "").strip()
    mask = values.get("file_mask", "").strip()
    if not MASK.match(mask):
        raise ChannelError("PASSPORT_MASK")
    if connector == "http_feed" and source_ref:
        parts = urlsplit(source_ref)
        if parts.scheme != "https" or not parts.hostname:
            raise ChannelError("PASSPORT_URL", "feed link must be https")
        if parts.hostname.lower() not in hosts:
            raise ChannelError("PASSPORT_HOST_NOT_LISTED", parts.hostname.lower())
    if connector == "yandex_disk" and source_ref:
        parts = urlsplit(source_ref)
        if parts.scheme != "https" or (parts.hostname or "").lower() not in PUBLIC_LINK_HOSTS:
            raise ChannelError("PASSPORT_URL", "use a public disk.yandex.ru / yadi.sk link")
    if connector == "google_sheet" and source_ref and not SHEET_ID.match(source_ref):
        raise ChannelError("PASSPORT_SHEET_ID")
    ship_days = values.get("ship_days", "").strip()
    missing = values.get("missing_after_versions", "").strip() or "3"
    if not missing.isdigit() or int(missing) < 2:
        raise ChannelError("PASSPORT_MISSING_AFTER", "at least 2")
    fields: dict[str, Any] = {
        "channel_kind": kind, "connector": connector, "source_ref": source_ref, "file_mask": mask, "file_format": fmt,
        "how_shared": (values.get("how_shared", "").strip()[:200] or None), "frequency_hours": FREQUENCY_HOURS[frequency],
        "price_type": price_type, "currency": currency, "vat_included": _tri(values, "vat_included"),
        "has_stock": _flag(values, "has_stock"), "has_new_items": _flag(values, "has_new_items"),
        "warehouses": [w.strip()[:80] for w in values.get("warehouses", "").split(",") if w.strip()][:20],
        "ship_days": int(ship_days) if ship_days.isdigit() else None,
        "site_writer": values.get("site_writer", "").strip()[:100], "writer_mode": writer_mode,
        "owner_contact": values.get("owner_contact", "").strip()[:200], "allowed_hosts": hosts,
        "missing_after_versions": int(missing),
        "enabled": _flag(values, "enabled"),
    }
    if fields["enabled"] and not (connector and (connector == "manual_upload" or source_ref)):
        raise ChannelError("PASSPORT_ENABLE_NEEDS_SOURCE")
    return fields
