"""Field owners, first-publication modes and match levels (ТЗ 8.1, 12.3).

``INITIAL_FIELD_POLICIES`` repeats the rows migration 028 inserts; a test compares the two.  The database table
``publisher.field_policies`` is the single source at run time (ТЗ 7.1); this module is the typed reading of it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from . import types as t

# Owners
OWNER_SKU, OWNER_HUMAN, OWNER_SITE = "sku", "human", "site"
# First-publication modes
OVERWRITE, ONLY_EMPTY, DO_NOT_TOUCH, NEW_ONLY, NEVER = "overwrite", "only_empty", "do_not_touch", "new_only", "never"
# Match levels
AUTO_STRICT, OPERATOR = "auto_strict", "operator"

# Statuses of ``product_matches.status`` (checked against migration 006 on 2026-12-17).
STATUS_EXACT, STATUS_HIGH = "EXACT_MATCH", "HIGH_CONFIDENCE_MATCH"
STATUS_REVIEW, STATUS_CONFLICT, STATUS_NEW = "REVIEW", "CONFLICT", "NEW_CANDIDATE"
RELIABLE_STATUSES = frozenset({STATUS_EXACT, STATUS_HIGH})
NEVER_PUBLISHED_STATUSES = frozenset({STATUS_REVIEW, STATUS_CONFLICT, STATUS_NEW})


@dataclass(frozen=True)
class FieldPolicy:
    field_kind: str
    owner: str
    first_publish_mode: str | None
    min_match_level: str | None
    needs_review: bool


def _p(kind, owner, mode, level, review=False) -> FieldPolicy:
    return FieldPolicy(kind, owner, mode, level, review)


INITIAL_FIELD_POLICIES: Mapping[str, FieldPolicy] = {p.field_kind: p for p in (
    _p(t.PRICE, OWNER_SKU, OVERWRITE, AUTO_STRICT),
    _p(t.QUANTITY, OWNER_SKU, OVERWRITE, AUTO_STRICT),
    _p(t.AVAILABILITY_LABEL, OWNER_SKU, OVERWRITE, AUTO_STRICT),
    _p(t.PROPERTIES, OWNER_SKU, ONLY_EMPTY, AUTO_STRICT),
    _p(t.DESCRIPTION, OWNER_SKU, ONLY_EMPTY, OPERATOR, True),
    _p(t.MAIN_IMAGE, OWNER_SKU, ONLY_EMPTY, OPERATOR, True),
    _p(t.GALLERY, OWNER_SKU, ONLY_EMPTY, OPERATOR, True),
    _p(t.BADGES, OWNER_SKU, None, AUTO_STRICT),
    _p(t.NAME, OWNER_SKU, DO_NOT_TOUCH, OPERATOR, True),
    _p(t.BRAND, OWNER_SKU, ONLY_EMPTY, OPERATOR, True),
    _p(t.SECTION, OWNER_HUMAN, NEW_ONLY, OPERATOR),
    _p(t.ACTIVE, OWNER_SKU, None, OPERATOR, True),
    _p(t.CODE, OWNER_SITE, NEVER, None),
    _p(t.SEO, OWNER_SITE, NEVER, None),
)}


@dataclass(frozen=True)
class MatchEvidence:
    status: str                       # product_matches.status of the current link
    equal_brand_and_article: bool = False
    equal_supplier_id_or_ean: bool = False   # for a file or feed source (ТЗ 8.1)
    operator_decision: bool = False          # an operator confirmed the link


def match_level_ok(required: str | None, match: MatchEvidence | None) -> bool:
    """May the match carry a field of this policy?  REVIEW, CONFLICT and NEW_CANDIDATE never publish (ТЗ 8.1)."""
    if required is None:
        return True
    if match is None:
        return False
    if match.operator_decision:
        return True
    if required == OPERATOR:
        return False
    if match.status not in RELIABLE_STATUSES:
        return False
    return match.equal_brand_and_article or match.equal_supplier_id_or_ean


def write_allowed_first_time(mode: str | None, *, site_value_empty: bool, is_new_product: bool,
                             enabled_for_product: bool = False) -> bool:
    """First publication of a field on a product (ТЗ 8.1).  After it, ``published_state`` and 8.2 decide."""
    if mode == NEVER:
        return False
    if mode is None:                   # no first-publication rule of its own (badges, active): 8.2 and the plan decide
        return True
    if mode == OVERWRITE:
        return True
    if mode == ONLY_EMPTY:
        return site_value_empty
    if mode == NEW_ONLY:
        return is_new_product
    if mode == DO_NOT_TOUCH:
        return enabled_for_product
    raise ValueError(f"unknown first publication mode: {mode!r}")


def policy_from_row(row: Mapping[str, Any]) -> FieldPolicy:
    return FieldPolicy(row["field_kind"], row["policy"], row["first_publish_mode"], row["min_match_level"],
                       bool(row["needs_review"]))
