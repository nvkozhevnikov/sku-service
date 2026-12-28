"""Plain data types of the publisher.  No I/O, no database."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple

# Field kinds of a target.  ``code`` and ``seo`` are owned by the site and are never written (ТЗ 8.1).
PRICE, QUANTITY, AVAILABILITY_LABEL = "price", "quantity", "availability_label"
PROPERTIES, DESCRIPTION, MAIN_IMAGE, GALLERY = "properties", "description", "main_image", "gallery"
BADGES, NAME, BRAND, SECTION, ACTIVE, CODE, SEO = "badges", "name", "brand", "section", "active", "code", "seo"
FIELD_KINDS = (PRICE, QUANTITY, AVAILABILITY_LABEL, PROPERTIES, DESCRIPTION, MAIN_IMAGE, GALLERY, BADGES, NAME,
               BRAND, SECTION, ACTIVE, CODE, SEO)
FieldKind = str

# Flags of a plan item (ТЗ 8.2, 8.3, 11).
MANUAL_EDIT, FOREIGN_WRITER, LOCKED, SOURCE_CONFLICT = "manual_edit", "foreign_writer", "locked", "source_conflict"
BIG_DELTA, BELOW_COST, PRICE_ON_REQUEST, NEW_ENUM_VALUE = "big_delta", "below_cost", "price_on_request", "new_enum_value"
QUANTITY_APPROX, STALE = "quantity_approx", "stale"
REGIONAL_DIFFERS = "regional_differs"              # a regional price was not equal to BASE before the change
LINK_DIFFERS = "link_differs"                      # the card was found by its article, the saved link leads to another card
FIRST_PRICE = "first_price"                        # the card has no price record: the write creates one
# Flags that need a person to approve the item one by one; no standing rule may cover them (ТЗ 11.1.3).
SINGLE_APPROVAL_FLAGS = frozenset({BIG_DELTA, MANUAL_EDIT, FOREIGN_WRITER, NEW_ENUM_VALUE, SOURCE_CONFLICT, PRICE_ON_REQUEST, REGIONAL_DIFFERS,
                                   FIRST_PRICE, LINK_DIFFERS})
# Flags that forbid applying the item at all.
BLOCKING_FLAGS = frozenset({BELOW_COST, LOCKED})

ABSENT = "absent"                                  # VerifyResult.actual: the site answered, and the card has no price record

KIND_PRODUCT, KIND_OFFER = "product", "offer"      # TargetRef.kind: a product or a trade offer (ТП, infoblock 80)


class TargetRef(NamedTuple):
    kind: str   # "product" | "offer"
    id: str


@dataclass(frozen=True)
class PlanItem:
    ref: TargetRef
    field_key: str
    old_value: Any
    new_value: Any
    evidence: dict[str, Any] = field(default_factory=dict)
    flags: frozenset[str] = frozenset()
    idempotency_key: str = ""


@dataclass(frozen=True)
class TargetState:
    ref: TargetRef
    values: dict[str, Any]


@dataclass(frozen=True)
class ForeignWriter:
    writer: str                       # "kda:98"
    scope: dict[str, Any] = field(default_factory=dict)
    fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Problem:
    code: str
    message: str = ""


@dataclass(frozen=True)
class ApplyResult:
    ref: TargetRef
    field_key: str
    ok: bool
    request: dict[str, Any] = field(default_factory=dict)
    response: dict[str, Any] = field(default_factory=dict)
    error: str = ""


@dataclass(frozen=True)
class VerifyResult:
    ref: TargetRef
    field_key: str
    ok: bool
    actual: Any = None


@dataclass(frozen=True)
class ApplyLogEntry:
    run_id: int
    item_id: int
    ref: TargetRef
    field_key: str
    before: Any
    after: Any
