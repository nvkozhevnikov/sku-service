"""Manual workers start only with memory headroom; peak memory is recorded."""
from contextlib import nullcontext

import pytest

from universal_supplier.control_plane import resource_guard as guard

GB = 2**30


def cgroup(tmp_path, limit, current, inactive=0):
    (tmp_path / 'memory.max').write_text(limit)
    (tmp_path / 'memory.current').write_text(str(current))
    (tmp_path / 'memory.stat').write_text(f'anon 1\ninactive_file {inactive}\nactive_file 2\n')
    return tmp_path


def test_cgroup_free_memory_excludes_reclaimable_file_cache(tmp_path):
    root = cgroup(tmp_path, str(9 * GB), 8 * GB, inactive=2 * GB)
    assert guard.available_mb(cgroup=root, meminfo=tmp_path / 'none') == 3 * 1024


def test_unlimited_cgroup_falls_back_to_meminfo(tmp_path):
    root = cgroup(tmp_path, 'max', 5 * GB)
    meminfo = tmp_path / 'meminfo'; meminfo.write_text('MemTotal: 12000000 kB\nMemAvailable: 2097152 kB\n')
    assert guard.available_mb(cgroup=root, meminfo=meminfo) == 2048


def test_unknown_memory_does_not_block(tmp_path):
    assert guard.available_mb(cgroup=tmp_path, meminfo=tmp_path / 'none') is None
    assert guard.has_headroom(cgroup=tmp_path, meminfo=tmp_path / 'none')


@pytest.mark.parametrize('free_gb,threshold,expected', [(3, None, True), (1, None, False), (1, '512', True), (1, 'x', False)])
def test_headroom_threshold_from_environment(tmp_path, monkeypatch, free_gb, threshold, expected):
    if threshold is None:
        monkeypatch.delenv('STERBRUST_MANUAL_MIN_FREE_MB', raising=False)
    else:
        monkeypatch.setenv('STERBRUST_MANUAL_MIN_FREE_MB', threshold)
    root = cgroup(tmp_path, str(9 * GB), (9 - free_gb) * GB)
    assert guard.has_headroom(cgroup=root, meminfo=tmp_path / 'none') is expected


def test_peak_rss_is_positive_integer_mb():
    peak = guard.peak_rss_mb()
    assert isinstance(peak, int) and peak > 0


class Claims:
    """Fake connection: `running` jobs in progress; stops right after the slot checks."""
    def __init__(self, running):
        self.running = running; self.sql = []
    def __call__(self): return self
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def transaction(self): return nullcontext()
    def cursor(self): return self
    def execute(self, sql, args=None): self.sql.append(sql)
    def fetchone(self):
        if 'count(*)' in self.sql[-1]: return (self.running,)
        raise StopAfterSlotChecks()


class StopAfterSlotChecks(Exception):
    pass


@pytest.mark.parametrize('running,headroom,claims', [(0, False, True), (2, False, False), (2, True, True)])
def test_manual_claim_waits_without_headroom_unless_queue_is_empty(monkeypatch, running, headroom, claims):
    from test_partner_pilot import CFG
    from universal_supplier.control_plane.queue import PostgresJobQueue
    monkeypatch.setattr(guard, 'has_headroom', lambda: headroom)
    monkeypatch.setenv('MAX_PARALLEL_SUPPLIER_JOBS', '4')
    queue = PostgresJobQueue(CFG); fake = Claims(running); queue._connect = fake
    try:
        result = queue.claim_next(job_id=7, manual_validator=lambda s: {})
    except Exception:
        result = 'STOPPED_IN_FAKE'  # later claim steps need a real database
    went_past_slot_checks = len(fake.sql) > 2  # advisory lock + running count
    assert went_past_slot_checks is claims
    if not claims:
        assert result is None
