"""The publisher worker: ``python -m publisher.prices.worker`` (ТЗ E2.1 §3, §7).

A separate process under the login role ``publisher_exec``.  Only it can read the write webhook and only it can write the
journal; the panel puts jobs into ``publisher.price_jobs`` and reads the result.  With the write switches off it still
checks the connection and builds plans, and refuses every apply job.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from universal_supplier.price_lists.site_reader import SiteReadError

from .. import config
from ..domain import types as t
from ..domain.rules import StandingRule, standing_rule_applies
from ..sources.site import read_webhook_file
from ..targets.bitrix_writer import ADD_METHOD, UPDATE_METHOD, PriceWriter, SecretError, secrets_dir, write_webhook
from . import codes
from .builder import build
from .executor import Executor, daily_applied
from .model import RuleSettings, money, price_text
from .site import PriceReader, base_row
from .sources import source_for
from .store import TARGET, PriceStageError, WorkerStore, approve_in_tx, dumps, standing_rule

LOGGER = logging.getLogger("publisher.prices")
MOSCOW = ZoneInfo("Europe/Moscow")
SCHEDULED_MODES = ("preview", "rest_manual", "rest_auto")
DAILY_WINDOW = timedelta(hours=3)                 # a daily slot missed by more than this waits for the next day
READ_METHODS = ("catalog.price.list", "catalog.priceType.list", "catalog.product.list", "catalog.product.offer.list")
SCHEDULE_EVERY = timedelta(minutes=1)
HEARTBEAT_SECONDS, IDLE_SECONDS = 30.0, 5.0


class Site:
    """Makes the reader and the writer of the target.  The URLs stay inside this object and the clients."""

    def __init__(self, env: Mapping[str, str], *, reader_transport=None, post=None, sleep=time.sleep, interval: float | None = None):
        self.read_file, self.directory = env.get("PUBLISHER_SITE_READ_WEBHOOK_FILE", "").strip(), secrets_dir(env)
        self.reader_transport, self.post, self.sleep, self.interval = reader_transport, post, sleep, interval

    def read_url(self) -> str:
        try:
            url = read_webhook_file(self.read_file) if self.read_file else ""
        except OSError:
            url = ""
        if not url:
            raise SecretError("SECRET_MISSING")
        return url

    def _interval(self, target) -> float:
        # Reader and writer pace themselves separately: half of the target's allowance each.
        return self.interval if self.interval is not None else max(0.5, 2.0 / float(target["rate_limit_rps"]))

    def reader(self, target) -> PriceReader:
        try:
            return PriceReader(self.read_url(), self.reader_transport, min_interval=self._interval(target), sleep=self.sleep)
        except SiteReadError:
            raise SecretError("SECRET_INVALID") from None

    def writer(self, target) -> PriceWriter:
        url = write_webhook(self.directory, target["secret_file"], self.read_url(), target["base_url"])
        return PriceWriter(url, self.post, min_interval=self._interval(target), sleep=self.sleep)

    def __call__(self, target) -> tuple[PriceReader, PriceWriter | None]:
        return self.reader(target), None if target.get("read_only") else self.writer(target)


class PriceWorker:
    def __init__(self, store: WorkerStore, site: Site, switches: config.Switches, *, cbr_transport=None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), sleep=time.sleep, stopping: Callable[[], bool] = lambda: False):
        self.store, self.site, self.switches, self.cbr_transport, self.now = store, site, switches, cbr_transport, now
        self._scheduled_at: datetime | None = None
        self.executor = Executor(store, site, switches, now=now, sleep=sleep, stopping=stopping)

    # ---- one turn
    def tick(self) -> bool:
        """Recover, schedule, do one job.  True when there was work."""
        self.store.beat(self.now(), {"enabled": self.switches.enabled, "write": self.switches.may_write(TARGET),
                                     "auto": self.switches.may_apply_standing_rules(TARGET)})
        self.recover()
        self.schedule()
        job = self.store.claim_job(self.now())
        if job is None:
            return False
        done = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(job["id"], done), daemon=True)
        beat.start()
        try:
            status, result, error = self._do(job)
        except (SiteReadError, SecretError) as problem:
            status, result, error = "failed", {}, problem.code
        except PriceStageError as problem:
            status, result, error = "failed", {"message": str(problem)}, "REFUSED"
        except Exception as problem:                 # noqa: BLE001 - a database or parser text may carry data: only the type is kept
            LOGGER.error("price_job_failed job=%s kind=%s error=%s", job["id"], job["kind"], type(problem).__name__)
            status, result, error = "failed", {"error_type": type(problem).__name__}, "INTERNAL"
        finally:
            done.set()
            beat.join()
        self.store.finish_job(job["id"], status, result=result, error=error, plan_id=result.get("plan_id"), run_id=result.get("run_id"))
        return True

    def _heartbeat(self, job_id: int, done: threading.Event) -> None:
        while not done.wait(HEARTBEAT_SECONDS):
            try:
                self.store.heartbeat(job_id, datetime.now(timezone.utc))
            except Exception as error:               # noqa: BLE001
                LOGGER.warning("price_heartbeat_failed error=%s", type(error).__name__)

    def _do(self, job: dict) -> tuple[str, dict, str | None]:
        if job["kind"] == "check_connection":
            return "succeeded", self.check_connection(), None
        if job["kind"] == "build_plan":
            return "succeeded", self.build_plan(job), None
        if job["kind"] == "apply":
            result = self.executor.run(job)
            if result.get("refused"):
                self._auto_failed(job)
                return "failed", result, result["refused"]
            if result["status"] != "succeeded":
                self._auto_failed(job)
            return "succeeded", result, result["stop_code"]
        if job["kind"] == "reconcile":
            result = self.executor.reconcile(job["run_id"], job["requested_by"])
            return ("failed", {}, "TARGET_BUSY") if result is None else ("succeeded", result, None)
        return "succeeded", self.accept_site_price(job), None

    def _auto_failed(self, job: dict) -> None:
        """Any trouble in an automatic run withdraws the permission until a person looks (ТЗ E2.1 §7.8)."""
        if job["requested_by"] is None and job["price_rule_id"] is not None:
            self.store.disable_auto(job["price_rule_id"])

    # ---- crash recovery
    def recover(self) -> None:
        for job in self.store.stale_jobs(self.now()):
            result: dict[str, Any] = {}
            if job["kind"] == "apply":
                if job["run_id"] is None:
                    self.store.refuse_plan(job["plan_id"], "INTERRUPTED")
                else:
                    settled = self.executor.reconcile(job["run_id"], None, crashed=True)
                    if settled is None:
                        continue                     # its process is still alive and holds the writer lock
                    result = settled
                self._auto_failed(job)
            self.store.finish_job(job["id"], "interrupted", result=result, error="INTERRUPTED")
            LOGGER.warning("price_job_interrupted job=%s kind=%s", job["id"], job["kind"])

    # ---- schedule
    def schedule(self) -> None:
        now = self.now()
        if self._scheduled_at is not None and timedelta(0) <= now - self._scheduled_at < SCHEDULE_EVERY:
            return
        self._scheduled_at = now
        local = now.astimezone(MOSCOW)
        with self.store.cursor() as q:
            target = self.store.target(q)
            for rule in self.store.rules(q, target["id"]).values():
                if rule.schedule_kind == "off" or rule.mode not in SCHEDULED_MODES or not rule.approved:
                    continue
                if rule.schedule_kind == "daily":
                    hour, minute = map(int, rule.schedule_time.split(":"))
                    due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if not due <= local < due + DAILY_WINDOW:
                        continue
                    slot = f"daily:{due.date().isoformat()}"
                else:
                    snapshot = source_for(q, rule.scope).snapshot()
                    if not snapshot.ref or ((snapshot.info or {}).get("run_status") == "partial" and not rule.allow_partial):
                        continue
                    slot = f"after:{snapshot.ref}"
                q.execute("""INSERT INTO publisher.price_jobs (kind, price_rule_id, slot) VALUES ('build_plan', %s, %s) ON CONFLICT DO NOTHING""", (rule.id, slot))

    # ---- jobs
    def check_connection(self) -> dict:
        """Reads only.  ``ok``: everything a dry run needs; ``write_ready``: also a separate write webhook that knows the update method."""
        target = self.store.target()
        result: dict[str, Any] = {"ok": False, "host": "sterbrust.com", "methods": {}, "base_type": None, "write_ready": False, "problems": []}

        def problem(code: str, detail: str = "") -> None:
            result["problems"].append({"code": code, "text": codes.text(code) + (f" ({detail})" if detail else "")})
        try:
            reader = self.site.reader(target)
        except SecretError as error:
            problem(error.code, "вебхук чтения")
            return result
        probes = {
            "catalog.priceType.list": reader.base_type,
            "catalog.price.list": lambda: reader._call("catalog.price.list", {"select": ["id", "productId", "catalogGroupId"], "filter": {"catalogGroupId": 1}, "start": 0}),
            "catalog.product.list": lambda: reader._call("catalog.product.list", {"select": ["id", "iblockId"], "filter": {"iblockId": 48}, "start": 0}),
            "catalog.product.offer.list": lambda: reader._call("catalog.product.offer.list", {"select": ["id", "iblockId", "parentId"], "filter": {"iblockId": 80}, "start": 0})}
        for method, probe in probes.items():
            try:
                answer = probe()
                result["methods"][method] = True
                if method == "catalog.priceType.list":
                    result["base_type"] = answer.id
                    if answer.id is None:
                        problem("BASE_TYPE_UNCONFIRMED", answer.problem)
            except SiteReadError as error:
                result["methods"][method] = False
                problem("SITE_UNAVAILABLE", f"{method}: {error.code}")
        result["ok"] = all(result["methods"].values()) and result["base_type"] is not None
        try:
            writer = self.site.writer(target)
            available = writer.method_available()
            result["methods"][UPDATE_METHOD] = available
            result["methods"][ADD_METHOD] = writer.method_available(ADD_METHOD)      # only for first prices: does not decide ``write_ready``
            result["write_ready"] = result["ok"] and available is True
            if not available:
                problem("AUTH_ERROR", f"{UPDATE_METHOD} недоступен вебхуку записи" if available is False else "сайт не ответил о доступности метода записи")
        except SecretError as error:
            result["methods"][UPDATE_METHOD] = None
            problem(error.code, "вебхук записи")
        return result

    def build_plan(self, job: dict) -> dict:
        now = self.now()
        with self.store.cursor() as q:
            target = self.store.target(q)
            rules = self.store.rules(q, target["id"])
            rule = next(r for r in rules.values() if r.id == job["price_rule_id"])
            reader = self.site.reader(target)
            base = reader.base_type()
            if base.id is None:
                raise SiteReadError("BASE_TYPE_UNCONFIRMED", base.problem)
            q.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")       # positions, links and claims of one moment
            try:
                source = source_for(q, rule.scope)
                snapshot = source.snapshot()
                built = build(q, reader, rule, rules, source.load(), snapshot, target_id=target["id"], base_group=base.id,
                              published=self.store.published(q, target["id"]), uncertain=self.store.uncertain(q),
                              previous_rows=self.store.previous_rows(q, rule.id), now=now, cbr_transport=self.cbr_transport)
            finally:
                q.execute("ROLLBACK")
        auto = job["slot"] is not None and rule.mode == "rest_auto"
        plan = self.store.save_plan(target["id"], rule, built, user_id=job["requested_by"], source="schedule" if job["slot"] else "panel", now=now)
        result = {"plan_id": plan["id"], "rows": len(built.rows), "items": len(built.items), "blockers": built.blockers}
        if auto:
            result["auto"] = self.approve_automatically(plan, rule)
        return result

    def approve_automatically(self, plan: dict, rule: RuleSettings) -> str:
        """Queue the green items of a scheduled plan under the standing permission.  Over a limit nothing is written at all."""
        now = self.now()
        with self.store.tx() as q:
            allowed = standing_rule(q, rule.id, rule.version, now)
            if not self.switches.may_apply_standing_rules(TARGET) or allowed is None:
                return self._note(q, plan, "PERMISSION_EXPIRED")
            if plan["summary"]["blockers"]:
                return self._note(q, plan, plan["summary"]["blockers"][0])
            q.execute("SELECT id, flags, evidence FROM publisher.plan_items WHERE plan_id = %s AND readiness = 'green' ORDER BY id", (plan["id"],))
            green = list(q.fetchall())
            used = daily_applied(q, allowed["id"], now)
            permission = StandingRule(allowed["id"], allowed["field_kind"], allowed["condition"], allowed["max_items_per_day"], allowed["expires_at"], allowed["enabled"])
            chosen = [i["id"] for i in green if standing_rule_applies(permission, field_kind=t.PRICE, flags=i["flags"], now=now, applied_today=used, facts={
                "price_rule_id": str(rule.id), "rule_version": rule.version, "matched": True, "change_pct": i["evidence"]["change_pct"]})]
            if used + len(green) > allowed["max_items_per_day"] or len(green) > rule.max_items_per_run:
                return self._note(q, plan, "AUTO_LIMIT")
            if not chosen:
                return self._note(q, plan, "NOTHING_TO_DO")
            approve_in_tx(q, plan, rule, chosen, user_id=None, standing_id=allowed["id"], now=now)
            return self._note(q, plan, "QUEUED")

    @staticmethod
    def _note(q, plan: dict, code: str) -> str:
        q.execute("UPDATE publisher.plans SET summary = summary || %s WHERE id = %s", (dumps({"auto": code}), plan["id"]))
        return code

    def accept_site_price(self, job: dict) -> dict:
        """The price on the site becomes our starting point, if it is still the one the operator saw."""
        ref, wanted = t.TargetRef(job["args"]["kind"], job["args"]["id"]), money(job["args"]["price"])
        target = self.store.target()
        reader = self.site.reader(target)
        base, code = base_row(reader.price_rows([ref.id])[ref.id], reader.base_type().id or 0)
        if base is None or money(base.price) != wanted:
            raise PriceStageError(codes.text(code) if code else "цена на сайте снова изменилась: проверьте цены заново")
        with self.store.tx() as q:
            self.store.set_published(q, target["id"], ref, price_text(wanted))
        return {"kind": ref.kind, "id": ref.id, "price": price_text(wanted)}


def database_config(env: Mapping[str, str]):
    """The worker's own login.  Without ``PUBLISHER_EXEC_DB_USER`` the standard ``DB_*`` variables are used (scratch databases)."""
    from universal_supplier.postgres import PostgresConfig
    login = env.get("PUBLISHER_EXEC_DB_USER", "").strip()
    if not login:
        return PostgresConfig.from_env()
    password_file, name = env.get("PUBLISHER_EXEC_DB_PASSWORD_FILE", "").strip(), env.get("PUBLISHER_EXEC_DB_NAME", "").strip()
    if not password_file or not name or not os.path.exists(password_file):
        raise SystemExit("PUBLISHER_EXEC_DB_USER задан, но нет PUBLISHER_EXEC_DB_NAME или файла пароля")
    return PostgresConfig(env.get("PUBLISHER_EXEC_DB_HOST", "127.0.0.1").strip(), int(env.get("PUBLISHER_EXEC_DB_PORT", "5432")), name, login,
                          Path(password_file).read_text(encoding="utf-8").strip(), env.get("PUBLISHER_EXEC_DB_SSLMODE", "disable").strip())


def main() -> None:     # pragma: no cover - the loop around tick()
    logging.basicConfig(level=os.environ.get("STERBRUST_LOG_LEVEL", "INFO"))
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.ERROR)     # their debug lines carry the request path, and the path is the secret
    switches = config.load()
    if not switches.enabled:
        raise SystemExit("PUBLISHER_ENABLED не равен YES: исполнитель не запускается")
    from universal_supplier.price_lists.fetch import cbr_transport
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    worker = PriceWorker(WorkerStore(database_config(os.environ)), Site(os.environ), switches, cbr_transport=cbr_transport, stopping=stop.is_set)
    LOGGER.info("price_worker_started write=%s auto=%s", switches.may_write(TARGET), switches.may_apply_standing_rules(TARGET))
    while not stop.is_set():
        try:
            busy = worker.tick()
        except Exception as error:                   # noqa: BLE001 - the database may be away for a while
            LOGGER.error("price_worker_tick_failed error=%s", type(error).__name__)
            busy = False
        if not busy:
            stop.wait(IDLE_SECONDS)


if __name__ == "__main__":     # pragma: no cover
    main()
