"""Synthetic provider responses; optional dedicated PostgreSQL integration tests."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
import os
from threading import Barrier
from urllib.parse import parse_qs
from urllib.request import Request
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
import pytest

from tests.test_session_revocation_heartbeats import SECRET, csrf, login, users
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.store import UnavailableControlPlaneStore
from universal_supplier.control_plane.unisender.client import (
    Client, Snapshot, TemporaryRead, UnexpectedMutation, UnisenderError, storage_url,
)
from universal_supplier.control_plane.unisender.planner import INITIAL_START
from universal_supplier.control_plane.unisender.proof import Proof, index_snapshot
from universal_supplier.control_plane.unisender.secrets import Secrets
from universal_supplier.control_plane.unisender.service import Service, preview
from universal_supplier.control_plane.unisender.store import Store
from universal_supplier.control_plane.web import create_app

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
KEY = "fixture-" + "sample-api-key"
DATE = "2026-12-06 12:00:00"
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/027_unisender.sql"


def row(contact_id, email, **changes):
    return {
        "id": str(contact_id), "email": email, "contact_status": "active", "email_status": "active",
        "email_availability": "available", "email_unsubscribed_list_ids": "", "email_excluded_list_ids": "",
        "email_list_ids": "2", "email_subscribe_times": DATE, "email_request_ip": "",
        "phone": "+10000000000", "phone_status": "active", "phone_availability": "available",
        "phone_list_ids": "", "phone_subscribe_times": "", "phone_request_ip": "", "tags": "",
        **changes,
    }


class Provider:
    def __init__(self, count=3):
        self.rows = [row(i, f"sample{i}@gmail.com") for i in range(1, count + 1)]
        self.rows += [row(80, "sales@example.test"), row(90, "out@example.test", email_unsubscribed_list_ids="2")]
        self.calls = []
        self.lost_response = False
        self.bad_export_after = False
        self.partial_write = False
        self.contradiction = False
        self.now = datetime.now(UTC)

    def client(self, key):
        key = key() if callable(key) else key
        if key != KEY:
            raise UnisenderError("Ключ не принят.")
        return self

    def check_lists(self):
        return None

    def snapshot(self):
        if self.calls and self.bad_export_after:
            raise UnisenderError("Снятие контрольного снимка не завершилось.")
        return Snapshot(deepcopy(self.rows), NOW)

    def detail(self, email):
        candidate = next(row for row in self.rows if row["email"] == email)
        return {"id": candidate["id"], "email": {"email": email, "status": "active", "availability": "available"},
                "lists": [{"id": member, "status": "active"} for member in candidate["email_list_ids"].split(",")]}

    def check_existing(self, row):
        return self.detail(row["email"])

    def add_memberships(self, target, rows):
        self.calls.append((target, [row["id"] for row in rows]))
        for reference in rows[:-1] if self.partial_write and len(rows) > 1 else rows:
            current = next(item for item in self.rows if item["id"] == reference["id"])
            assert target not in current["email_list_ids"], "duplicate import"
            current.update(email_list_ids=f"2,{target}", email_subscribe_times=f"{DATE},{DATE}",
                           phone_list_ids=target, phone_subscribe_times=DATE, email_request_ip="192.0.2.5")
        if self.contradiction:
            raise UnexpectedMutation("Получено сообщение о создании контакта.")
        if self.lost_response:
            raise TemporaryRead("Ответ потерян.", 5)


def test_segmentation_rechecks_late_and_boundary_without_exposing_addresses():
    rows = [
        row(1, "sales@gmail.com"),
        row(2, "sales@notgmail.com"),
        row(3, "a@market.test", email_excluded_list_ids="2"),
        row(4, "b@market.test", email_list_ids="2,911,912", email_subscribe_times=",".join([DATE] * 3)),
        row(5, "c@market.test", email_subscribe_times=NOW.strftime("%Y-%m-%d %H:%M:%S")),
    ]
    stats, candidates = preview(Snapshot(rows, NOW), NOW, NOW - timedelta(hours=1))
    assert [(d.contact_id, d.target) for d in candidates] == [("1", "911"), ("2", "912")]
    assert stats["late_candidates"] == 2 and stats["skip_reasons"] == {"unsubscribed": 1}
    assert stats["target_overlap_all_dates"] == 1
    assert "sales@gmail.com" not in str(stats)
    assert stats["window"][0] == INITIAL_START.strftime("%d.%m.%Y, %H:%M:%S")


@pytest.mark.parametrize("url", [
    "http://usdata.s3.unisender.ru/test", "https://usdata.s3.unisender.ru.evil.test/test",
    "https://usdata.s3.unisender.ru@elsewhere.test/test", "https://usdata.s3.unisender.ru:81/test",
    "https://usdata.s3.unisender.ru/test#ref",
])
def test_download_rejects_noncanonical_storage(url):
    with pytest.raises(UnisenderError):
        storage_url(url)


def test_contact_import_posts_two_fields_once_even_if_transport_times_out():
    calls = []

    class UnavailableOpener:
        def open(self, request, **_):
            calls.append(request)
            raise TimeoutError

    client = Client(KEY, opener=UnavailableOpener(), wait=lambda _: pytest.fail("import attempted a retry"))
    with pytest.raises(TemporaryRead, match="getContact|importContacts") as error:
        client.add_memberships("911", [row(1, "user@gmail.com")])
    assert KEY not in str(error.value) and len(calls) == 1
    request = calls[0]
    assert request.get_method() == "POST" and KEY not in request.full_url
    assert parse_qs(request.data.decode()) == {
        "format": ["json"], "api_key": [KEY], "field_names[0]": ["email"],
        "field_names[1]": ["email_list_ids"], "overwrite_lists": ["0"], "overwrite_tags": ["0"],
        "data[0][0]": ["user@gmail.com"], "data[0][1]": ["911"],
    }


def test_truncated_download_retries_same_signed_url_without_logging_it():
    class ShortBody(BytesIO):
        chunked = False
        headers = Message()
        headers["Content-Length"] = "25"

    class Opener:
        calls = []

        def open(self, request, **_):
            self.calls.append(request.full_url)
            return ShortBody(b"id,email\r\n")

    url = "https://usdata.s3.unisender.ru/fixture.csv?signed=synthetic"
    opener = Opener()
    client = Client(KEY, opener=opener, wait=lambda _: None)
    with pytest.raises(TemporaryRead, match="не полностью") as error:
        client._read(Request(storage_url(url)), "Скачивание CSV")
    assert opener.calls == [url] * 3 and url not in str(error.value)


def test_service_proof_rejects_changes_beyond_the_expected_membership():
    provider = Provider()
    snapshot = provider.snapshot()
    indexed = index_snapshot(snapshot)
    first = snapshot.rows[0]
    proof = Proof(b"fixture-only")
    record = proof.make(indexed, "911", [first], [provider.detail(first["email"])])
    assert first["email"] not in str(record)
    provider.add_memberships("911", [first])
    assert proof.verify(index_snapshot(provider.snapshot()), record, provider) == (1, 1)
    provider.rows[0]["tags"] = "changed"
    with pytest.raises(UnisenderError, match="защищённые поля"):
        proof.verify(index_snapshot(provider.snapshot()), record, provider)
    provider.rows[0]["tags"] = ""
    provider.rows[-1]["tags"] = "changed"
    with pytest.raises(UnisenderError, match="вне пакета"):
        proof.verify(index_snapshot(provider.snapshot()), record, provider)


@pytest.fixture
def pg_store():
    port = os.environ.get("SKU_UNISENDER_TEST_PG_PORT")
    if not port:
        pytest.skip("Dedicated loopback sku_unisender_test database required")
    if not port.isdigit() or not 1024 <= int(port) <= 65535:
        pytest.fail("Invalid Unisender QA port")
    config = {"host": "127.0.0.1", "port": int(port), "dbname": "sku_unisender_test",
              "user": "unisender_qa", "sslmode": "disable", "connect_timeout": 4, "autocommit": True}
    if password := os.environ.get("SKU_UNISENDER_TEST_PG_PASSWORD"):
        config["password"] = password
    schema = f"unisender_test_{uuid4().hex}"
    with psycopg.connect(**config) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        db.execute(MIGRATION.read_text(encoding="utf-8"))
        db.execute("CREATE TABLE app_users (id bigint PRIMARY KEY, is_active boolean, role text)")
        db.execute("INSERT INTO app_users VALUES (1,true,'ADMIN')")
    try:
        yield Store(None, connect=lambda: psycopg.connect(**config, options=f"-c search_path={schema}", row_factory=dict_row))
    finally:
        with psycopg.connect(**config) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def setup(pg_store, tmp_path):
    key_file = tmp_path / "key"
    key_file.touch(mode=0o600)
    key_file.write_bytes(Fernet.generate_key())
    provider = Provider(count=24)
    service = Service(pg_store, Secrets(key_file, "qa"), writes_enabled=True,
                      client=provider.client, clock=lambda: provider.now)
    yield service, provider


def start(service):
    service.manage(1, 0, "connect", KEY)
    service.enqueue(1, "preview")
    service.tick()
    view = service.store.view()
    assert view["preview"] and view["connection"]["checkpoint"] is None
    service.enqueue(1, "apply", view["preview"]["id"])


def test_encryption_and_invalid_replacement_preserves_current_key(setup):
    service, _ = setup
    service.manage(1, 0, "connect", KEY)
    with pytest.raises(UnisenderError, match="Ключ не принят"):
        service.manage(1, 1, "connect", "invalid-" + KEY)
    reopened = Service(service.store, service.secrets, client=service.client)
    reopened.manage(1, 1, "check")
    with service.store.connect() as db:
        stored = service.store.connection(db)
    assert stored["enabled"] and stored["check_ok"] and stored["key_version"] == "qa"
    assert KEY.encode() not in bytes(stored["encrypted_key"])
    assert reopened.secrets.open(stored)[0] == KEY
    assert KEY not in str(service.store.view())


def test_one_run_and_trials_with_lost_response(setup):
    service, provider = setup
    service.manage(1, 0, "connect", KEY)
    service.enqueue(1, "preview")
    service.tick()
    preview_id = service.store.view()["preview"]["id"]
    simultaneous = Barrier(2)

    def request_run():
        simultaneous.wait(timeout=5)
        try:
            service.enqueue(1, "apply", preview_id)
            return True
        except UnisenderError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: request_run(), range(2))) == [False, True]
    provider.lost_response = True
    provider.rows += [row(99, "late@industry.test")]
    service.tick()
    view = service.store.view()
    assert [(target, len(batch)) for target, batch in provider.calls] == [
        ("911", 1), ("912", 1), ("911", 20), ("911", 3), ("912", 1),
    ]
    assert view["connection"]["checkpoint"] == NOW and view["history"][0]["confirmed"] == 26
    assert view["history"][0]["phoned"] == 26 and view["history"][0]["summary"]["proposed_by_target"] == {"911": 0, "912": 0}


def test_durable_pending_batch_reconciled_after_restart_with_no_import_retry(setup):
    service, provider = setup
    start(service)
    provider.bad_export_after = True
    service.tick()
    view = service.store.view()
    assert view["active"]["state"] == "review" and view["pending"]["target"] == 911
    assert view["connection"]["checkpoint"] is None and len(provider.calls) == 1
    with pytest.raises(UnisenderError):
        service.manage(1, 1, "disconnect")
    service.store.enqueue_reconciliation(1, view["active"]["id"])
    provider.bad_export_after = False
    reopened = Service(service.store, service.secrets, writes_enabled=True, client=provider.client)
    reopened.tick()
    view = reopened.store.view()
    assert view["history"][0]["confirmed"] == 1 and view["history"][0]["state"] == "stopped"
    assert len(provider.calls) == 1 and view["pending"] is None and view["connection"]["checkpoint"] is None


def test_worker_restart_recovers_receipt_before_any_new_write(setup):
    service, provider = setup
    start(service)
    ordinary_import = provider.add_memberships

    class WorkerExit(BaseException):
        pass

    def write_then_exit(target, rows):
        ordinary_import(target, rows)
        raise WorkerExit

    provider.add_memberships = write_then_exit
    with pytest.raises(WorkerExit):
        service.tick()
    interrupted = service.store.view()
    assert interrupted["active"]["state"] == "running" and interrupted["pending"]["target"] == 911
    provider.add_memberships = ordinary_import
    resumed = Service(service.store, service.secrets, writes_enabled=True, client=provider.client)
    resumed.tick()
    assert resumed.store.view()["history"][0]["state"] == "complete"
    written = [identifier for _, identifiers in provider.calls for identifier in identifiers]
    assert len(written) == len(set(written)) == 25


@pytest.mark.parametrize("fault", ["partial_write", "contradiction"])
def test_partial_or_contradictory_write_requires_review(setup, fault):
    service, provider = setup
    start(service)
    setattr(provider, fault, True)
    service.tick()
    service.tick()
    view = service.store.view()
    assert view["active"]["state"] == "review" and view["pending"]["contradiction"] == (fault == "contradiction")
    assert len(provider.calls) == (1 if fault == "contradiction" else 3)
    assert view["connection"]["checkpoint"] is None


def test_expired_approval_stops_before_write(setup):
    service, provider = setup
    start(service)
    provider.now = datetime.now(UTC) + timedelta(hours=1)
    service.tick()
    assert not provider.calls and service.store.view()["history"][0]["state"] == "stopped"


def test_authenticated_browser_forms_and_server_progress(setup):
    service, _ = setup
    admin = InMemoryAdminStore(users=users())
    app = create_app(store=UnavailableControlPlaneStore("fixture"), admin_store=admin, auth_required=True,
                     session_secret=SECRET, unisender_service=service)
    with TestClient(app, base_url="https://testserver") as guest:
        assert guest.get("/unisender", follow_redirects=False).status_code in {302, 303, 401}
    with login(app, "viewer1") as client:
        assert client.get("/unisender").status_code == 403
        assert client.post("/unisender", data={"action": "preview"}).status_code == 403
    with login(app, "admin1") as client:
        initial = client.get("/unisender")
        assert "Подключить" in initial.text and initial.headers["cache-control"] == "no-store"
        payload = {"action": "connect", "api_key": KEY, "revision": "0"}
        assert client.post("/unisender", data=payload).status_code == 403
        payload["csrf_token"] = csrf(client)
        response = client.post("/unisender", data=payload)
        assert response.status_code == 200 and KEY not in response.text
        assert "Подключено" in response.text
        payload = {"action": "preview", "csrf_token": csrf(client)}
        assert "В очереди" in client.post("/unisender", data=payload).text
        service.tick()
        response = client.get("/unisender")
        assert "Предпросмотр" in response.text and "К добавлению" in response.text
        assert "sample1@gmail.com" not in response.text


@pytest.mark.parametrize("enabled", ["YES", "NO"])
def test_release_panel_uses_guarded_database_for_unisender(monkeypatch, enabled):
    from scripts import supplier_panel
    from universal_supplier.control_plane import web

    config = object()
    guard = supplier_panel.guarded_connect
    monkeypatch.setenv("SKU_UNISENDER_ENABLED", enabled)
    for key in ("STERBRUST_ALLOW_SUPPLIER_HTTP", "STERBRUST_ALLOW_SOURCE_WRITES",
                "STERBRUST_RC_MATCHING_APPLY_APPROVED", "SCHEDULER_ENABLED",
                "STERBRUST_CABINET_LIVE11_WRITE_CONFIRM"):
        monkeypatch.setenv(key, "NO")
    monkeypatch.setattr(supplier_panel, "runtime_config", lambda: config)
    monkeypatch.setattr(supplier_panel, "inspect", lambda _: {"blockers": []})
    monkeypatch.setattr(web, "create_app", lambda **fields: fields)
    service = supplier_panel.build_app()["unisender_service"]
    if enabled == "YES":
        assert service.store.connect.func is guard
        assert service.store.connect.args == (config,)
    else:
        assert service is None


def test_release_worker_is_opt_in_and_does_not_start_a_supplier_worker(monkeypatch):
    from universal_supplier.control_plane.unisender import worker

    calls = []
    config = object()

    class SingleTick:
        def tick(self):
            calls.append("unisender")

    class FinishedTest(BaseException):
        pass

    def build_service(destination, *, connection_factory):
        assert destination is config and connection_factory is worker.guarded_connect
        return SingleTick()

    def stop(_):
        raise FinishedTest

    monkeypatch.setattr(worker, "runtime_config", lambda: config)
    monkeypatch.setattr(Service, "from_env", build_service)
    monkeypatch.setattr(worker, "sleep", stop)
    monkeypatch.setenv("SKU_UNISENDER_ENABLED", "NO")
    worker.main()
    assert not calls
    monkeypatch.setenv("SKU_UNISENDER_ENABLED", "YES")
    with pytest.raises(FinishedTest):
        worker.main()
    assert calls == ["unisender"]
