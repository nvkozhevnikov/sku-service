"""Operator workflow and restart-safe processing of approved runs."""
from datetime import UTC, datetime
import logging
import os

from .client import Client, UnexpectedMutation, UnisenderError
from .planner import BUSINESS_TIME, INITIAL_START, TARGETS, plan, summarize
from .proof import Proof, index_snapshot
from .secrets import Secrets
from .store import RULES_VERSION, Store

LOGGER = logging.getLogger(__name__)
CANDIDATE = "candidate_requires_fresh_contact_check"


def business_time(value):
    return value.astimezone(BUSINESS_TIME).strftime("%d.%m.%Y, %H:%M:%S")


def preview(snapshot, cutoff, checkpoint):
    decisions = plan(snapshot.rows, INITIAL_START, cutoff)
    stats = summarize(snapshot.rows, decisions)
    stats["window"] = (business_time(INITIAL_START), business_time(cutoff))
    stats["snapshot_at"] = business_time(snapshot.cutoff)
    if checkpoint:
        stats["late_candidates"] = sum(item.outcome == CANDIDATE and item.subscribed_utc < checkpoint
                                      for item in decisions)
    stats["skip_reasons"] = {}
    for item in decisions:
        if item.detail:
            stats["skip_reasons"][item.detail] = stats["skip_reasons"].get(item.detail, 0) + 1
    stats["examples"] = [{
        "email": item.masked_email, "domain": item.domain, "target": item.target,
        "reason": item.detail or item.outcome,
        "subscribed": business_time(item.subscribed_utc) if item.subscribed_utc else None,
    } for item in decisions[:120]]
    return stats, [item for item in decisions if item.outcome == CANDIDATE]


class Service:
    def __init__(self, store, secrets, *, writes_enabled=False, client=Client, clock=None):
        self.store = store
        self.secrets = secrets
        self.writes_enabled = writes_enabled
        self.client = client
        self.clock = clock or (lambda: datetime.now(UTC))

    @classmethod
    def from_env(cls, config, **store_options):
        if config is None or os.environ.get("SKU_UNISENDER_ENABLED") != "YES":
            return None
        return cls(Store(config, **store_options), Secrets(os.environ.get("SKU_UNISENDER_KEY_FILE"),
                                          os.environ.get("SKU_UNISENDER_KEY_VERSION", "1")),
                   writes_enabled=os.environ.get("SKU_UNISENDER_WRITE_ENABLED") == "YES")

    def manage(self, operator, revision, action, key=""):
        with self.store.connect() as db:
            config = self.store.connection(db)
            self.store.require_current(config, revision)
            if action == "connect" and self.store.open_run(db):
                raise UnisenderError("Дождитесь завершения прохода или сверки пакета.")
        if action == "connect":
            try:
                encrypted = self.secrets.encrypt(key)
                self.client(key).check_lists()
            except UnisenderError:
                with self.store.connect() as db:
                    self.store.event(db, operator, "connect_failed")
                raise
            self.store.change_connection(operator, revision, action, encrypted=encrypted, version=self.secrets.version)
        elif action == "check":
            if not config["enabled"]:
                raise UnisenderError("Сначала подключите Unisender.")
            try:
                key, _ = self.secrets.open(config)
                self.client(key).check_lists()
            except UnisenderError:
                self.store.change_connection(operator, revision, action, ok=False)
                raise
            self.store.change_connection(operator, revision, action, ok=True)
        elif action == "disconnect":
            self.store.change_connection(operator, revision, action)
        else:
            raise ValueError("invalid management action")

    def enqueue(self, operator, kind, preview_id=None):
        if kind == "apply" and not self.writes_enabled:
            raise UnisenderError("Запись в Unisender выключена в настройках сервера.")
        self.store.enqueue(operator, kind, preview_id)

    def tick(self):
        # A new session can recover a running row only when its former worker lost the lock.
        with self.store.worker_session() as db:
            if db is None:
                return
            run = self.store.open_run(db)
            if not run or run["state"] == "review":
                return
            try:
                self._process(db, run)
            except UnisenderError as error:
                state = "review" if self.store.pending(db, run["id"]) else "stopped"
                self.store.finish(db, run, state, reason=str(error))
            except Exception:
                # Exception messages can contain provider payloads or database values.
                LOGGER.error("Unisender run %s stopped due to an internal error", run["id"])
                state = "review" if self.store.pending(db, run["id"]) else "stopped"
                self.store.finish(db, run, state, reason="Ошибка исполнения. Обратитесь к администратору.")

    def _process(self, db, run):
        config = self.store.connection(db)
        self.store.require_current(config, run["revision"])
        if not config["enabled"] or run["rules_version"] != RULES_VERSION:
            raise UnisenderError("Подключение или правила распределения изменились.")
        pending = self.store.pending(db, run["id"])
        if not pending and self.clock() >= run["expires_at"]:
            raise UnisenderError("Истекло время прохода. Получите новый предпросмотр.")
        _, proof_key = self.secrets.key_material()
        client = self.client(lambda: self.secrets.open(config)[0])
        self.store.progress(db, run["id"], run["summary"])
        client.check_lists()
        snapshot = client.snapshot()
        if run["kind"] == "preview":
            stats, _ = preview(snapshot, snapshot.cutoff, config["checkpoint"])
            self.store.finish(db, run, "complete", cutoff=snapshot.cutoff, summary=stats)
            return
        proof = Proof(proof_key)
        indexed = index_snapshot(snapshot)
        if pending:
            self._verify(db, client, proof, indexed, pending, pending["receipt"])
        if run["state"] == "reconcile":
            stats, remaining = preview(snapshot, run["cutoff"], config["checkpoint"])
            self.store.finish(db, run, "stopped" if remaining else "complete", cutoff=run["cutoff"], summary=stats,
                              reason="Пакет сверён. Для оставшихся контактов получите новый расчёт." if remaining else None)
            return
        self._apply(db, run, config, client, proof, snapshot, indexed)

    def _verify(self, db, client, proof, indexed, pending, receipt):
        if pending["contradiction"]:
            raise UnisenderError("Unisender сообщил о создании или удалении контактов. Проверьте журнал в кабинете.")
        phones, ips = proof.verify(indexed, receipt, client)
        self.store.verify_batch(db, pending["id"], phones, ips)

    def _require_approval(self, db, run):
        if not self.writes_enabled or self.clock() >= run["expires_at"]:
            raise UnisenderError("Запись выключена или истекли 45 минут подтверждения.")
        operator = db.execute("SELECT 1 FROM app_users WHERE id=%s AND is_active AND role='ADMIN'",
                              (run["operator_id"],)).fetchone()
        if not operator:
            raise UnisenderError("Подтверждение администратора больше не действует.")

    def _apply(self, db, run, config, client, proof, snapshot, indexed):
        trials = self.store.confirmed_targets(db, run["id"])
        while True:
            stats, candidates = preview(snapshot, run["cutoff"], config["checkpoint"])
            self.store.progress(db, run["id"], stats)
            if not candidates:
                self.store.finish(db, run, "complete", cutoff=run["cutoff"], summary=stats)
                return
            self._require_approval(db, run)
            groups = {target: [item.contact_id for item in candidates if item.target == target]
                      for target in sorted(TARGETS)}
            target = next((target for target, group in groups.items() if group and target not in trials), None)
            limit = 1 if target else 20
            if target is None:
                target = max(groups, key=lambda candidate: len(groups[candidate]))
            rows = [indexed[contact_id] for contact_id in groups[target][:limit]]
            details = [client.check_existing(row) for row in rows]
            receipt = proof.make(indexed, target, rows, details)
            self._require_approval(db, run)
            batch_id = self.store.save_batch(db, run["id"], receipt)
            try:
                client.add_memberships(target, rows)
            except UnexpectedMutation:
                self.store.contradiction(db, batch_id)
                raise
            except UnisenderError:
                # The server may have accepted the write. Only fresh reads follow.
                pass
            snapshot = client.snapshot()
            indexed = index_snapshot(snapshot)
            self._verify(db, client, proof, indexed, {"id": batch_id, "contradiction": False}, receipt)
            trials.add(target)
