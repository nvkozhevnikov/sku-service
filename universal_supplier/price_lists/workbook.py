"""Safe reading of supplier XLSX price lists (ТЗ V5 §6.5).

Checks run on the raw bytes before openpyxl sees the file: size, ZIP sanity,
uncompressed size (zip bombs), macros.  The workbook is opened with cached
values only (formulas are not evaluated) and without external links.  It is
not opened read-only because the hidden-row flag is part of the data.
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ROWS = 10_000
MAX_COLUMNS = 100
MACRO_MARKERS = ("xl/vbaproject.bin", "xl/macrosheets/", "xl/activex/")
MACRO_CONTENT_TYPES = (b"macroEnabled", b"vbaProject")


class WorkbookError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class SheetRow:
    number: int  # 1-based row number in the sheet
    values: tuple  # cell values, index 0 = column A
    hidden: bool


@dataclass
class SheetData:
    name: str
    rows: list[SheetRow] = field(default_factory=list)
    hidden_columns: tuple[str, ...] = ()
    merged_ranges: int = 0


def check_xlsx_bytes(body: bytes) -> None:
    if not body:
        raise WorkbookError("FILE_EMPTY")
    if len(body) > MAX_FILE_BYTES:
        raise WorkbookError("FILE_TOO_LARGE", f"{len(body)} > {MAX_FILE_BYTES}")
    if not body.startswith(b"PK\x03\x04"):
        raise WorkbookError("NOT_XLSX", "not a ZIP container")
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile as error:
        raise WorkbookError("NOT_XLSX", "broken ZIP") from error
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise WorkbookError("ZIP_TOO_MANY_ENTRIES", str(len(entries)))
        total = 0
        names = set()
        for entry in entries:
            total += entry.file_size
            if total > MAX_UNCOMPRESSED_BYTES:
                raise WorkbookError("ZIP_TOO_LARGE_UNCOMPRESSED")
            name = entry.filename.lower()
            names.add(name)
            if name.startswith(MACRO_MARKERS) or name.endswith(".bin") and "vba" in name:
                raise WorkbookError("MACROS_NOT_ALLOWED", entry.filename)
        if "[content_types].xml" not in names or "xl/workbook.xml" not in names:
            raise WorkbookError("NOT_XLSX", "no workbook part")
        content_types = archive.read("[Content_Types].xml") if "[Content_Types].xml" in archive.namelist() else b""
        if any(marker in content_types for marker in MACRO_CONTENT_TYPES):
            raise WorkbookError("MACROS_NOT_ALLOWED", "macro-enabled content type")


def read_sheets(body: bytes, wanted: set[str] | None = None, *, normalize=None) -> tuple[list[SheetData], list[str]]:
    """Return (selected sheets, all sheet names).

    ``wanted`` holds normalized sheet names; ``normalize`` maps a raw name to
    the same normalized form.  Sheets outside ``wanted`` are listed, not read.
    """
    check_xlsx_bytes(body)
    import openpyxl

    try:
        book = openpyxl.load_workbook(io.BytesIO(body), data_only=True, keep_links=False, keep_vba=False)
    except Exception as error:  # openpyxl raises many types for broken parts
        raise WorkbookError("XLSX_READ_FAILED", type(error).__name__) from error
    names = list(book.sheetnames)
    result: list[SheetData] = []
    try:
        for sheet in book.worksheets:
            key = normalize(sheet.title) if normalize else sheet.title
            if wanted is not None and key not in wanted:
                continue
            if sheet.max_row > MAX_ROWS or sheet.max_column > MAX_COLUMNS:
                raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"{sheet.title}: {sheet.max_row}x{sheet.max_column}")
            hidden_rows = {index for index, dim in sheet.row_dimensions.items() if dim.hidden}
            hidden_columns = tuple(sorted(letter for letter, dim in sheet.column_dimensions.items() if dim.hidden))
            data = SheetData(sheet.title, hidden_columns=hidden_columns, merged_ranges=len(sheet.merged_cells.ranges))
            for number, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                data.rows.append(SheetRow(number, tuple(values), number in hidden_rows))
            result.append(data)
    finally:
        book.close()
    return result, names
