"""UniSender lists on a real scratch PostgreSQL (CI postgres job only).  Numbers in the names: spec V5 §18."""
import logging
import re
import threading
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from tests.test_kami_lifecycle_db import DB, scratch_config
from tests.test_session_revocation_heartbeats import SECRET, csrf, login, users
from tests.unisender_support import API_KEY, BUSINESS, FILE_URL, IP, NOW, PERSONAL, PHONE, SOURCE, FakeUnisender, row
from unisender import UnisenderError
from unisender.client import Client
from unisender.keys import HmacKeys, MasterKey
from unisender.service import Marker, Service
from unisender.store import Operator, Store

ADMIN = Operator(1, "admin1")
WHY = "проверка в тесте"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/040_unisender.sql"


def private(path, content):
    path.touch(mode=0o600)
    path.write_bytes(content)
    return str(path)


def hmac_line(version, byte):
    return f"{version}:{b64encode(byte * 32).decode()}\n".encode()


class World:
    def __init__(self, tmp_path):
        import os
        if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
            pytest.skip("Explicit scratch DB opt-in required; never use RC")
        self.config, self.tmp, self.profile = scratch_config(), tmp_path, "qa_" + uuid4().hex[:12]
        self.connect = partial(psycopg.connect, **self.config.kwargs(), autocommit=True, row_factory=dict_row)
        with self.connect() as db:
            db.execute("DELETE FROM unisender.hmac_versions v WHERE NOT EXISTS (SELECT 1 FROM unisender.refusals r WHERE r.hmac_version=v.version) "
                       "AND NOT EXISTS (SELECT 1 FROM unisender.memberships m WHERE m.hmac_version=v.version)")
            db.execute("INSERT INTO unisender.profiles (code) VALUES (%s)", (self.profile,))
            for number, role, title, match in ((SOURCE, "source", "основная база", "prefix"), (PERSONAL, "personal", "физические лица", "exact"),
                                               (BUSINESS, "business", "юридические лица", "exact")):
                db.execute("INSERT INTO unisender.profile_lists VALUES (%s,%s,%s,%s,%s)", (self.profile, number, role, title, match))
            db.execute("INSERT INTO unisender.accounts (profile) VALUES (%s)", (self.profile,))
        self.now, self.fake = NOW, FakeUnisender()
        self.master_file = private(tmp_path / "master", Fernet.generate_key())
        self.hmac_file = private(tmp_path / "hmac", hmac_line("1", b"a"))
        self.marker = tmp_path / "state" / "last-pass.json"
        self.service = self.make()

    def make(self, master=None):
        """A new process: nothing is shared with the previous service but the files and the database."""
        master = master or MasterKey(self.master_file, "1")
        return Service(Store(self.connect, self.profile), master, HmacKeys(self.hmac_file, master), Marker(str(self.marker)),
                       client=lambda key, **options: Client(key, opener=self.fake, **options), clock=lambda: self.now, sleep=self.fake.waits.append)

    def cleanup(self):
        with self.connect() as db:
            db.execute("UPDATE unisender.accounts SET baseline_run_id=NULL WHERE profile=%s", (self.profile,))
            for table in ("events", "outcomes", "decisions", "memberships", "refusals", "runs", "accounts", "profile_lists"):
                db.execute(f"DELETE FROM unisender.{table} WHERE profile=%s", (self.profile,))
            db.execute("DELETE FROM unisender.profiles WHERE code=%s", (self.profile,))
            db.execute("DELETE FROM unisender.hmac_versions v WHERE NOT EXISTS (SELECT 1 FROM unisender.refusals r WHERE r.hmac_version=v.version) "
                       "AND NOT EXISTS (SELECT 1 FROM unisender.memberships m WHERE m.hmac_version=v.version)")

    def q(self, sql, *args):
        with self.connect() as db:
            return db.execute(sql, args).fetchall()

    def table(self, name, columns="*"):
        return self.q(f"SELECT {columns} FROM unisender.{name} WHERE profile=%s ORDER BY 1", self.profile)

    def account(self): return self.table("accounts")[0]

    def connected(self, *rows):
        self.fake.rows = list(rows)
        self.service.connect(ADMIN, self.account()["revision"], API_KEY, WHY)
        return self

    def go(self, *rows, later=timedelta(days=1)):
        """One more manual pass a day later."""
        if rows:
            self.fake.rows = list(rows)
        self.now += later
        self.service.store.request_run(ADMIN)
        self.service.tick()
        return self.table("runs")[-1]

    def codes(self): return {item["contact_id"]: item["outcome"] for item in self.table("outcomes", "contact_id, outcome")}

    def active(self): return {(item["contact_id"], item["reason"], item["list_id"]) for item in self.table("refusals") if item["state"] == "active"}

    def refusal(self, contact): return next(item["id"] for item in self.table("refusals") if item["contact_id"] == contact and item["state"] == "active")

    def decision(self): return next(iter(self.service.view()["decisions"]), None)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.cleanup()


def person(number, *lists, **changes):
    return row(number, f"person{number}@gmail.com", (SOURCE, *lists), **changes)


def test_37_first_pass_fills_the_registry_and_the_journal(world):
    world.connected(person(1), person(2, PERSONAL), row(3, "old@gmail.com", (PERSONAL,), when="2026-02-01 00:00:00"),
                    row(4, "gone@gmail.com", (77,), email_status="unsubscribed"))
    assert world.service.view()["account"]["baseline_run_id"] is None and world.active() == set()
    done = world.go()
    assert (done["state"], done["baseline"]) == ("complete", True) and world.account()["baseline_run_id"] == done["id"]
    assert world.active() == {(4, "UNSUBSCRIBED_ALL", None)}
    assert {(m["contact_id"], m["list_id"], m["source"]) for m in world.table("memberships")} == {(2, PERSONAL, "baseline"), (3, PERSONAL, "baseline")}
    assert world.codes() == {1: "CANDIDATE_911", 2: "NOOP"}
    world.go(person(1), person(2, PERSONAL), person(5, PERSONAL), row(3, "old@gmail.com", (PERSONAL,), when="2026-02-01 00:00:00"), row(4, "gone@gmail.com", (77,)))
    assert {(m["contact_id"], m["source"]) for m in world.table("memberships")} == {(2, "baseline"), (3, "baseline"), (5, "external")}
    assert world.active() == {(4, "UNSUBSCRIBED_ALL", None)}  # the status disappeared, the refusal stays


def test_11_disabled_contact_comes_back_only_after_the_administrator(world):
    world.connected(person(1, contact_status="disabled")).go()
    assert world.codes() == {1: "SUPPRESSED_MANUAL"}
    with pytest.raises(UnisenderError, match="всё ещё показывает"):
        world.service.cancel_refusal(ADMIN, world.refusal(1), WHY)
    world.go(person(1))
    assert world.codes() == {1: "SUPPRESSED_MANUAL"}
    world.service.cancel_refusal(ADMIN, world.refusal(1), WHY)
    world.go()
    assert world.codes() == {1: "CANDIDATE_911"} and world.active() == set()


def test_12_removed_from_the_target_and_cancelled_once(world):  # correction 1
    world.connected(person(1, PERSONAL)).go()
    world.go(person(1))
    assert world.codes() == {1: "SUPPRESSED_MANUAL"} and world.active() == {(1, "REMOVED", None)}
    world.go()
    assert len(world.table("refusals")) == 1
    world.service.cancel_refusal(ADMIN, world.refusal(1), WHY)
    assert world.table("memberships")[0]["state"] == "closed"
    for _ in range(2):  # the refusal does not come back
        world.go()
        assert world.codes() == {1: "CANDIDATE_911"} and world.active() == set()
    # A new membership and a new removal are a new event.
    world.go(person(1, PERSONAL))
    world.go(person(1))
    assert world.active() == {(1, "REMOVED", None)}


def test_complaint_can_be_cancelled_but_an_opt_out_and_a_block_cannot(world):  # correction 3
    world.connected(person(1, email_availability="spam_folder"), person(2, email_status="blocked"), person(3, email_status="unsubscribed")).go()
    world.go(person(1), person(2), person(3, email_confirm_time=""))
    assert world.codes() == {1: "SUPPRESSED_COMPLAINT", 2: "SUPPRESSED_BLOCK", 3: "SUPPRESSED_GLOBAL"}
    for contact in (2, 3):
        with pytest.raises(UnisenderError, match="отменить нельзя"):
            world.service.cancel_refusal(ADMIN, world.refusal(contact), WHY)
        with pytest.raises(psycopg.errors.CheckViolation):
            world.q("UPDATE unisender.refusals SET state='cancelled', cancelled_at=now(), cancel_reason='x' WHERE id=%s RETURNING id", world.refusal(contact))
    world.service.cancel_refusal(ADMIN, world.refusal(1), WHY)
    world.go()
    assert world.codes()[1] == "CANDIDATE_911"


@pytest.mark.parametrize("choice, after, refused", [("create_refusals", "SUPPRESSED_MANUAL", 6), ("ignore", "CANDIDATE_911", 0)])
def test_13_mass_removal_waits_for_the_administrator(world, choice, after, refused):  # correction 7
    world.connected(*(person(n, PERSONAL) for n in range(1, 21))).go()
    changed = [person(n) if n <= 6 else person(n, PERSONAL) for n in range(1, 21)]
    assert world.go(*changed)["state"] == "complete"
    assert world.active() == set() and world.decision()["kind"] == "MASS_REMOVAL"
    world.go()
    assert world.active() == set() and [world.codes()[n] for n in (1, 6, 7)] == ["HOLD_DECISION", "HOLD_DECISION", "NOOP"]
    world.service.resolve(ADMIN, world.decision()["id"], choice, WHY)
    assert world.decision() is None and len(world.active()) == refused
    world.go()
    assert world.codes()[1] == after and world.codes()[7] == "NOOP" and len(world.active()) == refused


def test_20_deleted_member_returns_under_another_id(world):  # correction 2
    world.connected(person(1, PERSONAL), person(2)).go()
    world.go(person(2), row(9, "person1@gmail.com"))
    assert world.codes() == {2: "CANDIDATE_911", 9: "REVIEW_REAPPEARED"} and world.active() == set()
    world.go()
    assert world.codes()[9] == "REVIEW_REAPPEARED" and world.table("runs")[-1]["report"]["new_review"] == 0


def test_21_new_consent_is_shown_and_never_applied(world):
    world.connected(person(1, email_status="unsubscribed")).go()
    world.go(person(1))
    assert world.codes() == {1: "SUPPRESSED_GLOBAL"}
    world.go(person(1, when="2026-12-31 20:00:00"), later=timedelta(days=3))
    assert world.codes() == {1: "REVIEW_RECONSENT"} and world.active() == {(1, "UNSUBSCRIBED_ALL", None)}


def test_24_wrong_account_is_not_connected(world):
    world.fake.lists = [{"id": SOURCE, "title": "Основная база"}, {"id": PERSONAL, "title": "Другое"}, {"id": BUSINESS, "title": "Юридические лица"}]
    with pytest.raises(UnisenderError, match="не совпали"):
        world.connected()
    account = world.account()
    assert not account["enabled"] and account["encrypted_key"] is None and world.table("events")[0]["action"] == "connect_refused"


def test_24_renamed_list_stops_a_pass(world):
    world.connected(person(1)).go()
    world.fake.lists[1]["title"] = "Новое имя"
    done = world.go()
    assert done["state"] == "stopped" and "не совпали" in done["reason"] and world.codes() == {1: "CANDIDATE_911"}


@pytest.mark.parametrize("choice, reference", [("accept_rows", 17), ("retry", 20)])
def test_26_short_export_waits_and_the_accepted_number_is_the_new_base(world, choice, reference):  # correction 8
    world.connected(*(person(n) for n in range(1, 21))).go()
    assert world.go(*(person(n) for n in range(1, 19)))["state"] == "complete"  # exactly 90 %
    world.q("UPDATE unisender.accounts SET reference_rows=20 WHERE profile=%s RETURNING 1", world.profile)
    before = world.table("outcomes")
    done = world.go(*(person(n) for n in range(1, 18)))
    assert done["state"] == "stopped" and world.table("outcomes") == before and world.decision()["details"] == {"rows": 17, "reference": 20}
    with pytest.raises(UnisenderError, match="примите решение"):
        world.service.store.request_run(ADMIN)
    world.service.resolve(ADMIN, world.decision()["id"], choice, WHY)
    assert world.account()["reference_rows"] == reference
    assert world.go()["state"] == ("complete" if choice == "accept_rows" else "stopped")


def test_27_manual_and_scheduled_start_make_one_pass(world):
    world.connected(person(1))
    world.service.schedule(ADMIN, True, "09:00", WHY)
    world.q("UPDATE unisender.accounts SET schedule_enabled_at=%s WHERE profile=%s RETURNING 1", NOW - timedelta(days=5), world.profile)
    gate = threading.Barrier(6)

    def start(number):
        gate.wait(5)
        try:
            if number % 2:
                world.service.store.request_run(ADMIN)
                return True
            with world.connect() as db:
                return world.service.store.schedule_due(db, world.now)
        except UnisenderError:
            return False
    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(start, range(6))) == 1
    assert len(world.table("runs")) == 1


def test_schedule_runs_once_a_day_and_not_before_it_was_enabled(world):
    world.connected(person(1))
    world.service.schedule(ADMIN, True, "09:00", WHY)
    due = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
    world.q("UPDATE unisender.accounts SET schedule_enabled_at=%s WHERE profile=%s RETURNING 1", due - timedelta(hours=1), world.profile)
    world.now = due - timedelta(minutes=1)
    world.service.tick()
    assert world.table("runs") == []
    for minutes in (0, 5, 600):
        world.now = due + timedelta(minutes=minutes)
        world.service.tick()
    assert [(r["trigger"], r["state"]) for r in world.table("runs")] == [("schedule", "complete")]
    world.now = due + timedelta(days=1)
    world.service.tick()
    assert len(world.table("runs")) == 2
    world.service.schedule(ADMIN, True, "00:00", WHY)  # today at 00:00 is already past: starts tomorrow
    world.q("UPDATE unisender.accounts SET schedule_enabled_at=%s WHERE profile=%s RETURNING 1", world.now, world.profile)
    world.service.tick()
    assert len(world.table("runs")) == 2


def test_second_worker_does_nothing_while_the_first_works(world):
    world.connected(person(1))
    world.service.store.request_run(ADMIN)
    with world.service.store.worker_session() as db:
        assert db is not None
        world.make().tick()
    assert world.table("runs")[0]["state"] == "queued"


def test_29_repeated_pass_changes_nothing(world):
    world.connected(person(1), person(2, PERSONAL), person(3, email_status="unsubscribed", contact_status="disabled"), person(4, email_unsubscribed_list_ids="77,x"),
                    row(5, "bad", email_status="blocked")).go()
    tables = lambda: ([{k: v for k, v in r.items() if k not in ("last_seen", "run_id", "is_new")} for r in world.table(name)] for name in ("outcomes", "refusals", "memberships"))
    first = list(tables())
    done = world.go()
    assert list(tables()) == first and done["report"]["new"] == 0 and done["report"]["new_refusals"] == 0


def test_30_restart_and_new_rules_keep_everything(world):
    world.connected(person(1, email_confirm_time=""), person(2, PERSONAL), person(3, email_status="blocked")).go()
    world.service.schedule(ADMIN, True, "07:30", WHY)
    world.q("UPDATE unisender.accounts SET schedule_enabled_at=%s WHERE profile=%s RETURNING 1", datetime(2027, 6, 1, tzinfo=UTC), world.profile)
    kept, account = (world.active(), len(world.table("memberships"))), world.account()
    world.service = world.make()
    assert world.account() == account and account["schedule_time"] == time(7, 30)
    assert world.codes()[1] == "HOLD_CONSENT"
    world.q("UPDATE unisender.accounts SET consent_rule='a' WHERE profile=%s RETURNING 1", world.profile)
    world.go()
    assert world.codes()[1] == "CANDIDATE_911" and (world.active(), len(world.table("memberships"))) == kept
    versions = [r["rules_version"] for r in world.table("runs")]
    assert versions[0] != versions[1]


def test_interrupted_pass_is_repeated_once(world):
    world.connected(person(1))

    class Killed(BaseException):
        pass

    def kill():
        raise Killed
    world.fake.before_file = kill
    world.service.store.request_run(ADMIN)
    for _ in range(2):
        with pytest.raises(Killed):
            world.service.tick()
        assert world.table("runs")[0]["state"] == "running" and world.codes() == {}
    world.service.tick()
    assert world.table("runs")[0]["state"] == "stopped" and "дважды" in world.table("runs")[0]["reason"]


def test_31_master_key_rotation_and_new_api_key_keep_the_data(world):
    world.connected(person(1), person(2, PERSONAL), person(3, email_status="blocked")).go()
    kept = (world.active(), world.table("memberships"), world.account()["reference_rows"], world.account()["baseline_run_id"])
    old_token, new_file = world.account()["encrypted_key"], private(world.tmp / "master2", Fernet.generate_key())
    world.service = world.make(MasterKey(new_file, "2", world.master_file, "1"))
    world.service.rotate_master_key()
    assert world.account()["key_version"] == "2" and world.account()["encrypted_key"] != old_token
    world.service = world.make(MasterKey(new_file, "2"))  # the old file is gone
    world.service.connect(ADMIN, world.account()["revision"], API_KEY, WHY)
    assert (world.active(), world.table("memberships"), world.account()["reference_rows"], world.account()["baseline_run_id"]) == kept
    assert world.go()["state"] == "complete" and [e["action"] for e in world.table("events")][:3] == ["connected", "run_requested", "key_replaced"]
    with pytest.raises(UnisenderError, match="Версия мастер-ключа"):
        world.make(MasterKey(world.master_file, "9")).check(ADMIN, world.account()["revision"])


def test_32_hmac_rotation_finds_old_rows(world):
    world.connected(person(1, email_status="blocked"), person(2, PERSONAL)).go()
    private(Path(world.hmac_file), hmac_line("2", b"b") + hmac_line("1", b"a"))
    world.service = world.make()
    # Both contacts come back under other IDs: only the address can find them.
    world.go(row(11, "person1@gmail.com"), row(12, "person2@gmail.com"))
    assert world.codes() == {11: "SUPPRESSED_BLOCK", 12: "REVIEW_REAPPEARED"}
    assert [r["contact_id"] for r in world.service.find_refusals("PERSON1@gmail.com")] == [1]
    world.go(row(11, "person1@gmail.com", email_status="blocked"), row(12, "person2@gmail.com"))
    assert {(r["contact_id"], r["hmac_version"]) for r in world.table("refusals")} == {(1, "1"), (11, "2")}


@pytest.mark.parametrize("content", [hmac_line("2", b"b"), hmac_line("1", b"z")])
def test_lost_or_replaced_hmac_key_stops_the_pass(world, content):
    world.connected(person(1, email_status="blocked")).go()
    private(Path(world.hmac_file), content)
    world.service = world.make()
    done = world.go()
    assert done["state"] == "stopped" and "Ключ отпечатков" in done["reason"] and world.fake.methods.count("file") == 1


def test_hmac_key_must_differ_from_the_master_key(world):
    same = Fernet.generate_key()
    from base64 import urlsafe_b64decode
    master = MasterKey(private(world.tmp / "same", same), "1")
    with pytest.raises(UnisenderError, match="совпадает"):
        HmacKeys(private(world.tmp / "same-hmac", b"1:" + b64encode(urlsafe_b64decode(same))), master).keys
    open_file = world.tmp / "open"
    open_file.write_bytes(hmac_line("1", b"q"))
    open_file.chmod(0o644)
    with pytest.raises(UnisenderError, match="0400"):
        HmacKeys(str(open_file)).keys


@pytest.mark.parametrize("damage", ["older_copy", "no_marker"])
def test_33_restored_database_waits_for_the_administrator(world, damage):
    world.connected(person(1)).go()
    if damage == "older_copy":
        Marker(str(world.marker)).write(10**15)
    else:
        world.marker.unlink()
    world.service.tick()
    decision = world.decision()
    assert decision["kind"] == "RESTORED"
    with pytest.raises(UnisenderError, match="новый проход"):
        world.service.resolve(ADMIN, decision["id"], "confirmed", WHY)
    world.go()
    world.service.resolve(ADMIN, decision["id"], "confirmed", WHY)
    world.service.tick()
    assert world.decision() is None and Marker(str(world.marker)).read() == world.table("runs")[-1]["id"]


def test_reports_older_than_a_year_lose_their_numbers(world):
    world.connected(person(1)).go()
    world.q("UPDATE unisender.runs SET finished_at=now()-interval '13 months' WHERE profile=%s RETURNING 1", world.profile)
    world.go()
    assert [r["report"] is None for r in world.table("runs")] == [True, False] and world.account()["baseline_run_id"]


def test_key_change_during_a_pass_drops_its_result(world):
    world.connected(person(1))
    world.fake.before_file = lambda: world.q("UPDATE unisender.accounts SET revision=revision+1 WHERE profile=%s RETURNING 1", world.profile)
    done = world.go()
    assert done["state"] == "stopped" and world.codes() == {} and world.account()["baseline_run_id"] is None


def test_every_action_is_in_the_journal(world):  # correction 11
    world.connected(person(1, PERSONAL)).go()
    world.go(person(1))
    revision = world.account()["revision"]
    world.service.check(ADMIN, revision)
    world.service.schedule(ADMIN, False, "10:00", "причина расписания")
    world.service.cancel_refusal(ADMIN, world.refusal(1), "причина отмены")
    world.service.disconnect(ADMIN, revision, "причина отключения")
    events = world.table("events")
    assert [e["action"] for e in events] == ["connected", "run_requested", "run_requested", "check", "schedule", "refusal_cancelled", "disconnected"]
    assert all(e["operator_name"] == "admin1" and e["operator_id"] == 1 and e["reason"] and e["happened_at"] for e in events)
    assert events[5]["reason"] == "причина отмены" and events[5]["details"]["contact"] == 1
    for call in (lambda: world.service.disconnect(ADMIN, revision + 1, ""), lambda: world.service.schedule(ADMIN, True, "10:00", " ")):
        with pytest.raises(UnisenderError, match="причину"):
            call()


# -- page ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def app(world, monkeypatch):
    import unisender.web
    from universal_supplier.control_plane.admin_store import InMemoryAdminStore
    from universal_supplier.control_plane.queue import InMemoryJobQueue
    from universal_supplier.control_plane.store import UnavailableControlPlaneStore
    from universal_supplier.control_plane.web import create_app
    monkeypatch.setattr(unisender.web, "build_service", lambda ctx: world.service)
    return create_app(store=UnavailableControlPlaneStore("fixture"), queue=InMemoryJobQueue(), admin_store=InMemoryAdminStore(users(), []), session_secret=SECRET, auth_required=True)


def post(client, action, **fields):
    return client.post("/unisender/lists", data={"action": action, "csrf_token": csrf(client), **fields})


def test_page_is_for_administrators(world, app):
    with login(app, "viewer1") as client:
        assert client.get("/unisender/lists").status_code == 403 and post(client, "run").status_code == 403
        assert "UniSender" not in client.get("/suppliers").text
    with login(app, "admin1") as client:
        assert client.post("/unisender/lists", data={"action": "run"}).status_code == 403
        assert client.post("/unisender/lists", data={"action": "run", "csrf_token": csrf(client)}, headers={"origin": "https://evil.test"}).status_code == 403
    assert world.table("runs") == []


def test_page_shows_a_pass_and_takes_decisions(world, app, caplog):
    caplog.set_level(logging.DEBUG)
    with login(app, "admin1") as client:
        assert "не выполнен" in client.get("/unisender").text
        done = post(client, "connect", api_key=API_KEY, revision="0", reason=WHY)
        assert done.status_code == 200 and API_KEY not in done.text and "Подключение</th><td>включено" in done.text
        world.fake.rows = [person(1), person(2, PERSONAL, email_status="unsubscribed"), person(3, email_unsubscribed_list_ids="77"), *(person(n, PERSONAL) for n in range(10, 80))]
        assert "В очереди" in post(client, "run").text
        world.service.tick()
        text = client.get("/unisender/lists").text
        assert "p***@gmail.com" in text and "person1@" not in text and "Только от постороннего списка</td><td>1</td><td>1</td>" in text
        assert "Страница 1 из 2" in text and "outcome=NOOP&amp;list=21&amp;page=2" in client.get("/unisender/lists?outcome=NOOP&list=21").text
        assert "Найдено: 1." in client.get("/unisender/lists?outcome=CANDIDATE_911&list=0").text
        for query in ("?page=0", "?page=x&list=abc&outcome=%27", "?page=99999&list=5"):
            assert client.get("/unisender/lists" + query).status_code == 200
        found = post(client, "find", query="person2@gmail.com").text
        assert "Действует, вручную не снимается" in found and "person2@" not in found
        world.go(person(1), *(person(n) for n in range(10, 80)))
        text = client.get("/unisender/lists").text
        assert "Ждёт решения администратора: из целевого списка пропало много контактов" in text
        done = post(client, "resolve", decision=str(world.decision()["id"]), choice="ignore", reason="контакты ivan@x.test")
        assert done.status_code == 409 and "Уберите из причины" in done.text
        assert "Ждёт решения администратора: из" not in post(client, "resolve", decision=str(world.decision()["id"]), choice="ignore", reason=WHY).text
        assert post(client, "schedule", enabled="yes", time="25:00", reason=WHY).status_code == 409
        for action in ("apply", "approve", "import", ""):  # test 35: there is nothing to apply
            assert post(client, action, reason=WHY).status_code == 409
    assert set(world.fake.methods) == {"getLists", "async/exportContacts", "async/getTaskResult", "file"}
    _no_personal_data(world, caplog)


def test_34_no_personal_data_in_tables_and_logs(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.connected(person(1), person(2, PERSONAL, email_status="blocked"), row(3, "broken address"), person(4, email_status=f"odd {PHONE}")).go()
    world.go(person(1, PERSONAL), person(2), person(3), person(4))
    world.fake.failures = [403]
    world.go()
    world.fake.failures = [{"error": f"provider text person1@gmail.com {PHONE}", "code": "unspecified"}]
    world.go()
    world.fake.body = b"id,email\r\n1,person1@gmail.com"
    world.go()
    _no_personal_data(world, caplog)


def _no_personal_data(world, caplog):
    kept = "\n".join(str(item) for name in ("accounts", "runs", "refusals", "memberships", "decisions", "outcomes", "events") for item in world.table(name))
    text = kept + "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records if r.name.startswith("unisender"))
    assert not re.search(r"[\w.+-]+@[\w-]+\.\w+", text.replace("***@", "***")), "open address"
    for secret in (API_KEY, PHONE, PHONE[1:], IP, FILE_URL, "signature", "broken address", "provider text"):
        assert secret not in text, secret


# -- rights -------------------------------------------------------------------------------------------------------
def test_runtime_role_has_exactly_the_needed_rights(world):
    """The whole cycle under rc_runtime; everything is rolled back."""
    body = MIGRATION.read_text(encoding="utf-8")
    grants = body[body.index("DO $runtime$"):body.index("COMMIT;")]
    with world.connect() as raw:
        class Same:
            def __enter__(self): return raw
            def __exit__(self, *error): return False
        with raw.transaction(force_rollback=True):
            if not raw.execute("SELECT 1 FROM pg_roles WHERE rolname='rc_runtime'").fetchone():
                raw.execute("CREATE ROLE rc_runtime NOLOGIN")
            raw.execute(grants)
            raw.execute("SET LOCAL ROLE rc_runtime")
            world.service.store.connect = Same
            world.connected(person(1), person(2, PERSONAL), person(3, contact_status="disabled"))
            for rows in ((), (person(1), person(2), person(3))):
                world.now += timedelta(days=1)
                world.fake.rows = list(rows) or world.fake.rows
                world.service.store.request_run(ADMIN)
                world.service.tick()
            stored = raw.execute("SELECT state, reason FROM unisender.runs WHERE profile=%s", (world.profile,)).fetchall()
            assert [r["state"] for r in stored] == ["complete", "complete"], stored
            number = raw.execute("SELECT id FROM unisender.refusals WHERE profile=%s AND reason='REMOVED'", (world.profile,)).fetchone()["id"]
            world.service.cancel_refusal(ADMIN, number, WHY)
            world.service.schedule(ADMIN, True, "09:00", WHY)
            world.service.rotate_master_key()
            assert world.service.view()["total"] == 3
            for sql in ("UPDATE unisender.profile_lists SET list_id=1", "DELETE FROM unisender.refusals", "DELETE FROM unisender.memberships",
                        "UPDATE unisender.events SET reason='x'", "INSERT INTO unisender.profiles (code) VALUES ('evil')"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), raw.transaction():
                    raw.execute(sql)


def test_prod_profile_is_pinned_by_the_migration(world):
    rows = world.q("SELECT list_id, role FROM unisender.profile_lists WHERE profile='prod' ORDER BY list_id")
    assert [(r["list_id"], r["role"]) for r in rows] == [(2, "source"), (911, "personal"), (912, "business")]
    assert world.q("SELECT path FROM unisender.profiles WHERE code='prod'")[0]["path"] == "N"
