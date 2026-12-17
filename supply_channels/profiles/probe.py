"""Trial parse of a file against a profile mapping (ТЗ 6.5, rule 1): what the operator sees before approving."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import Limits
from ..parse import ParseContext, ParsedRow, RowReject, ScanStats, iter_rows
from ..readers import Structure, open_reader
from .model import FileProfileSpec

SAMPLE_SIZE = 20
PROBE_MAX_ROWS = 50_000


@dataclass
class ProbeResult:
    structure: Structure
    stats: ScanStats
    sample: list[dict[str, Any]]      # first rows in parsed form
    rejects: list[RowReject]          # first few rejected rows
    truncated: bool                   # counts cover only the first PROBE_MAX_ROWS rows

    @property
    def fingerprint(self) -> str:
        return self.structure.fingerprint


def _view(row: ParsedRow) -> dict[str, Any]:
    return {"row": row.number, "article": row.article, "brand": row.brand, "name": row.name,
            "price": None if row.price is None else format(row.price, "f"), "currency": row.currency,
            "price_state": row.price_state, "quantity": None if row.quantity is None else format(row.quantity, "f"),
            "quantity_approx": row.quantity_approx, "availability": row.availability, "barcode": row.barcode,
            "supplier_id": row.supplier_ext_id}


def probe_file(path: Path, spec: FileProfileSpec, limits: Limits, context: ParseContext, *,
               sample_size: int = SAMPLE_SIZE, max_rows: int = PROBE_MAX_ROWS) -> ProbeResult:
    reader = open_reader(path, spec, limits)
    structure = reader.structure()
    stats = ScanStats()
    sample: list[dict[str, Any]] = []
    rejects: list[RowReject] = []
    truncated = False
    for item in iter_rows(reader, spec, context, stats):
        if isinstance(item, RowReject):
            if len(rejects) < sample_size:
                rejects.append(item)
        elif len(sample) < sample_size:
            sample.append(_view(item))
        if stats.rows_total >= max_rows:
            truncated = True
            break
    return ProbeResult(structure, stats, sample, rejects, truncated)
