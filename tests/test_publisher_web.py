"""Panel hook and pages of the publisher (E0): off by default, ADMIN only, escaped external text, no site write."""
from __future__ import annotations

import io
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from supply_channels.errors import ChannelError
from supply_channels.parse import ScanStats
from supply_channels.profiles.probe import ProbeResult
from supply_channels.readers.base import Structure
from test_automation_admin import Store as PanelStore, PASSWORD
from universal_supplier.control_plane.access_policy import allowed, request_permission
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.security import AuthUser, hash_password
from universal_supplier.control_plane.web import create_app

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self):
        self.created, self.updated, self.requeued = [], [], []
        self.row = {"id": 7, "supplier_id": 3, "supplier_code": "feedco", "supplier_name": "Feed <b>Co</b>", "channel_kind": "HTTP_FEED",
                    "connector": "http_feed", "enabled": True, "writer_mode": "external", "frequency_hours": 24,
                    "approved_version": None, "newest_ingested_at": None, "last_check_status": "ERROR:SOURCE_UNAVAILABLE",
                    "latest_file": {"id": 9, "status": "STRUCTURE_CHANGED", "remote_modified_at": None, "fetched_at": NOW,
                                    "rows_total": 0, "rows_rejected": 0, "error_code": "STRUCTURE_CHANGED"},
                    "price_type": "dealer", "currency": "RUB", "source_ref": "https://f.example.com/p.csv", "base_url": "https://f.example.com/",
                    "allowed_hosts": ["f.example.com"], "file_mask": "", "file_format": "csv"}

    def channels(self): return [dict(self.row)]
    def channel(self, channel_id): return dict(self.row) if channel_id == 7 else None
    def supplier_by_code(self, code): return {"id": 3, "code": code} if code == "feedco" else None
    def has_page_origin_products(self, supplier_id): return supplier_id == 99
    def create_channel(self, supplier_id, fields): self.created.append((supplier_id, fields)); return 8
    def update_channel(self, channel_id, fields): self.updated.append((channel_id, fields))
    def files(self, channel_id, limit=20):
        return [{"id": 9, "fetched_at": NOW, "remote_modified_at": NOW, "size": 100, "status": "NEEDS_PROFILE", "error_code": None,
                 "rows_total": 0, "rows_rejected": 0, "path": "7/" + "a" * 64 + ".csv", "path_purged_at": None}]
    def profiles(self, channel_id): return []
    def profile(self, profile_id): return {"id": profile_id, "channel_id": 7}
    def file(self, file_id): return {"id": file_id, "channel_id": 7}
    def requeue(self, file_id, *, override_gate=False): self.requeued.append((file_id, override_gate))


class FakeService:
    def __init__(self):
        self.store, self.polls, self.uploads, self.approved = FakeStore(), [], [], []
        structure = Structure("csv", 1, (("артикул", "text"), ("цена", "number")))
        stats = ScanStats(rows_total=2, rows_ok=2)
        sample = [{"row": 2, "article": "A-1", "brand": "Acme", "name": "<img src=x onerror=alert(1)>", "price": "10", "currency": "RUB",
                   "price_state": "numeric_public", "quantity": None, "quantity_approx": False, "availability": "unknown", "barcode": None,
                   "supplier_id": ""}]
        self.probe = ProbeResult(structure, stats, sample, [], False)

    def is_stale(self, row): return True
    def poll(self, channel_id, *, trigger="schedule", force=False):
        self.polls.append((channel_id, trigger, force))
        return SimpleNamespace(outcome="FETCHED", file_id=9)
    def upload(self, channel_id, stream, filename, *, modified_at=None):
        self.uploads.append((channel_id, stream.read(), filename)); return 12
    def trial_parse(self, channel_id, mapping, file_id):
        if mapping.get("bad"):
            raise ChannelError("PROFILE_UNKNOWN_KEY", "bad")
        return None, self.probe
    def propose_profile(self, channel_id, mapping, file_id, *, is_complete, user_id): return 5, self.probe
    def approve_profile(self, profile_id, user_id): self.approved.append((profile_id, user_id)); return 1


def make_client(monkeypatch, tmp_path, *, role="ADMIN", env=None, service="fake", permissions=None):
    for name in ("PUBLISHER_ENABLED", "PUBLISHER_WRITE_ENABLE", "SUPPLY_CHANNELS_ENABLED", "PUBLISHER_TARGETS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    fake = FakeService() if service == "fake" else service
    monkeypatch.setattr("publisher.web.build_channel_service", lambda ctx, switches: fake)
    user = {"id": 1, "username": "operator", "display_name": "QA", "role": role, "is_active": True, "password_hash": hash_password(PASSWORD)}
    if permissions is not None:
        user["permissions"] = permissions
    app = create_app(store=PanelStore(), admin_store=InMemoryAdminStore([user]), auth_required=True,
                     session_secret="qa-publisher-session-secret-long-enough")
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/login", data={"username": "operator", "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client, fake, app


def csrf(client, path="/publisher/channels"):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text).group(1)


ON = {"PUBLISHER_ENABLED": "YES"}


# ------------------------------------------------------------------ off by default

def test_without_switches_the_section_does_not_exist(monkeypatch, tmp_path):
    client, _, app = make_client(monkeypatch, tmp_path)
    assert client.get("/publisher/channels").status_code == 404 and client.get("/publisher").status_code == 404
    assert app.state.publisher_switches.enabled is False and not hasattr(app.state, "channel_service")
    assert not [r.path for r in app.routes if str(getattr(r, "path", "")).startswith("/publisher")]


def test_a_broken_publisher_never_takes_the_panel_down(monkeypatch, tmp_path):
    def boom(app, ctx):
        raise RuntimeError("publisher cannot start")
    monkeypatch.setattr("publisher.web.mount", boom)
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON)
    assert client.get("/").status_code == 200 and client.get("/publisher/channels").status_code == 404


def test_loading_switch_alone_starts_the_loop_but_shows_no_pages(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr("supply_channels.runtime.start_worker_thread", lambda service, interval=60.0: started.append(service) or "stop")
    client, fake, app = make_client(monkeypatch, tmp_path, env={"SUPPLY_CHANNELS_ENABLED": "YES"})
    assert started == [fake] and app.state.channel_worker_stop == "stop"
    assert client.get("/publisher/channels").status_code == 404


def test_pages_alone_do_not_start_the_loop(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr("supply_channels.runtime.start_worker_thread", lambda *a, **k: started.append(1))
    client, _, app = make_client(monkeypatch, tmp_path, env=ON)
    assert client.get("/publisher/channels").status_code == 200 and started == [] and not hasattr(app.state, "channel_worker_stop")


# ------------------------------------------------------------------ access

def test_the_hook_is_registered_last_and_is_small():
    import universal_supplier.control_plane.web as web
    source = open(web.__file__, encoding="utf-8").read()
    assert re.search(r"for group in \([^)]*prices, publisher_mount\):", source)
    hook = open(web.__file__.replace("web.py", "routes/publisher_mount.py"), encoding="utf-8").read()
    assert len(hook.splitlines()) <= 20 and "from publisher.web import mount" in hook


def test_e0_pages_are_admin_only_by_the_fail_closed_policy():
    assert request_permission("/publisher/channels", "GET") == "accounts.admin"
    assert request_permission("/publisher/channels/7/fetch", "POST") == "accounts.admin"
    operator = AuthUser(3, "o", "O", "OPERATOR", permissions=frozenset({"publisher.read", "channels.manage"}))
    assert not allowed(operator, request_permission("/publisher/channels", "GET"))


@pytest.mark.parametrize("role", ["OPERATOR", "VIEWER"])
def test_other_roles_are_refused(monkeypatch, tmp_path, role):
    client, _, _ = make_client(monkeypatch, tmp_path, role=role, env=ON)
    assert client.get("/publisher/channels").status_code == 403
    assert client.get("/publisher/channels/7/profile").status_code == 403


def test_a_panel_without_postgresql_answers_503(monkeypatch, tmp_path):
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON, service=None)
    assert client.get("/publisher/channels").status_code == 503


# ------------------------------------------------------------------ the channel page

def test_channel_page_shows_passports_state_and_escapes_supplier_text(monkeypatch, tmp_path):
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON)
    page = client.get("/publisher/channels")
    assert page.status_code == 200 and "Каналы поставщиков" in page.text
    assert "Feed &lt;b&gt;Co&lt;/b&gt;" in page.text and "<b>Co</b>" not in page.text
    assert "источник устарел" in page.text and "Структура изменилась" in page.text and "не утверждён" in page.text
    assert "SUPPLY_CHANNELS_ENABLED=NO" in page.text and "Получить сейчас" not in page.text   # loading is off


def test_fetch_button_appears_only_with_the_loading_switch(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env={**ON, "SUPPLY_CHANNELS_ENABLED": "YES"})
    monkeypatch.setattr("supply_channels.runtime.start_worker_thread", lambda *a, **k: None)
    page = client.get("/publisher/channels")
    assert "Получить сейчас" in page.text
    token = csrf(client)
    done = client.post("/publisher/channels/7/fetch", data={"csrf_token": token}, follow_redirects=False)
    assert done.status_code == 303 and fake.polls == [(7, "manual", True)]


def test_mutations_need_the_csrf_token_and_the_loading_switch(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env=ON)
    assert client.post("/publisher/channels/7/fetch", data={}, follow_redirects=False).status_code == 403
    token = csrf(client)
    assert client.post("/publisher/channels/7/fetch", data={"csrf_token": token}, follow_redirects=False).status_code == 409
    assert client.post("/publisher/files/9/requeue", data={"csrf_token": token}, follow_redirects=False).status_code == 409
    assert fake.polls == [] and fake.store.requeued == []


def test_a_passport_is_created_from_a_checked_form(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env=ON)
    token = csrf(client)
    form = {"csrf_token": token, "supplier_code": "feedco", "channel_kind": "HTTP_FEED", "connector": "http_feed",
            "source_ref": "https://f.example.com/p.csv", "allowed_hosts": "f.example.com", "frequency": "daily", "price_type": "dealer",
            "currency": "RUB", "vat_included": "yes", "enabled": "on"}
    assert client.post("/publisher/channels", data=form, follow_redirects=False).status_code == 303
    supplier_id, fields = fake.store.created[0]
    assert supplier_id == 3 and fields["frequency_hours"] == 24 and fields["vat_included"] is True and fields["allowed_hosts"] == ["f.example.com"]
    for bad, text in (({"source_ref": "https://evil.example.com/p.csv"}, "PASSPORT_HOST_NOT_LISTED"),
                      ({"supplier_code": "nobody"}, "SUPPLIER_NOT_FOUND"), ({"channel_kind": "SQL"}, "PASSPORT_KIND")):
        answer = client.post("/publisher/channels", data={**form, **bad}, follow_redirects=False)
        assert answer.status_code == 400 and text in answer.text
    assert len(fake.store.created) == 1


def test_a_file_channel_is_refused_for_a_supplier_with_page_cards(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env=ON)
    fake.store.supplier_by_code = lambda code: {"id": 99, "code": code}
    answer = client.post("/publisher/channels", data={"csrf_token": csrf(client), "supplier_code": "crawled", "channel_kind": "HTTP_FEED",
                                                      "connector": "http_feed"}, follow_redirects=False)
    assert answer.status_code == 400 and "SUPPLIER_HAS_PAGE_CARDS" in answer.text and fake.store.created == []


def test_manual_upload_goes_through_the_service(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env={**ON, "SUPPLY_CHANNELS_ENABLED": "YES"})
    monkeypatch.setattr("supply_channels.runtime.start_worker_thread", lambda *a, **k: None)
    token = csrf(client)
    answer = client.post("/publisher/channels/7/upload", data={"csrf_token": token},
                         files={"file": ("price.csv", io.BytesIO(b"a;b\r\n1;2\r\n"), "text/csv")}, follow_redirects=False)
    assert answer.status_code == 303 and fake.uploads == [(7, b"a;b\r\n1;2\r\n", "price.csv")]
    # a form that is not multipart has no readable token: refused, as in the price-list module
    assert client.post("/publisher/channels/7/upload", data={"csrf_token": token}, follow_redirects=False).status_code == 403
    nofile = client.post("/publisher/channels/7/upload", data={"csrf_token": token}, files={"note": ("n.txt", b"x")}, follow_redirects=False)
    assert nofile.status_code == 400 and len(fake.uploads) == 1


# ------------------------------------------------------------------ the profile page

def test_profile_page_trial_parse_shows_counts_and_escapes_cells(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env=ON)
    path = "/publisher/channels/7/profile"
    assert client.get(path).status_code == 200
    token = csrf(client, path)
    answer = client.post(path + "/probe", data={"csrf_token": token, "file_id": "9", "mapping": '{"format": "csv"}'})
    assert answer.status_code == 200 and "Отпечаток структуры" in answer.text and "принято 2" in answer.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in answer.text and "<img src=x" not in answer.text
    bad = client.post(path + "/probe", data={"csrf_token": token, "file_id": "9", "mapping": '{"bad": 1}'})
    assert "Разбор не удался" in bad.text and "PROFILE_UNKNOWN_KEY" in bad.text
    broken = client.post(path + "/probe", data={"csrf_token": token, "file_id": "9", "mapping": "{not json"})
    assert "Разбор не удался" in broken.text


def test_saving_and_approving_a_profile_version(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, env=ON)
    path = "/publisher/channels/7/profile"
    token = csrf(client, path)
    saved = client.post(path + "/save", data={"csrf_token": token, "file_id": "9", "mapping": '{"format": "csv"}', "is_complete": "on"},
                        follow_redirects=False)
    assert saved.status_code == 303
    approved = client.post(path + "/5/approve", data={"csrf_token": token}, follow_redirects=False)
    assert approved.status_code == 303 and fake.approved == [(5, 1)]
    assert client.post(path + "/save", data={"csrf_token": token, "mapping": "{}"}, follow_redirects=False).status_code == 400
