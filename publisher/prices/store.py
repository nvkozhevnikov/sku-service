"""Database side of the price stage.

``PanelStore`` is what the panel may do: rules, approvals, the work queue, reports.  ``WorkerStore`` is what the worker
process does under its own role: plans, runs, the append-only journal.  Neither holds a webhook.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..domain import types as t
from ..domain.rules import value_hash
from ..domain.thresholds import DEFAULT
from . import codes
from .builder import BuiltPlan, item_key
from .model import FINAL_PRICE_TYPES, REGIONAL_GROUPS, REST_MODES, SCOPE_RE, RuleSettings, fingerprint, rule_from_row

TARGET = "sterbrust_bitrix"
RUNNING_LEASE = timedelta(minutes=10)
WORKER_SILENT = timedelta(minutes=2)


class PriceStageError(ValueError):
    """A refusal with a text for the operator."""


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


RULE_SQL = """
SELECT r.*, ch.writer_mode, ch.price_type AS channel_price_type, ch.vat_included AS channel_vat_included, ch.id AS channel_id,
       u.display_name AS owner_name
FROM publisher.price_rules r LEFT JOIN suppliers s ON r.scope = 'supplier:' || s.code
LEFT JOIN supply_channels.supplier_channels ch ON ch.supplier_id = s.id LEFT JOIN {users} u ON u.id = r.owner_by
WHERE r.target_id = %s"""


class BaseStore:
    users = "app_users"

    def __init__(self, config, *, connection_factory: Callable | None = None):
        self.config, self.connection_factory = config, connection_factory

    def _connect(self):
        import psycopg
        from universal_supplier.partner_pilot import connect_postgres
        return (self.connection_factory or connect_postgres)(self.config, autocommit=True, row_factory=psycopg.rows.dict_row)

    @contextmanager
    def tx(self):
        with self._connect() as c, c.transaction(), c.cursor() as q:
            yield q

    @contextmanager
    def cursor(self):
        with self._connect() as c, c.cursor() as q:
            yield q

    def _all(self, sql: str, params: Any = ()) -> list[dict]:
        with self.cursor() as q:
            q.execute(sql, params)
            return list(q.fetchall())

    def _one(self, sql: str, params: Any = ()) -> dict | None:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ---- shared reads
    def target(self, q=None) -> dict:
        sql = "SELECT * FROM publisher.targets WHERE code = %s"
        if q is not None:
            q.execute(sql, (TARGET,))
            return q.fetchone()
        return self._one(sql, (TARGET,))

    def rule_rows(self, q, target_id: int) -> list[dict]:
        q.execute(RULE_SQL.replace("{users}", self.users) + " AND r.scope ~ '^(supplier|prices):' ORDER BY r.scope", (target_id,))
        return list(q.fetchall())

    def rules(self, q, target_id: int) -> dict[str, RuleSettings]:
        return {row["scope"]: rule_from_row(row) for row in self.rule_rows(q, target_id)}


def canary_done(q, rule_id: int) -> bool:
    """A first manual run of this rule wrote something and every written item was verified."""
    q.execute("""SELECT 1 FROM publisher.apply_runs r JOIN publisher.plans p ON p.id = r.plan_id
                 WHERE p.price_rule_id = %s AND p.kind = 'price_stock' AND r.status = 'succeeded' AND r.items_applied > 0 LIMIT 1""", (rule_id,))
    return q.fetchone() is not None


def rollback_done(q, rule_id: int) -> bool:
    q.execute("""SELECT 1 FROM publisher.apply_runs r JOIN publisher.plans p ON p.id = r.plan_id
                 WHERE p.price_rule_id = %s AND p.kind = 'revert' AND r.status = 'succeeded' AND r.items_applied > 0 LIMIT 1""", (rule_id,))
    return q.fetchone() is not None


def standing_rule(q, rule_id: int, version: int | None = None, now: datetime | None = None) -> dict | None:
    """The live permission for automatic writes of one price rule, or None."""
    q.execute("""SELECT * FROM publisher.standing_rules WHERE field_kind = 'price' AND enabled AND expires_at > coalesce(%s, now())
                 AND condition->>'price_rule_id' = %s::text ORDER BY id DESC LIMIT 1""", (now, rule_id))
    row = q.fetchone()
    return row if row and (version is None or row["condition"].get("rule_version") == version) else None


def finish_open_items(q, plan_id: int, code: str) -> None:
    q.execute("UPDATE publisher.plan_items SET apply_state = 'skipped', result_code = %s WHERE plan_id = %s AND apply_state = 'pending'", (code, plan_id))


def approve_in_tx(q, plan: Mapping[str, Any], rule: RuleSettings, item_ids: Sequence[int], *, user_id: int | None, standing_id: int | None,
                  now: datetime) -> int:
    """Mark the chosen items, close the plan and queue the only run it will ever have.  Returns the job id."""
    q.execute("UPDATE publisher.plan_items SET decision = 'approved', standing_rule_id = %s WHERE plan_id = %s AND id = ANY(%s) AND apply_state = 'pending'",
              (standing_id, plan["id"], list(item_ids)))
    if q.rowcount != len(set(item_ids)):
        raise PriceStageError("Состав выбранных пунктов не совпал с планом: обновите страницу")
    q.execute("UPDATE publisher.plan_items SET apply_state = 'skipped', result_code = 'NOT_SELECTED' WHERE plan_id = %s AND decision = 'pending'", (plan["id"],))
    if user_id is not None:
        q.execute("INSERT INTO publisher.plan_decisions (plan_id, filter, decision, user_id, at) VALUES (%s, %s, 'approve', %s, %s)",
                  (plan["id"], dumps({"items": len(item_ids), "content_sha256": plan["content_sha256"]}), user_id, now))
    q.execute("UPDATE publisher.plans SET status = 'approved', updated_at = %s WHERE id = %s", (now, plan["id"]))
    q.execute("INSERT INTO publisher.price_jobs (kind, price_rule_id, plan_id, requested_by) VALUES ('apply', %s, %s, %s) RETURNING id",
              (rule.id, plan["id"], user_id))
    return q.fetchone()["id"]


# ------------------------------------------------------------------ panel

RULE_FIELDS = ("title", "mode", "price_type", "source_price_type", "source_vat_included", "markup", "dealer_markup", "vat_rate", "rounding",
               "min_change_pct", "max_fx_age_days", "allow_fx", "allow_partial", "freshness_hours", "review_change_pct", "max_changed_share",
               "max_rows_drop_share", "max_items_per_run", "plan_ttl_minutes", "schedule_kind", "schedule_time", "regional_groups",
               "create_first_price")
ROW_FILTERS = {"bucket": "r.bucket = %({p})s", "code": "r.code = %({p})s", "brand": "r.brand = %({p})s", "kind": "r.target_kind = %({p})s",
               "result": "i.result_code = %({p})s", "match": "r.match_status = %({p})s"}


class PanelStore(BaseStore):
    def __init__(self, *args, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), **kwargs):
        super().__init__(*args, **kwargs)
        self.now = now

    def _audit(self, q, user_id: int, action: str, entity: str, entity_id: Any, before: Any, after: Any) -> None:
        q.execute("INSERT INTO audit_events (user_id, action, entity_type, entity_id, before_state, after_state) VALUES (%s, %s, %s, %s, %s, %s)",
                  (user_id, action, entity, str(entity_id), None if before is None else dumps(before), None if after is None else dumps(after)))

    # ---- overview
    def overview(self) -> dict:
        with self.cursor() as q:
            target = self.target(q)
            rules = []
            for row in self.rule_rows(q, target["id"]):
                rule = rule_from_row(row)
                q.execute("SELECT id, status, summary, created_at FROM publisher.plans WHERE price_rule_id = %s AND kind = 'price_stock' ORDER BY id DESC LIMIT 1", (rule.id,))
                plan = q.fetchone()
                q.execute("""SELECT r.id, r.plan_id, r.status, r.items_applied, r.items_total, r.finished_at, r.stop_code FROM publisher.apply_runs r
                             JOIN publisher.plans p ON p.id = r.plan_id WHERE p.price_rule_id = %s ORDER BY r.id DESC LIMIT 1""", (rule.id,))
                run = q.fetchone()
                q.execute("SELECT id, status FROM publisher.price_jobs WHERE price_rule_id = %s AND kind = 'build_plan' AND status IN ('queued', 'running')", (rule.id,))
                rules.append({"rule": rule, "row": row, "plan": plan, "run": run, "busy": q.fetchone(), "auto": standing_rule(q, rule.id, rule.version, self.now()),
                              "pilot": canary_done(q, rule.id), "rollback": rollback_done(q, rule.id)})
            q.execute("SELECT supplier_order FROM publisher.source_priority WHERE target_id = %s AND field_kind = 'price' AND scope = 'all'", (target["id"],))
            order = q.fetchone()
            return {"target": target, "rules": rules, "connection": self.connection(q), "worker": self.worker(q), "priority": order["supplier_order"] if order else []}

    def connection(self, q) -> dict | None:
        q.execute("SELECT id, status, requested_at, finished_at, result, error_code FROM publisher.price_jobs WHERE kind = 'check_connection' ORDER BY id DESC LIMIT 1")
        last = q.fetchone()
        q.execute("""SELECT finished_at FROM publisher.price_jobs WHERE kind = 'check_connection' AND status = 'succeeded'
                     AND (result->>'ok')::boolean ORDER BY id DESC LIMIT 1""")
        good = q.fetchone()
        return None if last is None else {**last, "last_ok_at": good["finished_at"] if good else None}

    def worker(self, q) -> dict:
        q.execute("SELECT last_tick_at, info FROM publisher.worker_state WHERE component = 'price-worker'")
        row = q.fetchone()
        return {"alive": bool(row) and self.now() - row["last_tick_at"] < WORKER_SILENT, "at": row["last_tick_at"] if row else None,
                "info": row["info"] if row else {}}

    def scopes_without_rule(self) -> list[dict]:
        return self._all("""SELECT 'supplier:' || s.code AS scope, s.name AS title FROM suppliers s
                            WHERE NOT EXISTS (SELECT 1 FROM publisher.price_rules r WHERE r.scope = 'supplier:' || s.code)
                            UNION ALL SELECT 'prices:' || p.code, 'Прайс ' || p.code FROM price_profiles p
                            WHERE NOT EXISTS (SELECT 1 FROM publisher.price_rules r WHERE r.scope = 'prices:' || p.code) ORDER BY 1""")

    def rule(self, rule_id: int) -> dict | None:
        with self.cursor() as q:
            row = self._rule_row(q, rule_id)
            if row is None:
                return None
            rule = rule_from_row(row)
            q.execute("""SELECT p.id, p.kind, p.status, p.source, p.summary, p.created_at, r.id AS run_id, r.status AS run_status, r.items_applied, r.items_total,
                                r.stop_code FROM publisher.plans p LEFT JOIN publisher.apply_runs r ON r.plan_id = p.id
                         WHERE p.price_rule_id = %s ORDER BY p.id DESC LIMIT 50""", (rule_id,))
            return {"row": row, "rule": rule, "plans": list(q.fetchall()), "auto": standing_rule(q, rule.id, rule.version, self.now()),
                    "pilot": canary_done(q, rule.id), "rollback": rollback_done(q, rule.id)}

    def _rule_row(self, q, rule_id: int, lock: bool = False) -> dict | None:
        q.execute(RULE_SQL.replace("{users}", self.users) + " AND r.id = %s" + (" FOR UPDATE OF r" if lock else ""), (self.target(q)["id"], rule_id))
        return q.fetchone()

    # ---- rules
    def create_rule(self, scope: str, user_id: int) -> int:
        if not SCOPE_RE.match(scope or ""):
            raise PriceStageError("Источник: supplier:<код> или prices:<код профиля>")
        kind, _, code = scope.partition(":")
        with self.tx() as q:
            q.execute("SELECT name AS title FROM suppliers WHERE code = %s" if kind == "supplier" else "SELECT 'Прайс ' || code AS title FROM price_profiles WHERE code = %s", (code,))
            found = q.fetchone()
            if found is None:
                raise PriceStageError("Такого источника в SKU нет")
            q.execute("""INSERT INTO publisher.price_rules (target_id, scope, title, price_type, rounding, min_change_pct) VALUES (%s, %s, %s, 'RRP', 0.01, 0)
                         ON CONFLICT (target_id, scope) DO NOTHING RETURNING id""", (self.target(q)["id"], scope, found["title"]))
            row = q.fetchone()
            if row is None:
                raise PriceStageError("Профиль для этого источника уже есть")
            self._audit(q, user_id, "PRICE_RULE_CREATED", "price_rule", row["id"], None, {"scope": scope})
            return row["id"]

    def update_rule(self, rule_id: int, values: Mapping[str, Any], user_id: int) -> int:
        """Save and approve the settings as a new version.  Any automatic permission of the old version stops working."""
        unknown = set(values) - set(RULE_FIELDS)
        if unknown:
            raise PriceStageError(f"Неизвестные поля: {', '.join(sorted(unknown))}")
        if set(values.get("regional_groups", ())) - set(REGIONAL_GROUPS):
            raise PriceStageError("Вместе с BASE можно менять только MSK и SPB")
        with self.tx() as q:
            before = self._rule_row(q, rule_id, lock=True)
            if before is None:
                raise PriceStageError("Профиль не найден")
            merged = rule_from_row({**before, **values, "approved_at": self.now()})
            if merged.mode in REST_MODES:
                if merged.effective_owner != "sku_rest":
                    raise PriceStageError("Режим REST доступен после передачи владения ценами SKU")
                if merged.missing:
                    raise PriceStageError("Заполните: " + ", ".join(merged.missing))
                final = merged.price.price_type in FINAL_PRICE_TYPES and (merged.is_supplier or (
                    merged.source_price_type in FINAL_PRICE_TYPES and merged.source_vat_included is True))
                if not final:
                    raise PriceStageError("В BASE пишется только розничная цена с НДС: проверьте тип цены и НДС")
            if merged.mode == "rest_auto" and not (canary_done(q, rule_id) and rollback_done(q, rule_id)):
                raise PriceStageError("Автозапись доступна после успешного ручного пилота и проверенного отката")
            columns = ", ".join(f"{name} = %({name})s" for name in values)
            q.execute(f"""UPDATE publisher.price_rules SET {columns}{',' if columns else ''} version = version + 1, approved_by = %(user)s, approved_at = %(now)s, updated_at = %(now)s
                          WHERE id = %(id)s RETURNING version""", {**values, "user": user_id, "now": self.now(), "id": rule_id})
            version = q.fetchone()["version"]
            self._revoke_auto(q, rule_id)
            self._audit(q, user_id, "PRICE_RULE_SAVED", "price_rule", rule_id, {k: before[k] for k in values}, {**values, "version": version})
            return version

    def set_owner(self, rule_id: int, owner: str, note: str, confirmed: bool, user_id: int) -> None:
        """Hand the prices of a source over to SKU, or give them back.  Nothing on the site or in KDA is switched here."""
        note = note.strip()[:1000]
        if owner not in ("external", "sku_rest", "hold"):
            raise PriceStageError("Владелец: external, sku_rest или hold")
        if owner == "sku_rest" and (not confirmed or len(note) < 10):
            raise PriceStageError("Для передачи владения отметьте подтверждение и напишите, кто и как проверил, что прежний импорт не пишет BASE")
        with self.tx() as q:
            row = self._rule_row(q, rule_id, lock=True)
            if row is None:
                raise PriceStageError("Профиль не найден")
            if row["scope"].startswith("supplier:"):
                if owner == "sku_rest" and row["channel_id"] is None:
                    raise PriceStageError("Сначала создайте паспорт канала поставщика: в нём тип цены, валюта и НДС")
                if row["channel_id"] is not None and owner != "hold":
                    mode = "publisher" if owner == "sku_rest" else "external"
                    q.execute("UPDATE supply_channels.supplier_channels SET writer_mode = %s, updated_at = now() WHERE id = %s", (mode, row["channel_id"]))
            mode = row["mode"] if owner == "sku_rest" else ("external" if owner == "external" else "stopped")
            q.execute("""UPDATE publisher.price_rules SET owner = %s, owner_note = %s, owner_by = %s, owner_at = %s, mode = %s, version = version + 1, updated_at = %s
                         WHERE id = %s""", (owner, note, user_id, self.now(), mode, self.now(), rule_id))
            self._revoke_auto(q, rule_id)
            self._audit(q, user_id, "PRICE_OWNER_CHANGED", "price_rule", rule_id, {"owner": row["owner"], "writer_mode": row["writer_mode"]}, {"owner": owner, "note": note})

    def stop_rule(self, rule_id: int, user_id: int) -> None:
        with self.tx() as q:
            row = self._rule_row(q, rule_id, lock=True)
            if row is None:
                raise PriceStageError("Профиль не найден")
            q.execute("UPDATE publisher.price_rules SET mode = 'stopped', version = version + 1, updated_at = %s WHERE id = %s", (self.now(), rule_id))
            self._revoke_auto(q, rule_id)
            self._audit(q, user_id, "PRICE_RULE_STOPPED", "price_rule", rule_id, {"mode": row["mode"]}, {"mode": "stopped"})

    def _revoke_auto(self, q, rule_id: int) -> None:
        q.execute("UPDATE publisher.standing_rules SET enabled = false WHERE enabled AND field_kind = 'price' AND condition->>'price_rule_id' = %s::text", (rule_id,))

    def allow_auto(self, rule_id: int, max_per_day: int, days: int, user_id: int) -> int:
        """The permanent permission of ТЗ E2.1 §7.8: green items of one approved rule version, with a daily limit and an end date."""
        with self.tx() as q:
            row = self._rule_row(q, rule_id, lock=True)
            rule = rule_from_row(row) if row else None
            if rule is None or rule.mode != "rest_auto":
                raise PriceStageError("Сначала сохраните режим «REST авто»")
            if rule.schedule_kind == "off":
                raise PriceStageError("Сначала задайте расписание")
            if not (canary_done(q, rule_id) and rollback_done(q, rule_id)):
                raise PriceStageError("Автозапись доступна после успешного ручного пилота и проверенного отката")
            if not 1 <= max_per_day <= DEFAULT.standing_rule_items_per_day or not 1 <= days <= 90:
                raise PriceStageError(f"Лимит в сутки: 1–{DEFAULT.standing_rule_items_per_day}; срок: 1–90 дней")
            self._revoke_auto(q, rule_id)
            condition = {"price_rule_id": str(rule_id), "rule_version": rule.version, "max_change_pct": str(rule.review_change_pct), "matched": True}
            q.execute("""INSERT INTO publisher.standing_rules (target_id, field_kind, condition, max_items_per_day, approved_by, approved_at, expires_at, enabled)
                         VALUES (%s, 'price', %s, %s, %s, %s, %s, true) RETURNING id""",
                      (row["target_id"], dumps(condition), max_per_day, user_id, self.now(), self.now() + timedelta(days=days)))
            permission = q.fetchone()["id"]
            self._audit(q, user_id, "PRICE_AUTO_ALLOWED", "price_rule", rule_id, None, {**condition, "max_per_day": max_per_day, "days": days})
            return permission

    def revoke_auto(self, rule_id: int, user_id: int) -> None:
        with self.tx() as q:
            self._revoke_auto(q, rule_id)
            self._audit(q, user_id, "PRICE_AUTO_REVOKED", "price_rule", rule_id, None, None)

    def set_priority(self, scopes: Sequence[str], user_id: int) -> None:
        cleaned = list(dict.fromkeys(s.strip() for s in scopes if s.strip()))
        if any(not SCOPE_RE.match(s) for s in cleaned):
            raise PriceStageError("Приоритет: по одному источнику в строке, supplier:<код> или prices:<код>")
        with self.tx() as q:
            target = self.target(q)["id"]
            if cleaned:
                q.execute("""INSERT INTO publisher.source_priority (target_id, field_kind, scope, supplier_order) VALUES (%s, 'price', 'all', %s)
                             ON CONFLICT (target_id, field_kind, scope) DO UPDATE SET supplier_order = EXCLUDED.supplier_order, updated_at = now()""", (target, cleaned))
            else:
                raise PriceStageError("Список приоритета пуст")
            self._audit(q, user_id, "PRICE_PRIORITY_SAVED", "publisher_target", target, None, {"order": cleaned})

    def set_target_enabled(self, enabled: bool, user_id: int) -> None:
        with self.tx() as q:
            target = self.target(q)
            if enabled:
                last = self.connection(q)
                if not last or last["status"] != "succeeded" or not last["result"].get("ok") or not last["result"].get("write_ready"):
                    raise PriceStageError("Сначала нужна успешная проверка подключения")
            q.execute("UPDATE publisher.targets SET enabled = %s, updated_at = now() WHERE id = %s", (enabled, target["id"]))
            self._audit(q, user_id, "PUBLISHER_TARGET_ENABLED" if enabled else "PUBLISHER_TARGET_DISABLED", "publisher_target", target["id"],
                        {"enabled": target["enabled"]}, {"enabled": enabled})

    def set_rate(self, rps: Decimal, user_id: int) -> None:
        if not Decimal("0.1") <= rps <= 2:
            raise PriceStageError("Частота запросов: от 0,1 до 2 в секунду")
        with self.tx() as q:
            target = self.target(q)
            q.execute("UPDATE publisher.targets SET rate_limit_rps = %s, updated_at = now() WHERE id = %s", (rps, target["id"]))
            self._audit(q, user_id, "PUBLISHER_TARGET_RATE", "publisher_target", target["id"], {"rps": target["rate_limit_rps"]}, {"rps": rps})

    # ---- manual locks
    def locks(self) -> list[dict]:
        return self._all("""SELECT l.*, u.display_name AS author FROM publisher.product_locks l LEFT JOIN app_users u ON u.id = l.user_id
                            WHERE l.target_id = (SELECT id FROM publisher.targets WHERE code = %s) ORDER BY l.id DESC LIMIT 500""", (TARGET,))

    def lock(self, kind: str, ref_id: str, reason: str, user_id: int) -> None:
        if kind not in (t.KIND_PRODUCT, t.KIND_OFFER) or not ref_id.isdigit() or not reason.strip():
            raise PriceStageError("Запрет: вид (товар или ТП), числовой ID на сайте и причина")
        with self.tx() as q:
            q.execute("""INSERT INTO publisher.product_locks (target_id, target_ref_kind, target_ref_id, fields, reason, user_id) VALUES (%s, %s, %s, '{price}', %s, %s)
                         ON CONFLICT (target_id, target_ref_kind, target_ref_id) DO UPDATE SET reason = EXCLUDED.reason, user_id = EXCLUDED.user_id,
                           fields = CASE WHEN cardinality(product_locks.fields) = 0 OR 'price' = ANY(product_locks.fields) THEN product_locks.fields
                                         ELSE array_append(product_locks.fields, 'price') END""",
                      (self.target(q)["id"], kind, ref_id, reason.strip()[:500], user_id))
            self._audit(q, user_id, "PRICE_LOCKED", "site_price", f"{kind}:{ref_id}", None, {"reason": reason.strip()[:500]})

    def unlock(self, lock_id: int, user_id: int) -> None:
        """Lift the price lock.  A lock on the whole card or on other fields is not touched here."""
        with self.tx() as q:
            q.execute("SELECT * FROM publisher.product_locks WHERE id = %s FOR UPDATE", (lock_id,))
            row = q.fetchone()
            if row is None or "price" not in row["fields"]:
                raise PriceStageError("Здесь снимается только запрет на цену")
            if row["fields"] == ["price"]:
                q.execute("DELETE FROM publisher.product_locks WHERE id = %s", (lock_id,))
            else:
                q.execute("UPDATE publisher.product_locks SET fields = array_remove(fields, 'price') WHERE id = %s", (lock_id,))
            self._audit(q, user_id, "PRICE_UNLOCKED", "site_price", f"{row['target_ref_kind']}:{row['target_ref_id']}", {"reason": row["reason"]}, None)

    # ---- queue
    def _queue(self, q, kind: str, user_id: int | None, *, rule_id=None, plan_id=None, run_id=None, args=None) -> int:
        q.execute("""INSERT INTO publisher.price_jobs (kind, price_rule_id, plan_id, run_id, args, requested_by) VALUES (%s, %s, %s, %s, %s, %s)
                     ON CONFLICT DO NOTHING RETURNING id""", (kind, rule_id, plan_id, run_id, dumps(args or {}), user_id))
        row = q.fetchone()
        if row is None:
            raise PriceStageError("Такая задача уже стоит в очереди или выполняется")
        return row["id"]

    def request_check(self, user_id: int) -> int:
        with self.tx() as q:
            return self._queue(q, "check_connection", user_id)

    def request_plan(self, rule_id: int, user_id: int) -> int:
        with self.tx() as q:
            if self._rule_row(q, rule_id) is None:
                raise PriceStageError("Профиль не найден")
            return self._queue(q, "build_plan", user_id, rule_id=rule_id)

    def request_reconcile(self, run_id: int, user_id: int) -> int:
        with self.tx() as q:
            q.execute("""SELECT p.price_rule_id FROM publisher.apply_runs r JOIN publisher.plans p ON p.id = r.plan_id WHERE r.id = %s
                         AND EXISTS (SELECT 1 FROM publisher.plan_items i WHERE i.plan_id = p.id AND i.apply_state IN ('uncertain', 'applying'))""", (run_id,))
            row = q.fetchone()
            if row is None:
                raise PriceStageError("В этом запуске нет пунктов для сверки")
            return self._queue(q, "reconcile", user_id, rule_id=row["price_rule_id"], run_id=run_id)

    def request_accept_site_price(self, row_id: int, user_id: int) -> int:
        """The operator agrees that a price somebody else set is the new starting point."""
        with self.tx() as q:
            q.execute("""SELECT r.target_kind, r.target_id, r.old_price, r.code, p.price_rule_id FROM publisher.price_plan_rows r JOIN publisher.plans p ON p.id = r.plan_id
                         WHERE r.id = %s""", (row_id,))
            row = q.fetchone()
            if row is None or row["code"] != "SITE_DRIFT":
                raise PriceStageError("Принять цену сайта можно только для строки с дрейфом")
            if row["old_price"] is None:
                raise PriceStageError("Цены на сайте сейчас нет: принимать нечего. Введите цену в Битриксе и проверьте цены заново")
            job = self._queue(q, "accept_site_price", user_id, rule_id=row["price_rule_id"],
                              args={"kind": row["target_kind"], "id": row["target_id"], "price": format(row["old_price"].quantize(Decimal("0.01")), "f")})
            self._audit(q, user_id, "PRICE_SITE_VALUE_ACCEPTED", "site_price", f"{row['target_kind']}:{row['target_id']}", None, {"price": row["old_price"]})
            return job

    # ---- plan
    def plan(self, plan_id: int) -> dict | None:
        with self.cursor() as q:
            q.execute("""SELECT p.*, u.display_name AS author FROM publisher.plans p LEFT JOIN app_users u ON u.id = p.created_by
                         WHERE p.id = %s AND p.price_rule_id IS NOT NULL""", (plan_id,))
            plan = q.fetchone()
            if plan is None:
                return None
            row = self._rule_row(q, plan["price_rule_id"])
            plan["rule"] = rule_from_row(row)
            q.execute("SELECT * FROM publisher.apply_runs WHERE plan_id = %s ORDER BY id DESC LIMIT 1", (plan_id,))
            plan["run"] = q.fetchone()
            q.execute("SELECT id, status, error_code FROM publisher.price_jobs WHERE plan_id = %s AND kind = 'apply'", (plan_id,))
            plan["job"] = q.fetchone()
            q.execute("SELECT apply_state, result_code, count(*) AS n FROM publisher.plan_items WHERE plan_id = %s GROUP BY 1, 2 ORDER BY 1, 2", (plan_id,))
            plan["results"] = list(q.fetchall())
            plan["expired"] = plan["valid_until"] is not None and plan["valid_until"] <= self.now()
            plan["pilot_done"] = canary_done(q, plan["price_rule_id"])
            plan["limit"] = plan["rule"].max_items_per_run if plan["pilot_done"] else DEFAULT.first_run_items
            q.execute("SELECT DISTINCT brand FROM publisher.price_plan_rows WHERE plan_id = %s AND brand <> '' ORDER BY 1 LIMIT 500", (plan_id,))
            plan["brands"] = [r["brand"] for r in q.fetchall()]
            return plan

    @staticmethod
    def _where(plan_id: int, filters: Mapping[str, str]) -> tuple[str, dict]:
        where, params = ["r.plan_id = %(plan)s"], {"plan": plan_id}
        for name, sql in ROW_FILTERS.items():
            if filters.get(name):
                where.append(sql.replace("{p}", name))
                params[name] = filters[name]
        if (text := (filters.get("q") or "").strip()):
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(r.article ILIKE %(q)s OR r.name ILIKE %(q)s OR r.model ILIKE %(q)s OR r.target_id = %(exact)s OR r.source_product_id::text = %(exact)s)")
            params.update(q=f"%{escaped}%", exact=text)
        return " AND ".join(where), params

    ROW_SQL = """SELECT r.*, i.readiness, i.flags, i.decision, i.apply_state, i.result_code, i.reverts_item_id, i.evidence->'parent' AS parent,
                   (SELECT l.after->>'price' FROM publisher.apply_log_v l WHERE l.item_id = i.id AND l.verified ORDER BY l.id DESC LIMIT 1) AS confirmed_price
                 FROM publisher.price_plan_rows r LEFT JOIN publisher.plan_items i ON i.id = r.item_id WHERE {where} ORDER BY r.row_no"""

    def plan_rows(self, plan_id: int, filters: Mapping[str, str], *, limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
        where, params = self._where(plan_id, filters)
        with self.cursor() as q:
            q.execute(f"SELECT count(*) AS n FROM publisher.price_plan_rows r LEFT JOIN publisher.plan_items i ON i.id = r.item_id WHERE {where}", params)
            total = q.fetchone()["n"]
            q.execute(self.ROW_SQL.replace("{where}", where) + " LIMIT %(limit)s OFFSET %(offset)s", {**params, "limit": limit, "offset": offset})
            return list(q.fetchall()), total

    def all_rows(self, plan_id: int, filters: Mapping[str, str]) -> Iterable[dict]:
        """The whole filtered set for an export, never one page."""
        where, params = self._where(plan_id, filters)
        with self._connect() as c, c.transaction(), c.cursor(name="price_rows") as q:
            q.itersize = 1000
            q.execute(self.ROW_SQL.replace("{where}", where), params)
            yield from q

    def items(self, plan_id: int) -> list[dict]:
        return self._all("""SELECT i.*, (SELECT l.after->>'price' FROM publisher.apply_log_v l WHERE l.item_id = i.id AND l.verified ORDER BY l.id DESC LIMIT 1) AS confirmed_price,
                              EXISTS (SELECT 1 FROM publisher.plan_items x WHERE x.reverts_item_id = i.id AND x.apply_state = 'applied') AS reverted
                            FROM publisher.plan_items i WHERE i.plan_id = %s ORDER BY i.id""", (plan_id,))

    def journal(self, run_id: int) -> list[dict]:
        return self._all("""SELECT l.*, i.target_ref_kind, i.target_ref_id FROM publisher.apply_log_v l JOIN publisher.plan_items i ON i.id = l.item_id
                            WHERE l.run_id = %s ORDER BY l.id""", (run_id,))

    def approve(self, plan_id: int, item_ids: Sequence[int] | None, content_sha256: str, user_id: int) -> int:
        """``item_ids`` None: every green item.  A yellow item is approved only by its own number."""
        with self.tx() as q:
            q.execute("SELECT * FROM publisher.plans WHERE id = %s AND kind = 'price_stock' AND price_rule_id IS NOT NULL FOR UPDATE", (plan_id,))
            plan = q.fetchone()
            if plan is None or plan["status"] != "in_review":
                raise PriceStageError("План уже использован, отменён или ещё строится")
            if plan["content_sha256"] != content_sha256:
                raise PriceStageError("План на экране не совпадает с сохранённым: обновите страницу")
            if plan["valid_until"] is None or plan["valid_until"] <= self.now():
                raise PriceStageError("Срок подтверждения истёк: постройте план заново")
            if plan["summary"].get("blockers"):
                raise PriceStageError("План заблокирован: " + "; ".join(codes.text(b) for b in plan["summary"]["blockers"]))
            rule = rule_from_row(self._rule_row(q, plan["price_rule_id"]))
            if rule.mode not in REST_MODES or rule.effective_owner != "sku_rest":
                raise PriceStageError("Профиль не в режиме REST: план только для просмотра")
            if rule.version != plan["rule_version"]:
                raise PriceStageError("Правило изменилось после построения плана: постройте план заново")
            if item_ids is None:
                q.execute("SELECT id FROM publisher.plan_items WHERE plan_id = %s AND readiness = 'green'", (plan_id,))
                item_ids = [r["id"] for r in q.fetchall()]
            if not item_ids:
                raise PriceStageError("Не выбран ни один пункт")
            pilot = canary_done(q, rule.id)
            limit = rule.max_items_per_run if pilot else DEFAULT.first_run_items
            if len(set(item_ids)) > limit:
                raise PriceStageError(f"Выбрано {len(set(item_ids))}, предел {limit}" + ("" if pilot else ": это первый запуск профиля"))
            job = approve_in_tx(q, plan, rule, list(set(item_ids)), user_id=user_id, standing_id=None, now=self.now())
            self._audit(q, user_id, "PRICE_PLAN_APPROVED", "publisher_plan", plan_id, None, {"items": len(set(item_ids)), "sha256": content_sha256})
            return job

    def cancel(self, plan_id: int, user_id: int) -> None:
        with self.tx() as q:
            q.execute("""UPDATE publisher.plans SET status = 'cancelled', updated_at = now() WHERE id = %s AND price_rule_id IS NOT NULL
                         AND status IN ('in_review', 'approved') RETURNING id""", (plan_id,))
            if q.fetchone() is None:
                raise PriceStageError("Этот план уже нельзя отменить")
            q.execute("UPDATE publisher.price_jobs SET status = 'cancelled', finished_at = now() WHERE plan_id = %s AND kind = 'apply' AND status = 'queued'", (plan_id,))
            finish_open_items(q, plan_id, "NOT_ATTEMPTED")
            self._audit(q, user_id, "PRICE_PLAN_CANCELLED", "publisher_plan", plan_id, None, None)

    def request_revert(self, run_id: int, item_ids: Sequence[int] | None, user_id: int) -> int | None:
        """Queue the return of the old prices of a run.  None: everything is already returned or being returned."""
        with self.tx() as q:
            q.execute("""SELECT p.*, r.id AS run_id FROM publisher.apply_runs r JOIN publisher.plans p ON p.id = r.plan_id
                         WHERE r.id = %s AND p.kind = 'price_stock' AND p.price_rule_id IS NOT NULL AND r.status <> 'running' FOR UPDATE OF p""", (run_id,))
            plan = q.fetchone()
            if plan is None:
                raise PriceStageError("Откатить можно только завершённый запуск записи цен")
            q.execute("""SELECT i.*, EXISTS (SELECT 1 FROM publisher.plan_items x WHERE x.reverts_item_id = i.id
                                AND x.apply_state IN ('pending', 'applying', 'applied', 'uncertain')) AS taken
                         FROM publisher.plan_items i WHERE i.plan_id = %s AND ((i.apply_state = 'applied' AND i.result_code = 'APPLIED_VERIFIED')
                                OR (i.apply_state = 'failed' AND i.result_code = 'PARTIAL')) ORDER BY i.id""", (plan["id"],))
            applied = {i["id"]: i for i in q.fetchall()}
            # A first price has no previous one, and SKU never deletes a record (ADR-037).
            first = {i for i, item in applied.items() if item["old_value"] is None}
            chosen = [i for i in applied if i not in first] if item_ids is None else list(dict.fromkeys(item_ids))
            if first and (first & set(chosen) or not chosen):
                raise PriceStageError("Прежней цены не было, вернуть нечего. Чтобы убрать первую цену, удалите её в карточке товара в Битриксе")
            if not chosen or any(i not in applied for i in chosen):
                raise PriceStageError("Откат доступен только для цен, которые этот запуск записал и проверил")
            items = [applied[i] for i in chosen if not applied[i]["taken"]]
            if not items:
                return None
            now = self.now()
            q.execute("""INSERT INTO publisher.plans (target_id, kind, status, created_by, source, summary, risk_level, price_rule_id, rule_version, reverts_run_id,
                             valid_until, content_sha256) VALUES (%s, 'revert', 'in_review', %s, 'panel', %s, 'medium', %s, %s, %s, %s, %s) RETURNING id, content_sha256""",
                      (plan["target_id"], user_id, dumps({"scope": plan["summary"].get("scope"), "reverts_run_id": run_id, "items": len(items), "blockers": []}),
                       plan["price_rule_id"], plan["rule_version"], run_id, now + timedelta(minutes=60), fingerprint([i["id"] for i in items], now)))
            new_plan = q.fetchone()
            ids = []
            for item in items:
                evidence = {k: item["evidence"].get(k) for k in ("base", "parent_id", "scope", "brand")}
                if item["evidence"].get("regional"):         # every record goes back to its own previous price
                    evidence["regional"] = [{**r, "price": r["new"], "new": r["price"]} for r in item["evidence"]["regional"]]
                q.execute("""INSERT INTO publisher.plan_items (plan_id, target_ref_kind, target_ref_id, field_key, old_value, new_value, evidence, readiness, idempotency_key, reverts_item_id)
                             VALUES (%s, %s, %s, 'price', %s, %s, %s, 'green', %s, %s) RETURNING id""",
                          (new_plan["id"], item["target_ref_kind"], item["target_ref_id"], dumps(item["new_value"]), dumps(item["old_value"]), dumps(evidence),
                           f"revert:{item['id']}:plan{new_plan['id']}", item["id"]))
                ids.append(q.fetchone()["id"])
            rule = rule_from_row(self._rule_row(q, plan["price_rule_id"]))
            approve_in_tx(q, new_plan, rule, ids, user_id=user_id, standing_id=None, now=now)
            q.execute("INSERT INTO publisher.plan_decisions (plan_id, filter, decision, user_id, at) VALUES (%s, %s, 'revert', %s, %s)",
                      (plan["id"], dumps({"items": chosen, "revert_plan": new_plan["id"]}), user_id, now))
            self._revoke_auto(q, rule.id)             # otherwise the next scheduled run would write the rolled-back price again
            self._audit(q, user_id, "PRICE_REVERT_REQUESTED", "publisher_run", run_id, None, {"items": len(items), "plan": new_plan["id"]})
            return new_plan["id"]


# ------------------------------------------------------------------ worker

class WorkerStore(BaseStore):
    users = "(SELECT NULL::bigint AS id, NULL::text AS display_name)"      # the worker role cannot read app_users

    def beat(self, now: datetime, info: dict) -> None:
        with self.cursor() as q:
            q.execute("""INSERT INTO publisher.worker_state (component, last_tick_at, info) VALUES ('price-worker', %s, %s)
                         ON CONFLICT (component) DO UPDATE SET last_tick_at = EXCLUDED.last_tick_at, info = EXCLUDED.info""", (now, dumps(info)))

    def claim_job(self, now: datetime) -> dict | None:
        import psycopg
        try:
            with self.tx() as q:
                q.execute("""UPDATE publisher.price_jobs SET status = 'running', started_at = %s, heartbeat_at = %s
                             WHERE id = (SELECT j.id FROM publisher.price_jobs j WHERE j.status = 'queued' AND (j.kind <> 'apply' OR NOT EXISTS (
                                           SELECT 1 FROM publisher.price_jobs x WHERE x.kind = 'apply' AND x.status = 'running'))
                                         ORDER BY j.id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING *""", (now, now))
                return q.fetchone()
        except psycopg.errors.UniqueViolation:
            return None                              # another worker took a write in the same moment: this one waits

    def heartbeat(self, job_id: int, now: datetime) -> None:
        with self.cursor() as q:
            q.execute("UPDATE publisher.price_jobs SET heartbeat_at = %s WHERE id = %s", (now, job_id))
            q.execute("UPDATE publisher.worker_state SET last_tick_at = %s WHERE component = 'price-worker'", (now,))

    def finish_job(self, job_id: int, status: str, *, result: dict | None = None, error: str | None = None, plan_id: int | None = None, run_id: int | None = None) -> None:
        with self.cursor() as q:
            q.execute("""UPDATE publisher.price_jobs SET status = %s, finished_at = now(), result = %s, error_code = %s, plan_id = coalesce(%s, plan_id),
                         run_id = coalesce(%s, run_id) WHERE id = %s AND status = 'running'""", (status, dumps(result or {}), error, plan_id, run_id, job_id))

    def stale_jobs(self, now: datetime) -> list[dict]:
        return self._all("SELECT * FROM publisher.price_jobs WHERE status = 'running' AND coalesce(heartbeat_at, started_at) < %s ORDER BY id", (now - RUNNING_LEASE,))

    # ---- plans
    def previous_rows(self, q, rule_id: int) -> int | None:
        q.execute("""SELECT (summary->>'rows')::int AS n FROM publisher.plans WHERE price_rule_id = %s AND kind = 'price_stock' AND status NOT IN ('building', 'failed')
                     AND NOT (summary->'blockers' ? 'ROWS_DROP') ORDER BY id DESC LIMIT 1""", (rule_id,))
        row = q.fetchone()
        return row["n"] if row else None

    def published(self, q, target_id: int) -> dict[t.TargetRef, str]:
        q.execute("SELECT target_ref_kind, target_ref_id, value FROM publisher.published_state WHERE target_id = %s AND field_key = 'price'", (target_id,))
        return {t.TargetRef(r["target_ref_kind"], r["target_ref_id"]): r["value"] for r in q.fetchall()}

    def uncertain(self, q) -> set[t.TargetRef]:
        q.execute("SELECT target_ref_kind, target_ref_id FROM publisher.plan_items WHERE field_key = 'price' AND apply_state IN ('uncertain', 'applying')")
        return {t.TargetRef(r["target_ref_kind"], r["target_ref_id"]) for r in q.fetchall()}

    def save_plan(self, target_id: int, rule: RuleSettings, built: BuiltPlan, *, user_id: int | None, source: str, now: datetime) -> dict:
        share = max((abs(Decimal(i.evidence["change_pct"])) for i in built.items if i.evidence["change_pct"]), default=Decimal(0))
        risk = "high" if built.blockers else "medium" if built.summary["targets_review"] or share > 5 else "low"
        with self.tx() as q:
            q.execute("""INSERT INTO publisher.plans (target_id, kind, status, created_by, source, summary, risk_level, valid_until, price_rule_id, rule_version, content_sha256, created_at)
                         VALUES (%s, 'price_stock', 'in_review', %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                      (target_id, user_id, source, dumps(built.summary), risk, now + timedelta(minutes=rule.plan_ttl_minutes or 60), rule.id, rule.version,
                       built.content_sha256, now))
            plan = q.fetchone()
            ids = []
            for item in built.items:
                q.execute("""INSERT INTO publisher.plan_items (plan_id, target_ref_kind, target_ref_id, field_key, old_value, new_value, evidence, readiness, flags, idempotency_key)
                             VALUES (%s, %s, %s, 'price', %s, %s, %s, %s, %s, %s) RETURNING id""",
                          (plan["id"], item.ref.kind, item.ref.id, dumps(item.old), dumps(item.new), dumps(item.evidence), item.readiness, list(item.flags),
                           item_key(TARGET, plan["id"], item)))
                ids.append(q.fetchone()["id"])
            with q.copy("""COPY publisher.price_plan_rows (plan_id, row_no, item_id, bucket, code, detail, is_duplicate, source_product_id, source_ref, article, model, name, brand,
                             source_url, source_price, source_currency, observed_at, match_status, review_url, candidates, target_kind, target_id, target_name, target_url,
                             old_price, new_price, change_pct, regional) FROM STDIN""") as copy:
                for number, row in enumerate(built.rows, 1):
                    c = row.candidate
                    copy.write_row([_plain(v) for v in (
                        plan["id"], number, None if row.item is None else ids[row.item], row.bucket, row.code, row.detail, row.duplicate, c.source_product_id, c.source_ref,
                        c.article, c.model, c.name, c.brand, c.source_url, c.price, c.currency, c.observed_at, c.match_status, c.review_url, dumps(list(c.candidates)),
                        c.ref.kind if c.ref else None, c.ref.id if c.ref else None, row.target_name, row.target_url, row.old, row.new, row.pct,
                        dumps(row.regional_view))])
            return plan

    # ---- runs
    def begin_run(self, plan_id: int, mode: str, items: int, user_id: int | None, job_id: int) -> int:
        with self.tx() as q:
            q.execute("INSERT INTO publisher.apply_runs (plan_id, mode, items_total, actor_user_id) VALUES (%s, %s, %s, %s) RETURNING id", (plan_id, mode, items, user_id))
            run_id = q.fetchone()["id"]
            q.execute("UPDATE publisher.plans SET status = 'applying', updated_at = now() WHERE id = %s", (plan_id,))
            q.execute("UPDATE publisher.price_jobs SET run_id = %s WHERE id = %s", (run_id, job_id))
            return run_id

    def log(self, q, run_id: int, item_id: int, event: str, code: str, *, request=None, response=None, before=None, after=None, verified=False, attempt=None, user_id=None) -> None:
        def js(value):
            return None if value is None else dumps(value)
        q.execute("""INSERT INTO publisher.apply_log (run_id, item_id, request, response, before, after, verified, event, code, attempt, actor_user_id)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                  (run_id, item_id, js(request), js(response), js(before), js(after), verified, event, code, attempt, user_id))

    def begin_write(self, run_id: int, item: Mapping[str, Any], *, request: dict, before: dict, user_id: int | None) -> bool:
        """Record the intention before the request leaves.  False: another run holds this card."""
        import psycopg
        try:
            with self.tx() as q:
                q.execute("UPDATE publisher.plan_items SET apply_state = 'applying' WHERE id = %s AND apply_state = 'pending' AND decision = 'approved'", (item["id"],))
                if q.rowcount != 1:
                    return False
                self.log(q, run_id, item["id"], "INTENT", "SENDING", request=request, before=before, attempt=1, user_id=user_id)
                return True
        except psycopg.errors.UniqueViolation:
            return False

    def settle(self, run_id: int, item: Mapping[str, Any], state: str, code: str, *, target_id: int, published: str | None = None, **log) -> None:
        """The outcome of an item, its journal line and what the site holds from us, in one transaction."""
        with self.tx() as q:
            q.execute("UPDATE publisher.plan_items SET apply_state = %s, result_code = %s WHERE id = %s", (state, code, item["id"]))
            self.log(q, run_id, item["id"], log.pop("event", "RESULT"), code, **log)
            if published is not None:
                self.set_published(q, target_id, t.TargetRef(item["target_ref_kind"], item["target_ref_id"]), published)

    @staticmethod
    def set_published(q, target_id: int, ref: t.TargetRef, price: str) -> None:
        q.execute("""INSERT INTO publisher.published_state (target_id, target_ref_kind, target_ref_id, field_key, value_hash, value, published_at)
                     VALUES (%s, %s, %s, 'price', %s, %s, now()) ON CONFLICT (target_id, target_ref_kind, target_ref_id, field_key)
                     DO UPDATE SET value_hash = EXCLUDED.value_hash, value = EXCLUDED.value, published_at = EXCLUDED.published_at""",
                  (target_id, ref.kind, ref.id, value_hash(price), dumps(price)))

    def finish_run(self, run_id: int, plan_id: int, stop_code: str | None) -> dict:
        """Count what the items say, not what the loop remembers."""
        with self.tx() as q:
            finish_open_items(q, plan_id, "NOT_ATTEMPTED")
            q.execute("""SELECT count(*) FILTER (WHERE apply_state = 'applied' AND result_code = 'APPLIED_VERIFIED') AS applied, count(*) FILTER (WHERE apply_state = 'failed') AS failed,
                           count(*) FILTER (WHERE apply_state = 'stale') AS stale, count(*) FILTER (WHERE apply_state = 'skipped' OR result_code = 'ALREADY_APPLIED') AS skipped,
                           count(*) FILTER (WHERE apply_state IN ('uncertain', 'applying')) AS uncertain FROM publisher.plan_items WHERE plan_id = %s AND decision = 'approved'""", (plan_id,))
            n = q.fetchone()
            clean = not stop_code and not n["failed"] and not n["stale"] and not n["uncertain"]
            status = "succeeded" if clean else "partially_failed" if n["applied"] else "failed"
            q.execute("""UPDATE publisher.apply_runs SET status = %s, stop_code = %s, items_applied = %s, items_failed = %s, items_stale = %s, items_skipped = %s, items_uncertain = %s,
                         finished_at = now() WHERE id = %s""", (status, stop_code, n["applied"], n["failed"], n["stale"], n["skipped"], n["uncertain"], run_id))
            q.execute("UPDATE publisher.plans SET status = %s, updated_at = now() WHERE id = %s", ("verified" if clean else "partially_failed" if n["applied"] else "failed", plan_id))
            return {**n, "status": status, "stop_code": stop_code}

    def refuse_plan(self, plan_id: int, code: str) -> None:
        with self.tx() as q:
            finish_open_items(q, plan_id, "NOT_ATTEMPTED")
            q.execute("UPDATE publisher.plans SET status = 'failed', summary = summary || %s, updated_at = now() WHERE id = %s", (dumps({"refused": code}), plan_id))

    def disable_auto(self, rule_id: int) -> None:
        with self.cursor() as q:
            q.execute("UPDATE publisher.standing_rules SET enabled = false WHERE enabled AND field_kind = 'price' AND condition->>'price_rule_id' = %s::text", (rule_id,))


def _plain(value: Any) -> Any:
    return value.replace("\x00", "") if isinstance(value, str) else value
