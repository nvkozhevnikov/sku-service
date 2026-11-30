"""kuvalda_nnov: the site answers plain HTTP with a JS anti-bot interstitial (HTTP 200,
no <title>). It used to slip past challenge(), reach the parser, trip the
BROWSER_RENDER_REQUIRED guard and surface as an opaque 'ValueError' on every page.
It must stop as protection (SourceBlocked) with a readable reason. No bypass attempted."""
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import requests

from competitor_intel.collection_adapter import collect_source
from competitor_intel.transport import challenge

CHALLENGE = Path(__file__).parent / 'fixtures' / 'kuvalda_servicepipe_challenge.html'
SHOP_WITH_FOOTER_SCRIPT = ('<html><head><title>Кувалда</title></head><body><h1>Акции</h1>'
                           + '<p>товар</p>' * 3000
                           + '<script src="https://servicepipe.tech/loaders/x.js"></script></body></html>')


def test_servicepipe_interstitial_is_a_challenge_but_working_shop_is_not():
    assert challenge(CHALLENGE.read_text(encoding='utf-8'))
    assert not challenge(SHOP_WITH_FOOTER_SCRIPT)


class FakeStore:
    def __init__(self):
        self.sql = []
        self.conn = self

    def query(self, *args, **kwargs):
        return []

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self):
        yield SimpleNamespace(execute=lambda sql, params=None: self.sql.append((sql, params)))


def test_collector_reports_challenge_as_protection_not_valueerror(tmp_path, monkeypatch):
    body = CHALLENGE.read_bytes()
    requested = []

    def fake_get(self, url, **kwargs):
        requested.append(url)
        r = requests.Response()
        r.status_code = 200
        r._content = b'User-agent: *\nAllow: /\n' if url.endswith('/robots.txt') else body
        r.url = url
        return r

    monkeypatch.setattr(requests.Session, 'get', fake_get)
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    store = FakeStore()
    result = collect_source(SimpleNamespace(store=store), 'kuvalda_nnov', 1, date(2026, 9, 1), tmp_path, 5, time.monotonic() + 60)
    assert result['status'] == 'FAILED' and result['stored'] == 0
    assert [e['reason'] for e in result['errors']] == ['HTTP403_OR_CHALLENGE']
    # Source stopped after the first protection response: robots.txt + homepage only.
    assert requested == ['https://nnov.kuvalda.ru/robots.txt', 'https://nnov.kuvalda.ru/']
    assert any(params and params[0] == 'HTTP_BLOCKED' for _, params in store.sql)
