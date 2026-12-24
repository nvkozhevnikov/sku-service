"""«Обновить каталог сайта»: read, compare, load.  Reads the site, writes only the SKU database.

Environment:
  SITE_CATALOG_ENABLED=YES       show the page and build the service
  SITE_CATALOG_STORAGE_DIR       snapshot files; default PRICE_LISTS_STORAGE_DIR/site-catalog
  SITE_CATALOG_WORKERS           parallel requests to the site, 1..4; default 2
  SITE_CATALOG_SCHEDULE=YES      nightly read at SITE_CATALOG_SCHEDULE_TIME (Moscow, default 03:30).
                                 It loads by itself only a snapshot without a single warning.
  STERBRUST_READONLY_REST_URL_FILE   the same read-only webhook as the price lists
"""
from __future__ import annotations

import logging
import os
import threading
import time as clock
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from universal_supplier.price_lists.catalog import CatalogReader
from universal_supplier.price_lists.fx import MOSCOW
from universal_supplier.price_lists.runtime import webhook_url
from universal_supplier.price_lists.site_reader import SiteReadError, requests_transport

from .reader import SiteCatalogReader
from .registry import Comparison, RowBuilder, assess
from .store import (APPLIED, APPLYING, BLOCKED, CANCELLED, FAILED, READING, READY, RefreshBusy, RefreshRefused, SiteCatalogStore, SnapshotFiles)

LOGGER = logging.getLogger(__name__)
MAX_AGE_HOURS = 24
SCHEDULE_WINDOW = timedelta(hours=2)
STAGE_LABELS = {READING: "читаем сайт", READY: "готов, ждёт решения", BLOCKED: "не прошёл проверку",
                APPLYING: "загружаем в SKU", APPLIED: "загружен", FAILED: "ошибка", CANCELLED: "отменён"}
ERRORS = {"SITE_WEBHOOK_INVALID": "Не настроен адрес чтения сайта.", "SITE_UNAVAILABLE": "Сайт не отвечает.",
          "SITE_HTTP_ERROR": "Сайт ответил ошибкой.", "SITE_API_ERROR": "Сайт отклонил запрос.",
          "SITE_SNAPSHOT_INCOMPLETE": "Сайт отдал неполный список карточек."}


class Cancelled(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get("SITE_CATALOG_ENABLED") == "YES"


def schedule_enabled() -> bool:
    return os.environ.get("SITE_CATALOG_SCHEDULE") == "YES"


def site_reader() -> SiteCatalogReader:
    url = webhook_url()
    if not url:
        raise SiteReadError("SITE_WEBHOOK_INVALID", "нет адреса")
    transport = requests_transport()
    return SiteCatalogReader(lambda: CatalogReader(url, transport), workers=int(os.environ.get("SITE_CATALOG_WORKERS") or 2))


def build_service(config, connection_factory=None) -> "SiteCatalogService":
    root = os.environ.get("SITE_CATALOG_STORAGE_DIR")
    if not root and os.environ.get("PRICE_LISTS_STORAGE_DIR"):
        root = str(Path(os.environ["PRICE_LISTS_STORAGE_DIR"]) / "site-catalog")
    if not root:
        raise RuntimeError("SITE_CATALOG_STORAGE_DIR is required when SITE_CATALOG_ENABLED=YES")
    return SiteCatalogService(SiteCatalogStore(config, connection_factory), SnapshotFiles(root), site_reader)


def _spawn(target, *args) -> None:
    threading.Thread(target=target, args=args, name="site-catalog-refresh", daemon=True).start()


def _message(error: Exception) -> str:
    """For the page: never the text of a request, it may hold the webhook address."""
    if isinstance(error, SiteReadError):
        return ERRORS.get(error.code, "Сайт вернул неожиданный ответ.") + f" ({error.code})"
    return f"Внутренняя ошибка: {type(error).__name__}. Подробности — в журнале сервиса."


class SiteCatalogService:
    def __init__(self, store, files: SnapshotFiles, reader_factory, *, spawn=_spawn, link_check=None):
        self.store, self.files, self.reader_factory, self.spawn = store, files, reader_factory, spawn
        self.link_check = link_check or self._check_links

    # -- read ----------------------------------------------------------------------------------------------
    def start_read(self, user_id: int | None = None, trigger: str = "manual") -> int:
        run_id = self.store.start(trigger, user_id)
        self.spawn(self.read, run_id)
        return run_id

    def read(self, run_id: int) -> str:
        try:
            stage = self._read(run_id)
        except Cancelled:
            stage = CANCELLED
        except Exception as error:  # noqa: BLE001 - the thread has nobody to raise to; the page shows the run
            LOGGER.exception("site_catalog_read_failed run=%s", run_id)
            stage = FAILED
            self.store.finish(run_id, FAILED, error=_message(error))
        if stage != READY:
            self.files.path(run_id).unlink(missing_ok=True)
        return stage

    def _beat(self, run_id: int, **progress) -> None:
        if not self.store.beat(run_id, progress=progress):
            raise Cancelled

    def _read(self, run_id: int) -> str:
        started, reader = clock.monotonic(), self.reader_factory()
        self._beat(run_id, done=0, total=0)
        properties, sections, brands = reader.metadata()
        ids = reader.product_ids()
        total = len(ids)
        self._beat(run_id, done=0, total=total)
        comparison, builder = Comparison(*self.store.current()), RowBuilder(properties, sections, brands)

        def rows():
            last = clock.monotonic()
            for page in reader.products(ids, properties):
                for product in page:
                    row = builder.row(product)
                    comparison.add(row)
                    yield row
                if clock.monotonic() - last > 5:
                    last = clock.monotonic()
                    self._beat(run_id, done=comparison.counts["read"], total=total)

        digest = self.files.write(run_id, rows())
        report = comparison.finish()
        vanished = total - report["counts"]["read"]
        blockers, warnings = assess(report, vanished)
        stage = BLOCKED if blockers else READY
        done = self.store.finish(run_id, stage, discovered=total, sha256=digest, report=report, vanished=vanished, blockers=blockers,
                                 warnings=warnings, seconds=round(clock.monotonic() - started), progress={"done": total, "total": total},
                                 site={"properties": len(properties), "sections": len(sections), "brands": len(brands)})
        if not done:
            raise Cancelled
        if stage == READY:
            self.files.keep_only(run_id)  # a newer snapshot replaces the one nobody loaded
        return stage

    def cancel(self, run_id: int) -> bool:
        done = self.store.cancel(run_id)
        if done:
            self.files.path(run_id).unlink(missing_ok=True)
        return done

    # -- load ----------------------------------------------------------------------------------------------
    def start_apply(self, run_id: int) -> None:
        meta = self.store.begin_apply(run_id, MAX_AGE_HOURS)
        self.spawn(self.apply, run_id, meta)

    def apply(self, run_id: int, meta: dict) -> str:
        expected = meta["report"]["counts"]["read"]
        last = [clock.monotonic()]

        def progress(done: int) -> None:
            if clock.monotonic() - last[0] > 5:
                last[0] = clock.monotonic()
                self._beat(run_id, done=done, total=expected)

        try:
            if self.files.digest(run_id) != meta["sha256"]:
                raise ValueError("SNAPSHOT_FILE_CHANGED")
            result = self.store.apply_rows(run_id, self.files.rows(run_id), expected, progress)
        except Exception as error:  # noqa: BLE001 - the transaction is rolled back; the page shows the run
            LOGGER.exception("site_catalog_apply_failed run=%s", run_id)
            self.store.finish(run_id, FAILED, error="Загрузка отменена целиком, прежний каталог сохранён. " + _message(error))
            return FAILED
        finally:
            self.files.path(run_id).unlink(missing_ok=True)
        LOGGER.info("site_catalog_applied run=%s counts=%s", run_id, result["counts"])
        try:
            self.store.note(run_id, link_checks=self.link_check(result["lost_links"]))
        except Exception:  # noqa: BLE001 - the catalog is loaded; the next pass of the supplier checks the links again
            LOGGER.exception("site_catalog_link_check_failed run=%s", run_id)
            self.store.note(run_id, link_checks={"error": "Проверка связей не прошла. Она повторится при следующем сборе поставщика."})
        return APPLIED

    def _check_links(self, sources: dict[str, list[str]]) -> dict:
        """Saved links whose site card is gone go to the review queue.  The link itself is never changed."""
        from universal_supplier.automatic_matching import run_post_ingest
        found: dict[str, dict] = {}
        for code, external_ids in sources.items():
            result = run_post_ingest(self.store.config, code, external_ids)
            found[code] = {"sources": len(external_ids), "recorded": result.get("link_checks", {}), "mode": result.get("mode", "")}
        return found

    # -- schedule ------------------------------------------------------------------------------------------
    def tick(self, now: datetime | None = None) -> str | None:
        current = (now or datetime.now(timezone.utc)).astimezone(MOSCOW)
        hour, minute = (int(part) for part in (os.environ.get("SITE_CATALOG_SCHEDULE_TIME") or "03:30").split(":"))
        begin = datetime.combine(current.date(), time(hour, minute), tzinfo=current.tzinfo)
        if not begin <= current < begin + SCHEDULE_WINDOW or self.store.started_today("schedule"):
            return None
        try:
            run_id = self.store.start("schedule", None)
        except RefreshBusy:
            return None
        stage = self.read(run_id)
        if stage != READY or self.store.run(run_id)["metadata"]["warnings"]:
            return stage  # waits for a person
        return self.apply(run_id, self.store.begin_apply(run_id, MAX_AGE_HOURS))


def start_scheduler_thread(service: SiteCatalogService, interval: float = 60.0) -> threading.Event:
    stop = threading.Event()

    def loop():
        while not stop.wait(interval):
            try:
                service.tick()
            except Exception:  # noqa: BLE001 - keep the web process alive, retry next minute
                LOGGER.exception("site_catalog_scheduler_tick_failed")

    threading.Thread(target=loop, name="site-catalog-scheduler", daemon=True).start()
    return stop


__all__ = ["RefreshBusy", "RefreshRefused", "SiteCatalogService", "build_service", "enabled", "schedule_enabled", "start_scheduler_thread"]
