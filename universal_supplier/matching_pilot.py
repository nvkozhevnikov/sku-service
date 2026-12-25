"""Pilot of automatic matching: new links of a supplier only for the products a person listed (ADR-034).

The pilot limits the write, never the decision.  Every card is matched as usual; an exact match outside the list is kept
in ``matching_pilot_held`` for the page and changes neither the link nor the matching history.  Saved links, review
proposals and manual decisions work as before.
"""
from __future__ import annotations

HELD = "PILOT_HELD"          # write_action of a plan the pilot stopped
MAX_PRODUCTS = 50            # the same limit is a CHECK of migration 036


class PilotRefused(ValueError):
    pass


def load(connection, supplier_code: str) -> frozenset[str] | None:
    """The listed external IDs, or None when the supplier is not in pilot mode."""
    with connection.cursor() as q:
        q.execute("""SELECT p.active,p.external_ids FROM matching_pilots p JOIN suppliers s ON s.id=p.supplier_id
                     WHERE s.code=%s ORDER BY p.id DESC LIMIT 1""", (supplier_code,))
        rows = q.fetchall()
    return frozenset(map(str, rows[0][1])) if rows and rows[0][0] else None


def hold(plans: list[dict], listed: frozenset[str] | None) -> list[dict]:
    if listed is None:
        return plans
    return [{**plan, "write_action": HELD}
            if plan["write_action"] == "ACCEPT_EXACT" and str(plan["source_external_id"]) not in listed else plan
            for plan in plans]


def record(connection, rows: list[tuple[int, dict]]) -> None:
    """Replace the held matches of the processed products: ``rows`` are (source_product_id, plan)."""
    with connection.transaction(), connection.cursor() as q:
        q.execute("DELETE FROM matching_pilot_held WHERE source_product_id=ANY(%s)", ([source_id for source_id, _ in rows],))
        for source_id, plan in rows:
            if plan["write_action"] == HELD:
                q.execute("INSERT INTO matching_pilot_held(source_product_id,sterbrust_product_id,match_method) VALUES (%s,%s,%s)",
                          (source_id, str(plan["decision"]["sterbrust_product_id"]), plan["reason"]))


class PilotStore:
    """Panel side.  ``connect`` returns a connection with dict rows."""

    def __init__(self, connect):
        self._connect = connect

    def view(self, supplier_id: int) -> dict:
        with self._connect() as c, c.cursor() as q:
            q.execute("""SELECT p.id,p.active,p.external_ids,p.changed_at,u.display_name AS changed_by FROM matching_pilots p
                         LEFT JOIN app_users u ON u.id=p.changed_by WHERE p.supplier_id=%s ORDER BY p.id DESC LIMIT 1""", (supplier_id,))
            setting = q.fetchone() or {"id": 0, "active": False, "external_ids": [], "changed_at": None, "changed_by": None}
            q.execute("""SELECT sp.id,sp.external_id,sp.name,sp.source_url,sb.sterbrust_product_id AS linked_id,sb.name AS linked_name,
                                h.sterbrust_product_id AS found_id
                         FROM source_products sp LEFT JOIN sterbrust_products sb ON sb.catalog_product_id=sp.catalog_product_id
                         LEFT JOIN matching_pilot_held h ON h.source_product_id=sp.id
                         WHERE sp.supplier_id=%s AND sp.external_id=ANY(%s) ORDER BY sp.name,sp.id""",
                      (supplier_id, list(setting["external_ids"])))
            listed = q.fetchall()
            q.execute("""SELECT sp.id,sp.external_id,sp.name,sp.source_url,h.match_method,h.found_at,
                                h.sterbrust_product_id AS found_id,sb.name AS found_name
                         FROM matching_pilot_held h JOIN source_products sp ON sp.id=h.source_product_id
                         LEFT JOIN sterbrust_products sb ON sb.sterbrust_product_id=h.sterbrust_product_id
                         WHERE sp.supplier_id=%s AND sp.catalog_product_id IS NULL AND sp.active
                         ORDER BY sp.name,sp.id""", (supplier_id,))
            held = q.fetchall()
        return {**setting, "listed": listed, "held": held if setting["active"] else []}

    def save(self, supplier_id: int, *, active: bool, products: list[str], revision: int, user_id: int | None) -> None:
        """``products`` are supplier product codes or page addresses, one product each."""
        from .control_plane.admin_store import PostgresAdminStore
        wanted = list(dict.fromkeys(text.strip() for text in products if text.strip())) if active else []
        with self._connect() as c, c.transaction(), c.cursor() as q:
            q.execute("SELECT id FROM suppliers WHERE id=%s FOR UPDATE", (supplier_id,))
            if q.fetchone() is None:
                raise PilotRefused("Поставщик не найден.")
            q.execute("SELECT id,active,external_ids FROM matching_pilots WHERE supplier_id=%s ORDER BY id DESC LIMIT 1", (supplier_id,))
            current = q.fetchone() or {"id": 0, "active": False, "external_ids": []}
            if current["id"] != revision:
                raise PilotRefused("Настройку пробы уже изменили. Обновите страницу и повторите.")
            q.execute("""SELECT external_id,source_url,canonical_url FROM source_products
                         WHERE supplier_id=%s AND active AND (external_id=ANY(%s) OR source_url=ANY(%s) OR canonical_url=ANY(%s))""",
                      (supplier_id, wanted, wanted, wanted))
            found: dict[str, set[str]] = {}
            for row in q.fetchall():
                for key in {row["external_id"], row["source_url"], row["canonical_url"]}:
                    found.setdefault(key, set()).add(row["external_id"])
            unclear = [text for text in wanted if len(found.get(text, ())) != 1 or None in found[text]]
            if unclear:
                raise PilotRefused("Не нашёл у поставщика ровно один активный товар: " + ", ".join(unclear[:10]))
            chosen = sorted({next(iter(found[text])) for text in wanted})
            if len(chosen) > MAX_PRODUCTS:
                raise PilotRefused(f"В пробе может быть не больше {MAX_PRODUCTS} товаров.")
            q.execute("INSERT INTO matching_pilots(supplier_id,active,external_ids,changed_by) VALUES (%s,%s,%s,%s)",
                      (supplier_id, active, chosen, user_id))
            PostgresAdminStore._audit(q, user_id, "MATCHING_PILOT_CHANGED", "supplier", supplier_id,
                                      {"active": current["active"], "external_ids": list(current["external_ids"])},
                                      {"active": active, "external_ids": chosen}, None)
