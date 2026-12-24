-- Publisher stage E2.1: regional price types follow BASE (ADR-031).
-- Additive.  Every existing rule keeps an empty list, that is, it still changes BASE only.
BEGIN;

-- Price types of the site written together with BASE: 3 = MSK, 4 = SPB.  Only existing records are changed.
ALTER TABLE publisher.price_rules
    ADD COLUMN regional_groups integer[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT price_rules_regional_ck CHECK (regional_groups <@ ARRAY[3, 4] AND array_position(regional_groups, NULL) IS NULL);

-- The regional records of the card as the dry run saw them: [{"group": 3, "name": "MSK", "price": "1000.00"}].
ALTER TABLE publisher.price_plan_rows
    ADD COLUMN regional jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD CONSTRAINT price_plan_rows_regional_ck CHECK (jsonb_typeof(regional) = 'array');

COMMIT;
