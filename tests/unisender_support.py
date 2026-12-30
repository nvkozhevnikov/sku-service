"""An imitation of the UniSender API below the HTTP client.  Synthetic contacts only."""
import csv
import json
from datetime import UTC, datetime
from email.message import Message
from io import BytesIO, StringIO
from urllib.error import HTTPError
from urllib.parse import parse_qs

from unisender.snapshot import REQUIRED

API_KEY = "fixture-" + "sample-api-key"
FILE_URL = "https://usdata.s3.unisender.ru/export.csv?signature=synthetic-signature"
NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
SUBSCRIBED = "2026-12-01 10:00:00"
CONFIRMED = "2026-12-01 10:05:00"
PHONE, IP = "+79990001122", "192.0.2.55"
SOURCE, PERSONAL, BUSINESS = 10, 21, 22  # deliberately not 2/911/912: no number may be fixed in the code


def row(number, email, lists=(SOURCE,), when=SUBSCRIBED, **changes):
    values = dict.fromkeys(REQUIRED, "")
    values.update(id=str(number), email=email, email_status="active", email_availability="available", contact_status="active",
                  email_list_ids=",".join(map(str, lists)), email_subscribe_times=",".join([when] * len(lists)),
                  email_confirm_time=CONFIRMED, email_add_time=when, phone=PHONE, phone_status="active",
                  phone_availability="available", email_request_ip=IP)
    values.update(changes)
    return values


def to_csv(rows, header=None):
    out = StringIO()
    writer = csv.DictWriter(out, header or list(rows[0]), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


class Response(BytesIO):
    chunked = False

    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Length"] = str(len(body) if length is None else length)


class FakeUnisender:
    def __init__(self, rows=(), lists=None):
        self.rows = list(rows)
        self.lists = lists or [{"id": SOURCE, "title": "Основная база клиентов"}, {"id": PERSONAL, "title": "Физические лица"},
                               {"id": BUSINESS, "title": "Юридические лица"}, {"id": 77, "title": "Чужой"}]
        self.methods, self.waits, self.requests = [], [], []
        self.failures = []       # HTTP codes or answers to give first
        self.processing = 0      # polls before the export is ready
        self.body = None         # replaces the CSV
        self.declared = None
        self.before_file = lambda: None

    def open(self, request, timeout=None):
        self.requests.append(request)
        if request.full_url == FILE_URL:
            assert request.get_method() == "GET"
            self.methods.append("file")
            self.before_file()
            return Response(self.body if self.body is not None else to_csv(self.rows), self.declared)
        assert request.get_method() == "POST" and request.full_url.startswith("https://api.unisender.com/ru/api/")
        assert API_KEY not in request.full_url
        method = request.full_url.removeprefix("https://api.unisender.com/ru/api/")
        self.methods.append(method)
        fields = parse_qs(request.data.decode())
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, int):
                headers = Message()
                headers["Retry-After"] = "7"
                raise HTTPError(request.full_url, failure, "secret provider text", headers, BytesIO(b"provider body"))
            return self._json(failure)
        if fields["api_key"] != [API_KEY]:
            return self._json({"error": "bad key", "code": "invalid_api_key"})
        if method == "getLists":
            return self._json({"result": self.lists})
        if method == "async/exportContacts":
            return self._json({"result": {"task_uuid": "task-0001", "status": "new"}})
        if method == "async/getTaskResult":
            if self.processing:
                self.processing -= 1
                return self._json({"result": {"status": "processing"}})
            return self._json({"result": {"status": "completed", "file_to_download": FILE_URL}})
        raise AssertionError(f"forbidden method {method}")

    @staticmethod
    def _json(value):
        return Response(json.dumps(value).encode())
