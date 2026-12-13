"""Plan email segment membership from an all-lists Unisender CSV export."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
import re


SOURCE = "2"
PERSONAL = "911"
BUSINESS = "912"
TARGETS = frozenset({PERSONAL, BUSINESS})
# Both the October run and the December business schedule use UTC+03:00.
BUSINESS_TIME = timezone(timedelta(hours=3), "MSK")
INITIAL_START = datetime(2026, 10, 21, 11, 40, tzinfo=BUSINESS_TIME)
PUBLIC_MAIL = frozenset(
    """
    mail.ru bk.ru inbox.ru list.ru internet.ru yandex.ru yandex.com ya.ru
    yandex.by yandex.kz yandex.com.tr gmail.com googlemail.com rambler.ru
    ro.ru autorambler.ru myrambler.ru rambler.ua lenta.ru outlook.com
    outlook.ru hotmail.com hotmail.ru live.com live.ru msn.com yahoo.com
    yahoo.ru yahoo.co.uk yahoo.de yahoo.fr yahoo.co.jp ymail.com rocketmail.com
    icloud.com icloud.ru me.com mac.com aol.com aim.com proton.me protonmail.com
    protonmail.ch pm.me gmx.com gmx.net gmx.de mail.com tutanota.com tuta.com
    """.split()
)
REQUIRED_FIELDS = frozenset(
    {
        "id", "email", "email_status", "email_availability", "contact_status",
        "email_list_ids", "email_subscribe_times", "email_unsubscribed_list_ids",
    }
)
LOCAL_PART = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*", re.ASCII)
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


@dataclass(frozen=True)
class Decision:
    contact_id: str
    outcome: str
    target: str | None = None
    subscribed_utc: datetime | None = None
    detail: str = ""
    late: bool = False
    masked_email: str = ""
    domain: str = ""


def address_key(raw: str) -> tuple[str, str] | None:
    local, separator, domain = raw.strip().rpartition("@")
    if not separator or not LOCAL_PART.fullmatch(local.lower()) or len(local) > 64:
        return None
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    labels = domain.split(".")
    if (
        len(labels) < 2
        or len(local) + len(domain) + 1 > 254
        or labels[-1].isdigit()
        or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        return None
    return f"{local.lower()}@{domain}", domain


def masked_address(key: tuple[str, str] | None) -> dict[str, str]:
    if key is None:
        return {"masked_email": "—", "domain": "—"}
    return {"masked_email": f"{key[0][0]}***@{key[1]}", "domain": key[1]}


def ids(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",")) if raw.strip() else ()


def list_time(row: dict[str, str], memberships: tuple[str, ...]) -> datetime:
    times = ids(row["email_subscribe_times"])
    if len(times) != len(memberships) or memberships.count(SOURCE) != 1:
        raise ValueError("List IDs and subscription times do not align")
    return datetime.strptime(times[memberships.index(SOURCE)], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


def load_stream(handle) -> list[dict[str, str]]:
    reader = csv.DictReader(handle, strict=True)
    header = reader.fieldnames or []
    if len(header) != len(set(header)) or not REQUIRED_FIELDS.issubset(header):
        raise ValueError("Missing or ambiguous CSV columns")
    rows = list(reader)
    if not rows or any(None in row or any(row[key] is None for key in REQUIRED_FIELDS) for row in rows):
        raise ValueError("Empty or malformed contact export")
    if any(not row["id"].isascii() or not row["id"].isdigit() for row in rows):
        raise ValueError("Missing or invalid contact ID")
    return rows


def daily_window(last_approved_end: datetime, run_day: date) -> tuple[datetime, datetime]:
    end = datetime.combine(run_day, time(9), tzinfo=BUSINESS_TIME)
    if last_approved_end.tzinfo is None or not INITIAL_START <= last_approved_end < end:
        raise ValueError("Expected a verified checkpoint before this daily window")
    return last_approved_end, end


def status_reason(row: dict[str, str]) -> str:
    email_status = row["email_status"].strip().lower()
    contact_status = row["contact_status"].strip().lower()
    availability = row["email_availability"].strip().lower()
    if (ids(row["email_unsubscribed_list_ids"]) or ids(row.get("email_excluded_list_ids", ""))
            or email_status in {"unsubscribed", "unsubscribed_by_user", "excluded"}):
        return "unsubscribed"
    if {email_status, contact_status, availability} & {"blocked", "banned", "blacklisted", "spam"}:
        return "blocked"
    if contact_status != "active" or email_status in {"disabled", "inactive", "deleted"}:
        return "disabled"
    if email_status not in {"active", "new"}:
        return "not_confirmed"
    if availability != "available":
        return "unavailable"
    return ""


def plan(rows: list[dict[str, str]], start: datetime, end: datetime, *,
         processed: frozenset[tuple[str, datetime]] | None = None) -> list[Decision]:
    if start.tzinfo is None or end.tzinfo is None or start < INITIAL_START or start >= end:
        raise ValueError("Expected a nonempty window from the initial cutoff with explicit time zones")
    address_rows: dict[str, list[dict[str, str]]] = defaultdict(list)
    contact_ids = Counter(row["id"] for row in rows)
    for row in rows:
        key = address_key(row["email"])
        if key:
            address_rows[key[0]].append(row)

    result = []
    for row in rows:
        memberships = ids(row["email_list_ids"])
        if SOURCE not in memberships:
            continue
        contact_id = row["id"]
        key = address_key(row["email"])
        display = masked_address(key)
        try:
            subscribed = list_time(row, memberships)
        except ValueError:
            result.append(Decision(contact_id, "review_subscription_time", **display))
            continue
        late = subscribed < start
        if subscribed >= end or (late and (processed is None or subscribed < INITIAL_START)):
            continue
        if processed is not None and key and (key[0], subscribed) in processed:
            continue
        if key is None:
            result.append(Decision(contact_id, "review_invalid_email", subscribed_utc=subscribed, late=late, **display))
            continue
        same_email = address_rows[key[0]]
        target_memberships = TARGETS.intersection(
            item for match in same_email for item in ids(match["email_list_ids"])
        )
        target = PERSONAL if key[1] in PUBLIC_MAIL else BUSINESS
        detail = ""
        if target_memberships == TARGETS:
            outcome = "review_both_targets"
        elif len(same_email) != 1 or contact_ids[contact_id] != 1:
            outcome = "review_duplicate_identity"
        elif target_memberships:
            outcome = "already_segmented" if target in target_memberships else "review_existing_other_target"
        elif detail := status_reason(row):
            outcome = "hold_status_or_opt_out"
        else:
            outcome = "candidate_requires_fresh_contact_check"
        result.append(Decision(contact_id, outcome, target, subscribed, detail, late, **display))
    return result


def summarize(rows: list[dict[str, str]], decisions: list[Decision]) -> dict:
    memberships: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        key = address_key(row["email"])
        if key:
            memberships[key[0]].update(TARGETS.intersection(ids(row["email_list_ids"])))
    return {
        "mode": "preview",
        "source_email_rows": sum(SOURCE in ids(row["email_list_ids"]) for row in rows),
        "in_window": sum(item.subscribed_utc is not None and not item.late for item in decisions),
        "late": sum(item.late for item in decisions),
        "target_overlap_all_dates": sum(targets == TARGETS for targets in memberships.values()),
        "outcomes": dict(sorted(Counter(item.outcome for item in decisions).items())),
        "proposed_by_target": {
            target: sum(
                item.target == target and item.outcome == "candidate_requires_fresh_contact_check"
                for item in decisions
            )
            for target in (PERSONAL, BUSINESS)
        },
    }
