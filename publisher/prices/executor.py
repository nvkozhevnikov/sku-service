"""Apply an approved plan, one card at a time (ТЗ E2.1 §7, §9).

approval -> run checks -> for every item: stop signals, source and link again, live price, INTENT in the journal, one
request, read back, RESULT in the journal.

A request is repeated only when the site refused it for its rate limit *and* a read shows the old price.  Anything
unknown becomes UNCERTAIN and stops the run: the next step is a check by reading, never another write.  REST has no
compare-and-swap, so a foreign write between our read and our request cannot be excluded, only noticed.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Mapping

from universal_supplier.price_lists.fx import FxRate, moscow_today
from universal_supplier.price_lists.site_reader import SiteReadError

from ..config import Switches
from ..domain import types as t
from ..domain.price_rule import Fx
from ..domain.thresholds import DEFAULT
from ..targets.bitrix_writer import UPDATE_METHOD, SecretError
from ..targets.sterbrust_bitrix import SterbrustBitrix
from .claims import Claims
from .model import REST_MODES, RuleSettings, final_price, price_text
from .sources import source_for
from .store import TARGET, WorkerStore, canary_done, standing_rule

LOGGER = logging.getLogger("publisher.prices")
WRITER_LOCK = 7306202612                         # pg advisory lock: one writer to the site, whatever the queue says
READBACK_PAUSES = (0.0, 2.0, 5.0, 10.0)
LIMIT_PAUSES = (10.0, 30.0)
MAX_ERRORS_IN_A_ROW = 3


class Stop(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def plan_item(row: Mapping[str, Any]) -> t.PlanItem:
    return t.PlanItem(t.TargetRef(row["target_ref_kind"], row["target_ref_id"]), row["field_key"], row["old_value"], row["new_value"], row["evidence"],
                      frozenset(row["flags"]), row["idempotency_key"])


class Executor:
    def __init__(self, store: WorkerStore, site_factory: Callable[[Mapping[str, Any]], tuple], switches: Switches, *,
                 now: Callable[[], datetime], sleep: Callable[[float], None] = time.sleep, stopping: Callable[[], bool] = lambda: False):
        # site_factory(target row) -> (reader, writer); raises SecretError
        self.store, self.site_factory, self.switches, self.now, self.sleep, self.stopping = store, site_factory, switches, now, sleep, stopping

    @contextmanager
    def writer_lock(self):
        with self.store.cursor() as q:
            q.execute("SELECT pg_try_advisory_lock(%s) AS ok", (WRITER_LOCK,))
            if not q.fetchone()["ok"]:
                yield False
                return
            try:
                yield True
            finally:
                q.execute("SELECT pg_advisory_unlock(%s)", (WRITER_LOCK,))

    # ---- checks
    def _state(self, q, plan_id: int) -> tuple[dict, dict, RuleSettings, dict[str, RuleSettings]]:
        q.execute("SELECT * FROM publisher.plans WHERE id = %s", (plan_id,))
        plan = q.fetchone()
        target = self.store.target(q)
        rules = self.store.rules(q, target["id"])
        rule = next(r for r in rules.values() if r.id == plan["price_rule_id"])
        return plan, target, rule, rules

    def gate(self, plan: Mapping[str, Any], target: Mapping[str, Any], rule: RuleSettings, items: list[dict], q) -> str:
        """Why nothing may be written right now, or ''.  Asked before the run and again before every item."""
        if not self.switches.may_write(TARGET):
            return "WRITE_DISABLED"
        if not target["enabled"] or target["id"] != plan["target_id"]:
            return "TARGET_DISABLED"
        if plan["kind"] == "revert":
            return "EXTERNAL_WRITER" if rule.owner == "external" else ""       # a stopped rule can still be rolled back
        if rule.mode == "stopped":
            return "RULE_STOPPED"
        if rule.mode not in REST_MODES:
            return "RULE_NOT_REST"
        if rule.effective_owner != "sku_rest":
            return "EXTERNAL_WRITER" if rule.effective_owner == "external" else "OWNER_HOLD"
        if rule.version != plan["rule_version"]:
            return "RULE_CHANGED"
        if any(i["standing_rule_id"] for i in items):
            allowed = standing_rule(q, rule.id, rule.version, self.now())
            if not self.switches.may_apply_standing_rules(TARGET) or rule.mode != "rest_auto" or not allowed:
                return "PERMISSION_EXPIRED"
        return ""

    def _still_true(self, q, item: t.PlanItem, rule: RuleSettings, rules: Mapping[str, RuleSettings], target_id: int) -> tuple[str, str]:
        """The source position, its link, the price it gives and the right to set it are what the plan saw."""
        evidence, now = item.evidence, self.now()
        today = moscow_today(now)
        rate = FxRate.from_dict(evidence["fx"]) if evidence.get("fx") else None
        fx = {rate.currency: Fx(rate.per_unit, rate.rate_date)} if rate else {}
        wanted = {s["ref"]: s["fingerprint"] for s in evidence["sources"]}
        found = {c.source_ref: c for c in source_for(q, rule.scope).load(wanted)}
        for ref, mark in wanted.items():
            if ref not in found or found[ref].fingerprint != mark:
                return "STALE_PLAN", f"изменилась позиция {ref}"
            value, code, _ = final_price(found[ref], rule, now=now, today=today, fx=fx)
            if code or price_text(value) != item.new_value:
                return "STALE_PLAN", code or "источник даёт другую цену"
        claims = Claims(q, rules, target_id=target_id, now=now, today=today, fx=fx).load([item.ref], {item.ref: evidence.get("parent_id")})
        return claims.verdict(rule, item.ref, evidence.get("parent_id"), Decimal(item.new_value), evidence.get("brand") or "")

    def _locked(self, q, item: t.PlanItem, target_id: int) -> bool:
        ids = [item.ref.id] + ([item.evidence["parent_id"]] if item.evidence.get("parent_id") else [])
        q.execute("""SELECT 1 FROM publisher.product_locks WHERE target_id = %s AND target_ref_id = ANY(%s)
                     AND (cardinality(fields) = 0 OR 'price' = ANY(fields)) LIMIT 1""", (target_id, ids))
        return q.fetchone() is not None

    # ---- run
    def run(self, job: Mapping[str, Any]) -> dict:
        """Returns the counters of the run, or ``{'refused': code}`` when it did not start."""
        plan_id = job["plan_id"]
        with self.writer_lock() as free:
            if not free:
                self.store.refuse_plan(plan_id, "TARGET_BUSY")
                return {"refused": "TARGET_BUSY"}
            with self.store.cursor() as q:
                plan, target, rule, _ = self._state(q, plan_id)
                q.execute("SELECT * FROM publisher.plan_items WHERE plan_id = %s AND decision = 'approved' AND apply_state = 'pending' ORDER BY id", (plan_id,))
                items = list(q.fetchall())
                pilot = plan["kind"] == "revert" or canary_done(q, rule.id)
                code = self._refusal(q, plan, target, rule, items, pilot)
            site = None
            if not code:
                try:
                    reader, writer = self.site_factory(target)
                    base = reader.base_type()
                    code = "" if base.id is not None else "BASE_TYPE_UNCONFIRMED"
                    site = SterbrustBitrix(reader, writer, base.id)
                except SecretError as error:
                    code = error.code
                except SiteReadError:
                    code = "SITE_UNAVAILABLE"
            if code:
                self.store.refuse_plan(plan_id, code)
                return {"refused": code}
            run_id = self.store.begin_run(plan_id, "full" if pilot else "canary", len(items), job["requested_by"], job["id"])
            stop_code = None
            try:
                self._items(site, plan, target["id"], run_id, items, job["requested_by"])
            except Stop as stop:
                stop_code = stop.code
            except Exception as error:           # noqa: BLE001 - the run must end with a true report
                LOGGER.error("price_run_failed run=%s error=%s", run_id, type(error).__name__)
                self._settle_open(site, plan, target["id"], run_id)
                stop_code = "INTERNAL"
            return {"run_id": run_id, **self.store.finish_run(run_id, plan_id, stop_code)}

    def _refusal(self, q, plan, target, rule, items, pilot) -> str:
        if plan["status"] != "approved" or not items:
            return "PLAN_NOT_APPROVED"
        if plan["valid_until"] is None or plan["valid_until"] <= self.now():
            return "PLAN_EXPIRED"
        limit = None if plan["kind"] == "revert" else (rule.max_items_per_run if pilot else DEFAULT.first_run_items)
        if limit is not None and len(items) > limit:
            return "PLAN_NOT_APPROVED"
        return self.gate(plan, target, rule, items, q)

    def _items(self, site: SterbrustBitrix, plan, target_id: int, run_id: int, items: list[dict], user_id: int | None) -> None:
        errors = 0
        for row in items:
            if self.stopping():
                raise Stop("INTERRUPTED")
            with self.store.cursor() as q:
                _, target, rule, rules = self._state(q, plan["id"])
                if code := self.gate(plan, target, rule, [row], q):
                    raise Stop(code)
                item = plan_item(row)
                if plan["kind"] == "revert":
                    code, detail = ("MANUAL_LOCK", "") if self._locked(q, item, target_id) else ("", "")
                else:
                    code, detail = self._still_true(q, item, rule, rules, target_id)
            if code:
                self._skip(run_id, row, "stale", code, target_id, user_id, detail)
                continue
            try:
                site.snapshot_before([item])
            except SiteReadError:
                raise Stop("SITE_UNAVAILABLE") from None
            if problems := site.validate(item):
                self._skip(run_id, row, "stale", problems[0].code, target_id, user_id, problems[0].message)
                continue
            now_price = site.price_before(item)
            if now_price == Decimal(item.new_value):
                self._skip(run_id, row, "skipped", "ALREADY_APPLIED", target_id, user_id, before=now_price)
                continue
            if now_price != Decimal(item.old_value):
                self._skip(run_id, row, "stale", "ROLLBACK_CONFLICT" if plan["kind"] == "revert" else "STALE_SITE", target_id, user_id, before=now_price)
                continue
            errors = 0 if self._write(site, run_id, row, item, target_id, user_id) else errors + 1
            if errors >= MAX_ERRORS_IN_A_ROW:
                raise Stop("TOO_MANY_ERRORS")

    def _skip(self, run_id, row, state, code, target_id, user_id, detail="", before: Decimal | None = None) -> None:
        self.store.settle(run_id, row, state, code, target_id=target_id, event="CHECK", response={"detail": detail} if detail else None,
                          before=None if before is None else _price(row["evidence"]["base"], before), user_id=user_id)

    def _write(self, site: SterbrustBitrix, run_id: int, row: dict, item: t.PlanItem, target_id: int, user_id: int | None) -> bool:
        """One price change.  True: verified.  False: the site refused and still has the old price.  Everything else stops the run."""
        base = item.evidence["base"]
        before = _price(base, Decimal(item.old_value))
        request = {"method": UPDATE_METHOD, "id": base["id"], "price": item.new_value, "currency": "RUB"}
        if not self.store.begin_write(run_id, row, request=request, before=before, user_id=user_id):
            self._skip(run_id, row, "skipped", "TARGET_BUSY", target_id, user_id)
            return True
        for attempt in range(1, len(LIMIT_PAUSES) + 2):
            result = site.apply([item])[0]
            kind = result.response["kind"]
            actual, known = self._read_back(site, item, wait_for_new=kind in ("ok", "unknown"))
            log = {"request": request, "response": result.response, "before": before, "attempt": attempt, "user_id": user_id,
                   "after": _price(base, actual) if actual is not None else None}
            if known and actual == Decimal(item.new_value):
                self.store.settle(run_id, row, "applied", "APPLIED_VERIFIED", target_id=target_id, published=item.new_value, verified=True, **log)
                self._check_side_effects(site, run_id, row, item, user_id)
                if kind == "auth":
                    raise Stop("AUTH_ERROR")
                return True
            if known and actual == Decimal(item.old_value) and kind in ("rejected", "auth", "limit"):
                if kind == "limit" and attempt <= len(LIMIT_PAUSES):
                    with self.store.tx() as q:
                        self.store.log(q, run_id, row["id"], "RETRY", "RATE_LIMIT", **log)
                    self.sleep(LIMIT_PAUSES[attempt - 1])
                    self._still_open(run_id, row, log, target_id)
                    continue
                self.store.settle(run_id, row, "failed", "REST_ERROR", target_id=target_id, **log)
                if kind != "rejected":
                    raise Stop({"auth": "AUTH_ERROR", "limit": "RATE_LIMIT"}[kind])
                return False
            self.store.settle(run_id, row, "uncertain", "UNCERTAIN", target_id=target_id, **log)
            raise Stop("UNCERTAIN")
        raise AssertionError("unreachable")

    def _still_open(self, run_id: int, row: dict, log: dict, target_id: int) -> None:
        """A long pause is a chance to press «Стоп»: ask the gates again before the repeated request."""
        with self.store.cursor() as q:
            plan, target, rule, _ = self._state(q, row["plan_id"])
            code = "INTERRUPTED" if self.stopping() else self.gate(plan, target, rule, [row], q)
        if code:
            self.store.settle(run_id, row, "failed", "REST_ERROR", target_id=target_id, **log)
            raise Stop(code)

    def _read_back(self, site: SterbrustBitrix, item: t.PlanItem, *, wait_for_new: bool) -> tuple[Decimal | None, bool]:
        """``(price now, known)``.  After an accepted or lost request the old price is asked again before it is believed."""
        actual, known = None, False
        for pause in READBACK_PAUSES:
            if pause:
                self.sleep(pause)
            try:
                result = site.verify([item])[0]
            except SiteReadError:
                known = False
                continue
            actual, known = result.actual, result.actual is not None
            if result.ok or (known and not (wait_for_new and actual == Decimal(item.old_value))):
                break
        return actual, known

    def _check_side_effects(self, site: SterbrustBitrix, run_id: int, row: dict, item: t.PlanItem, user_id: int | None) -> None:
        try:
            old, new = site.side_effects(item)
        except SiteReadError:
            raise Stop("SITE_UNAVAILABLE") from None
        if old or new:
            with self.store.tx() as q:
                self.store.log(q, run_id, row["id"], "ALERT", "SIDE_EFFECT", before={"rows": [list(map(str, r)) for r in old]},
                               after={"rows": [list(map(str, r)) for r in new]}, user_id=user_id)
            raise Stop("SIDE_EFFECT")

    # ---- what is left after a crash, and the operator's «Сверить»
    def settle_by_reading(self, run_id: int, row: dict, site: SterbrustBitrix | None, target_id: int, user_id: int | None = None) -> str:
        """Name the outcome of a write in doubt by reading the site.  Never writes to the site."""
        item = plan_item(row)
        actual = None
        if site is not None:
            try:
                actual = site.verify([item])[0].actual
            except SiteReadError:
                pass
        state, code = {None: ("uncertain", "UNCERTAIN"), Decimal(item.new_value): ("applied", "APPLIED_VERIFIED"),
                       Decimal(item.old_value): ("failed", "NOT_APPLIED")}.get(actual, ("stale", "STALE_SITE"))
        self.store.settle(run_id, row, state, code, target_id=target_id, event="RECONCILE", verified=state == "applied", user_id=user_id,
                          published=item.new_value if state == "applied" else None, after=None if actual is None else _price(item.evidence["base"], actual))
        return code

    def _settle_open(self, site, plan, target_id: int, run_id: int, states=("applying",), user_id: int | None = None) -> dict:
        result: dict[str, int] = {}
        for row in self.store._all("SELECT * FROM publisher.plan_items WHERE plan_id = %s AND apply_state = ANY(%s) ORDER BY id", (plan["id"], list(states))):
            code = self.settle_by_reading(run_id, row, site, target_id, user_id)
            result[code] = result.get(code, 0) + 1
        return result

    def _reading_site(self, target) -> SterbrustBitrix | None:
        """The site for reading only: a check needs no write secret."""
        try:
            reader, _ = self.site_factory({**target, "read_only": True})
            base = reader.base_type()
        except (SecretError, SiteReadError):
            return None
        return SterbrustBitrix(reader, None, base.id) if base.id is not None else None

    def reconcile(self, run_id: int, user_id: int | None, *, crashed: bool = False) -> dict | None:
        """None: another process is writing right now, ask later."""
        with self.writer_lock() as free:
            if not free:
                return None
            run = self.store._one("SELECT * FROM publisher.apply_runs WHERE id = %s", (run_id,))
            with self.store.cursor() as q:
                plan, target, _, _ = self._state(q, run["plan_id"])
            found = self._settle_open(self._reading_site(target), plan, target["id"], run_id, ("applying", "uncertain"), user_id)
            return {"run_id": run_id, "found": found, **self.store.finish_run(run_id, plan["id"], "INTERRUPTED" if crashed else run["stop_code"])}


def daily_applied(q, permission_id: int, now: datetime) -> int:
    """Writes under one standing permission since Moscow midnight."""
    midnight = datetime.combine(moscow_today(now), datetime.min.time()).isoformat()
    q.execute("""SELECT count(DISTINCT i.id) AS n FROM publisher.plan_items i JOIN publisher.apply_log l ON l.item_id = i.id
                 WHERE i.standing_rule_id = %s AND l.event = 'INTENT' AND l.at >= %s::timestamp AT TIME ZONE 'Europe/Moscow'""", (permission_id, midnight))
    return q.fetchone()["n"]


def _price(base: Mapping[str, Any], price: Decimal) -> dict:
    return {"id": base["id"], "group": base["group"], "price": price_text(price), "currency": "RUB"}

