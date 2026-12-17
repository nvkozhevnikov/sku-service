"""The interface of a publishing target (ТЗ 5.4).  A new site is a new class; the core, the panel and MCP stay."""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..domain.types import (ApplyLogEntry, ApplyResult, FieldKind, ForeignWriter, PlanItem, Problem, TargetRef,
                            TargetState, VerifyResult)


@runtime_checkable
class SiteTarget(Protocol):
    code: str                                                       # "sterbrust_bitrix"

    def capabilities(self) -> dict[str, set[FieldKind]]: ...        # TargetRef.kind -> fields the target can write
    def read(self, refs: list[TargetRef]) -> dict[TargetRef, TargetState]: ...
    def foreign_writers(self) -> list[ForeignWriter]: ...
    def validate(self, item: PlanItem) -> list[Problem]: ...
    def snapshot_before(self, items: list[PlanItem]) -> None: ...   # keep "before", including files
    def apply(self, items: list[PlanItem]) -> list[ApplyResult]: ...
    def verify(self, items: list[PlanItem]) -> list[VerifyResult]: ...
    def revert(self, log: ApplyLogEntry) -> ApplyResult: ...


SITE_TARGET_METHODS = ("capabilities", "read", "foreign_writers", "validate", "snapshot_before", "apply", "verify", "revert")
