"""Supply channels on a real scratch PostgreSQL (migration 029): the whole path from a file to ``offers``.

Same opt-in as the other scratch-DB suites.  Covers ТЗ 13.1 item 2 (structure change, incomplete file, repeated
file) and the E0b acceptance: provenance, freshness, disappearance rules, thresholds, retention.
"""
from __future__ import annotations

import io
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row

from test_kami_lifecycle_db import DB, scratch_config
from supply_channels.config import Limits
from supply_channels.errors import ChannelError
from supply_channels.service import ChannelService
from supply_channels.storage import FileStore
from supply_channels.store import PostgresChannelStore
from supply_channels_support import CSV_PROFILE, HEADERS, ROWS, write_csv

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=1)
T2 = T0 + timedelta(days=2)
T3 = T0 + timedelta(days=3)


@pytest.fixture
def env(tmp_path):
    if os.environ.get("KAMI_LIFECYCLE_TEST_DB") != DB:
        pytest.skip("Explicit scratch DB opt-in required; never use RC")
    config = scratch_config()
    token = uuid.uuid4().hex[:10]
    with psycopg.connect(**config.kwargs(), autocommit=True, row_factory=dict_row) as c:
        supplier = c.execute("""INSERT INTO suppliers(code, name, base_url, adapter_name, enabled)
                                VALUES (%s, 'Файловый тест', 'https://files.example.com/', 'supply_channels', false) RETURNING id""",
                             ("file_" + token,)).fetchone()["id"]
        user = c.execute("""INSERT INTO app_users(username, display_name, password_hash, role)
                            VALUES (%s, 'Оператор', 'scrypt$x', 'ADMIN') RETURNING id""", ("op" + token,)).fetchone()["id"]
    store = PostgresChannelStore(config)
    channel = store.create_channel(supplier, {
        "channel_kind": "MANUAL_UPLOAD", "connector": "manual_upload", "price_type": "dealer", "currency": "RUB",
        "frequency_hours": 24, "missing_after_versions": 2, "enabled": True})
    clock = {"now": T3}
    # The row-count gate is the subject of one test only; the sample files here are tiny, so it is wide open by default.
    service = ChannelService(store, FileStore(tmp_path / "files"), Limits(max_rows_change_share=10.0), now=lambda: clock["now"])

    class Env:
        pass
    e = Env()
    e.config, e.store, e.service, e.supplier, e.channel, e.user, e.tmp, e.clock = config, store, service, supplier, channel, user, tmp_path, clock
    e.token, e.supplier_code = token, "file_" + token

    def q(sql, *params):
        with psycopg.connect(**config.kwargs(), autocommit=True, row_factory=dict_row) as c:
            return c.execute(sql, params).fetchall()
    e.q = q

    def upload(rows, *, modified=T1, name=None, headers=HEADERS):
        name = name or f"{uuid.uuid4().hex[:6]}.csv"
        path = write_csv(tmp_path / name, rows, headers)
        return service.upload(channel, io.BytesIO(path.read_bytes()), name, modified_at=modified)

    def approve(*, complete=True, mapping=CSV_PROFILE, file_id=None):
        file_id = file_id or q("SELECT max(id) AS id FROM supply_channels.source_files WHERE channel_id=%s", channel)[0]["id"]
        profile_id, probe = service.propose_profile(channel, mapping, file_id, is_complete=complete, user_id=user)
        return profile_id, service.approve_profile(profile_id, user), probe

    def drain():
        done = []
        while (file_id := service.process_next()) is not None:
            done.append(file_id)
        return done

    def offers():
        return {r["external_offer_id"]: r for r in q(
            "SELECT * FROM offers WHERE supplier_id=%s ORDER BY external_offer_id", supplier)}

    def status(file_id):
        return q("SELECT status, error_code, rows_total, rows_ok, rows_rejected FROM supply_channels.source_files WHERE id=%s",
                 file_id)[0]
    e.upload, e.approve, e.drain, e.offers, e.status = upload, approve, drain, offers, status
    return e


def first_load(env):
    """Upload the sample file, approve a complete-file profile, process.  Returns the file id."""
    file_id = env.upload(ROWS)
    env.approve()
    assert env.drain() == [file_id]
    return file_id


# ------------------------------------------------------------------ the path to offers

def test_file_without_an_approved_profile_waits(env):
    file_id = env.upload(ROWS)
    assert env.drain() == [file_id]
    assert env.status(file_id)["status"] == "NEEDS_PROFILE" and env.offers() == {}


def test_approving_a_profile_sends_the_waiting_version_back_to_the_queue(env):
    file_id = env.upload(ROWS)
    env.drain()
    _, queued, probe = env.approve()
    assert queued == 1 and probe.stats.rows_total == 3
    assert env.drain() == [file_id] and env.status(file_id)["status"] == "INGESTED"


def test_rows_reach_offers_with_provenance_and_file_time(env):
    file_id = first_load(env)
    rows = env.offers()
    assert set(rows) == {"art:ACME:A-100", "art:ACME:A-200", "art:BETA:B-300"}
    a = rows["art:ACME:A-100"]
    assert (a["price"], a["currency"], a["availability_normalized"], a["quantity"], a["price_type"]) == \
           (Decimal("100000"), "RUB", "in_stock", Decimal("5"), "dealer")
    assert a["source_file_id"] == file_id and a["source_row_no"] == 2 and a["price_source"] == f"file:{file_id}#2"
    assert a["last_seen_at"] == T1                                  # the file's own modification time, not the fetch time
    assert rows["art:ACME:A-200"]["quantity"] == Decimal("10")      # ">10" -> 10
    assert rows["art:BETA:B-300"]["price"] is None and rows["art:BETA:B-300"]["availability_normalized"] == "out_of_stock"
    product = env.q("SELECT * FROM source_products WHERE supplier_id=%s AND external_id='art:ACME:A-100'", env.supplier)[0]
    assert (product["sku"], product["brand_raw"], product["name"], product["barcode"], product["last_source_file_id"]) == \
           ("A-100", "Acme", "Станок токарный", "4006381333931", file_id)
    assert product["source_url"].startswith("https://files.example.com/#channel-")
    assert product["raw_data"]["origin"] == {"kind": "file", "channel_id": env.channel, "file_id": file_id, "row": 2}


def test_observations_carry_a_file_origin_and_no_capture(env):
    file_id = first_load(env)
    observations = env.q("SELECT * FROM offer_commercial_observations WHERE supplier_id=%s ORDER BY source_row_no", env.supplier)
    assert len(observations) == 3
    assert all(o["capture_id"] is None and o["source_file_id"] == file_id for o in observations)
    assert [o["source_row_no"] for o in observations] == [2, 3, 4]
    assert observations[0]["price_state"] == "numeric_public" and observations[0]["price_type"] == "dealer"
    assert observations[2]["price_state"] == "price_on_request" and observations[2]["price"] is None
    assert observations[0]["observed_at"] == T1
    assert observations[0]["extraction_evidence"]["origin"]["file_id"] == file_id


def test_crawl_run_records_the_ingest(env):
    file_id = first_load(env)
    run = env.q("SELECT * FROM crawl_runs WHERE supplier_id=%s", env.supplier)[0]
    assert run["crawl_type"] == "file_ingest" and run["status"] == "succeeded" and run["new_count"] == 3
    assert env.q("SELECT crawl_run_id FROM supply_channels.source_files WHERE id=%s", file_id)[0]["crawl_run_id"] == run["id"]


def test_ingested_cards_are_visible_to_the_existing_matching_loader(env):
    first_load(env)
    from universal_supplier.identity_service import _load_cards
    from universal_supplier.matching_input import matching_product
    with psycopg.connect(**env.config.kwargs()) as c:
        cards, _ = _load_cards(c, env.supplier_code)
    by_sku = {card.sku: card for card in cards}
    product = matching_product(by_sku["A-100"].as_jsonable())
    assert (product.brand, product.supplier_article, product.name) == ("Acme", "A-100", "Станок токарный")
    assert by_sku["A-100"].price == Decimal("100000") and by_sku["A-100"].currency == "RUB"


# ------------------------------------------------------------------ repeat, change, structure

def test_the_same_file_again_changes_nothing(env):
    first_load(env)
    before = env.q("SELECT * FROM offers WHERE supplier_id=%s ORDER BY id", env.supplier)
    versions = env.q("SELECT count(*) AS n FROM supply_channels.source_files WHERE channel_id=%s", env.channel)[0]["n"]
    again = env.upload(ROWS, modified=T2)                 # identical bytes, later file time
    assert again is None and env.drain() == []
    assert env.q("SELECT * FROM offers WHERE supplier_id=%s ORDER BY id", env.supplier) == before
    assert env.q("SELECT count(*) AS n FROM supply_channels.source_files WHERE channel_id=%s", env.channel)[0]["n"] == versions
    assert env.q("SELECT count(*) AS n FROM offer_commercial_observations WHERE supplier_id=%s", env.supplier)[0]["n"] == 3
    assert len(env.q("SELECT 1 FROM crawl_runs WHERE supplier_id=%s", env.supplier)) == 1


def test_reprocessing_a_version_is_idempotent(env):
    file_id = first_load(env)
    env.store.requeue.__func__  # the operator action exists
    with psycopg.connect(**env.config.kwargs(), autocommit=True) as c:
        c.execute("UPDATE supply_channels.source_files SET status='FAILED' WHERE id=%s", (file_id,))
    env.store.requeue(file_id)
    assert env.drain() == [file_id]
    assert len(env.offers()) == 3
    assert env.q("SELECT count(*) AS n FROM offer_commercial_observations WHERE supplier_id=%s", env.supplier)[0]["n"] == 3


def test_a_new_version_updates_changed_rows_and_records_only_those(env):
    first_load(env)
    new_rows = [list(r) for r in ROWS]
    new_rows[0][3] = 110000                                # A-100 price up
    file_id = env.upload(new_rows, modified=T2)
    assert env.drain() == [file_id] and env.status(file_id)["status"] == "INGESTED"
    rows = env.offers()
    assert rows["art:ACME:A-100"]["price"] == Decimal("110000") and rows["art:ACME:A-100"]["source_file_id"] == file_id
    assert rows["art:ACME:A-100"]["last_changed_at"] == T2
    assert rows["art:ACME:A-200"]["last_changed_at"] == T1     # unchanged row keeps its change time, gets a new "seen"
    assert rows["art:ACME:A-200"]["last_seen_at"] == T2
    observations = env.q("SELECT source_file_id, price FROM offer_commercial_observations WHERE supplier_id=%s "
                         "AND source_file_id=%s", env.supplier, file_id)
    assert [o["price"] for o in observations] == [Decimal("110000")]
    run = env.q("SELECT * FROM crawl_runs WHERE supplier_id=%s ORDER BY id DESC LIMIT 1", env.supplier)[0]
    assert (run["new_count"], run["changed_count"], run["unchanged_count"]) == (0, 1, 2)


def test_a_changed_structure_stops_the_load_and_alerts(env, caplog):
    first_load(env)
    before = env.q("SELECT * FROM offers WHERE supplier_id=%s ORDER BY id", env.supplier)
    renamed = HEADERS[:3] + ["Цена руб."] + HEADERS[4:]
    with caplog.at_level("WARNING"):
        file_id = env.upload([[*r] for r in ROWS], modified=T2, headers=renamed)
        env.drain()
    state = env.status(file_id)
    assert state["status"] == "STRUCTURE_CHANGED" and state["rows_total"] == 0     # nothing is loaded, not even a part
    assert env.q("SELECT * FROM offers WHERE supplier_id=%s ORDER BY id", env.supplier) == before
    assert any("supply_channel_alert code=STRUCTURE_CHANGED" in r.message for r in caplog.records)


def test_a_new_profile_version_releases_a_changed_structure(env):
    first_load(env)
    renamed = HEADERS[:3] + ["Цена руб."] + HEADERS[4:]
    file_id = env.upload([[*r] for r in ROWS], modified=T2, headers=renamed)
    env.drain()
    mapping = {**CSV_PROFILE, "columns": {**CSV_PROFILE["columns"], "price": "Цена руб."}}
    _, queued, _ = env.approve(mapping=mapping, file_id=file_id)
    assert queued == 1 and env.drain() == [file_id] and env.status(file_id)["status"] == "INGESTED"


def test_the_same_structure_with_other_rows_is_accepted(env):
    first_load(env)
    file_id = env.upload([["N-1", "Acme", "Новый", 5, "RUB", 1, ""], *ROWS], modified=T2)
    env.drain()
    assert env.status(file_id)["status"] == "INGESTED" and len(env.offers()) == 4


# ------------------------------------------------------------------ thresholds (ТЗ 12.3)

def test_too_many_rejected_rows_hold_the_version(env):
    first_load(env)
    bad = [[*ROWS[0]], ["", "Acme", "Без артикула", 1, "RUB", 1, ""], ["", "Acme", "Ещё", 1, "RUB", 1, ""], [*ROWS[1]], [*ROWS[2]]]
    file_id = env.upload(bad, modified=T2)
    env.drain()
    state = env.status(file_id)
    assert state["status"] == "AWAITING_DECISION" and state["error_code"] == "TOO_MANY_REJECTED"
    assert state["rows_rejected"] == 2 and env.offers()["art:ACME:A-100"]["source_file_id"] != file_id   # nothing was written
    env.store.requeue(file_id, override_gate=True)                       # the operator accepts it
    env.drain()
    assert env.status(file_id)["status"] == "INGESTED"


def test_a_big_change_of_the_row_count_holds_the_version(env):
    env.service.limits = Limits()                         # the real thresholds
    first_load(env)
    extra = [["N-1", "Acme", "Новый 1", 5, "RUB", 1, ""], ["N-2", "Acme", "Новый 2", 6, "RUB", 1, ""]]
    file_id = env.upload(ROWS + extra, modified=T2)      # 3 rows -> 5 rows: +66%
    env.drain()
    assert env.status(file_id)["error_code"] == "ROWS_COUNT_CHANGED" and len(env.offers()) == 3
    assert env.offers()["art:BETA:B-300"]["missed_crawls"] == 0          # a held version counts nobody as missing


# ------------------------------------------------------------------ disappearance (ТЗ 6.6)

def two_of_three(env, modified):
    return env.upload(ROWS[:2] + [["C-400", "Cee", "Новая", 1, "RUB", 1, ""]], modified=modified)


def test_a_card_missing_from_complete_files_becomes_not_offered_after_n_versions_never_inactive(env):
    first_load(env)
    one = two_of_three(env, T2)
    env.drain()
    b = env.offers()["art:BETA:B-300"]
    assert b["missed_crawls"] == 1 and b["availability_raw"] != "NOT_IN_COMPLETE_FILE"   # one version never removes a card
    two = env.upload(ROWS[:2] + [["C-400", "Cee", "Новая", 2, "RUB", 1, ""]], modified=T3)
    env.drain()
    b = env.offers()["art:BETA:B-300"]
    assert b["missed_crawls"] == 2 and b["availability_normalized"] == "out_of_stock" and b["quantity"] == 0
    assert b["availability_raw"] == "NOT_IN_COMPLETE_FILE"
    product = env.q("SELECT active FROM source_products WHERE supplier_id=%s AND external_id='art:BETA:B-300'", env.supplier)[0]
    assert product["active"] is True and b["active"] is True             # deactivation is only a person's act
    assert env.offers()["art:ACME:A-100"]["missed_crawls"] == 0 and one and two


def test_a_card_that_returns_is_restored(env):
    first_load(env)
    two_of_three(env, T2)
    env.upload(ROWS[:2] + [["C-400", "Cee", "Новая", 2, "RUB", 1, ""]], modified=T3)
    env.drain()
    env.upload(ROWS + [["C-400", "Cee", "Новая", 2, "RUB", 1, ""]], modified=T3 + timedelta(days=1))
    env.drain()
    b = env.offers()["art:BETA:B-300"]
    assert b["missed_crawls"] == 0 and b["availability_raw"] == "0" and b["availability_normalized"] == "out_of_stock"


def test_an_incomplete_file_never_marks_a_card_missing(env):
    env.upload(ROWS)
    env.approve(complete=False)
    env.drain()
    for day, modified in enumerate((T2, T3, T3 + timedelta(days=1)), start=1):
        env.upload(ROWS[:1] + [["Z-%d" % day, "Zed", "Другая", 1, "RUB", 1, ""]], modified=modified)
        env.drain()
    rows = env.offers()
    assert rows["art:BETA:B-300"]["missed_crawls"] == 0 and rows["art:ACME:A-200"]["availability_raw"] == ">10"


def test_an_older_file_does_not_overwrite_newer_values(env):
    first_load(env)
    newer = [[*r] for r in ROWS]
    newer[0][3] = 120000
    env.upload(newer, modified=T3)
    env.drain()
    older = [[*r] for r in ROWS]
    older[0][3] = 90000
    older[0][2] = "Старое название"
    env.upload(older, modified=T2)                       # arrives late, describes an earlier moment
    env.drain()
    assert env.offers()["art:ACME:A-100"]["price"] == Decimal("120000")
    product = env.q("SELECT name FROM source_products WHERE supplier_id=%s AND external_id='art:ACME:A-100'", env.supplier)[0]
    assert product["name"] == "Станок токарный"                 # the card is not rewritten either


# ------------------------------------------------------------------ channel rules

def test_a_supplier_with_page_cards_is_detected(env):
    assert env.store.has_page_origin_products(env.supplier) is False
    first_load(env)
    assert env.store.has_page_origin_products(env.supplier) is False     # file cards are not page cards
    with psycopg.connect(**env.config.kwargs(), autocommit=True) as c:
        c.execute("""INSERT INTO source_products(supplier_id, external_id, external_id_is_stable, name, source_url, first_seen_at, last_seen_at)
                     VALUES (%s, 'page-1', true, 'С сайта', 'https://files.example.com/p/1', now(), now())""", (env.supplier,))
    assert env.store.has_page_origin_products(env.supplier) is True


def test_one_passport_per_supplier(env):
    with pytest.raises(psycopg.errors.UniqueViolation):
        env.store.create_channel(env.supplier, {"channel_kind": "HTTP_FEED", "connector": "http_feed", "source_ref": "https://f.example.com/a"})


def test_upload_goes_only_to_a_manual_channel(env):
    other = env.store.ensure_file_supplier("feed_" + env.token, "Фид", "https://feed.example.com/")
    feed = env.store.create_channel(other, {"channel_kind": "HTTP_FEED", "connector": "http_feed",
                                            "source_ref": "https://feed.example.com/p.csv", "allowed_hosts": ["feed.example.com"]})
    with pytest.raises(ChannelError) as error:
        env.service.upload(feed, io.BytesIO(b"a;b\r\n1;2\r\n"), "x.csv")
    assert error.value.code == "CHANNEL_NOT_UPLOADABLE"
    assert env.q("SELECT channel_kind FROM suppliers WHERE id=%s", other)[0]["channel_kind"] == "HTTP_FEED"


# ------------------------------------------------------------------ polling through the service

def test_poll_registers_a_version_and_stops_on_the_same_bytes(env, tmp_path):
    other = env.store.ensure_file_supplier("poll_" + env.token, "Опрос", "https://poll.example.com/")
    feed = env.store.create_channel(other, {"channel_kind": "HTTP_FEED", "connector": "http_feed", "enabled": True,
                                            "source_ref": "https://poll.example.com/p.csv", "frequency_hours": 24,
                                            "allowed_hosts": ["poll.example.com"], "file_format": "csv"})
    body = write_csv(tmp_path / "feed.csv").read_bytes()

    class Fake:
        def __init__(self, store, got):
            self.store, self.got, self.calls = store, got, 0

        def fetch(self, channel, previous, store):
            self.calls += 1
            from supply_channels.connectors import Fetched
            import hashlib
            handle, temp = store.new_temp()
            with handle:
                handle.write(self.got)
            return Fetched(temp, len(self.got), hashlib.sha256(self.got).hexdigest(), "csv",
                           remote_modified_at=T2, original_name="feed.csv")
    fake = Fake(env.store, body)
    service = ChannelService(env.store, FileStore(tmp_path / "poll-files"), Limits(), now=lambda: T3,
                             connector_factory=lambda name, limits: fake)
    first = service.poll(feed)
    assert first.outcome == "FETCHED" and first.file_id
    assert service.poll(feed).outcome == "NOT_DUE"                     # asked a moment ago: the interval protects the source
    again = service.poll(feed, force=True)
    assert again.outcome == "UNCHANGED" and again.file_id is None and fake.calls == 2   # same bytes: no new version
    channel = env.store.channel(feed)
    assert channel["last_check_status"] == "UNCHANGED" and channel["last_checked_at"] == T3
    stale_view = env.store.channels()
    row = next(r for r in stale_view if r["id"] == feed)
    assert row["latest_file"]["id"] == first.file_id and service.is_stale(row) is True   # nothing ingested yet


def test_a_connector_error_is_stored_and_alerted(env, tmp_path, caplog):
    other = env.store.ensure_file_supplier("err_" + env.token, "Ошибка", "https://err.example.com/")
    feed = env.store.create_channel(other, {"channel_kind": "HTTP_FEED", "connector": "http_feed", "enabled": True,
                                            "source_ref": "https://err.example.com/p.csv", "frequency_hours": 24,
                                            "allowed_hosts": ["err.example.com"]})

    class Down:
        def fetch(self, *a):
            raise ChannelError("SOURCE_UNAVAILABLE", "ConnectionError")
    service = ChannelService(env.store, FileStore(tmp_path / "err-files"), Limits(), now=lambda: T3,
                             connector_factory=lambda name, limits: Down())
    with caplog.at_level("WARNING"), pytest.raises(ChannelError):
        service.poll(feed)
    assert env.store.channel(feed)["last_check_status"] == "ERROR:SOURCE_UNAVAILABLE"
    assert any("supply_channel_alert code=SOURCE_UNAVAILABLE" in r.message for r in caplog.records)
    assert service.tick()["errors"] == []                            # an error is retried after an hour, not at once
    service.now = lambda: T3 + timedelta(hours=2)
    summary = service.tick()                                          # the loop survives and reports
    assert (feed, "SOURCE_UNAVAILABLE") in summary["errors"]


# ------------------------------------------------------------------ retention (ТЗ 6.7) and rates

def test_files_older_than_ninety_days_are_deleted_but_the_record_stays(env):
    file_id = first_load(env)
    row = env.store.file(file_id)
    path = env.service.files.path(row["path"])
    assert path.exists()
    env.clock["now"] = row["fetched_at"] + timedelta(days=89)
    assert env.service.purge_expired() == 0 and path.exists()
    env.clock["now"] = row["fetched_at"] + timedelta(days=91)
    assert env.service.purge_expired() == 1 and not path.exists()
    kept = env.store.file(file_id)
    assert kept["path"] is None and kept["path_purged_at"] is not None and kept["sha256"] == row["sha256"]
    assert len(env.offers()) == 3                                      # the parsed data stays


def test_shared_bytes_are_kept_while_a_newer_version_still_uses_them(env):
    first_load(env)
    changed = [[*r] for r in ROWS]
    changed[0][3] = 1
    env.upload(changed, modified=T2)
    env.drain()
    env.upload(ROWS, modified=T3)                       # back to the old bytes: same path as version 1
    env.drain()
    versions = env.store.files(env.channel)
    oldest, newest = versions[-1], versions[0]
    assert oldest["path"] == newest["path"]
    env.clock["now"] = oldest["fetched_at"] + timedelta(days=91)
    with psycopg.connect(**env.config.kwargs(), autocommit=True) as c:      # only the first version is outside the window
        c.execute("UPDATE supply_channels.source_files SET fetched_at=%s WHERE id=%s", (env.clock["now"] - timedelta(days=95), oldest["id"]))
        c.execute("UPDATE supply_channels.source_files SET fetched_at=%s WHERE id<>%s AND channel_id=%s", (env.clock["now"], oldest["id"], env.channel))
    env.service.purge_expired()
    assert env.service.files.path(newest["path"]).exists()


def test_fx_rates_are_stored_once_per_day(env):
    env.store.save_fx_rate("USD", datetime(2026, 12, 17).date(), 1, Decimal("92.1234"), T3, "https://www.cbr.ru/x", "a" * 64)
    env.store.save_fx_rate("USD", datetime(2026, 12, 17).date(), 1, Decimal("99.0000"), T3)
    latest = env.store.latest_fx_rate("USD")
    assert latest["rate"] == Decimal("92.123400") and latest["rate_date"].isoformat() == "2026-12-17"
