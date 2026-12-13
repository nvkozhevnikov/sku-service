"""Build verifiable receipts without storing contact data or provider payloads."""
import hmac
from ipaddress import ip_address
import json

from .client import UnisenderError
from .planner import SOURCE, TARGETS, ids, status_reason

CHANNELS = ("email", "phone")
MEMBERSHIP_FIELDS = frozenset(f"{channel}_{name}" for channel in CHANNELS
                             for name in ("list_ids", "subscribe_times"))
REQUEST_IP_FIELDS = frozenset(("email_request_ip", "phone_request_ip"))
EXPORT_ENGAGEMENT = frozenset(("email_last_read_at", "email_last_clicked_at"))
DETAIL_ENGAGEMENT = frozenset(("last_read_datetime", "last_click_datetime", "rating"))
REQUIRED_FIELDS = MEMBERSHIP_FIELDS | {"phone", "phone_status", "phone_availability", "tags"}


def index_snapshot(snapshot):
    indexed = {row["id"]: row for row in snapshot.rows}
    if not indexed or len(indexed) != len(snapshot.rows) or any(
            not REQUIRED_FIELDS <= row.keys() or None in row.values() for row in snapshot.rows):
        raise UnisenderError("В выгрузке есть дубли ID или отсутствуют поля для проверки.")
    return indexed


def memberships(row, channel):
    lists = ids(row[f"{channel}_list_ids"])
    dates = ids(row[f"{channel}_subscribe_times"])
    if len(lists) != len(dates) or len(set(lists)) != len(lists):
        raise UnisenderError("В выгрузке не совпадают списки и даты подписок.")
    return dict(zip(lists, dates))


def normalized(row):
    return {
        **{k: v for k, v in row.items() if k not in MEMBERSHIP_FIELDS | EXPORT_ENGAGEMENT},
        **{f"{channel}_memberships": memberships(row, channel) for channel in CHANNELS},
    }


def detail_fields(detail, added_target=None):
    try:
        lists = {str(item["id"]): item for item in detail["lists"]}
        if len(lists) != len(detail["lists"]):
            raise ValueError
        if added_target and lists.pop(added_target)["status"] not in {"new", "active"}:
            raise ValueError
        email = {k: v for k, v in detail["email"].items() if k not in DETAIL_ENGAGEMENT}
        return {**detail, "email": email, "lists": lists}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise UnisenderError("Карточка контакта не подтверждает целевую подписку.") from None


class Proof:
    def __init__(self, key):
        self.key = key

    def digest(self, value):
        data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return hmac.digest(self.key, data, "sha256").hex()

    def outside(self, indexed, contact_ids):
        return self.digest({k: normalized(row) for k, row in indexed.items() if k not in contact_ids})

    def make(self, indexed, target, rows, details):
        return {
            "target": target,
            "outside": self.outside(indexed, {row["id"] for row in rows}),
            "contacts": {
                row["id"]: {
                    "fields": {k: self.digest(v) for k, v in normalized(row).items()},
                    "detail": self.digest(detail_fields(detail)),
                    "had_phone_target": target in memberships(row, "phone"),
                }
                for row, detail in zip(rows, details, strict=True)
            },
        }

    def verify(self, indexed, receipt, client):
        target = receipt["target"]
        contacts = receipt["contacts"]
        if self.outside(indexed, contacts) != receipt["outside"]:
            raise UnisenderError("Есть изменения в выгрузке вне пакета. Требуется сверка.")
        phone_added = ip_changes = 0
        for contact_id, before in contacts.items():
            row = indexed.get(contact_id)
            if row is None or status_reason(row):
                raise UnisenderError("Контакт из пакета отсутствует или изменился его статус.")
            fields = normalized(row)
            email = fields["email_memberships"]
            phone = fields["phone_memberships"]
            if SOURCE not in email or TARGETS.intersection(email) != {target} or not email[target]:
                raise UnisenderError("Целевая email-привязка подтверждена не для всего пакета.")
            added_at = email.pop(target)
            if not before["had_phone_target"] and target in phone:
                if phone.pop(target) != added_at:
                    raise UnisenderError("Дата телефонной привязки отличается от email-привязки.")
                phone_added += 1
            expected = before["fields"]
            if fields.keys() != expected.keys():
                raise UnisenderError("Набор полей контакта изменился после импорта.")
            for key, value in fields.items():
                if self.digest(value) == expected[key]:
                    continue
                if key not in REQUEST_IP_FIELDS:
                    raise UnisenderError("После импорта изменились защищённые поля или прежние подписки.")
                try:
                    ip_address(value)
                except ValueError:
                    raise UnisenderError("Unisender вернул некорректное IP-поле.") from None
                ip_changes += 1
            detail = client.detail(row["email"])
            if self.digest(detail_fields(detail, target)) != before["detail"]:
                raise UnisenderError("Карточка контакта или прежние подписки изменились.")
        return phone_added, ip_changes
