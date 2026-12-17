"""Connector contract: ``fetch()`` returns a stored-to-temp file or ``None`` when the source did not change."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from ..storage import FileStore


@dataclass(frozen=True)
class ChannelRef:
    id: int
    connector: str
    source_ref: str
    allowed_hosts: tuple[str, ...] = ()
    file_mask: str = ""
    file_format: str | None = None


@dataclass(frozen=True)
class PreviousVersion:
    etag: str | None = None
    remote_modified_at: datetime | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class Fetched:
    temp_path: Path
    size: int
    sha256: str
    format: str                     # xlsx | csv | xml
    etag: str | None = None
    remote_modified_at: datetime | None = None
    original_name: str = ""
    extra: dict = field(default_factory=dict)


class Connector(Protocol):
    def fetch(self, channel: ChannelRef, previous: PreviousVersion | None, store: FileStore) -> Fetched | None: ...
