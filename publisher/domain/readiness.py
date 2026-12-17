"""Readiness of a product for the target ``sterbrust_bitrix`` (ТЗ 8.8.2).  Pure.

Red = cannot be published, yellow = one-time approval, green = nothing found.  A fact that is ``None`` was not
checked (a table of a later stage is empty, for example ``section_map`` of E5): it is listed apart and does not
change the colour.  The caller must read ``unchecked`` before it trusts a green.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

GREEN, YELLOW, RED = "green", "yellow", "red"
ORDER = {GREEN: 0, YELLOW: 1, RED: 2}
MIN_PROPERTIES = 5
MIN_DESCRIPTION = 300


@dataclass(frozen=True)
class Requirement:
    code: str
    color: str                 # colour when the requirement fails
    text: str


REQUIREMENTS = (
    Requirement("NAME", RED, "нет названия"),
    Requirement("SECTION", RED, "нет раздела сайта (section_map)"),
    Requirement("PRICE", RED, "нет цены"),
    Requirement("BRAND_ON_SITE", RED, "бренда нет в инфоблоке 45"),
    Requirement("PHOTO", RED, "нет ни одного фото"),
    Requirement("PROPERTIES", YELLOW, f"меньше {MIN_PROPERTIES} свойств"),
    Requirement("DESCRIPTION", YELLOW, f"описание короче {MIN_DESCRIPTION} знаков"),
    Requirement("ARTICLE", YELLOW, "нет артикула"),
)


def _passes(code: str, facts: Mapping[str, Any]) -> bool | None:
    def value(key):
        return facts.get(key)
    if code == "NAME":
        raw = value("name"); return None if raw is None else bool(str(raw).strip())
    if code == "SECTION":
        raw = value("section_mapped"); return None if raw is None else bool(raw)
    if code == "PRICE":
        raw = value("price"); return None if raw is None else bool(raw)
    if code == "BRAND_ON_SITE":
        raw = value("brand_on_site"); return None if raw is None else bool(raw)
    if code == "PHOTO":
        raw = value("images"); return None if raw is None else int(raw) >= 1
    if code == "PROPERTIES":
        raw = value("properties"); return None if raw is None else int(raw) >= MIN_PROPERTIES
    if code == "DESCRIPTION":
        raw = value("description_len"); return None if raw is None else int(raw) >= MIN_DESCRIPTION
    if code == "ARTICLE":
        raw = value("article"); return None if raw is None else bool(str(raw).strip())
    raise KeyError(code)


@dataclass(frozen=True)
class Readiness:
    color: str
    failed: tuple[dict, ...]
    unchecked: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"color": self.color, "failed": list(self.failed), "unchecked": list(self.unchecked)}


def evaluate(facts: Mapping[str, Any]) -> Readiness:
    color, failed, unchecked = GREEN, [], []
    for requirement in REQUIREMENTS:
        ok = _passes(requirement.code, facts)
        if ok is None:
            unchecked.append(requirement.code)
        elif not ok:
            failed.append({"code": requirement.code, "color": requirement.color, "reason": requirement.text})
            if ORDER[requirement.color] > ORDER[color]:
                color = requirement.color
    return Readiness(color, tuple(failed), tuple(unchecked))
