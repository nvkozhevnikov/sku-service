"""Wiring from the environment and the in-process worker loop (same pattern as the price-list scheduler).

Environment:
  SUPPLY_CHANNELS_ENABLED=YES          build the service and start the loop (default NO)
  SUPPLY_CHANNELS_STORAGE_DIR=/path    version files, outside the web root, required
  SUPPLY_CHANNELS_MAX_FILE_MB=N        file size limit, at most 100
  SUPPLY_CHANNELS_MAX_ROWS=N           row limit, at most 500000

The loop reads feeds and files into SKU only.  It never writes to a site.
"""
from __future__ import annotations

import logging
import threading

from . import config
from .service import ChannelService
from .storage import FileStore
from .store import PostgresChannelStore

LOGGER = logging.getLogger(__name__)
PURGE_EVERY_TICKS = 60 * 24


def build_service(db_config, connection_factory=None, env=None) -> ChannelService:
    root = config.storage_dir(env)
    if root is None:
        raise RuntimeError("SUPPLY_CHANNELS_STORAGE_DIR is required when SUPPLY_CHANNELS_ENABLED=YES")
    return ChannelService(PostgresChannelStore(db_config, connection_factory=connection_factory), FileStore(root),
                          config.limits(env))


def start_worker_thread(service: ChannelService, interval: float = 60.0) -> threading.Event:
    stop = threading.Event()

    def loop():
        ticks = 0
        while not stop.wait(interval):
            ticks += 1
            try:
                service.tick()
                if ticks % PURGE_EVERY_TICKS == 0:
                    service.purge_expired()
            except Exception:  # noqa: BLE001 - keep the web process alive, retry next minute
                LOGGER.exception("supply_channels_tick_failed")

    threading.Thread(target=loop, name="supply-channels", daemon=True).start()
    return stop
