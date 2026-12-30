"""UniSender API client that can only read.  Secrets and provider answers stay in memory.

``METHODS`` is the whole list of API methods this build can call.  None of them changes a contact, a list or a letter.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import UnisenderError
from .snapshot import Snapshot, load

API = "https://api.unisender.com/ru/api/"
STORAGE_HOST = "usdata.s3.unisender.ru"
METHODS = frozenset({"getLists", "async/exportContacts", "async/getTaskResult"})
ANSWER_LIMIT, EXPORT_LIMIT = 512 * 1024, 64 * 1024 * 1024
EXPORT_WAIT, POLL_EVERY = 600, 5
READ_ATTEMPTS, LONGEST_PAUSE = 3, 60
TEMPORARY = {429: 60, 500: 5, 502: 5, 503: 5, 504: 5}
TEMPORARY_CODES = {"retry_later": 10, "api_call_limit_exceeded_for_api_key": 60, "api_call_limit_exceeded_for_ip": 60}


class TemporaryRead(UnisenderError):
    def __init__(self, message: str, delay: float):
        super().__init__(message)
        self.delay = delay


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise UnisenderError("UniSender вернул перенаправление. Запрос прекращён.")


@dataclass(frozen=True)
class ExpectedList:
    id: int
    title: str
    match: str = "exact"

    def accepts(self, title: str) -> bool:
        title = title.strip().casefold()
        return title.startswith(self.title.casefold()) if self.match == "prefix" else title == self.title.casefold()


def retry_delay(value: str | None, default: float) -> float:
    try:
        if value and value.isascii() and value.isdigit() and len(value) <= 8:
            return int(value)
        return max(0.0, (parsedate_to_datetime(value).astimezone(UTC) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return default


def storage_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.netloc in {STORAGE_HOST, f"{STORAGE_HOST}:443"} \
                and not parts.fragment and parts.path.startswith("/"):
            return url
    except (TypeError, ValueError, AttributeError):
        pass
    raise UnisenderError("Адрес скачивания выгрузки не прошёл проверку.")


class Client:
    def __init__(self, key: str, *, opener=None, wait: Callable[[float], None] = sleep,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._key, self._wait, self._clock = key, wait, clock
        self._opener = opener or build_opener(ProxyHandler({}), NoRedirect())

    def _retry(self, read: Callable):
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                return read()
            except TemporaryRead as error:
                if attempt == READ_ATTEMPTS or error.delay > LONGEST_PAUSE:
                    raise
                self._wait(error.delay)

    def _read_once(self, request: Request, label: str, limit: int, seconds: float, *, sized: bool = False) -> bytes:
        deadline = monotonic() + seconds
        try:
            with self._opener.open(request, timeout=12) as response:
                length = response.headers.get("Content-Length")
                if sized and not length and not getattr(response, "chunked", False):
                    raise UnisenderError(f"{label}: UniSender не сообщил длину файла.")
                if length and length.isascii() and length.isdigit() and int(length) > limit:
                    raise UnisenderError(f"{label}: превышен допустимый размер ответа.")
                result = bytearray()
                while block := response.read1(65536):
                    result.extend(block)
                    if len(result) > limit:
                        raise UnisenderError(f"{label}: превышен допустимый размер ответа.")
                    if monotonic() > deadline:
                        raise TemporaryRead(f"{label}: истекло время ожидания.", 5)
                if length and length != str(len(result)):
                    raise TemporaryRead(f"{label}: ответ получен не полностью.", 5)
                return bytes(result)
        except HTTPError as error:
            with error:
                if error.code in TEMPORARY:
                    value = error.headers.get("Retry-After") if error.headers else None
                    raise TemporaryRead(f"{label}: HTTP {error.code}.", retry_delay(value, TEMPORARY[error.code])) from None
                raise UnisenderError(f"{label}: HTTP {error.code}.") from None
        except (URLError, OSError, HTTPException):
            raise TemporaryRead(f"{label}: ошибка соединения или неполный ответ.", 5) from None

    def _call_once(self, method: str, params: dict):
        if method not in METHODS:
            raise ValueError("this build does not have the UniSender method")
        body = urlencode({"format": "json", "api_key": self._key, **params}).encode()
        raw = self._read_once(Request(API + method, data=body, method="POST"), method, ANSWER_LIMIT, 25)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            data = None
        if not isinstance(data, dict):
            raise UnisenderError(f"{method}: неверный ответ UniSender.")
        if "result" in data and not (data.get("error") or data.get("code") or data.get("warnings")):
            return data["result"]
        code = data.get("code") if isinstance(data.get("code"), str) else None
        if code in TEMPORARY_CODES:
            raise TemporaryRead(f"{method}: UniSender ограничил запросы.", TEMPORARY_CODES[code])
        if code in ("invalid_api_key", "access_denied"):
            raise UnisenderError("UniSender отклонил ключ или доступ к операции.")
        raise UnisenderError(f"{method}: UniSender вернул отказ или предупреждение.")

    def _call(self, method: str, params: dict | None = None):
        return self._retry(lambda: self._call_once(method, params or {}))

    def check_lists(self, expected: tuple[ExpectedList, ...]) -> None:
        """A wrong account, a missing list and a renamed list look the same: the profile does not match."""
        lists = self._call("getLists")
        try:
            titles = {int(row["id"]): str(row["title"]) for row in lists}
            if len(titles) != len(lists) or not all(item.id in titles and item.accepts(titles[item.id]) for item in expected):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            numbers = ", ".join(f"№{item.id}" for item in expected)
            raise UnisenderError(f"Списки аккаунта не совпали с профилем: {numbers}. Проверьте аккаунт, номера и названия.") from None

    def snapshot(self) -> Snapshot:
        requested_at = self._clock()
        job = self._call("async/exportContacts")
        task = job.get("task_uuid") if isinstance(job, dict) else None
        if not isinstance(task, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", task):
            raise UnisenderError("UniSender не вернул номер выгрузки.")
        for _ in range(EXPORT_WAIT // POLL_EVERY):
            self._wait(POLL_EVERY)
            answer = self._call("async/getTaskResult", {"task_uuid": task})
            status = answer.get("status") if isinstance(answer, dict) else None
            if status in ("new", "processing"):
                continue
            url = answer.get("file_to_download") if isinstance(answer, dict) else None
            if status != "completed" or not isinstance(url, str):
                raise UnisenderError("Выгрузка UniSender не завершилась успешно.")
            request = Request(storage_url(url))
            raw = self._retry(lambda: self._read_once(request, "Скачивание выгрузки", EXPORT_LIMIT, 300, sized=True))
            return load(raw, requested_at)
        raise UnisenderError("Выгрузка UniSender не готова за 10 минут. Проход остановлен.")
