"""Profile of the price wizard: ``kind = "generic"``, schema version 1 (ТЗ V2 §0).

Data only, versioned by SHA-256 like ``PriceProfile``.  The KAMI profile class is NOT changed:
a stored config without ``kind`` is KAMI (``load_profile``).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal

from . import recipe as R
from .profile import PriceProfile

KIND = "generic"
SCHEMA_VERSION = 1
CODE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
RESERVED_CODES = frozenset({"new", "brands", "catalog", "files", "runs"})  # paths under /prices/
SOURCE_KINDS = ("manual", "yandex_disk", "url")
SCOPES = ("product", "offer", "both")
CURRENCIES = ("RUB", "CNY", "USD", "EUR")
EXPORT_FIELDS = ("price", "currency", "id")
READERS = ("table", "csv", "xml")
MATCH_MODES = ("key", "link")  # key: conditions on site properties; link: «код → ID товара» kept in SKU (ТЗ V2 §3, Maihong)
FLAG_REASONS = ("IN_REPAIR", "PROMO")
FLAG_ACTIONS = ("review", "warn")  # review: the row goes «На проверку»; warn: only a warning
MAX_FLAGS = 10


def _default_source() -> dict:
    return {"file_words": [], "exclude_words": [], "sheet": None, "header_row": None, "reader": {"type": "table"}}


def _default_match() -> dict:
    return {"scope": "product", "brand": None, "conditions": [], "control": None}


def _default_price() -> dict:
    return {"currency": "RUB", "catalog_group_id": 1, "rounding_step": "1"}


@dataclass(frozen=True)
class GenericProfile:
    code: str
    title: str
    brand_name: str
    file_label: str = ""
    kind: str = KIND
    schema_version: int = SCHEMA_VERSION
    source: dict = field(default_factory=_default_source)
    parse: dict = field(default_factory=R.default_spec)
    columns: dict | None = None
    match: dict = field(default_factory=_default_match)
    price: dict = field(default_factory=_default_price)
    export: dict = field(default_factory=lambda: {"fields": ["price", "currency", "id"]})
    min_change_ratio: str = "0.01"
    jump_ratio: str = "1.5"
    row_count_change_ratio: str = "0.25"
    max_success_age_hours: int = 48
    schedule_enabled: bool = False
    schedule_time: str = "08:00"
    kda_profiles_confirmed: bool = False
    kda_product_profile_id: int | None = None
    kda_offer_profile_id: int | None = None
    draft: bool = True
    # Optional (None = absent from the stored config, so the digest of older profiles does not change):
    # {"flags": [{"field", "equals": [...], "reason": IN_REPAIR|PROMO, "action": review|warn}], "zero_stock_field": "<field>"}
    row_rules: dict | None = None

    # ------------------------------------------------------------ data
    def as_dict(self) -> dict:
        return json.loads(json.dumps({f: getattr(self, f) for f in self.__dataclass_fields__
                                      if not (f == "row_rules" and self.row_rules is None)}, ensure_ascii=False))

    @classmethod
    def from_dict(cls, data: dict) -> "GenericProfile":
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown profile fields: {sorted(unknown)}")
        profile = cls(**data)
        profile.validate()
        return profile

    def digest(self) -> str:
        raw = json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def with_changes(self, **changes) -> "GenericProfile":
        profile = replace(self, **changes)
        profile.validate()
        return profile

    def decimal(self, name: str) -> Decimal:
        return Decimal(str(getattr(self, name)))

    # ------------------------------------------------------------ derived
    @property
    def supplier_code(self) -> str:  # KAMI-shaped callers read this; a brand profile has no supplier
        return ""

    @property
    def currency(self) -> str:
        return self.price["currency"]

    @property
    def currency_field(self) -> str | None:
        """Field of the price list that holds the currency of each row (Maihong: RUB and CNY in one file)."""
        return self.price.get("currency_field")

    @property
    def link_mode(self) -> bool:
        return self.match.get("mode", "key") == "link"

    @property
    def price_group(self) -> int:
        return int(self.price["catalog_group_id"])

    @property
    def scope(self) -> str:
        return self.match["scope"]

    @property
    def conditions(self) -> list[dict]:
        return list(self.match["conditions"])

    @staticmethod
    def _finite(value, name: str) -> Decimal:
        try:
            number = Decimal(str(value))
        except ArithmeticError:
            raise ValueError(f"{name}: нужно число") from None
        if not number.is_finite():
            raise ValueError(f"{name}: нужно конечное число")
        return number

    @property
    def match_ready(self) -> bool:
        """Every searched kind has at least one condition on a property of its own infoblock.
        A profile that works by links needs only its brand: the links themselves are kept in SKU."""
        if self.link_mode:
            return self.match.get("brand") is not None
        blocks = {c["iblock"] for c in self.match["conditions"]}
        wanted = {"product": {48}, "offer": {80}, "both": {48, 80}}[self.match["scope"]]
        return bool(self.match["conditions"]) and bool(blocks & wanted) and (self.match["scope"] != "both" or blocks >= wanted)

    def property_ids(self) -> set[int]:
        """Site properties this profile reads from the catalog snapshot."""
        ids = {int(c["property_id"]) for c in self.match["conditions"]}
        if self.match.get("control"):
            ids.add(int(self.match["control"]["property_id"]))
        if self.match.get("brand"):
            ids.add(int(self.match["brand"]["property_id"]))
        for item in (self.match.get("hint") or {}).get("properties", []):
            ids.add(int(item["property_id"]))
        return ids

    def spec(self, recipe_body: dict | None = None) -> dict:
        """The effective reading rules: the active recipe, else the profile's own recognition."""
        if recipe_body is not None:
            return R.validate_spec(recipe_body)
        spec = R.clone(self.parse)
        if self.source.get("sheet"):
            spec["sheet"] = {"name": self.source["sheet"]}
        if self.source.get("header_row"):
            spec["header"]["row"] = int(self.source["header_row"])
        return R.validate_spec(spec)

    def output_label(self) -> str:
        """File-name part after the brand: «Металл» for «JET · Металл»."""
        if self.file_label:
            return self.file_label
        return self.title.split("·", 1)[1].strip() if "·" in self.title else self.title

    # ------------------------------------------------------------ validation
    def validate(self) -> None:
        if self.kind != KIND or self.schema_version != SCHEMA_VERSION:
            raise ValueError("kind/schema_version: ожидается generic/1")
        if not CODE_RE.fullmatch(self.code) or self.code in RESERVED_CODES:
            raise ValueError("code: латиница, цифры, _ и -, начинается с буквы (2–64 символа)")
        if not (1 <= len(self.title.strip()) <= 120):
            raise ValueError("title: 1–120 символов")
        if not (1 <= len(self.brand_name.strip()) <= 100):
            raise ValueError("brand_name: 1–100 символов")
        if not isinstance(self.source, dict) or set(self.source) - {"file_words", "exclude_words", "sheet", "header_row", "reader"}:
            raise ValueError("source: неизвестные ключи")
        for name in ("file_words", "exclude_words"):
            words = self.source.get(name, [])
            if not isinstance(words, list) or not all(isinstance(w, str) and w.strip() for w in words) or len(words) > 20:
                raise ValueError(f"source.{name}: список слов (до 20)")
        header_row = self.source.get("header_row")
        if header_row is not None and (not isinstance(header_row, int) or isinstance(header_row, bool) or header_row < 1):
            raise ValueError("source.header_row: целое число от 1")
        reader = self.source.get("reader", {"type": "table"})
        if not isinstance(reader, dict) or reader.get("type", "table") not in READERS or set(reader) - {"type", "delimiter", "encoding", "item_path"}:
            raise ValueError("source.reader: type table/csv/xml и необязательные delimiter, encoding, item_path")
        from .readers_text import validate_reader_settings
        validate_reader_settings(reader)
        R.validate_spec(self.parse)
        self._validate_match()
        price = self.price
        if set(price) - {"currency", "catalog_group_id", "rounding_step", "currency_field"}:
            raise ValueError("price: неизвестные ключи")
        if price.get("currency_field") is not None and price["currency_field"] not in self.parse["fields"]:
            raise ValueError("price.currency_field: такого поля нет в прайсе")
        if price.get("currency") not in CURRENCIES:
            raise ValueError(f"price.currency: одна из {list(CURRENCIES)}")
        if not isinstance(price.get("catalog_group_id"), int) or price["catalog_group_id"] < 1:
            raise ValueError("price.catalog_group_id: номер типа цены")
        if self._finite(price.get("rounding_step", "1"), "price.rounding_step") <= 0:
            raise ValueError("price.rounding_step: положительное число")
        fields = self.export.get("fields", []) if isinstance(self.export, dict) else None
        if fields is None or any(f not in EXPORT_FIELDS for f in fields) or "price" not in fields:
            raise ValueError(f"export.fields: из {list(EXPORT_FIELDS)}, цена обязательна (остатки пока не выгружаются)")
        for name in ("min_change_ratio", "jump_ratio", "row_count_change_ratio"):
            value = self._finite(getattr(self, name), name)
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if Decimal(self.jump_ratio) <= 1:
            raise ValueError("jump_ratio must be > 1")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.schedule_time):
            raise ValueError("schedule_time must be HH:MM")
        if self.kda_profiles_confirmed and not (self.kda_product_profile_id and self.kda_offer_profile_id):
            raise ValueError("confirmed KDA profiles need both profile ids")
        if self.columns is not None:
            self._validate_columns()
        self._validate_row_rules()

    def _validate_row_rules(self) -> None:
        rules = self.row_rules
        if rules is None:
            return
        fields = self.parse["fields"]
        if not isinstance(rules, dict) or set(rules) - {"flags", "zero_stock_field"}:
            raise ValueError("row_rules: ключи flags и zero_stock_field")
        flags = rules.get("flags", [])
        if not isinstance(flags, list) or len(flags) > MAX_FLAGS:
            raise ValueError(f"row_rules.flags: список до {MAX_FLAGS} правил")
        for item in flags:
            if not isinstance(item, dict) or set(item) != {"field", "equals", "reason", "action"}:
                raise ValueError("row_rules.flags: field, equals, reason, action")
            if item["field"] not in fields:
                raise ValueError(f"row_rules.flags: поля «{item['field']}» нет в прайсе")
            words = item["equals"]
            if not isinstance(words, list) or not words or not all(isinstance(w, str) and w.strip() for w in words):
                raise ValueError("row_rules.flags.equals: непустой список слов")
            if item["reason"] not in FLAG_REASONS or item["action"] not in FLAG_ACTIONS:
                raise ValueError(f"row_rules.flags: reason из {list(FLAG_REASONS)}, action из {list(FLAG_ACTIONS)}")
        stock = rules.get("zero_stock_field")
        if stock is not None and (stock not in fields or fields[stock].get("type") != "number"):
            raise ValueError("row_rules.zero_stock_field: числовое поле прайса")

    def _validate_match(self) -> None:
        match = self.match
        if not isinstance(match, dict) or set(match) - {"scope", "brand", "conditions", "control", "mode", "hint"}:
            raise ValueError("match: неизвестные ключи")
        if match.get("mode", "key") not in MATCH_MODES:
            raise ValueError(f"match.mode: одно из {list(MATCH_MODES)}")
        if match.get("mode") == "link" and match.get("brand") is None:
            raise ValueError("match.mode=link: подсказки и поиск идут только внутри бренда, нужен match.brand")
        hint = match.get("hint")
        if hint is not None:
            if not isinstance(hint, dict) or set(hint) - {"fields", "properties"}:
                raise ValueError("match.hint: ключи fields и properties")
            names = hint.get("fields", [])
            if not isinstance(names, list) or not names or len(names) > 4 or any(n not in self.parse["fields"] for n in names):
                raise ValueError("match.hint.fields: до 4 полей прайса")
            props = hint.get("properties", [])
            if not isinstance(props, list) or not props or len(props) > 4:
                raise ValueError("match.hint.properties: до 4 свойств Битрикса")
            for item in props:
                if not isinstance(item, dict) or set(item) - {"property_id", "property_code", "iblock"}:
                    raise ValueError("match.hint.properties: property_id, property_code, iblock")
                if not isinstance(item.get("property_id"), int) or item["property_id"] < 1 or item.get("iblock") not in (48, 80):
                    raise ValueError("match.hint.properties: номер свойства и инфоблок 48 или 80")
        if match.get("scope") not in SCOPES:
            raise ValueError(f"match.scope: один из {list(SCOPES)}")
        fields = self.parse["fields"]
        for item in match.get("conditions", []):
            if set(item) - {"field", "property_id", "property_code", "label", "iblock"}:
                raise ValueError("match.conditions: неизвестные ключи")
            if item.get("field") not in fields:
                raise ValueError(f"match.conditions: поле «{item.get('field')}» нет в прайсе")
            if not isinstance(item.get("property_id"), int) or item["property_id"] < 1:
                raise ValueError("match.conditions: нужен номер свойства Битрикса")
            if item.get("iblock") not in (48, 80):
                raise ValueError("match.conditions: инфоблок 48 или 80")
        if len(match.get("conditions", [])) > 4:
            raise ValueError("match.conditions: не больше 4 условий")
        brand = match.get("brand")
        if brand is not None and (not isinstance(brand.get("property_id"), int) or not str(brand.get("value") or "").strip()):
            raise ValueError("match.brand: нужны свойство и значение")
        control = match.get("control")
        if control is not None and (control.get("field") not in fields or not isinstance(control.get("property_id"), int)):
            raise ValueError("match.control: поле прайса и свойство Битрикса")

    def _validate_columns(self) -> None:
        order = self.columns.get("order") if isinstance(self.columns, dict) else None
        if not isinstance(order, list) or not order:
            raise ValueError("columns.order: список полей")
        seen = set()
        fields = self.parse["fields"]
        for item in order:
            key = item.get("key")
            if key not in fields or key in seen:
                raise ValueError(f"columns.order: поле «{key}» неизвестно или повторяется")
            if item.get("hidden") and key in (R.KEY_FIELD, R.PRICE_FIELD):
                raise ValueError(f"columns.order: поле «{key}» нужно для шаблона импорта, его нельзя скрыть")
            label = item.get("label", fields[key]["label"])
            if not isinstance(label, str) or not label.strip() or len(label) > 100:
                raise ValueError("columns.order: заголовок до 100 символов")
            seen.add(key)

    # ------------------------------------------------------------ columns for the report
    def report_columns(self) -> list[dict]:
        """Order and headers of the field columns in the report (the KDA file is fixed, V2 §2 step 3)."""
        fields = self.parse["fields"]
        if self.columns:
            return [{"key": i["key"], "label": i.get("label") or fields[i["key"]]["label"], "hidden": bool(i.get("hidden"))}
                    for i in self.columns["order"]]
        return [{"key": key, "label": item["label"], "hidden": False} for key, item in fields.items()]


def load_profile(config: dict) -> "GenericProfile | PriceProfile":
    """A config without ``kind`` is the KAMI profile (unchanged)."""
    if isinstance(config, dict) and config.get("kind") == KIND:
        return GenericProfile.from_dict(config)
    return PriceProfile.from_dict(config)


def is_generic(profile) -> bool:
    return isinstance(profile, GenericProfile)


def profile_code_from_title(title: str, taken: set[str]) -> str:
    """Latin code from a title: «JET · Металл» -> «jet-metall»; a free suffix is added on collision."""
    table = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя", ["a", "b", "v", "g", "d", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p",
                                                         "r", "s", "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))
    text = title.lower().replace("ё", "e")
    out = "".join(table.get(ch, ch) for ch in text)
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    if not out or not out[0].isalpha():
        out = "price-" + out if out else "price"
    out = out[:56].rstrip("-")
    if len(out) < 2:
        out = "price"
    candidate, n = out, 1
    while candidate in taken or candidate in RESERVED_CODES:
        n += 1
        candidate = f"{out}-{n}"
    return candidate


# --------------------------------------------------------------------------- ready-made JET profiles (V2 §3)

JET_BRAND_PROPERTY = {"property_id": 1140, "property_code": "BRAND", "value": "16857", "label": "Jet"}
JET_KEY = {"field": "article", "property_id": 1090, "property_code": "ARTNUMBER", "label": "ARTNUMBER", "iblock": 48}
JET_CONTROL = {"field": "article", "property_id": 1342, "property_code": "ARTIKUL_ITA_SPB", "iblock": 48}

JET_WOOD_RECIPE = {
    "schema": R.SCHEMA_ID, "sheet": {}, "header": {"search_rows": 40, "required": ["article", "name"]},
    "fields": {"article": {"headers": ["Артикул"], "label": "Артикул"},
               "name": {"headers": ["Наименование"], "label": "Наименование"},
               "price": {"headers": ["руб"], "label": "Цена, ₽"}},
}

JET_METAL_RECIPE = {
    "schema": R.SCHEMA_ID, "sheet": {"index": 1}, "header": {"search_rows": 40, "repeat": True, "required": ["article", "name"]},
    "fields": {"article": {"headers": ["Артикул"], "label": "Артикул"},
               "name": {"headers": ["Модель станка", "Модель станка, дополнительное оборудование"], "label": "Наименование"},
               "price": {"headers": ["руб"], "label": "Цена, ₽", "position_fallback": {"column": "M", "check": "number"}}},
    "rows": {"skip_sections": True, "skip_empty": True},
}


def jet_profiles() -> list[tuple[GenericProfile, dict | None]]:
    """«JET · Дерево» (recognised by its own headers) and «JET · Металл» (needs the recipe: six headers)."""
    common = dict(
        brand_name="JET",
        match={"scope": "product", "brand": dict(JET_BRAND_PROPERTY), "conditions": [dict(JET_KEY)], "control": dict(JET_CONTROL)},
        price={"currency": "RUB", "catalog_group_id": 1, "rounding_step": "1"},
        draft=True)
    wood = GenericProfile(code="jet-derevo", title="JET · Дерево", file_label="Дерево", parse=R.validate_spec(JET_WOOD_RECIPE),
                          source={"file_words": ["дерево", "деревообработка"], "exclude_words": ["металл"], "sheet": None,
                                  "header_row": None, "reader": {"type": "table"}}, **common)
    metal = GenericProfile(code="jet-metall", title="JET · Металл", file_label="Металл",
                           parse=R.validate_spec({**JET_WOOD_RECIPE, "fields": {**JET_WOOD_RECIPE["fields"],
                                                  "name": {"headers": ["Модель станка", "Модель станка, дополнительное оборудование"],
                                                           "label": "Наименование"}}}),
                           source={"file_words": ["металл", "металлообработка"], "exclude_words": ["дерево"], "sheet": None,
                                   "header_row": None, "reader": {"type": "table"}}, **common)
    return [(wood, None), (metal, JET_METAL_RECIPE)]


# --------------------------------------------------------------------------- ready-made Maihong profile (V2 §3, stage 3)

MAIHONG_BRAND_PROPERTY = {"property_id": 1140, "property_code": "BRAND", "value": "115757", "label": "Майхонг"}
# The site has no field with Maihong's code (УТ…, ЦБ-…): the code is linked to a card in SKU.  The hint looks for a model-like word
# of the row in ARTNUMBER (1090) and MODEL (1156) of the brand's cards.  Checked on the live site 17.12.2026.
MAIHONG_HINT = {"fields": ["name", "mfr"], "properties": [
    {"property_id": 1090, "property_code": "ARTNUMBER", "iblock": 48}, {"property_id": 1156, "property_code": "MODEL", "iblock": 48}]}

MAIHONG_RECIPE = {
    "schema": R.SCHEMA_ID, "sheet": {}, "header": {"levels": 2, "search_rows": 10, "required": ["article", "name"]},
    "fields": {
        "article": {"headers": ["Код"], "label": "Код"},
        "name": {"headers": ["Номенклатура"], "label": "Номенклатура"},
        "mfr": {"headers": ["Артикул"], "label": "Артикул", "optional": True},
        "purchase": {"headers": ["Статус закупа"], "label": "Статус закупа", "optional": True},
        "price": {"headers": ["Цена продажи"], "label": "Цена"},
        "currency": {"headers": ["Валюта цены"], "label": "Валюта"},
        # «Склад → Доступно» is the only free stock; «В пути» and «Производство» are shown apart and never added to it.
        "wh_total": {"headers": ["Всего"], "group": ["Склад"], "type": "number", "label": "Склад: всего"},
        "wh_reserved": {"headers": ["В резерве"], "group": ["Склад"], "type": "number", "label": "Склад: в резерве"},
        "wh_free": {"headers": ["Доступно"], "group": ["Склад"], "type": "number", "label": "Склад: доступно"},
        "transit_free": {"headers": ["Доступно"], "group": ["В пути"], "type": "number", "label": "В пути: доступно"},
        "prod_free": {"headers": ["Доступно"], "group": ["Производство"], "type": "number", "label": "Производство: доступно"},
    },
    "rows": {"skip_sections": True, "skip_empty": True},
}

MAIHONG_ROW_RULES = {
    "flags": [
        {"field": "mfr", "equals": ["В ремонте"], "reason": "IN_REPAIR", "action": "review"},
        {"field": "purchase", "equals": ["Для ремонта"], "reason": "IN_REPAIR", "action": "review"},
        {"field": "mfr", "equals": ["Акция"], "reason": "PROMO", "action": "warn"},
    ],
    "zero_stock_field": "wh_free",
}


def maihong_profiles() -> list[tuple[GenericProfile, dict | None]]:
    """«Майхонг · Прайс и остатки»: two-level header, RUB and CNY in one file, links «код → карточка» kept in SKU."""
    profile = GenericProfile(
        code="maihong", title="Майхонг · Прайс и остатки", brand_name="Майхонг", file_label="Прайс_и_остатки",
        parse=R.validate_spec(MAIHONG_RECIPE),
        source={"file_words": ["дилеры", "остатки"], "exclude_words": [], "sheet": None, "header_row": None, "reader": {"type": "table"}},
        match={"scope": "product", "brand": dict(MAIHONG_BRAND_PROPERTY), "conditions": [], "control": None, "mode": "link",
               "hint": json.loads(json.dumps(MAIHONG_HINT))},
        price={"currency": "RUB", "catalog_group_id": 1, "rounding_step": "1", "currency_field": "currency"},
        row_rules=json.loads(json.dumps(MAIHONG_ROW_RULES)), draft=True)
    return [(profile, None)]
