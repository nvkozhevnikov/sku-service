"""Reading a supplier file into rows of cells, by content (ТЗ V2 §2.1).

XLSX and XLS go through ``workbook``; CSV and XML/YML (stage 2) are added in ``readers_text``.
Returns the same ``SheetData`` for every format, so recipes work on all of them.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .profile import normalize_sheet_name
from .workbook import SheetData, WorkbookError, check_extension, detect_format, extension_of, read_workbook


@dataclass
class SourceRead:
    sheets: list[SheetData]
    names: list[str]
    fmt: str  # xlsx | xls | csv | xml
    stored_ext: str  # extension of the stored copy
    info: dict = field(default_factory=dict)  # delimiter, encoding, item path, ... shown to the operator


def stored_extension(body: bytes, filename: str) -> str:
    fmt = detect_format(body)
    if fmt in ("xlsx", "xls"):
        return fmt
    if fmt == "xml":
        return "yml" if extension_of(filename) == "yml" else "xml"
    if fmt == "text":
        return "csv"
    raise WorkbookError("FORMAT_UNKNOWN", "не удалось определить формат по содержимому")


def read_source(body: bytes, filename: str, source_cfg: dict, *, wanted_sheet: str | None = None) -> SourceRead:
    if not body:
        raise WorkbookError("FILE_EMPTY")
    fmt = detect_format(body)
    check_extension(filename, fmt)
    if fmt in ("xlsx", "xls"):
        wanted = {normalize_sheet_name(wanted_sheet)} if wanted_sheet else None
        sheets, names, _ = read_workbook(body, wanted, normalize=normalize_sheet_name)
        return SourceRead(sheets, names, fmt, fmt)
    try:
        from . import readers_text
    except ImportError:
        raise WorkbookError("FORMAT_NOT_SUPPORTED", f"формат {fmt.upper()} пока не поддерживается") from None
    return readers_text.read(body, filename, fmt, source_cfg)
