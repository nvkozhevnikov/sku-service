"""CSV and XLSX readers.  Streaming, stored values only: a formula is never evaluated, a macro never read."""
from __future__ import annotations

import codecs
import csv
import itertools
from pathlib import Path
from typing import Callable, Iterator

from ..config import Limits
from ..errors import ChannelError
from ..profiles.model import FileProfileSpec, is_numeric_cell, normalize_header, type_from_counts
from ..safety import check_zip
from .base import TYPE_ROWS, Deadline, Record, Structure, cut

HEADER_SEARCH_ROWS = 50
CANDIDATE_DELIMITERS = (";", "\t", ",", "|")

RowIter = Callable[[], Iterator[tuple[int, tuple]]]


def detect_encoding(sample: bytes, wanted: str) -> str:
    if wanted != "auto":
        return wanted
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        decoder.decode(sample, final=False)  # a cut inside a multi-byte letter is not an error
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1251"


def detect_delimiter(text: str, wanted: str) -> str:
    if wanted != "auto":
        return wanted
    lines = [line for line in text.splitlines()[:20] if line.strip()]
    best, best_score = ";", -1
    for candidate in CANDIDATE_DELIMITERS:
        counts = [line.count(candidate) for line in lines]
        if not counts or min(counts) == 0:
            score = 0 if not counts else sum(1 for c in counts if c) - len(counts)
        else:
            score = min(counts) * 100 + (50 if len(set(counts)) == 1 else 0)
        if score > best_score:
            best, best_score = candidate, score
    return best


def _csv_rows(path: Path, spec: FileProfileSpec, limits: Limits, deadline: Deadline) -> RowIter:
    with open(path, "rb") as source:
        sample = source.read(1024 * 1024)
    encoding = detect_encoding(sample, spec.encoding)
    try:
        text_sample = sample.decode(encoding, errors="ignore")
    except LookupError:
        raise ChannelError("CSV_ENCODING", encoding) from None
    delimiter = detect_delimiter(text_sample, spec.delimiter)

    def rows() -> Iterator[tuple[int, tuple]]:
        csv.field_size_limit(1024 * 1024)
        with open(path, "r", encoding=encoding, errors="strict", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            try:
                for number, values in enumerate(reader, start=1):
                    if number > limits.max_rows + HEADER_SEARCH_ROWS:
                        raise ChannelError("ROW_LIMIT_EXCEEDED", str(limits.max_rows))
                    if number % 500 == 0:
                        deadline.check()
                    yield number, tuple(cut(v, limits) for v in values)
            except UnicodeDecodeError:
                raise ChannelError("CSV_ENCODING", f"{encoding} cannot decode the file") from None
            except csv.Error as error:
                raise ChannelError("CSV_BROKEN", str(error)[:120]) from None
    return rows


def _xlsx_rows(path: Path, spec: FileProfileSpec, limits: Limits, deadline: Deadline) -> RowIter:
    check_zip(path, limits)
    from openpyxl.xml import DEFUSEDXML
    if not DEFUSEDXML:  # openpyxl falls back to the stdlib parser without defusedxml: refuse
        raise ChannelError("DEFUSEDXML_MISSING", "install defusedxml")

    def rows() -> Iterator[tuple[int, tuple]]:
        import openpyxl
        try:
            book = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False, keep_vba=False)
        except Exception as error:  # openpyxl raises many types for broken parts
            raise ChannelError("XLSX_READ_FAILED", type(error).__name__) from None
        try:
            if spec.sheet is not None:
                wanted = normalize_header(spec.sheet)
                matches = [s for s in book.worksheets if normalize_header(s.title) == wanted]
                if len(matches) != 1:
                    raise ChannelError("SHEET_MISSING" if not matches else "SHEET_AMBIGUOUS", spec.sheet[:60])
                sheet = matches[0]
            else:
                visible = [s for s in book.worksheets if s.sheet_state == "visible"]
                if not visible:
                    raise ChannelError("SHEET_MISSING", "no visible sheet")
                sheet = visible[0]
            for number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                if number > limits.max_rows + HEADER_SEARCH_ROWS:
                    raise ChannelError("ROW_LIMIT_EXCEEDED", str(limits.max_rows))
                if len(values) > limits.max_columns:
                    raise ChannelError("COLUMN_LIMIT_EXCEEDED", str(len(values)))
                if number % 500 == 0:
                    deadline.check()
                yield number, tuple(cut(v, limits) for v in values)
        except ChannelError:
            raise
        except Exception as error:
            raise ChannelError("XLSX_READ_FAILED", type(error).__name__) from None
        finally:
            book.close()
    return rows


class TabularReader:
    def __init__(self, rows: RowIter, spec: FileProfileSpec, limits: Limits, fmt: str):
        self._rows, self._spec, self._limits, self._format = rows, spec, limits, fmt
        self._structure: Structure | None = None
        self._header_index: dict[str, int] = {}

    def _find_header(self) -> tuple[int, tuple]:
        wanted = [normalize_header(spec_value) for spec_value in
                  (self._spec.expected_columns or tuple(self._spec.columns.values()))]
        if isinstance(self._spec.header_row, int):
            for number, values in self._rows():
                if number == self._spec.header_row:
                    return number, values
                if number > self._spec.header_row:
                    break
            raise ChannelError("HEADER_ROW_NOT_FOUND", str(self._spec.header_row))
        for number, values in itertools.islice(self._rows(), HEADER_SEARCH_ROWS):
            names = {normalize_header(v) for v in values if v is not None}
            if wanted and set(wanted) <= names:
                return number, values
        raise ChannelError("HEADER_ROW_NOT_FOUND", "expected columns are not in the first rows" if wanted
                           else "no header")

    def structure(self) -> Structure:
        if self._structure is not None:
            return self._structure
        number, values = self._find_header()
        headers = [normalize_header(v) for v in values]
        while headers and not headers[-1]:
            headers.pop()
        named = [h for h in headers if h]
        if len(set(named)) != len(named):
            duplicates = sorted({h for h in named if named.count(h) > 1})
            raise ChannelError("HEADER_DUPLICATE", ", ".join(duplicates)[:200])
        non_empty, numeric = [0] * len(headers), [0] * len(headers)
        for _, row in itertools.islice(((n, r) for n, r in self._rows() if n > number), TYPE_ROWS):
            for index in range(min(len(headers), len(row))):
                flag = is_numeric_cell(row[index])
                if flag is not None:
                    non_empty[index] += 1
                    numeric[index] += bool(flag)
        columns = tuple((h, type_from_counts(non_empty[i], numeric[i])) for i, h in enumerate(headers) if h)
        self._header_index = {h: i for i, h in enumerate(headers) if h}
        self._structure = Structure(self._format, number, columns)
        return self._structure

    def records(self) -> Iterator[Record]:
        structure = self.structure()
        index = self._header_index
        produced = 0
        for number, values in self._rows():
            if number <= structure.header_row:
                continue
            if not any(v is not None and str(v).strip() != "" for v in values):
                continue  # empty line
            produced += 1
            if produced > self._limits.max_rows:
                raise ChannelError("ROW_LIMIT_EXCEEDED", str(self._limits.max_rows))
            yield Record(number, {h: (values[i] if i < len(values) else None) for h, i in index.items()})


def open_tabular(path: Path, spec: FileProfileSpec, limits: Limits, fmt: str, deadline: Deadline) -> TabularReader:
    rows = _csv_rows(path, spec, limits, deadline) if fmt == "csv" else _xlsx_rows(path, spec, limits, deadline)
    return TabularReader(rows, spec, limits, fmt)
