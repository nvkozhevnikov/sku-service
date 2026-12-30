"""Panel section «Публикации».  ``mount`` is called by the engine hook ``routes/publisher_mount.py``.

``PUBLISHER_ENABLED=YES`` shows the pages.  ``SUPPLY_CHANNELS_ENABLED=YES`` starts loading of files and feeds.
With both off (the default) nothing is registered and no thread starts.
"""
from __future__ import annotations

import logging
from pathlib import Path

from .. import config

LOGGER = logging.getLogger(__name__)
TEMPLATES = Path(__file__).resolve().parent / "templates"


def build_channel_service(ctx, switches: config.Switches):
    """Channel service on the panel database, or None when this panel has no PostgreSQL (tests, snapshot view)."""
    db_config = getattr(getattr(ctx, "store", None), "config", None)
    if db_config is None:
        return None
    from supply_channels import config as channel_config
    from supply_channels.runtime import build_service
    if not (switches.supply_channels_enabled or channel_config.storage_dir()):
        # pages only: a store without a file directory is enough to list and edit passports
        from supply_channels.service import ChannelService
        from supply_channels.storage import FileStore
        from supply_channels.store import PostgresChannelStore
        return ChannelService(PostgresChannelStore(db_config, connection_factory=getattr(ctx.store, "connection_factory", None)),
                              FileStore(Path("/nonexistent-supply-channels")), channel_config.limits())
    return build_service(db_config, getattr(ctx.store, "connection_factory", None))


def build_client_store(ctx):
    """MCP clients on the panel database, or None when this panel has no PostgreSQL."""
    db_config = getattr(getattr(ctx, "store", None), "config", None)
    if db_config is None:
        return None
    from ..clients import ClientStore
    return ClientStore(db_config, connection_factory=getattr(ctx.store, "connection_factory", None))


def build_price_store(ctx):
    """Price stage on the panel database, or None when this panel has no PostgreSQL."""
    db_config = getattr(getattr(ctx, "store", None), "config", None)
    if db_config is None:
        return None
    from ..prices.store import PanelStore
    return PanelStore(db_config, connection_factory=getattr(ctx.store, "connection_factory", None))


def mount(app, ctx) -> None:
    # The engine has one hook for sections that live outside the engine fingerprint (ADR-025, ADR-041).
    # «UniSender» has its own switch and must not depend on the publisher, nor break it.
    try:
        from unisender.web import mount as mount_unisender
        mount_unisender(app, ctx)
    except Exception:  # noqa: BLE001 - the panel and the publisher stay up
        LOGGER.exception("unisender_mount_failed")
    switches = config.load()
    app.state.publisher_switches = switches
    if not (switches.enabled or switches.supply_channels_enabled):
        return
    service = build_channel_service(ctx, switches)
    app.state.channel_service = service
    if switches.enabled:
        from .router import register
        app.state.client_store = build_client_store(ctx)
        app.state.price_store = build_price_store(ctx)
        register(app, ctx, switches)
        from .prices import register as register_prices
        register_prices(app, ctx, switches)
    if switches.supply_channels_enabled and service is not None:
        from supply_channels.runtime import start_worker_thread
        app.state.channel_worker_stop = start_worker_thread(service)
        LOGGER.info("supply_channels_worker_started")
