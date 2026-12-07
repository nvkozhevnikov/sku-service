"""Restricted Unisender API transport. Secrets and provider bodies stay in memory."""
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from io import StringIO
import json
import re
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .planner import TARGETS, address_key, ids, load_stream

API = "https://api.unisender.com/ru/api/"
STORAGE_HOST = "usdata.s3.unisender.ru"
METHODS = {"getLists", "async/exportContacts", "async/getTaskResult", "getContact", "importContacts"}
MAX_BYTES = 16 * 1024 * 1024
TEMPORARY = {429: 60, 502: 5, 503: 5, 504: 5}
TEMPORARY_CODES = {"retry_later": 10, "api_call_limit_exceeded_for_api_key": 60,
                   "api_call_limit_exceeded_for_ip": 60}
LIST_NAMES = {"911": "физические лица", "912": "юридические лица"}


class UnisenderError(RuntimeError):
    """Only fixed messages from this subsystem may be shown in the panel."""


class TemporaryRead(UnisenderError):
    def __init__(self, message, delay):
        super().__init__(message)
        self.delay = delay


class UnexpectedMutation(UnisenderError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise UnisenderError("Unisender вернул перенаправление. Запрос прекращён.")


@dataclass(frozen=True)
class Snapshot:
    rows: list[dict[str, str]]
    cutoff: datetime


def retry_delay(value, default):
    try:
        if value and value.isascii() and value.isdigit() and len(value) <= 8:
            return int(value)
        return max(0, (parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return default


def storage_url(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname == STORAGE_HOST
                and parts.netloc in {STORAGE_HOST, f"{STORAGE_HOST}:443"}
                and not parts.fragment and parts.path.startswith("/")):
            return url
    except (TypeError, ValueError):
        pass
    raise UnisenderError("Адрес скачивания выгрузки не прошёл проверку.")


class Client:
    def __init__(self, key, *, opener=None, wait=sleep):
        self._key = key
        self._opener = opener or build_opener(ProxyHandler({}), NoRedirect())
        self._wait = wait

    def _read(self, request, label, *, replayable=True, limit=MAX_BYTES):
        for attempt in range(3):
            try:
                return self._read_once(request, label, limit)
            except TemporaryRead as error:
                if not replayable or attempt == 2 or error.delay > 60:
                    raise
                self._wait(error.delay)

    def _read_once(self, request, label, limit):
        deadline = monotonic() + 25
        try:
            with self._opener.open(request, timeout=12) as response:
                length = response.headers.get("Content-Length")
                if label == "Скачивание CSV" and not length and not response.chunked:
                    raise UnisenderError("Unisender не подтвердил длину CSV.")
                result = bytearray()
                while block := response.read1(min(65536, limit + 1 - len(result))):
                    result.extend(block)
                    if len(result) > limit:
                        raise UnisenderError(f"{label}: превышен допустимый размер ответа.")
                    if monotonic() > deadline:
                        raise TemporaryRead(f"{label}: истекло время ожидания.", 5)
                if length and (not length.isascii() or not length.isdigit()
                               or len(length) > 12 or int(length) != len(result)):
                    raise TemporaryRead(f"{label}: ответ получен не полностью.", 5)
                return result
        except HTTPError as error:
            with error:
                if error.code in TEMPORARY:
                    value = error.headers.get("Retry-After") if error.headers else None
                    raise TemporaryRead(f"{label}: HTTP {error.code}.", retry_delay(value, TEMPORARY[error.code])) from None
                raise UnisenderError(f"{label}: HTTP {error.code}.") from None
        except (URLError, OSError, HTTPException):
            raise TemporaryRead(f"{label}: ошибка соединения или неполный ответ Unisender.", 5) from None

    def _call(self, method, params=None):
        if method not in METHODS:
            raise ValueError("unsupported Unisender method")
        key = self._key() if callable(self._key) else self._key
        body = urlencode({"format": "json", "api_key": key, **(params or {})}).encode()
        request = Request(API + method, data=body, method="POST")
        raw = self._read_once(request, method, 512 * 1024)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise UnisenderError(f"{method}: неверный ответ Unisender.") from None
        result = data.get("result")
        if method == "importContacts" and isinstance(result, dict) and any(
                type(result.get(name)) is int and result[name] > 0 for name in ("inserted", "deleted", "new_emails")):
            raise UnexpectedMutation("Unisender сообщил о создании или удалении контактов.")
        if "result" in data and not (data.get("error") or data.get("code") or data.get("warnings")):
            return result
        code = data.get("code")
        delay = TEMPORARY_CODES.get(code) if isinstance(code, str) else None
        if delay is not None:
            raise TemporaryRead(f"{method}: Unisender ограничил запросы.", delay)
        if code in ("invalid_api_key", "access_denied"):
            raise UnisenderError("Unisender отклонил ключ или доступ к операции.")
        raise UnisenderError(f"{method}: Unisender вернул отказ или предупреждение.")

    def check_lists(self):
        lists = self._read_api("getLists")
        try:
            names = {str(row["id"]): row["title"].strip().casefold() for row in lists}
            if len(names) != len(lists) or not names["2"].startswith("основная база"):
                raise ValueError
            if any(names.get(key) != value for key, value in LIST_NAMES.items()):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise UnisenderError("Списки №2, №911 и №912 не совпали с настройкой.") from None

    def _read_api(self, method, params=None):
        for attempt in range(3):
            try:
                return self._call(method, params)
            except TemporaryRead as error:
                if attempt == 2 or error.delay > 60:
                    raise
                self._wait(error.delay)

    def snapshot(self):
        cutoff = datetime.now(UTC)
        job = self._read_api("async/exportContacts")
        task = job.get("task_uuid") if isinstance(job, dict) else None
        if not isinstance(task, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,100}", task):
            raise UnisenderError("Unisender не вернул идентификатор выгрузки.")
        for _ in range(16):
            self._wait(5)
            result = self._read_api("async/getTaskResult", {"task_uuid": task})
            status = result.get("status") if isinstance(result, dict) else None
            if status in ("new", "processing"):
                continue
            url = result.get("file_to_download") if isinstance(result, dict) else None
            if status != "completed" or not isinstance(url, str):
                raise UnisenderError("Выгрузка Unisender не завершилась успешно.")
            raw = self._read(Request(storage_url(url)), "Скачивание CSV")
            try:
                return Snapshot(load_stream(StringIO(raw.decode("utf-8-sig"), newline="")), cutoff)
            except (UnicodeError, csv.Error, ValueError):
                raise UnisenderError("CSV пуст, повреждён или не содержит членство по email.") from None
        raise UnisenderError("Не дождались готовой выгрузки Unisender.")

    def detail(self, email):
        value = self._read_api("getContact", {
            "email": email, "include_lists": 1, "include_fields": 1, "include_details": 1,
        })
        if not isinstance(value, dict):
            raise UnisenderError("Unisender вернул неполную карточку контакта.")
        return value

    def check_existing(self, row):
        value = self.detail(row["email"])
        try:
            email = value["email"]
            lists = {str(item["id"]): item for item in value["lists"]}
            if (address_key(email["email"]) != address_key(row["email"])
                    or (value.get("id") is not None and str(value["id"]) != row["id"])
                    or email["status"] != row["email_status"]
                    or email["availability"] != row["email_availability"]
                    or len(lists) != len(value["lists"]) or set(lists) != set(ids(row["email_list_ids"]))
                    or "2" not in lists or any(item["status"] not in {"new", "active"} for item in lists.values())):
                raise ValueError
        except (TypeError, KeyError, AttributeError, ValueError):
            raise UnisenderError("Контакт изменился после выгрузки или недоступен для добавления.") from None
        return value

    def add_memberships(self, target, rows):
        if target not in TARGETS or not 1 <= len(rows) <= 20:
            raise ValueError("invalid membership batch")
        params = {"field_names[0]": "email", "field_names[1]": "email_list_ids",
                  "overwrite_lists": 0, "overwrite_tags": 0}
        for i, row in enumerate(rows):
            params[f"data[{i}][0]"] = row["email"]
            params[f"data[{i}][1]"] = target
        result = self._call("importContacts", params)
        if not isinstance(result, dict):
            raise UnisenderError("Unisender не подтвердил импорт. Требуется сверка.")
        expected = {"total": len(rows), "updated": len(rows), "inserted": 0, "deleted": 0, "invalid": 0}
        if any(type(result.get(name)) is not int or result[name] != count for name, count in expected.items()):
            raise UnisenderError("Результат импорта отличается от ожидаемого. Требуется сверка.")
