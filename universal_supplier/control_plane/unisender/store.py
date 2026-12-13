"""PostgreSQL state shared by the authenticated panel and the worker."""
from contextlib import contextmanager
from functools import partial

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from universal_supplier.partner_pilot import connect_postgres

from .client import UnisenderError

RULES_VERSION = "2026-12-04.1"
OPEN = ("queued", "running", "reconcile", "review")


class Store:
    def __init__(self, config, *, connect=None, connection_factory=connect_postgres):
        self.connect = connect or partial(connection_factory, config, autocommit=True, row_factory=dict_row)

    @staticmethod
    def connection(db, *, lock=False):
        sql = "SELECT * FROM unisender_connection WHERE id=1"
        return db.execute(sql + (" FOR UPDATE" if lock else "")).fetchone()

    @staticmethod
    def open_run(db):
        return db.execute("SELECT * FROM unisender_runs WHERE state=ANY(%s)", (list(OPEN),)).fetchone()

    @staticmethod
    def last_preview(db, revision):
        return db.execute("""SELECT p.id, p.cutoff, p.summary,
              NOT EXISTS (SELECT 1 FROM unisender_runs a WHERE a.preview_id=p.id) AS unused
            FROM unisender_runs p WHERE p.kind='preview' AND p.state='complete'
              AND p.revision=%s ORDER BY p.id DESC LIMIT 1""",
                          (revision,)).fetchone()

    @staticmethod
    def event(db, operator, action, run_id=None):
        db.execute("INSERT INTO unisender_events (operator_id, action, run_id) VALUES (%s,%s,%s)",
                   (operator, action, run_id))

    def view(self):
        with self.connect() as db:
            config = db.execute("""SELECT enabled, checked_at, check_ok, checkpoint, revision
                FROM unisender_connection WHERE id=1""").fetchone()
            history = db.execute("""SELECT r.id, r.kind, r.state, r.requested_at, r.finished_at,
                r.reason, r.summary, r.operator_id, COALESCE(b.confirmed,0) AS confirmed,
                COALESCE(b.phoned,0) AS phoned, COALESCE(b.ip_changes,0) AS ip_changes
                FROM unisender_runs r
                LEFT JOIN LATERAL (
                  SELECT sum(contact_count) AS confirmed, sum(phone_count) AS phoned,
                      sum(ip_changes) AS ip_changes
                  FROM unisender_batches WHERE run_id=r.id AND state='verified'
                ) b ON true
                ORDER BY r.id DESC LIMIT 15""").fetchall()
            active = self.open_run(db)
            pending = self.pending(db, active["id"]) if active else None
            batch = {k: pending[k] for k in ("target", "contact_count", "created_at", "contradiction")} if pending else None
            return {"connection": config, "preview": self.last_preview(db, config["revision"]),
                    "history": history, "active": active, "pending": batch}

    def change_connection(self, operator, expected_revision, action, *, encrypted=None, version=None, ok=None):
        with self.connect() as db, db.transaction():
            self.require_current(self.connection(db, lock=True), expected_revision)
            if action == "check":
                db.execute("UPDATE unisender_connection SET checked_at=now(), check_ok=%s WHERE id=1", (ok,))
            else:
                if self.open_run(db):
                    raise UnisenderError("Дождитесь завершения прохода или сверки пакета.")
                if action == "disconnect":
                    db.execute("UPDATE unisender_connection SET enabled=false, revision=revision+1 WHERE id=1")
                elif action == "connect":
                    db.execute("""UPDATE unisender_connection SET enabled=true, encrypted_key=%s, key_version=%s,
                        checked_at=now(), check_ok=true, checkpoint=NULL, revision=revision+1 WHERE id=1""",
                               (encrypted, version))
                else:
                    raise ValueError("invalid connection action")
            self.event(db, operator, "check_failed" if action == "check" and not ok else action)

    @staticmethod
    def require_current(config, revision):
        if config["revision"] != revision:
            raise UnisenderError("Подключение изменилось. Обновите страницу.")

    def enqueue(self, operator, kind, preview_id=None):
        with self.connect() as db, db.transaction():
            config = self.connection(db, lock=True)
            if not config["enabled"]:
                raise UnisenderError("Сначала подключите Unisender.")
            if self.open_run(db):
                raise UnisenderError("Предыдущий проход ещё выполняется или ожидает сверки.")
            cutoff = None
            if kind == "apply":
                preview = self.last_preview(db, config["revision"])
                if (not preview or preview["id"] != preview_id or not preview["unused"] or
                        not sum(preview["summary"].get("proposed_by_target", {}).values())):
                    raise UnisenderError("Нужен актуальный предпросмотр с кандидатами.")
                cutoff = preview["cutoff"]
            row = db.execute("""INSERT INTO unisender_runs
                (revision, operator_id, kind, state, expires_at, cutoff, rules_version, preview_id)
                VALUES (%s,%s,%s,'queued',now()+interval '45 minutes',%s,%s,%s) RETURNING id""",
                             (config["revision"], operator, kind, cutoff, RULES_VERSION, preview_id)).fetchone()
            self.event(db, operator, "approve" if kind == "apply" else "preview", row["id"])

    def enqueue_reconciliation(self, operator, run_id):
        with self.connect() as db, db.transaction():
            self.connection(db, lock=True)
            run = self.open_run(db)
            pending = self.pending(db, run_id)
            if not run or run["id"] != run_id or run["state"] != "review" or not pending:
                raise UnisenderError("Пакет для сверки уже обработан или недоступен.")
            if pending["contradiction"]:
                raise UnisenderError("Unisender сообщил об изменении состава базы. Нужна проверка в кабинете.")
            db.execute("UPDATE unisender_runs SET state='reconcile', reason=NULL WHERE id=%s", (run_id,))
            self.event(db, operator, "reconcile", run_id)

    @contextmanager
    def worker_session(self):
        # Session lock survives commits between the receipt and external I/O.
        # Closing the connection at exit releases it, including on worker failure.
        with self.connect() as db:
            locked = db.execute("SELECT pg_try_advisory_lock(%s,%s) AS locked", (19761774, 2)).fetchone()["locked"]
            yield db if locked else None

    @staticmethod
    def pending(db, run_id):
        return db.execute("SELECT * FROM unisender_batches WHERE run_id=%s AND state='pending'", (run_id,)).fetchone()

    @staticmethod
    def confirmed_targets(db, run_id):
        return {str(row["target"]) for row in db.execute(
            "SELECT DISTINCT target FROM unisender_batches WHERE run_id=%s AND state='verified'", (run_id,))}

    @staticmethod
    def save_batch(db, run_id, receipt):
        return db.execute("""INSERT INTO unisender_batches (run_id,target,contact_count,receipt)
            VALUES (%s,%s,%s,%s) RETURNING id""",
                          (run_id, int(receipt["target"]), len(receipt["contacts"]), Jsonb(receipt))).fetchone()["id"]

    @staticmethod
    def verify_batch(db, batch_id, phones, ips):
        db.execute("""UPDATE unisender_batches SET state='verified',verified_at=now(),phone_count=%s,ip_changes=%s
            WHERE id=%s AND state='pending'""", (phones, ips, batch_id))

    @staticmethod
    def contradiction(db, batch_id):
        db.execute("UPDATE unisender_batches SET contradiction=true WHERE id=%s", (batch_id,))

    @staticmethod
    def progress(db, run_id, summary):
        db.execute("""UPDATE unisender_runs SET
            state=CASE WHEN state='queued' THEN 'running' ELSE state END, summary=%s
            WHERE id=%s""", (Jsonb(summary), run_id))

    @staticmethod
    def finish(db, run, state, *, reason=None, cutoff=None, summary=None):
        with db.transaction():
            db.execute("""UPDATE unisender_runs SET state=%s, reason=%s, finished_at=now(),
                cutoff=COALESCE(%s,cutoff), summary=COALESCE(%s,summary) WHERE id=%s""",
                       (state, reason, cutoff, Jsonb(summary) if summary is not None else None, run["id"]))
            if state == "complete" and run["kind"] == "apply":
                db.execute("""UPDATE unisender_connection SET checkpoint=GREATEST(checkpoint,%s)
                    WHERE id=1 AND revision=%s""", (cutoff, run["revision"]))
