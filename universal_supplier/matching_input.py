"""Read persisted source evidence for matching; never mutate ingestion state.

One conversion is shared by candidate matching and identity materialization.
Explicit stored values take precedence; absent values remain absent or use the
existing conservative title inference. No supplier IDs or model exceptions.
"""
from dataclasses import replace
from typing import Mapping
from urllib.parse import urlsplit

from sterbrust_matching.matching import Product
from sterbrust_matching.normalization import brand_evidenced_by_name
from sterbrust_matching.product_identity import OWN_MODEL, classify_model_role, identity_properties, own_model_for_identity, without_counted_parts
from .models import CategoryNode, ProductCard


def _evidence(card: Mapping):
    raw = card.get('raw_data') or {}
    return raw, raw.get('enrichment_evidence') or {}, raw.get('source_identity') or {}, raw.get('source_content') or {}


def matching_category(card: Mapping) -> str:
    _, enrichment, _, content = _evidence(card)
    return ' / '.join(str(n.get('name') or '') for n in card.get('categories', []) if n.get('name')) or str(
        enrichment.get('source_category') or content.get('source_category') or '')


def observed_series_parent(card: Mapping) -> bool:
    """A card whose every column is a separate product directly below its own URL.

    Such a card has no execution of its own. The proof is the stored variant
    URLs, never the ID prefix: many plain product cards have the same prefix.
    """
    raw = card.get('raw_data') or {}
    variants = raw.get('variant_evidence') or []
    if raw.get('card_kind') != 'MULTI_VARIANT_WITH_EXPLICIT_IDENTITIES' or len(variants) < 2:
        return False
    own = urlsplit(str(card.get('canonical_url') or ''))
    parent = own.path.rstrip('/')
    if not own.hostname or not parent:
        return False
    children = [urlsplit(str(v.get('url') or '')) for v in variants]
    return all(c.hostname == own.hostname and c.path.rstrip('/').rpartition('/')[0] == parent for c in children)


def matching_product(card: Mapping) -> Product:
    """The one source-side Product for candidate matching and identity materialization.

    Model: first the model that the source prints in the product's own column, when
    its parser marked it as observed. A title span alone often loses the execution
    ("FL-21" for "FL-21 Double"). Otherwise the exact own-model title span (keeps
    attached plus/decimal); only when the title has none, the stored raw model through the same role classifier.
    Brand, product kind and category fall back to persisted evidence; nothing is
    invented when evidence is absent.
    """
    _, enrichment, identity, _ = _evidence(card)
    name = str(card.get('name') or '')
    category = matching_category(card)
    stored_model = without_counted_parts(identity.get('raw_model') or enrichment.get('model_raw')).strip()
    series = observed_series_parent(card)
    model = ''
    if (stored_model and identity.get('model_status') == 'SOURCE_MODEL_OBSERVED'
            # An accessory's column may name the machine it fits: not its own model.
            and classify_model_role(name, category, stored_model).role == OWN_MODEL):
        model = stored_model
    if not model and not series:
        model = own_model_for_identity(without_counted_parts(name), category)
    if not model and not series:
        model = classify_model_role(name, category, stored_model).own_model if stored_model else ''
    kind = enrichment.get('product_kind') or {}
    kind = kind.get('product_kind', '') if isinstance(kind, dict) else kind
    properties = identity_properties((item.get('name'), item.get('value'), item.get('unit'))
                                     for item in card.get('properties', []))
    sku = str(card.get('sku') or '')
    return Product(key=str(card.get('external_id') or ''), name=name,
        supplier_code=str(card.get('supplier_code') or ''), supplier_article=sku,
        manufacturer_article=sku if identity.get('manufacturer_article_explicit') is True else '',
        manufacturer_execution=str(enrichment.get('manufacturer_execution_code') or '').strip(),
        brand=str(card.get('brand') or '').strip() or str(enrichment.get('source_brand') or '').strip() or brand_evidenced_by_name(name),
        model=model, product_kind=str(kind or ''), category=category, properties=properties)


def with_persisted_evidence(card: ProductCard) -> ProductCard:
    """Fill only matching-view fields missing from normalized relational details."""
    view = card.as_jsonable()
    product = matching_product(view)
    _, _, _, content = _evidence(view)
    categories = card.categories
    if not categories and product.category:
        categories = (CategoryNode(product.category, str(content.get('source_category_url') or ''), 0),)
    return replace(card, brand=product.brand, categories=categories)
