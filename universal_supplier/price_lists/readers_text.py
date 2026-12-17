"""CSV and XML/YML readers for the price wizard (ТЗ V2 §2.1, stage 2).

Both return the same ``SheetData`` as the Excel readers: row 1 holds the column names (CSV header, or
XML attribute and element names relative to the product element), the following rows hold the values as
text.  So recipes, matching and outputs work on every format.

CSV: stdlib ``csv``; the encoding comes from ``charset-normalizer`` and the delimiter from the first lines;
both are returned in ``info`` and can be overridden by the operator.  Values stay text: «00123» keeps its zeros.
XML/YML: ``lxml`` with entities, DTD, network and huge trees switched off.  The repeating product element is
found automatically (YML: ``shop/offers/offer``) and can be chosen by path; the operator confirms it on the
first rows (the same preview table as for Excel).  The supplier's XML is never changed.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter

from .workbook import MAX_COLUMNS, MAX_ROWS, SheetData, SheetRow, WorkbookError

DELIMITERS = {";": ";", ",": ",", "tab": "\t", "|": "|"}
ENCODINGS = ("utf-8", "utf-8-sig", "cp1251", "koi8-r", "cp866", "utf-16", "latin-1")
ITEM_PATH_RE = re.compile(r"^[A-Za-z_][\w.\-]*(?:/[A-Za-z_][\w.\-]*)*$")
SNIFF_LINES = 25


def validate_reader_settings(reader: dict) -> dict:
    """Operator overrides: a delimiter from the list, a known encoding, a plain tag path.  Nothing else."""
    out = {"type": "table"}
    delimiter = (reader or {}).get("delimiter")
    if delimiter:
        if delimiter not in DELIMITERS:
            raise ValueError(f"delimiter: один из {list(DELIMITERS)}")
        out["delimiter"] = delimiter
    encoding = (reader or {}).get("encoding")
    if encoding:
        if encoding.lower() not in ENCODINGS:
            raise ValueError(f"encoding: одна из {list(ENCODINGS)}")
        out["encoding"] = encoding.lower()
    path = (reader or {}).get("item_path")
    if path:
        if not ITEM_PATH_RE.fullmatch(path):
            raise ValueError("item_path: путь из имён элементов через «/», например shop/offers/offer")
        out["item_path"] = path
    return out


def read(body: bytes, filename: str, fmt: str, source_cfg: dict) -> "SourceRead":
    from .sources import SourceRead
    reader = validate_reader_settings((source_cfg or {}).get("reader") or {})
    if fmt == "text":
        sheets, info = read_csv(body, reader)
        return SourceRead(sheets, [sheets[0].name], "csv", "csv", info)
    if fmt == "xml":
        sheets, info = read_xml(body, reader)
        ext = "yml" if (filename or "").lower().endswith(".yml") else "xml"
        return SourceRead(sheets, [sheets[0].name], "xml", ext, info)
    raise WorkbookError("FORMAT_NOT_SUPPORTED", fmt)


# --------------------------------------------------------------------------- CSV

def detect_encoding(body: bytes) -> str:
    if body[:3] == b"\xef\xbb\xbf":
        return "utf-8-sig"
    if body[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    try:
        body.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(body).best()
        if best is not None and best.encoding:
            name = best.encoding.lower().replace("_", "-")
            return {"windows-1251": "cp1251", "cp1251": "cp1251", "koi8-r": "koi8-r", "ibm866": "cp866", "cp866": "cp866",
                    "ascii": "utf-8", "utf-8": "utf-8"}.get(name, "cp1251")
    except ImportError:
        pass
    return "cp1251"


def detect_delimiter(text: str) -> str:
    """The candidate that gives the same count (>0) on most of the first lines; ties go to «;» as in Russian Excel."""
    lines = [line for line in text.splitlines()[:SNIFF_LINES] if line.strip()]
    best, best_score = ";", 0
    for name, char in (("; ", ";"), (", ", ","), ("tab", "\t"), ("|", "|")):
        counts = [line.count(char) for line in lines]
        if not counts or max(counts) == 0:
            continue
        common = Counter(counts).most_common(1)[0]
        score = common[1] * (1 if common[0] > 0 else 0) + (0.5 if char == ";" else 0)
        if common[0] > 0 and score > best_score:
            best, best_score = char, score
    return best


def read_csv(body: bytes, reader: dict) -> tuple[list[SheetData], dict]:
    encoding = reader.get("encoding") or detect_encoding(body)
    try:
        text = body.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        raise WorkbookError("CSV_ENCODING_FAILED", f"файл не читается в кодировке {encoding}: выберите другую кодировку") from None
    text = text.lstrip("﻿")
    delimiter = DELIMITERS[reader["delimiter"]] if reader.get("delimiter") else detect_delimiter(text)
    csv.field_size_limit(1_000_000)
    rows: list[SheetRow] = []
    try:
        for number, values in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=False), start=1):
            if number > MAX_ROWS:
                raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"CSV: больше {MAX_ROWS} строк")
            if len(values) > MAX_COLUMNS:
                raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"CSV: больше {MAX_COLUMNS} колонок в строке {number}")
            rows.append(SheetRow(number, tuple(v if v != "" else None for v in values), False))
    except csv.Error as error:
        raise WorkbookError("CSV_READ_FAILED", str(error)[:120]) from None
    if not any(any(c is not None for c in r.values) for r in rows):
        raise WorkbookError("FILE_EMPTY", "в CSV нет данных")
    shown = {v: k for k, v in DELIMITERS.items()}[delimiter]
    return [SheetData("CSV", rows)], {"delimiter": shown, "encoding": encoding, "detected": not (reader.get("delimiter") and reader.get("encoding"))}


# --------------------------------------------------------------------------- XML / YML

def _parser():
    from lxml import etree
    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False, dtd_validation=False,
                           remove_comments=True, remove_pis=True, recover=False)


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def parse_xml(body: bytes):
    from lxml import etree
    head = body[:8192].lower()
    if b"<!entity" in head or b"<!doctype" in head and b"[" in head.split(b"<!doctype", 1)[1].split(b">", 1)[0]:
        raise WorkbookError("XML_ENTITIES_NOT_ALLOWED", "в XML объявлены сущности (DTD): файл не читается")
    try:
        return etree.fromstring(body, _parser())
    except etree.XMLSyntaxError as error:
        raise WorkbookError("XML_READ_FAILED", str(error)[:120]) from None
    except (ValueError, etree.LxmlError) as error:
        raise WorkbookError("XML_READ_FAILED", type(error).__name__) from None


def _relative(root, element) -> str:
    """Path of an element from the root's children: «shop/offers/offer»."""
    names = []
    while element is not None and element is not root:
        names.append(_local(element.tag))
        element = element.getparent()
    return "/".join(reversed(names))


def _fields(element) -> int:
    return len(element.attrib) + sum(1 for child in element if isinstance(child.tag, str))


def _candidates(root) -> list[tuple[str, int]]:
    """Repeating elements that carry data, best first: (path, count).  Score = count × number of fields."""
    counts: Counter = Counter()
    first: dict[str, object] = {}
    for element in root.iter():
        if element is root or not isinstance(element.tag, str) or not _fields(element):
            continue
        path = _relative(root, element)
        counts[path] += 1
        first.setdefault(path, element)
    scored = sorted(((n * min(_fields(first[p]), 10), p, n) for p, n in counts.items() if n >= 2), reverse=True)
    return [(p, n) for _, p, n in scored[:8]]


def _is_yml(root) -> bool:
    return _local(root.tag) == "yml_catalog"


def _select_items(root, item_path: str | None) -> tuple[list, str, list]:
    cands = _candidates(root)
    if item_path:
        found = [e for e in root.iter() if isinstance(e.tag, str) and e is not root and _relative(root, e) == item_path.strip("/")]
        if not found:
            raise WorkbookError("XML_ITEM_PATH_NOT_FOUND", f"в файле нет элементов по пути {item_path}")
        return found, item_path.strip("/"), cands
    if _is_yml(root):
        found = root.findall("shop/offers/offer")
        if found:
            return found, "shop/offers/offer", cands
    if not cands:
        raise WorkbookError("XML_ITEMS_NOT_FOUND", "в файле нет повторяющихся элементов товара: укажите путь вручную")
    path = cands[0][0]
    return [e for e in root.iter() if isinstance(e.tag, str) and e is not root and _relative(root, e) == path], path, cands


def _text(element) -> str:
    return re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def read_xml(body: bytes, reader: dict) -> tuple[list[SheetData], dict]:
    root = parse_xml(body)
    items, path, candidates = _select_items(root, reader.get("item_path"))
    if len(items) > MAX_ROWS:
        raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"XML: {len(items)} товаров, больше {MAX_ROWS}")
    columns: list[str] = []
    records: list[dict] = []
    for item in items:
        record: dict[str, str] = {}
        for name, value in item.attrib.items():
            record["@" + _local(name)] = value.strip()
        for child in item:
            if not isinstance(child.tag, str):
                continue
            tag = _local(child.tag)
            key = tag
            if tag == "param" and child.get("name"):
                key = f"param:{child.get('name').strip()}"
            if key in record:
                continue  # the first value of a repeated element; the rest stay in the supplier's XML
            record[key] = _text(child)
        for key in record:
            if key not in columns:
                columns.append(key)
        records.append(record)
    if len(columns) > MAX_COLUMNS:
        raise WorkbookError("SHEET_LIMIT_EXCEEDED", f"XML: {len(columns)} полей, больше {MAX_COLUMNS}")
    rows = [SheetRow(1, tuple(columns), False)]
    for number, record in enumerate(records, start=2):
        rows.append(SheetRow(number, tuple(record.get(c) or None for c in columns), False))
    info = {"item_path": path, "items": len(items), "columns": columns, "candidates": [{"path": p, "count": n} for p, n in candidates],
            "yml": _is_yml(root)}
    return [SheetData("XML", rows)], info
