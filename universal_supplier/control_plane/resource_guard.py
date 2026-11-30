"""Memory headroom for manual collection workers (Linux cgroup v2, then /proc).

A manual worker claims its job only when the container still has headroom;
otherwise the job keeps waiting in the queue exactly like a full parallel slot.
Each worker also records its peak memory in the run metadata, so the parallel
ceiling can be sized from facts.
"""
import os
import resource
from pathlib import Path

CGROUP = Path('/sys/fs/cgroup')
DEFAULT_MIN_FREE_MB = 1536


def min_free_mb():
    raw = os.environ.get('STERBRUST_MANUAL_MIN_FREE_MB', '')
    return int(raw) if raw.isdigit() else DEFAULT_MIN_FREE_MB


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def available_mb(cgroup=CGROUP, meminfo=Path('/proc/meminfo')):
    """Free memory for new workers in MiB, or None when it cannot be measured.

    With a cgroup limit: limit minus usage, where reclaimable file cache
    (inactive_file) does not count as used. Without a limit: MemAvailable.
    """
    limit, current = _read(cgroup / 'memory.max'), _read(cgroup / 'memory.current')
    if limit and limit != 'max' and limit.isdigit() and current and current.isdigit():
        inactive = 0
        for line in (_read(cgroup / 'memory.stat') or '').splitlines():
            key, _, value = line.partition(' ')
            if key == 'inactive_file' and value.isdigit():
                inactive = int(value)
        used = max(int(current) - inactive, 0)
        return max(int(limit) - used, 0) // 2**20
    for line in (_read(meminfo) or '').splitlines():
        if line.startswith('MemAvailable:'):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return None


def has_headroom(**kwargs):
    """Unknown memory (not Linux, no /proc) does not block: the slot limit still applies."""
    free = available_mb(**kwargs)
    return free is None or free >= min_free_mb()


def peak_rss_mb():
    """Peak resident memory of this worker and its finished children (Linux KiB units)."""
    own = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    children = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return round(max(own, children) / 1024)
