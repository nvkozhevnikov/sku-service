-- ТЗ v1.2 E1, owner decision 17.12.2026: the VAT rate is a setting of the price rule, and a supplier that gives only a
-- Dealer price gets the operator's own markup.  Additive; nothing is rewritten.  The new columns are covered by the
-- table-level GRANTs of migration 028 (INSERT, UPDATE on publisher.price_rules for publisher_app).  The same file
-- gives publisher_app read access to the SKU tables the MCP tools read.
BEGIN;

ALTER TABLE publisher.price_rules
    ADD COLUMN vat_rate      numeric(6,4) NOT NULL DEFAULT 0.2000,
    ADD COLUMN dealer_markup numeric(9,6),
    ADD CONSTRAINT price_rules_vat_rate_ck CHECK (vat_rate >= 0 AND vat_rate < 1),
    ADD CONSTRAINT price_rules_dealer_markup_ck CHECK (dealer_markup IS NULL OR dealer_markup > 0);

COMMENT ON COLUMN publisher.price_rules.vat_rate IS 'VAT share used by vat_mode add_vat / strip_vat; the owner changes it here, not in code';
COMMENT ON COLUMN publisher.price_rules.dealer_markup IS 'Own markup for a supplier that has only a dealer price when the rule wants another type';

-- E1: the MCP server runs as publisher_app and reads SKU.  Migration 028 gave that role only the publisher schema, the
-- supply_channels schema and public.suppliers.  Read access to the card, offer and match tables is added here, only when
-- the role exists (the database owner creates it, RUNBOOK §6.3a).  No write right on any of them.
DO $grants$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'publisher_app') THEN
        GRANT SELECT ON public.catalog_products, public.brands, public.catalog_product_identifiers, public.sterbrust_products,
            public.source_products, public.offers, public.product_media, public.product_properties, public.product_matches,
            public.review_cases TO publisher_app;
    END IF;
END
$grants$;

COMMIT;
