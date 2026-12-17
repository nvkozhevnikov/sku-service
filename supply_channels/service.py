"""Orchestration of the channel layer: fetch -> register version -> profile gate -> parse -> offers.

Rules enforced here (ТЗ 6.5, 6.6, 12.2, 12.3):
* no approved profile -> the version waits (``NEEDS_PROFILE``);
* the structure fingerprint differs -> nothing is loaded, ``STRUCTURE_CHANGED`` and an alert (a log line and the page);
* too many rejected rows or a big change of the row count -> ``AWAITING_DECISION``, nothing is loaded;
* the same bytes as the previous version -> no new version, nothing is parsed again;
* a version that is not complete never counts a card as missing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Callable

from . import decisions
from .config import Limits
from .connectors import POLLING, ChannelRef, Fetched, PreviousVersion, build_connector, receive_upload
from .errors import ChannelError
from .parse import ParseContext, ParsedRow, ScanStats, iter_rows
from .profiles.model import FileProfileSpec, parse_profile
from .profiles.probe import ProbeResult, probe_file
from .readers import open_reader
from .storage import FileStore
from .store import IngestCounts, PostgresChannelStore

LOGGER = logging.getLogger(__name__)
# A file that no longer has the columns, the sheet or the offers the profile expects has a changed structure.
STRUCTURE_ERRORS = frozenset({"HEADER_ROW_NOT_FOUND", "HEADER_DUPLICATE", "SHEET_MISSING", "SHEET_AMBIGUOUS", "XML_NO_OFFERS"})


@dataclass(frozen=True)
class PollResult:
    channel_id: int
    outcome: str            # FETCHED | UNCHANGED | NOT_MODIFIED | NOT_DUE
    file_id: int | None = None


def alert(code: str, channel_id: int, detail: str = "") -> None:
    """Operator alert.  Until Dozor reads the channel statuses, the WARNING line and the page are the alert."""
    LOGGER.warning("supply_channel_alert code=%s channel=%s detail=%s", code, channel_id, detail[:200])


def channel_ref(channel: dict) -> ChannelRef:
    return ChannelRef(id=channel["id"], connector=channel["connector"], source_ref=channel["source_ref"],
                      allowed_hosts=tuple(channel["allowed_hosts"] or ()), file_mask=channel["file_mask"] or "",
                      file_format=channel["file_format"])


class ChannelService:
    def __init__(self, store: PostgresChannelStore, files: FileStore, limits: Limits, *,
                 connector_factory: Callable[..., object] = build_connector,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store, self.files, self.limits = store, files, limits
        self.connector_factory, self.now = connector_factory, now

    # ------------------------------------------------------------ receiving versions

    def _register(self, channel: dict, fetched: Fetched, trigger: str, now: datetime) -> int | None:
        previous = self.store.previous_version(channel["id"])
        if previous and previous["sha256"] == fetched.sha256:
            fetched.temp_path.unlink(missing_ok=True)   # same bytes: nothing to parse, nothing changes (ТЗ 12.2.4)
            return None
        relative = self.files.place(channel["id"], fetched.temp_path, fetched.sha256, fetched.format)
        return self.store.register_file(
            channel["id"], trigger=trigger, sha256=fetched.sha256, size=fetched.size, path=relative, etag=fetched.etag,
            remote_modified_at=fetched.remote_modified_at, original_name=fetched.original_name, fetched_at=now)

    def poll(self, channel_id: int, *, trigger: str = "schedule", force: bool = False) -> PollResult:
        channel = self.store.channel(channel_id)
        if channel is None:
            raise ChannelError("CHANNEL_NOT_FOUND")
        if channel["connector"] not in POLLING:
            raise ChannelError("CHANNEL_NOT_POLLABLE", str(channel["connector"]))
        now = self.now()
        if not force and not (channel["enabled"] and decisions.fetch_due(
                channel["frequency_hours"], channel["last_checked_at"], now, channel["last_check_status"])):
            return PollResult(channel_id, "NOT_DUE")
        previous = self.store.previous_version(channel_id)
        connector = self.connector_factory(channel["connector"], self.limits)
        try:
            fetched = connector.fetch(channel_ref(channel), PreviousVersion(
                etag=previous and previous["etag"], remote_modified_at=previous and previous["remote_modified_at"],
                sha256=previous and previous["sha256"]), self.files)
        except ChannelError as error:
            self.store.touch_checked(channel_id, now, f"ERROR:{error.code}")
            alert(error.code, channel_id, error.detail)
            raise
        if fetched is None:
            self.store.touch_checked(channel_id, now, "NOT_MODIFIED")
            return PollResult(channel_id, "NOT_MODIFIED")
        file_id = self._register(channel, fetched, trigger, now)
        self.store.touch_checked(channel_id, now, "FETCHED" if file_id else "UNCHANGED")
        return PollResult(channel_id, "FETCHED" if file_id else "UNCHANGED", file_id)

    def upload(self, channel_id: int, stream: BinaryIO, filename: str, *, modified_at: datetime | None = None) -> int | None:
        """Manual upload.  Returns the new version id, or None when the bytes equal the previous version."""
        channel = self.store.channel(channel_id)
        if channel is None:
            raise ChannelError("CHANNEL_NOT_FOUND")
        if channel["channel_kind"] != "MANUAL_UPLOAD" and channel["connector"] != "manual_upload":
            raise ChannelError("CHANNEL_NOT_UPLOADABLE", str(channel["channel_kind"]))
        fetched = receive_upload(stream, self.files, self.limits, filename=filename, modified_at=modified_at,
                                 hint=channel["file_format"])
        return self._register(channel, fetched, "upload", self.now())

    # ------------------------------------------------------------ profiles

    def trial_parse(self, channel_id: int, mapping: dict, file_id: int) -> tuple[FileProfileSpec, ProbeResult]:
        """What the operator sees before approving a profile version (ТЗ 6.5, rule 1)."""
        channel, row = self.store.channel(channel_id), self.store.file(file_id)
        if channel is None or row is None or row["channel_id"] != channel_id:
            raise ChannelError("FILE_NOT_FOUND")
        if not row["path"]:
            raise ChannelError("FILE_PURGED")
        spec = parse_profile(mapping)
        result = probe_file(self.files.path(row["path"]), spec, self.limits,
                            ParseContext(channel["currency"], channel["price_type"]))
        return spec, result

    def propose_profile(self, channel_id: int, mapping: dict, file_id: int, *, is_complete: bool,
                        user_id: int | None) -> tuple[int, ProbeResult]:
        spec, result = self.trial_parse(channel_id, mapping, file_id)
        profile_id = self.store.add_profile_version(channel_id, spec.as_mapping(), result.fingerprint, is_complete, user_id)
        return profile_id, result

    def approve_profile(self, profile_id: int, user_id: int) -> int:
        """Approve a version and send the versions that waited for a profile back to the queue.  Returns how many."""
        profile = self.store.profile(profile_id)
        if profile is None:
            raise ChannelError("PROFILE_NOT_FOUND")
        self.store.approve_profile(profile_id, user_id)
        queued = 0
        for row in self.store.files(profile["channel_id"], 50):
            if row["status"] in ("NEEDS_PROFILE", "STRUCTURE_CHANGED") and row["path"]:
                self.store.requeue(row["id"])
                queued += 1
        return queued

    # ------------------------------------------------------------ processing

    def process_next(self) -> int | None:
        row = self.store.claim_pending(self.now())
        if row is None:
            return None
        try:
            self.process_file(row)
        except Exception as error:  # noqa: BLE001 - one bad version must not stop the loop
            code = error.code if isinstance(error, ChannelError) else "INTERNAL_ERROR"
            self.store.finish_file(row["id"], decisions.FAILED, error_code=code, error_detail=str(error)[:500])
            alert(code, row["channel_id"], str(error))
            LOGGER.exception("supply_channel_file_failed file=%s", row["id"])
        return row["id"]

    def process_file(self, row: dict) -> str:
        channel = self.store.channel(row["channel_id"])
        profile = self.store.approved_profile(row["channel_id"])
        if profile is None:
            self.store.finish_file(row["id"], decisions.NEEDS_PROFILE, error_code="NEEDS_PROFILE")
            return decisions.NEEDS_PROFILE
        if not row["path"]:
            raise ChannelError("FILE_PURGED")
        spec = parse_profile(profile["mapping"])
        reader = open_reader(self.files.path(row["path"]), spec, self.limits)
        try:
            structure = reader.structure()
            detail = "headers: " + ", ".join(structure.headers)[:400]
            changed = structure.fingerprint != profile["structure_fingerprint"]
        except ChannelError as error:
            if error.code not in STRUCTURE_ERRORS:
                raise
            changed, detail = True, f"{error.code}: {error.detail}"[:400]
        if changed:
            self.store.finish_file(row["id"], decisions.STRUCTURE_CHANGED, profile_id=profile["id"],
                                   error_code="STRUCTURE_CHANGED", error_detail=detail)
            alert("STRUCTURE_CHANGED", row["channel_id"], f"file {row['id']}")
            return decisions.STRUCTURE_CHANGED
        context = ParseContext(channel["currency"], channel["price_type"])
        stats = ScanStats()
        for _ in iter_rows(reader, spec, context, stats):   # pass 1: count only, nothing is written
            pass
        gate = None if row["override_gate"] else decisions.version_gate(
            stats, self.store.last_ingested_rows(row["channel_id"], row["id"]), self.limits)
        if gate:
            self.store.finish_file(row["id"], decisions.AWAITING_DECISION, profile_id=profile["id"],
                                   rows_total=stats.rows_total, rows_ok=stats.rows_ok, rows_rejected=stats.rows_rejected,
                                   error_code=gate, error_detail=str(dict(stats.rejected)))
            alert(gate, row["channel_id"], f"file {row['id']}")
            return decisions.AWAITING_DECISION
        observed = decisions.observed_at(row["remote_modified_at"], row["fetched_at"])
        run = self.store.begin_ingest(row, channel, observed)
        counts, final = IngestCounts(), ScanStats()
        try:
            self.store.write_rows(run, (item for item in iter_rows(reader, spec, context, final)
                                        if isinstance(item, ParsedRow)), counts)
            if decisions.counts_as_missing(bool(profile["is_complete"])):
                self.store.apply_missing(run, int(channel["missing_after_versions"]), counts)
        except BaseException:
            self.store.finish_ingest(run, counts, final.as_dict(), failed=True)
            raise
        self.store.finish_ingest(run, counts, final.as_dict())
        self.store.finish_file(row["id"], decisions.INGESTED, profile_id=profile["id"], rows_total=final.rows_total,
                               rows_ok=final.rows_ok, rows_rejected=final.rows_rejected, crawl_run_id=run.crawl_run_id)
        return decisions.INGESTED

    # ------------------------------------------------------------ loop, retention, status

    def tick(self) -> dict:
        """One pass of the worker thread: poll the channels that are due, then process everything waiting."""
        polled, errors = [], []
        for channel in self.store.channels():
            if channel["enabled"] and channel["connector"] in POLLING:
                try:
                    result = self.poll(channel["id"])
                    if result.outcome != "NOT_DUE":
                        polled.append(result)
                except ChannelError as error:
                    errors.append((channel["id"], error.code))
        processed = []
        while (file_id := self.process_next()) is not None:
            processed.append(file_id)
        return {"polled": polled, "processed": processed, "errors": errors}

    def purge_expired(self) -> int:
        """Delete files older than the retention window (ТЗ 6.7); the hash and the parsed offers stay."""
        now = self.now()
        cutoff = now - timedelta(days=self.limits.retention_days)
        removed = 0
        for item in self.store.purge_candidates(cutoff):
            if not self.store.path_in_use(item["path"], cutoff):
                removed += bool(self.files.remove(item["path"]))
            self.store.mark_purged(item["id"], now)
        return removed

    def is_stale(self, channel: dict) -> bool:
        return decisions.is_stale(channel["frequency_hours"], channel.get("newest_ingested_at"), self.now(), self.limits)
