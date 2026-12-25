"""Stage E2.1 without a database: price text, link policy, answers of the site, secrets, compose, no write path outside the executor."""
from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest

from publisher.prices import codes
from publisher.prices.model import change_pct, money, not_exact, price_text
from publisher.prices.site import PriceReader
from publisher.prices.worker import database_config
from publisher.targets.base import SiteTarget
from publisher.targets.bitrix_writer import PriceWriter, SecretError, classify, clean_error, write_webhook
from publisher.targets.sterbrust_bitrix import SterbrustBitrix
from universal_supplier.price_lists.site_reader import SiteReadError

ROOT = Path(__file__).resolve().parents[1]
READ, WRITE = "https://sterbrust.com/rest/1/TESTREADNOTREAL/", "https://sterbrust.com/rest/2/TESTWRITENOTREAL/"


def test_money_is_exact_kopecks():
    assert money("1000") == Decimal("1000.00") and price_text(money("1000.5")) == "1000.50"
    for bad in (None, True, "", "abc", "NaN", "Infinity", "10.001", "1e30"):
        assert money(bad) is None, bad
    assert change_pct(Decimal(1000), Decimal(1150)) == Decimal(15) and change_pct(Decimal(0), Decimal(5)) is None


@pytest.mark.parametrize("raw,expected", [("от 1 000 ₽", True), ("цена от 5", True), ("1000-2000", True), ("1 000 – 2 000", True), ("по запросу", True), ("Договорная", True),
                                          ("1 000 ₽", False), ("12 345,67 руб.", False), ("Ноутбук отличный 100", False), (None, False)])
def test_text_that_is_not_one_price(raw, expected):
    assert not_exact(raw) is expected


@pytest.mark.parametrize("status,body,kind", [
    (200, {"result": {"price": {"id": 1}}}, "ok"), (200, {"error": "0", "error_description": "Price is not exists"}, "rejected"), (400, {"error": "100", "error_description": "x"}, "rejected"),
    (200, {"error": "200040300020", "error_description": "Access Denied"}, "auth"), (401, {"error": "NO_AUTH_FOUND"}, "auth"), (403, None, "auth"), (404, {"error": "ERROR_METHOD_NOT_FOUND"}, "auth"),
    (429, None, "limit"), (503, {"error": "QUERY_LIMIT_EXCEEDED"}, "limit"), (500, {"error": "INTERNAL"}, "unknown"), (502, None, "unknown"), (200, None, "unknown"), (200, {}, "unknown"), (301, None, "unknown")])
def test_only_a_clear_answer_counts(status, body, kind):
    assert classify(status, body).kind == kind


def test_errors_never_carry_a_link_or_a_token():
    text = clean_error("ERR", f"bad url {WRITE}catalog.price.update token abcdef0123456789abcdef")
    assert "NOTREAL" not in text and "abcdef0123456789" not in text and "ERR" in text

    def post(url, pairs):
        raise ConnectionError(url)
    answer = PriceWriter(WRITE, post, min_interval=0).update(5, Decimal("10"))
    assert answer.kind == "unknown" and "NOTREAL" not in str(answer)


def test_the_writer_knows_two_methods_and_their_fields():
    sent = []
    writer = PriceWriter(WRITE, lambda url, pairs: sent.append((url, pairs)) or (200, {"result": True}), min_interval=0)
    writer.update(5, Decimal("1100.5"))
    assert sent == [(WRITE + "catalog.price.update/", [("id", "5"), ("fields[price]", "1100.50"), ("fields[currency]", "RUB")])]
    for bad in ((0, Decimal(1)), (5, Decimal(0)), (5, Decimal("NaN")), ("5", Decimal(1))):
        with pytest.raises(ValueError):
            writer.update(*bad)
    sent.clear()
    writer.add(7, 1, Decimal("216734"))
    assert sent == [(WRITE + "catalog.price.add/", [("fields[productId]", "7"), ("fields[catalogGroupId]", "1"), ("fields[price]", "216734.00"),
                                                    ("fields[currency]", "RUB")])]
    for bad in ((0, 1, Decimal(1)), (7, None, Decimal(1)), (7, 1, Decimal(0)), ("7", 1, Decimal(1))):
        with pytest.raises(ValueError):
            writer.add(*bad)


def test_the_reader_refuses_any_write_method():
    reader = PriceReader(READ, lambda url, payload: {"result": {}}, min_interval=0)
    for method in ("catalog.price.update", "catalog.price.add", "catalog.price.modify", "catalog.product.update", "method.get"):
        with pytest.raises(SiteReadError):
            reader._call(method, {})


def test_nothing_else_in_the_publisher_can_write_to_the_site():
    for path in (ROOT / "publisher").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path.name != "bitrix_writer.py":
            assert "catalog.price.update" not in text and "catalog.price.add" not in text, path
        assert not re.search(r"catalog\.(price\.modify|price\.delete|product\.(add|update|delete))", text), path
    for name in ("mcp_server.py", "mcp_tools.py", "mcp_manifest.py", "web/prices.py", "prices/store.py"):
        text = (ROOT / "publisher" / name).read_text(encoding="utf-8")
        assert "PriceWriter" not in text and "write_webhook" not in text and "executor" not in text.split('"""', 2)[2], name


def test_the_write_webhook_has_one_host_and_its_own_secret(tmp_path):
    base = "https://sterbrust.com"
    (tmp_path / "w").write_text(WRITE)
    assert write_webhook(tmp_path, "w", READ, base) == WRITE
    (tmp_path / "evil").write_text("https://evil.example.com/rest/2/NOTREAL/")
    (tmp_path / "plain").write_text("http://sterbrust.com/rest/2/NOTREAL/")
    (tmp_path / "empty").write_text("")
    for name, host, code in (("evil", base, "SECRET_INVALID"), ("plain", base, "SECRET_INVALID"), ("empty", base, "SECRET_MISSING"), ("none", base, "SECRET_MISSING"),
                             ("../w", base, "SECRET_MISSING"), (None, base, "SECRET_MISSING"), ("w", "https://evil.example.com", "SECRET_INVALID")):
        with pytest.raises(SecretError) as error:
            write_webhook(tmp_path, name, READ, host)
        assert error.value.code == code and "NOTREAL" not in str(error.value)
    with pytest.raises(SecretError) as error:
        write_webhook(tmp_path, "w", WRITE, base)
    assert error.value.code == "SECRET_SAME_AS_READ"


def test_the_target_implements_the_interface_and_every_code_has_a_text():
    assert isinstance(SterbrustBitrix(None, None, 1), SiteTarget)
    assert SterbrustBitrix(None, None, 1).capabilities() == {"product": {"price"}, "offer": {"price"}}
    source = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "publisher" / "prices").glob("*.py"))
    for code in set(re.findall(r'Stop\("([A-Z_]+)"\)|return "([A-Z_]{5,})"', source)):
        name = next(filter(None, code))
        assert codes.text(name) != name, name


def test_compose_starts_the_executor_only_on_request_and_without_write():
    compose = (ROOT / "compose.release.yml").read_text(encoding="utf-8")
    block = compose[compose.index("  publisher-exec:"):compose.index("  # MCP server of the publisher")]
    assert "profiles: [publisher-exec]" in block and "PUBLISHER_WRITE_ENABLE: ${PUBLISHER_WRITE_ENABLE:-NO}" in block
    assert "PUBLISHER_TARGETS_ENABLED: ${PUBLISHER_TARGETS_ENABLED:-}" in block and "PUBLISHER_STANDING_RULES_ENABLED: ${PUBLISHER_STANDING_RULES_ENABLED:-NO}" in block
    assert compose.count("publisher.prices.worker") == 1 and "NOTREAL" not in block and "/rest/" not in block


def test_the_worker_database_password_comes_from_a_file(tmp_path):
    (tmp_path / "pw").write_text("not-a-real-one\n")
    env = {"PUBLISHER_EXEC_DB_USER": "publisher_exec", "PUBLISHER_EXEC_DB_NAME": "db", "PUBLISHER_EXEC_DB_PASSWORD_FILE": str(tmp_path / "pw")}
    assert (database_config(env).user, database_config(env).password) == ("publisher_exec", "not-a-real-one")
    with pytest.raises(SystemExit):
        database_config({**env, "PUBLISHER_EXEC_DB_PASSWORD_FILE": str(tmp_path / "none")})
