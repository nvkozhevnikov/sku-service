"""Connectors of the channel layer with a fake HTTP session: hosts, redirects, limits, retries, Yandex.Disk, Google."""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone

import pytest
import requests

from supply_channels.config import Limits
from supply_channels.connectors import (ChannelRef, GoogleSheetConnector, HttpFeedConnector, PreviousVersion,
                                        YandexDiskConnector, build_connector, receive_upload)
from supply_channels.errors import ChannelError
from supply_channels.storage import FileStore
from supply_channels_support import YML, write_xlsx

LIMITS = Limits(max_file_bytes=1024 * 1024, http_attempts=3)
PUBLIC = lambda host: ["93.184.216.34"]  # noqa: E731
CSV = "Артикул;Бренд;Наименование;Цена\r\nA-1;Acme;Станок;100\r\n".encode()


class Response:
    def __init__(self, status=200, body=b"", headers=None, payload=None):
        self.status_code, self.body, self.headers, self._payload = status, body, headers or {}, payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        for index in range(0, len(self.body), size):
            yield self.body[index:index + size]

    @property
    def content(self):
        return json.dumps(self._payload).encode() if self._payload is not None else self.body

    def json(self):
        return self._payload


class Session:
    """Answers by URL prefix; records every call.  An entry may be a list: one answer per call."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True, stream=False):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for prefix, answer in self.routes.items():
            if url.startswith(prefix):
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected request {url}")


@pytest.fixture
def store(tmp_path):
    return FileStore(tmp_path / "files")


def feed(session, **kw):
    channel = ChannelRef(1, "http_feed", "https://feeds.example.com/price.csv", ("feeds.example.com",), file_format="csv")
    connector = HttpFeedConnector(LIMITS, session=session, sleep=lambda s: None, resolver=PUBLIC)
    return connector, channel


# ------------------------------------------------------------------ http_feed

def test_feed_downloads_stores_hash_and_modified_time(store):
    modified = "Wed, 16 Dec 2026 08:00:00 GMT"
    session = Session({"https://feeds.example.com/": Response(200, CSV, {"ETag": '"v1"', "Last-Modified": modified})})
    connector, channel = feed(session)
    got = connector.fetch(channel, None, store)
    assert got.format == "csv" and got.size == len(CSV) and got.etag == '"v1"'
    assert got.remote_modified_at == datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)   # file time, not download time
    assert got.temp_path.read_bytes() == CSV


def test_feed_sends_conditional_headers_and_stops_on_304(store):
    session = Session({"https://feeds.example.com/": Response(304)})
    connector, channel = feed(session)
    assert connector.fetch(channel, PreviousVersion(etag='"v1"', sha256="x" * 64), store) is None
    assert session.calls[0][2]["If-None-Match"] == '"v1"'
    assert not list((store.incoming).glob("*")) if store.incoming.exists() else True


def test_redirect_to_another_host_is_refused(store):
    session = Session({"https://feeds.example.com/": Response(302, headers={"Location": "https://other.example.net/p.csv"})})
    connector, channel = feed(session)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "HOST_NOT_ALLOWED"


def test_redirect_inside_the_list_is_followed(store):
    session = Session({"https://feeds.example.com/price.csv": Response(302, headers={"Location": "/v2/price.csv"}),
                       "https://feeds.example.com/v2/": Response(200, CSV)})
    connector, channel = feed(session)
    assert connector.fetch(channel, None, store).size == len(CSV)


def test_feed_host_must_be_on_the_passport_list(store):
    connector, _ = feed(Session({}))
    channel = ChannelRef(1, "http_feed", "https://feeds.example.com/p.csv", ("another.example.com",))
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "HOST_NOT_ALLOWED"


def test_login_page_instead_of_a_file_is_refused_and_leaves_no_temp_file(store):
    session = Session({"https://feeds.example.com/": Response(200, b"<!DOCTYPE html><html>Login</html>")})
    connector, channel = feed(session)
    channel = ChannelRef(1, "http_feed", channel.source_ref, channel.allowed_hosts)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "HTML_INSTEAD_OF_FILE"
    assert list(store.incoming.glob("*")) == []


def test_text_html_content_type_is_refused(store):
    session = Session({"https://feeds.example.com/": Response(200, CSV, {"Content-Type": "text/html; charset=utf-8"})})
    connector, channel = feed(session)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "HTML_INSTEAD_OF_FILE"


def test_feed_over_the_size_limit_is_cut_off_without_keeping_the_part(store):
    session = Session({"https://feeds.example.com/": Response(200, b"a;b\r\n" + b"x" * (2 * 1024 * 1024))})
    connector, channel = feed(session)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "FILE_TOO_LARGE" and list(store.incoming.glob("*")) == []


def test_format_in_passport_must_match_the_bytes(store):
    session = Session({"https://feeds.example.com/": Response(200, YML.encode())})
    connector, channel = feed(session)           # passport says csv, the bytes are XML
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "FORMAT_MISMATCH" and list(store.incoming.glob("*")) == []


def test_feed_retries_a_broken_network_and_a_5xx_then_succeeds(store):
    session = Session({"https://feeds.example.com/": [requests.ConnectionError("cut"), Response(503), Response(200, CSV)]})
    connector, channel = feed(session)
    assert connector.fetch(channel, None, store).size == len(CSV) and len(session.calls) == 3


def test_feed_gives_up_after_three_attempts(store):
    session = Session({"https://feeds.example.com/": requests.ConnectionError("down")})
    connector, channel = feed(session)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "SOURCE_UNAVAILABLE" and len(session.calls) == 3


def test_access_denied_and_not_found_are_not_retried(store):
    for status, code in ((403, "ACCESS_DENIED"), (404, "SOURCE_NOT_FOUND")):
        session = Session({"https://feeds.example.com/": Response(status)})
        connector, channel = feed(session)
        with pytest.raises(ChannelError) as error:
            connector.fetch(channel, None, store)
        assert error.value.code == code and len(session.calls) == 1


# ------------------------------------------------------------------ yandex_disk

LINK = "https://disk.yandex.ru/d/AbCdEf"
API = "https://cloud-api.yandex.net/v1/disk/public/resources"


def yandex(routes, hosts=()):
    session = Session(routes)
    connector = YandexDiskConnector(LIMITS, session=session, sleep=lambda s: None, resolver=PUBLIC)
    return connector, ChannelRef(2, "yandex_disk", LINK, tuple(hosts), file_mask="price*.csv"), session


def test_yandex_public_file_is_downloaded(store):
    meta = {"type": "file", "name": "price.csv", "size": len(CSV), "modified": "2026-12-16T09:30:00+00:00"}
    connector, channel, session = yandex({
        API + "/download": Response(200, payload={"href": "https://downloader.disk.yandex.ru/disk/x/price.csv", "method": "GET"}),
        API: Response(200, payload=meta),
        "https://downloader.disk.yandex.ru/": Response(200, CSV)})
    got = connector.fetch(channel, None, store)
    assert got.original_name == "price.csv" and got.remote_modified_at == datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc)
    assert session.calls[0][1]["public_key"] == LINK


def test_yandex_folder_takes_the_newest_file_that_matches_the_mask(store):
    items = [{"type": "file", "name": "price_old.csv", "modified": "2026-12-01T00:00:00+00:00"},
             {"type": "file", "name": "price_new.csv", "modified": "2026-12-15T00:00:00+00:00", "size": len(CSV)},
             {"type": "file", "name": "other.csv", "modified": "2026-12-16T00:00:00+00:00"},
             {"type": "dir", "name": "price_dir"}]
    connector, channel, session = yandex({
        API + "/download": Response(200, payload={"href": "https://downloader.dst.yandex.ru/disk/y/p.csv"}),
        API: Response(200, payload={"type": "dir", "_embedded": {"items": items, "total": 4}}),
        "https://downloader.dst.yandex.ru/": Response(200, CSV)})
    got = connector.fetch(channel, None, store)
    assert got.original_name == "price_new.csv"
    download_call = [c for c in session.calls if c[0].endswith("/download")][0]
    assert download_call[1]["path"] == "/price_new.csv"


def test_yandex_unchanged_file_is_not_downloaded(store):
    meta = {"type": "file", "name": "price.csv", "size": 5, "modified": "2026-12-16T09:30:00+00:00", "sha256": "ab" * 32}
    connector, channel, session = yandex({API: Response(200, payload=meta)})
    previous = PreviousVersion(remote_modified_at=datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc), sha256="ab" * 32)
    assert connector.fetch(channel, previous, store) is None
    assert all("download" not in c[0] for c in session.calls)


def test_yandex_download_host_must_be_known_or_on_the_passport(store):
    meta = {"type": "file", "name": "price.csv", "size": len(CSV), "modified": "2026-12-16T09:30:00+00:00"}
    routes = {API + "/download": Response(200, payload={"href": "https://cdn.unknown.example/p.csv"}),
              API: Response(200, payload=meta), "https://cdn.unknown.example/": Response(200, CSV)}
    connector, channel, _ = yandex(routes)
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "YANDEX_DOWNLOAD_HOST_NOT_ALLOWED"
    connector, channel, _ = yandex(routes, hosts=["cdn.unknown.example"])      # a person adds the host to the passport
    assert connector.fetch(channel, None, store).size == len(CSV)


def test_yandex_link_must_be_a_public_disk_link(store):
    connector, channel, _ = yandex({})
    bad = ChannelRef(2, "yandex_disk", "https://evil.example.com/d/x", ())
    with pytest.raises(ChannelError) as error:
        connector.fetch(bad, None, store)
    assert error.value.code == "YANDEX_LINK_NOT_ALLOWED"


def test_yandex_folder_without_a_matching_file(store):
    connector, channel, _ = yandex({API: Response(200, payload={"type": "dir", "_embedded": {"items": [], "total": 0}})})
    with pytest.raises(ChannelError) as error:
        connector.fetch(channel, None, store)
    assert error.value.code == "YANDEX_NO_MATCHING_FILE"


# ------------------------------------------------------------------ google_sheet and manual upload

def test_google_sheet_reuses_the_price_module_fetch(store, monkeypatch, tmp_path):
    body = write_xlsx(tmp_path / "g.xlsx").read_bytes()
    seen = {}

    def fake(sheet_id, *, session=None, timeout=60.0, limit=0):
        seen.update(sheet_id=sheet_id, limit=limit)
        return body
    monkeypatch.setattr("supply_channels.connectors.google_sheet.fetch_google_xlsx", fake)
    connector = GoogleSheetConnector(LIMITS, session=object(), sleep=lambda s: None)
    got = connector.fetch(ChannelRef(3, "google_sheet", "sheet_Id-1"), None, store)
    assert got.format == "xlsx" and got.remote_modified_at is None and seen == {"sheet_id": "sheet_Id-1", "limit": LIMITS.max_file_bytes}


def test_google_sheet_errors_keep_their_code(store, monkeypatch):
    from universal_supplier.price_lists.fetch import FetchError

    def denied(*a, **k):
        raise FetchError("GOOGLE_ACCESS_DENIED", "403")
    monkeypatch.setattr("supply_channels.connectors.google_sheet.fetch_google_xlsx", denied)
    with pytest.raises(ChannelError) as error:
        GoogleSheetConnector(LIMITS, session=object(), sleep=lambda s: None).fetch(ChannelRef(3, "google_sheet", "x"), None, store)
    assert error.value.code == "GOOGLE_ACCESS_DENIED"


def test_manual_upload_checks_size_and_format(store):
    got = receive_upload(io.BytesIO(CSV), store, LIMITS, filename="C:\\docs\\price.csv", hint="csv")
    assert got.format == "csv" and got.original_name == "price.csv"
    with pytest.raises(ChannelError) as error:
        receive_upload(io.BytesIO(b"x" * (2 * 1024 * 1024)), store, LIMITS, filename="big.csv")
    assert error.value.code == "FILE_TOO_LARGE"
    with pytest.raises(ChannelError) as error:
        receive_upload(io.BytesIO(b""), store, LIMITS, filename="empty.csv")
    assert error.value.code == "FILE_EMPTY"
    assert list(store.incoming.glob("*")) == [got.temp_path]       # only the accepted file is left


def test_file_store_places_by_hash_and_refuses_bad_paths(store, tmp_path):
    got = receive_upload(io.BytesIO(CSV), store, LIMITS, filename="p.csv")
    relative = store.place(5, got.temp_path, got.sha256, got.format)
    assert relative == f"5/{got.sha256}.csv" and store.path(relative).read_bytes() == CSV
    for bad in ("../x.csv", "5/../../etc/passwd", "5/x.csv", "/abs/x"):
        with pytest.raises(ChannelError):
            store.path(bad)
    assert store.remove(relative) is True and store.remove(relative) is False


def test_polling_connector_factory():
    assert isinstance(build_connector("http_feed", LIMITS), HttpFeedConnector)
    with pytest.raises(ValueError):
        build_connector("manual_upload", LIMITS)
