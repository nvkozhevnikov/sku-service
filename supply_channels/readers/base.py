"""Common shape of a source reader: structure (headers + types) and a stream of records keyed by header."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Protocol

from ..config import Limits
from ..errors import ChannelError
from ..profiles.model import structure_fingerprint

# Column types are the majority over the first rows: stable for a big file, bounded in time and memory.
TYPE_ROWS = 50_000


@dataclass(frozen=True)
class Record:
    number: int                 # 1-based row number in the file (tabular) or offer index (XML feed)
    cells: dict[str, Any]       # normalized header -> stored value


@dataclass(frozen=True)
class Structure:
    format: str
    header_row: int
    columns: tuple[tuple[str, str], ...]   # (normalized header, type)

    @property
    def headers(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.columns)

    @property
    def fingerprint(self) -> str:
        return structure_fingerprint(self.format, list(self.columns))


class Reader(Protocol):
    def structure(self) -> Structure: ...
    def records(self) -> Iterator[Record]: ...


class Deadline:
    """Parse time limit (ТЗ 6.7).  Checked every few hundred rows, never inside a parser call."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + seconds

    def check(self) -> None:
        if self._clock() > self._end:
            raise ChannelError("PARSE_TIMEOUT")


def cut(value: Any, limits: Limits) -> Any:
    if isinstance(value, str) and len(value) > limits.max_cell_chars:
        return value[: limits.max_cell_chars]
    return value
