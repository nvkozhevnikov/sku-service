"""Manifest of the MCP tools (ТЗ 10.2) and what each may touch.

The MCP server itself comes with E1.  The manifest exists now so the rule "an agent proposes, an operator approves,
the worker writes" is a testable fact: every tool has one effect, and no effect reaches a site, an approval, a file
upload or a standing rule.  The server must build its tool list from this table and nothing else.
"""
from __future__ import annotations

from dataclasses import dataclass

READ, DRAFT, NOTE = "read", "draft", "review_note"      # the only scopes an agent can hold (ТЗ 10.1.4)


@dataclass(frozen=True)
class Tool:
    name: str
    scope: str                 # read | draft | review_note
    writes: str                # "" | "sku_draft" | "sku_note": the only data an MCP tool may change
    read_only_hint: bool


def _read(name: str) -> Tool:
    return Tool(name, READ, "", True)


def _draft(name: str) -> Tool:
    return Tool(name, DRAFT, "sku_draft", False)


TOOLS: tuple[Tool, ...] = (
    _read("search_products"), _read("get_product"), _read("get_site_product"), _read("compare_product"),
    _read("get_product_signals"), _read("coverage_report"), _read("readiness_report"), _read("find_gaps"),
    _read("list_channels"), _read("get_channel"), _read("reconcile_supplier"), _read("list_review_cases"),
    _read("list_plans"), _read("get_plan"), _read("get_apply_run"), _read("get_field_policies"),
    _draft("draft_price_stock_plan"), _draft("draft_content_plan"), _draft("draft_badge_plan"),
    _draft("draft_new_products_plan"), _draft("draft_retire_plan"), _draft("draft_news"), _draft("draft_promotion"),
    _draft("edit_plan_items"), _draft("submit_plan"),
    Tool("add_review_note", NOTE, "sku_note", False),
    _draft("suggest_channel_passport"),
)

# A tool name starts with a verb.  These verbs would mean a way to change a site or to skip the operator.
# («get_apply_run» only reads the result of a run: its verb is «get».)
FORBIDDEN_VERBS = frozenset({"approve", "apply", "revert", "upload", "publish", "write", "delete", "create", "enable", "run"})
FORBIDDEN_WORDS = frozenset({"standing", "rule", "rules"})     # no tool manages a standing rule or a price rule
ALLOWED_WRITES = frozenset({"", "sku_draft", "sku_note"})


def tool_names() -> tuple[str, ...]:
    return tuple(tool.name for tool in TOOLS)
