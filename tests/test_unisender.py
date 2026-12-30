"""UniSender lists: the snapshot, the matrix and the client.  Numbers in the names are the tests of the spec V5 §18."""
import ast
import hmac
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import Request

import pytest

from tests.unisender_support import (API_KEY, BUSINESS, FILE_URL, NOW, PERSONAL, SOURCE, SUBSCRIBED, FakeUnisender, row, to_csv)
from unisender import UnisenderError
from unisender import client as client_module
from unisender.client import Client, ExpectedList, NoRedirect, storage_url
from unisender.matrix import START, Member, Refusal, Rules, evaluate, is_mass
from unisender.service import alerts
from unisender.snapshot import REQUIRED, load
from unisender.store import clean_reason

ROOT = Path(__file__).resolve().parents[1]
UPPER = NOW - timedelta(minutes=5)
RULES = Rules(SOURCE, PERSONAL, BUSINESS, frozenset({"gmail.com", "ya.ru", "mail.ru"}), frozenset({"sales"}))
LISTS = (ExpectedList(SOURCE, "основная база", "prefix"), ExpectedList(PERSONAL, "физические лица"), ExpectedList(BUSINESS, "юридические лица"))


def prints(address):
    return tuple((version, hmac.digest(key, address.encode(), "sha256").hex()) for version, key in (("2", b"b" * 32), ("1", b"a" * 32)))


def run(*rows, rules=RULES, registry=(), journal=(), **options):
    return evaluate(load(to_csv(rows), NOW), rules, registry, journal, **{"upper": UPPER, "fingerprints": prints, **options})


def codes(*rows, **options):
    return {item.contact_id: item.code for item in run(*rows, **options).outcomes}


def code(value, **options):
    return codes(value, **options)[int(value["id"])]


def changed(**changes):
    from dataclasses import replace
    return replace(RULES, **changes)


def refusal(contact, reason, address=None, list_id=None, seen=NOW - timedelta(days=1), number=1):
    return Refusal(number, contact, prints(address)[0][1] if address else None, reason, list_id, seen)


# -- admission and classification ---------------------------------------------------------------------------------
@pytest.mark.parametrize("address, expected", [("a@gmail.com", "CANDIDATE_911"), ("a@ya.ru", "CANDIDATE_911"), ("a@mail.ru", "CANDIDATE_911"),
                                               ("a@factory.test", "CANDIDATE_912")])
def test_01_02_admitted_contact_goes_by_domain(address, expected):
    assert code(row(1, address)) == expected


def test_03_role_name_rule_on_and_off():
    assert code(row(1, "sales@gmail.com"), rules=changed(role_rule=True)) == "HOLD_ROLE_BASED"
    assert code(row(1, "sales@gmail.com")) == "CANDIDATE_911"


def test_04_exact_domain_and_no_joined_aliases():
    result = codes(row(1, "a@mail.ru.evil.example"), row(2, "  A.B@GMAIL.com "), row(3, "ab@gmail.com"), row(4, "ab+x@gmail.com"), row(5, "a@xmail.ru"))
    assert result == {1: "CANDIDATE_912", 2: "CANDIDATE_911", 3: "CANDIDATE_911", 4: "CANDIDATE_911", 5: "CANDIDATE_912"}
    assert codes(row(1, "Ab@Gmail.com"), row(2, "ab@gmail.com ")) == {1: "REVIEW_DUPLICATE", 2: "REVIEW_DUPLICATE"}


def test_05_consent_variants_without_confirmation_time():
    contact = row(1, "a@gmail.com", email_confirm_time="")
    begin = datetime(2026, 11, 30, tzinfo=UTC)
    assert code(contact, rules=changed(consent_rule="a")) == "CANDIDATE_911"
    assert code(contact, rules=changed(consent_rule="b")) == "HOLD_CONSENT"
    assert code(contact, rules=changed(consent_rule="c")) == "HOLD_CONSENT"
    assert code(contact, rules=changed(consent_rule="c", consent_periods=((begin, begin + timedelta(days=5)),))) == "CANDIDATE_911"
    assert run(contact).report["candidates_by_consent_rule"] == {"a": 1, "b": 0}


@pytest.mark.parametrize("status, expected", [("new", "HOLD_STATUS"), ("invited", "HOLD_STATUS"), ("inactive", "HOLD_STATUS"), ("surprise", "HOLD_UNKNOWN"), ("", "HOLD_UNKNOWN")])
@pytest.mark.parametrize("consent", ["a", "b"])
def test_06_status_is_not_consent(status, expected, consent):  # correction 4
    result = run(row(1, "a@gmail.com", email_status=status, email_confirm_time=""), row(2, "b@gmail.com", email_confirm_time=""), rules=changed(consent_rule=consent))
    assert [item.code for item in result.outcomes] == [expected, "CANDIDATE_911" if consent == "a" else "HOLD_CONSENT"]
    assert result.report["outcomes"][expected]["rows"] == 1


# -- refusals -----------------------------------------------------------------------------------------------------
def test_07_global_opt_out_is_registered():
    result = run(row(1, "a@gmail.com", email_status="unsubscribed"))
    assert result.outcomes[0].code == "SUPPRESSED_GLOBAL"
    assert [(c, r, l) for c, _, r, l in result.new_refusals] == [(1, "UNSUBSCRIBED_ALL", None)]


@pytest.mark.parametrize("list_id", [PERSONAL, BUSINESS, SOURCE, 77])
def test_08_opt_out_from_any_list(list_id):
    result = run(row(1, "a@gmail.com", email_unsubscribed_list_ids=str(list_id)))
    assert result.outcomes[0].code == "SUPPRESSED_LIST" and result.new_refusals[0][2:] == ("UNSUBSCRIBED_LIST", list_id)


@pytest.mark.parametrize("change, expected, reason", [
    ({"email_availability": "spam_folder"}, "SUPPRESSED_COMPLAINT", "SPAM_FOLDER"), ({"email_status": "blocked"}, "SUPPRESSED_BLOCK", "BLOCKED"),
    ({"email_availability": "banned"}, "SUPPRESSED_BLOCK", "BLOCKED"), ({"contact_status": "blacklisted"}, "SUPPRESSED_BLOCK", "BLOCKED")])
def test_09_complaint_and_block_stay_when_the_status_disappears(change, expected, reason):
    assert code(row(1, "a@gmail.com", **change)) == expected
    assert code(row(1, "a@gmail.com"), registry=[refusal(1, reason)]) == expected


@pytest.mark.parametrize("value", ["spam_rejected", "mailbox_full", "temp_unreachable", "unreachable"])
def test_10_delivery_problem_leaves_no_trace(value):
    result = run(row(1, "a@gmail.com", email_availability=value))
    assert result.outcomes[0].code == "HOLD_DELIVERY" and result.new_refusals == []
    assert code(row(1, "a@gmail.com")) == "CANDIDATE_911"


def test_14_refused_member_is_shown_with_membership():
    result = run(row(1, "a@gmail.com", (SOURCE, PERSONAL), email_status="unsubscribed"), row(2, "b@gmail.com", (SOURCE, PERSONAL)),
                 row(3, "old@gmail.com", (PERSONAL,), contact_status="disabled"))
    assert (result.outcomes[0].code, result.outcomes[0].membership) == ("SUPPRESSED_GLOBAL", (PERSONAL,))
    # Contact 3 is not a subscriber of the source list, but it is a member: another scope (correction 5).
    assert result.report["members"][str(PERSONAL)] == {"rows": 3, "refused": 2} and len(result.outcomes) == 2
    assert result.report["refused_members"] == [[1, [PERSONAL], ["UNSUBSCRIBED_ALL"]], [3, [PERSONAL], ["DISABLED"]]]


def test_15_member_of_the_right_list_with_status_new():
    result = run(row(1, "a@gmail.com", (SOURCE, PERSONAL), email_status="new"), row(2, "b@gmail.com", (SOURCE, PERSONAL)))
    assert [item.code for item in result.outcomes] == ["NOOP", "NOOP"]
    assert (result.report["members_in_window"], result.report["members_admitted"]) == (2, 1)


def test_16_wrong_list_and_both_lists():
    assert codes(row(1, "a@gmail.com", (SOURCE, BUSINESS)), row(2, "b@gmail.com", (SOURCE, PERSONAL, BUSINESS))) == {1: "NOOP_MISMATCH", 2: "REVIEW_CONFLICT"}


def test_18_source_list_on_the_phone_only():
    phone = {"phone_list_ids": str(SOURCE), "phone_subscribe_times": SUBSCRIBED}
    without = row(1, "", (), email_status="", email_availability="", email_confirm_time="", **phone)
    result = run(without, row(2, "b@gmail.com", (77,), **phone), row(3, "broken@", (SOURCE,)))
    assert {item.contact_id: item.code for item in result.outcomes} == dict.fromkeys((1, 2, 3), "HOLD_IDENTITY")
    assert result.report["scope"]["window_email"] == 1


def test_19_refusal_of_one_id_covers_every_id_of_the_address():
    assert codes(row(1, "a@gmail.com"), row(2, "A@gmail.com", email_status="unsubscribed")) == {1: "SUPPRESSED_GLOBAL", 2: "SUPPRESSED_GLOBAL"}
    assert codes(row(1, "a@gmail.com"), row(2, "a@gmail.com")) == {1: "REVIEW_DUPLICATE", 2: "REVIEW_DUPLICATE"}
    # The stored refusal of contact 2 has another address: it is found by the ID of the neighbour.
    assert codes(row(1, "a@gmail.com"), row(2, "a@gmail.com"), registry=[refusal(2, "DISABLED", "before@gmail.com")]) == dict.fromkeys((1, 2), "SUPPRESSED_MANUAL")


def test_20_address_of_a_member_under_another_id():  # correction 2
    journal = [Member(1, 5, PERSONAL, prints("a@gmail.com")[1][1], "present")]
    result = run(row(6, "a@gmail.com"), journal=journal)
    assert result.outcomes[0].code == "REVIEW_REAPPEARED" and result.new_refusals == [] and result.member_states == {1: "vanished"}
    assert code(row(6, "a@gmail.com"), journal=journal, registry=[refusal(5, "UNSUBSCRIBED_ALL", "a@gmail.com")]) == "SUPPRESSED_GLOBAL"


def test_21_new_consent_needs_a_newer_date():
    old, new = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 20, tzinfo=UTC)
    assert code(row(1, "a@gmail.com"), registry=[refusal(1, "UNSUBSCRIBED_ALL", seen=old)]) == "REVIEW_RECONSENT"
    assert code(row(1, "a@gmail.com"), registry=[refusal(1, "UNSUBSCRIBED_ALL", seen=new)]) == "SUPPRESSED_GLOBAL"
    # A complaint next to the opt-out, or an opt-out that is still visible, is never a new consent.
    assert code(row(1, "a@gmail.com"), registry=[refusal(1, "UNSUBSCRIBED_ALL", seen=old), refusal(1, "SPAM_FOLDER", seen=old, number=2)]) == "SUPPRESSED_GLOBAL"
    assert code(row(1, "a@gmail.com", email_unsubscribed_list_ids="77"), registry=[refusal(1, "UNSUBSCRIBED_ALL", seen=old)]) == "SUPPRESSED_GLOBAL"


# -- rule 7 -------------------------------------------------------------------------------------------------------
def members(numbers, state="present", list_id=PERSONAL):
    return [Member(n, n, list_id, prints(f"u{n}@gmail.com")[0][1], state) for n in numbers]


def test_rule_7_is_an_event_not_a_state():  # correction 1
    contact = row(1, "u1@gmail.com")
    first = run(contact, journal=members([1]))
    assert first.outcomes[0].code == "SUPPRESSED_MANUAL" and first.member_states == {1: "removed"} and first.new_refusals[0][2] == "REMOVED"
    for state in ("removed", "closed"):  # already handled, or cancelled by the administrator
        later = run(contact, journal=members([1], state))
        assert later.outcomes[0].code == "CANDIDATE_911" and later.new_refusals == []


def test_rule_7_move_and_own_opt_out_are_not_a_removal():
    moved = run(row(1, "u1@gmail.com", (SOURCE, BUSINESS)), journal=members([1]))
    assert moved.outcomes[0].code == "NOOP_MISMATCH" and moved.new_refusals == [] and moved.member_states == {1: "closed"}
    left = run(row(1, "u1@gmail.com", email_unsubscribed_list_ids=str(PERSONAL)), journal=members([1]))
    assert [item[2] for item in left.new_refusals] == ["UNSUBSCRIBED_LIST"] and left.member_states == {1: "closed"}
    disabled = run(row(1, "u1@gmail.com", contact_status="disabled"), journal=members([1]))
    assert {item[2] for item in disabled.new_refusals} == {"DISABLED", "REMOVED"}


@pytest.mark.parametrize("gone, size, expected", [(4, 10, False), (5, 10, True), (5, 99, True), (5, 100, False), (20, 400, False), (20, 399, True), (21, 100000, True)])
def test_mass_guard_limits(gone, size, expected):  # correction 7
    assert is_mass(gone, size) is expected


def test_mass_removal_creates_no_refusal_and_no_candidate():
    result = run(*(row(n, f"u{n}@gmail.com", (SOURCE,) if n <= 5 else (SOURCE, PERSONAL)) for n in range(1, 11)), journal=members(range(1, 11)))
    assert result.mass_removal == {str(PERSONAL): {"gone": 5, "size": 10}} and result.new_refusals == []
    assert [item.code for item in result.outcomes] == ["HOLD_DECISION"] * 5 + ["NOOP"] * 5
    # While the decision is open a single removal joins it.
    assert codes(row(1, "u1@gmail.com"), journal=members([1]), decision_open=True) == {1: "HOLD_DECISION"}


# -- opt-out numbers ----------------------------------------------------------------------------------------------
def test_opt_outs_are_split_and_scopes_are_not_mixed():  # corrections 5 and 6
    old = {"when": "2026-05-01 10:00:00"}
    report = run(row(1, "a@x.test", email_unsubscribed_list_ids="77"), row(2, "b@x.test", email_unsubscribed_list_ids=f"77,{PERSONAL}"),
                 row(3, "c@x.test", **old, email_unsubscribed_list_ids="77"), row(4, "d@x.test", (77,), email_status="unsubscribed"), row(5, "e@x.test", **old)).report
    assert report["optouts"] == {"base": {"own_or_all": 2, "other_lists_only": 2}, "window": {"own_or_all": 1, "other_lists_only": 1}}
    assert report["scope"] == {"source_email": 4, "before_start": 2, "window_email": 2, "next_pass": 0} and report["new_refusals"] == 5


# -- integrity ----------------------------------------------------------------------------------------------------
def test_22_broken_export_stops_and_a_broken_row_waits():
    good = [row(1, "a@gmail.com"), row(2, "b@gmail.com")]
    header = list(good[0])
    broken = [b"", b"\xff\xfe\x00", to_csv(good, [name for name in header if name != "email_confirm_time"]), to_csv(good) + b"3,short\r\n",
              to_csv([good[0], good[0]]), to_csv([row("x1", "a@gmail.com")]), to_csv(good).replace(b"email_status", b"email", 1), to_csv(good) + b'"unclosed']
    for body in broken:
        with pytest.raises(UnisenderError):
            load(body, NOW)
    for change in ({"email_subscribe_times": "yesterday"}, {"email_subscribe_times": ""}, {"email_confirm_time": "2026-13-01"}, {"contact_status": ""},
                   {"email_list_ids": f"{SOURCE},{SOURCE}", "email_subscribe_times": f"{SUBSCRIBED},{SUBSCRIBED}"}, {"email_list_ids": f"{SOURCE},x", "email_subscribe_times": f"{SUBSCRIBED},{SUBSCRIBED}"}):
        assert code(row(1, "a@gmail.com", **change)) == "HOLD_UNKNOWN", change


def test_excluded_column_is_never_replaced_by_an_empty_value():
    contact = {**row(1, "a@gmail.com"), "email_excluded_list_ids": "21"}
    assert code(contact) == "HOLD_UNKNOWN" and code({**contact, "email_excluded_list_ids": ""}) == "CANDIDATE_911"
    assert run(contact).report["excluded_column"] is True and run(row(1, "a@gmail.com")).report["excluded_column"] is False


def test_28_window_loses_nobody():
    start, edge = START.strftime("%Y-%m-%d %H:%M:%S"), UPPER.strftime("%Y-%m-%d %H:%M:%S")
    rows = [row(1, "a@x.test", when=start), row(2, "b@x.test", when="2026-10-21 08:39:59"), row(3, "c@x.test", when=edge), row(4, "d@x.test", when="2026-11-15 00:00:00")]
    assert set(codes(*rows)) == {1, 4}
    assert set(codes(*rows, upper=UPPER + timedelta(days=3))) == {1, 3, 4}  # two missed days and a late row


def test_29_repeated_evaluation_is_equal():
    rows = [row(1, "a@gmail.com", email_status="blocked", email_unsubscribed_list_ids="77"), row(2, "b@gmail.com", email_status="unsubscribed", contact_status="disabled"), row(3, "c@x.test")]
    first = run(*rows)
    registry = [Refusal(n, c, p[1], reason, list_id, NOW) for n, (c, p, reason, list_id) in enumerate(first.new_refusals)]
    second = run(*rows, registry=registry, previous={o.contact_id: o.code for o in first.outcomes})
    assert [(o.contact_id, o.code, o.reason) for o in first.outcomes] == [(o.contact_id, o.code, o.reason) for o in second.outcomes]
    assert second.new_refusals == [] and sorted(second.seen_refusals) == [r.id for r in registry] and second.report["new"] == 0


def test_17_new_review_is_counted_once():
    rows = (row(1, "a@gmail.com", (SOURCE, PERSONAL, BUSINESS)),)
    assert run(*rows).report["new_review"] == 1 and run(*rows, previous={1: "REVIEW_CONFLICT"}).report["new_review"] == 0


# -- client -------------------------------------------------------------------------------------------------------
def make(fake, key=API_KEY):
    return Client(key, opener=fake, wait=fake.waits.append, clock=lambda: NOW)


def test_client_reads_the_export():
    fake = FakeUnisender([row(1, "a@gmail.com")])
    fake.processing = 2
    client = make(fake)
    client.check_lists(LISTS)
    assert [c.id for c in client.snapshot().contacts] == [1]
    assert fake.methods == ["getLists", "async/exportContacts"] + ["async/getTaskResult"] * 3 + ["file"]


@pytest.mark.parametrize("http, attempts", [(401, 1), (403, 1), (429, 3), (500, 3), (503, 3)])
def test_23_http_errors(http, attempts):
    fake = FakeUnisender()
    fake.failures = [http] * 9
    with pytest.raises(UnisenderError) as error:
        make(fake).check_lists(LISTS)
    assert len(fake.methods) == attempts and fake.waits == [7] * (attempts - 1)
    assert "provider" not in str(error.value) and API_KEY not in str(error.value)


def test_23_recovers_after_a_limit_and_refuses_a_bad_key():
    fake = FakeUnisender()
    fake.failures = [429, {"error": "x", "code": "retry_later"}]
    make(fake).check_lists(LISTS)
    with pytest.raises(UnisenderError, match="отклонил ключ"):
        make(FakeUnisender(), "another-key").check_lists(LISTS)


@pytest.mark.parametrize("change", [lambda lists: lists.pop(1), lambda lists: lists[1].update(id=23), lambda lists: lists[2].update(title="Юрлица"), lambda lists: lists.clear()])
def test_24_other_account_number_or_title(change):
    fake = FakeUnisender()
    change(fake.lists)
    with pytest.raises(UnisenderError, match="не совпали с профилем"):
        make(fake).check_lists(LISTS)


def test_25_too_big_and_too_slow(monkeypatch):
    fake = FakeUnisender([row(1, "a@gmail.com")])
    fake.processing = 10_000
    with pytest.raises(UnisenderError, match="10 минут"):
        make(fake).snapshot()
    assert sum(fake.waits) == 600 and "file" not in fake.methods
    monkeypatch.setattr(client_module, "EXPORT_LIMIT", 100)
    with pytest.raises(UnisenderError, match="размер"):
        make(FakeUnisender([row(1, "a@gmail.com")])).snapshot()


def test_truncated_file_is_not_used():
    fake = FakeUnisender([row(1, "a@gmail.com")])
    fake.declared = 5000
    with pytest.raises(UnisenderError, match="не полностью") as error:
        make(fake).snapshot()
    assert fake.methods.count("file") == 3 and "signature" not in str(error.value)


@pytest.mark.parametrize("url", ["http://usdata.s3.unisender.ru/x", "https://usdata.s3.unisender.ru.evil.test/x", "https://usdata.s3.unisender.ru@evil.test/x",
                                 "https://usdata.s3.unisender.ru:81/x", "https://usdata.s3.unisender.ru/x#y", None])
def test_download_host(url):
    with pytest.raises(UnisenderError):
        storage_url(url)
    assert storage_url(FILE_URL) == FILE_URL


def test_redirect_is_refused():
    with pytest.raises(UnisenderError):
        NoRedirect().redirect_request(Request(FILE_URL), None, 302, "", {}, "https://evil.test/")


def test_35_this_build_cannot_write():
    assert client_module.METHODS == {"getLists", "async/exportContacts", "async/getTaskResult"}
    client = make(FakeUnisender())
    for method in ("importContacts", "subscribe", "exclude", "unsubscribe", "getContact"):
        with pytest.raises(ValueError):
            client._call(method)
    # No code of the package names a writing method; only documentation strings and comments may.
    for path in (ROOT / "unisender").rglob("*.py"):
        words = {node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        assert not {word for word in words if word.lower() in {"importcontacts", "subscribe", "exclude", "unsubscribe"}}, path


# -- small rules --------------------------------------------------------------------------------------------------
def test_alert_about_a_missing_pass_needs_the_schedule():  # correction 10
    account = {"enabled": True, "worker_seen_at": NOW, "schedule_enabled": False, "schedule_enabled_at": None}
    last = {"finished_at": NOW - timedelta(hours=27), "report": None}
    assert alerts({"account": account, "last": last}, NOW) == []
    account.update(schedule_enabled=True, schedule_enabled_at=NOW - timedelta(days=9))
    assert "26 часов" in alerts({"account": account, "last": last}, NOW)[0]
    account.update(schedule_enabled_at=NOW - timedelta(hours=1))
    assert alerts({"account": account, "last": last}, NOW) == []


def test_reason_has_no_personal_data():
    assert clean_reason("  контакт 1234567890123   включён снова 30.12.2026 ") == "контакт 1234567890123 включён снова 30.12.2026"
    for bad in ("", "ок", "просил ivan@x.test", "звонил +7 999 000-11-22", "89990001122 просил", "с адреса 192.0.2.5"):
        with pytest.raises(UnisenderError):
            clean_reason(bad)


def test_no_list_number_in_the_code():
    for path in (ROOT / "unisender").rglob("*.py"):
        numbers = {node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Constant)}
        assert not {911, 912, "911", "912"} & numbers, path


def test_worker_service_is_off_by_default():
    compose = (ROOT / "compose.release.yml").read_text(encoding="utf-8")
    block = compose[compose.index("  unisender-worker:"):compose.index("  supplier-worker:")]
    assert "profiles: [unisender]" in block and "restart: unless-stopped" in block and "WRITE" not in block
    for name in ("Dockerfile", "Dockerfile.server"):
        assert "COPY unisender ./unisender" in (ROOT / name).read_text(encoding="utf-8")
