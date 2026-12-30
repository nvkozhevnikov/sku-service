"""Redirects, domains and data quality against a real scratch PostgreSQL (CI postgres job only).

The collector, the redirect handler and the SQL writer are real. Only the
supplier site is replaced below the HTTP client; matching is not started.
"""
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from source_access_site import BASE, CATEGORY, MIRROR, ROBOTS, Site, card, confirmed, job_for, run
from test_kami_lifecycle_db import DB, ScratchConfig, scratch_config  # noqa: F401
from universal_supplier import source_access
from universal_supplier.control_plane import source_canary
from universal_supplier.control_plane.source_access_state import entries_on_host, freeze_for_job
from universal_supplier.control_plane.source_backend import SourceBackend
from universal_supplier.control_plane.store import PostgresControlPlaneStore

MIGRATION = Path(__file__).resolve().parents[1]/'migrations/038_source_redirect_settings.sql'


class ScratchBackend(SourceBackend):
    """Real writer and real checks of the live selection; only the first save of a new card skips them."""

    first = False

    def start(self, job, mode):
        if not self.first:
            # Both guards name the live cluster; for one call the scratch one takes its place.
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(source_canary, 'DATABASE', (self.config.host, self.config.port, self.config.dbname))
                patch.setattr(source_canary, 'validate_connection', lambda connection: None)
                return super().start(job, mode)
        self.run_id = self.repo.start_crawl_run(started_at=datetime.now(timezone.utc).isoformat(), baseline_discovered_count=None,
                                                supplier_code=self.code, metadata={'job_id': job.id, 'source_mode': mode})
        self.repo.connection.execute('UPDATE crawl_jobs SET crawl_run_id=%s WHERE id=%s', (self.run_id, job.id))
        return self.run_id

    def matching(self, ids):
        return {'status': 'succeeded', 'matching_applied': False}

    def close(self):
        """The test closes the shared connection."""


@pytest.fixture
def db(monkeypatch, tmp_path):
    if os.environ.get('KAMI_LIFECYCLE_TEST_DB') != DB:
        pytest.skip('Explicit scratch DB opt-in required; never use RC')
    for name in ('STERBRUST_SOURCE_RUNTIME_ENABLED', 'STERBRUST_ALLOW_SUPPLIER_HTTP', 'STERBRUST_ALLOW_SOURCE_WRITES'):
        monkeypatch.setenv(name, 'YES')
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(tmp_path/'evidence'))
    config = scratch_config()
    backend = ScratchBackend(config, 'kami')
    c = backend.repo.connection
    c.execute("INSERT INTO suppliers(code,name,base_url,adapter_name) VALUES('kami','KAMI scratch','https://kami-stanki.ru/','kami') ON CONFLICT(code) DO NOTHING")
    supplier = c.execute("SELECT id FROM suppliers WHERE code='kami'").fetchone()[0]
    c.execute("""UPDATE suppliers SET crawl_settings='{"keep":{"me":[1,2]}}'::jsonb WHERE id=%s""", (supplier,))
    c.execute("DELETE FROM data_quality_snapshots WHERE supplier_id=%s", (supplier,))
    c.execute("DELETE FROM crawl_runs WHERE supplier_id=%s AND metadata ? 'source_runtime' AND id NOT IN (SELECT crawl_run_id FROM entity_change_history)", (supplier,))
    c.execute("INSERT INTO source_redirect_settings(follow,max_hops) VALUES(true,5)")
    actor = c.execute("""INSERT INTO app_users(username,display_name,password_hash,role) VALUES(%s,'Scratch Admin',%s,'ADMIN') RETURNING id""",
                      ('scratch-'+uuid4().hex, 'scrypt$scratch-not-a-login')).fetchone()[0]
    yield Scratch(config, backend, c, supplier, actor, monkeypatch)
    # Scratch site cards must not reach the catalogue counts of other suites.
    c.execute("""UPDATE source_products SET catalog_product_id=NULL WHERE supplier_id=%s AND catalog_product_id IN
        (SELECT catalog_product_id FROM sterbrust_products WHERE name='Scratch linked')""", (supplier,))
    c.execute("DELETE FROM sterbrust_products WHERE name='Scratch linked'")
    backend.repo.close()


class Scratch:
    def __init__(self, config, backend, c, supplier, actor, monkeypatch):
        self.config, self.backend, self.c, self.supplier, self.actor = config, backend, c, supplier, actor
        self.monkeypatch, self.store, self.tag = monkeypatch, PostgresControlPlaneStore(config), uuid4().hex[:8]

    def path(self, name):
        return f'/catalog/{self.tag}/{name}/'

    def number(self, n):
        return str(int(self.tag, 16))+f'{n:03d}'

    def crawl(self):
        return self.c.execute('SELECT crawl_settings FROM suppliers WHERE id=%s', (self.supplier,)).fetchone()[0]

    def rows(self, *numbers):
        ids = ['site:'+self.number(n) for n in numbers]
        return self.c.execute("""SELECT id,external_id,coalesce(canonical_url,source_url),%s FROM source_products
            WHERE supplier_id=%s AND external_id=ANY(%s) ORDER BY id""", (len(ids), self.supplier, ids)).fetchall()

    def collect(self, routes, numbers, *, first=None, extra=()):
        """One job. ``first``: {number: path} plans cards that are not in the database yet."""
        with self.c.cursor() as q:
            access = freeze_for_job(q, self.supplier, 'kami', self.crawl())
            if first:
                job = job_for([(p, 'site:'+self.number(n)) for n, p in first.items()], access, supplier_id=self.supplier)
            else:
                rows = entries_on_host(q, 'kami', self.rows(*numbers), access['domains']['active'])
                job = job_for((), access, supplier_id=self.supplier, rows=rows)
        job_id = self.c.execute("""INSERT INTO crawl_jobs(supplier_id,trigger_type,crawl_type,status,scheduled_for,settings_snapshot,
            started_at) VALUES(%s,'manual','full','running',now(),%s::jsonb,now()) RETURNING id""",
            (self.supplier, json.dumps(job.settings_snapshot, default=str))).fetchone()[0]
        site = Site(self.monkeypatch, routes)
        self.backend.first = bool(first)
        try:
            result, _ = run(site, replace(job, id=job_id), self.backend, extra=extra)
        finally:
            self.c.execute("UPDATE crawl_jobs SET status='succeeded',finished_at=now() WHERE id=%s", (job_id,))
        return result, site

    def product(self, n):
        return self.c.execute("""SELECT id,external_id,source_url,canonical_url,catalog_product_id,active,missed_crawls
            FROM source_products WHERE supplier_id=%s AND external_id=%s""", (self.supplier, 'site:'+self.number(n))).fetchone()

    def urls(self, n):
        return {url: (kind, current) for url, kind, current in self.c.execute(
            'SELECT url,url_kind,is_current FROM source_product_urls WHERE source_product_id=%s', (self.product(n)[0],))}

    def link(self, n):
        catalog = self.c.execute("INSERT INTO catalog_products(name) VALUES('Scratch linked') RETURNING id").fetchone()[0]
        self.c.execute("""INSERT INTO sterbrust_products(sterbrust_product_id,catalog_product_id,name,normalized_name,model_raw,normalized_model,
            category_id,category_name,product_url,active,snapshot_hash,first_seen_at,last_seen_at,last_synced_at) VALUES(%s,%s,'Scratch linked',
            'scratch linked','','','1','Scratch','https://example.invalid/p/',true,'scratch',now(),now(),now())""", (str(80000000+catalog), catalog))
        self.c.execute('UPDATE source_products SET catalog_product_id=%s WHERE id=%s', (catalog, self.product(n)[0]))
        return catalog

    def seed(self, *numbers):
        paths = {n: self.path(f'm{n}') for n in numbers}
        result, _ = self.collect({BASE+p: card(p, self.number(n)) for n, p in paths.items()}, numbers, first=paths)
        assert result['sql_committed'] == len(numbers), result['error_details']
        return paths


# --- Migration and settings -------------------------------------------------------

def test_migration_seeds_five_and_never_resets_a_saved_value(db):
    first = db.c.execute('SELECT follow,max_hops,changed_by FROM source_redirect_settings ORDER BY id LIMIT 1').fetchone()
    assert first == (True, 5, None)
    revision = db.store.redirect_settings()['revision']
    db.store.save_redirect_settings({'follow': 'true', 'max_hops': '2'}, revision, db.actor)
    count = db.c.execute('SELECT count(*) FROM source_redirect_settings').fetchone()
    db.c.execute(MIGRATION.read_text(encoding='utf-8'))
    db.c.execute(MIGRATION.read_text(encoding='utf-8'))
    assert db.c.execute('SELECT count(*) FROM source_redirect_settings').fetchone() == count
    saved = PostgresControlPlaneStore(db.config).redirect_settings()  # A new process reads the same value.
    assert (saved['follow'], saved['max_hops'], saved['changed_by']) == (True, 2, 'Scratch Admin') and saved['changed_at']


@pytest.mark.parametrize('hops', ['-1', '11', '2.5', 'x', '', 'true'])
def test_wrong_limits_are_refused_by_form_and_table(db, hops):
    before = db.store.redirect_settings()
    with pytest.raises(ValueError):
        db.store.save_redirect_settings({'follow': 'true', 'max_hops': hops}, before['revision'], db.actor)
    assert db.store.redirect_settings() == before
    import psycopg
    with pytest.raises(psycopg.errors.CheckViolation):
        db.c.execute('INSERT INTO source_redirect_settings(follow,max_hops) VALUES(true,11)')


def test_supplier_override_inheritance_audit_and_other_settings(db):
    others = db.c.execute('SELECT id,crawl_settings,rate_settings FROM suppliers WHERE id<>%s ORDER BY id', (db.supplier,)).fetchall()
    view = db.store.source_access(db.supplier)
    assert (view['redirects']['max_hops'], view['redirects']['origin']) == (5, 'global')
    db.store.save_supplier_redirects(db.supplier, {'mode': 'custom', 'follow': 'true', 'max_hops': '1'}, 0, db.actor)
    db.store.save_redirect_settings({'follow': 'true', 'max_hops': '3'}, db.store.redirect_settings()['revision'], db.actor)
    view = db.store.source_access(db.supplier)
    assert (view['redirects']['max_hops'], view['redirects']['origin'], view['changed_by']) == (1, 'supplier', 'Scratch Admin')
    with pytest.raises(ValueError, match='другой администратор'):
        db.store.save_supplier_redirects(db.supplier, {'mode': 'global'}, 0, db.actor)
    db.store.save_supplier_redirects(db.supplier, {'mode': 'global'}, 1, db.actor)
    view = db.store.source_access(db.supplier)
    assert (view['redirects']['max_hops'], view['redirects']['origin']) == (3, 'global')
    assert db.crawl()['keep'] == {'me': [1, 2]}
    assert db.c.execute('SELECT id,crawl_settings,rate_settings FROM suppliers WHERE id<>%s ORDER BY id', (db.supplier,)).fetchall() == others
    actions = [r[0] for r in db.c.execute('SELECT action FROM audit_events WHERE user_id=%s ORDER BY id', (db.actor,))]
    assert actions == ['SUPPLIER_REDIRECTS_CHANGED', 'REDIRECT_SETTINGS_CHANGED', 'SUPPLIER_REDIRECTS_CHANGED']


def test_new_job_takes_the_new_rule_and_the_old_one_keeps_its_copy(db):
    with db.c.cursor() as q:
        old = freeze_for_job(q, db.supplier, 'kami', db.crawl())
        db.store.save_redirect_settings({'follow': 'true', 'max_hops': '2'}, db.store.redirect_settings()['revision'], db.actor)
        new = freeze_for_job(q, db.supplier, 'kami', db.crawl())
    assert (old['redirects']['max_hops'], new['redirects']['max_hops']) == (5, 2)
    assert source_access.validate_frozen(old) and old['sha256'] != new['sha256']


def test_mirror_needs_a_successful_check_before_it_is_enabled_or_used(db):
    form = {'official': 'www.stanki.ru', 'failover': 'true',
            'mirrors': [{'host': 'https://www.stanki.ru', 'priority': '10', 'enabled': 'true'}]}
    with pytest.raises(ValueError, match='сначала нужно проверить'):
        db.store.save_supplier_domains(db.supplier, form, 0, db.actor)
    for bad in ('https://*.stanki.ru', 'http://www.stanki.ru', 'https://10.0.0.1', 'https://www.stanki.ru/catalog', 'localhost',
                'https://user:pass@www.stanki.ru', 'https://www.stanki.ru:8443', 'https://www.kami-stanki.ru'):
        with pytest.raises(ValueError):
            db.store.save_supplier_domains(db.supplier, {**form, 'mirrors': [{'host': bad, 'priority': '10'}]}, 0, db.actor)
    form['mirrors'][0]['enabled'] = None
    db.store.save_supplier_domains(db.supplier, form, 0, db.actor)
    with pytest.raises(ValueError, match='Сначала проверьте'):
        db.store.activate_supplier_domain(db.supplier, 'www.stanki.ru', 1, db.actor)
    db.seed(1, 2, 3)
    path = db.path('m1')
    from universal_supplier.control_plane.source_discovery import root_urls
    catalogue = source_access.swap_host(root_urls('kami')[0], 'www.stanki.ru')
    good = {MIRROR+'/robots.txt': ROBOTS, catalogue: (200, None, CATEGORY)}
    # The three newest cards are read: cards left by other suites are made older.
    db.c.execute("UPDATE source_products SET last_success_at=now()-interval '1 day' WHERE supplier_id=%s AND external_id<>ALL(%s)",
                 (db.supplier, ['site:'+db.number(n) for n in (1, 2, 3)]))
    newest = db.c.execute("""SELECT p.external_id,p.canonical_url FROM source_products p JOIN offers o ON o.source_product_id=p.id
        WHERE p.supplier_id=%s ORDER BY (o.price IS NOT NULL) DESC,p.last_success_at DESC NULLS LAST,p.id LIMIT 3""", (db.supplier,)).fetchall()
    cards = {MIRROR+u.split('.ru', 1)[1]: card(u.split('.ru', 1)[1], ext.split(':')[1], MIRROR) for ext, u in newest}

    def check(routes, revision):
        site = Site(db.monkeypatch, routes)
        return db.store.check_supplier_domain(db.supplier, 'www.stanki.ru', revision, db.actor, clock=site.clock), site
    moved, site = check({**good, **cards, MIRROR+path: (301, BASE+path, '')}, 1)
    assert (moved['ok'], moved['reason']) == (False, 'MIRROR_REDIRECTS_AWAY') and BASE+path not in site.calls
    wrong, _ = check({**good, **cards, MIRROR+path: card(path, '777', MIRROR)}, 2)
    assert (wrong['ok'], wrong['reason']) == (False, 'IDENTITY_MISMATCH')
    refused, site = check({MIRROR+'/robots.txt': (403, None, '')}, 3)
    assert (refused['reason'], len(site.calls)) == ('SITE_REFUSED', 1)
    passed, site = check({**good, **cards}, 4)
    assert passed['ok'] and len(site.calls) == 2+len(cards) and site.calls[0] == MIRROR+'/robots.txt'
    form['mirrors'][0]['enabled'] = 'true'
    db.store.save_supplier_domains(db.supplier, form, 5, db.actor)
    view = db.store.activate_supplier_domain(db.supplier, 'www.stanki.ru', 6, db.actor)
    assert view['domains']['preferred'] == 'www.stanki.ru' and db.crawl()['keep'] == {'me': [1, 2]}
    back = db.store.activate_supplier_domain(db.supplier, 'kami-stanki.ru', 7, db.actor)  # The way back needs no check.
    assert back['domains']['preferred'] == 'kami-stanki.ru'


def test_check_is_refused_while_a_collection_runs(db):
    db.c.execute("""INSERT INTO crawl_jobs(supplier_id,trigger_type,crawl_type,status,scheduled_for,settings_snapshot,started_at)
        VALUES(%s,'manual','full','running',now(),'{}'::jsonb,now())""", (db.supplier,))
    site = Site(db.monkeypatch, {})
    try:
        with pytest.raises(ValueError, match='идёт сбор'):
            db.store.check_supplier_domain(db.supplier, 'www.stanki.ru', 0, db.actor, clock=site.clock)
    finally:
        db.c.execute("UPDATE crawl_jobs SET status='succeeded',finished_at=now() WHERE supplier_id=%s AND status='running'", (db.supplier,))
    assert not site.calls


# --- One moved card -----------------------------------------------------------------

def test_moved_card_keeps_its_row_link_and_old_address(db):
    paths = db.seed(1, 2)
    catalog = db.link(1)
    before, other = db.product(1), db.product(2)
    new = db.path('renamed')
    total = db.c.execute('SELECT count(*) FROM source_products').fetchone()
    result, _ = db.collect({BASE+paths[1]: (301, new, ''), BASE+new: card(new, db.number(1))}, [1])
    assert result['redirects']['counts'] == {'moved': 1}, result
    after = db.product(1)
    assert after[:2] == before[:2] and after[2:4] == (BASE+new, BASE+new) and after[4] == catalog
    assert db.urls(1)[BASE+paths[1]] == ('redirect', False) and db.urls(1)[BASE+new] == ('canonical', True)
    assert db.product(2) == other and db.c.execute('SELECT count(*) FROM source_products').fetchone() == total
    # The next run asks the new address at once and creates nothing.
    result, site = db.collect({BASE+new: card(new, db.number(1))}, [1])
    assert site.calls == [BASE+'/robots.txt', BASE+new] and result['redirects']['counts'] == {}
    assert db.product(1) == after and db.c.execute('SELECT count(*) FROM source_products').fetchone() == total


def test_temporary_redirect_updates_the_card_and_keeps_its_address(db):
    paths = db.seed(1)
    before, new = db.product(1), db.path('temporary')
    result, _ = db.collect({BASE+paths[1]: (302, new, ''), BASE+new: card(new, db.number(1))}, [1])
    assert result['redirects']['counts'] == {'moved_temporary': 1}
    assert db.product(1) == before and db.urls(1)[BASE+paths[1]][1] is True
    assert db.urls(1)[BASE+new] == ('alias', False)


def test_moved_card_with_another_sku_waits_for_a_person(db):
    paths = db.seed(1)
    db.c.execute("UPDATE source_products SET sku='OLD-777' WHERE id=%s", (db.product(1)[0],))
    state, new = (db.product(1), db.urls(1)), db.path('other-goods')
    result, _ = db.collect({BASE+paths[1]: (301, new, ''), BASE+new: card(new, db.number(1))}, [1])
    assert result['quarantined'][0]['isolation']['reason'].endswith('SKU_CHANGED') and result['sql_committed'] == 0
    assert (db.product(1), db.urls(1)) == state


def test_address_of_another_card_is_never_taken(db):
    paths = db.seed(1, 2)
    states = db.product(1), db.product(2), db.urls(1), db.urls(2)
    # Card 2 is not in this queue, but its address is known: the ID alone is not enough.
    result, _ = db.collect({BASE+paths[1]: (301, paths[2], ''), BASE+paths[2]: card(paths[2], db.number(1))}, [1])
    assert result['redirects']['counts'] == {'duplicate': 1}, result['quarantined']
    assert 'ADDRESS_BELONGS_TO_ANOTHER_CARD' in result['quarantined'][0]['isolation']['reason']
    assert (db.product(1), db.product(2), db.urls(1), db.urls(2)) == states


def test_category_target_changes_nothing_in_the_database(db):
    paths = db.seed(1)
    state = db.product(1), db.urls(1), db.c.execute('SELECT count(*) FROM source_products').fetchone()
    category = '/catalog/professionalnaya_seriya/'
    result, _ = db.collect({BASE+paths[1]: (301, category, ''), BASE+category: (200, None, CATEGORY)}, [1])
    assert result['redirects']['counts'] == {'not_product': 1}
    assert (db.product(1), db.urls(1), db.c.execute('SELECT count(*) FROM source_products').fetchone()) == state


def test_mirror_run_updates_the_same_card_and_pins_nothing(db):
    paths = db.seed(1)
    db.link(1)
    before = db.product(1)
    section = {'domains': {'official': 'www.stanki.ru', 'preferred': 'kami-stanki.ru', 'failover': True, 'mirrors': [confirmed()]}}
    db.c.execute('UPDATE suppliers SET crawl_settings=crawl_settings||%s::jsonb WHERE id=%s', (json.dumps({'source_access': section}), db.supplier))
    db.c.execute("""INSERT INTO crawl_runs(supplier_id,crawl_type,status,started_at,finished_at,metadata) VALUES(%s,'full','partial',now(),now(),%s::jsonb)""",
                 (db.supplier, json.dumps({'source_runtime': {'domain': {'active': 'kami-stanki.ru', 'failure': 'DOMAIN_DNS_FAILED'}}})))
    view = db.store.source_access(db.supplier)
    assert (view['next']['host'], view['next']['failed_host']) == ('www.stanki.ru', 'kami-stanki.ru')
    result, site = db.collect({MIRROR+'/robots.txt': ROBOTS, MIRROR+paths[1]: card(paths[1], db.number(1), MIRROR)}, [1])
    assert site.calls == [MIRROR+'/robots.txt', MIRROR+paths[1]] and result['sql_committed'] == 1, result
    assert db.product(1) == before and db.urls(1)[MIRROR+paths[1]] == ('alias', False)
    assert db.urls(1)[BASE+paths[1]] == ('canonical', True)
    assert result['quality']['reason'] == 'NOT_THE_MAIN_DOMAIN'


# --- Quality and missing cards --------------------------------------------------------

def missing(db, n):
    return db.c.execute('SELECT consecutive_confirmed,state FROM missing_observations WHERE source_product_id=%s', (db.product(n)[0],)).fetchone()


def pages(db, paths, *, gone=(), broken=()):
    routes = {BASE+p: card(p, db.number(n)) for n, p in paths.items()}
    routes.update({BASE+paths[n]: (404, None, 'gone') for n in gone})
    routes.update({BASE+paths[n]: (301, '/catalog/section/', '') for n in broken})
    routes[BASE+'/catalog/section/'] = (200, None, CATEGORY)
    return routes


def test_three_full_runs_reach_the_candidate_and_seen_resets_it(db):
    paths = db.seed(1, 2, 3)
    for confirmed_times, state in ((1, 'WATCH'), (2, 'WARNING'), (3, 'MISSING_CANDIDATE'), (4, 'MISSING_CANDIDATE')):
        result, _ = db.collect(pages(db, paths, gone=[3]), [1, 2, 3])
        assert result['quality']['status'] == 'RECORDED', result['quality']
        assert missing(db, 3) == (confirmed_times, state)
    product = db.product(3)
    assert product[5] is True and product[6] == 0 and result['deactivation_allowed'] is False
    result, _ = db.collect(pages(db, paths), [1, 2, 3])
    assert missing(db, 3) == (0, 'ACTIVE') and result['quality']['products_seen'] == 3


def test_redirect_pilot_and_stopped_run_never_count(db):
    paths = db.seed(1, 2, 3)
    result, _ = db.collect(pages(db, paths, broken=[3]), [1, 2, 3])
    assert result['quality']['gone'] == 0 and missing(db, 3)[0] == 0
    # A pilot: two of the three known cards.
    with db.c.cursor() as q:
        access = freeze_for_job(q, db.supplier, 'kami', db.crawl())
    from universal_supplier.control_plane.run_quality import comparable
    original = {'mode': 'REFRESH', 'entries': [1, 2], 'canary': {'selected': 2, 'total_known': 3}}
    fine = {'termination_reason': None, 'error_details': [], 'resume_uncertain': [], 'remaining': 0, 'deferred': 0}
    assert comparable(original, fine, access) == 'LIMITED_SCOPE'
    original['entries'], original['canary']['selected'] = [1, 2, 3], 3
    assert comparable(original, fine, access) is None
    assert comparable(original, {**fine, 'deferred': 1}, access) == 'QUEUE_NOT_FINISHED'
    assert comparable(original, {**fine, 'termination_reason': 'SOURCE_BLOCKED_HTTP_403'}, access) == 'RUN_STOPPED'
    assert comparable({**original, 'mode': 'DISCOVERY'}, fine, access) == 'NOT_A_REFRESH'


def test_collapse_is_an_anomaly_and_blocks_the_missing_counter(db):
    paths = db.seed(1, 2, 3)
    db.collect(pages(db, paths), [1, 2, 3])
    result, _ = db.collect(pages(db, paths, gone=[2, 3]), [1, 2, 3])
    quality = result['quality']
    assert quality['critical'] and quality['codes'] == ['CRAWL_COUNT_COLLAPSE'] and not quality['missing_counted']
    assert missing(db, 3)[0] == missing(db, 2)[0] == 0 and db.product(3)[5] is True
    # The broken run is not a new base: the next good one is compared with the last good one.
    result, _ = db.collect(pages(db, paths), [1, 2, 3])
    assert result['quality']['previous_seen'] == 3 and not result['quality']['critical']


def test_one_queue_is_one_confirmation(db):
    from universal_supplier.control_plane.run_quality import record, summarize
    db.seed(1, 2, 3)
    entries = [{'url': str(n), 'source_product_id': db.product(n)[0]} for n in (1, 2, 3)]
    terminal = {e['url']: {'state': 'COMMITTED', 'receipt': {}} for e in entries}
    terminal['1'] = {'state': 'QUARANTINED', 'receipt': {'isolation': {'category': 'http'}, 'http_evidence': {'http_status': 404}}}
    summary = summarize({'entries': entries}, terminal,
                        {n: [dict.fromkeys(('price', 'sku', 'brand', 'property', 'image', 'category'), True) | {'description': False}] for n in '23'})
    run_id = db.c.execute('SELECT max(id) FROM crawl_runs WHERE supplier_id=%s', (db.supplier,)).fetchone()[0]
    answers = []
    for _ in range(2):
        with db.c.transaction(), db.c.cursor() as q:
            answers.append(record(q, supplier_id=db.supplier, run_id=run_id, owner=990000+run_id, host='kami-stanki.ru', base_url=BASE+'/',
                                  summary=summary, crawl_settings={}, observed_at=datetime.now(timezone.utc), count_missing=True)['status'])
    assert answers == ['RECORDED', 'ALREADY_RECORDED'] and missing(db, 1)[0] == 1


# --- Pages ------------------------------------------------------------------------------

@pytest.fixture
def pages_as(db):
    import re
    from fastapi.testclient import TestClient
    from test_automation_admin import PASSWORD
    from universal_supplier.control_plane.admin_store import InMemoryAdminStore
    from universal_supplier.control_plane.security import hash_password
    from universal_supplier.control_plane.web import create_app

    def go(role):
        user = {'id': db.actor, 'username': 'qa', 'display_name': 'QA', 'role': role, 'is_active': True, 'password_hash': hash_password(PASSWORD)}
        app = create_app(store=db.store, admin_store=InMemoryAdminStore([user]), auth_required=True, session_secret='qa-source-access-session-secret-long')
        client = TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'})
        assert client.post('/login', data={'username': 'qa', 'password': PASSWORD}, follow_redirects=False).status_code == 303

        def post(path, csrf=None, **values):
            token = re.search(r'name="csrf_token" value="([^"]+)"', client.get('/settings').text)
            return client.post(path, data={'csrf_token': csrf if csrf is not None else token.group(1) if token else '', **values}, follow_redirects=False)
        client.send_form = post
        return client
    return go


def test_administrator_saves_the_rules_on_the_pages(db, pages_as):
    client = pages_as('ADMIN')
    page = client.get('/settings').text
    assert 'id="redirects"' in page and 'name="max_hops"' in page
    revision = str(db.store.redirect_settings()['revision'])
    for bad in ('-1', '11', '1.5', 'много', ''):
        answer = client.send_form('/settings/redirects', revision=revision, follow='true', max_hops=bad)
        assert answer.status_code != 303 and 'не сохранено' in answer.text
    assert client.send_form('/settings/redirects', csrf='wrong', revision=revision, follow='true', max_hops='4').status_code == 403
    assert str(db.store.redirect_settings()['revision']) == revision
    assert client.send_form('/settings/redirects', revision=revision, follow='true', max_hops='4').status_code == 303
    assert client.send_form('/settings/redirects', revision=revision, follow='true', max_hops='3').status_code != 303  # Stale page.
    path = f'/suppliers/{db.supplier}'
    page = client.get(path+'/parsing').text
    assert 'до 4 переходов на один адрес' in page and 'общие настройки' in page and 'www.stanki.ru' in page and 'Не проверялось' in page
    assert client.send_form(path+'/redirects', revision='0', mode='custom', follow='true', max_hops='1').status_code == 303
    assert 'свои настройки поставщика' in client.get(path+'/parsing').text
    assert client.send_form(path+'/domains', revision='1', official='www.stanki.ru', mirror_host_0='www.stanki.ru', mirror_priority_0='10').status_code == 303
    refused = client.send_form(path+'/domains', revision='2', official='www.stanki.ru', mirror_host_0='www.stanki.ru', mirror_enabled_0='true')
    assert refused.status_code != 303 and 'сначала нужно проверить' in refused.text
    refused = client.send_form(path+'/domains/activate', revision='2', host='www.stanki.ru')
    assert refused.status_code != 303 and 'Сначала проверьте' in refused.text
    db.monkeypatch.setenv('STERBRUST_MANUAL_COLLECTION_ENABLED', 'NO')
    refused = client.send_form(path+'/domains/check', revision='2', host='www.stanki.ru')
    assert refused.status_code != 303 and 'выключены на сервере' in refused.text


@pytest.mark.parametrize('role', ['OPERATOR', 'VIEWER'])
def test_other_roles_see_the_rules_and_cannot_change_them(db, pages_as, role):
    client, path = pages_as(role), f'/suppliers/{db.supplier}'
    before = db.crawl(), db.store.redirect_settings()
    for url, values in (('/settings/redirects', {'max_hops': '1'}), (path+'/redirects', {'mode': 'global'}), (path+'/domains', {}),
                        (path+'/domains/activate', {'host': 'www.stanki.ru'}), (path+'/domains/check', {'host': 'www.stanki.ru'})):
        assert client.send_form(url, revision='0', **values).status_code == 403
    assert (db.crawl(), db.store.redirect_settings()) == before


def test_run_page_filters_and_pages_the_redirects(db, pages_as):
    numbers = range(1, 56)
    paths = db.seed(*numbers)
    category, moved = '/catalog/professionalnaya_seriya/', {n: db.path(f'new{n}') for n in numbers if n > 2}
    routes = {BASE+paths[n]: (301, moved.get(n, category), '') for n in numbers}
    routes |= {BASE+p: card(p, db.number(n)) for n, p in moved.items()} | {BASE+category: (200, None, CATEGORY)}
    result, _ = db.collect(routes, numbers)
    assert result['redirects']['counts'] == {'moved': 53, 'not_product': 2}
    db.c.execute("""UPDATE crawl_runs SET status='partial',finished_at=now(),metadata=metadata||jsonb_build_object('source_runtime',%s::jsonb)
        WHERE id=%s""", (json.dumps(result, default=str), db.backend.run_id))
    client, url = pages_as('OPERATOR'), f'/runs/{db.backend.run_id}'
    first, second = client.get(url).text, client.get(url+'?redirect_page=2').text
    assert 'Обработано адресов карточек</dt><dd>55' in first and 'Страница 1 из 2' in first and 'Страница 2 из 2' in second
    section = first[first.index('id="redirects"'):]
    assert section.count('· переходов:') == 50 and BASE+paths[1] in section
    only = client.get(url+'?redirects=not_product').text
    only = only[only.index('id="redirects"'):]
    assert only.count('· переходов:') == 2 and BASE+paths[2] in only and moved[3] not in only
    assert client.get(url+'?redirects=<script>&redirect_page=999').status_code == 200
