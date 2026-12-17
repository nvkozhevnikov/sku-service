"""MCP tool manifest: an agent with read, draft and review_note has no way to change a site (ТЗ 13.1 item 5, ТЗ 10).

The MCP server itself is a later stage (E1).  This test fixes the contract the server must be built from: the list is
walked tool by tool, and no tool, scope or module can reach a site write, an approval, a file upload or a rule.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from publisher import mcp_manifest as manifest
from publisher.permissions import AGENT_SCOPES, NEVER_FOR_AGENT, PERMISSIONS

ROOT = Path(__file__).resolve().parents[1]
SPEC = (ROOT / "docs" / "TZ_PUBLISHER_MCP.md").read_text(encoding="utf-8")


def spec_tool_names() -> set[str]:
    """Every tool name in the tables of section 10.2 of the ТЗ."""
    section = SPEC[SPEC.index("### 10.2. Инструменты"):SPEC.index("### 10.3. Ответы")]
    names: set[str] = set()
    for line in section.splitlines():
        if line.startswith("| `"):
            names.update(re.findall(r"`([a-z_]+)`", line.split("|")[1]))
    return names


def test_manifest_lists_exactly_the_tools_of_the_tz():
    assert set(manifest.tool_names()) == spec_tool_names()
    assert len(manifest.tool_names()) == len(set(manifest.tool_names())) == 27


@pytest.mark.parametrize("tool", manifest.TOOLS, ids=lambda tool: tool.name)
def test_every_tool_has_one_harmless_effect(tool):
    assert tool.scope in AGENT_SCOPES                                     # read, draft or review_note, nothing else
    assert tool.writes in manifest.ALLOWED_WRITES                         # nothing but SKU drafts and notes
    assert (tool.scope == manifest.READ) == (tool.writes == "") == tool.read_only_hint
    words = tool.name.split("_")
    assert words[0] not in manifest.FORBIDDEN_VERBS and not set(words) & manifest.FORBIDDEN_WORDS, tool.name


def test_no_tool_can_approve_apply_revert_upload_or_manage_rules():
    verbs = {name.split("_")[0] for name in manifest.tool_names()}
    assert verbs == {"search", "get", "compare", "coverage", "readiness", "find", "list", "reconcile", "draft", "edit", "submit",
                     "add", "suggest"}
    assert not verbs & manifest.FORBIDDEN_VERBS
    assert {"approve_plan", "apply_plan", "revert_run", "upload_file", "create_standing_rule"}.isdisjoint(manifest.tool_names())


def test_the_agent_scopes_are_exactly_read_draft_review_note():
    assert AGENT_SCOPES == ("read", "draft", "review_note")
    assert {tool.scope for tool in manifest.TOOLS} == set(AGENT_SCOPES)


def test_what_an_agent_may_never_hold_is_a_real_permission_or_action():
    for item in NEVER_FOR_AGENT:
        assert item in PERMISSIONS or item in ("apply", "revert")
    assert not set(AGENT_SCOPES) & set(NEVER_FOR_AGENT)


def test_the_manifest_cannot_reach_a_target_module():
    """The manifest and the permission module import nothing that can write: no target, worker, HTTP client or channel code."""
    for name in ("mcp_manifest.py", "permissions.py"):
        tree = ast.parse((ROOT / "publisher" / name).read_text(encoding="utf-8"))
        imported = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        assert not [m for m in imported if m.startswith(("publisher.targets", "publisher.worker", "requests", "httpx", "supply_channels"))], name


def test_only_publisher_targets_may_name_a_site_write():
    """E0 has no target code yet; a write call of a site may appear nowhere else in ``publisher/``."""
    forbidden = re.compile(r"catalog\.product\.(add|update)|catalog\.price\.(add|update)|\.delete\b|stb\.content\.|/rest/")
    for path in (ROOT / "publisher").rglob("*.py"):
        if "targets" in path.relative_to(ROOT / "publisher").parts:
            continue
        assert not forbidden.search(path.read_text(encoding="utf-8")), path


def test_a_client_row_cannot_hold_more_than_the_agent_scopes_in_the_database_contract():
    sql = (ROOT / "migrations" / "028_publisher.sql").read_text(encoding="utf-8")
    assert "scopes <@ ARRAY['read', 'draft', 'review_note']::text[]" in sql
