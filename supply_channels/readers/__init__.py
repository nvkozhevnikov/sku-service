"""Readers for the four formats; :func:`open_reader` checks that the bytes match the profile format."""
from __future__ import annotations

from pathlib import Path

from ..config import Limits
from ..errors import ChannelError
from ..profiles.model import FileProfileSpec
from ..safety import sniff_format
from .base import Deadline, Reader, Record, Structure
from .tabular import open_tabular
from .xml_feed import XmlFeedReader

__all__ = ["open_reader", "Reader", "Record", "Structure", "Deadline"]


def open_reader(path: Path, spec: FileProfileSpec, limits: Limits, *, deadline: Deadline | None = None) -> Reader:
    with open(path, "rb") as source:
        head = source.read(8192)
    actual = sniff_format(head)
    expected = "xml" if spec.format in ("yml", "xml") else spec.format
    if actual != expected:
        raise ChannelError("FORMAT_MISMATCH", f"profile says {spec.format}, content is {actual}")
    deadline = deadline or Deadline(limits.parse_timeout_seconds)
    if actual == "xml":
        return XmlFeedReader(path, spec, limits, spec.format, deadline)
    return open_tabular(path, spec, limits, actual, deadline)
