"""PostgreSQL state shared by the panel and the worker.  Every change of a table goes through this file."""
from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone

from psycopg import errors
from psycopg.types.json import Jsonb

from . import UnisenderError
from .client import ExpectedList
from .keys import HmacKeys
from .matrix import CANCELLABLE, REMOVED, RULES_VERSION, Member, Refusal, Result, Rules

MOSCOW = timezone(timedelta(hours=3), "MSK")
WORKER_LOCK = (19761774, 2)
MAX_ATTEMPTS = 2
REPORT_MONTHS = 12
PAGE = 50
RESOLUTIONS = {"ROWS_DROP": ("accept_rows", "retry"), "MASS_REMOVAL": ("create_refusals", "ignore"), "RESTORED": ("confirmed",)}
# An address, a phone (+… or 8/7 and ten digits) or an IP.  A plain contact ID passes.
PERSONAL_DATA = re.compile(r"\S+@\S+|\+\d[\d\s().-]{8,}|\b[78][\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b|\b\d{1,3}(?:\.\d{1,3}){3}\b")


class Operator:
    """Who acts: the ID and the login of a panel user."""

    def __init__(self, number: int, name: str):
        self.id, self.name = number, name


def clean_reason(raw: str | None) -> str:
    reason = " ".join((raw or "").split())
    if not 3 <= len(reason) <= 500:
        raise UnisenderError("Укажите причину: от 3 до 500 знаков.")
    if PERSONAL_DATA.search(reason):
        raise UnisenderError("Уберите из причины адрес, телефон или IP. Укажите ID контакта.")
    return reason


class Store:
    def __init__(self, connect: Callable, profile: str):
        self.connect, self.profile = connect, profile

    # -- profile, settings, events -----------------------------------------------------------------------------
    def lists(self, db) -> dict[str, ExpectedList]:
        rows = db.execute("SELECT list_id, role, title, title_match FROM unisender.profile_lists WHERE profile=%s", (self.profile,)).fetchall()
        found = {row["role"]: ExpectedList(row["list_id"], row["title"], row["title_match"]) for row in rows}
        if set(found) != {"source", "personal", "business"}:
            raise UnisenderError("Профиль UniSender не настроен: нужны список-источник и два целевых списка.")
        return found

    def account(self, db, *, lock: bool = False) -> dict:
        row = db.execute("SELECT * FROM unisender.accounts WHERE profile=%s" + (" FOR UPDATE" if lock else ""), (self.profile,)).fetchone()
        if row is None:
            raise UnisenderError("Профиль UniSender не найден в базе.")
        return row

    def rules(self, db, account: dict) -> tuple[Rules, str]:
        """The rules and the text that names their version."""
        lists = self.lists(db)
        newest = {row["kind"]: row for row in db.execute(
            "SELECT DISTINCT ON (kind) kind, id, entries FROM unisender.dictionaries ORDER BY kind, id DESC").fetchall()}
        values = {kind: frozenset(newest[kind]["entries"]) for kind in ("public_domains", "role_names", "own_domains")}
        version = (f"{RULES_VERSION}; допуск {account['consent_rule']}; role-based {'да' if account['role_rule'] else 'нет'}; справочники "
                   + "/".join(str(newest[kind]["id"]) for kind in ("public_domains", "role_names", "own_domains")))
        return Rules(lists["source"].id, lists["personal"].id, lists["business"].id, **values,
                     consent_rule=account["consent_rule"], role_rule=account["role_rule"]), version

    def event(self, db, operator: Operator, action: str, reason: str, **details) -> None:
        db.execute("""INSERT INTO unisender.events (profile, operator_id, operator_name, action, reason, details)
            VALUES (%s,%s,%s,%s,%s,%s)""", (self.profile, operator.id, operator.name, action, reason, Jsonb(details)))

    def note(self, operator: Operator, action: str, reason: str, **details) -> None:
        with self.connect() as db:
            self.event(db, operator, action, reason, **details)

    def _current(self, db, revision: int) -> dict:
        account = self.account(db, lock=True)
        if account["revision"] != revision:
            raise UnisenderError("Подключение изменилось. Обновите страницу.")
        return account

    def save_key(self, operator: Operator, revision: int, token: bytes, version: str, reason: str) -> None:
        """Only the key changes.  The registry, the journal, the settings and the first pass stay."""
        with self.connect() as db, db.transaction():
            account = self._current(db, revision)
            self._no_open_run(db)
            db.execute("""UPDATE unisender.accounts SET enabled=true, encrypted_key=%s, key_version=%s, checked_at=now(),
                check_ok=true, revision=revision+1 WHERE profile=%s""", (token, version, self.profile))
            self.event(db, operator, "key_replaced" if account["encrypted_key"] else "connected", reason)

    def reencrypt(self, db, token: bytes, version: str) -> None:
        db.execute("UPDATE unisender.accounts SET encrypted_key=%s, key_version=%s WHERE profile=%s", (token, version, self.profile))

    def save_check(self, operator: Operator, revision: int, ok: bool) -> None:
        with self.connect() as db, db.transaction():
            self._current(db, revision)
            db.execute("UPDATE unisender.accounts SET checked_at=now(), check_ok=%s WHERE profile=%s", (ok, self.profile))
            self.event(db, operator, "check", "Проверка связи: " + ("успешно" if ok else "отказ"))

    def disconnect(self, operator: Operator, revision: int, reason: str) -> None:
        with self.connect() as db, db.transaction():
            self._current(db, revision)
            self._no_open_run(db)
            db.execute("UPDATE unisender.accounts SET enabled=false, revision=revision+1 WHERE profile=%s", (self.profile,))
            self.event(db, operator, "disconnected", reason)

    def save_schedule(self, operator: Operator, enabled: bool, at: time, reason: str) -> None:
        with self.connect() as db, db.transaction():
            before = self.account(db, lock=True)
            db.execute("""UPDATE unisender.accounts SET schedule_enabled=%s, schedule_time=%s,
                schedule_enabled_at=CASE WHEN %s THEN now() END WHERE profile=%s""", (enabled, at, enabled, self.profile))
            self.event(db, operator, "schedule", reason, enabled=enabled, time=at.strftime("%H:%M"),
                       before={"enabled": before["schedule_enabled"], "time": before["schedule_time"].strftime("%H:%M")})

    # -- queue -------------------------------------------------------------------------------------------------
    def open_run(self, db) -> dict | None:
        return db.execute("SELECT * FROM unisender.runs WHERE profile=%s AND state IN ('queued','running')", (self.profile,)).fetchone()

    def _no_open_run(self, db) -> None:
        if self.open_run(db):
            raise UnisenderError("Проход уже стоит в очереди или выполняется. Дождитесь его завершения.")

    def last_complete(self, db) -> dict | None:
        return db.execute("SELECT * FROM unisender.runs WHERE profile=%s AND state='complete' ORDER BY id DESC LIMIT 1", (self.profile,)).fetchone()

    def _enqueue(self, db, trigger: str, *, slot=None, operator_id: int | None = None) -> int:
        account = self.account(db, lock=True)
        if not account["enabled"]:
            raise UnisenderError("Сначала подключите UniSender.")
        self._no_open_run(db)
        if self.open_decision(db, "ROWS_DROP"):
            raise UnisenderError("Выгрузка стала заметно меньше. Сначала примите решение по этому случаю.")
        return db.execute("INSERT INTO unisender.runs (profile, trigger, slot, requested_by, revision) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                          (self.profile, trigger, slot, operator_id, account["revision"])).fetchone()["id"]

    def request_run(self, operator: Operator) -> int:
        try:
            with self.connect() as db, db.transaction():
                number = self._enqueue(db, "manual", operator_id=operator.id)
                self.event(db, operator, "run_requested", "Ручной запуск прохода", run=number)
                return number
        except errors.UniqueViolation:
            raise UnisenderError("Проход уже стоит в очереди.") from None

    def schedule_due(self, db, now: datetime) -> bool:
        """Put the pass of today into the queue once.  A slot earlier than the moment of switching on is skipped."""
        account = self.account(db)
        local = now.astimezone(MOSCOW)
        due = datetime.combine(local.date(), account["schedule_time"], tzinfo=MOSCOW)
        if not (account["enabled"] and account["schedule_enabled"]) or not account["schedule_enabled_at"] <= due <= now:
            return False
        if db.execute("SELECT 1 FROM unisender.runs WHERE profile=%s AND slot=%s", (self.profile, local.date())).fetchone():
            return False
        try:
            with db.transaction():
                self._enqueue(db, "schedule", slot=local.date())
        except (UnisenderError, errors.UniqueViolation):
            return False  # another pass is open or a decision is needed; the next tick tries again
        return True

    @contextmanager
    def worker_session(self):
        # The session lock lives as long as the connection, so a dead worker releases it.
        with self.connect() as db:
            locked = db.execute("SELECT pg_try_advisory_lock(%s,%s) AS locked", WORKER_LOCK).fetchone()["locked"]
            yield db if locked else None

    def worker_seen(self, db) -> None:
        db.execute("UPDATE unisender.accounts SET worker_seen_at=clock_timestamp() WHERE profile=%s", (self.profile,))

    def begin(self, db, run: dict) -> None:
        if run["attempts"] >= MAX_ATTEMPTS:
            raise UnisenderError("Исполнитель дважды прервался на этом проходе. Запустите новый проход и проверьте память сервера.")
        db.execute("UPDATE unisender.runs SET state='running', attempts=attempts+1 WHERE id=%s", (run["id"],))

    def stop(self, db, run: dict, reason: str) -> None:
        db.execute("UPDATE unisender.runs SET state='stopped', reason=%s, finished_at=clock_timestamp() WHERE id=%s", (reason, run["id"]))

    # -- one pass ----------------------------------------------------------------------------------------------
    def verify_hmac(self, db, keys: HmacKeys) -> None:
        """A lost or replaced key would silently lose every refusal, so the work stops."""
        values = keys.check_values()
        stored = {row["version"]: row["check_value"] for row in db.execute("SELECT version, check_value FROM unisender.hmac_versions").fetchall()}
        if any(values.get(version) != value for version, value in stored.items()):
            raise UnisenderError("Ключ отпечатков не тот или в файле нет прежней версии. Верните ключ из резервной копии.")
        for version in values.keys() - stored.keys():
            db.execute("INSERT INTO unisender.hmac_versions (version, check_value) VALUES (%s,%s) ON CONFLICT DO NOTHING", (version, values[version]))

    def registry(self, db) -> list[Refusal]:
        return [Refusal(**row) for row in db.execute("""SELECT id, contact_id, fingerprint, reason, list_id, last_seen
            FROM unisender.refusals WHERE profile=%s AND state='active'""", (self.profile,)).fetchall()]

    def journal(self, db) -> list[Member]:
        return [Member(**row) for row in db.execute("""SELECT id, contact_id, list_id, fingerprint, state
            FROM unisender.memberships WHERE profile=%s""", (self.profile,)).fetchall()]

    def previous_outcomes(self, db) -> dict[int, str]:
        return {row["contact_id"]: row["outcome"] for row in
                db.execute("SELECT contact_id, outcome FROM unisender.outcomes WHERE profile=%s", (self.profile,)).fetchall()}

    def save_pass(self, db, run: dict, account: dict, result: Result, *, seen_at: datetime, upper: datetime, version: str) -> None:
        """Called inside one transaction with the account row locked."""
        baseline = account["baseline_run_id"] is None
        db.execute("UPDATE unisender.refusals SET last_seen=GREATEST(last_seen,%s) WHERE id=ANY(%s)", (seen_at, result.seen_refusals))
        with db.cursor() as cursor:
            with cursor.copy("""COPY unisender.refusals (profile, contact_id, hmac_version, fingerprint, reason, list_id, source, first_seen, last_seen)
                    FROM STDIN""") as copy:
                for contact_id, print_, reason, list_id in result.new_refusals:
                    copy.write_row((self.profile, contact_id, *(print_ or (None, None)), reason, list_id,
                                    "membership" if reason == REMOVED else "snapshot", seen_at, seen_at))
            cursor.execute("""UPDATE unisender.memberships m SET state=c.state,
                    last_seen=CASE WHEN c.state='present' THEN %s ELSE m.last_seen END
                FROM unnest(%s::bigint[], %s::text[]) AS c(id, state) WHERE m.id=c.id""",
                           (seen_at, list(result.member_states), list(result.member_states.values())))
            with cursor.copy("""COPY unisender.memberships (profile, contact_id, list_id, hmac_version, fingerprint, source, first_seen, last_seen)
                    FROM STDIN""") as copy:
                for contact_id, list_id, print_ in result.new_members:
                    copy.write_row((self.profile, contact_id, list_id, *(print_ or (None, None)),
                                    "baseline" if baseline else "external", seen_at, seen_at))
            cursor.execute("DELETE FROM unisender.outcomes WHERE profile=%s", (self.profile,))
            with cursor.copy("""COPY unisender.outcomes (profile, contact_id, run_id, outcome, reason, membership, masked, domain, subscribed, is_new)
                    FROM STDIN""") as copy:
                for item in result.outcomes:
                    copy.write_row((self.profile, item.contact_id, run["id"], item.code, item.reason, list(item.membership),
                                    item.masked, item.domain, item.subscribed, item.is_new))
        if result.mass_removal:
            self.open_new_decision(db, "MASS_REMOVAL", run["id"], result.mass_removal)
        db.execute("""UPDATE unisender.runs SET state='complete', finished_at=clock_timestamp(), snapshot_at=%s, upper_bound=%s,
            rules_version=%s, report=%s, baseline=%s WHERE id=%s""", (seen_at, upper, version, Jsonb(result.report), baseline, run["id"]))
        db.execute("UPDATE unisender.accounts SET reference_rows=%s, baseline_run_id=COALESCE(baseline_run_id,%s) WHERE profile=%s",
                   (result.report["rows"], run["id"], self.profile))
        db.execute("UPDATE unisender.runs SET report=NULL WHERE profile=%s AND report IS NOT NULL AND finished_at < now()-make_interval(months=>%s)",
                   (self.profile, REPORT_MONTHS))

    # -- decisions of the administrator ------------------------------------------------------------------------
    def open_decision(self, db, kind: str) -> dict | None:
        return db.execute("SELECT * FROM unisender.decisions WHERE profile=%s AND kind=%s AND resolved_at IS NULL", (self.profile, kind)).fetchone()

    def open_new_decision(self, db, kind: str, run_id: int | None, details: dict) -> None:
        db.execute("INSERT INTO unisender.decisions (profile, kind, run_id, details) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (self.profile, kind, run_id, Jsonb(details)))

    def resolve(self, operator: Operator, decision_id: int, choice: str, reason: str) -> None:
        with self.connect() as db, db.transaction():
            self.account(db, lock=True)
            row = db.execute("SELECT * FROM unisender.decisions WHERE id=%s AND profile=%s AND resolved_at IS NULL FOR UPDATE",
                             (decision_id, self.profile)).fetchone()
            if row is None:
                raise UnisenderError("Это решение уже принято. Обновите страницу.")
            if choice not in RESOLUTIONS[row["kind"]]:
                raise UnisenderError("Выберите одно из предложенных решений.")
            if choice == "accept_rows":
                db.execute("UPDATE unisender.accounts SET reference_rows=%s WHERE profile=%s", (row["details"]["rows"], self.profile))
            elif choice == "create_refusals":
                db.execute("""INSERT INTO unisender.refusals (profile, contact_id, hmac_version, fingerprint, reason, source, first_seen, last_seen)
                    SELECT DISTINCT profile, contact_id, hmac_version, fingerprint, 'REMOVED', 'membership', now(), now()
                    FROM unisender.memberships WHERE profile=%s AND state='pending' ON CONFLICT DO NOTHING""", (self.profile,))
                db.execute("UPDATE unisender.memberships SET state='removed' WHERE profile=%s AND state='pending'", (self.profile,))
            elif choice == "ignore":
                db.execute("UPDATE unisender.memberships SET state='closed' WHERE profile=%s AND state='pending'", (self.profile,))
            elif choice == "confirmed":
                last = self.last_complete(db)
                if not last or last["requested_at"] < row["opened_at"]:
                    raise UnisenderError("Сначала выполните новый проход. Затем подтвердите восстановление.")
            db.execute("""UPDATE unisender.decisions SET resolved_at=clock_timestamp(), resolved_by=%s, resolution=%s, resolution_reason=%s
                WHERE id=%s""", (operator.id, choice, reason, decision_id))
            self.event(db, operator, "decision", reason, kind=row["kind"], choice=choice, decision=decision_id)

    def cancel_refusal(self, operator: Operator, refusal_id: int, reason: str) -> None:
        with self.connect() as db, db.transaction():
            self.account(db, lock=True)
            row = db.execute("SELECT * FROM unisender.refusals WHERE id=%s AND profile=%s AND state='active' FOR UPDATE",
                             (refusal_id, self.profile)).fetchone()
            if row is None:
                raise UnisenderError("Запрет не найден или уже отменён. Обновите страницу.")
            if row["reason"] not in CANCELLABLE:
                raise UnisenderError("Отписку и блокировку провайдера отменить нельзя.")
            last = self.last_complete(db)
            if row["reason"] != REMOVED and last and row["last_seen"] >= last["snapshot_at"]:
                raise UnisenderError("UniSender всё ещё показывает эту причину. Запрет можно отменить после прохода, который её уже не увидит.")
            db.execute("""UPDATE unisender.refusals SET state='cancelled', cancelled_by=%s, cancelled_at=clock_timestamp(), cancel_reason=%s
                WHERE id=%s""", (operator.id, reason, refusal_id))
            if row["reason"] == REMOVED:
                db.execute("UPDATE unisender.memberships SET state='closed' WHERE profile=%s AND contact_id=%s AND state='removed'",
                           (self.profile, row["contact_id"]))
            self.event(db, operator, "refusal_cancelled", reason, refusal=refusal_id, contact=row["contact_id"], kind=row["reason"])

    def find_refusals(self, contact_id: int | None, fingerprints: tuple[str, ...]) -> list[dict]:
        with self.connect() as db:
            return db.execute("""SELECT id, contact_id, reason, list_id, state, first_seen, last_seen, cancelled_at, cancel_reason
                FROM unisender.refusals WHERE profile=%s AND (contact_id=%s OR fingerprint=ANY(%s)) ORDER BY id DESC LIMIT 100""",
                              (self.profile, contact_id, list(fingerprints))).fetchall()

    # -- page --------------------------------------------------------------------------------------------------
    def view(self, *, outcome: str = "", member: int | None = None, page: int = 1) -> dict:
        with self.connect() as db:
            account = self.account(db)
            _, rules_version = self.rules(db, account)
            account.pop("encrypted_key")
            where, values = "profile=%s", [self.profile]
            if outcome:
                where, values = where + " AND outcome=%s", [*values, outcome]
            if member is not None:
                where, values = where + (" AND %s=ANY(membership)" if member else " AND membership='{}' AND %s=0"), [*values, member]
            return {
                "profile": self.profile, "account": account, "lists": self.lists(db), "rules_version": rules_version,
                "path": db.execute("SELECT path FROM unisender.profiles WHERE code=%s", (self.profile,)).fetchone()["path"],
                "open_run": self.open_run(db), "last": self.last_complete(db),
                "decisions": db.execute("SELECT * FROM unisender.decisions WHERE profile=%s AND resolved_at IS NULL ORDER BY id", (self.profile,)).fetchall(),
                "history": db.execute("SELECT * FROM unisender.runs WHERE profile=%s ORDER BY id DESC LIMIT 15", (self.profile,)).fetchall(),
                "events": db.execute("SELECT * FROM unisender.events WHERE profile=%s ORDER BY id DESC LIMIT 20", (self.profile,)).fetchall(),
                "total": db.execute(f"SELECT count(*) AS n FROM unisender.outcomes WHERE {where}", values).fetchone()["n"],
                "rows": db.execute(f"SELECT * FROM unisender.outcomes WHERE {where} ORDER BY outcome, contact_id LIMIT %s OFFSET %s",
                                   [*values, PAGE, (page - 1) * PAGE]).fetchall(),
            }
