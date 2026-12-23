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


class FakeClients:
    def __init__(self):
        self.rows = [{"id": 1, "name": "claude", "scopes": ["read"], "enabled": True, "last_used_at": None, "created_at": NOW}]
        self.issued, self.switched = [], []

    def list(self): return [dict(r) for r in self.rows]
    def issue(self, name, scopes):
        from publisher.clients import check_scopes, ClientError
        if name == "taken":
            raise ClientError("клиент с таким именем уже есть")
        self.issued.append((name, check_scopes(scopes)))
        return 2, "stbmcp_SHOWN-ONCE-FAKE"
    def set_enabled(self, client_id, enabled): self.switched.append((client_id, enabled))


def make_client(monkeypatch, tmp_path, *, role="ADMIN", env=None, service="fake", permissions=None):
    for name in ("PUBLISHER_ENABLED", "PUBLISHER_WRITE_ENABLE", "SUPPLY_CHANNELS_ENABLED", "PUBLISHER_TARGETS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CONTROL_PLANE_EXPORT_ROOT", str(tmp_path / "exports"))
    fake = FakeService() if service == "fake" else service
    monkeypatch.setattr("publisher.web.build_channel_service", lambda ctx, switches: fake)
    monkeypatch.setattr("publisher.web.build_client_store", lambda ctx: CLIENTS[0])
    monkeypatch.setattr("publisher.web.build_price_store", lambda ctx: None)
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
CLIENTS = [None]


@pytest.fixture(autouse=True)
def fresh_clients():
    CLIENTS[0] = FakeClients()
    yield CLIENTS[0]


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


def test_e1_path_rules_follow_the_publisher_permissions():
    rules = [("/publisher", "GET", "publisher.read"), ("/publisher/channels", "GET", "publisher.read"),
             ("/publisher/channels/7/profile", "GET", "publisher.read"),
             ("/publisher/channels", "POST", "channels.manage"), ("/publisher/channels/7/fetch", "POST", "channels.manage"),
             ("/publisher/channels/7/profile/save", "POST", "channels.manage"), ("/publisher/files/9/requeue", "POST", "channels.manage"),
             ("/publisher/channels/7/upload", "POST", "channels.upload"),
             ("/publisher/clients", "GET", "publisher.mcp.manage"), ("/publisher/clients", "POST", "publisher.mcp.manage"),
             ("/publisher/clients/3/disable", "POST", "publisher.mcp.manage"),
             ("/publisher/prices", "GET", "publisher.read"), ("/publisher/prices/plans/5/export", "GET", "publisher.read"),
             ("/publisher/prices/connection/check", "POST", "publisher.draft"), ("/publisher/prices/rules/5/check", "POST", "publisher.draft"),
             ("/publisher/prices/plans/5/approve", "POST", "publisher.approve"), ("/publisher/prices/rules/5/stop", "POST", "publisher.approve"),
             ("/publisher/prices/runs/5/revert", "POST", "publisher.revert"), ("/publisher/prices/rules/5/auto", "POST", "publisher.standing_rules.manage"),
             ("/publisher/prices/rules/5/settings", "POST", "publisher.rules.manage"), ("/publisher/prices/rules/5/owner", "POST", "publisher.rules.manage"),
             ("/publisher/prices/plans/5/approve/x", "POST", "publisher.rules.manage"),
             ("/publisher/plans/1/approve", "POST", "accounts.admin")]       # a page that does not exist yet fails closed
    for path, method, permission in rules:
        assert request_permission(path, method) == permission, (path, method)


def test_a_user_without_a_permission_list_gets_no_publisher_page():
    from universal_supplier.control_plane.access_policy import LEGACY_READ, PERMISSIONS
    from publisher.permissions import PERMISSIONS as PUBLISHER_PERMISSIONS
    assert {k: PERMISSIONS[k] for k in PUBLISHER_PERMISSIONS} == PUBLISHER_PERMISSIONS     # one list of names
    assert not [k for k in LEGACY_READ if k.startswith(("publisher.", "channels."))]
    operator = AuthUser(3, "o", "O", "OPERATOR")                                          # no explicit profile
    assert not allowed(operator, request_permission("/publisher/channels", "GET"))
    assert not allowed(operator, request_permission("/publisher/clients", "GET"))
    reader = AuthUser(4, "r", "R", "VIEWER", permissions=frozenset({"publisher.read"}))
    assert allowed(reader, request_permission("/publisher/channels", "GET"))
    assert not allowed(reader, request_permission("/publisher/channels/7/fetch", "POST"))
    assert not allowed(reader, request_permission("/publisher/clients", "GET"))


@pytest.mark.parametrize("role", ["OPERATOR", "VIEWER"])
def test_other_roles_without_a_profile_are_refused(monkeypatch, tmp_path, role):
    client, _, _ = make_client(monkeypatch, tmp_path, role=role, env=ON)
    assert client.get("/publisher/channels").status_code == 403
    assert client.get("/publisher/channels/7/profile").status_code == 403


def test_a_reader_profile_sees_the_pages_but_cannot_change_anything(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, role="VIEWER", env=ON, permissions=frozenset({"publisher.read"}))
    assert client.get("/publisher/channels").status_code == 200
    assert client.post("/publisher/channels/7/fetch", data={}, follow_redirects=False).status_code == 403
    assert fake.polls == []


def test_a_manager_profile_may_change_a_channel(monkeypatch, tmp_path):
    client, fake, _ = make_client(monkeypatch, tmp_path, role="OPERATOR", env=ON,
                                  permissions=frozenset({"publisher.read", "channels.manage"}))
    token = csrf(client)
    # 409 = the permission passed and the page refused because loading is switched off; a refusal by permission is 403
    assert client.post("/publisher/channels/7/fetch", data={"csrf_token": token}, follow_redirects=False).status_code == 409
    assert client.get("/publisher/clients").status_code in (403, 404)       # no MCP-client permission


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


# ------------------------------------------------------------------ MCP clients (E1)

def test_the_token_is_shown_once_and_never_cached(monkeypatch, tmp_path):
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON)
    page = client.get("/publisher/clients")
    assert page.status_code == 200 and "claude" in page.text and "stbmcp_" not in page.text and page.headers["cache-control"] == "no-store"
    token = csrf(client, "/publisher/clients")
    issued = client.post("/publisher/clients", data={"csrf_token": token, "name": "agent1", "scope_read": "1", "scope_review_note": "1"})
    assert issued.status_code == 200 and "stbmcp_SHOWN-ONCE-FAKE" in issued.text and issued.headers["cache-control"] == "no-store"
    assert CLIENTS[0].issued == [("agent1", ["read", "review_note"])]
    assert "stbmcp_" not in client.get("/publisher/clients").text                 # a second visit never shows it


def test_a_client_needs_csrf_and_only_known_scopes(monkeypatch, tmp_path):
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON)
    assert client.post("/publisher/clients", data={"name": "agent1"}).status_code == 403 and CLIENTS[0].issued == []
    token = csrf(client, "/publisher/clients")
    refused = client.post("/publisher/clients", data={"csrf_token": token, "name": "taken"})
    assert "уже есть" in refused.text and "stbmcp_" not in refused.text
    # the form has no checkbox for approve or apply, and a forged field changes nothing: only the three agent scopes are read
    client.post("/publisher/clients", data={"csrf_token": token, "name": "agent2", "scope_approve": "1", "scope_apply": "1"})
    assert CLIENTS[0].issued == [("agent2", ["read"])]
    assert 'name="scope_approve"' not in client.get("/publisher/clients").text


def test_a_client_can_be_switched_off_and_on(monkeypatch, tmp_path):
    client, _, _ = make_client(monkeypatch, tmp_path, env=ON)
    token = csrf(client, "/publisher/clients")
    assert client.post("/publisher/clients/1/disable", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    assert client.post("/publisher/clients/1/enable", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    assert client.post("/publisher/clients/1/delete", data={"csrf_token": token}, follow_redirects=False).status_code == 404
    assert CLIENTS[0].switched == [(1, False), (1, True)]


def test_the_client_page_needs_its_own_permission(monkeypatch, tmp_path):
    reader, _, _ = make_client(monkeypatch, tmp_path, role="OPERATOR", env=ON, permissions=frozenset({"publisher.read", "channels.manage"}))
    assert reader.get("/publisher/clients").status_code == 403
    manager, _, _ = make_client(monkeypatch, tmp_path, role="OPERATOR", env=ON, permissions=frozenset({"publisher.mcp.manage"}))
    assert manager.get("/publisher/clients").status_code == 200
    assert manager.get("/publisher/channels").status_code == 403            # that permission does not open the channel pages
