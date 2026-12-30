"""Read the contact export.  Everything here stays in memory."""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from io import StringIO

from . import UnisenderError

REQUIRED = ("id", "email", "email_status", "email_availability", "contact_status", "email_list_ids",
            "email_subscribe_times", "email_unsubscribed_list_ids", "email_confirm_time", "email_add_time", "phone",
            "phone_status", "phone_availability", "phone_list_ids", "phone_subscribe_times", "tags")
# The help of the provider does not list this column.  It is used only when the export has it (experiment К11).
EXCLUDED = "email_excluded_list_ids"
LOCAL_PART = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*", re.ASCII)
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


class BadValue(ValueError):
    """A value of one row cannot be read.  The row gets HOLD_UNKNOWN, the pass goes on."""


@dataclass(frozen=True, slots=True)
class Contact:
    """The fields the matrix reads.  The phone, the tags and the open phone fields are dropped at once."""
    id: int
    email: str
    email_status: str
    availability: str
    contact_status: str
    lists: str
    times: str
    unsubscribed: str
    confirmed: str
    phone_lists: str
    phone_times: str
    excluded: str | None


@dataclass(frozen=True)
class Snapshot:
    contacts: list[Contact]
    requested_at: datetime
    has_excluded: bool = False


def address_key(raw: str) -> tuple[str, str] | None:
    """(normal address, domain).  Dots and plus aliases are not joined; the domain is compared exactly."""
    local, separator, domain = raw.strip().rpartition("@")
    local = local.lower()
    if not separator or len(local) > 64 or not LOCAL_PART.fullmatch(local):
        return None
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    labels = domain.split(".")
    if len(labels) < 2 or len(local) + len(domain) + 1 > 254 or labels[-1].isdigit() \
            or not all(DOMAIN_LABEL.fullmatch(label) for label in labels):
        return None
    return f"{local}@{domain}", domain


def masked(key: tuple[str, str] | None) -> str:
    return f"{key[0][0]}***@{key[1]}" if key else "—"


def tokens(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",")) if raw.strip() else ()


def list_ids(raw: str) -> tuple[int, ...]:
    values = tokens(raw)
    if any(not value.isascii() or not value.isdigit() or len(value) > 18 for value in values):
        raise BadValue("list id")
    numbers = tuple(int(value) for value in values)
    if len(set(numbers)) != len(numbers):
        raise BadValue("repeated list id")
    return numbers


def moment(raw: str) -> datetime:
    """The export gives no time zone.  UTC is assumed until experiment К11."""
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        raise BadValue("date") from None


def times_by_list(lists: str, times: str) -> dict[int, datetime]:
    numbers, dates = list_ids(lists), tokens(times)
    if len(numbers) != len(dates):
        raise BadValue("lists and times do not align")
    return {number: moment(date) for number, date in zip(numbers, dates)}


def load(raw: bytes, requested_at: datetime) -> Snapshot:
    """Refuse the whole file when anything about it is not certain."""
    try:
        reader = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if len(set(header)) != len(header) or not set(REQUIRED) <= set(header):
            raise UnisenderError("В выгрузке нет обязательных полей или есть повторы в заголовке. Проход остановлен.")
        at = {name: position for position, name in enumerate(header)}
        extra = at.get(EXCLUDED)
        contacts, seen = [], set()
        for row in reader:
            if len(row) != len(header):
                raise UnisenderError("Выгрузка повреждена: число полей в строках разное. Проход остановлен.")
            number = row[at["id"]].strip()
            if not number.isascii() or not number.isdigit() or len(number) > 18 or int(number) in seen:
                raise UnisenderError("В выгрузке есть повторный или неверный ID контакта. Проход остановлен.")
            seen.add(int(number))
            contacts.append(Contact(
                int(number), row[at["email"]].strip(), row[at["email_status"]].strip().lower(),
                row[at["email_availability"]].strip().lower(), row[at["contact_status"]].strip().lower(),
                row[at["email_list_ids"]], row[at["email_subscribe_times"]], row[at["email_unsubscribed_list_ids"]],
                row[at["email_confirm_time"]].strip(), row[at["phone_list_ids"]], row[at["phone_subscribe_times"]],
                row[extra] if extra is not None else None))
    except (UnicodeError, csv.Error):
        raise UnisenderError("Выгрузка повреждена: файл не читается как CSV в UTF-8. Проход остановлен.") from None
    if not contacts:
        raise UnisenderError("Выгрузка пустая. Проход остановлен.")
    return Snapshot(contacts, requested_at, extra is not None)
