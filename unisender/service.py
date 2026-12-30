"""One pass from the export to the report, and the actions of the panel."""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from functools import partial
from pathlib import Path

from . import UnisenderError
from .client import Client
from .keys import HmacKeys, MasterKey
from .matrix import evaluate
from .snapshot import address_key
from .store import MOSCOW, Operator, Store, clean_reason

LOGGER = logging.getLogger("unisender")
BOUNDARY_GAP = timedelta(minutes=5)
NO_PASS_ALERT, WORKER_SILENT = timedelta(hours=26), timedelta(minutes=5)


def enabled() -> bool:
    return os.environ.get("SKU_UNISENDER_ENABLED") == "YES"


class Marker:
    """The number of the last pass outside the database: it shows that the database came back from an old copy."""

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None

    def read(self) -> int | None:
        try:
            return int(json.loads(self.path.read_text(encoding="utf-8"))["last_pass"]) if self.path else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def write(self, number: int) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            draft = self.path.with_suffix(".new")
            draft.write_text(json.dumps({"last_pass": number}), encoding="utf-8")
            os.replace(draft, self.path)
        except OSError as error:
            # The next tick finds no marker and asks the administrator.
            LOGGER.error("unisender_marker_not_written error=%s", type(error).__name__)


class Service:
    def __init__(self, store: Store, master: MasterKey, hmac_keys: HmacKeys, marker: Marker, *, client=Client,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), sleep: Callable[[float], None] | None = None):
        self.store, self.master, self.hmac, self.marker = store, master, hmac_keys, marker
        self.client, self.clock = client, clock
        if sleep is None:
            from time import sleep
        self.sleep = sleep

    @classmethod
    def from_env(cls, config, connection_factory) -> "Service":
        from psycopg.rows import dict_row
        profile = os.environ.get("SKU_UNISENDER_PROFILE", "")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", profile):
            raise UnisenderError("Задайте профиль в SKU_UNISENDER_PROFILE.")
        env = os.environ.get
        master = MasterKey(env("SKU_UNISENDER_KEY_FILE"), env("SKU_UNISENDER_KEY_VERSION", "1"),
                           env("SKU_UNISENDER_PREVIOUS_KEY_FILE"), env("SKU_UNISENDER_PREVIOUS_KEY_VERSION", ""))
        return cls(Store(partial(connection_factory, config, autocommit=True, row_factory=dict_row), profile), master,
                   HmacKeys(env("SKU_UNISENDER_HMAC_FILE"), master), Marker(env("SKU_UNISENDER_MARKER_FILE")))

    # -- panel -------------------------------------------------------------------------------------------------
    def connect(self, operator: Operator, revision: int, api_key: str, reason: str) -> None:
        reason = clean_reason(reason)
        with self.store.connect() as db:
            lists = tuple(self.store.lists(db).values())
            self.store.verify_hmac(db, self.hmac)
        try:
            token = self.master.encrypt(api_key)
            self.client(api_key, wait=self.sleep).check_lists(lists)
        except UnisenderError as error:
            self.store.note(operator, "connect_refused", reason, error=str(error))
            raise
        self.store.save_key(operator, revision, token, self.master.version, reason)

    def check(self, operator: Operator, revision: int) -> None:
        with self.store.connect() as db:
            account, lists = self.store.account(db), tuple(self.store.lists(db).values())
        if not account["enabled"]:
            raise UnisenderError("Сначала подключите UniSender.")
        try:
            self._client(account).check_lists(lists)
        except UnisenderError:
            self.store.save_check(operator, revision, False)
            raise
        self.store.save_check(operator, revision, True)

    def disconnect(self, operator: Operator, revision: int, reason: str) -> None:
        self.store.disconnect(operator, revision, clean_reason(reason))

    def schedule(self, operator: Operator, enabled: bool, at: str, reason: str) -> None:
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", at or ""):
            raise UnisenderError("Укажите время в виде ЧЧ:ММ.")
        self.store.save_schedule(operator, enabled, time.fromisoformat(at), clean_reason(reason))

    def resolve(self, operator: Operator, decision_id: int, choice: str, reason: str) -> None:
        self.store.resolve(operator, decision_id, choice, clean_reason(reason))

    def cancel_refusal(self, operator: Operator, refusal_id: int, reason: str) -> None:
        self.store.cancel_refusal(operator, refusal_id, clean_reason(reason))

    def find_refusals(self, query: str) -> list[dict]:
        query = (query or "").strip()
        if query.isascii() and query.isdigit() and len(query) <= 18:
            return self.store.find_refusals(int(query), ())
        key = address_key(query)
        if key is None:
            raise UnisenderError("Введите ID контакта или полный адрес.")
        return self.store.find_refusals(None, tuple(value for _, value in self.hmac.fingerprints(key[0])))

    def view(self, **filters) -> dict:
        view = self.store.view(**filters)
        view["alerts"] = alerts(view, self.clock())
        view["next_pass"] = next_pass(view["account"], self.clock())
        return view

    # -- worker ------------------------------------------------------------------------------------------------
    def _client(self, account: dict, wait=None):
        return self.client(self.master.decrypt(account["encrypted_key"], account["key_version"]), wait=wait or self.sleep, clock=self.clock)

    def rotate_master_key(self) -> None:
        """Re-encrypt the stored API key with the current master key.  Nothing else changes."""
        with self.store.connect() as db, db.transaction():
            account = self.store.account(db, lock=True)
            if account["encrypted_key"] and account["key_version"] != self.master.version:
                api_key = self.master.decrypt(account["encrypted_key"], account["key_version"])
                self.store.reencrypt(db, self.master.encrypt(api_key), self.master.version)
                LOGGER.info("unisender_master_key_rotated")

    def tick(self) -> None:
        with self.store.worker_session() as db:
            if db is None:
                return
            self.store.worker_seen(db)
            self._check_restore(db)
            self.store.schedule_due(db, self.clock())
            run = self.store.open_run(db)
            if run is None:
                return
            try:
                self.store.begin(db, run)
                self._pass(db, run)
            except UnisenderError as error:
                self.store.stop(db, run, str(error))
                LOGGER.warning("unisender_pass_stopped run=%s", run["id"])
            except Exception as error:  # noqa: BLE001 - the text of the error may hold provider data or database values
                self.store.stop(db, run, "Внутренняя ошибка. Тип ошибки записан в журнал сервиса.")
                LOGGER.error("unisender_pass_failed run=%s error=%s", run["id"], type(error).__name__)

    def _check_restore(self, db) -> None:
        last, marked = self.store.last_complete(db), self.marker.read()
        number = last["id"] if last else 0
        if (number and marked is None) or (marked or 0) > number:
            if not self.store.open_decision(db, "RESTORED"):
                self.store.open_new_decision(db, "RESTORED", None, {"database": number, "marker": marked})

    def _pass(self, db, run: dict) -> None:
        account = self.store.account(db)
        if not account["enabled"] or account["revision"] != run["revision"]:
            raise UnisenderError("Подключение изменилось после постановки в очередь. Запустите новый проход.")
        self.store.verify_hmac(db, self.hmac)

        def wait(seconds: float) -> None:
            self.store.worker_seen(db)
            self.sleep(seconds)

        client = self._client(account, wait)
        client.check_lists(tuple(self.store.lists(db).values()))
        snapshot = client.snapshot()
        rows, seen_at = len(snapshot.contacts), snapshot.requested_at
        with db.transaction():
            # Everything from here is read and written under one lock, so an action of the administrator is never lost.
            account = self.store.account(db, lock=True)
            if not account["enabled"] or account["revision"] != run["revision"]:
                raise UnisenderError("Подключение изменилось во время прохода. Запустите новый проход.")
            short = bool(account["reference_rows"]) and rows * 10 < account["reference_rows"] * 9
            if short:
                self.store.open_new_decision(db, "ROWS_DROP", run["id"], {"rows": rows, "reference": account["reference_rows"]})
            else:
                rules, version = self.store.rules(db, account)
                upper = seen_at - BOUNDARY_GAP
                result = evaluate(snapshot, rules, self.store.registry(db), self.store.journal(db), upper=upper,
                                  fingerprints=self.hmac.fingerprints, previous=self.store.previous_outcomes(db),
                                  decision_open=self.store.open_decision(db, "MASS_REMOVAL") is not None)
                self.store.save_pass(db, run, account, result, seen_at=seen_at, upper=upper, version=version)
        if short:
            raise UnisenderError("Выгрузка меньше 90% прошлой. Результат не записан, нужно решение администратора.")
        self.marker.write(run["id"])
        LOGGER.info("unisender_pass_complete run=%s rows=%s", run["id"], rows)


def next_pass(account: dict, now: datetime) -> datetime | None:
    if not (account["enabled"] and account["schedule_enabled"]):
        return None
    due = datetime.combine(now.astimezone(MOSCOW).date(), account["schedule_time"], tzinfo=MOSCOW)
    return due if due > now else due + timedelta(days=1)


def alerts(view: dict, now: datetime) -> list[str]:
    account, last, found = view["account"], view["last"], []
    if account["schedule_enabled"]:  # correction 10
        since = max(filter(None, (account["schedule_enabled_at"], last and last["finished_at"])))
        if now - since > NO_PASS_ALERT:
            found.append("Нет успешного прохода больше 26 часов.")
    if account["enabled"] and (account["worker_seen_at"] is None or now - account["worker_seen_at"] > WORKER_SILENT):
        found.append("Исполнитель UniSender не отвечает. Проходы не выполняются.")
    if last and last["report"] and last["report"]["new_review"]:
        found.append(f"Новые случаи для проверки человеком: {last['report']['new_review']}.")
    return found
