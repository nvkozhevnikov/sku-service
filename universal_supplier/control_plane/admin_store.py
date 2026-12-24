from __future__ import annotations

from contextlib import contextmanager

from universal_supplier.partner_pilot import connect_postgres

from copy import deepcopy
from dataclasses import asdict
from datetime import date
from difflib import SequenceMatcher
import hashlib
import json
import re
from typing import Any

from universal_supplier.postgres import PostgresConfig
from universal_supplier.effective_identity import effective_identity_mapping_sql
from universal_supplier.link_checks import TARGET_GONE, link_conflict_sql
from sterbrust_matching.normalization import normalize_brand, normalize_model, normalize_model_strict, normalized_name
from sterbrust_matching.product_identity import classify_product_kind
from .security import AuthUser, normalize_username
from .sql_text import like_contains


REVIEW_AUTOMATIC_DECISIONS = {
    "REVIEW_EXISTING", "CONFLICT", "INSUFFICIENT_IDENTITY",
    "SAFE_NEW_PRODUCT_CANDIDATE", "ACCESSORY_OR_COMPATIBILITY_ITEM",
}
FINAL_MANUAL_DECISIONS = {"MANUAL_CONFIRMED", "MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY", "MARKED_REVIEWED"}
CONFIRMED_IDENTITY_DECISIONS = {"EXACT_EXISTING", "HIGH_CONFIDENCE_EXISTING"}
SYNCED_EXISTING_IDENTITY = "SYNCED_EXISTING_IDENTITY"
BULK_DECISIONS = {"postpone": "POSTPONED", "mark_reviewed": "MARKED_REVIEWED"}
OPERATOR_NON_LINK_DECISIONS = {"MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY"}
_DIGITS_RE = re.compile(r"[0-9]+")


class CaseAlreadyResolved(ValueError):
    """A bulk action reached a RESOLVED case; explicit single decisions are not affected."""


def parse_filter_date(value: str, label: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as error:
        raise ValueError(f"Некорректная дата: {label}") from error


@contextmanager
def integrity_as_value_error(message: str):
    """Constraint violations become a form error with a Russian message, not a 500."""
    try:
        yield
    except Exception as error:
        try:
            from psycopg.errors import IntegrityError
        except ImportError:  # pragma: no cover - psycopg is a runtime dependency
            raise error
        if isinstance(error, IntegrityError):
            raise ValueError(message) from error
        raise


def review_proposal_id(decision: object, best_id: object) -> str | None:
    """A proposed Sterbrust ID is a review recommendation, not a blocked candidate."""
    if str(decision or "") == "REVIEW_EXISTING" and str(best_id or "").strip():
        return str(best_id).strip()
    return None


def plan_review_sync(
    *, lifecycle: str | None, current_proposed: object, decision: object,
    best_id: object, fingerprint_changed: bool,
    human_decision_class: str | None = None, human_sterbrust_id: str | None = None,
) -> str:
    """Idempotent queue action. Never inserts a second manual confirmation."""
    proposal = review_proposal_id(decision, best_id)
    current = str(current_proposed).strip() if current_proposed else None
    confirmed = str(decision or "") in CONFIRMED_IDENTITY_DECISIONS
    human = str(human_decision_class or "")
    if human in FINAL_MANUAL_DECISIONS or human == "MANUAL_REJECTED":
        same_manual_target = (
            human == "MANUAL_CONFIRMED" and confirmed
            and str(best_id or "") == str(human_sterbrust_id or "")
        )
        if same_manual_target and lifecycle != "RESOLVED":
            return "restore_manual"
        return "unchanged"
    if lifecycle is None:
        return "insert" if str(decision or "") in REVIEW_AUTOMATIC_DECISIONS else "skip"
    if confirmed:
        return "unchanged" if lifecycle == "RESOLVED" else "sync_confirmed"
    if lifecycle == "RESOLVED":
        return "reopen" if fingerprint_changed else "unchanged"
    if not fingerprint_changed and current == proposal:
        return "unchanged"
    return "refresh_open"


def plan_link_conflict_sync(*, lifecycle: str | None, shown_check_id: object, check_id: int, fingerprint_changed: bool) -> str:
    """Queue action for a saved link that a fresh check contradicts and no operator has answered yet."""
    if lifecycle is None:
        return "insert"
    if lifecycle == "RESOLVED":
        return "reopen"
    return "unchanged" if shown_check_id == check_id and not fingerprint_changed else "refresh_open"


def link_conflict_explanation(row: dict[str, Any]) -> dict[str, Any]:
    """The case text of a contradicted link: which product is saved, what disagrees and what stopped."""
    summary = (f"Карточка Sterbrust {row['link_target']} выключена или удалена на сайте. Связь не изменена, но цены по ней не "
               "записываются. Выберите другой товар или подтвердите, что связь нужна."
               if row["link_reason"] == TARGET_GONE else
               f"Сохранённая связь с товаром Sterbrust {row['link_target']} противоречит свежим данным. Связь не изменена, "
               "но цены по ней не записываются. Подтвердите этот товар или выберите другой.")
    return {**explanation_for({**row, "conflicts": row["link_conflicts"], "decision_reason": row["link_reason"],
                               "rule_version": row["link_policy"], "decision": "CONFLICT"}),
            "summary": summary,
            "link_check": {"id": row["link_check_id"], "sterbrust_product_id": row["link_target"]},
            "proposal_policy": "Предложен товар, с которым карточка связана сейчас."}


def canonical_fingerprint(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def priority_for(decision: str) -> tuple[int, str]:
    return {
        "REVIEW_EXISTING": (1, "Высокая вероятность существующего товара"),
        "ACCESSORY_OR_COMPATIBILITY_ITEM": (2, "Понятный случай аксессуара или совместимости"),
        "CONFLICT": (3, "Обнаружены противоречивые признаки"),
        "SAFE_NEW_PRODUCT_CANDIDATE": (4, "Нужно подтвердить отсутствие существующего товара"),
        "INSUFFICIENT_IDENTITY": (4, "Недостаточно идентификационных данных"),
    }.get(decision, (4, "Требуется ручная проверка"))


def explanation_for(row: dict[str, Any]) -> dict[str, Any]:
    evidence = row.get("identity_characteristics") or {}
    conflicts = row.get("conflicts") or {}
    positive = []
    if row.get("own_model"):
        positive.append(f"Собственная модель: {row['own_model']}")
    if row.get("reference_model"):
        positive.append(f"Референсная модель: {row['reference_model']}")
    if row.get("brand_raw"):
        positive.append(f"Бренд источника: {row['brand_raw']}")
    decision = row.get("decision") or row.get("automatic_decision")
    execution = evidence.get("execution") or {}
    summary = {
        "REVIEW_EXISTING": "Найден похожий существующий товар, но идентификационных данных недостаточно для автоматического сопоставления.",
        "CONFLICT": "Найдены противоречия в идентификационных признаках товара. Требуется решение сотрудника.",
        "SAFE_NEW_PRODUCT_CANDIDATE": "Надёжного существующего совпадения не найдено. Проверьте похожие товары перед решением.",
        "ACCESSORY_OR_COMPATIBILITY_ITEM": "Товар похож на аксессуар или оснастку для указанной совместимой модели и не должен автоматически заменять основной товар.",
        "INSUFFICIENT_IDENTITY": "Недостаточно модели или других устойчивых признаков для безопасного решения.",
        "EXACT_EXISTING": "Существующее соответствие подтверждено устойчивыми идентификационными признаками.",
        "HIGH_CONFIDENCE_EXISTING": "Бренд, модель и тип товара дают высокую уверенность в существующем соответствии.",
    }.get(decision, row.get("decision_reason") or "Требуется решение оператора")
    if execution.get("execution_qualifier"):
        positive.append(f"Исполнение / версия: {execution['execution_qualifier']}")
    return {
        "summary": summary,
        "positive": positive,
        "conflicts": conflicts,
        "identity_evidence": evidence,
        "rule_version": row.get("rule_version"),
        "technical_reason": row.get("decision_reason") or "",
        "proposal_policy": (
            "Предложенный ID показывается только для REVIEW_EXISTING. "
            "Совпадение артикула в заголовке само по себе не является подтверждением."
        ),
    }


def identity_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    evidence = row.get("identity_characteristics") or {}
    return {
        "supplier": row.get("supplier"), "external_id": row.get("external_id"),
        "sku": row.get("sku"), "brand": row.get("brand_raw"),
        "own_model": row.get("own_model"), "reference_model": row.get("reference_model"),
        "product_kind": row.get("product_kind"),
        "execution": evidence.get("execution") or {},
        "identity_critical_properties": evidence.get("identity_critical_properties") or {},
    }


REVIEW_FROM = """review_cases rc JOIN source_products sp ON sp.id=rc.source_product_id JOIN suppliers s ON s.id=sp.supplier_id
                 LEFT JOIN product_identity_decisions pid ON pid.source_product_id=sp.id"""


class PostgresAdminStore:
    def __init__(self, config: PostgresConfig, *, connection_factory=None) -> None:
        self.config = config
        self.connection_factory=connection_factory

    def _connect(self):
        import psycopg
        return (getattr(self,'connection_factory',None) or connect_postgres)(self.config, autocommit=True, row_factory=psycopg.rows.dict_row)

    @staticmethod
    def _user(row: dict | None) -> AuthUser | None:
        return AuthUser(int(row["id"]), row["username"], row["display_name"], row["role"], row["is_active"], int(row.get("session_version",1)),
                        bool(row.get("must_change_password",False)),
                        frozenset(row["permissions"]) if row.get("permissions") is not None else None,
                        row.get("access_profile")) if row else None

    def users_exist(self) -> bool:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT EXISTS(SELECT 1 FROM app_users)")
            return bool(q.fetchone()["exists"])

    def user_by_username(self, username: str) -> tuple[AuthUser, str] | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT u.id,u.username,u.display_name,u.role,u.is_active,u.session_version,u.password_hash,
                                u.must_change_password,u.access_profile,p.permissions
                         FROM app_users u LEFT JOIN app_access_profiles p ON p.code=u.access_profile
                         WHERE u.username=%s""", (username.strip().lower(),))
            row = q.fetchone()
        return (self._user(row), row["password_hash"]) if row else None

    def user_by_id(self, user_id: int) -> AuthUser | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT u.id,u.username,u.display_name,u.role,u.is_active,u.session_version,
                                u.must_change_password,u.access_profile,p.permissions
                         FROM app_users u LEFT JOIN app_access_profiles p ON p.code=u.access_profile
                         WHERE u.id=%s""", (user_id,))
            return self._user(q.fetchone())

    def revoke_sessions(self, user_id: int, actor_id: int | None, reason: str) -> None:
        """Invalidate every outstanding session cookie of the user (they carry the old session_version)."""
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("UPDATE app_users SET session_version=session_version+1,updated_at=now() WHERE id=%s RETURNING session_version", (user_id,))
            row = q.fetchone()
            if not row:
                raise KeyError("Пользователь не найден")
            self._audit(q, actor_id, "USER_SESSIONS_REVOKED", "user", user_id, None, {"session_version": row["session_version"], "reason": reason}, None)

    def touch_login(self, user_id: int) -> None:
        with self._connect() as c, c.cursor() as q:
            q.execute("UPDATE app_users SET last_login_at=now(),updated_at=now() WHERE id=%s", (user_id,))

    def list_users(self) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("SELECT id,username,display_name,role,is_active,created_at,last_login_at,must_change_password,access_profile FROM app_users ORDER BY username")
            return list(q.fetchall())

    def create_user(self, username: str, display_name: str, password_hash: str, role: str, *, actor_id: int | None = None, must_change_password: bool = False) -> int:
        username = normalize_username(username)
        if role not in {"ADMIN", "OPERATOR", "VIEWER"}:
            raise ValueError("Недопустимая роль")
        with integrity_as_value_error("Пользователь с таким именем уже существует"), \
                self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("INSERT INTO app_users(username,display_name,password_hash,role,must_change_password) VALUES (%s,%s,%s,%s,%s) RETURNING id", (username, display_name.strip(), password_hash, role, must_change_password))
            user_id = q.fetchone()["id"]
            self._audit(q, actor_id, "USER_CREATED", "user", user_id, None, {"username": username, "display_name": display_name.strip(), "role": role, "is_active": True}, None)
        return int(user_id)

    def set_user_active(self, user_id: int, active: bool, actor_id: int) -> None:
        if user_id == actor_id and not active:
            raise ValueError("Нельзя отключить собственную учётную запись")
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT pg_advisory_xact_lock(%s)", (390012,))
            q.execute("SELECT role,is_active FROM app_users WHERE id=%s", (actor_id,))
            actor = q.fetchone()
            if not actor or actor["role"] != "ADMIN" or not actor["is_active"]:
                raise PermissionError("Требуются действующие права администратора")
            q.execute("SELECT username,display_name,role,is_active FROM app_users WHERE id=%s FOR UPDATE", (user_id,))
            before = q.fetchone()
            if not before:
                raise KeyError("Пользователь не найден")
            if not active and before["is_active"] and before["role"] == "ADMIN":
                # Lock every other active admin row so two concurrent
                # deactivations cannot both see "one more admin left".
                q.execute("SELECT id FROM app_users WHERE role='ADMIN' AND is_active AND id<>%s FOR UPDATE", (user_id,))
                if not q.fetchall():
                    raise ValueError("Нельзя отключить последнего активного администратора")
            q.execute("UPDATE app_users SET is_active=%s,session_version=session_version+(%s AND is_active)::int,updated_at=now() WHERE id=%s", (active, not active, user_id))
            after = dict(before); after["is_active"] = active
            self._audit(q, actor_id, "USER_ACTIVE_CHANGED", "user", user_id, dict(before), after, None)

    @staticmethod
    def _audit(q, user_id, action, entity_type, entity_id, before, after, comment, correlation_id=None):
        q.execute("""INSERT INTO audit_events(user_id,action,entity_type,entity_id,before_state,after_state,comment,correlation_id)
                     VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s)""",
                  (user_id, action, entity_type, str(entity_id), json.dumps(before, default=str, ensure_ascii=False) if before is not None else None,
                   json.dumps(after, default=str, ensure_ascii=False) if after is not None else None, comment, correlation_id))

    def audit(self, user_id: int | None, action: str, entity_type: str, entity_id: Any, before: dict | None, after: dict | None, comment: str | None = None, correlation_id: str | None = None) -> None:
        with self._connect() as c, c.transaction(), c.cursor() as q:
            self._audit(q, user_id, action, entity_type, entity_id, before, after, comment, correlation_id)

    def audit_events(self, limit: int = 200) -> list[dict]:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT a.*,u.display_name AS user_display_name FROM audit_events a
                         LEFT JOIN app_users u ON u.id=a.user_id ORDER BY a.created_at DESC,a.id DESC LIMIT %s""", (limit,))
            return list(q.fetchall())

    def generate_review_cases(self, supplier_code: str | None = None, *, source_ids: list[int] | None = None) -> dict[str, int]:
        inserted = unchanged = reopened = synced = restored = 0
        where = "WHERE sp.active"
        params: tuple[Any, ...] = ()
        if supplier_code:
            where += " AND s.code=%s"
            params = (supplier_code,)
        if source_ids is not None:
            where += " AND sp.id=ANY(%s)"
            params += (source_ids,)
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute(f"""SELECT sp.id AS source_product_id,s.code AS supplier,sp.external_id,sp.sku,sp.brand_raw,
                                 pid.decision,pid.own_model,pid.reference_model,pid.product_kind,pid.best_sterbrust_id,
                                 pid.decision_reason,pid.conflicts,pid.identity_characteristics,pid.rule_version,
                                 lk.id AS link_check_id,lk.sterbrust_product_id AS link_target,lk.reason AS link_reason,
                                 lk.conflicts AS link_conflicts,lk.policy_version AS link_policy,lk.answered AS link_answered
                         FROM source_products sp JOIN suppliers s ON s.id=sp.supplier_id
                         LEFT JOIN product_identity_decisions pid ON pid.source_product_id=sp.id
                         LEFT JOIN LATERAL {link_conflict_sql('sp.id','sp.catalog_product_id')} lk ON true
                         {where} AND (pid.source_product_id IS NOT NULL
                                      OR EXISTS (SELECT 1 FROM existing_link_checks e WHERE e.source_product_id=sp.id AND e.outcome='CONFLICT'))
                         ORDER BY sp.id""", params)
            for row in q.fetchall():
                row = dict(row)
                snapshot = identity_snapshot(row)
                fingerprint = canonical_fingerprint(snapshot)
                q.execute("SELECT id,lifecycle_status,source_identity_fingerprint,proposed_sterbrust_id,resolved_decision_class,explanation FROM review_cases WHERE source_product_id=%s FOR UPDATE", (row["source_product_id"],))
                current = q.fetchone()
                human_class = human_id = None
                if current is not None:
                    q.execute("""SELECT decision_class, sterbrust_product_id FROM review_decisions
                                 WHERE review_case_id=%s AND decision_class = ANY(%s)
                                 ORDER BY created_at DESC, id DESC LIMIT 1""",
                              (current["id"], sorted(FINAL_MANUAL_DECISIONS | {"MANUAL_REJECTED"})))
                    human = q.fetchone()
                    if human:
                        human_class = human["decision_class"]
                        human_id = human["sterbrust_product_id"]
                shown = ((current or {}).get("explanation") or {}).get("link_check")
                changed = current is not None and current["source_identity_fingerprint"] != fingerprint
                held = row["link_check_id"] is not None and not row["link_answered"] and human_class not in OPERATOR_NON_LINK_DECISIONS
                if held:
                    row["decision"] = "CONFLICT"
                elif row["decision"] is None:
                    # Only the link check knows this card.  Without a hold there is nothing to decide.
                    if shown is None:
                        continue
                    row["decision"], row["best_sterbrust_id"] = "EXACT_EXISTING", shown["sterbrust_product_id"]
                priority, reason = priority_for(row["decision"])
                explanation = link_conflict_explanation(row) if held else explanation_for(row)
                proposal = row["link_target"] if held else review_proposal_id(row["decision"], row.get("best_sterbrust_id"))
                action = plan_link_conflict_sync(
                    lifecycle=None if current is None else current["lifecycle_status"], shown_check_id=(shown or {}).get("id"),
                    check_id=row["link_check_id"], fingerprint_changed=changed,
                ) if held else plan_review_sync(
                    lifecycle=None if current is None else current["lifecycle_status"],
                    current_proposed=None if current is None else current.get("proposed_sterbrust_id"),
                    decision=row["decision"], best_id=row.get("best_sterbrust_id"),
                    fingerprint_changed=changed,
                    human_decision_class=human_class, human_sterbrust_id=None if human_id is None else str(human_id),
                )
                if shown and not held and action == "unchanged" and current["lifecycle_status"] != "RESOLVED":
                    # The contradiction is gone: give the case back to the decision that stood before it.
                    action = "restore_manual" if human_class in FINAL_MANUAL_DECISIONS else "refresh_open"
                if action == "skip":
                    continue
                if action == "unchanged":
                    unchanged += 1
                    continue
                stale = None
                if current is not None and current.get("proposed_sterbrust_id") and str(current.get("proposed_sterbrust_id")) != str(proposal or ""):
                    stale = str(current.get("proposed_sterbrust_id"))
                    explanation = dict(explanation)
                    explanation["stale_proposed_sterbrust_id"] = stale
                    explanation["stale_proposal_note"] = "Прежний предложенный ID больше не является актуальной рекомендацией и не предлагается к подтверждению."
                payload = json.dumps(explanation, ensure_ascii=False, default=str)
                snapshot_json = json.dumps(snapshot, ensure_ascii=False, default=str)
                if action == "insert":
                    q.execute("""INSERT INTO review_cases(source_product_id,priority_rank,priority_reason,automatic_decision,proposed_sterbrust_id,explanation,source_identity_fingerprint,source_identity_snapshot)
                                 VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb)""",
                              (row["source_product_id"], priority, reason, row["decision"], proposal, payload, fingerprint, snapshot_json))
                    inserted += 1
                    continue
                before = dict(current)
                if action == "sync_confirmed":
                    q.execute("""UPDATE review_cases SET lifecycle_status='RESOLVED',resolved_decision_class=%s,resolved_at=now(),
                                 priority_rank=%s,priority_reason=%s,automatic_decision=%s,proposed_sterbrust_id=NULL,
                                 explanation=%s::jsonb,source_identity_fingerprint=%s,source_identity_snapshot=%s::jsonb,updated_at=now()
                                 WHERE id=%s""",
                              (SYNCED_EXISTING_IDENTITY, priority, reason, row["decision"], payload, fingerprint, snapshot_json, current["id"]))
                    self._audit(q, None, "REVIEW_SYNCED_EXISTING_IDENTITY", "review_case", current["id"], before,
                                {"lifecycle_status": "RESOLVED", "resolved_decision_class": SYNCED_EXISTING_IDENTITY, "automatic_decision": row["decision"]},
                                "Очередь синхронизирована с уже подтверждённой identity. Повторное ручное подтверждение не создавалось.")
                    synced += 1
                    continue
                if action == "restore_manual":
                    q.execute("""UPDATE review_cases SET lifecycle_status='RESOLVED',resolved_decision_class=%s,
                                 resolved_at=coalesce(resolved_at, now()),priority_rank=%s,priority_reason=%s,
                                 automatic_decision=%s,proposed_sterbrust_id=NULL,explanation=%s::jsonb,
                                 source_identity_fingerprint=%s,source_identity_snapshot=%s::jsonb,updated_at=now()
                                 WHERE id=%s""",
                              (human_class, priority, reason, row["decision"], payload, fingerprint, snapshot_json, current["id"]))
                    self._audit(q, None, "REVIEW_MANUAL_DECISION_PRESERVED", "review_case", current["id"], before,
                                {"lifecycle_status": "RESOLVED", "resolved_decision_class": human_class},
                                "Указатель очереди возвращён к существующему ручному решению. Повторное подтверждение не создавалось.")
                    restored += 1
                    continue
                lifecycle = "REOPENED_SOURCE_CHANGED" if action == "reopen" else current["lifecycle_status"]
                q.execute("""UPDATE review_cases SET lifecycle_status=%s,priority_rank=%s,priority_reason=%s,
                             automatic_decision=%s,proposed_sterbrust_id=%s,explanation=%s::jsonb,
                             source_identity_fingerprint=%s,source_identity_snapshot=%s::jsonb,
                             resolved_decision_class=NULL,resolved_at=NULL,updated_at=now() WHERE id=%s""",
                          (lifecycle, priority, reason, row["decision"], proposal, payload, fingerprint, snapshot_json, current["id"]))
                if action == "reopen":
                    self._audit(q, None, "REVIEW_REQUIRED_SOURCE_CHANGED", "review_case", current["id"], before,
                                {"source_identity_fingerprint": fingerprint, "lifecycle_status": lifecycle},
                                "Свежая проверка противоречит сохранённой связи" if held else "Материально изменились идентификационные признаки")
                    reopened += 1
                else:
                    unchanged += 1
        return {"inserted": inserted, "unchanged": unchanged, "reopened": reopened,
                "synced_existing_identity": synced, "manual_decisions_preserved": restored}

    def review_counts(self) -> dict[str, int]:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT count(*) FILTER (WHERE lifecycle_status<>'RESOLVED') AS open,
                                 count(*) FILTER (WHERE lifecycle_status='RESOLVED') AS resolved,
                                 count(*) FILTER (WHERE lifecycle_status='POSTPONED') AS postponed,
                                 count(*) FILTER (WHERE lifecycle_status='REOPENED_SOURCE_CHANGED') AS reopened,
                                 count(*) FILTER (WHERE lifecycle_status<>'RESOLVED' AND automatic_decision='CONFLICT') AS conflicts,
                                 count(*) FILTER (WHERE lifecycle_status<>'RESOLVED' AND automatic_decision='SAFE_NEW_PRODUCT_CANDIDATE') AS new_candidates
                          FROM review_cases""")
            result = dict(q.fetchone())
            q.execute("SELECT resolved_decision_class,count(*) AS count FROM review_cases WHERE resolved_decision_class IS NOT NULL GROUP BY resolved_decision_class")
            result["by_decision"] = {row["resolved_decision_class"]: row["count"] for row in q.fetchall()}
            return result

    @staticmethod
    def _review_where(*, status: str = "", supplier: str = "", decision: str = "", assignee: str = "", brand: str = "", category: str = "", opened_from: str = "", opened_to: str = "") -> tuple[str, list[Any]]:
        clauses = ["1=1"]; params: list[Any] = []
        if status: clauses.append("rc.lifecycle_status=%s"); params.append(status)
        if supplier: clauses.append("s.code=%s"); params.append(supplier)
        if decision: clauses.append("rc.automatic_decision=%s"); params.append(decision)
        if assignee and not _DIGITS_RE.fullmatch(str(assignee).strip()): raise ValueError("Некорректный исполнитель")
        if assignee: clauses.append("rc.assigned_to_user_id=%s"); params.append(int(str(assignee).strip()))
        if brand: clauses.append("sp.brand_raw ILIKE %s"); params.append(like_contains(brand))
        if category: clauses.append("coalesce(pid.identity_characteristics->>'category','') ILIKE %s"); params.append(like_contains(category))
        opened_from_date = parse_filter_date(opened_from, "открыто с")
        opened_to_date = parse_filter_date(opened_to, "открыто по")
        if opened_from_date: clauses.append("rc.opened_at::date >= %s::date"); params.append(opened_from_date)
        if opened_to_date: clauses.append("rc.opened_at::date <= %s::date"); params.append(opened_to_date)
        return " AND ".join(clauses), params

    def review_cases(self, *, limit: int | None = None, offset: int = 0, **filters: str) -> list[dict]:
        """The filtered queue in its working order; without ``limit`` the whole filtered set (exports)."""
        where, params = self._review_where(**filters)
        with self._connect() as c, c.cursor() as q:
            return self._review_rows(q, where, params, limit, offset)

    @staticmethod
    def _review_rows(q, where: str, params: list[Any], limit: int | None, offset: int) -> list[dict]:
        q.execute(f"""SELECT rc.*,sp.external_id,sp.name,sp.brand_raw,sp.sku,s.code AS supplier_code,s.name AS supplier_name,u.display_name AS assignee_name
                      FROM {REVIEW_FROM} LEFT JOIN app_users u ON u.id=rc.assigned_to_user_id WHERE {where}
                      ORDER BY CASE WHEN rc.lifecycle_status='RESOLVED' THEN 1 ELSE 0 END,rc.priority_rank,rc.updated_at,rc.id
                      LIMIT %s OFFSET %s""", (*params, limit, offset))
        return list(q.fetchall())

    def review_page(self, *, page: int, page_size: int, **filters: str) -> dict:
        """One page and the exact total of the same filtered set; a page past the end becomes the last one."""
        where, params = self._review_where(**filters)
        with self._connect() as c, c.cursor() as q:
            q.execute(f"SELECT count(*) AS total FROM {REVIEW_FROM} WHERE {where}", params)
            total = q.fetchone()["total"]
            pages = max(1, (total + page_size - 1) // page_size); page = min(page, pages)
            rows = self._review_rows(q, where, params, page_size, (page - 1) * page_size)
        return {"items": rows, "total": total, "page": page, "pages": pages, "page_size": page_size}

    def next_review_case(self, case_id: int, **filters: str) -> int | None:
        """The case after ``case_id`` in the same filtered queue, else the first one; call it before the
        decision, because a decision moves the case.  Unless the filter names a status, only cases that wait
        for a decision count."""
        status = filters.get("status", "")
        if status == "RESOLVED": return None
        where, params = self._review_where(**filters)
        if not status: where += " AND rc.lifecycle_status IN ('OPEN','ASSIGNED','REOPENED_SOURCE_CHANGED')"
        with self._connect() as c, c.cursor() as q:
            q.execute(f"""SELECT rc.id FROM {REVIEW_FROM} LEFT JOIN review_cases cur ON cur.id=%s WHERE {where} AND rc.id<>%s
                          ORDER BY coalesce((rc.priority_rank,rc.updated_at,rc.id)>(cur.priority_rank,cur.updated_at,cur.id),false) DESC,
                                   rc.priority_rank,rc.updated_at,rc.id LIMIT 1""", (case_id, *params, case_id))
            row = q.fetchone()
        return int(row["id"]) if row else None

    def review_case(self, case_id: int) -> dict | None:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT rc.*,sp.external_id,sp.name,sp.brand_raw,sp.sku,sp.catalog_product_id,s.code AS supplier_code,s.name AS supplier_name,
                                 pid.own_model,pid.reference_model,pid.product_kind,pid.decision AS current_automatic_decision,
                                 pid.decision_reason,pid.conflicts,pid.identity_characteristics
                         FROM review_cases rc JOIN source_products sp ON sp.id=rc.source_product_id JOIN suppliers s ON s.id=sp.supplier_id
                         LEFT JOIN product_identity_decisions pid ON pid.source_product_id=sp.id WHERE rc.id=%s""", (case_id,))
            item = q.fetchone()
            if not item: return None
            item = dict(item)
            q.execute("""SELECT rd.*,u.display_name,sp.name AS sterbrust_name FROM review_decisions rd JOIN app_users u ON u.id=rd.user_id
                         LEFT JOIN sterbrust_products sp ON sp.sterbrust_product_id=rd.sterbrust_product_id
                         WHERE rd.review_case_id=%s ORDER BY rd.created_at DESC,rd.id DESC""", (case_id,))
            item["history"] = list(q.fetchall())
            if (item.get("explanation") or {}).get("link_check"):
                item["conflicts"], item["rule_version"] = item["explanation"]["conflicts"], item["explanation"]["rule_version"]
            q.execute("""SELECT cr.*,u.display_name,sp.name AS candidate_name FROM candidate_rejections cr JOIN app_users u ON u.id=cr.user_id
                         JOIN sterbrust_products sp ON sp.sterbrust_product_id=cr.sterbrust_product_id
                         WHERE cr.review_case_id=%s ORDER BY cr.created_at DESC,cr.id DESC""", (case_id,))
            item["rejections"] = list(q.fetchall())
            item["candidates"] = self._candidates(q, item, limit=5)
            item["proposed_candidate"] = next((row for row in item["candidates"] if str(row["sterbrust_product_id"]) == str(item.get("proposed_sterbrust_id") or "")), None)
            candidate = item["proposed_candidate"]
            if candidate:
                source_kind = item.get("product_kind") or "unknown"
                candidate_kind = classify_product_kind(candidate.get("name"), candidate.get("category_path")).product_kind
                pairs = [
                    ("Бренд", item.get("brand_raw"), candidate.get("brand_raw"), normalize_brand(item.get("brand_raw")) == normalize_brand(candidate.get("brand_raw"))),
                    ("Собственная модель", item.get("own_model"), candidate.get("model_raw"), normalize_model_strict(item.get("own_model"), item.get("brand_raw")) == normalize_model_strict(candidate.get("model_raw"), candidate.get("brand_raw"))),
                    ("Референсная модель", item.get("reference_model"), candidate.get("model_raw"), normalize_model_strict(item.get("reference_model"), item.get("brand_raw")) == normalize_model_strict(candidate.get("model_raw"), candidate.get("brand_raw"))),
                    ("Тип товара", source_kind, candidate_kind, source_kind == candidate_kind),
                ]
                item["comparison"] = [{"label": label, "source": left or "—", "candidate": right or "—", "status": "Совпадает" if same and left and right else ("Нет данных" if not left or not right else "Конфликт")} for label,left,right,same in pairs]
            else:
                item["comparison"] = []
            return item

    def _candidates(self, q, item: dict, *, limit: int) -> list[dict]:
        evidence = item.get("identity_characteristics") or {}
        explicit = [str(value) for value in evidence.get("candidate_sterbrust_ids", []) if value]
        proposed = str(item.get("proposed_sterbrust_id") or "")
        ordered_ids = list(dict.fromkeys(([proposed] if proposed else []) + explicit))
        q.execute("SELECT sterbrust_product_id FROM candidate_rejections WHERE source_product_id=%s AND evidence_fingerprint=%s", (item["source_product_id"], item["source_identity_fingerprint"]))
        rejected = {str(row["sterbrust_product_id"]) for row in q.fetchall()}
        ordered_ids = [value for value in ordered_ids if value not in rejected]
        rows: list[dict] = []
        if ordered_ids:
            q.execute("""SELECT sterbrust_product_id,name,brand_raw,model_raw,category_path,product_url
                         FROM sterbrust_products WHERE active AND sterbrust_product_id=ANY(%s)""", (ordered_ids,))
            indexed = {str(row["sterbrust_product_id"]): dict(row) for row in q.fetchall()}
            rows.extend(indexed[value] | {"candidate_source": "matcher"} for value in ordered_ids if value in indexed)
        model = item.get("own_model") or item.get("reference_model")
        normalized_model = normalize_model(model, item.get("brand_raw"))
        if normalized_model:
            q.execute("""SELECT sterbrust_product_id,name,brand_raw,model_raw,category_path,product_url
                         FROM sterbrust_products WHERE active AND normalized_model=%s LIMIT 50""", (normalized_model,))
            rows.extend(dict(row) | {"candidate_source": "model"} for row in q.fetchall())
        brand = normalize_brand(item.get("brand_raw"))
        if brand:
            q.execute("""SELECT sterbrust_product_id,name,brand_raw,model_raw,category_path,product_url
                         FROM sterbrust_products WHERE active AND normalized_brand=%s LIMIT 200""", (brand,))
            for row in q.fetchall():
                if SequenceMatcher(None, normalized_name(item.get("name")), normalized_name(row["name"])).ratio() >= 0.60:
                    rows.append(dict(row) | {"candidate_source": "название"})
        unique: list[dict] = []
        seen: set[str] = set()
        for row in rows:
            key = str(row["sterbrust_product_id"])
            if key in rejected or key in seen:
                continue
            seen.add(key); unique.append(row)
            if len(unique) >= limit:
                break
        return unique

    def search_candidates(self, case_id: int, search: str, limit: int = 50) -> list[dict]:
        item = self.review_case(case_id)
        if not item: raise KeyError("Карточка проверки не найдена")
        with self._connect() as c, c.cursor() as q:
            pattern = like_contains(search.strip())
            q.execute("""SELECT sterbrust_product_id,name,brand_raw,model_raw,article_raw,category_path,product_url FROM sterbrust_products
                         WHERE active AND (sterbrust_product_id ILIKE %s OR name ILIKE %s OR brand_raw ILIKE %s OR model_raw ILIKE %s OR article_raw ILIKE %s)
                         AND NOT EXISTS (SELECT 1 FROM candidate_rejections cr WHERE cr.source_product_id=%s AND cr.sterbrust_product_id=sterbrust_products.sterbrust_product_id AND cr.evidence_fingerprint=%s)
                         ORDER BY name,sterbrust_product_id LIMIT %s""", (pattern, pattern, pattern, pattern, pattern, item["source_product_id"], item["source_identity_fingerprint"], limit))
            return list(q.fetchall())

    def decide(self, case_id: int, user_id: int, decision_class: str, *, sterbrust_product_id: str | None = None, parent_sterbrust_product_id: str | None = None, comment: str = "", bulk: bool = False) -> int:
        with integrity_as_value_error("Решение не сохранено: данные изменились, обновите карточку"):
            return self._decide(case_id, user_id, decision_class, sterbrust_product_id=sterbrust_product_id,
                                parent_sterbrust_product_id=parent_sterbrust_product_id, comment=comment, bulk=bulk)

    def _decide(self, case_id: int, user_id: int, decision_class: str, *, sterbrust_product_id: str | None, parent_sterbrust_product_id: str | None, comment: str, bulk: bool) -> int:
        comment = comment.strip()
        if decision_class not in FINAL_MANUAL_DECISIONS | {"POSTPONED"}: raise ValueError("Недопустимое решение")
        if decision_class in {"MANUAL_CONFIRMED_NEW", "MANUAL_ACCESSORY"} and not comment: raise ValueError("Для этого решения обязателен комментарий")
        if decision_class == "MANUAL_CONFIRMED" and not sterbrust_product_id: raise ValueError("Выберите товар Sterbrust")
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT * FROM review_cases WHERE id=%s FOR UPDATE", (case_id,)); case = q.fetchone()
            if not case: raise KeyError("Карточка проверки не найдена")
            if bulk and case["lifecycle_status"] == "RESOLVED":
                # Checked under the row lock: a bulk POSTPONED/MARKED_REVIEWED
                # must never supersede a final decision such as MANUAL_CONFIRMED.
                raise CaseAlreadyResolved("Карточка уже решена")
            catalog_id = None
            if sterbrust_product_id:
                q.execute("SELECT catalog_product_id FROM sterbrust_products WHERE sterbrust_product_id=%s AND active", (sterbrust_product_id,)); candidate = q.fetchone()
                if not candidate: raise ValueError("Выбранный товар Sterbrust не существует или неактивен")
                catalog_id = candidate["catalog_product_id"]
            if parent_sterbrust_product_id:
                q.execute("SELECT 1 FROM sterbrust_products WHERE sterbrust_product_id=%s AND active", (parent_sterbrust_product_id,))
                if not q.fetchone(): raise ValueError("Родительский товар Sterbrust не существует или неактивен")
            if decision_class == "MANUAL_CONFIRMED":
                q.execute("SELECT supplier_id,catalog_product_id FROM source_products WHERE id=%s FOR UPDATE", (case["source_product_id"],)); source = q.fetchone()
                if source['catalog_product_id'] is not None and source['catalog_product_id']!=catalog_id:
                    q.execute(f"SELECT {effective_identity_mapping_sql('sp.id','sp.catalog_product_id')} AS accepted FROM source_products sp WHERE sp.id=%s",(case['source_product_id'],))
                    accepted = q.fetchone()['accepted']
                    q.execute(f"SELECT EXISTS (SELECT 1 FROM {link_conflict_sql('sp.id','sp.catalog_product_id')} lk) AS held FROM source_products sp WHERE sp.id=%s",(case['source_product_id'],))
                    # A link that a fresh check contradicts may be corrected here: the operator sees both products.
                    if accepted and not q.fetchone()['held']:raise ValueError('Нельзя создать противоречивое ручное сопоставление')
                    # Explicit new confirmation may replace an ineffective stale
                    # reference after actual supersession; not automatic repair.
                q.execute(f"SELECT sp.id FROM source_products sp WHERE sp.supplier_id=%s AND sp.catalog_product_id=%s AND sp.id<>%s AND {effective_identity_mapping_sql('sp.id','sp.catalog_product_id')} LIMIT 1", (source["supplier_id"], catalog_id, case["source_product_id"]))
                if q.fetchone(): raise ValueError("Небезопасное объединение двух товаров одного поставщика запрещено")
                q.execute("UPDATE source_products SET catalog_product_id=%s,updated_at=now() WHERE id=%s", (catalog_id, case["source_product_id"]))
            q.execute("SELECT id FROM review_decisions WHERE review_case_id=%s ORDER BY created_at DESC,id DESC LIMIT 1", (case_id,)); previous = q.fetchone()
            q.execute("""INSERT INTO review_decisions(review_case_id,source_product_id,user_id,decision_class,sterbrust_product_id,parent_sterbrust_product_id,comment,source_identity_fingerprint,source_identity_snapshot,previous_decision_id)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING id""",
                      (case_id, case["source_product_id"], user_id, decision_class, sterbrust_product_id, parent_sterbrust_product_id, comment or None, case["source_identity_fingerprint"], json.dumps(case["source_identity_snapshot"], ensure_ascii=False, default=str), previous["id"] if previous else None))
            decision_id = q.fetchone()["id"]
            lifecycle = "POSTPONED" if decision_class == "POSTPONED" else "RESOLVED"
            resolved_class = None if decision_class == "POSTPONED" else decision_class
            q.execute("UPDATE review_cases SET lifecycle_status=%s,resolved_decision_class=%s,resolved_at=CASE WHEN %s='RESOLVED' THEN now() ELSE NULL END,postponed_comment=%s,updated_at=now() WHERE id=%s", (lifecycle, resolved_class, lifecycle, comment or None, case_id))
            self._audit(q, user_id, "REVIEW_DECISION_" + decision_class, "review_case", case_id, dict(case), {"lifecycle_status": lifecycle, "decision_class": decision_class, "sterbrust_product_id": sterbrust_product_id, "parent_sterbrust_product_id": parent_sterbrust_product_id}, comment or None)
            return int(decision_id)

    def reject_candidate(self, case_id: int, user_id: int, sterbrust_product_id: str, comment: str) -> int:
        if not comment.strip(): raise ValueError("Для отклонения кандидата обязателен комментарий")
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT * FROM review_cases WHERE id=%s FOR UPDATE", (case_id,)); case = q.fetchone()
            if not case: raise KeyError("Карточка проверки не найдена")
            q.execute("SELECT 1 FROM sterbrust_products WHERE sterbrust_product_id=%s", (sterbrust_product_id,))
            if not q.fetchone(): raise ValueError("Кандидат Sterbrust не найден")
            q.execute("""INSERT INTO candidate_rejections(review_case_id,source_product_id,sterbrust_product_id,user_id,evidence_fingerprint,comment)
                         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""", (case_id, case["source_product_id"], sterbrust_product_id, user_id, case["source_identity_fingerprint"], comment.strip()))
            row = q.fetchone()
            self._audit(q, user_id, "CANDIDATE_REJECTED", "review_case", case_id, None, {"sterbrust_product_id": sterbrust_product_id, "evidence_fingerprint": case["source_identity_fingerprint"]}, comment.strip())
            return int(row["id"]) if row else 0

    def assign(self, case_ids: list[int], user_id: int | None, actor_id: int) -> int:
        with integrity_as_value_error("Исполнитель не найден"), self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("UPDATE review_cases SET assigned_to_user_id=%s,lifecycle_status=CASE WHEN lifecycle_status='OPEN' THEN 'ASSIGNED' ELSE lifecycle_status END,updated_at=now() WHERE id=ANY(%s) AND lifecycle_status<>'RESOLVED'", (user_id, case_ids))
            count = q.rowcount
            self._audit(q, actor_id, "REVIEW_BULK_ASSIGN", "review_case_set", ",".join(map(str, case_ids)), None, {"assigned_to_user_id": user_id, "count": count}, None)
            return count

    def bulk_update(self, case_ids: list[int], action: str, actor_id: int, comment: str = "") -> dict[str, int]:
        """Apply a bulk action; RESOLVED cards are skipped and counted, never overwritten."""
        decision_class = BULK_DECISIONS.get(action)
        if not decision_class: raise ValueError("Недопустимое групповое действие")
        result = {"updated": 0, "skipped_resolved": 0, "failed": 0}
        for case_id in case_ids:
            try:
                self.decide(case_id, actor_id, decision_class, comment=comment, bulk=True)
                result["updated"] += 1
            except CaseAlreadyResolved:
                result["skipped_resolved"] += 1
            except (KeyError, ValueError):
                result["failed"] += 1
        return result


def _memory_scope(cases: list[dict], filters: dict[str, str]) -> list[dict]:
    """Status, supplier, reason and brand filters for the in-memory double."""
    keys = {"status": "lifecycle_status", "supplier": "supplier_code", "decision": "automatic_decision"}
    brand = filters.get("brand", "").lower()
    return [c for c in cases if all(not filters.get(k) or c.get(field) == filters[k] for k, field in keys.items())
            and brand in str(c.get("brand_raw") or "").lower()]


class InMemoryAdminStore:
    """Security/review QA double; never used by the production app factory."""
    def __init__(self, users: list[dict] | None = None, cases: list[dict] | None = None) -> None:
        self._users = deepcopy(users or [])
        self._cases = deepcopy(cases or [])
        self._audit_events: list[dict] = []
        self._decisions: list[dict] = []
        self._rejections: list[dict] = []

    def users_exist(self): return bool(self._users)
    def user_by_username(self, username):
        row = next((u for u in self._users if u["username"] == username.lower()), None)
        return (PostgresAdminStore._user({"is_active":True, **row}), row["password_hash"]) if row else None
    def user_by_id(self, user_id):
        row = next((u for u in self._users if u["id"] == user_id), None)
        return PostgresAdminStore._user({"is_active":True, **row}) if row else None
    def revoke_sessions(self, user_id, actor_id, reason):
        row=next(u for u in self._users if u["id"]==user_id); row["session_version"]=row.get("session_version",1)+1; self.audit(actor_id,"USER_SESSIONS_REVOKED","user",user_id,None,{"session_version":row["session_version"],"reason":reason})
    def touch_login(self, user_id): pass
    def list_users(self): return [{k:v for k,v in u.items() if k != "password_hash"} for u in self._users]
    def create_user(self, username, display_name, password_hash, role, actor_id=None, must_change_password=False):
        uid = max([u["id"] for u in self._users] or [0]) + 1; self._users.append({"id":uid,"username":normalize_username(username),"display_name":display_name,"password_hash":password_hash,"role":role,"is_active":True,"must_change_password":must_change_password}); self.audit(actor_id,"USER_CREATED","user",uid,None,{"role":role}); return uid
    def set_user_active(self, user_id, active, actor_id):
        actor=next((u for u in self._users if u["id"]==actor_id),None)
        if not actor or actor["role"]!="ADMIN" or not actor.get("is_active",True):
            raise PermissionError("Требуются действующие права администратора")
        if user_id == actor_id and not active: raise ValueError("Нельзя отключить собственную учётную запись")
        row=next((u for u in self._users if u["id"]==user_id), None)
        if row is None: raise KeyError("Пользователь не найден")
        if not active and row.get("is_active", True) and row["role"] == "ADMIN" and not any(
                u["id"] != user_id and u["role"] == "ADMIN" and u.get("is_active", True) for u in self._users):
            raise ValueError("Нельзя отключить последнего активного администратора")
        if row.get("is_active", True) and not active: row["session_version"]=row.get("session_version",1)+1
        row["is_active"]=active; self.audit(actor_id,"USER_ACTIVE_CHANGED","user",user_id,None,{"is_active":active})
    def audit(self,user_id,action,entity_type,entity_id,before,after,comment=None,correlation_id=None): self._audit_events.append({"id":len(self._audit_events)+1,"user_id":user_id,"action":action,"entity_type":entity_type,"entity_id":str(entity_id),"before_state":deepcopy(before),"after_state":deepcopy(after),"comment":comment})
    def audit_events(self,limit=200): return list(reversed(self._audit_events[-limit:]))
    def generate_review_cases(self): return {"inserted":0,"unchanged":len(self._cases),"reopened":0}
    def review_counts(self):
        return {"open":sum(c.get("lifecycle_status")!="RESOLVED" for c in self._cases),"resolved":sum(c.get("lifecycle_status")=="RESOLVED" for c in self._cases),"postponed":sum(c.get("lifecycle_status")=="POSTPONED" for c in self._cases),"reopened":sum(c.get("lifecycle_status")=="REOPENED_SOURCE_CHANGED" for c in self._cases),"conflicts":sum(c.get("lifecycle_status")!="RESOLVED" and c.get("automatic_decision")=="CONFLICT" for c in self._cases),"new_candidates":sum(c.get("lifecycle_status")!="RESOLVED" and c.get("automatic_decision")=="SAFE_NEW_PRODUCT_CANDIDATE" for c in self._cases),"by_decision":{}}
    def review_cases(self,*,limit=None,offset=0,**filters): return _memory_scope(self._cases,filters)[offset:None if limit is None else offset+limit]
    def review_page(self,*,page,page_size,**filters):
        rows=self.review_cases(**filters); pages=max(1,(len(rows)+page_size-1)//page_size); page=min(page,pages)
        return {"items":rows[(page-1)*page_size:page*page_size],"total":len(rows),"page":page,"pages":pages,"page_size":page_size}
    def next_review_case(self,case_id,**filters):
        if filters.get("status")=="RESOLVED": return None
        rows=[c["id"] for c in self.review_cases(**filters) if c["id"]==case_id or filters.get("status") or c.get("lifecycle_status") in {"OPEN","ASSIGNED","REOPENED_SOURCE_CHANGED"}]
        at=rows.index(case_id) if case_id in rows else -1
        return next(iter(rows[at+1:]+rows[:max(at,0)]),None)
    def review_case(self,case_id):
        item=next((deepcopy(c) for c in self._cases if c["id"]==case_id),None)
        if item is not None:
            item.setdefault("history",[]); item.setdefault("rejections",[]); item.setdefault("candidates",[])
            proposed=str(item.get("proposed_sterbrust_id") or "")
            item.setdefault("proposed_candidate",next((c for c in item["candidates"] if str(c.get("sterbrust_product_id"))==proposed),item["candidates"][0] if item["candidates"] and not proposed else None))
            item.setdefault("comparison",[])
        return item
    def search_candidates(self,case_id,search,limit=50): return self.review_case(case_id).get("candidates",[])[:limit]
    def decide(self,case_id,user_id,decision_class,**values):
        comment=values.get("comment","").strip()
        if decision_class in {"MANUAL_CONFIRMED_NEW","MANUAL_ACCESSORY"} and not comment: raise ValueError("Для этого решения обязателен комментарий")
        case=next(c for c in self._cases if c["id"]==case_id)
        if values.get("bulk") and case.get("lifecycle_status") == "RESOLVED": raise CaseAlreadyResolved("Карточка уже решена")
        case["lifecycle_status"]="POSTPONED" if decision_class=="POSTPONED" else "RESOLVED"; case["resolved_decision_class"]=None if decision_class=="POSTPONED" else decision_class
        self._decisions.append({"case_id":case_id,"decision_class":decision_class,"comment":comment}); self.audit(user_id,"REVIEW_DECISION_"+decision_class,"review_case",case_id,None,{"decision_class":decision_class},comment or None); return len(self._decisions)
    def reject_candidate(self,case_id,user_id,sterbrust_product_id,comment):
        if not comment.strip(): raise ValueError("Для отклонения кандидата обязателен комментарий")
        case=next(c for c in self._cases if c["id"]==case_id)
        case["candidates"]=[c for c in case.get("candidates",[]) if str(c.get("sterbrust_product_id")) != str(sterbrust_product_id)]
        if str(case.get("proposed_sterbrust_id") or "") == str(sterbrust_product_id): case["proposed_sterbrust_id"]=None
        self._rejections.append({"case_id":case_id,"sterbrust_product_id":sterbrust_product_id,"comment":comment}); self.audit(user_id,"CANDIDATE_REJECTED","review_case",case_id,None,{"sterbrust_product_id":sterbrust_product_id},comment); return len(self._rejections)
    def assign(self,case_ids,user_id,actor_id): return 0
    def bulk_update(self,case_ids,action,actor_id,comment=""):
        if action not in BULK_DECISIONS: raise ValueError("Недопустимое групповое действие")
        result={"updated":0,"skipped_resolved":0,"failed":0}
        for case_id in case_ids:
            try: self.decide(case_id,actor_id,BULK_DECISIONS[action],comment=comment,bulk=True); result["updated"]+=1
            except CaseAlreadyResolved: result["skipped_resolved"]+=1
            except (KeyError,StopIteration,ValueError): result["failed"]+=1
        return result
