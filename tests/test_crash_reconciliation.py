"""Crash reconciliation: in-flight claims re-enter the queue only with proof."""
from datetime import datetime, timezone

import pytest

from universal_supplier.control_plane import crash_reconciliation
from universal_supplier.control_plane.source_resume import SourceCheckpoint, classify

SOURCE = 'vekprom'; SHA = 'a' * 64; JOB = 12; RUN = 40
ORIGIN = {'source': SOURCE, 'job_id': JOB, 'manifest_sha256': SHA}
STARTED = datetime(2026, 11, 30, 10, 42, tzinfo=timezone.utc)
A = 'https://vekprom.ru/catalog/a/'; B = 'https://vekprom.ru/catalog/b/'


def valid(url):
    if not url.startswith('https://vekprom.ru/'):
        raise ValueError('namespace')


def checkpoint(root):
    return SourceCheckpoint(root, SOURCE, JOB, SHA, validator=valid, lease_acquired=True)


def crashed(root):
    cp = checkpoint(root); cp.add_urls([A, B]); cp.claim_batch(2)
    return cp


def proof(kind='PRODUCT_SQL_ABSENT'):
    return {'kind': kind, 'sql_absent': True, 'run_id': RUN, 'run_started_at': STARTED.isoformat()}


def test_proven_claim_returns_to_front_of_queue_with_proof_in_history(tmp_path):
    cp = crashed(tmp_path)
    cp.reconcile_crashed_claims({A: proof()})
    reopened = checkpoint(tmp_path)
    assert reopened.state['frontier'][0] == A and A not in reopened.state['inflight']
    assert B in reopened.state['inflight']
    item = reopened.state['terminal'][A]
    assert item['state'] == 'NOT_REQUESTED' and item['receipt']['transport_started'] is None
    assert item['receipt']['crash_reconciliation'] == proof() and item['history'][-1] == item['receipt']
    # The reconciled receipt is a valid NOT_REQUESTED receipt for resume planning.
    rows = classify([{'url': A}], [item['receipt']], lambda e, r: 'NOT_FOUND',
                    source=SOURCE, parent_job_id=JOB, manifest_sha256=SHA)
    assert rows[0]['state'] == 'NOT_REQUESTED'


@pytest.mark.parametrize('bad', [None, {}, {**proof(), 'sql_absent': False}, {**proof(), 'kind': 'GUESS'},
                                 {'kind': 'PRODUCT_SQL_ABSENT'}])
def test_claim_without_valid_proof_stays_in_flight(tmp_path, bad):
    cp = crashed(tmp_path)
    with pytest.raises(ValueError, match='CRASH_RECONCILIATION_PROOF_REQUIRED'):
        cp.reconcile_crashed_claims({A: bad})
    assert set(checkpoint(tmp_path).state['inflight']) == {A, B}


def test_url_not_in_flight_is_refused(tmp_path):
    cp = checkpoint(tmp_path); cp.add_urls([A])
    with pytest.raises(ValueError, match='CRASH_RECONCILIATION_PROOF_REQUIRED'):
        cp.reconcile_crashed_claims({A: proof()})


class Cursor:
    """SQL fake: (capture_exists, product_touched) per URL."""
    def __init__(self, answers):
        self.answers = answers; self.calls = []
    def execute(self, sql, params):
        self.calls.append(params); self.last = params
    def fetchone(self):
        url = next(u for u in self.last['urls'] if u in self.answers)
        return self.answers[url]


def test_reconcile_requeues_only_sql_absent_products_and_all_discovery_nodes(tmp_path, monkeypatch):
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(tmp_path))
    crashed(tmp_path)
    node = 'https://vekprom.ru/catalog/'
    from universal_supplier.control_plane import source_discovery
    monkeypatch.setattr(source_discovery, 'validate_node', lambda code, url: valid(url))
    discovery = SourceCheckpoint(tmp_path / 'discovery', SOURCE, JOB, SHA, validator=valid, lease_acquired=True)
    discovery.add_urls([node]); discovery.claim_batch(1)
    from universal_supplier.control_plane import source_jobs
    monkeypatch.setattr(source_jobs, 'validate_url', lambda code, url: valid(url))
    cursor = Cursor({A: (False, False), B: (True, False)})
    out = crash_reconciliation.reconcile(cursor, SOURCE, JOB, SHA, RUN, STARTED)
    assert sorted(out['requeued']) == sorted([A, node]) and out['still_uncertain'] == [B]
    assert all(c['started'] == STARTED and c['run'] == RUN and c['code'] == SOURCE for c in cursor.calls)
    product = checkpoint(tmp_path)
    assert product.state['frontier'][0] == A and set(product.state['inflight']) == {B}
    reopened = SourceCheckpoint(tmp_path / 'discovery', SOURCE, JOB, SHA, validator=valid, lease_acquired=True)
    assert reopened.state['frontier'] == [node] and not reopened.state['inflight']
    assert reopened.state['terminal'][node]['receipt']['crash_reconciliation']['kind'] == 'DISCOVERY_NODE_WRITES_NO_SQL'


def test_reconcile_never_creates_missing_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv('SOURCE_RUNNER_EVIDENCE_ROOT', str(tmp_path))
    out = crash_reconciliation.reconcile(Cursor({}), SOURCE, JOB, SHA, RUN, STARTED)
    assert out == {'requeued': [], 'still_uncertain': []}
    assert not list(tmp_path.rglob('checkpoint.json'))


def test_probe_binds_discovered_entry_without_source_product_id_by_url():
    from universal_supplier.control_plane.source_backend import SourceBackend
    from universal_supplier.control_plane.source_resume import digest
    source_input = {'format': 'source-runtime-input/v1'}
    class Q:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params): self.sql = sql; self.params = params
        def fetchone(self): return Q.row
    class Conn:
        def cursor(self): return Q.instance
    Q.instance = Q()
    backend = SourceBackend.__new__(SourceBackend); backend.code = 'optimum'
    backend.repo = type('R', (), {'connection': Conn()})()
    receipt = {'url': A, 'state': 'NOT_REQUESTED', 'wire_evidence': {'job_id': JOB},
               'origin': {**ORIGIN, 'manifest_sha256': digest(source_input)}}
    import universal_supplier.control_plane.manual_saved_recovery as saved
    original = saved.proven_wire_refusal
    saved.proven_wire_refusal = lambda r, e: True
    try:
        entry = {'url': A}  # DISCOVERY: no source_product_id yet
        Q.row = (source_input, False, False)
        assert backend.probe(entry, receipt) == 'NOT_FOUND'
        assert Q.instance.params == {'url': A, 'job': JOB, 'code': 'optimum'}
        Q.row = (source_input, True, False)
        assert backend.probe(entry, receipt) == 'UNKNOWN'
        Q.row = (source_input, False, True)
        assert backend.probe(entry, receipt) == 'UNKNOWN'
    finally:
        saved.proven_wire_refusal = original


def test_parallel_cap_from_environment(monkeypatch):
    from universal_supplier.control_plane.manual_collection import parallel_cap, parallel_limit
    from universal_supplier.control_plane.source_jobs import RUNTIME_SOURCES
    monkeypatch.delenv('STERBRUST_MAX_PARALLEL_SUPPLIERS', raising=False)
    assert parallel_cap() == len(RUNTIME_SOURCES)
    monkeypatch.setenv('STERBRUST_MAX_PARALLEL_SUPPLIERS', '4')
    assert parallel_cap() == 4 and parallel_limit(4) == 4
    with pytest.raises(ValueError, match='от 1 до 4'):
        parallel_limit(5)
    for bad in ('0', '-1', 'x', ''):
        monkeypatch.setenv('STERBRUST_MAX_PARALLEL_SUPPLIERS', bad)
        assert parallel_cap() == len(RUNTIME_SOURCES)
    monkeypatch.setenv('STERBRUST_MAX_PARALLEL_SUPPLIERS', '999')
    assert parallel_cap() == len(RUNTIME_SOURCES)
