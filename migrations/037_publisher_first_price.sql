-- Publisher stage E2.1: the first price of a card (ADR-037).
-- Additive.  Every existing rule keeps false, that is, it still changes existing price records only.
BEGIN;

-- true: a simple product without a single price record may get its first BASE.  Each one is approved by a person.
ALTER TABLE publisher.price_rules
    ADD COLUMN create_first_price boolean NOT NULL DEFAULT false;

COMMIT;
