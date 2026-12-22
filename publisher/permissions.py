"""Permission names of the publisher (ТЗ 11).

Release E1 teaches ``universal_supplier/control_plane/access_policy.py`` these names and the path rules for
``/publisher`` (one engine change, listed in ADR-028).  This module stays the source of the names; a test compares it with
the engine table.  The prefixes are «explicit only»: a user with no permission list gets none of them, only ADMIN does.
"""
from __future__ import annotations

PERMISSIONS = {
    "publisher.read": "Публикации: просмотр",
    "publisher.draft": "Публикации: черновики планов",
    "publisher.approve": "Публикации: утверждение планов",
    "publisher.revert": "Публикации: откат записанных цен",
    "publisher.rules.manage": "Публикации: правила цены, наличия, плашек",
    "publisher.standing_rules.manage": "Публикации: постоянные правила",
    "publisher.mcp.manage": "Публикации: клиенты MCP",
    "channels.manage": "Каналы поставщиков: паспорта и профили файлов",
    "channels.upload": "Каналы поставщиков: ручная загрузка файла",
}

# The agent (MCP client) can hold these and nothing else (ТЗ 10.1).  The database repeats it in a CHECK.
AGENT_SCOPES = ("read", "draft", "review_note")
NEVER_FOR_AGENT = ("publisher.approve", "publisher.revert", "publisher.rules.manage", "publisher.standing_rules.manage",
                   "publisher.mcp.manage", "channels.manage", "channels.upload", "apply", "revert")
