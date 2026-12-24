"""Site product -> registry row, and the checks of a whole snapshot.  Pure functions, no I/O."""
from __future__ import annotations

import hashlib
import json
import re

from sterbrust_matching.normalization import normalize_brand, normalize_model, normalized_name

SITE = "https://sterbrust.com"
P_ARTICLE, P_ARTICLE_HIDDEN, P_SUPPLIER_ARTICLE = 1090, 1272, 1273
P_MANUFACTURER, P_BRAND, P_MODEL = 1131, 1140, 1156
KEY_PROPERTIES = (P_ARTICLE, P_BRAND, P_MODEL)

# Property code -> supplier code.  ARTIKUL_<NAME> is the supplier <name>; these are the exceptions.
SUPPLIER_PROPERTY_EXCEPTIONS = {"ARTIKUL_PARTNER": "partner_st", "KAMI_ARTICLE": "kami"}
# The site returns the bare string "N" for a checkbox nobody has set.  It is an absent value, not a fact:
# kept as a value it became "voltage N V" on almost every product and a false conflict in matching.
UNSET_FLAG = "N"
EMPTY = (None, "", [], {})
# Change with every save or sale and say nothing about the product.
VOLATILE = frozenset({"timestampX", "modifiedBy", "quantity", "quantityReserved", "available"})


def supplier_for_property(code: str) -> str | None:
    if code in SUPPLIER_PROPERTY_EXCEPTIONS:
        return SUPPLIER_PROPERTY_EXCEPTIONS[code]
    match = re.fullmatch(r"ARTIKUL_([A-Z][A-Z0-9_]*)", code or "")
    return match.group(1).lower() if match else None


def flat(value, *, enum: bool = True) -> str:
    if value in EMPTY:
        return ""
    if isinstance(value, list):
        return " | ".join(part for part in (flat(v, enum=enum) for v in value) if part)
    if isinstance(value, dict):
        if enum and value.get("valueEnum") not in EMPTY:
            return flat(value["valueEnum"], enum=False)
        return flat(value.get("value"), enum=False)
    return str(value).strip()


def scalars(value) -> list[str]:
    """Separate values of a property cell."""
    if isinstance(value, list):
        return [text for item in value for text in scalars(item)]
    text = flat(value)
    return [text] if text else []


def property_unit(name: str) -> str:
    """The unit only when the property name itself ends with one: "Вес, кг"."""
    match = re.search(r",\s*([^,]{1,24})\s*$", name or "")
    unit = match.group(1).strip() if match else ""
    return unit if unit and re.fullmatch(r"[%°a-zа-яё0-9³²/·.* -]+", unit, re.I) else ""


def section_index(sections: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """Section ID -> full path of names, and section ID -> code."""
    by_id = {str(row["id"]): row for row in sections if row.get("id") not in EMPTY}
    paths = {}
    for section_id in by_id:
        names, seen, current = [], set(), section_id
        while current in by_id and current not in seen:
            seen.add(current)
            names.append(str(by_id[current].get("name") or ""))
            current = str(by_id[current].get("iblockSectionId") or "")
        paths[section_id] = " / ".join(name for name in reversed(names) if name)
    return paths, {key: str(row.get("code") or "") for key, row in by_id.items()}


def _clean(value):
    """PostgreSQL text and jsonb refuse NUL."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return value


def _without_value_ids(value):
    if isinstance(value, list):
        return [_without_value_ids(v) for v in value]
    if isinstance(value, dict):
        return {k: _without_value_ids(v) for k, v in value.items() if k != "valueId"}
    return value


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class RowBuilder:
    def __init__(self, properties: list[dict], sections: list[dict], brands: list[dict]):
        self.properties = {int(p["id"]): p for p in properties}
        self.brands = {str(b["id"]): str(b.get("name") or "").strip() for b in brands}
        self.paths, self.codes = section_index(sections)

    def row(self, product: dict) -> dict:
        raw = {key: value for key, value in _clean(product).items()
               if value not in EMPTY and not (key.startswith("property") and value == UNSET_FLAG)}
        product_id = str(product["id"])
        items, identifiers = [], []
        for key, value in raw.items():
            match = re.fullmatch(r"property(\d+)", key)
            if not match or not flat(value):
                continue
            number = int(match.group(1))
            meta = self.properties.get(number, {})
            code, name = str(meta.get("code") or ""), str(meta.get("name") or "")
            items.append({"property_id": str(number), "property_code": code, "property_name": name,
                          "property_type": str(meta.get("type") or ""), "value": value, "value_flat": flat(value),
                          "unit": property_unit(name)})
            supplier = supplier_for_property(code)
            if supplier:
                for text in scalars(value):
                    key_text = normalize_model(text)
                    if key_text:
                        identifiers.append({"supplier_code": supplier, "property_id": number, "property_code": code,
                                            "raw_value": text, "normalized_value": key_text})
        items.sort(key=lambda item: int(item["property_id"]))
        prop = lambda number, enum=True: flat(raw.get(f"property{number}"), enum=enum)  # noqa: E731
        manufacturer, model = prop(P_MANUFACTURER), prop(P_MODEL)
        brand = self.brands.get(prop(P_BRAND, False), "") or manufacturer
        supplier_article = prop(P_SUPPLIER_ARTICLE)
        section = str(raw.get("iblockSectionId") or "")
        path, section_code, code = self.paths.get(section, ""), self.codes.get(section, ""), str(raw.get("code") or "")
        name = str(raw.get("name") or "").strip()
        row = {
            "sterbrust_product_id": product_id, "name": name, "normalized_name": normalized_name(name),
            "article_raw": prop(P_ARTICLE) or prop(P_ARTICLE_HIDDEN) or None,
            "supplier_article_raw": supplier_article or None,
            "normalized_supplier_article": "".join(re.findall(r"[a-zа-я0-9]+", supplier_article.casefold().replace("ё", "е"))) or None,
            "brand_raw": brand or None, "normalized_brand": normalize_brand(brand) or None,
            "manufacturer_raw": manufacturer or None, "model_raw": model or None,
            "normalized_model": normalize_model(model, brand) or None, "category_id": section or None,
            "category_name": path.rsplit(" / ", 1)[-1] or None, "category_path": path or None,
            "category_metadata": {"category_ids": raw.get("iblockSection") or []},
            "properties": {"items": items},
            "product_url": f"{SITE}/catalog/{section_code}/{code}/" if section_code and code else SITE + "/",
            "active": str(product.get("active") or "").upper() in {"Y", "TRUE", "1"},
        }
        stable = {**row, "properties": [[i["property_id"], i["property_name"], i["value_flat"]] for i in items],
                  "raw": _without_value_ids({k: v for k, v in raw.items() if k not in VOLATILE})}
        return {**row, "raw_data": raw, "snapshot_hash": _digest(stable), "identifiers": identifiers}


COMPARED = (("name", "Название"), ("article_raw", "Артикул"), ("brand_raw", "Бренд"), ("model_raw", "Модель"),
            ("category_path", "Раздел"))
SAMPLE = 30


class Comparison:
    """What a snapshot changes against the stored registry.  ``current``: product ID -> stored row, ``links``: product ID -> saved links."""

    def __init__(self, current: dict[str, dict], links: dict[str, int]):
        self.current, self.links = current, links
        self.seen: set[str] = set()
        self.counts = dict.fromkeys(("read", "active", "new", "restored", "switched_off", "gone", "changed", "changed_key_fields",
                                     "unchanged", "without_url", "identifiers", "linked_lost", "linked_changed"), 0)
        self.fields = dict.fromkeys((field for field, _ in COMPARED), 0)
        self.coverage = dict.fromkeys(("article_raw", "brand_raw", "model_raw"), 0)
        self.samples: dict[str, list] = {"new": [], "lost": [], "changed": [], "linked_lost": []}

    def _sample(self, kind: str, item: dict) -> None:
        if len(self.samples[kind]) < SAMPLE:
            self.samples[kind].append(item)

    def _lost(self, key: str, name: str, reason: str) -> None:
        item = {"id": key, "name": name, "reason": reason, "links": self.links.get(key, 0)}
        self._sample("lost", item)
        if item["links"]:
            self.counts["linked_lost"] += item["links"]
            self._sample("linked_lost", item)

    def add(self, row: dict) -> None:
        key, c = row["sterbrust_product_id"], self.counts
        if key in self.seen:
            raise ValueError(f"SITE_DUPLICATE_PRODUCT:{key}")
        self.seen.add(key)
        c["read"] += 1
        c["identifiers"] += len(row["identifiers"])
        c["without_url"] += row["product_url"] == SITE + "/"
        if row["active"]:
            c["active"] += 1
            for field in self.coverage:
                self.coverage[field] += bool(row[field])
        old = self.current.get(key)
        if old is None:
            c["new"] += 1
            self._sample("new", {"id": key, "name": row["name"], "active": row["active"]})
            return
        if old["active"] is not False and not row["active"]:
            c["switched_off"] += 1
            self._lost(key, row["name"], "выключена на сайте")
        elif old["active"] is False and row["active"]:
            c["restored"] += 1
        if old["snapshot_hash"] == row["snapshot_hash"] and old["active"] == row["active"]:
            c["unchanged"] += 1
            return
        c["changed"] += 1
        # Spaces around a value are not a change a person needs to see (the first snapshot kept them).
        diff = [(field, label) for field, label in COMPARED if (old[field] or "").split() != (row[field] or "").split()]
        for field, _ in diff:
            self.fields[field] += 1
        if diff:
            c["changed_key_fields"] += 1
            c["linked_changed"] += bool(self.links.get(key))
            self._sample("changed", {"id": key, "name": row["name"],
                                     "fields": [{"label": label, "old": old[f] or "", "new": row[f] or ""} for f, label in diff]})

    def finish(self) -> dict:
        for key, old in self.current.items():
            if key not in self.seen and old["active"] is not False:
                self.counts["gone"] += 1
                self._lost(key, old["name"], "нет на сайте")
        return {"counts": self.counts, "fields": self.fields, "samples": self.samples, "before": self.before(),
                "coverage": self.coverage}

    def before(self) -> dict:
        active = [row for row in self.current.values() if row["active"] is not False]
        return {"total": len(self.current), "active": len(active),
                **{field: sum(bool(row[field]) for row in active) for field in self.coverage}}


def assess(report: dict, vanished: int) -> tuple[list[str], list[str]]:
    """(blockers, warnings).  A blocker means the snapshot looks broken; a warning needs a person's decision."""
    counts, before, coverage = report["counts"], report["before"], report["coverage"]
    blockers, warnings = [], []
    if not counts["active"]:
        blockers.append("Сайт не отдал ни одной активной карточки.")
    if vanished > max(50, counts["read"] // 200):
        blockers.append(f"Сайт не отдал {vanished} карточек из своего же списка.")
    if counts["active"] < before["active"] * 0.9:
        blockers.append(f"Активных карточек стало {counts['active']} вместо {before['active']}: падение больше 10%.")
    for field, label in (("article_raw", "артикулом"), ("brand_raw", "брендом"), ("model_raw", "моделью")):
        if coverage[field] < before[field] * 0.8:
            blockers.append(f"Карточек с {label} стало {coverage[field]} вместо {before[field]}: падение больше 20%.")
    lost = counts["gone"] + counts["switched_off"]
    if lost > max(500, before["active"] // 100):
        warnings.append(f"Станут неактивными {lost} карточек.")
    if counts["linked_lost"]:
        warnings.append(f"Сохранённых связей с пропавшими карточками: {counts['linked_lost']}. Они уйдут на проверку.")
    return blockers, warnings
