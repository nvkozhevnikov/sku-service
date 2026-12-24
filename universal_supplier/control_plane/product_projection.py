"""What the panel and the exports say about a supplier card: one price, one availability, one confirmed site product.

The product list, the card page, the CSV/XLSX/XML exports, the data-quality counts and the filters all join these fragments,
so a number on the screen equals the same number in a file.  The commercial rule is the one the product list always used: the
latest observation wins, «по запросу» and «не указана» have no price, and the saved offer fills what no observation says.

The fragments expect ``source_products sp`` and ``suppliers s`` in FROM and contain repository-owned text only.
"""
from universal_supplier.effective_identity import accepted_current_mapping_sql, effective_manual_mapping_sql
from universal_supplier.link_checks import link_conflict_sql
from universal_supplier.postgres import PASSIVE_COMMERCIAL_SUPPLIERS

# These suppliers keep the current offer with active=false (they are collected passively), so it is still the card's offer.
_PASSIVE = ",".join(f"'{code}'" for code in sorted(PASSIVE_COMMERCIAL_SUPPLIERS))
_PRICE = "CASE WHEN co.price_state IN ('price_on_request','missing') THEN NULL ELSE coalesce(co.price,so.price) END"

# Alias ``o``.  ``price_note`` says why there is no price and is NULL when there is one.
COMMERCIAL = f"""LEFT JOIN LATERAL (SELECT cp.price,coalesce(co.currency,so.currency) AS currency,co.price_state,
                coalesce(co.old_price,CASE WHEN so.price=cp.price THEN so.old_price END) AS old_price,
                coalesce(nullif(co.price_type,'unknown'),so.price_type,co.price_type) AS price_type,
                CASE WHEN co.id IS NULL THEN so.price_raw ELSE co.price_raw END AS price_raw,
                CASE WHEN co.id IS NULL THEN so.price_source ELSE co.price_source END AS price_source,
                coalesce(co.availability_normalized,so.availability_normalized) AS availability_normalized,
                CASE WHEN co.id IS NULL THEN so.availability_raw ELSE co.availability_raw END AS availability_raw,
                so.quantity,co.observed_at,
                CASE WHEN cp.price IS NOT NULL THEN NULL WHEN co.price_state='price_on_request' THEN 'По запросу'
                     WHEN co.price_state='parse_error' THEN 'Цена не распознана' WHEN co.price_state='ambiguous' THEN 'Цена неоднозначна'
                     ELSE 'Цена не указана' END AS price_note
              FROM (SELECT 1) one
              LEFT JOIN LATERAL (SELECT availability_raw,availability_normalized,price,old_price,currency,price_type,price_raw,price_source,quantity
                FROM offers WHERE source_product_id=sp.id AND (active OR s.code IN ({_PASSIVE}))
                ORDER BY active DESC,id LIMIT 1) so ON true
              LEFT JOIN LATERAL (SELECT ob.id,ob.price_state,ob.price,ob.old_price,ob.currency,ob.price_type,ob.price_raw,ob.price_source,
                  ob.availability_raw,ob.availability_normalized,ob.observed_at
                FROM offer_commercial_observations ob WHERE ob.source_product_id=sp.id
                  AND COALESCE(ob.region_code,'')=COALESCE(sp.raw_data->>'_commercial_projection_region','')
                ORDER BY ob.observed_at DESC,ob.id DESC LIMIT 1) co ON true
              CROSS JOIN LATERAL (SELECT {_PRICE} AS price) cp) o ON true"""

# Aliases ``accepted``, ``manual`` and ``held``: the link the matching policy or an operator proves, and a fresh conflict of it.
CONFIRMED_LINK = f"""LEFT JOIN LATERAL(SELECT sb.sterbrust_product_id,pm.status AS match_status,pm.match_method,
                pm.conflicts,pm.rule_version,coalesce(pm.accepted_at,pm.created_at) AS accepted_at
                FROM product_matches pm JOIN sterbrust_products sb ON sb.catalog_product_id=pm.catalog_product_id AND sb.active
                WHERE {accepted_current_mapping_sql('sp.id','sp.catalog_product_id','pm')}
                ORDER BY coalesce(pm.accepted_at,pm.created_at) DESC,pm.id DESC LIMIT 1) accepted ON true
              LEFT JOIN LATERAL(SELECT sb.sterbrust_product_id
                FROM sterbrust_products sb WHERE sb.catalog_product_id=sp.catalog_product_id AND sb.active
                  AND {effective_manual_mapping_sql('sp.id','sp.catalog_product_id')}
                ORDER BY sb.sterbrust_product_id LIMIT 1) manual ON true
              LEFT JOIN LATERAL {link_conflict_sql('sp.id','sp.catalog_product_id')} held ON true"""

# ``best_sterbrust_id`` of the identity decision is only a candidate; it is never reported as the confirmed product.
CONFIRMED_ID = "coalesce(manual.sterbrust_product_id,accepted.sterbrust_product_id)"
LINK_COLUMNS = f"""{CONFIRMED_ID} AS confirmed_sterbrust_id,
              CASE WHEN manual.sterbrust_product_id IS NOT NULL THEN 'MANUAL_CONFIRMED'
                   WHEN accepted.sterbrust_product_id IS NOT NULL THEN 'AUTO_ACCEPTED' END AS confirmed_link_source,
              ({CONFIRMED_ID} IS NOT NULL AND held.id IS NOT NULL) AS link_conflict,
              CASE WHEN pid.best_sterbrust_id IS DISTINCT FROM {CONFIRMED_ID} THEN pid.best_sterbrust_id END AS candidate_sterbrust_id"""
LINK_NOTE = f"""CASE WHEN {CONFIRMED_ID} IS NULL THEN 'Не подтверждена' WHEN held.id IS NOT NULL THEN 'Противоречит свежим данным'
                   WHEN manual.sterbrust_product_id IS NOT NULL THEN 'Подтверждена вручную' ELSE 'Подтверждена автоматически' END"""
