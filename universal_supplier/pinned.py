"""Pinned database identities and baseline counts: the one place for these values.

Approvals, receipts and job snapshots compare against these values exactly, so
types matter (port is int, the historical system identifier is a string).
A hash-pinned server deployment contract (deployment_contract.py) may replace
only the system identifier and PGDATA of the main target; host, port, database
and version stay fixed. Field names in persisted documents such as
``mappings1282`` or ``original1282_exact`` are a wire format and do not change.
"""

# Main PostgreSQL target (supplier + competitor runtime).
TARGET_HOST = "127.0.0.1"
TARGET_PORT = 55461
TARGET_DATABASE = "rc_verify_vi_20261019"
TARGET_PG_VERSION = "17.11"
TARGET_ADDRESS = (TARGET_HOST, TARGET_PORT, TARGET_DATABASE)
TARGET_RUNTIME_ROLE = "rc_runtime"

# Production Linux cluster (VM 103, PostgreSQL container, since 27.11.2026); the
# default when no deployment contract is set. The former Windows workstation
# cluster (7698346631476390904) is retired: jobs signed for it do not resume.
DEFAULT_SYSTEM_IDENTIFIER = "7712806569708572710"
DEFAULT_PGDATA = "/var/lib/postgresql/data"

# Unified RC database on the same cluster/port.
UNIFIED_RC_DATABASE = "sterbrust_unified_rc_20261019"

# Isolated Stage 4 commercial QA database (read-only diagnostics).
STAGE4_HOST = "127.0.0.1"
STAGE4_PORT = 55447
STAGE4_DATABASE = "stage4_commercial_qa"
STAGE4_ROLE = "stage4_runtime"
STAGE4_PG_VERSION = "17.11"
STAGE4_SYSTEM_ID = 7689025282387590508

# Baseline counts that approvals and recovery proofs pin.
ORIGINAL_MAPPING_COUNT = 1282   # existing Sterbrust mappings never silently retargeted
LIVE11_SOURCE_COUNT = 11        # sources in the frozen LIVE11 batch matrix
