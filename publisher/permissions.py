"""Permission names of the publisher (ТЗ 11).

Release E0 serves ``/publisher`` to the ADMIN role only: ``access_policy.request_permission`` returns
``accounts.admin`` for a path it does not know, and ADR-025 keeps that file out of this release (a change would reset the
engine fingerprint a second time).  The names are fixed here so the later release that teaches ``access_policy``
about them (one engine change, listed in its ADR) has one source.
"""
from __future__ import annotations

PERMISSIONS = {
    "publisher.read": "Публикации: просмотр",
    "publisher.draft": "Публикации: черновики планов",
    "publisher.approve": "Публикации: утверждение планов",
    "publisher.rules.manage": "Публикации: правила цены, наличия, плашек",
    "publisher.standing_rules.manage": "Публикации: постоянные правила",
    "publisher.mcp.manage": "Публикации: клиенты MCP",
    "channels.manage": "Каналы поставщиков: паспорта и профили файлов",
    "channels.upload": "Каналы поставщиков: ручная загрузка файла",
}

# The agent (MCP client) can hold these and nothing else (ТЗ 10.1).  The database repeats it in a CHECK.
AGENT_SCOPES = ("read", "draft", "review_note")
NEVER_FOR_AGENT = ("publisher.approve", "publisher.rules.manage", "publisher.standing_rules.manage",
                   "publisher.mcp.manage", "channels.manage", "channels.upload", "apply", "revert")
