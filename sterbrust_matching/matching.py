from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import combinations, product
import re
from typing import Any, Iterable

from .normalization import (
    articles_compatible, model_identity_evidence, model_tokens, normalize_article, normalize_brand,
    normalize_model_strict, normalize_model_with_flags, normalize_text, normalized_name,
)
from .property_normalization import (
    PROPERTY_DATA_QUALITY_WARNING,
    PROPERTY_IDENTITY_CONFLICT,
    compare_property,
    resolve_policy,
    IDENTITY_CRITICAL,
)
from .product_identity import (
    OWN_MODEL,
    REFERENCE_MODEL,
    SIZE_CRITICAL_KINDS,
    TAXON_BY_KIND,
    Taxon,
    classify_model_role,
    classify_product_kind,
    axis_counts,
    compare_category_identity,
    controller_families,
    execution_class_marks,
    execution_words,
    kinds_equivalent,
    mains_voltage_band,
    optimum_title_articles,
    primary_millimeters,
    property_values,
    title_power_watts,
)


STATUSES = {"EXACT_MATCH", "HIGH_CONFIDENCE_MATCH", "REVIEW", "NEW_CANDIDATE", "CONFLICT"}


@dataclass(frozen=True)
class Product:
    key: str
    name: str
    brand: str = ""
    model: str = ""
    supplier_article: str = ""
    manufacturer_article: str = ""
    category: str = ""
    properties: dict[str, Any] = field(default_factory=dict)
    catalog_product_id: str | None = None
    supplier_code: str = ""
    supplier_identifiers: dict[str, tuple[str, ...]] = field(default_factory=dict)
    product_kind: str = ""
    # Full execution code of the maker, exactly as printed ("VMC1160.F.11/15.10.20.P").  Never normalized: every dot,
    # slash and comma tells executions apart.
    manufacturer_execution: str = ""


@dataclass(frozen=True)
class MatchResult:
    status: str
    method: str
    confidence: float
    candidate_key: str | None
    evidence: dict[str, Any]
    conflicts: dict[str, Any]
    auto_accepted: bool
    warnings: dict[str, Any] = field(default_factory=dict)


def _property_identity_quality(source: Product, candidate: Product) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Compare shared properties once, preserving raw and normalized evidence."""
    conflicts: dict[str, Any] = {}
    warnings: dict[str, Any] = {}
    evidence: dict[str, Any] = {}
    for key in sorted(set(source.properties) | set(candidate.properties)):
        left = property_values(source.properties.get(key))
        right = property_values(candidate.properties.get(key))
        if resolve_policy(key).importance == IDENTITY_CRITICAL and any(
            not comparison.compatible or comparison.classification == PROPERTY_DATA_QUALITY_WARNING
            for values in (left, right) for a, b in combinations(values, 2)
            for comparison in (compare_property(a, b, key),)
        ):
            conflicts[f"property:{key}"] = {
                "result": "PROPERTY_AMBIGUOUS_DUPLICATE_VALUES",
                "source_values": left, "candidate_values": right, "compatible": False,
            }
        if not left or not right:
            continue
        comparisons = [compare_property(a, b, key) for a, b in product(left, right)]
        details = [comparison.evidence() for comparison in comparisons]
        evidence[key] = details[0] if len(details) == 1 else {"values": details}
        for comparison in comparisons:
            if comparison.classification == PROPERTY_IDENTITY_CONFLICT:
                conflicts.setdefault(f"property:{key}", comparison.evidence())
            elif comparison.classification == PROPERTY_DATA_QUALITY_WARNING:
                warnings[f"PROPERTY_{key.upper()}_DATA_QUALITY_WARNING"] = comparison.evidence()
    return conflicts, warnings, evidence


def _candidate_id_order(key: object) -> tuple[int, int, str]:
    """Deterministic ID order: numeric IDs by value, then other IDs as text."""
    text = str(key or "")
    return (0, int(text), text) if text.isdigit() else (1, 0, text)


def _evidence_id_order(key: object) -> tuple[int, int, str]:
    """Order emitted IDs only; never alter candidate ranking or raw ID values."""
    text = str(key) if key is not None else ""
    if re.fullmatch(r"[0-9]+", text) and int(text) > 0:
        return (0, int(text), text)
    return (1, 0, text)


def _best_similarity_key(row: tuple) -> tuple:
    """Highest similarity first; equal similarity resolves to the smallest ID."""
    return (-row[5], _candidate_id_order(row[0].key))


_EXECUTION_SHAPE = re.compile(r"[A-Z][A-Z0-9_-]{2,}\.[A-Z0-9.,/_+*-]+")


def _same_known_brand(source: Product, candidate: Product) -> bool:
    brand = normalize_brand(source.brand)
    return bool(brand) and brand == normalize_brand(candidate.brand)


def _execution_code_confirmed(source: Product, candidate: Product) -> bool:
    """The maker's full execution code is literally the article of a card of the same brand."""
    return bool(source.manufacturer_execution and _same_known_brand(source, candidate)
                and source.manufacturer_execution.strip() == str(candidate.manufacturer_article or "").strip())


def _without_ambiguities(conflicts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split real contradictions from a property one card states twice with different values."""
    ambiguous = {key: value for key, value in conflicts.items()
                 if isinstance(value, dict) and value.get("result") == "PROPERTY_AMBIGUOUS_DUPLICATE_VALUES"}
    return {key: value for key, value in conflicts.items() if key not in ambiguous}, ambiguous


def _property_text(product: Product) -> str:
    return " ; ".join(" ".join((str(key), *property_values(value))) for key, value in sorted(product.properties.items()))


def _unconfirmed_execution(source: Product, candidate: Product, *, title_model: bool) -> list[str]:
    """Execution facts one card prints and the other card does not confirm.

    No contradiction, but no proof either: "3015MK2" may or may not be "3015MK2 6000 Вт".  A person decides.
    """
    reasons = []
    marks = [controller_families(item.name) for item in (source, candidate)]
    if any(marks):
        known = [title or controller_families(_property_text(item)) for title, item in zip(marks, (source, candidate))]
        if known[0].isdisjoint(known[1]):
            reasons.append("cnc_controller")
    axes = [axis_counts(item.name) for item in (source, candidate)]
    # "Трехосевые тиски" turn in three axes; that is no execution of a machine.
    if any(axes) and re.search(r"\b(?:станок|станк|центр)", normalize_text(f"{source.name} ; {candidate.name}")):
        known = [title or axis_counts(_property_text(item)) for title, item in zip(axes, (source, candidate))]
        if known[0].isdisjoint(known[1]):
            reasons.append("axis_count")
    power = [title_power_watts(item.name) for item in (source, candidate)]
    for stated, other_title, other in ((power[0], power[1], candidate), (power[1], power[0], source)):
        if stated and stated.isdisjoint(other_title | title_power_watts(_property_text(other))):
            reasons.append("power")
            break
    if title_model:
        model = normalize_model_strict(source.model, source.brand).replace(".", "")
        title = normalize_model_strict(candidate.name).replace(".", "")
        if model and model not in title:
            reasons.append("model_not_in_target_title")
    return reasons


def _identity_conflicts(source: Product, candidate: Product) -> dict[str, Any]:
    conflicts: dict[str, Any] = {}
    sb, cb = normalize_brand(source.brand), normalize_brand(candidate.brand)
    sm, cm = normalize_model_strict(source.model, source.brand), normalize_model_strict(candidate.model, candidate.brand)
    if sb and cb and sb != cb:
        conflicts["brand"] = {"source": sb, "candidate": cb}
    if sm and cm and sm != cm:
        conflicts["model"] = {"source": sm, "candidate": cm}
        if sm.count("+") != cm.count("+"):
            conflicts["model_execution"] = {
                "source": sm, "candidate": cm, "rule": "LITERAL_PLUS_EXECUTION_MISMATCH",
            }
    sa, ca = normalize_article(source.manufacturer_article), normalize_article(candidate.manufacturer_article)
    if sa and ca and not articles_compatible(sa, ca):
        conflicts["manufacturer_article"] = {"source": sa, "candidate": ca}
    source_kind = classify_product_kind(source.name, source.category)
    candidate_kind = classify_product_kind(candidate.name, candidate.category)
    effective_source_kind = source.product_kind or source_kind.product_kind
    effective_candidate_kind = candidate.product_kind or candidate_kind.product_kind
    if (effective_source_kind != "unknown" and effective_candidate_kind != "unknown"
            and not kinds_equivalent(effective_source_kind, effective_candidate_kind)):
        conflicts["product_kind"] = {
            "source": effective_source_kind, "candidate": effective_candidate_kind,
            "rule": "PRODUCT_KIND_MISMATCH",
        }
    source_role = classify_model_role(source.name, source.category, source.model)
    candidate_role = classify_model_role(candidate.name, candidate.category, candidate.model)
    candidate_family = TAXON_BY_KIND.get(
        effective_candidate_kind, Taxon("unknown", (), "unknown")
    ).family
    # Same accessory kind may cite the parent model on both cards. The block is
    # for matching that reference onto the parent machine or a different kind.
    if (source_role.role == REFERENCE_MODEL and candidate_role.role == OWN_MODEL
            and source_role.reference_model
            and source_role.reference_model == candidate_role.own_model
            and (effective_source_kind != effective_candidate_kind
                 or candidate_family in {"machine", "equipment"})):
        conflicts["model_role"] = {
            "source": source_role.role, "candidate": candidate_role.role,
            "reference_model": source_role.reference_model,
            "rule": "REFERENCE_MODEL_CANNOT_MATCH_OWN_MODEL",
        }
    property_conflicts, _, _ = _property_identity_quality(source, candidate)
    conflicts.update(property_conflicts)
    category_conflicts, _ = compare_category_identity(
        effective_source_kind, source.properties, candidate.properties,
    )
    conflicts.update(category_conflicts)
    source_voltage_text = source.name + " " + " ".join(
        " ".join((key, *property_values(value))) for key, value in sorted(source.properties.items())
    )
    candidate_voltage_text = candidate.name + " " + " ".join(
        " ".join((key, *property_values(value))) for key, value in sorted(candidate.properties.items())
    )
    source_band = mains_voltage_band(source_voltage_text)
    candidate_band = mains_voltage_band(candidate_voltage_text)
    if source_band and candidate_band and source_band != candidate_band:
        conflicts["voltage_execution"] = {
            "source": source_band, "candidate": candidate_band,
            "rule": "VOLTAGE_BAND_MISMATCH",
        }
    source_execution = execution_words(source.name)
    candidate_execution = execution_words(candidate.name)
    if source_execution != candidate_execution:
        conflicts["execution_word"] = {
            "source": sorted(source_execution), "candidate": sorted(candidate_execution),
            "rule": "EXECUTION_WORD_MISMATCH",
        }
    if source.supplier_code == "optimum" and source.supplier_article:
        printed = optimum_title_articles(candidate.name)
        source_article = normalize_article(source.supplier_article)
        if printed and source_article and not any(articles_compatible(source_article, value) for value in printed):
            conflicts["card_article"] = {
                "source_sku": source_article,
                "card_articles": sorted(printed),
                "rule": "CARD_PRINTS_DIFFERENT_SUPPLIER_ARTICLE",
            }
    elif (source.manufacturer_article and _same_known_brand(source, candidate)
            and normalize_brand(source.brand) == "optimum"):
        # The same rule for the maker's article other suppliers print: RT150 335 6150 is not the card "RT100 3356110".
        # The title reader drops the execution letter of "3020620F"; the full article in the title settles it.
        printed = optimum_title_articles(candidate.name)
        whole = re.sub(r"[\s-]", "", normalize_article(source.manufacturer_article))
        if (printed and whole not in re.sub(r"[\s-]", "", normalize_text(candidate.name))
                and not any(articles_compatible(source.manufacturer_article, value) for value in printed)):
            conflicts["card_article"] = {
                "source_article": normalize_article(source.manufacturer_article),
                "card_articles": sorted(printed),
                "rule": "CARD_PRINTS_DIFFERENT_MANUFACTURER_ARTICLE",
            }
    if (source.manufacturer_execution and _same_known_brand(source, candidate)
            and not _execution_code_confirmed(source, candidate)
            and _EXECUTION_SHAPE.fullmatch(str(candidate.manufacturer_article or "").strip())):
        conflicts["manufacturer_execution"] = {
            "source": source.manufacturer_execution, "candidate": candidate.manufacturer_article.strip(),
            "rule": "DIFFERENT_MANUFACTURER_EXECUTION_CODE",
        }
    source_controller, candidate_controller = controller_families(source.name), controller_families(candidate.name)
    if source_controller and candidate_controller and source_controller.isdisjoint(candidate_controller):
        conflicts["cnc_controller"] = {
            "source": sorted(source_controller), "candidate": sorted(candidate_controller),
            "rule": "CNC_CONTROLLER_MISMATCH",
        }
    source_axes, candidate_axes = axis_counts(source.name), axis_counts(candidate.name)
    if source_axes and candidate_axes and source_axes.isdisjoint(candidate_axes):
        conflicts["axis_count"] = {
            "source": sorted(source_axes), "candidate": sorted(candidate_axes), "rule": "AXIS_COUNT_MISMATCH",
        }
    source_class = execution_class_marks(source.name)
    candidate_class = execution_class_marks(candidate.name)
    if source_class and candidate_class and source_class.isdisjoint(candidate_class):
        conflicts["execution_class"] = {
            "source": sorted(source_class),
            "candidate": sorted(candidate_class),
            "rule": "PRECISION_VERSUS_UNIVERSAL",
        }
    if effective_source_kind in SIZE_CRITICAL_KINDS or effective_candidate_kind in SIZE_CRITICAL_KINDS:
        source_mm = primary_millimeters(source.name)
        candidate_mm = primary_millimeters(candidate.name)
        if source_mm and candidate_mm and source_mm != candidate_mm:
            conflicts["physical_size"] = {
                "source_mm": source_mm, "candidate_mm": candidate_mm,
                "rule": "TITLE_SIZE_MISMATCH",
            }
    return conflicts


def _supplier_article_confirmed(source: Product, candidate: Product) -> bool:
    if not source.supplier_code or not source.supplier_article:
        return False
    return any(articles_compatible(source.supplier_article, value)
               for value in candidate.supplier_identifiers.get(source.supplier_code, ()) if value)


def _supplier_article_identity_quality(source: Product, candidate: Product) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Classify model disagreement after exact unique supplier-article evidence."""
    source_model, source_flags = normalize_model_with_flags(source.model, source.brand, strict=True)
    candidate_model, candidate_flags = normalize_model_with_flags(candidate.model, candidate.brand, strict=True)
    candidate_name_models = model_tokens(candidate.name, strict=True)
    source_name_models = model_tokens(source.name, strict=True)
    source_article = normalize_article(source.supplier_article)
    general_article = normalize_article(candidate.manufacturer_article)
    warnings: dict[str, Any] = {}
    for flag in candidate_flags:
        warnings[flag] = {"raw_model": candidate.model, "brand": candidate.brand}
    for flag in source_flags:
        warnings[f"SOURCE_{flag}"] = {"raw_model": source.model, "brand": source.brand}

    evidence = {
        "source_model_normalized": source_model,
        "sterbrust_model_property_normalized": candidate_model,
        "sterbrust_name_model_tokens": list(candidate_name_models),
        "source_name_model_tokens": list(source_name_models),
        "general_article_normalized": general_article,
        "general_article_matches_supplier_sku": articles_compatible(source_article, general_article),
    }
    if not source_model or not candidate_model or source_model == candidate_model:
        conflict_class = "EXTRACTION_CONFLICT" if warnings else ""
        return conflict_class, evidence, warnings

    shared_title_models = sorted(set(source_name_models) & set(candidate_name_models))
    if shared_title_models:
        if candidate_model in {source_model + "new", source_model.removesuffix("new")} or source_model in {candidate_model + "new", candidate_model.removesuffix("new")}:
            warnings["SOURCE_MODEL_EXTRACTION_OMITTED_EXECUTION_TOKEN"] = {
                "source_model": source.model, "sterbrust_model_property": candidate.model,
                "shared_title_models": shared_title_models,
            }
            return "EXTRACTION_CONFLICT", evidence, warnings
        warnings["STERBRUST_MODEL_PROPERTY_STALE"] = {
            "source_model": source.model, "sterbrust_model_property": candidate.model,
            "confirming_name_tokens": shared_title_models,
        }
        return "FIELD_DATA_CONFLICT", evidence, warnings

    if source_model in candidate_name_models:
        if candidate_model in {source_model + "new", source_model.removesuffix("new")} or source_model in {candidate_model + "new", candidate_model.removesuffix("new")}:
            warnings["SOURCE_MODEL_EXTRACTION_OMITTED_EXECUTION_TOKEN"] = {
                "source_model": source.model, "sterbrust_model_property": candidate.model,
            }
            return "EXTRACTION_CONFLICT", evidence, warnings
        warnings["STERBRUST_MODEL_PROPERTY_STALE"] = {
            "source_model": source.model, "sterbrust_model_property": candidate.model,
            "confirming_name_tokens": list(candidate_name_models),
        }
        return "FIELD_DATA_CONFLICT", evidence, warnings

    if evidence["general_article_matches_supplier_sku"] and candidate_model in candidate_name_models:
        source_parts = re.findall(r"[a-zа-я]+|\d+", source_model)
        candidate_parts = re.findall(r"[a-zа-я]+|\d+", candidate_model)
        if sorted(source_parts) == sorted(candidate_parts):
            warnings["SOURCE_MODEL_TOKEN_ORDER_VARIATION"] = {
                "source_model": source.model, "sterbrust_model_property": candidate.model,
            }
            return "EXTRACTION_CONFLICT", evidence, warnings

    return "IDENTITY_CONFLICT", evidence, warnings


def classify_identity_quality(source: Product, candidate: Product) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """One evidence-quality classifier for initial match and link revalidation."""
    conflicts = _identity_conflicts(source, candidate)
    property_conflicts, property_warnings, property_evidence = _property_identity_quality(source, candidate)
    warnings = dict(property_warnings)
    supplier_confirmed = _supplier_article_confirmed(source, candidate)
    execution_confirmed = _execution_code_confirmed(source, candidate)
    evidence: dict[str, Any] = {
        "supplier_specific_article_confirmed": supplier_confirmed,
        "property_comparisons": property_evidence,
    }
    source_kind = source.product_kind or classify_product_kind(source.name, source.category).product_kind
    candidate_kind = candidate.product_kind or classify_product_kind(candidate.name, candidate.category).product_kind
    source_role = classify_model_role(source.name, source.category, source.model)
    candidate_role = classify_model_role(candidate.name, candidate.category, candidate.model)
    category_conflicts, category_comparisons = compare_category_identity(
        source_kind, source.properties, candidate.properties,
    )
    if execution_confirmed:
        # The full code already names the execution.  Two diameters under one label are then unclear data, not a doubt
        # about which machine it is.  A real contradiction still blocks.
        conflicts, ambiguous = _without_ambiguities(conflicts)
        property_conflicts = _without_ambiguities(property_conflicts)[0]
        category_conflicts = _without_ambiguities(category_conflicts)[0]
        warnings.update({f"AMBIGUOUS_{key}": value for key, value in ambiguous.items()})
        evidence["manufacturer_execution_code"] = source.manufacturer_execution
    evidence.update({
        "source_product_kind": source_kind,
        "candidate_product_kind": candidate_kind,
        "source_model_role": source_role.role,
        "candidate_model_role": candidate_role.role,
        "source_own_model": source_role.own_model,
        "source_reference_model": source_role.reference_model,
        "candidate_own_model": candidate_role.own_model,
        "category_identity_comparisons": category_comparisons,
    })
    sb, cb = normalize_brand(source.brand), normalize_brand(candidate.brand)
    sm, cm = normalize_model_strict(source.model, source.brand), normalize_model_strict(candidate.model, candidate.brand)
    hard_keys = {key for key in conflicts if key != "model"}
    conflict_class = "IDENTITY_CONFLICT" if hard_keys else ""

    if supplier_confirmed:
        model_class, model_evidence, model_warnings = _supplier_article_identity_quality(source, candidate)
        evidence.update(model_evidence)
        warnings.update(model_warnings)
        if model_class == "IDENTITY_CONFLICT":
            conflict_class = "IDENTITY_CONFLICT"
        elif not conflict_class and model_class:
            conflict_class = model_class
    elif sm and cm and sm != cm:
        conflict_class = "IDENTITY_CONFLICT"

    if sb and cb and sb != cb:
        conflict_class = "IDENTITY_CONFLICT"
    if property_conflicts:
        conflict_class = "IDENTITY_CONFLICT"
    if category_conflicts:
        conflict_class = "IDENTITY_CONFLICT"
    evidence["conflict_class"] = conflict_class
    if warnings:
        evidence["data_quality_flags"] = sorted(warnings)
    return conflict_class, evidence, conflicts, warnings


def _brand_model_semantic_quality(source: Product, candidate: Product) -> tuple[str, dict[str, Any]]:
    """Reject weak brand+model evidence when title semantics contradict identity."""
    source_identity = model_identity_evidence(source.name)
    candidate_identity = model_identity_evidence(candidate.name)
    similarity = SequenceMatcher(None, normalized_name(source.name), normalized_name(candidate.name)).ratio()
    reasons: list[str] = []
    source_role = classify_model_role(source.name, source.category, source.model)
    candidate_role = classify_model_role(candidate.name, candidate.category, candidate.model)
    source_kind = source.product_kind or classify_product_kind(source.name, source.category).product_kind
    candidate_kind = candidate.product_kind or classify_product_kind(candidate.name, candidate.category).product_kind
    if source_role.role == REFERENCE_MODEL:
        reasons.append("source_model_is_reference_or_compatibility_model")
    if source_kind != "unknown" and candidate_kind != "unknown" and not kinds_equivalent(source_kind, candidate_kind):
        reasons.append("product_kind_mismatch")
    if (source_role.role == REFERENCE_MODEL and candidate_role.role == OWN_MODEL
            and source_role.reference_model == candidate_role.own_model):
        reasons.append("reference_model_cannot_match_candidate_own_model")
    if (source_identity["base_model"] and source_identity["base_model"] == candidate_identity["base_model"]
            and source_identity["execution_qualifier"] != candidate_identity["execution_qualifier"]):
        reasons.append("execution_or_version_mismatch")
    if similarity < 0.45:
        reasons.append("name_compatibility_below_brand_model_threshold")
    return "IDENTITY_CONFLICT" if reasons else "", {
        "source_model_identity": source_identity,
        "candidate_model_identity": candidate_identity,
        "source_product_kind": source_kind,
        "candidate_product_kind": candidate_kind,
        "source_model_role": source_role.role,
        "candidate_model_role": candidate_role.role,
        "name_similarity": round(similarity, 4),
        "semantic_identity_contradictions": reasons,
    }


def _short_model_suffix_mismatch(source: Product, candidate: Product) -> bool:
    """True when model identity differs only by a compact alphabetic execution suffix."""
    source_model = normalize_model_strict(source.model, source.brand)
    candidate_model = normalize_model_strict(candidate.model, candidate.brand)
    if not source_model or not candidate_model or source_model == candidate_model:
        return False
    shorter, longer = sorted((source_model, candidate_model), key=len)
    suffix = longer[len(shorter):] if longer.startswith(shorter) else ""
    return bool(re.fullmatch(r"[a-z]{1,2}", suffix))


def match_product(source: Product, candidates: Iterable[Product], existing_link: Product | None = None,
                  *, existing_link_origin: str = "", existing_link_manual: bool = False) -> MatchResult:
    if existing_link is not None:
        if existing_link_manual:
            return MatchResult(
                "EXACT_MATCH", "EXISTING_LINK_MANUAL", 1.0, existing_link.key,
                {"existing_link": True, "existing_link_revalidated": False,
                 "mapping_provenance": "MANUAL_OR_HUMAN_CONFIRMED"}, {}, False,
            )
        conflict_class, evidence, conflicts, warnings = classify_identity_quality(source, existing_link)
        evidence.update({"existing_link": True, "existing_link_revalidated": True,
                         "mapping_provenance": "AUTOMATIC_ENGINE",
                         "origin_match_method": existing_link_origin})
        if existing_link_origin == "BRAND_MODEL":
            semantic_class, semantic_evidence = _brand_model_semantic_quality(source, existing_link)
            evidence.update(semantic_evidence)
            if semantic_class:
                conflict_class = semantic_class
                conflicts["semantic_identity"] = semantic_evidence["semantic_identity_contradictions"]
        if conflict_class == "IDENTITY_CONFLICT":
            return MatchResult("CONFLICT", "EXISTING_LINK_CONFLICT", 1.0, existing_link.key, evidence, conflicts, False, warnings)
        return MatchResult("EXACT_MATCH", "EXISTING_LINK", 1.0, existing_link.key, evidence, {}, True, warnings)

    candidate_list = list(candidates)

    if source.manufacturer_execution:
        exact = [candidate for candidate in candidate_list if _execution_code_confirmed(source, candidate)]
        if len(exact) > 1:
            return MatchResult(
                "REVIEW", "DUPLICATE_EXECUTION_CODE", 1.0, None,
                {"manufacturer_execution_code": source.manufacturer_execution,
                 "candidate_keys": sorted((candidate.key for candidate in exact), key=_evidence_id_order)}, {}, False,
            )
        if exact:
            conflict_class, evidence, conflicts, warnings = classify_identity_quality(source, exact[0])
            if conflict_class == "IDENTITY_CONFLICT":
                return MatchResult("CONFLICT", "EXECUTION_CODE_IDENTITY_CONFLICT", 1.0, exact[0].key, evidence, conflicts, False, warnings)
            return MatchResult("EXACT_MATCH", "MANUFACTURER_EXECUTION_CODE", 1.0, exact[0].key, evidence, {}, True, warnings)

    # Supplier articles are namespaced by supplier. They are strong identity
    # evidence only when the supplier-to-property mapping is confirmed.
    if source.supplier_code and source.supplier_article:
        source_article = normalize_article(source.supplier_article)
        exact_supplier_rows = []
        for candidate in candidate_list:
            values = candidate.supplier_identifiers.get(source.supplier_code, ())
            if source_article and any(articles_compatible(source_article, value) for value in values if value):
                exact_supplier_rows.append(candidate)
        if len(exact_supplier_rows) > 1:
            return MatchResult(
                "REVIEW", "DUPLICATE_SUPPLIER_ARTICLE", 1.0, None,
                {"supplier_code": source.supplier_code, "normalized_article": source_article,
                 "candidate_keys": sorted((candidate.key for candidate in exact_supplier_rows), key=_evidence_id_order),
                 "candidate_count": len(exact_supplier_rows)},
                {}, False,
            )
        if len(exact_supplier_rows) == 1:
            candidate = exact_supplier_rows[0]
            evidence = {"supplier_code": source.supplier_code, "normalized_article": source_article,
                        "candidate_count": 1}
            conflict_class, quality_evidence, conflicts, warnings = classify_identity_quality(source, candidate)
            evidence.update(quality_evidence)
            if conflict_class == "IDENTITY_CONFLICT":
                evidence["conflict_class"] = "IDENTITY_CONFLICT"
                return MatchResult("CONFLICT", "SUPPLIER_ARTICLE_IDENTITY_CONFLICT", 1.0,
                                   candidate.key, evidence, conflicts, False, warnings)
            if conflict_class:
                evidence["conflict_class"] = conflict_class
            if warnings:
                evidence["data_quality_flags"] = sorted(warnings)
            maker_article = source.manufacturer_article or source.supplier_article
            same_article = articles_compatible(maker_article, candidate.manufacturer_article)
            # The dedicated field must not hide another card that carries the same maker's article.
            rivals = [] if not source.manufacturer_article else [
                other.key for other in candidate_list if other.key != candidate.key and _same_known_brand(source, other)
                and articles_compatible(source.manufacturer_article, other.manufacturer_article)
                and not _identity_conflicts(source, other)]
            if rivals:
                return MatchResult("REVIEW", "STRONG_ROUTES_DISAGREE", 1.0, None,
                                   {**evidence, "candidate_keys": sorted([candidate.key, *rivals], key=_evidence_id_order)}, {}, False, warnings)
            unconfirmed = [] if same_article else _unconfirmed_execution(source, candidate, title_model=False)
            if unconfirmed:
                return MatchResult("REVIEW", "EXECUTION_NOT_CONFIRMED", 1.0, candidate.key,
                                   {**evidence, "unconfirmed_execution": unconfirmed}, {}, False, warnings)
            return MatchResult("EXACT_MATCH", "SUPPLIER_ARTICLE_EXACT", 1.0,
                               candidate.key, evidence, {}, True, warnings)

    scored = []
    for candidate in candidate_list:
        conflicts = _identity_conflicts(source, candidate)
        sb, cb = normalize_brand(source.brand), normalize_brand(candidate.brand)
        sm, cm = normalize_model_strict(source.model, source.brand), normalize_model_strict(candidate.model, candidate.brand)
        manufacturer_article_equal = bool(source.manufacturer_article and candidate.manufacturer_article and articles_compatible(source.manufacturer_article, candidate.manufacturer_article))
        brand_equal = bool(sb and cb and sb == cb)
        model_equal = bool(sm and cm and sm == cm)
        name_similarity = SequenceMatcher(None, normalized_name(source.name), normalized_name(candidate.name)).ratio()
        # A legacy scalar candidate.supplier_article has no proven supplier
        # namespace and therefore cannot contribute positive identity evidence.
        scored.append((candidate, conflicts, manufacturer_article_equal, brand_equal, model_equal, name_similarity))

    if not scored:
        return MatchResult("NEW_CANDIDATE", "NO_CANDIDATES", 0.0, None, {}, {}, False)

    conflict_rows = [
        row for row in scored
        if row[1] and (row[5] >= 0.75 or row[2] or (row[3] and row[4]))
    ]
    viable = [row for row in scored if not row[1]]
    strong = [row for row in viable if (row[2] and row[3]) or (row[3] and row[4])]
    if len(strong) == 1:
        row = strong[0]
        method = "MANUFACTURER_IDENTIFIER" if row[2] else "BRAND_MODEL"
        status = "EXACT_MATCH" if row[2] else "HIGH_CONFIDENCE_MATCH"
        confidence = 1.0 if row[2] else 0.94
        if method == "BRAND_MODEL":
            semantic_class, semantic_evidence = _brand_model_semantic_quality(source, row[0])
            if semantic_class:
                return MatchResult(
                    "REVIEW", "BRAND_MODEL_IDENTITY_REVIEW", round(row[5], 4), row[0].key,
                    {"brand_equal": row[3], "model_equal": row[4],
                     "manufacturer_article_equal": row[2], **semantic_evidence,
                     "conflict_class": semantic_class},
                    {"semantic_identity": semantic_evidence["semantic_identity_contradictions"]}, False,
                )
            unconfirmed = _unconfirmed_execution(source, row[0], title_model=True)
            if source.manufacturer_execution:
                unconfirmed.append("manufacturer_execution_code")
            if unconfirmed:
                return MatchResult("REVIEW", "EXECUTION_NOT_CONFIRMED", round(row[5], 4), row[0].key,
                                   {**semantic_evidence, "brand_equal": True, "model_equal": True, "unconfirmed_execution": unconfirmed}, {}, False)
        return MatchResult(status, method, confidence, row[0].key,
                           {"brand_equal": row[3], "model_equal": row[4], "manufacturer_article_equal": row[2], "name_similarity": round(row[5], 4)}, {}, True)
    if len(strong) > 1:
        return MatchResult("REVIEW", "NON_UNIQUE_STRONG_CANDIDATES", 0.8, None, {"candidate_keys": sorted((r[0].key for r in strong), key=_evidence_id_order)}, {}, False)
    if conflict_rows:
        best = min(conflict_rows, key=_best_similarity_key)
        if best[3] and best[4] and set(best[1]).issubset({"product_kind", "model_role"}):
            semantic_class, semantic_evidence = _brand_model_semantic_quality(source, best[0])
            return MatchResult(
                "REVIEW", "BRAND_MODEL_IDENTITY_REVIEW", round(best[5], 4), best[0].key,
                {"brand_equal": True, "model_equal": True, **semantic_evidence,
                 "conflict_class": semantic_class or "IDENTITY_CONFLICT"},
                best[1], False,
            )
        if source.supplier_article and not best[2] and set(best[1]) == {"model"}:
            return MatchResult(
                "REVIEW", "BRAND_MODEL_IDENTITY_REVIEW", round(best[5], 4), best[0].key,
                {"name_similarity": round(best[5], 4), "conflict_class": "IDENTITY_CONFLICT",
                 "semantic_identity_contradictions": ["brand_candidate_model_conflicts_without_strong_identifier"]},
                best[1], False,
            )
        if set(best[1]) == {"model"} and _short_model_suffix_mismatch(source, best[0]):
            return MatchResult(
                "REVIEW", "BRAND_MODEL_IDENTITY_REVIEW", round(best[5], 4), best[0].key,
                {"name_similarity": round(best[5], 4),
                 "conflict_class": "IDENTITY_CONFLICT",
                 "semantic_identity_contradictions": ["significant_model_suffix_mismatch"]},
                best[1], False,
            )
        return MatchResult("CONFLICT", "IDENTITY_CONFLICT", round(best[5], 4), best[0].key, {"name_similarity": round(best[5], 4)}, best[1], False)
    best = min(scored, key=_best_similarity_key)
    if best[5] >= 0.72:
        return MatchResult("REVIEW", "NAME_CANDIDATE_ONLY", round(best[5], 4), best[0].key, {"name_similarity": round(best[5], 4)}, best[1], False)
    return MatchResult("NEW_CANDIDATE", "NO_IDENTITY_EVIDENCE", round(best[5], 4), best[0].key, {"best_name_similarity": round(best[5], 4)}, best[1], False)
