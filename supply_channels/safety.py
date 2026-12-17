"""Untrusted-file safety (ТЗ 6.7): hosts, size, ZIP bombs, macros, XML, formats.

Nothing here evaluates a formula, runs a macro or resolves an XML entity.  Text from a cell or a tag is data.
"""
from __future__ import annotations

import io
import ipaddress
import re
import socket
import zipfile
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

from universal_supplier.price_lists.workbook import MACRO_CONTENT_TYPES, MACRO_MARKERS

from .config import Limits
from .errors import ChannelError

Resolver = Callable[[str], Iterable[str]]
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")


def normalize_host(value: str) -> str:
    host = (value or "").strip().lower().rstrip(".")
    if not HOST_RE.fullmatch(host):
        raise ChannelError("HOST_INVALID", value[:80])
    return host


def _default_resolver(host: str) -> list[str]:
    return [item[4][0] for item in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]


def _forbidden_address(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return True
    return (address.is_private or address.is_loopback or address.is_link_local or address.is_multicast
            or address.is_reserved or address.is_unspecified)


def check_url(url: str, allowed_hosts: Iterable[str], *, resolver: Resolver | None = None) -> str:
    """Return the lower-case host of ``url`` or raise.  HTTPS only, no credentials, host on the list.

    The host is resolved and every address must be public: a name on the passport list cannot point to the
    office network or to localhost (SSRF).  ``resolver`` is injectable for tests.
    """
    parts = urlsplit(url or "")
    if parts.scheme != "https":
        raise ChannelError("URL_NOT_HTTPS", (parts.scheme or "none")[:20])
    if parts.username or parts.password:
        raise ChannelError("URL_HAS_CREDENTIALS")
    if parts.port not in (None, 443):
        raise ChannelError("URL_PORT_NOT_ALLOWED", str(parts.port))
    host = (parts.hostname or "").lower().rstrip(".")
    allowed = {normalize_host(item) for item in allowed_hosts}
    if not host or host not in allowed:
        raise ChannelError("HOST_NOT_ALLOWED", host[:120])
    try:
        ipaddress.ip_address(host)
        raise ChannelError("HOST_IS_IP_LITERAL", host)
    except ValueError:
        pass
    try:
        addresses = list((resolver or _default_resolver)(host))
    except OSError:
        raise ChannelError("HOST_UNRESOLVED", host) from None
    if not addresses or any(_forbidden_address(address) for address in addresses):
        raise ChannelError("HOST_NOT_PUBLIC", host)
    return host


def check_size(size: int, limits: Limits) -> None:
    if size <= 0:
        raise ChannelError("FILE_EMPTY")
    if size > limits.max_file_bytes:
        raise ChannelError("FILE_TOO_LARGE", f"{size} > {limits.max_file_bytes}")


def sniff_format(head: bytes) -> str:
    """Format by content, never by the name or the Content-Type: ``xlsx``, ``xml`` or ``csv``."""
    if head.startswith(b"PK\x03\x04"):
        return "xlsx"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        raise ChannelError("XLS_NOT_SUPPORTED", "binary .xls is not read; save as .xlsx or .csv")
    stripped = head.lstrip(b"\xef\xbb\xbf\xff\xfe \t\r\n")
    if stripped.startswith(b"<"):
        lowered = stripped[:512].lower()
        if lowered.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
            raise ChannelError("HTML_INSTEAD_OF_FILE", "login or error page")
        return "xml"
    if b"\x00" in head[:4096] and not head.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ChannelError("FORMAT_UNKNOWN", "binary content")
    return "csv"


def check_zip(path: Path, limits: Limits) -> None:
    """XLSX container checks before any parser sees the file: entries, ratio, size after unpacking, macros."""
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ChannelError("NOT_XLSX", "broken ZIP") from None
    with archive:
        entries = archive.infolist()
        if len(entries) > limits.max_zip_entries:
            raise ChannelError("ZIP_TOO_MANY_ENTRIES", str(len(entries)))
        total = compressed = 0
        names: set[str] = set()
        for entry in entries:
            total += entry.file_size
            compressed += entry.compress_size
            if total > limits.max_uncompressed_bytes:
                raise ChannelError("ZIP_TOO_LARGE_UNCOMPRESSED")
            name = entry.filename.lower()
            names.add(name)
            if name.startswith(MACRO_MARKERS) or (name.endswith(".bin") and "vba" in name):
                raise ChannelError("MACROS_NOT_ALLOWED", entry.filename[:80])
            if entry.filename.startswith(("/", "..")) or ".." in Path(entry.filename).parts:
                raise ChannelError("ZIP_PATH_NOT_ALLOWED", entry.filename[:80])
        if compressed and total / compressed > limits.max_zip_ratio:
            raise ChannelError("ZIP_RATIO_TOO_HIGH", f"{total}/{compressed}")
        if "[content_types].xml" not in names or "xl/workbook.xml" not in names:
            raise ChannelError("NOT_XLSX", "no workbook part")
        content_types = archive.read("[Content_Types].xml")
        if any(marker in content_types for marker in MACRO_CONTENT_TYPES):
            raise ChannelError("MACROS_NOT_ALLOWED", "macro-enabled content type")


_SIMPLE_DOCTYPE = re.compile(rb"<!DOCTYPE\s+[^\[>]*>", re.IGNORECASE)


class XmlStream(io.RawIOBase):
    """File-like object that hands defusedxml the bytes with a *plain* DOCTYPE removed.

    Real YML feeds begin with ``<!DOCTYPE yml_catalog SYSTEM "shops.dtd">``.  That declaration only names a DTD
    that is never loaded.  A DOCTYPE with an internal subset (``[ ... ]``, where entities are declared) is left in
    place, so the parser refuses it.
    """

    def __init__(self, path: Path):
        self._file = open(path, "rb")
        head = self._file.read(16384)
        self._buffer = _SIMPLE_DOCTYPE.sub(b"", head, count=1)

    def readable(self) -> bool:
        return True

    def readinto(self, target) -> int:
        if self._buffer:
            count = min(len(target), len(self._buffer))
            target[:count] = self._buffer[:count]
            self._buffer = self._buffer[count:]
            return count
        data = self._file.read(len(target))
        target[:len(data)] = data
        return len(data)

    def close(self) -> None:
        self._file.close()
        super().close()
