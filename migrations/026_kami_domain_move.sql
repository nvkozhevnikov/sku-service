-- KAMI moved www.stanki.ru -> kami-stanki.ru on 2026-12-02 (HTTP 301, same paths).
-- Only the fields the collector reads to build its queue change here. HTTP
-- captures keep the host that was really fetched. Media and category URLs are
-- rewritten by the next refresh, which also records the move as a change.
UPDATE suppliers
   SET base_url = 'https://kami-stanki.ru/'
 WHERE code = 'kami' AND base_url = 'https://www.stanki.ru/';

UPDATE source_products sp
   SET source_url = 'https://kami-stanki.ru/' || substr(sp.source_url, length('https://www.stanki.ru/') + 1)
  FROM suppliers s
 WHERE s.id = sp.supplier_id AND s.code = 'kami'
   AND sp.source_url LIKE 'https://www.stanki.ru/%';

UPDATE source_products sp
   SET canonical_url = 'https://kami-stanki.ru/' || substr(sp.canonical_url, length('https://www.stanki.ru/') + 1)
  FROM suppliers s
 WHERE s.id = sp.supplier_id AND s.code = 'kami'
   AND sp.canonical_url LIKE 'https://www.stanki.ru/%';
