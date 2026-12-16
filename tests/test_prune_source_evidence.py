"""Evidence pruning keeps resumable and young jobs and never touches the JSON chain."""
import importlib.util
import os
import time
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "prune_source_evidence", Path(__file__).resolve().parents[1] / "scripts" / "prune_source_evidence.py")
prune = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prune)

DAY = 86400


def make_job(root, source, job, *, age_days, finished=True, stop=False):
    folder = root / source / f"job-{job}"
    for name in ("captures", "responses", "transport-errors"):
        (folder / name).mkdir(parents=True)
        (folder / name / "a.bin").write_bytes(b"x" * 1000)
    for name in ("input.json", "checkpoint.json"):
        (folder / name).write_text("{}")
    if finished:
        (folder / "result.json").write_text("{}")
        stamp = time.time() - age_days * DAY
        os.utime(folder / "result.json", (stamp, stamp))
    if stop:
        (folder / "STOP_REQUESTED").write_text("")
    return folder


def test_old_jobs_lose_captures_and_responses_only(tmp_path):
    for job in (1, 2, 3, 4):
        make_job(tmp_path, "kami", job, age_days=30)
    report = prune.run(tmp_path, keep_days=7, keep_latest=2, apply=True)
    assert report["directories"] == 4 and {i["dir"] for i in report["items"]} == {"captures", "responses"}
    for job in (1, 2):
        folder = tmp_path / "kami" / f"job-{job}"
        assert not (folder / "captures").exists() and not (folder / "responses").exists()
        assert (folder / "transport-errors" / "a.bin").exists()
        assert all((folder / n).exists() for n in ("input.json", "checkpoint.json", "result.json"))
    for job in (3, 4):  # the two newest jobs of the source stay resumable
        assert (tmp_path / "kami" / f"job-{job}" / "captures" / "a.bin").exists()


def test_young_unfinished_and_stopped_jobs_are_kept(tmp_path):
    make_job(tmp_path, "optimum", 5, age_days=1)
    make_job(tmp_path, "optimum", 4, age_days=1)
    make_job(tmp_path, "optimum", 3, age_days=1)                 # young
    make_job(tmp_path, "optimum", 2, age_days=30, finished=False)  # still running or crashed
    make_job(tmp_path, "optimum", 1, age_days=30, stop=True)       # stop requested, may resume
    report = prune.run(tmp_path, keep_days=7, keep_latest=2, apply=True)
    assert report["directories"] == 0
    assert all((tmp_path / "optimum" / f"job-{j}" / "captures").exists() for j in range(1, 6))


def test_dry_run_deletes_nothing_and_sources_are_independent(tmp_path):
    make_job(tmp_path, "kami", 1, age_days=30)
    make_job(tmp_path, "kami", 2, age_days=30)
    make_job(tmp_path, "kami", 3, age_days=30)
    make_job(tmp_path, "vekprom", 10, age_days=30)  # the only vekprom job is its newest one
    (tmp_path / "discovery").mkdir()
    report = prune.run(tmp_path, keep_days=7, keep_latest=2, apply=False)
    assert report["mode"] == "DRY_RUN" and report["directories"] == 2
    assert (tmp_path / "kami" / "job-1" / "captures" / "a.bin").exists()
    assert not any(item["source"] == "vekprom" for item in report["items"])


def test_symlinked_captures_are_not_followed(tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (outside / "keep.txt").write_text("precious")
    folder = make_job(tmp_path, "kami", 1, age_days=30)
    make_job(tmp_path, "kami", 2, age_days=30)
    make_job(tmp_path, "kami", 3, age_days=30)
    import shutil
    shutil.rmtree(folder / "captures")
    (folder / "captures").symlink_to(outside, target_is_directory=True)
    prune.run(tmp_path, keep_days=7, keep_latest=2, apply=True)
    assert (outside / "keep.txt").read_text() == "precious"
