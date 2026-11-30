"""Pinned database identities and baseline counts live only in universal_supplier/pinned.py."""
import re
from pathlib import Path

from universal_supplier import pinned

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("universal_supplier", "competitor_intel", "content_studio", "sterbrust_matching")
LITERALS = re.compile(
    r"55461|55447|rc_verify_vi_20261019|sterbrust_unified_rc_20261019|"
    r"7712806569708572710|7698346631476390904|7689025282387590508|[=!]=\s*1282\b")


def test_pinned_literals_are_not_repeated_in_package_code():
    offenders = []
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob("*.py")):
            if path == ROOT / "universal_supplier/pinned.py":
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if LITERALS.search(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}")
    assert offenders == []


def test_pinned_value_types_match_persisted_documents():
    # Job snapshots and approvals compare these exactly, including type.
    assert pinned.TARGET_ADDRESS == ("127.0.0.1", 55461, "rc_verify_vi_20261019")
    assert isinstance(pinned.TARGET_PORT, int) and isinstance(pinned.DEFAULT_SYSTEM_IDENTIFIER, str)
    assert isinstance(pinned.STAGE4_SYSTEM_ID, int)
    assert pinned.ORIGINAL_MAPPING_COUNT == 1282 and pinned.LIVE11_SOURCE_COUNT == 11
