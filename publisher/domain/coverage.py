"""Coverage numbers (ТЗ 8.0).  Pure: the caller counts, this adds shares and a total."""
from __future__ import annotations

from typing import Iterable, Mapping


def share(part: int, total: int) -> float | None:
    return None if total <= 0 else round(part * 100.0 / total, 2)


def with_shares(rows: Iterable[Mapping], *, total_key: str = "total", matched_key: str = "matched") -> dict:
    """``rows`` carry a total and a matched count; returns rows with ``matched_pct`` and one overall line."""
    out, total, matched = [], 0, 0
    for row in rows:
        row_total, row_matched = int(row[total_key]), int(row[matched_key])
        total, matched = total + row_total, matched + row_matched
        out.append({**row, "matched_pct": share(row_matched, row_total)})
    return {"rows": out, "total": total, "matched": matched, "matched_pct": share(matched, total)}
