"""Read-only filters shared by the source cards and collection history."""
from datetime import datetime, timezone
import re


COLLECTION_STATUSES = {
    "queued": "В очереди",
    "running": "Выполняется",
    "succeeded": "Успешно",
    "partial": "Частично",
    "failed": "Ошибка",
    "cancelled": "Остановлено",
    "stale_failed": "Прервано после сбоя",
    "lease_expired": "Нет связи с исполнителем",
}
RUN_PAGE_SIZE = 50


def date_key(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return float("-inf")
    if not isinstance(value, datetime):
        return float("-inf")
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def source_status(row):
    if row.get("manual_job_expired"):
        return "lease_expired"
    for status in ("running", "queued"):
        if row.get(f"has_{status}_job") or row.get("job_status") == status:
            return status
    return row.get("last_status") or "never"


def run_status(row):
    status = row.get("status")
    return "lease_expired" if status == "running" and row.get("manual_job_expired") else status


def journal_rows_for_export(store, *, status="", supplier="", order=""):
    """The whole filtered journal in the order of the page (newest first when no order is given)."""
    rows = [row for row in store.runs(limit=None)
            if (not status or status == run_status(row)) and (not supplier or supplier == row.get("supplier_code"))]
    newest = order != "oldest"
    rows.sort(key=lambda row: int(row.get("id") or 0), reverse=newest)
    rows.sort(key=lambda row: str(row.get("entry_type") or ""))
    rows.sort(key=lambda row: date_key(row.get("started_at") or row.get("created_at")), reverse=newest)
    return rows


def supplier_filter(value):
    return value if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value or "") else ""


def select_suppliers(store):
    # Snapshot and test stores already expose a small in-memory supplier list.
    if not getattr(type(store), "read_only", False) and callable(getattr(type(store), "supplier_options", None)):
        return store.supplier_options()
    return store.suppliers()
