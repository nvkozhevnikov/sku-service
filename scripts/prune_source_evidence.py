#!/usr/bin/env python3
"""Free disk space taken by raw HTML captures of old source-runner jobs.

Evidence layout: ``<root>/<source>/job-<id>/{captures,responses,transport-errors,
input.json,checkpoint.json,result.json,manifest*.json}``.

Only ``captures/`` and ``responses/`` of a job are removed.  A job keeps them when

* it is one of the newest ``--keep-latest`` jobs of its source (a resume reads the
  captures of the parent job, and only the newest job of a source can be resumed);
* it is not finished (no ``result.json``) or a stop was requested (``STOP_REQUESTED``);
* it finished less than ``--keep-days`` days ago.

The small JSON files (input, checkpoint, result, manifests, transport errors) are
never touched: a signed resume chain freezes input/checkpoint/result of every ancestor.
The default is a dry run; pass ``--apply`` to delete.  Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

PRUNED = ("captures", "responses")
JOB_RE = re.compile(r"^job-(\d+)$")


def _size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def plan(root: Path, *, keep_days: float, keep_latest: int, now: float | None = None) -> list[dict]:
    """Directories to delete, with the reason every other job is kept."""
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    result: list[dict] = []
    for source in sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()):
        jobs = sorted(((int(m.group(1)), p) for p in source.iterdir()
                       if (m := JOB_RE.match(p.name)) and p.is_dir() and not p.is_symlink()),
                      key=lambda item: item[0], reverse=True)
        for rank, (job_id, folder) in enumerate(jobs):
            entry = {"source": source.name, "job": job_id, "folder": folder, "delete": [], "keep_reason": None}
            finished = folder / "result.json"
            if rank < keep_latest:
                entry["keep_reason"] = "newest_of_source"
            elif not finished.is_file() or (folder / "STOP_REQUESTED").exists():
                entry["keep_reason"] = "not_finished"
            elif finished.stat().st_mtime > cutoff:
                entry["keep_reason"] = "younger_than_keep_days"
            else:
                entry["delete"] = [folder / name for name in PRUNED
                                   if (folder / name).is_dir() and not (folder / name).is_symlink()]
            result.append(entry)
    return result


def run(root: Path, *, keep_days: float, keep_latest: int, apply: bool) -> dict:
    root = root.resolve()
    if not root.is_dir():
        raise SystemExit(f"evidence root not found: {root}")
    freed = deleted = 0
    jobs = []
    for entry in plan(root, keep_days=keep_days, keep_latest=keep_latest):
        for target in entry["delete"]:
            if not target.resolve().is_relative_to(root):
                raise SystemExit(f"refusing to leave the evidence root: {target}")
            size = _size(target)
            if apply:
                shutil.rmtree(target)
            freed += size
            deleted += 1
            jobs.append({"source": entry["source"], "job": entry["job"], "dir": target.name, "mb": round(size / 1048576, 1)})
    return {"mode": "APPLY" if apply else "DRY_RUN", "root": str(root), "keep_days": keep_days,
            "keep_latest": keep_latest, "directories": deleted, "freed_mb": round(freed / 1048576, 1), "items": jobs}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", required=True, type=Path, help="reports/source-runner-evidence")
    parser.add_argument("--keep-days", type=float, default=7.0)
    parser.add_argument("--keep-latest", type=int, default=2)
    parser.add_argument("--apply", action="store_true", help="delete; without it only report")
    args = parser.parse_args(argv)
    if args.keep_days < 1 or args.keep_latest < 1:
        parser.error("--keep-days and --keep-latest must be at least 1")
    report = run(args.root, keep_days=args.keep_days, keep_latest=args.keep_latest, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
