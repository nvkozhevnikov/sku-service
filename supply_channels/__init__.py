"""Supply channels: files and feeds as a source of supplier offers (ADR-029, ТЗ TZ_PUBLISHER_MCP.md §6).

Every channel produces the same result as a page crawl: ``offers`` rows plus observations that carry
their *origin* (here a file version and a row number).  Matching and the publisher do not know the channel.
"""
