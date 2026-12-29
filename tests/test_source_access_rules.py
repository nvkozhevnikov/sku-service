"""Pure rules of redirects, domains and data quality (ADR-040): no HTTP and no SQL."""
from datetime import datetime, timedelta, timezone

import pytest

from source_access_site import confirmed
from universal_supplier import source_access as access
from universal_supplier.control_plane.run_quality import judge
from universal_supplier.control_plane.source_access_store import activated_section, domains_section, redirects_section
from universal_supplier.stage6e import QualityProfile

NOW = datetime.now(timezone.utc)
PRIMARY, MIRROR = 'kami-stanki.ru', 'www.stanki.ru'


def checked(host=MIRROR, **extra):
    """Checked at NOW: a slow suite must not turn the check into a future one."""
    return confirmed(host, **{'check': {'ok': True, 'checked_at': NOW.isoformat()}, **extra})


def crawl(**domains):
    return {'source_access': {'domains': {'preferred': PRIMARY, 'failover': True, 'mirrors': [checked()], **domains}}}


def config(**domains):
    return access.domains('kami', PRIMARY, crawl(**domains))


def failed(host, hours=1, failure='DOMAIN_DNS_FAILED'):
    return {'host': host, 'failure': failure, 'at': NOW-timedelta(hours=hours)}


def test_default_is_five_hops_and_supplier_wins():
    assert access.effective_redirects(None, {})['max_hops'] == 5 and access.effective_redirects(None, None)['follow'] is True
    own = {'source_access': {'redirects': {'mode': 'custom', 'follow': False, 'max_hops': 0}}}
    assert access.effective_redirects({'follow': True, 'max_hops': 9}, own) == {'follow': False, 'max_hops': 0, 'origin': 'supplier', 'global_revision': 0}


@pytest.mark.parametrize('value', [True, None, 2.0, '2', -1, 11])
def test_only_whole_numbers_from_zero_to_ten(value):
    with pytest.raises(ValueError):
        access.validate_redirects(True, value)


@pytest.mark.parametrize('values', [{}, {'mode': 'x'}, {'mode': 'custom', 'follow': 'maybe', 'max_hops': '1'}, {'mode': 'custom', 'max_hops': '٣'}])
def test_bad_supplier_form(values):
    with pytest.raises(ValueError):
        redirects_section(values)


@pytest.mark.parametrize('runs,host', [
    ([], PRIMARY),
    ([failed(PRIMARY)], MIRROR),
    ([failed(PRIMARY, hours=25)], PRIMARY),
    ([failed(PRIMARY, failure=None)], PRIMARY),
    ([failed(PRIMARY, failure='SOURCE_BLOCKED_HTTP_403')], PRIMARY),
    ([failed(PRIMARY, failure='HTTP_429')], PRIMARY),
    ([{'host': MIRROR, 'failure': None, 'at': NOW}, failed(PRIMARY)], MIRROR),   # Stays on the mirror, no jumping back.
    ([failed(MIRROR), failed(PRIMARY)], PRIMARY),                                # Both failed: the main domain reports it.
    ([{'host': PRIMARY, 'failure': None, 'at': NOW}, failed(PRIMARY)], PRIMARY),
])
def test_domain_of_the_next_run(runs, host):
    assert access.choose_active(config(), runs, NOW)['host'] == host


def test_failover_needs_the_switch_and_a_fresh_check():
    stale = confirmed(check={'ok': True, 'checked_at': (NOW-timedelta(days=8)).isoformat()})
    for value in (config(failover=False), config(mirrors=[stale]), config(mirrors=[checked(enabled=False)]),
                  config(mirrors=[confirmed(check={'ok': False, 'checked_at': NOW.isoformat()})])):
        assert access.choose_active(value, [failed(PRIMARY)], NOW)['host'] == PRIMARY


def test_changed_job_copy_is_refused():
    value = access.freeze('kami', PRIMARY, crawl(), {'follow': True, 'max_hops': 5, 'revision': 1})
    assert access.validate_frozen(value) is value
    for damaged in ({**value, 'redirects': {**value['redirects'], 'max_hops': 9}}, {**value, 'format': 'x'}, {}, None):
        with pytest.raises(ValueError):
            access.validate_frozen(damaged)


def test_unknown_mirror_and_regional_site_are_not_enabled():
    for host in ('stanki.kz', 'example.ru'):
        assert not access.adapter_accepts('kami', host)
        saved = crawl(mirrors=[checked(host)])
        with pytest.raises(ValueError, match='сначала нужно проверить'):
            domains_section('kami', PRIMARY, saved, {'mirrors': [{'host': host, 'enabled': 'true'}]}, NOW)
        with pytest.raises(ValueError, match='Сначала проверьте'):
            activated_section('kami', PRIMARY, saved, host, NOW)


@pytest.mark.parametrize('seen,price,previous,codes', [
    (60, 1.0, 1.0, ()), (59, 1.0, 1.0, ('CRAWL_COUNT_COLLAPSE',)),
    (100, .25, .60, ('FIELD_COVERAGE_COLLAPSE:price',)), (100, .25, .59, ()), (100, .26, 1.0, ()),
    (100, 0.0, 1.0, ('FIELD_COVERAGE_COLLAPSE:price', 'PARSER_SCHEMA_DRIFT')),
])
def test_thresholds_at_the_boundary(seen, price, previous, codes):
    names = ('price', 'sku', 'brand', 'description', 'property', 'image', 'category')
    full = dict.fromkeys(names, 1.0)
    result = judge(QualityProfile(100, 100, {**full, 'price': previous}), QualityProfile(seen, seen, {**full, 'price': price}), {})
    assert tuple(result.codes) == codes and result.critical is bool(codes)
