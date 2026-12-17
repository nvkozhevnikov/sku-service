"""Safe reading of supplier XLSX and XLS price lists (ТЗ V5 §6.5, V2 §2.1).

Checks run on the raw bytes before the reader sees the file: size, ZIP sanity,
uncompressed size (zip bombs), macros.  The workbook is opened with cached
values only (formulas are not evaluated) and without external links.  It is
not opened read-only because the hidden-row flag is part of the data.

XLS (BIFF, OLE container) is read with ``xlrd`` 2.x: it reads only BIFF data,
never evaluates formulas and has no network access.  A file with a VBA project
or macro storage in the OLE directory is refused.  The format is detected from
the content (``detect_format``), not from the file extension.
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
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
XLS_MACRO_STREAMS = frozenset({"_vba_project_cur", "vba", "macros", "_vba_project", "xlmacros"})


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


# ----------------------------------------------------------------------------- format detection

def detect_format(body: bytes) -> str:
    """'xlsx' | 'xls' | 'xml' | 'text' | 'unknown', judged by content only."""
    if body[:4] == b"PK\x03\x04":
        return "xlsx"
    if body[:8] == OLE_MAGIC:
        return "xls"
    head = body[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:5].lower() == b"<?xml" or head[:12].lower() == b"<yml_catalog" or head[:1] == b"<":
        return "xml"
    if head and b"\x00" not in body[:4096]:
        return "text"
    return "unknown"


def extension_of(filename: str) -> str:
    name = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


# Extensions that may carry each detected format.
EXTENSIONS = {"xlsx": {"xlsx"}, "xls": {"xls"}, "xml": {"xml", "yml"}, "text": {"csv", "txt"}}


def check_extension(filename: str, fmt: str) -> None:
    """Content decides; an extension that contradicts the content is an error with a clear text."""
    ext = extension_of(filename)
    if fmt == "unknown":
        raise WorkbookError("FORMAT_UNKNOWN", "не удалось определить формат по содержимому")
    if ext and ext not in EXTENSIONS.get(fmt, set()):
        raise WorkbookError("EXTENSION_MISMATCH", f"расширение .{ext}, а по содержимому файл — {fmt.upper()}")


# ----------------------------------------------------------------------------- XLS

def _xls_directory_names(body: bytes) -> list[str]:
    from xlrd import compdoc
    import io as _io
    doc = compdoc.CompDoc(body, logfile=_io.StringIO(), ignore_workbook_corruption=True)
    return [str(node.name) for node in getattr(doc, "dirlist", [])]


def check_xls_bytes(body: bytes) -> None:
    if not body:
        raise WorkbookError("FILE_EMPTY")
    if len(body) > MAX_FILE_BYTES:
        raise WorkbookError("FILE_TOO_LARGE", f"{len(body)} > {MAX_FILE_BYTES}")
    if body[:8] != OLE_MAGIC:
        raise WorkbookError("NOT_XLS", "not an OLE container")
    try:
        names = _xls_directory_names(body)
    except Exception as error:  # xlrd raises its own and struct errors on broken containers
        raise WorkbookError("XLS_READ_FAILED", type(error).__name__) from error
    for name in names:
        lowered = name.lower()
        if lowered in XLS_MACRO_STREAMS or lowered.startswith("_vba_project"):
            raise WorkbookError("MACROS_NOT_ALLOWED", name)


def _xls_cell(book, cell):
    import xlrd
    ctype = cell.ctype
    if ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
        return None
    if ctype == xlrd.XL_CELL_TEXT:
        return cell.value
    if ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    if ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)
        except Exception:  # noqa: BLE001 - keep the raw number rather than fail the file
            return cell.value
    return cell.value  # number (float); callers turn whole numbers into text where needed


def read_xls_sheets(body: bytes, wanted: set[str] | None = None, *, normalize=None) -> tuple[list[SheetData], list[str]]:
    """Same contract as ``read_sheets`` for BIFF .xls files."""
    check_xls_bytes(body)
    import xlrd
    try:
        try:
            book = xlrd.open_workbook(file_contents=body, formatting_info=True, on_demand=True)
        except NotImplementedError:
            book = xlrd.open_workbook(file_contents=body, formatting_info=False, on_demand=True)
    except Exception as error:  # noqa: BLE001
        raise WorkbookError("XLS_READ_FAILED", type(error).__name__) from error
    result: list[SheetData] = []
    try:
        names = list(book.sheet_names())
        for index, name in enumerate(names):
            key = normalize(name) if normalize else name
            if wanted is not None and key not in wanted:
                continue
            sheet = book.sheet_by_index(index)
            if sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLUMNS:
                raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"{name}: {sheet.nrows}x{sheet.ncols}")
            from openpyxl.utils import get_column_letter
            hidden_columns = tuple(sorted(get_column_letter(i + 1) for i, info in getattr(sheet, "colinfo_map", {}).items()
                                          if getattr(info, "hidden", 0)))
            hidden_rows = {i for i, info in getattr(sheet, "rowinfo_map", {}).items() if getattr(info, "hidden", 0)}
            data = SheetData(name, hidden_columns=hidden_columns, merged_ranges=len(getattr(sheet, "merged_cells", ())))
            for row_index in range(sheet.nrows):
                values = tuple(_xls_cell(book, cell) for cell in sheet.row(row_index))
                data.rows.append(SheetRow(row_index + 1, values, row_index in hidden_rows))
            result.append(data)
            book.unload_sheet(index)
    except WorkbookError:
        raise
    except Exception as error:  # noqa: BLE001 - broken BIFF records raise many types
        raise WorkbookError("XLS_READ_FAILED", type(error).__name__) from error
    finally:
        book.release_resources()
    return result, names


def read_workbook(body: bytes, wanted: set[str] | None = None, *, normalize=None, filename: str = "") -> tuple[list[SheetData], list[str], str]:
    """Read XLSX or XLS chosen by content.  Returns (sheets, all sheet names, format)."""
    if not body:
        raise WorkbookError("FILE_EMPTY")
    fmt = detect_format(body)
    if filename:
        check_extension(filename, fmt)
    if fmt == "xlsx":
        sheets, names = read_sheets(body, wanted, normalize=normalize)
    elif fmt == "xls":
        sheets, names = read_xls_sheets(body, wanted, normalize=normalize)
    else:
        raise WorkbookError("FORMAT_NOT_SUPPORTED", f"формат {fmt.upper()} читается другим способом или пока не поддерживается")
    return sheets, names, fmt
