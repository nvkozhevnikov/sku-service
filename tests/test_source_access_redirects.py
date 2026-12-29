"""Redirect rules inside a real collection run on kami-stanki.ru, offline (ADR-040)."""
import json
import socket
from urllib.error import URLError

import pytest

from source_access_site import BASE, CATEGORY, MIRROR, ROBOTS, Site, card, confirmed, frozen, job_for, run
from test_source_runtime import Backend, isolation  # noqa: F401  offline guard fixture
from universal_supplier import source_access

OLD, NEW, OTHER = '/catalog/old/machine_a/', '/catalog/new/machine_a/', '/catalog/new/machine_b/'
SITE_301 = (301, BASE+NEW, '')


def items(result):
    return {i['url']: i for i in result['redirects']['items']}


def test_permanent_move_of_the_same_product_is_saved_once(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: card(NEW, 101), BASE+OTHER: card(OTHER, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (OTHER, 'site:202')], frozen()))
    assert site.calls == [BASE+'/robots.txt', BASE+OLD, BASE+NEW, BASE+OTHER]
    assert result['status'] == 'succeeded' and result['sql_committed'] == 2
    saved = backend.writes[0]
    assert (saved.requested_url, saved.final_url, saved.redirects) == (BASE+OLD, BASE+NEW, (BASE+NEW,))
    assert 'redirect-statuses:301' in saved.diagnostics
    assert result['redirects']['counts'] == {'moved': 1}
    item = items(result)[BASE+OLD]
    assert (item['final_url'], item['id_before'], item['id_after'], item['source_product_id']) == (BASE+NEW, 'site:101', 'site:101', 1)
    assert item['hops'] == [{'status': 301, 'url': BASE+NEW}]
    # Two logical addresses, four HTTP requests: robots, card, its hop, card.
    assert result['redirects']['logical_addresses'] == 2
    assert result['http_requests_total'] == 4 and result['redirect_hops'] == 1
    # Every hop waits for the shared pace.
    assert all(b-a >= 20 for a, b in zip(site.started, site.started[1:]))


def test_every_redirect_status_and_mixed_chain(monkeypatch):
    for status, outcome in ((301, 'moved'), (308, 'moved'), (302, 'moved_temporary'), (303, 'moved_temporary'),
                            (307, 'moved_temporary')):
        site = Site(monkeypatch, {BASE+OLD: (status, NEW, ''), BASE+NEW: card(NEW, 101)})
        result, _ = run(site, job_for([(OLD, 'site:101')], frozen(), job_id=status))
        assert result['redirects']['counts'] == {outcome: 1}, status


def test_relative_location_and_slash_only_change(monkeypatch):
    bare = OLD.rstrip('/')
    site = Site(monkeypatch, {BASE+bare: (301, OLD, ''), BASE+OLD: card(OLD, 101)})
    result, _ = run(site, job_for([(bare, 'site:101')], frozen()))
    assert result['sql_committed'] == 1 and result['redirects']['counts'] == {'moved': 1}


@pytest.mark.parametrize(('limit', 'saved'), [(5, 1), (4, 0)])
def test_fifth_hop_is_sent_and_the_next_one_is_not(monkeypatch, limit, saved):
    paths = [f'/catalog/step/{i}/' for i in range(6)]
    routes = {BASE+a: (301, BASE+b, '') for a, b in zip(paths, paths[1:])}
    site = Site(monkeypatch, {**routes, BASE+paths[5]: card(paths[5], 101)})
    result, _ = run(site, job_for([(paths[0], 'site:101')], frozen(max_hops=limit)))
    assert result['sql_committed'] == saved
    assert len(site.calls) == 2+limit  # robots + the card + allowed hops
    if not saved:
        item = items(result)[BASE+paths[0]]
        assert item['reason'] == source_access.LIMIT and len(item['hops']) == limit and item['stopped_status'] == 301
        assert BASE+paths[5] not in site.calls


@pytest.mark.parametrize(('follow', 'limit'), [(False, 5), (True, 0)])
def test_redirects_off_sends_nothing_to_the_new_address(monkeypatch, follow, limit):
    site = Site(monkeypatch, {BASE+OLD: SITE_301})
    result, backend = run(site, job_for([(OLD, 'site:101')], frozen(follow=follow, max_hops=limit)))
    assert site.calls == [BASE+'/robots.txt', BASE+OLD] and not backend.writes
    assert items(result)[BASE+OLD]['reason'] == source_access.DISABLED


@pytest.mark.parametrize(('location', 'reason', 'outcome'), [
    (BASE+OLD, source_access.LOOP, 'limit'),
    ('http://kami-stanki.ru'+NEW, source_access.DOWNGRADE, 'refused'),
    ('https://stanki.kz'+NEW+'?token=secret-value', source_access.UNTRUSTED, 'untrusted'),
    ('https://shop.kami-stanki.ru'+NEW, source_access.UNTRUSTED, 'untrusted'),
    ('https://127.0.0.1'+NEW, source_access.UNSAFE, 'refused'),
    ('https://user:pass@kami-stanki.ru'+NEW, source_access.UNSAFE, 'refused'),
    (BASE+'/', source_access.NOT_PRODUCT, 'not_product'),
    (BASE+'/search/?q=1', source_access.NOT_PRODUCT, 'not_product'),
    (None, source_access.UNSAFE, 'refused'),
])
def test_refused_target_gets_no_request_and_the_queue_goes_on(monkeypatch, location, reason, outcome):
    site = Site(monkeypatch, {BASE+OLD: (301, location, ''), BASE+OTHER: card(OTHER, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (OTHER, 'site:202')], frozen()))
    assert site.calls == [BASE+'/robots.txt', BASE+OLD, BASE+OTHER]
    assert [w.requested_url for w in backend.writes] == [BASE+OTHER]
    item = items(result)[BASE+OLD]
    assert (item['reason'], item['outcome'], item['stopped_status']) == (reason, outcome, 301)
    assert result['status'] == 'partial' and result['termination_reason'] is None
    text = json.dumps(result, ensure_ascii=False, default=str)
    assert 'secret-value' not in text and 'user:pass' not in text


def test_robots_of_the_target_is_obeyed(monkeypatch):
    site = Site(monkeypatch, {BASE+'/robots.txt': (200, None, 'User-agent: *\nDisallow: /catalog/new/\n'), BASE+OLD: SITE_301})
    result, _ = run(site, job_for([(OLD, 'site:101')], frozen()))
    assert BASE+NEW not in site.calls and items(result)[BASE+OLD]['reason'] == source_access.ROBOTS


@pytest.mark.parametrize(('source', 'target'), [
    ('/catalog/streamer_1057_bu/', '/catalog/professionalnaya_seriya/'),
    ('/catalog/tokarnye_stanki_chpu_s_naklonnoy_staninoy_kmt_ktl_55m/', '/catalog/tokarnye_obrabatyvayushchie_tsentry/'),
    ('/catalog/seriya-th-vsd-compressor/th-60-10-vsd-ip55/', '/catalog/seriya_th/'),
])
def test_real_kami_category_targets_are_never_saved(monkeypatch, source, target):
    site = Site(monkeypatch, {BASE+source: (301, target, ''), BASE+target: (200, None, CATEGORY)})
    result, backend = run(site, job_for([(source, 'site:101')], frozen()))
    assert not backend.writes and result['sql_committed'] == 0
    assert result['redirects']['counts'] == {'not_product': 1}
    receipt, = result['quarantined']
    assert receipt['isolation']['reason'] == source_access.NOT_PRODUCT


def test_another_product_at_the_target_is_a_conflict(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: card(NEW, 999)})
    result, backend = run(site, job_for([(OLD, 'site:101')], frozen()))
    assert not backend.writes
    item = items(result)[BASE+OLD]
    assert (item['outcome'], item['id_before'], item['id_after']) == ('identity', 'site:101', 'site:999')


def test_page_with_another_canonical_address_is_a_conflict(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: card(OTHER, 101)})
    result, backend = run(site, job_for([(OLD, 'site:101')], frozen()))
    assert not backend.writes and items(result)[BASE+OLD]['reason'] == source_access.ADDRESS_CONFLICT


def test_target_that_is_already_in_the_queue_is_not_requested_twice(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: card(NEW, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (NEW, 'site:202')], frozen()))
    assert site.calls.count(BASE+NEW) == 1 and len(backend.writes) == 1
    assert items(result)[BASE+OLD]['outcome'] == 'duplicate'


def test_two_old_addresses_with_one_target_read_it_once(monkeypatch):
    third = '/catalog/old/machine_c/'
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+third: SITE_301, BASE+NEW: card(NEW, 101)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (third, 'site:303')], frozen()))
    assert site.calls.count(BASE+NEW) == 1 and len(backend.writes) == 1
    assert items(result)[BASE+third]['reason'] == source_access.IN_QUEUE


@pytest.mark.parametrize('status', [404, 410])
def test_gone_after_a_redirect_is_not_replaced(monkeypatch, status):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: (status, None, 'gone')})
    result, backend = run(site, job_for([(OLD, 'site:101')], frozen()))
    assert not backend.writes and result['redirects']['counts'] == {'gone': 1}


def test_403_after_a_redirect_stops_the_run(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+NEW: (403, None, 'no'), BASE+OTHER: card(OTHER, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (OTHER, 'site:202')], frozen()))
    assert result['termination_reason'] == 'SOURCE_BLOCKED_HTTP_403' and BASE+OTHER not in site.calls
    assert result['domain']['failure'] is None and not backend.writes


def test_site_that_sends_everything_to_an_unknown_domain_stops_early(monkeypatch):
    cards = [(f'/catalog/old/m{i}/', f'site:{i}') for i in range(1, 12)]
    site = Site(monkeypatch, {BASE+p: (301, 'https://kami-new.example.com'+p, '') for p, _ in cards})
    result, _ = run(site, job_for(cards, frozen()))
    assert result['termination_reason'] == 'SOURCE_DOMAIN_MOVED'
    assert len(site.calls) == 1+5 and result['redirects']['unknown_hosts'] == {'kami-new.example.com': 5}
    assert result['domain']['failure'] is None  # A move is not a technical failure.


def test_resume_does_not_repeat_saved_or_refused_addresses(monkeypatch):
    from dataclasses import replace
    from copy import deepcopy
    paths = [(f'/catalog/old/m{i}/', f'site:{i}') for i in range(1, 5)]
    site = Site(monkeypatch, {BASE+paths[0][0]: (301, NEW, ''), BASE+NEW: card(NEW, 1),
                              BASE+paths[1][0]: (301, 'https://stanki.by/x/', ''),
                              **{BASE+p: card(p, i) for i, (p, _) in enumerate(paths[2:], 3)}})
    access = frozen()
    job = job_for(paths, access, rate={'max_run_duration_seconds': 86400})
    backend = Backend()
    original_persist = backend.persist

    def stop_after_first(product, capture):
        written = original_persist(product, capture)
        if len(backend.writes) == 2:
            site.clock.sleep(90000)
        return written
    backend.persist = stop_after_first
    first, _ = run(site, job, backend)
    assert first['resume_available'] and first['sql_committed'] == 2
    snapshot = deepcopy(job.settings_snapshot)
    snapshot['crawl_settings'].update(collection_mode='RESUME', resume_owner_job_id=1, resume_input_sha256=first['input_sha256'])
    before = len(site.calls)
    second, _ = run(site, replace(job, id=2, settings_snapshot=snapshot), backend)
    assert site.calls[before:] == [BASE+'/robots.txt', BASE+paths[3][0]]
    assert second['sql_committed'] == 3 and second['redirects']['counts'] == {'moved': 1, 'untrusted': 1}


def test_frozen_rules_cannot_be_edited_after_the_launch(monkeypatch):
    site = Site(monkeypatch, {})
    job = job_for([(OLD, 'site:101')], frozen(max_hops=1))
    job.settings_snapshot['source_input']['access']['redirects']['max_hops'] = 9
    with pytest.raises(ValueError, match='SOURCE_ACCESS_SNAPSHOT_INVALID'):
        run(site, job)
    assert not site.calls


# --- Domains ------------------------------------------------------------------

WITH_MIRROR = {'source_access': {'domains': {'official': 'www.stanki.ru', 'preferred': 'kami-stanki.ru',
                                             'failover': True, 'mirrors': [confirmed()]}}}


def test_redirect_to_a_confirmed_domain_needs_its_robots_and_lock(monkeypatch):
    routes = {BASE+OLD: (302, MIRROR+OLD, ''), MIRROR+OLD: card(OLD, 101, MIRROR), MIRROR+'/robots.txt': ROBOTS}
    site = Site(monkeypatch, dict(routes))
    result, backend = run(site, job_for([(OLD, 'site:101')], frozen(crawl=WITH_MIRROR)), extra={'stanki.ru'})
    assert site.calls == [BASE+'/robots.txt', MIRROR+'/robots.txt', BASE+OLD, MIRROR+OLD] and len(backend.writes) == 1
    assert all(b-a >= 20 for a, b in zip(site.started, site.started[1:]))  # One pace for both domains.
    busy = Site(monkeypatch, dict(routes))
    result, backend = run(busy, job_for([(OLD, 'site:101')], frozen(crawl=WITH_MIRROR), job_id=2))
    assert MIRROR+'/robots.txt' not in busy.calls and MIRROR+OLD not in busy.calls and not backend.writes
    assert result['domain']['unavailable'] == {'www.stanki.ru': 'HOST_LOCK_BUSY'}
    assert items(result)[BASE+OLD]['reason'] == source_access.HOST_NOT_READY


@pytest.mark.parametrize('answer', [(403, None, 'no'), (404, None, ''), (200, None, '<html>stub</html>'),
                                    (200, None, 'User-agent: *\nCrawl-delay: 600\n'), URLError(ConnectionRefusedError())])
def test_unready_mirror_never_stops_the_main_domain(monkeypatch, answer):
    site = Site(monkeypatch, {MIRROR+'/robots.txt': answer, BASE+OLD: (302, MIRROR+OLD, ''), BASE+OTHER: card(OTHER, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (OTHER, 'site:202')], frozen(crawl=WITH_MIRROR)), extra={'stanki.ru'})
    assert MIRROR+OLD not in site.calls and len(backend.writes) == 1 and result['termination_reason'] is None


DOWN = [URLError(socket.gaierror(socket.EAI_NONAME, 'name not known')), URLError(ConnectionRefusedError(61, 'refused'))]


@pytest.mark.parametrize(('error', 'failure'), list(zip(DOWN, ['DOMAIN_DNS_FAILED', 'DOMAIN_CONNECT_FAILED'])))
def test_failed_domain_is_reported_and_the_next_run_uses_the_mirror(monkeypatch, error, failure):
    from datetime import datetime, timezone
    site = Site(monkeypatch, {BASE+'/robots.txt': error})
    result, _ = run(site, job_for([(OLD, 'site:101')], frozen(crawl=WITH_MIRROR)))
    assert result['domain']['failure'] == failure and len(site.calls) == 1
    # The running job never changes its domain; only a new one does.
    history = [{'host': 'kami-stanki.ru', 'failure': failure, 'at': datetime.now(timezone.utc)}]
    access = frozen(crawl=WITH_MIRROR, runs=history)
    assert access['domains']['active'] == 'www.stanki.ru' and access['domains']['trusted'] == ['www.stanki.ru']
    mirror = Site(monkeypatch, {MIRROR+'/robots.txt': ROBOTS, MIRROR+OLD: card(OLD, 101, MIRROR)})
    result, backend = run(mirror, job_for([(OLD, 'site:101')], access, stored=True, job_id=2))
    assert mirror.calls == [MIRROR+'/robots.txt', MIRROR+OLD] and result['domain']['active'] == 'www.stanki.ru'
    saved, = backend.writes
    assert 'stored-url:'+BASE+OLD in saved.diagnostics


def test_a_refusal_of_the_site_never_switches_the_domain(monkeypatch):
    for number, answer in enumerate([(403, None, ''), (429, None, ''), (401, None, '')], 1):
        site = Site(monkeypatch, {BASE+'/robots.txt': answer})
        result, _ = run(site, job_for([(OLD, 'site:101')], frozen(crawl=WITH_MIRROR), job_id=number))
        assert result['domain']['failure'] is None and result['termination_reason']


def test_job_without_the_rules_keeps_the_old_contract(monkeypatch):
    site = Site(monkeypatch, {BASE+OLD: SITE_301, BASE+OTHER: card(OTHER, 202)})
    result, backend = run(site, job_for([(OLD, 'site:101'), (OTHER, 'site:202')], None))
    assert BASE+NEW not in site.calls and len(backend.writes) == 1
    assert 'redirects' not in result and 'domain' not in result
    assert result['quarantined'][0]['isolation']['reason'] == 'PRODUCT_REDIRECT_OUTSIDE_BATCH'
