"""Who else may set the price of a site card (ТЗ E2.1 §6).

The answer is asked twice: when the plan is built and again when a run starts.  Missing knowledge is not permission: a
source with no passport that is linked to the same card holds the price until the administrator orders the sources.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Mapping, Sequence

from ..domain import types as t
from ..domain.price_rule import Fx
from ..domain.rules import Lock, is_locked
from .model import RuleSettings, final_price
from .sources import source_for


@dataclass(frozen=True)
class Claim:
    scope: str
    owner: str                 # external | hold | sku_rest


def normalize_scope(text: str) -> str:
    return text if ":" in text else f"supplier:{text}"


def rank(scope: str, order: Sequence[str]) -> tuple[int, int]:
    """Lower wins.  Without an explicit order an approved price list goes before a crawled price (ТЗ E2.1 §5)."""
    if scope in order:
        return 0, list(order).index(scope)
    return 1, 0 if scope.startswith("prices:") else 1


def covers(scope: Mapping[str, object], facts: Mapping[str, str]) -> bool:
    """Does another writer's scope include this position?  A key SKU cannot check (or an unknown brand) counts as «yes»."""
    for key, wanted in scope.items():
        have = str(facts.get(key) or "").strip().casefold()
        values = wanted if isinstance(wanted, (list, tuple)) else [wanted]
        if have and have not in {str(v).strip().casefold() for v in values}:
            return False
    return True


class Claims:
    def __init__(self, q, rules: Mapping[str, RuleSettings], *, target_id: int, now: datetime, today: date, fx: Mapping[str, Fx]):
        self.q, self.rules, self.target_id, self.now, self.today, self.fx = q, rules, target_id, now, today, fx
        q.execute("SELECT supplier_order FROM publisher.source_priority WHERE target_id = %s AND field_kind = 'price' AND scope = 'all'", (target_id,))
        row = q.fetchone()
        self.order = [normalize_scope(s) for s in (row["supplier_order"] if row else [])]
        q.execute("SELECT writer, scope, fields FROM publisher.foreign_writers WHERE target_id = %s", (target_id,))
        self.writers = [t.ForeignWriter(r["writer"], r["scope"], frozenset(r["fields"])) for r in q.fetchall()]
        self.by_id: dict[str, set[Claim]] = defaultdict(set)
        self.locks: dict[t.TargetRef, Lock] = {}
        self._prices: dict[str, dict[t.TargetRef, set[Decimal]]] = {}
        self._no_rate: set[tuple[str, t.TargetRef]] = set()

    def load(self, refs: Iterable[t.TargetRef], parents: Mapping[t.TargetRef, str | None]) -> "Claims":
        refs = list(refs)
        ids = sorted({r.id for r in refs} | {p for p in parents.values() if p})
        if not ids:
            return self
        self.q.execute("""SELECT DISTINCT s.code, st.sterbrust_product_id AS id, ch.writer_mode FROM source_products sp
                          JOIN suppliers s ON s.id = sp.supplier_id JOIN sterbrust_products st ON st.catalog_product_id = sp.catalog_product_id
                          LEFT JOIN supply_channels.supplier_channels ch ON ch.supplier_id = s.id
                          WHERE sp.active AND st.sterbrust_product_id = ANY(%s)""", (ids,))
        for row in self.q.fetchall():
            scope = f"supplier:{row['code']}"
            rule = self.rules.get(scope)
            owner = rule.effective_owner if rule else ("hold" if row["writer_mode"] in (None, "publisher") else "external")
            self.by_id[row["id"]].add(Claim(scope, owner))
        self.q.execute("""
            WITH last AS (SELECT DISTINCT ON (r.profile_id) r.id, p.code FROM price_runs r JOIN price_profiles p ON p.id = r.profile_id
                          WHERE r.status = 'READY' AND r.trigger <> 'test' AND coalesce(r.summary->>'stage', 'full') = 'full'
                          ORDER BY r.profile_id, r.id DESC)
            SELECT DISTINCT last.code, x.target_id::text AS id FROM last JOIN (
                SELECT run_id, target_id FROM price_run_rows WHERE target_id = ANY(%(ids)s)
                UNION ALL SELECT run_id, target_id FROM price_run_generic_rows WHERE target_id = ANY(%(ids)s)) x ON x.run_id = last.id""",
                       {"ids": [int(i) for i in ids if i.isdigit()]})
        for row in self.q.fetchall():
            scope = f"prices:{row['code']}"
            rule = self.rules.get(scope)
            # KAMI, JET, Maihong and other price profiles are imported by KDA until the administrator hands them over.
            self.by_id[row["id"]].add(Claim(scope, rule.effective_owner if rule else "external"))
        self.q.execute("SELECT target_ref_kind, target_ref_id, fields FROM publisher.product_locks WHERE target_id = %s AND target_ref_id = ANY(%s)",
                       (self.target_id, ids))
        for row in self.q.fetchall():
            self.locks[t.TargetRef(row["target_ref_kind"], row["target_ref_id"])] = Lock(frozenset(row["fields"]))
        return self

    def verdict(self, rule: RuleSettings, ref: t.TargetRef, parent_id: str | None, price: Decimal, brand: str = "") -> tuple[str, str]:
        """``('', '')`` when this rule may set the price, otherwise ``(code, detail)``."""
        if is_locked(t.PRICE, self.locks.get(ref)) or (parent_id and is_locked(t.PRICE, self.locks.get(t.TargetRef(t.KIND_PRODUCT, parent_id)))):
            return "MANUAL_LOCK", ""
        facts = {"supplier": rule.code if rule.is_supplier else "", "brand": brand}
        for writer in self.writers:
            if t.PRICE in writer.fields and covers(writer.scope, facts):
                return "EXTERNAL_WRITER", writer.writer
        own = {c for c in self.by_id.get(ref.id, ()) if c.scope != rule.scope}
        above = {c for c in self.by_id.get(parent_id, ()) if c.scope != rule.scope} if parent_id else set()
        for claim in sorted(own | above, key=lambda c: c.scope):
            if claim.owner == "external":
                return "EXTERNAL_WRITER", claim.scope
        for claim in sorted(own, key=lambda c: c.scope):
            mine, other = rank(rule.scope, self.order), rank(claim.scope, self.order)
            if claim.owner == "hold":
                if not (mine[0] == 0 and other[0] == 0 and mine < other):
                    return "OWNER_HOLD", claim.scope
                continue
            if mine < other:
                continue
            values = self._final_prices(claim.scope, ref)
            if (claim.scope, ref) in self._no_rate:
                return "SOURCE_CONFLICT", f"{claim.scope}: цена в другой валюте, курс для сравнения не загружен"
            if other < mine:
                return ("LOWER_PRIORITY" if values else "PRIORITY_SOURCE_NO_PRICE"), claim.scope
            if values - {price}:
                return "SOURCE_CONFLICT", f"{claim.scope}: {', '.join(sorted(map(str, values)))}"
        return "", ""

    def _final_prices(self, scope: str, ref: t.TargetRef) -> set[Decimal]:
        if scope not in self._prices:
            rule, found = self.rules[scope], defaultdict(set)
            for candidate in source_for(self.q, scope).load_targets(self.by_id.keys()):
                if candidate.ref is None or candidate.match_code:
                    continue
                value, code, _ = final_price(candidate, rule, now=self.now, today=self.today, fx=self.fx)
                if not code and value is not None:
                    found[candidate.ref].add(value)
                elif code == "FX_STALE":
                    self._no_rate.add((scope, candidate.ref))
            self._prices[scope] = found
        return self._prices[scope].get(ref, set())
