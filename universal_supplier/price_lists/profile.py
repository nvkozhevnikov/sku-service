"""Price-list profiles: versioned, data-only configuration (ТЗ V5 §7, §8).

A profile is plain data.  No code or expression from the UI is executed.
Every value that changes results is part of the profile and of its digest.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal

REQUIRED_FIELDS = ("article", "name", "price", "reserve", "kimry")


def normalize_header(value) -> str:
    """Lower case, ё->е, line breaks and NBSP/narrow spaces -> space, collapse."""
    text = str(value if value is not None else "")
    text = text.replace(" ", " ").replace(" ", " ").replace(" ", " ")
    text = re.sub(r"\s+", " ", text).strip().lower().replace("ё", "е")
    return text


def normalize_sheet_name(value) -> str:
    return normalize_header(value)


@dataclass(frozen=True)
class PriceProfile:
    code: str
    supplier_code: str
    title: str
    sheets: tuple[str, ...]
    # field -> accepted normalized headers (exact match only)
    headers: dict = field(default_factory=dict)
    # headers that must not coexist with the price column without an explicit rule
    conflicting_price_headers: tuple[str, ...] = ()
    article_pattern: str = r"^[А-ЯЁ]{2}\s*\d+$"
    no_price_phrases: tuple[str, ...] = ("по запросу", "уточняйте")
    price_currency: str = "CNY"
    duplicate_price_policy: str = "max"
    rounding_step: str = "1"
    min_change_ratio: str = "0.01"
    jump_ratio: str = "1.5"
    supplier_site_mismatch_ratio: str = "0.03"
    supplier_site_min_compared: int = 5
    missing_runs_threshold: int = 3
    row_count_change_ratio: str = "0.25"
    max_success_age_hours: int = 48
    header_search_rows: int = 30
    site_article_property_code: str = "KAMI_ARTICLE"
    product_iblock_id: int = 48
    offer_iblock_id: int = 80
    product_article_property_id: int = 2367
    offer_article_property_id: int = 2368
    availability_property_id: int = 1569
    schedule_time: str = "08:00"
    schedule_enabled: bool = True
    kda_profiles_confirmed: bool = False
    kda_product_profile_id: int | None = None
    kda_offer_profile_id: int | None = None

    def decimal(self, name: str) -> Decimal:
        return Decimal(str(getattr(self, name)))

    def as_dict(self) -> dict:
        data = asdict(self)
        data["sheets"] = list(self.sheets)
        data["conflicting_price_headers"] = list(self.conflicting_price_headers)
        data["no_price_phrases"] = list(self.no_price_phrases)
        data["headers"] = {key: list(value) for key, value in self.headers.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "PriceProfile":
        values = dict(data)
        for name in ("sheets", "conflicting_price_headers", "no_price_phrases"):
            if name in values:
                values[name] = tuple(values[name])
        if "headers" in values:
            values["headers"] = {key: tuple(value) for key, value in values["headers"].items()}
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(values) - known
        if unknown:
            raise ValueError(f"unknown profile fields: {sorted(unknown)}")
        profile = cls(**values)
        profile.validate()
        return profile

    def digest(self) -> str:
        raw = json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def with_changes(self, **changes) -> "PriceProfile":
        profile = replace(self, **changes)
        profile.validate()
        return profile

    def validate(self) -> None:
        if self.duplicate_price_policy != "max":
            raise ValueError("duplicate_price_policy: only 'max' is supported")
        if not self.sheets:
            raise ValueError("sheets must not be empty")
        missing = [name for name in REQUIRED_FIELDS if not self.headers.get(name)]
        if missing:
            raise ValueError(f"headers missing for {missing}")
        re.compile(self.article_pattern)
        for name in ("rounding_step", "min_change_ratio", "jump_ratio", "supplier_site_mismatch_ratio",
                     "row_count_change_ratio"):
            if Decimal(str(getattr(self, name))) <= 0:
                raise ValueError(f"{name} must be positive")
        if Decimal(self.jump_ratio) <= 1:
            raise ValueError("jump_ratio must be > 1")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.schedule_time):
            raise ValueError("schedule_time must be HH:MM")
        if self.kda_profiles_confirmed and not (self.kda_product_profile_id and self.kda_offer_profile_id):
            raise ValueError("confirmed KDA profiles need both profile ids")


KAMI_PROFILE = PriceProfile(
    code="kami-main",
    supplier_code="kami",
    title="КАМИ — основной прайс (Google)",
    sheets=("листообработка", "тфг", "отрезные станки"),
    headers={
        "article": ("артикул",),
        "name": ("номенклатура",),
        "price": ("ррц сайт cny",),
        "reserve": ("резерв",),
        "kimry": ("кимры",),
    },
    conflicting_price_headers=("ррц сайт rub",),
)

KAMI_GOOGLE_SHEET_ID = "1mLI95MnHcELpaMSpQrHPehj6yYikb8jbJy6WeK5boOo"
