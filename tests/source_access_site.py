"""Offline supplier sites below the real HTTP client: status, Location, body.

Only the socket level is replaced, so urllib, the redirect handler, the host
fetcher and the collector all run for real. Any unlisted address fails the test.
"""
from datetime import datetime, timezone
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.response import addinfourl

from offline_host_profiles import approval_for, approved_policy
from test_host_fetch import Clock
from test_source_runtime import Backend
from universal_supplier import source_access
from universal_supplier.control_plane.queue import CrawlJob
from universal_supplier.control_plane.source_canary import build_preview
from universal_supplier.http_capture import UrllibPublicHttpClient

BASE = 'https://kami-stanki.ru'
MIRROR = 'https://www.stanki.ru'
ROBOTS = (200, None, 'User-agent: *\nAllow: /\n')
CARD = (Path(__file__).parent/'fixtures/kami/ironmac_single_sale.html').read_text(encoding='utf-8')
CARD_PATH = '/catalog/tokarnye_obrabatyvayushchie_tsentry/tokarno_frezernyy_obrabatyayushchiy_tsentr_ironmac_itx_508my/'
CATEGORY = '<html><body><h1>Профессиональная серия</h1><div class="catalogSection">Список товаров</div></body></html>'


def card(path, number, base=BASE):
    return (200, None, CARD.replace(MIRROR, base).replace(CARD_PATH, path).replace('9807314', str(number)))


class Site:
    """routes: {url: (status, Location, body) | Exception | [one answer per request]}"""

    def __init__(self, monkeypatch, routes):
        self.routes = {BASE+'/robots.txt': ROBOTS, **routes}
        self.calls = []
        self.started = []
        self.clock = Clock()
        from universal_supplier import public_connection
        monkeypatch.setattr(public_connection.PublicHTTPSHandler, 'https_open', lambda _, request: self.open(request))

    def open(self, request):
        url = request.full_url
        self.calls.append(url)
        self.started.append(self.clock.monotonic())
        assert not {'Cookie', 'Authorization'} & {k.title() for k in dict(request.header_items())}
        answer = self.routes[url]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, location, body = answer
        headers = Message()
        headers['Content-Type'] = 'text/plain' if url.endswith('/robots.txt') else 'text/html; charset=utf-8'
        if location is not None:
            headers['Location'] = location
        response = addinfourl(BytesIO(body.encode()), headers, url, status)
        response.msg = 'answer'
        return response


def frozen(*, follow=True, max_hops=5, crawl=None, runs=()):
    return source_access.freeze('kami', 'kami-stanki.ru', crawl or {},
                                {'follow': follow, 'max_hops': max_hops, 'revision': 1}, runs)


def confirmed(host='www.stanki.ru', **extra):
    return {'host': host, 'enabled': True, 'priority': 10,
            'check': {'ok': True, 'checked_at': datetime.now(timezone.utc).isoformat()}, **extra}


def job_for(cards, access, *, mode='REFRESH', rate=None, stored=None, job_id=1, supplier_id=1, rows=None):
    """cards: [(path, ID)] in queue order; ``rows`` gives ready database rows instead."""
    host = 'https://'+access['domains']['active'] if access else BASE
    policy = approved_policy('kami', host, {'jitter_max_seconds': 0, 'max_run_duration_seconds': 86400, **(rate or {})})
    supplier = ('kami', 'kami', BASE+'/', True, {'host_policy_approval': approval_for(host)}, policy.snapshot())
    for trusted in access['domains']['trusted'] if access else ():
        approved_policy('kami', 'https://'+trusted, policy.snapshot())
    rows = rows or [(i, str(ext), host+path, len(cards), *((BASE+path,) if stored else ())) for i, (path, ext) in enumerate(cards, 1)]
    from test_partner_pilot import CFG
    snapshot = build_preview(supplier_id, supplier, rows, CFG, len(rows), mode, access=access)['snapshot']
    snapshot['manual_collection'] = {'robots_attempts': 1}
    return CrawlJob(job_id, supplier_id, 'kami', 'kami', BASE+'/', 'manual', 'full', 'running', datetime.now(timezone.utc), snapshot)


def run(site, job, backend=None, extra=()):
    from universal_supplier.control_plane.manual_collection import MANUAL_EXECUTION
    from universal_supplier.control_plane.source_runtime import LEASED_EXTRA, LEASED_HOST, run_source
    from test_partner_pilot import CFG
    backend = backend or Backend()
    tokens = [(LEASED_HOST, LEASED_HOST.set(job.domain)), (MANUAL_EXECUTION, MANUAL_EXECUTION.set(job.id)),
              (LEASED_EXTRA, LEASED_EXTRA.set(frozenset(extra)))]
    try:
        result = run_source(job, CFG, backend_factory=lambda config, code: backend,
                            client_factory=UrllibPublicHttpClient, clock=site.clock)
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)
    return result, backend
