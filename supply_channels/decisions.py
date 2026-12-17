"""Pure rules of the channel layer: freshness, thresholds, disappearance (ТЗ 6.6, 12.3).  No I/O, no clock."""
from __future__ import annotations

from datetime import datetime, timedelta

from .config import Limits
from .parse import ScanStats

# source_files.status values
PENDING, PROCESSING, INGESTED = "PENDING", "PROCESSING", "INGESTED"
STRUCTURE_CHANGED, NEEDS_PROFILE, AWAITING_DECISION, FAILED = "STRUCTURE_CHANGED", "NEEDS_PROFILE", "AWAITING_DECISION", "FAILED"

TOO_MANY_REJECTED = "TOO_MANY_REJECTED"
ROWS_COUNT_CHANGED = "ROWS_COUNT_CHANGED"


def observed_at(remote_modified_at: datetime | None, fetched_at: datetime) -> datetime:
    """Freshness of a file observation is the file's own modification time, not the download time (ТЗ 6.6).

    A source that gives no modification time (Google export, manual upload) falls back to the fetch time.
    A time in the future is clamped to the fetch time: a wrong clock on the supplier side must not make data "newer".
    """
    if remote_modified_at is None or remote_modified_at > fetched_at:
        return fetched_at
    return remote_modified_at


def is_stale(frequency_hours: int | None, newest_version_at: datetime | None, now: datetime, limits: Limits) -> bool:
    """No new version for longer than 1.5 x the passport frequency.  A passport without frequency is never stale."""
    if not frequency_hours:
        return False
    if newest_version_at is None:
        return True
    return now - newest_version_at > timedelta(hours=frequency_hours * limits.stale_factor)


def fetch_due(frequency_hours: int | None, last_checked_at: datetime | None, now: datetime,
              last_status: str | None = None) -> bool:
    """A feed is not requested more often than the passport interval.

    After an error the source is tried again after an hour (or the interval, if shorter), not after a whole day.
    """
    if not frequency_hours:
        return False
    if last_checked_at is None:
        return True
    interval = timedelta(hours=frequency_hours)
    if (last_status or "").startswith("ERROR:"):
        interval = min(interval, timedelta(hours=1))
    return now - last_checked_at >= interval


def version_gate(stats: ScanStats, previous_rows_total: int | None, limits: Limits) -> str | None:
    """Reason why a parsed version must wait for the operator, or None (ТЗ 12.3)."""
    if stats.rows_total and stats.rows_rejected / stats.rows_total > limits.max_rejected_share:
        return TOO_MANY_REJECTED
    if previous_rows_total:
        change = abs(stats.rows_total - previous_rows_total) / previous_rows_total
        if change > limits.max_rows_change_share:
            return ROWS_COUNT_CHANGED
    return None


def counts_as_missing(is_complete: bool) -> bool:
    """An incomplete file says nothing about a missing card (ТЗ 6.6)."""
    return is_complete


def becomes_not_offered(missed_versions: int, threshold: int) -> bool:
    """N complete versions in a row without the card -> "not in the offer", stock 0.  Never a deactivation."""
    return missed_versions >= threshold
