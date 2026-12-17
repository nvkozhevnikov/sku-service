"""Rules that turn facts into flags and choices (ТЗ 8.2, 11.1).  Pure functions: facts in, decision out."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from . import types as t
from .thresholds import DEFAULT, Thresholds, is_big_delta


def value_hash(value: Any) -> str:
    """Stable hash of a field value; what ``published_state.value_hash`` stores."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def idempotency_key(target_code: str, ref: t.TargetRef, field_key: str, new_value: Any) -> str:
    """target + kind + id + field + hash of the new value (ТЗ 12.2.1)."""
    return f"{target_code}:{ref.kind}:{ref.id}:{field_key}:{value_hash(new_value)}"


def is_manual_edit(site_value: Any, published_hash: str | None) -> bool:
    """The site value differs from what SKU wrote last (ТЗ 8.2.1).  Never published: nothing to protect yet."""
    return published_hash is not None and value_hash(site_value) != published_hash


@dataclass(frozen=True)
class Lock:
    fields: frozenset[str]            # empty = the whole product


def is_locked(field_key: str, lock: Lock | None) -> bool:
    return lock is not None and (not lock.fields or field_key in lock.fields)


def foreign_writer_covers(writer: t.ForeignWriter, field_key: str, product: Mapping[str, Any]) -> bool:
    """A foreign writer owns the field when the field is in its list and the product is in its scope.

    Scope keys are the product attributes the operator set once (supplier, brand).  An empty scope means everything.
    """
    if field_key not in writer.fields:
        return False
    return all(product.get(key) == wanted or (isinstance(wanted, (list, tuple, set)) and product.get(key) in wanted)
               for key, wanted in writer.scope.items())


def item_flags(*, field_key: str, old_value: Any, new_value: Any, site_value: Any, published_hash: str | None,
               lock: Lock | None, writers: Iterable[t.ForeignWriter], product: Mapping[str, Any],
               supplier_mode_external: bool = False, thresholds: Thresholds = DEFAULT) -> frozenset[str]:
    flags: set[str] = set()
    if is_manual_edit(site_value, published_hash):
        flags.add(t.MANUAL_EDIT)
    if supplier_mode_external or any(foreign_writer_covers(w, field_key, product) for w in writers):
        flags.add(t.FOREIGN_WRITER)
    if is_locked(field_key, lock):
        flags.add(t.LOCKED)
    if field_key == t.PRICE and isinstance(old_value, (int, float)) and isinstance(new_value, (int, float)) \
            and is_big_delta(float(old_value), float(new_value), thresholds):
        flags.add(t.BIG_DELTA)
    return frozenset(flags)


def may_apply(flags: Iterable[str]) -> bool:
    """An item with MANUAL_EDIT, FOREIGN_WRITER, LOCKED or BELOW_COST is not applied by default (ТЗ 8.2, 8.3)."""
    present = set(flags)
    return not (present & {t.MANUAL_EDIT, t.FOREIGN_WRITER, t.LOCKED, t.BELOW_COST})


def choose_by_source_priority(values: Mapping[str, Any], order: Sequence[str]) -> tuple[Any, frozenset[str]]:
    """Pick one supplier value by ``source_priority`` (ТЗ 8.2.5).

    With a priority list the first supplier that has a value wins.  Without a list, equal values are fine and
    different ones raise ``source_conflict``; an empty value never wins (8.2.4).
    """
    present = {k: v for k, v in values.items() if v not in (None, "")}
    if not present:
        return None, frozenset()
    for supplier in order:
        if supplier in present:
            return present[supplier], frozenset()
    distinct = {value_hash(v) for v in present.values()}
    if len(distinct) == 1:
        return next(iter(present.values())), frozenset()
    return None, frozenset({t.SOURCE_CONFLICT})


@dataclass(frozen=True)
class StandingRule:
    id: int
    field_kind: str
    condition: Mapping[str, Any]      # e.g. {"supplier": "kami", "max_change_pct": 5, "matched": true}
    max_items_per_day: int
    expires_at: datetime
    enabled: bool = True


def standing_rule_applies(rule: StandingRule, *, field_kind: str, flags: Iterable[str], now: datetime,
                          applied_today: int, facts: Mapping[str, Any]) -> bool:
    """May a standing rule approve this item without a person (ТЗ 11.1)?

    Never for a flag that needs single approval, never past the expiry or the daily limit, never for a
    field kind other than the rule's, and only when every condition key holds.  ``max_change_pct`` and ``matched``
    are built in; every other key must equal the fact of the same name.
    """
    if not rule.enabled or rule.field_kind != field_kind or now >= rule.expires_at:
        return False
    if applied_today >= rule.max_items_per_day:
        return False
    if set(flags) & (t.SINGLE_APPROVAL_FLAGS | t.BLOCKING_FLAGS):
        return False
    for key, wanted in rule.condition.items():
        if key == "max_change_pct":
            change = facts.get("change_pct")
            if change is None or abs(float(change)) > float(wanted):
                return False
        elif key == "matched":
            if bool(facts.get("matched")) != bool(wanted):
                return False
        elif facts.get(key) != wanted:
            return False
    return True
