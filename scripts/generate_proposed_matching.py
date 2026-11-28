"""CLI: read-only commercial matching proposals against a pinned GET-only registry.

Logic lives in universal_supplier.commercial_proposals.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from universal_supplier.full_supplier_collection import FullManifest
from universal_supplier.matching_service import load_registry_from_csv
from universal_supplier.proposed_matching import proposal_summary
from universal_supplier.commercial_proposals import (
    EXPECTED_REGISTRY_SHA256, classify_with_manifest, prior_unresolved_urls, read_qa_rows,
)
from universal_supplier.postgres import PostgresConfig


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target", choices=("stage4_qa", "local_rc"), default="stage4_qa")
    parser.add_argument("--prior-review-report", type=Path, action="append", default=[])
    args = parser.parse_args()
    manifest = FullManifest.from_jsonable(json.loads(args.manifest.read_text(encoding="utf-8")))
    registry_sha = hashlib.sha256(args.registry.read_bytes()).hexdigest()
    if registry_sha != EXPECTED_REGISTRY_SHA256:
        raise RuntimeError("GET-only Sterbrust registry changed; matching stopped")
    registry = load_registry_from_csv(args.registry)
    if len(registry.products) != 57478:
        raise RuntimeError("active registry count changed")
    if args.target == "local_rc":
        config = PostgresConfig("127.0.0.1", 55449, "universal_supplier_server",
                                "rc_readonly", None, "disable")
        identity, records = read_qa_rows(config, expected_system_identifier=7691270601420084116)
    else:
        identity, records = read_qa_rows()
    rows, quarantined_count = classify_with_manifest(
        records, manifest, registry, prior_review_urls=prior_unresolved_urls(
            args.prior_review_report, manifest_sha256=manifest.sha256))
    body = {"generated_at": datetime.now(timezone.utc).isoformat(), "diagnostic_only": True,
            "qa_identity": identity, "manifest_sha256": manifest.sha256,
            "registry_sha256": registry_sha, "registry_active_products": len(registry.products),
            "summary": proposal_summary(rows), "out_of_manifest_review": quarantined_count, "rows": rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "rows": len(rows),
                      "summary": body["summary"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
