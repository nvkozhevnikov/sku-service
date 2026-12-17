"""Wiring from environment variables and the in-process morning scheduler.

Environment:
  PRICE_LISTS_ENABLED=YES            show the section and build the service
  PRICE_LISTS_STORAGE_DIR=/path      run files (outside the web root), required
  PRICE_LISTS_SCHEDULE=YES           start the morning scheduler thread in this process
  STERBRUST_READONLY_REST_URL_FILE   file with the read-only REST webhook URL (secret)
  STERBRUST_READONLY_REST_URL        same, inline (local runs only)

The scheduler only prepares files inside SKU (V5 §6.4).  It never writes to
the Sterbrust site.  One schedule run per profile per Moscow day; the
database unique index guarantees one running run per profile.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, time, timezone
from pathlib import Path

from .catalog import CatalogReader
from .fetch import cbr_transport, fetch_google_xlsx, fetch_url_file, fetch_yandex_file, yandex_list_files
from .generic import load_profile
from .fx import MOSCOW
from .profile import PriceProfile
from .service import PriceListService
from .site_reader import BitrixSiteReader, requests_transport
from .store import FileStorage, PostgresPriceListStore, ProfileBusy

LOGGER = logging.getLogger(__name__)


def enabled() -> bool:
    return os.environ.get("PRICE_LISTS_ENABLED") == "YES"


def schedule_enabled() -> bool:
    return os.environ.get("PRICE_LISTS_SCHEDULE") == "YES"


def webhook_url() -> str | None:
    path = os.environ.get("STERBRUST_READONLY_REST_URL_FILE")
    if path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            LOGGER.warning("price_lists_webhook_file_unreadable")
            return None
        return value or None
    return os.environ.get("STERBRUST_READONLY_REST_URL") or None


def site_reader_factory(profile: PriceProfile):
    url = webhook_url()
    if not url:
        return None
    return BitrixSiteReader(url, requests_transport(), profile)


def catalog_reader_factory():
    url = webhook_url()
    if not url:
        return None
    return CatalogReader(url, requests_transport())


def build_service(config, connection_factory=None) -> PriceListService:
    root = os.environ.get("PRICE_LISTS_STORAGE_DIR")
    if not root:
        raise RuntimeError("PRICE_LISTS_STORAGE_DIR is required when PRICE_LISTS_ENABLED=YES")
    service = PriceListService(PostgresPriceListStore(config, connection_factory=connection_factory), FileStorage(root),
                               google_fetch=fetch_google_xlsx, cbr_transport=cbr_transport,
                               site_reader_factory=site_reader_factory, catalog_reader_factory=catalog_reader_factory,
                               yandex_list=yandex_list_files, yandex_fetch=fetch_yandex_file, url_fetch=fetch_url_file)
    return service


class PriceListScheduler:
    def __init__(self, service: PriceListService, *, now=lambda: datetime.now(timezone.utc)):
        self.service = service
        self.now = now

    def due(self, profile: PriceProfile, profile_id: int) -> bool:
        current = self.now().astimezone(MOSCOW)
        hour, minute = (int(part) for part in profile.schedule_time.split(":"))
        if not profile.schedule_enabled or current.time() < time(hour, minute):
            return False
        return not self.service.store.has_run(profile_id, "schedule", current.date())

    def tick(self) -> list[int]:
        started = []
        for row in self.service.store.profiles():
            profile = load_profile(row["config"])
            if row["source_kind"] not in ("google_sheets", "yandex_disk", "url") or not self.due(profile, row["id"]):
                continue
            try:
                run = self.service.fetch_and_process(row["code"], None, trigger="schedule")
                started.append(run["id"])
                LOGGER.info("price_list_schedule_run profile=%s run=%s status=%s", row["code"], run["id"], run["status"])
            except ProfileBusy:
                LOGGER.info("price_list_schedule_busy profile=%s", row["code"])
        return started


def start_scheduler_thread(service: PriceListService, interval: float = 60.0) -> threading.Event:
    stop = threading.Event()
    scheduler = PriceListScheduler(service)

    def loop():
        while not stop.wait(interval):
            try:
                scheduler.tick()
            except Exception:  # noqa: BLE001 - keep the web process alive, retry next minute
                LOGGER.exception("price_list_scheduler_tick_failed")

    thread = threading.Thread(target=loop, name="price-list-scheduler", daemon=True)
    thread.start()
    return stop
