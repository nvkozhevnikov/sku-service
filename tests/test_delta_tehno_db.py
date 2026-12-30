"""Delta-Tehno from the panel button to the saved card on a real scratch PostgreSQL (CI postgres job only).

The pages, the queue, the worker, the collector and the SQL writer are real.
Only the supplier site is replaced below the HTTP client; matching is not started.
"""
import csv
import io
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from source_access_site import Site
from test_automation_admin import PASSWORD
from test_delta_tehno import INDEX, PAGES, SERVICE, urlset
from test_kami_lifecycle_db import DB, scratch_config
from universal_supplier.adapters import delta_tehno as delta
from universal_supplier.control_plane import manual_collection, source_canary, source_runtime
from universal_supplier.control_plane.admin_store import PostgresAdminStore
from universal_supplier.control_plane.orchestrator import Orchestrator
from universal_supplier.control_plane.queue import PostgresJobQueue
from universal_supplier.control_plane.security import hash_password
from universal_supplier.control_plane.source_backend import SourceBackend
from universal_supplier.control_plane.store import PostgresControlPlaneStore
from universal_supplier.control_plane.web import create_app
from universal_supplier.postgres import PostgresRepository

MIGRATION = Path(__file__).resolve().parents[1]/'migrations/039_delta_tehno_supplier.sql'
SECRET = 'qa-delta-tehno-session-secret-long-enough'
CARDS = {f'{delta.BASE}/product/{page.stem}.html': page.read_text() for page in PAGES}
OTHER_ROWS = """SELECT coalesce(md5(string_agg(t::text,'|' ORDER BY t::text)),''),count(*) FROM {table} t
    WHERE {key} IN (SELECT {column} FROM source_products WHERE supplier_id<>%s)"""


class DeltaSite(Site):
    """Saved cards with an invented service block; XML has its own type."""

    def __init__(self, monkeypatch, cards, stop_after=None, on_stop=None):
        self.stop_after, self.on_stop = stop_after, on_stop
        page = {url: (200, None, html.replace('</body>', SERVICE + '</body>')) for url, html in cards.items()}
        super().__init__(monkeypatch, {delta.BASE + '/robots.txt': (200, None, 'User-agent: *\nDisallow: /search\n'),
                                       delta.BASE + delta.ROOT: (200, None, INDEX.decode()),
                                       delta.BASE + delta.CATALOG: (200, None, urlset(*cards).decode()), **page})

    @property
    def products(self):
        return [url for url in self.calls if '/product/' in url]

    def open(self, request):
        response = super().open(request)
        if request.full_url.endswith('.xml'):
            response.headers.replace_header('Content-Type', 'application/xml')
        if self.stop_after and len(self.products) == self.stop_after:
            self.on_stop()
        return response


class Panel:
    def __init__(self, config, connection, monkeypatch, evidence):
        self.config, self.c, self.monkeypatch, self.evidence = config, connection, monkeypatch, evidence
        self.supplier = connection.execute("SELECT id FROM suppliers WHERE code='delta_tehno'").fetchone()[0]
        self.queue, self.launched = PostgresJobQueue(config), []

    def login(self, role):
        name = 'delta-' + uuid4().hex[:12]
        self.c.execute('INSERT INTO app_users(username,display_name,password_hash,role) VALUES(%s,%s,%s,%s)',
                       (name, 'QA', hash_password(PASSWORD), role))
        app = create_app(store=PostgresControlPlaneStore(self.config), queue=self.queue, auth_required=True, session_secret=SECRET,
                         admin_store=PostgresAdminStore(self.config), manual_launcher=self.launched.append)
        client = TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'})
        assert client.post('/login', data={'username': name, 'password': PASSWORD}, follow_redirects=False).status_code == 303
        return client

    def post(self, client, path, **data):
        page = client.get(f'/suppliers/{self.supplier}').text
        token = re.search(r'name="csrf_token" value="([^"]+)"', page)
        return client.post(f'/suppliers/{self.supplier}/{path}', data={'csrf_token': token[1] if token else '', **data}, follow_redirects=False)

    def revision(self):
        return PostgresControlPlaneStore(self.config).parsing_settings(self.supplier)['revision']

    def start(self, client, mode, limit=None, **data):
        if limit is not None:
            data['max_products'] = str(limit)
        return self.post(client, 'manual-start', collection_mode=mode, revision=str(self.revision()), **data)

    def work(self, site):
        """The launched worker: the same claim and the same signed job, without a new process."""
        job_id = self.launched.pop()
        job = self.queue.claim_next(job_id=job_id, manual_validator=lambda snapshot: manual_collection.verify(snapshot, SECRET))
        real = source_runtime.run_source
        worker, token = Orchestrator(self.config, queue=self.queue), manual_collection.MANUAL_EXECUTION.set(job_id)
        try:
            with self.monkeypatch.context() as patch:
                patch.setenv('STERBRUST_APPROVED_HOST_POLICIES', json.dumps(job.settings_snapshot['manual_collection']['policies']))
                patch.setattr(source_runtime, 'run_source', lambda *a, **k: real(*a, **{**k, 'clock': site.clock}))
                worker._run_job(job)
        finally:
            manual_collection.MANUAL_EXECUTION.reset(token)
            worker.pool.shutdown(wait=True)
        status, error, metadata = self.c.execute("""SELECT j.status,j.error_message,r.metadata FROM crawl_jobs j
            LEFT JOIN crawl_runs r ON r.id=j.crawl_run_id WHERE j.id=%s""", (job_id,)).fetchone()
        assert metadata, error
        return job_id, status, metadata['source_runtime']

    def saved(self):
        return self.c.execute("""SELECT external_id,id,coalesce(canonical_url,source_url) FROM source_products
            WHERE supplier_id=%s ORDER BY external_id""", (self.supplier,)).fetchall()

    def linked_card_of_another_source(self):
        supplier = self.c.execute("SELECT id FROM suppliers WHERE code='yumz'").fetchone()[0]
        catalog = self.c.execute("INSERT INTO catalog_products(name) VALUES('Scratch linked') RETURNING id").fetchone()[0]
        product = self.c.execute("""INSERT INTO source_products(supplier_id,catalog_product_id,external_id,external_id_is_stable,name,source_url,raw_data,
            first_seen_at,last_seen_at) VALUES(%s,%s,%s,true,'Scratch linked','https://yumz.group/catalog/scratch/','{}',now(),now()) RETURNING id""", (supplier, catalog, uuid4().hex)).fetchone()[0]
        self.c.execute("""INSERT INTO offers(supplier_id,source_product_id,external_offer_id,external_id_is_stable,offer_kind,title,price,currency,raw_data,
            first_seen_at,last_seen_at) VALUES(%s,%s,%s,true,'default','Scratch linked',100,'RUB','{}',now(),now())""", (supplier, product, uuid4().hex))

    def others(self):
        """Fingerprint of every row of the other sources."""
        tables = [('source_products', 'id', 'id'), ('offers', 'source_product_id', 'id')]
        return [self.c.execute(OTHER_ROWS.format(table=t, key=k, column=c), (self.supplier,)).fetchone() for t, k, c in tables] + [
            self.c.execute("SELECT md5(string_agg(s::text,'|' ORDER BY id)) FROM suppliers s WHERE id<>%s", (self.supplier,)).fetchone(),
            self.c.execute("SELECT md5(coalesce(string_agg(p::text,'|' ORDER BY p::text),'')),count(*) FROM product_matches p").fetchone()]


@pytest.fixture
def panel(monkeypatch, tmp_path):
    if os.environ.get('KAMI_LIFECYCLE_TEST_DB') != DB:
        pytest.skip('Explicit scratch DB opt-in required; never use RC')
    for name in ('STERBRUST_SOURCE_RUNTIME_ENABLED', 'STERBRUST_ALLOW_SUPPLIER_HTTP', 'STERBRUST_ALLOW_SOURCE_WRITES',
                 'STERBRUST_MANUAL_COLLECTION_ENABLED'):
        monkeypatch.setenv(name, 'YES')
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(tmp_path/'evidence'))
    config = scratch_config()
    # The guards name the live cluster; the scratch one takes its place.
    monkeypatch.setattr(source_canary, 'DATABASE', (config.host, config.port, config.dbname))
    monkeypatch.setattr(source_canary, 'validate_connection', lambda connection: None)
    monkeypatch.setattr(SourceBackend, 'matching', lambda self, ids: {'status': 'succeeded', 'matching_applied': False})
    repo = PostgresRepository(config)
    row = repo.connection.execute("SELECT enabled,crawl_settings,rate_settings FROM suppliers WHERE code='delta_tehno'").fetchone()
    yield Panel(config, repo.connection, monkeypatch, tmp_path/'evidence')
    repo.connection.execute("UPDATE suppliers SET enabled=%s,crawl_settings=%s::jsonb,rate_settings=%s::jsonb WHERE code='delta_tehno'",
                            (row[0], json.dumps(row[1]), json.dumps(row[2])))
    repo.close()


def test_migration_adds_a_disabled_source_and_never_resets_it(panel):
    read = "SELECT enabled,transport_mode,crawl_settings,rate_settings,id FROM suppliers WHERE code='delta_tehno'"
    before, others = panel.c.execute(read).fetchone(), panel.others()
    assert before[:2] == (False, 'direct') and before[2]['max_discovery_pages'] == 20
    assert (before[3]['max_concurrency'], before[3]['min_request_interval_seconds'], before[3]['max_attempts']) == (1, 2, 1)
    panel.c.execute("""UPDATE suppliers SET enabled=true,rate_settings=rate_settings||'{"min_request_interval_seconds":7}' WHERE code='delta_tehno'""")
    changed = panel.c.execute(read).fetchone()
    panel.c.execute(MIGRATION.read_text(encoding='utf-8'))
    assert panel.c.execute(read).fetchone() == changed and panel.others() == others


def test_only_allowed_people_start_and_the_disabled_source_stays_disabled(panel):
    for role in ('VIEWER', 'OPERATOR'):
        assert panel.start(panel.login(role), 'DISCOVERY', 25).status_code in (400, 403, 409)
    enabled, jobs = panel.c.execute('SELECT enabled,(SELECT count(*) FROM crawl_jobs WHERE supplier_id=s.id) FROM suppliers s WHERE id=%s',
                                    (panel.supplier,)).fetchone()
    assert enabled is False and jobs == 0 and not panel.launched


def test_operator_starts_an_enabled_source_with_a_confirmed_pace(panel):
    store = PostgresControlPlaneStore(panel.config)
    store.set_supplier_enabled(panel.supplier, True)
    operator = panel.login('OPERATOR')
    assert panel.start(operator, 'DISCOVERY', 25).status_code != 303 and not panel.launched  # The pace is not confirmed yet.
    item = store.parsing_settings(panel.supplier)
    store.approve_parsing_host(panel.supplier, item['revision'], item['host_policy_sha256'])
    assert panel.start(panel.login('VIEWER'), 'DISCOVERY', 25).status_code == 403 and not panel.launched
    answer = panel.start(operator, 'DISCOVERY', 25)
    assert answer.status_code == 303 and len(panel.launched) == 1, answer.text
    panel.post(operator, 'recover-queued-job', job_id=str(panel.launched[0]), action='cancel')
    assert panel.c.execute('SELECT status FROM crawl_jobs WHERE id=%s', (panel.launched[0],)).fetchone()[0] != 'queued'


def test_pilot_stop_resume_repeat_refresh_and_pages(panel):
    assert not panel.saved(), 'Captures are append-only: this test needs a freshly migrated scratch database'
    panel.linked_card_of_another_source()
    others = panel.others()
    assert others[0][1] and others[1][1]
    before = panel.c.execute('SELECT coalesce(max(id),0) FROM audit_events').fetchone()[0]
    admin = panel.login('ADMIN')
    assert 'Дельта-Техно' in admin.get('/suppliers').text
    pace = {'delay_min_seconds': '2', 'delay_max_seconds': '3'}

    # 1. The first pass is stopped after ten cards by the button.
    assert panel.start(admin, 'DISCOVERY', 25, **pace).status_code == 303
    first = panel.launched[-1]
    site = DeltaSite(panel.monkeypatch, CARDS, 10,
                     lambda: panel.post(admin, 'stop-source', job_id=str(first)).status_code == 303 or pytest.fail('stop refused'))
    _, status, result = panel.work(site)
    assert result['termination_reason'] == 'OPERATOR_STOP' and 0 < len(panel.saved()) < 25, (status, result)
    assert all(b - a >= 2 for a, b in zip(site.started, site.started[1:]))

    # 2. RESUME takes the rest of the same queue.
    part = panel.saved()
    assert panel.start(admin, 'RESUME', resume_job_id=str(first)).status_code == 303
    rest = DeltaSite(panel.monkeypatch, CARDS)
    _, status, result = panel.work(rest)
    rows = panel.saved()
    assert status == 'succeeded' and len(rows) == 25 and set(part) <= set(rows), result
    assert set(site.products) | set(rest.products) == set(CARDS) and len(rest.products) <= 25 - len(part)
    assert result['quarantined'] == [] and result['deactivation_allowed'] is False

    # 3. The same pages again: no new card. Then a refresh of all known cards: the same rows.
    assert panel.start(admin, 'DISCOVERY', 25, **pace).status_code == 303
    again = DeltaSite(panel.monkeypatch, CARDS)
    _, status, result = panel.work(again)
    assert (again.products, panel.saved()) == ([], rows), result
    assert panel.start(admin, 'REFRESH', 25, **pace).status_code == 303
    refresh = DeltaSite(panel.monkeypatch, CARDS)
    _, status, result = panel.work(refresh)
    assert status == 'succeeded' and result['sql_committed'] == len(refresh.products) == 25 and panel.saved() == rows, result

    # 4. No trace of the service block in a file or in the database.
    files = [p for p in panel.evidence.rglob('*') if p.is_file()]
    assert sum(p.suffix == '.html' for p in files) >= 25
    assert not [p for p in files if b'FAKE_' in p.read_bytes() or b'hidden-777' in p.read_bytes()]
    raw = panel.c.execute('SELECT string_agg(raw_data::text,\'\') FROM source_products WHERE supplier_id=%s', (panel.supplier,)).fetchone()[0]
    assert 'FAKE_' not in raw and 'supplier_article' in raw and 'Ростов-на-Дону' in raw

    # 5. The etalon in the database and on the pages; the start is in the audit log.
    offer = panel.c.execute("""SELECT p.external_id,p.raw_data->'source_identity'->>'raw_model',o.price,o.old_price FROM source_products p JOIN offers o ON o.source_product_id=p.id
        WHERE p.supplier_id=%s AND p.external_id='500'""", (panel.supplier,)).fetchall()
    assert offer == [('500', 'DM-SТ-6F', 990000, 1070000)]
    page = admin.get('/products?supplier=delta_tehno&page_size=100').text
    assert 'DM-ST-6F' in page and page.count('/products/delta_tehno/') >= 25
    text = admin.get('/products/export.csv?supplier=delta_tehno').content.decode('utf-8-sig')
    assert len(list(csv.DictReader(io.StringIO(text), delimiter=csv.Sniffer().sniff(text.splitlines()[0]).delimiter))) == 25
    assert admin.get('/products/export.xlsx?supplier=delta_tehno').content[:2] == b'PK'
    for path in (f'/runs?job_id={first}', f'/api/jobs/{first}/progress', f'/suppliers/{panel.supplier}',
                 f'/suppliers/{panel.supplier}/parsing', '/review?supplier=delta_tehno'):
        assert admin.get(path).status_code == 200, path
    audit = panel.c.execute("SELECT count(*) FROM audit_events WHERE action='MANUAL_COLLECTION_APPROVED' AND entity_id=%s AND id>%s",
                            (str(panel.supplier), before))
    assert audit.fetchone()[0] == 4

    # 6. Nothing of the other sources has changed; a disabled source does not start for an operator.
    assert panel.others() == others
    panel.c.execute('UPDATE suppliers SET enabled=false WHERE id=%s', (panel.supplier,))
    assert panel.start(panel.login('OPERATOR'), 'REFRESH', 25).status_code != 303 and not panel.launched
