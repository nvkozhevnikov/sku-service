"""Fresh validation of saved links, kept apart from the links themselves.

The matching pass re-checks every saved link but never rewrites it.  What it finds is appended to
``existing_link_checks``.  A CONFLICT holds the link: the review queue shows it and the price publisher does not use it.
The hold ends when a later check finds no contradiction (CONFIRMED) or when an operator confirms the same product after
the check.  A weaker result (REVIEW) is recorded but neither starts nor ends a hold.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, is_dataclass

CONFIRMED, REVIEW, CONFLICT = "CONFIRMED", "REVIEW", "CONFLICT"
TARGET_GONE = "EXISTING_TARGET_NOT_IN_ACTIVE_REGISTRY"      # the linked site card is switched off or deleted
OUTCOMES = {"AUTO": CONFIRMED, "REVIEW": REVIEW, "CONFLICT": CONFLICT}      # planner bucket -> stored outcome


def _canonical(value):
    return sorted(value, key=str) if isinstance(value, (set, frozenset)) else str(value)


def content_fingerprint(value) -> str:
    if is_dataclass(value):
        value = asdict(value)
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_canonical)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _object(value) -> dict:
    return json.loads(value or "{}") if isinstance(value, str) else dict(value or {})


def link_conflict_sql(source_id: str, catalog_id: str) -> str:
    """Lateral subquery: the conflict that holds this exact link now, or no row.

    ``answered`` is true when an operator took a final decision after the check: the case needs no second visit, though only
    MANUAL_CONFIRMED of the same product releases the link.  Arguments are repository-owned identifiers, never input.
    """
    return f"""(
      SELECT lc.id, lc.sterbrust_product_id, lc.reason, lc.conflicts, lc.evidence, lc.policy_version, lc.checked_at,
             coalesce(ld.created_at > lc.checked_at, false) AS answered
      FROM (SELECT * FROM existing_link_checks e
            WHERE e.source_product_id = {source_id} AND e.catalog_product_id = {catalog_id} AND e.outcome <> 'REVIEW'
            ORDER BY e.id DESC LIMIT 1) lc
      LEFT JOIN LATERAL (SELECT d.decision_class, d.created_at, st.catalog_product_id FROM review_decisions d
                         LEFT JOIN sterbrust_products st ON st.sterbrust_product_id = d.sterbrust_product_id
                         WHERE d.source_product_id = {source_id} AND d.decision_class <> 'POSTPONED'
                         ORDER BY d.created_at DESC, d.id DESC LIMIT 1) ld ON true
      WHERE lc.outcome = 'CONFLICT'
        AND NOT coalesce(ld.decision_class = 'MANUAL_CONFIRMED' AND ld.catalog_product_id = {catalog_id}
                         AND ld.created_at > lc.checked_at, false)
    )"""


def record_link_check(connection, source_id: int, plan: dict, *, source, target) -> str | None:
    """Append the planner's finding about a saved link.  Returns the outcome when a row was added, otherwise None.

    Locks the review case, then the source: the order of AdminStore.decide and persist_match.  A link that changed after
    planning is skipped; the next pass checks the new one.
    """
    outcome = OUTCOMES.get(plan["bucket"])
    target_id = plan["preserved_sterbrust_product_id"]
    if outcome is None or not target_id:
        return None
    decision = plan.get("decision") or {}
    conflicts = _object(decision.get("conflicts"))
    evidence = _object(decision.get("evidence"))
    finding = content_fingerprint([target_id, outcome, plan["reason"], conflicts])
    with connection.transaction(), connection.cursor() as q:
        q.execute("SELECT id FROM review_cases WHERE source_product_id=%s FOR UPDATE", (source_id,))
        q.fetchall()
        q.execute("SELECT catalog_product_id FROM source_products WHERE id=%s FOR UPDATE", (source_id,))
        row = q.fetchone()
        catalog_id = row[0] if row else None
        q.execute("SELECT 1 FROM sterbrust_products WHERE sterbrust_product_id=%s AND catalog_product_id=%s", (target_id, catalog_id))
        if catalog_id is None or q.fetchone() is None:
            return None
        # A REVIEW between two equal conflicts must not ask the operator the same question again.
        q.execute("""SELECT finding_fingerprint FROM existing_link_checks
                     WHERE source_product_id=%s AND catalog_product_id=%s AND (%s OR outcome<>'REVIEW')
                     ORDER BY id DESC LIMIT 1""", (source_id, catalog_id, outcome == REVIEW))
        last = q.fetchone()
        if last and last[0] == finding:
            return None
        q.execute("""INSERT INTO existing_link_checks
                     (source_product_id,catalog_product_id,sterbrust_product_id,outcome,reason,conflicts,evidence,
                      finding_fingerprint,source_fingerprint,target_fingerprint,policy_version)
                     VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s)""",
                  (source_id, catalog_id, target_id, outcome, plan["reason"], json.dumps(conflicts, ensure_ascii=False),
                   json.dumps(evidence, ensure_ascii=False), finding, content_fingerprint(source), content_fingerprint(target),
                   plan["policy_version"]))
    return outcome
