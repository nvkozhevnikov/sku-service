"""Pilot of automatic matching: the plan filter and the page (ADR-034)."""
import re
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from tests.test_security_review_group5 import _csrf, _login, _users
from tests.test_stage6d2 import RenderStore
from universal_supplier.control_plane.admin_store import InMemoryAdminStore
from universal_supplier.control_plane.presentation import matching_run_row
from universal_supplier.control_plane.queue import InMemoryJobQueue
from universal_supplier.control_plane.web import create_app
from universal_supplier.matching_pilot import HELD, PilotRefused, PilotStore, hold

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def plan(external, action="ACCEPT_EXACT"):
    return {"source_external_id": external, "write_action": action}


def actions(listed):
    return [p["write_action"] for p in hold([plan("1"), plan("2"), plan("3", "PRESERVE_EXISTING"), plan("4", "RECORD_PROPOSAL")], listed)]


def test_only_unlisted_new_links_are_held():
    assert actions(None) == ["ACCEPT_EXACT", "ACCEPT_EXACT", "PRESERVE_EXISTING", "RECORD_PROPOSAL"]
    assert actions(frozenset({"1"})) == ["ACCEPT_EXACT", HELD, "PRESERVE_EXISTING", "RECORD_PROPOSAL"]
    assert actions(frozenset()) == [HELD, HELD, "PRESERVE_EXISTING", "RECORD_PROPOSAL"]


def test_run_row_shows_the_pilot():
    identity = {"status": "succeeded", "apply_allowed": True, "total": 3, "pilot": {"listed": 1, "held": 2}}
    row = matching_run_row({"id": 1, "supplier_id": 7, "metadata": {"identity_post_processing": identity}})
    assert (row["pilot"], row["pilot_held"], row["supplier_id"]) == (True, 2, 7)
    assert matching_run_row({"id": 1, "metadata": {}})["pilot"] is False


@pytest.fixture
def panel(monkeypatch):
    class Store(RenderStore):
        read_only = False

        @contextmanager
        def _connect(self):
            yield None
    state = {"id": 3, "active": True, "external_ids": ["A1"], "changed_at": NOW, "changed_by": "admin1",
             "listed": [{"external_id": "A1", "name": "Станок A1", "source_url": "https://s.example/a1", "linked_id": None, "linked_name": None, "found_id": None}],
             "held": [{"external_id": "B2", "name": "<b>Станок</b> B2", "source_url": "https://s.example/b2", "found_id": "148541",
                       "found_name": "VMC1160", "match_method": "MANUFACTURER_EXECUTION_CODE", "found_at": NOW}]}
    saved = []
    monkeypatch.setattr(PilotStore, "view", lambda self, supplier_id: state)
    monkeypatch.setattr(PilotStore, "save", lambda self, supplier_id, **kw: saved.append(kw))
    store = Store()
    app = create_app(store=store, queue=InMemoryJobQueue(), admin_store=InMemoryAdminStore(_users(), []),
                     session_secret="group5-session-secret-at-least-32-bytes!", auth_required=True)
    return app, f"/suppliers/{store.suppliers()[0]['id']}/matching-pilot", saved, monkeypatch


def test_page_lists_held_links_and_escapes_names(panel):
    app, path, _, _ = panel
    page = _login(app, "admin1").get(path)
    assert page.status_code == 200
    assert "148541" in page.text and "код исполнения" in page.text and "<b>Станок</b>" not in page.text
    assert re.search(r'name="product" value="B2"', page.text) and 'name="revision" value="3"' in page.text
    viewer = _login(app, "viewer1").get(path)
    assert viewer.status_code == 200 and "<textarea" not in viewer.text and 'name="product"' not in viewer.text


def test_ticked_rows_and_lines_are_saved_together(panel):
    app, path, saved, _ = panel
    client = _login(app, "admin1")
    data = {"csrf_token": _csrf(client), "revision": "3", "action": "pilot", "product": ["B2", "C3"], "more": "A1\r\nhttps://s.example/d4"}
    assert client.post(path, data=data, follow_redirects=False).status_code == 303
    assert saved == [{"active": True, "products": ["B2", "C3", "A1", "https://s.example/d4"], "revision": 3, "user_id": 1}]


def test_the_end_needs_a_confirmation_and_errors_are_shown(panel):
    app, path, saved, monkeypatch = panel
    client = _login(app, "admin1")
    data = {"csrf_token": _csrf(client), "revision": "3", "action": "full"}
    assert client.post(path, data=data, follow_redirects=False).status_code == 400 and saved == []
    assert client.post(path, data={**data, "confirm": "true"}, follow_redirects=False).status_code == 303
    assert saved[0]["active"] is False

    def refuse(self, supplier_id, **kw): raise PilotRefused("Обновите страницу")
    monkeypatch.setattr(PilotStore, "save", refuse)
    assert client.post(path, data={**data, "confirm": "true"}, follow_redirects=False).status_code == 409
