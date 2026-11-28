"""CLI: create reproducible diagnostic XML/CSV/JSON from pinned QA matching evidence.

Logic lives in universal_supplier.commercial_proposals.

No PostgreSQL write, ESOL import, canonical selection or Bitrix request.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from universal_supplier.commercial_proposals import generate


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--matching", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--sections", type=Path, required=True)
    parser.add_argument("--run1-report", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--capture-report", type=Path, action="append", default=[])
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(generate(matching_path=args.matching, registry_path=args.registry,
                              sections_path=args.sections, run1_report_path=args.run1_report,
                              output_dir=args.output_dir, manifest_path=args.manifest,
                              capture_report_paths=args.capture_report), ensure_ascii=False))


if __name__ == "__main__":
    main()
