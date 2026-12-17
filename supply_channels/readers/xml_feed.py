"""YML / XML feed reader.  defusedxml only: no external entity, no DTD internal subset, bounded depth."""
from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any, Iterator

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

from ..config import Limits
from ..errors import ChannelError
from ..profiles.model import FileProfileSpec, is_numeric_cell, normalize_header, type_from_counts
from ..safety import XmlStream
from .base import TYPE_ROWS, Deadline, Record, Structure, cut


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


class XmlFeedReader:
    def __init__(self, path: Path, spec: FileProfileSpec, limits: Limits, fmt: str, deadline: Deadline):
        self._path, self._spec, self._limits, self._format, self._deadline = path, spec, limits, fmt, deadline
        self._structure: Structure | None = None

    def _offers(self) -> Iterator[dict[str, Any]]:
        wanted = tuple(self._spec.offer_path.strip("/").split("/"))
        stack: list[str] = []
        stream = XmlStream(self._path)
        try:
            for event, element in SafeET.iterparse(stream, events=("start", "end"), forbid_dtd=True,
                                                   forbid_entities=True, forbid_external=True):
                if event == "start":
                    stack.append(_local(element.tag))
                    if len(stack) > self._limits.max_xml_depth:
                        raise ChannelError("XML_TOO_DEEP", str(len(stack)))
                    continue
                if tuple(stack) == wanted:
                    yield self._record(element)
                    element.clear()
                stack.pop()
        except DefusedXmlException:
            raise ChannelError("XML_FORBIDDEN_CONSTRUCT", "DTD or entity declarations are not allowed") from None
        except SafeET.ParseError as error:
            raise ChannelError("XML_BROKEN", str(error)[:120]) from None
        finally:
            stream.close()

    def _record(self, element) -> dict[str, Any]:
        cells: dict[str, Any] = {}
        for key, value in element.attrib.items():
            cells["@" + normalize_header(key)] = cut(value, self._limits)
        for child in element:
            name = normalize_header(_local(child.tag))
            if name == "param":
                label = normalize_header(child.attrib.get("name", ""))
                if label:
                    cells["param:" + label] = cut((child.text or "").strip(), self._limits)
                continue
            if name == "picture":
                cells.setdefault("picture", cut((child.text or "").strip(), self._limits))  # first picture
                continue
            if name not in cells:
                cells[name] = cut((child.text or "").strip(), self._limits)
        return cells

    def structure(self) -> Structure:
        if self._structure is not None:
            return self._structure
        non_empty: dict[str, int] = {}
        numeric: dict[str, int] = {}
        count = 0
        for cells in itertools.islice(self._offers(), TYPE_ROWS):
            count += 1
            for name, value in cells.items():
                non_empty.setdefault(name, 0)
                numeric.setdefault(name, 0)
                flag = is_numeric_cell(value)
                if flag is not None:
                    non_empty[name] += 1
                    numeric[name] += bool(flag)
        if not count:
            raise ChannelError("XML_NO_OFFERS", self._spec.offer_path[:80])
        columns = tuple((name, type_from_counts(non_empty[name], numeric[name])) for name in sorted(non_empty))
        self._structure = Structure(self._format, 0, columns)
        return self._structure

    def records(self) -> Iterator[Record]:
        count = 0
        for number, cells in enumerate(self._offers(), start=1):
            if number % 500 == 0:
                self._deadline.check()
            count += 1
            if count > self._limits.max_rows:
                raise ChannelError("ROW_LIMIT_EXCEEDED", str(self._limits.max_rows))
            yield Record(number, cells)
