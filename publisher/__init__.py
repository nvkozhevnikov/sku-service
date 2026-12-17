"""Publisher of the SKU catalog to sites (ADR-028, ТЗ TZ_PUBLISHER_MCP.md).

Release E0 holds the base only: schema, domain rules, the ``SiteTarget`` interface, the switches and the panel
hook.  Nothing here writes to a site.  An agent proposes, an operator approves, the worker writes (ТЗ 0).
"""
