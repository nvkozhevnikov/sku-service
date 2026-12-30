"""The decision matrix (spec V5 §9 with its corrections) as a pure function.

``evaluate`` takes a snapshot, the registry of refusals and the membership journal.  It returns the outcomes and the
changes for both tables.  ``previous`` holds the outcome codes of the last complete pass.  It reads no clock, no database and no network, so a repeated call gives the same answer.

Three scopes, never mixed (correction 5):
  registry  - refusals of every contact of the account;
  journal   - every member of a target list, rule 7 and the summary «refused members»;
  outcomes  - email subscribers of the source list from START, plus contacts with the source list on the phone only.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType

from .snapshot import BadValue, Contact, Snapshot, address_key, list_ids, masked, moment, times_by_list, tokens

RULES_VERSION = "5.1"
START = datetime(2026, 10, 21, 8, 40, tzinfo=UTC)  # 21.10.2026 11:40 in Moscow, never moves

UNSUBSCRIBED_ALL, SPAM_FOLDER, BLOCKED, UNSUBSCRIBED_LIST, DISABLED, REMOVED = (
    "UNSUBSCRIBED_ALL", "SPAM_FOLDER", "BLOCKED", "UNSUBSCRIBED_LIST", "DISABLED", "REMOVED")
# In the order of the matrix: the first reason a contact has gives its outcome.
SUPPRESSED = {UNSUBSCRIBED_ALL: "SUPPRESSED_GLOBAL", SPAM_FOLDER: "SUPPRESSED_COMPLAINT", BLOCKED: "SUPPRESSED_BLOCK",
              UNSUBSCRIBED_LIST: "SUPPRESSED_LIST", DISABLED: "SUPPRESSED_MANUAL", REMOVED: "SUPPRESSED_MANUAL"}
OPT_OUTS = frozenset({UNSUBSCRIBED_ALL, UNSUBSCRIBED_LIST})
CANCELLABLE = frozenset({SPAM_FOLDER, DISABLED, REMOVED})

BLOCK_WORDS = frozenset({"blocked", "blacklisted", "banned"})
EMAIL_STATUSES = frozenset({"new", "invited", "active", "inactive", "unsubscribed", "blocked"})
DELIVERY_PROBLEMS = frozenset({"spam_rejected", "unreachable", "temp_unreachable", "mailbox_full"})
AVAILABILITY = DELIVERY_PROBLEMS | {"available", "spam_folder"}
CONTACT_STATUSES = frozenset({"active", "disabled"})
CODE = re.compile(r"[a-z_]{1,32}")

MASS_COUNT, MASS_SHARE_MINIMUM = 20, 5  # more than 20, or more than 5 % and at least 5 (correction 7)
SAMPLE = 100  # contact IDs of refused members kept in the report
OPEN_STATES = frozenset({"present", "vanished", "pending"})
Fingerprints = Callable[[str], tuple[tuple[str, str], ...]]  # (version, value), the current version first


@dataclass(frozen=True)
class Rules:
    source: int
    personal: int
    business: int
    public_domains: frozenset[str]
    role_names: frozenset[str] = frozenset()
    own_domains: frozenset[str] = frozenset()
    consent_rule: str = "b"
    consent_periods: tuple[tuple[datetime, datetime], ...] = ()
    role_rule: bool = False

    @property
    def targets(self) -> frozenset[int]:
        return frozenset({self.personal, self.business})


@dataclass(frozen=True, slots=True)
class Refusal:
    """One active row of the registry."""
    id: int
    contact_id: int
    fingerprint: str | None
    reason: str
    list_id: int | None
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class Member:
    """One row of the membership journal."""
    id: int
    contact_id: int
    list_id: int
    fingerprint: str | None
    state: str


@dataclass(frozen=True, slots=True)
class Outcome:
    contact_id: int
    code: str
    reason: str
    membership: tuple[int, ...]
    masked: str
    domain: str
    subscribed: datetime | None
    is_new: bool


@dataclass
class Result:
    outcomes: list[Outcome] = field(default_factory=list)
    seen_refusals: list[int] = field(default_factory=list)
    new_refusals: list[tuple[int, tuple[str, str] | None, str, int | None]] = field(default_factory=list)
    member_states: dict[int, str] = field(default_factory=dict)
    new_members: list[tuple[int, int, tuple[str, str] | None]] = field(default_factory=list)
    mass_removal: dict | None = None
    report: dict = field(default_factory=dict)


def refusal_facts(contact: Contact) -> set[tuple[str, int | None]]:
    """Rules 2-6: what the snapshot itself says about this contact."""
    facts: set[tuple[str, int | None]] = set()
    if contact.email_status == "unsubscribed":
        facts.add((UNSUBSCRIBED_ALL, None))
    if contact.availability == "spam_folder":
        facts.add((SPAM_FOLDER, None))
    if BLOCK_WORDS & {contact.email_status, contact.availability, contact.contact_status}:
        facts.add((BLOCKED, None))
    for token in tokens(contact.unsubscribed):
        # An unreadable list number is still a refusal.
        facts.add((UNSUBSCRIBED_LIST, int(token) if token.isascii() and token.isdigit() and len(token) <= 18 else None))
    if contact.contact_status == "disabled":
        facts.add((DISABLED, None))
    return facts


def loose_lists(raw: str) -> tuple[frozenset[int], bool]:
    """(readable list numbers, everything was readable)."""
    try:
        return frozenset(list_ids(raw)), True
    except BadValue:
        return frozenset(int(t) for t in tokens(raw) if t.isascii() and t.isdigit() and len(t) <= 18), False


def is_mass(gone: int, size: int) -> bool:
    return gone > MASS_COUNT or (gone >= MASS_SHARE_MINIMUM and gone * 20 > size)


class _Pass:
    def __init__(self, snapshot: Snapshot, rules: Rules, registry: Iterable[Refusal], journal: Iterable[Member],
                 fingerprints: Fingerprints, decision_open: bool):
        self.rules, self.contacts = rules, snapshot.contacts
        self.keys = {c.id: address_key(c.email) for c in self.contacts}
        self.prints = {key[0]: fingerprints(key[0]) for key in self.keys.values() if key}
        self.group: dict[str, list[int]] = defaultdict(list)
        for number, key in self.keys.items():
            if key:
                self.group[key[0]].append(number)
        self.lists = {c.id: loose_lists(c.lists) for c in self.contacts}
        self.facts = {c.id: refusal_facts(c) for c in self.contacts}
        self.records_by_id: dict[int, list[Refusal]] = defaultdict(list)
        self.records_by_print: dict[str, list[Refusal]] = defaultdict(list)
        for record in registry:
            self.records_by_id[record.contact_id].append(record)
            if record.fingerprint:
                self.records_by_print[record.fingerprint].append(record)
        self.members_by_id: dict[int, list[Member]] = defaultdict(list)
        self.members_by_print: dict[str, set[int]] = defaultdict(set)
        for member in journal:
            self.members_by_id[member.contact_id].append(member)
            if member.fingerprint:
                self.members_by_print[member.fingerprint].add(member.contact_id)
        self.pending: set[int] = set()
        self.removed: set[int] = set()
        self.result = Result()
        self._track(decision_open)
        self._collect_refusals()

    def _prints(self, number: int) -> tuple[tuple[str, str], ...]:
        key = self.keys.get(number)
        return self.prints[key[0]] if key else ()

    def _current_print(self, number: int) -> tuple[str, str] | None:
        return next(iter(self._prints(number)), None)

    def _same_address(self, number: int, fingerprint: str | None) -> bool:
        prints = self._prints(number)
        return any(value == fingerprint for _, value in prints) if prints else fingerprint is None

    def targets_of(self, number: int) -> frozenset[int]:
        return self.lists[number][0] & self.rules.targets

    # -- journal and rule 7 ------------------------------------------------------------------------------------
    def _track(self, decision_open: bool) -> None:
        states, size, gone, events = self.result.member_states, Counter(), Counter(), {}
        self.fresh_members, self.vanished = 0, 0
        for number, rows in self.members_by_id.items():
            present = [row for row in rows if row.state == "present"]
            size.update({row.list_id for row in present})
            if number not in self.lists:
                # The contact is not in the account any more.  Its address under another ID is rule 11, not rule 7.
                gone.update({row.list_id for row in present})
                states.update({row.id: "vanished" for row in present})
                self.vanished += bool(present)
                continue
            held = [row for row in rows if row.state in OPEN_STATES]
            if not held or self.targets_of(number) or not self.lists[number][1]:
                continue
            if any(reason == UNSUBSCRIBED_ALL or reason == UNSUBSCRIBED_LIST and list_id in self.rules.targets
                   for reason, list_id in self.facts[number]):
                states.update({row.id: "closed" for row in held})  # the opt-out itself explains the absence
                continue
            events[number] = held
            if any(row.state != "pending" for row in held):
                gone.update({row.list_id for row in held})
        mass = {str(list_id): {"gone": gone[list_id], "size": size[list_id]}
                for list_id in sorted(gone) if is_mass(gone[list_id], size[list_id])}
        if mass:
            self.result.mass_removal = mass
        wait = bool(mass) or decision_open
        (self.pending if wait else self.removed).update(events)
        for held in events.values():
            states.update({row.id: "pending" if wait else "removed" for row in held})
        for contact in self.contacts:
            self._seen(contact.id)

    def _seen(self, number: int) -> None:
        now, rows = self.targets_of(number), self.members_by_id.get(number, ())
        if not now:
            return
        states, matched = self.result.member_states, set()
        for row in rows:
            if row.list_id in now and self._same_address(number, row.fingerprint) and row.list_id not in matched:
                matched.add(row.list_id)
                states[row.id] = "present"
            elif row.state in OPEN_STATES and self.lists[number][1]:
                states[row.id] = "closed"  # moved to the other target list, or the address of the contact changed
        self.fresh_members += not rows
        self.result.new_members += [(number, list_id, self._current_print(number)) for list_id in sorted(now - matched)]

    # -- registry ----------------------------------------------------------------------------------------------
    def _collect_refusals(self) -> None:
        for contact in self.contacts:
            facts = self.facts[contact.id] | ({(REMOVED, None)} if contact.id in self.removed else set())
            for reason, list_id in sorted(facts, key=str):
                known = [r.id for r in self.records_by_id.get(contact.id, ()) if (r.reason, r.list_id) == (reason, list_id)
                         and self._same_address(contact.id, r.fingerprint)]
                if known:
                    self.result.seen_refusals += known
                else:
                    self.result.new_refusals.append((contact.id, self._current_print(contact.id), reason, list_id))

    def neighbours(self, number: int) -> list[int]:
        key = self.keys[number]
        return self.group[key[0]] if key else [number]

    def records(self, number: int) -> list[Refusal]:
        """Rule 1: by the ID of any contact with this address and by the address itself."""
        found = {r.id: r for other in self.neighbours(number) for r in self.records_by_id.get(other, ())}
        found.update({r.id: r for _, value in self._prints(number) for r in self.records_by_print.get(value, ())})
        return list(found.values())

    def current(self, number: int) -> set[tuple[str, int | None]]:
        neighbours = self.neighbours(number)
        facts = set().union(*(self.facts[other] for other in neighbours))
        return facts | ({(REMOVED, None)} if any(other in self.removed for other in neighbours) else set())

    def hits(self, number: int) -> set[tuple[str, int | None]]:
        return self.current(number) | {(r.reason, r.list_id) for r in self.records(number)}

    def foreign_only(self, hits: set[tuple[str, int | None]]) -> bool:
        """Correction 6: the only refusal is an opt-out from lists this section does not use."""
        own = self.rules.targets | {self.rules.source, None}
        return bool(hits) and all(reason == UNSUBSCRIBED_LIST and list_id not in own for reason, list_id in hits)

    # -- the matrix --------------------------------------------------------------------------------------------
    def decide(self, contact: Contact, subscribed: datetime | None) -> tuple[str, str]:
        number, key, records = contact.id, self.keys[contact.id], self.records(contact.id)
        current = self.current(number)
        hits = current | {(r.reason, r.list_id) for r in records}
        if hits:
            if not current and all(r.reason in OPT_OUTS for r in records):
                newest = max(r.last_seen for r in records)
                try:
                    confirmed = moment(contact.confirmed) if contact.confirmed else None
                except BadValue:
                    confirmed = None
                if any(value and value > newest for value in (confirmed, subscribed)):
                    return "REVIEW_RECONSENT", "NEW_CONSENT_AFTER_REFUSAL"          # 1а
            reasons = {reason for reason, _ in hits}
            reason = next(name for name in SUPPRESSED if name in reasons)           # 1-7
            return SUPPRESSED[reason], "UNSUBSCRIBED_OTHER_LIST" if self.foreign_only(hits) else reason
        if any(other in self.pending for other in self.neighbours(number)):
            return "HOLD_DECISION", "REMOVAL_WAITS_FOR_ADMIN"                       # 7 under the mass guard
        if problem := self._unknown(contact, subscribed):
            return "HOLD_UNKNOWN", problem                                          # 8
        if key is None:
            return "HOLD_IDENTITY", "NO_VALID_ADDRESS"                              # 9
        if self.rules.source not in self.lists[number][0]:
            return "HOLD_IDENTITY", "SOURCE_LIST_ON_PHONE_ONLY"                     # 9
        if len(self.neighbours(number)) > 1:
            return "REVIEW_DUPLICATE", "SAME_ADDRESS_TWO_CONTACTS"                  # 10
        if any(self.members_by_print.get(value, set()) - {number} for _, value in self._prints(number)):
            return "REVIEW_REAPPEARED", "ADDRESS_WAS_MEMBER_UNDER_OTHER_ID"         # 11
        wanted, members = self.target_for(key[1]), self.targets_of(number)
        if len(members) > 1:
            return "REVIEW_CONFLICT", "IN_BOTH_TARGETS"                             # 12
        if members:
            return ("NOOP", "IN_RIGHT_TARGET") if wanted in members else ("NOOP_MISMATCH", "IN_OTHER_TARGET")  # 13, 14
        return self.admission(contact, key, subscribed, self.rules.consent_rule)

    def _unknown(self, contact: Contact, subscribed: datetime | None) -> str:
        statuses = ((contact.email_status, EMAIL_STATUSES), (contact.availability, AVAILABILITY),
                    (contact.contact_status, CONTACT_STATUSES))
        if any(value not in known and (value or contact.email) for value, known in statuses):
            return "UNKNOWN_STATUS"
        if contact.excluded and contact.excluded.strip():
            return "EXCLUDED_FROM_LIST"
        if not self.lists[contact.id][1]:
            return "UNREADABLE_LISTS"
        if self.rules.source in self.lists[contact.id][0] and subscribed is None:
            return "UNREADABLE_DATE"
        try:
            if contact.confirmed:
                moment(contact.confirmed)
        except BadValue:
            return "UNREADABLE_DATE"
        return ""

    def target_for(self, domain: str) -> int:
        return self.rules.personal if domain in self.rules.public_domains else self.rules.business

    def admission(self, contact: Contact, key: tuple[str, str], subscribed: datetime | None, consent: str) -> tuple[str, str]:
        if contact.availability in DELIVERY_PROBLEMS:
            return "HOLD_DELIVERY", contact.availability.upper()                    # 15
        if contact.email_status != "active":
            return "HOLD_STATUS", "STATUS_" + contact.email_status.upper()          # 16, correction 4
        if consent == "b" and not contact.confirmed:
            return "HOLD_CONSENT", "NO_CONFIRM_TIME"                                # 16
        if consent == "c" and not any(begin <= subscribed < end for begin, end in self.rules.consent_periods):
            return "HOLD_CONSENT", "NO_CONSENT_BASIS"                               # 16
        if key[1] in self.rules.own_domains:
            return "HOLD_INTERNAL", "OWN_DOMAIN"
        if self.rules.role_rule and key[0].rpartition("@")[0] in self.rules.role_names:
            return "HOLD_ROLE_BASED", "ROLE_NAME"                                   # 17
        personal = self.target_for(key[1]) == self.rules.personal
        return ("CANDIDATE_911", "PUBLIC_DOMAIN") if personal else ("CANDIDATE_912", "OTHER_DOMAIN")  # 18, 19


def _subscription(contact: Contact, source: int, lists: frozenset[int]) -> tuple[bool, datetime | None]:
    """(in the source list by email or phone, time when it is certain)."""
    for raw, times, known in ((contact.lists, contact.times, lists),
                              (contact.phone_lists, contact.phone_times, loose_lists(contact.phone_lists)[0])):
        if source in known:
            try:
                return True, times_by_list(raw, times)[source]
            except BadValue:
                return True, None
    return False, None


def evaluate(snapshot: Snapshot, rules: Rules, registry: Iterable[Refusal], journal: Iterable[Member], *, upper: datetime,
             fingerprints: Fingerprints, previous: Mapping[int, str] = MappingProxyType({}), decision_open: bool = False) -> Result:
    work = _Pass(snapshot, rules, registry, journal, fingerprints, decision_open)
    result, scope = work.result, Counter()
    codes, addresses, reasons = Counter(), defaultdict(set), Counter()
    status_confirm, domains, by_rule = Counter(), Counter(), Counter()
    window_optouts, admitted = Counter(), 0
    for contact in snapshot.contacts:
        inside, subscribed = _subscription(contact, rules.source, work.lists[contact.id][0])
        if not inside:
            continue
        by_email = rules.source in work.lists[contact.id][0]
        scope["source_email"] += by_email
        if subscribed and subscribed < START:
            scope["before_start"] += by_email
            continue
        if subscribed and subscribed >= upper:
            scope["next_pass"] += by_email
            continue
        key = work.keys[contact.id]
        code, reason = work.decide(contact, subscribed)
        outcome = Outcome(contact.id, code, reason, tuple(sorted(work.targets_of(contact.id))), masked(key),
                          key[1] if key else "—", subscribed, contact.id not in previous)
        result.outcomes.append(outcome)
        codes[code] += 1
        reasons[f"{code}:{reason}"] += 1
        addresses[code].add(key[0] if key else contact.id)
        if by_email:
            scope["window_email"] += 1
            # An unknown code is shown only when it looks like a code: a shifted column may hold a phone.
            status = contact.email_status if CODE.fullmatch(contact.email_status) else "нечитаемый" if contact.email_status else "—"
            status_confirm[(status, bool(contact.confirmed))] += 1
        hits = work.hits(contact.id)
        if any(name in OPT_OUTS for name, _ in hits):
            window_optouts["other_lists_only" if work.foreign_only(hits) else "own_or_all"] += 1
        if code == "CANDIDATE_912":
            domains[key[1]] += 1
        if code.startswith(("CANDIDATE_", "HOLD_CONSENT", "HOLD_ROLE_BASED", "HOLD_INTERNAL")):
            by_rule.update(rule for rule in "ab"
                           if work.admission(contact, key, subscribed, rule)[0].startswith("CANDIDATE_"))
        if code.startswith("NOOP"):
            admitted += work.admission(contact, key, subscribed, rules.consent_rule)[0].startswith("CANDIDATE_")

    base_optouts, members, refused = Counter(), Counter(), Counter()
    refused_addresses, refused_sample = set(), []
    for contact in snapshot.contacts:
        hits = work.hits(contact.id)
        if any(name in OPT_OUTS for name, _ in hits):
            base_optouts["other_lists_only" if work.foreign_only(hits) else "own_or_all"] += 1
        for list_id in work.targets_of(contact.id):
            members[list_id] += 1
            refused[list_id] += bool(hits)
        if hits and work.targets_of(contact.id):
            key = work.keys[contact.id]
            refused_addresses.add(key[0] if key else contact.id)
            if len(refused_sample) < SAMPLE:
                refused_sample.append([contact.id, sorted(work.targets_of(contact.id)), sorted({name for name, _ in hits})])
    result.report = {
        "rows": len(snapshot.contacts), "addresses": len(work.group), "excluded_column": snapshot.has_excluded,
        "scope": {name: scope[name] for name in ("source_email", "before_start", "window_email", "next_pass")},
        "outcomes": {code: {"rows": codes[code], "addresses": len(addresses[code])} for code in sorted(codes)},
        "reasons": dict(sorted(reasons.items())),
        "new": sum(item.is_new for item in result.outcomes),
        "new_review": sum(item.code.startswith("REVIEW_") and not previous.get(item.contact_id, "").startswith("REVIEW_")
                          for item in result.outcomes),
        "optouts": {"base": _both(base_optouts), "window": _both(window_optouts)},
        "members": {str(number): {"rows": members[number], "refused": refused[number]} for number in sorted(rules.targets)},
        "refused_member_addresses": len(refused_addresses), "refused_members": refused_sample,
        "members_in_window": codes["NOOP"] + codes["NOOP_MISMATCH"], "members_admitted": admitted,
        "new_members": work.fresh_members, "vanished_members": work.vanished,
        "removed": len(work.removed), "removal_waits": len(work.pending),
        "new_refusals": len(result.new_refusals),
        "candidates_by_consent_rule": {rule: by_rule[rule] for rule in "ab"},
        "status_confirm": [[status, has, count] for (status, has), count in sorted(status_confirm.items())],
        "domains_912": domains.most_common(50),
    }
    return result


def _both(counter: Counter) -> dict[str, int]:
    return {name: counter[name] for name in ("own_or_all", "other_lists_only")}
