"""Thresholds of the executor (ТЗ 12.3) with their defaults.  The panel may lower or raise them per target."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Thresholds:
    first_run_items: int = 10                 # items in the first run of a target
    single_run_items: int = 2000              # items in one ordinary run
    standing_rule_items_per_day: int = 3000   # default for one standing rule
    price_change_pct: float = 15.0            # above it: flag big_delta
    brand_price_share_per_day: float = 0.50   # above it: stop until a decision
    new_products_per_day: int = 200           # always inactive
    file_rejected_share: float = 0.05         # source file: rows that did not parse
    file_rows_change_share: float = 0.30      # source file: row count against the last version


DEFAULT = Thresholds()


def is_big_delta(old: float, new: float, thresholds: Thresholds = DEFAULT) -> bool:
    """Price moved by more than the threshold.  A missing or zero old price is not comparable: not a delta."""
    if not old or old <= 0:
        return False
    return abs(new - old) / old * 100 > thresholds.price_change_pct


def brand_share_exceeded(changed: int, total: int, thresholds: Thresholds = DEFAULT) -> bool:
    return total > 0 and changed / total > thresholds.brand_price_share_per_day


def run_size_allowed(items: int, *, first_run: bool, thresholds: Thresholds = DEFAULT) -> bool:
    return items <= (thresholds.first_run_items if first_run else thresholds.single_run_items)
