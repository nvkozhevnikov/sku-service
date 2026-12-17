"""Switches and limits of the supply-channel layer.  Everything is off or conservative by default (ТЗ 5.2, 6.7)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

MB = 1024 * 1024


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int = 100 * MB          # ТЗ 6.4: размер ≤ 100 МБ
    max_rows: int = 500_000                  # ТЗ 6.7: число строк по умолчанию 500 тысяч
    max_columns: int = 200
    max_uncompressed_bytes: int = 1024 * MB  # zip bomb: total size of an XLSX after unpacking
    max_zip_entries: int = 5000
    max_zip_ratio: int = 200                 # uncompressed / compressed, whole archive
    parse_timeout_seconds: float = 900.0
    max_cell_chars: int = 2000               # longer text is cut; it is external text, never an instruction
    max_xml_depth: int = 64
    http_timeout_seconds: float = 30.0       # ТЗ 5.5
    http_attempts: int = 3
    retention_days: int = 90                 # ТЗ 6.7: файл хранится 90 дней, потом остаётся хеш и разбор
    # ТЗ 12.3 thresholds for a file version
    max_rejected_share: float = 0.05
    max_rows_change_share: float = 0.30
    stale_factor: float = 1.5                # ТЗ 6.6: нет новой версии дольше 1,5 × частоты


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return (env if env is not None else os.environ).get("SUPPLY_CHANNELS_ENABLED", "NO").strip() == "YES"


def storage_dir(env: Mapping[str, str] | None = None) -> Path | None:
    value = (env if env is not None else os.environ).get("SUPPLY_CHANNELS_STORAGE_DIR", "").strip()
    return Path(value) if value else None


def limits(env: Mapping[str, str] | None = None) -> Limits:
    source = env if env is not None else os.environ
    values = {}
    if source.get("SUPPLY_CHANNELS_MAX_FILE_MB", "").strip().isdigit():
        values["max_file_bytes"] = max(1, min(int(source["SUPPLY_CHANNELS_MAX_FILE_MB"]), 100)) * MB  # never above ТЗ cap
    if source.get("SUPPLY_CHANNELS_MAX_ROWS", "").strip().isdigit():
        values["max_rows"] = max(1, min(int(source["SUPPLY_CHANNELS_MAX_ROWS"]), 500_000))
    return Limits(**values)
