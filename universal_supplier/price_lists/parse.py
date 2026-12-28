"""Price-list rows -> per-article records (ТЗ V5 §8, §9.1).

Deterministic.  No fuzzy matching: a header is used only on an exact match
after normalization.  Ambiguity blocks the batch instead of picking a column.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .profile import PriceProfile, normalize_header, normalize_sheet_name, REQUIRED_FIELDS
from .workbook import SheetData

# price states
VALID = "VALID"
NO_PRICE = "NO_PRICE"
ZERO_PRICE = "ZERO_PRICE"
AMBIGUOUS = "AMBIGUOUS_PRICE_FORMAT"
INVALID = "INVALID_PRICE"
PRICE_ERRORS = {AMBIGUOUS, INVALID}
# one article stands on rows of different machines: no price may be taken from any of them
DIFFERENT_MODELS = "DUPLICATE_DIFFERENT_MODELS"
MODEL_BY_CARD = "DUPLICATE_MODEL_BY_CARD"        # several machines share the article, the site card names one of them
SEVERAL_ARTICLES = "SEVERAL_ARTICLES"            # one machine is printed under several articles: «МК 490590 / МС 506225»
HIDDEN_PRICE_IGNORED = "HIDDEN_PRICE_IGNORED"  # a hidden row has another price; the visible row decides


class BatchBlocked(ValueError):
    """Structure problem: the KDA file must not be produced (BLOCK_BATCH)."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class ParsedPrice:
    state: str
    value: Decimal | None = None
    raw: str = ""


@dataclass(frozen=True)
class ParsedQty:
    value: int | None
    error: str = ""
    raw: str = ""


@dataclass
class PriceRow:
    sheet: str
    row: int
    hidden: bool
    article: str  # display form, spaces normalized
    key: str
    name: str
    price: ParsedPrice
    reserve: ParsedQty
    kimry: ParsedQty
    keys: tuple[str, ...] = ()  # every article of the cell; ``key`` is the first of them

    def __post_init__(self):
        self.keys = self.keys or (self.key,)


@dataclass
class RowError:
    sheet: str
    row: int
    hidden: bool
    code: str
    raw_article: str
    detail: str = ""


def deciding_rows(rows: list[PriceRow]) -> list[PriceRow]:
    """The rows that may give the price: the visible ones, and the hidden ones only when nothing else is there (ADR-039)."""
    return [row for row in rows if not row.hidden] or rows


@dataclass
class ArticleRecord:
    key: str
    article: str
    name: str
    rows: list[PriceRow]
    price_state: str
    price: Decimal | None
    price_row: PriceRow | None
    reserve: int | None
    kimry: int | None
    warnings: list[str] = field(default_factory=list)
    keys: tuple[str, ...] = ()  # every article of the machine; ``key`` is the first of them

    def __post_init__(self):
        self.keys = self.keys or (self.key,)

    @property
    def hidden_only(self) -> bool:
        return all(row.hidden for row in self.rows)

    @property
    def price_rows(self) -> list[PriceRow]:
        return deciding_rows(self.rows)

    @property
    def total(self) -> int | None:
        if self.reserve is None or self.kimry is None:
            return None
        return self.reserve + self.kimry


@dataclass
class ParseResult:
    records: list[ArticleRecord]
    rows: list[PriceRow]
    errors: list[RowError]
    sheets: dict  # sheet name -> counters
    skipped_sheets: list[str]
    columns: dict  # sheet -> {field: "B (header)"}


def article_key(value: str) -> str:
    return re.sub(r"\s+", "", str(value)).upper().replace("Ё", "Е")


def split_articles(raw: str, pattern: str | re.Pattern) -> tuple[str, ...]:
    """The articles of one cell: «МК 490590 / МС 506225» -> (МК 490590, МС 506225).  () when any part is not an article.

    A part without letters takes the prefix of the article before it, if it has as many digits: «МС 347186, 517028».
    """
    result: list[str] = []
    for part in re.split(r"[/\\,;\r\n]+", str(raw)):
        text = re.sub(r"\s+", " ", part).strip()
        if result and re.fullmatch(r"\d+", text):
            letters, digits = re.fullmatch(r"(\D*)(.*)", result[-1]).groups()
            if len(digits) == len(text):
                text = letters + text
        if not re.fullmatch(pattern, text):
            return ()
        if article_key(text) not in map(article_key, result):
            result.append(text)
    return tuple(result)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).replace(" ", " ").replace(" ", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def _is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def parse_price(value, phrases: tuple[str, ...]) -> ParsedPrice:
    raw = _text(value)
    if _is_empty(value):
        return ParsedPrice(NO_PRICE, None, "")
    if isinstance(value, bool):
        return ParsedPrice(INVALID, None, raw)
    if isinstance(value, (int, float)):
        number = Decimal(str(value))
    else:
        text = re.sub(r"\s+", " ", raw).strip()
        if text.lower().replace("ё", "е") in phrases:
            return ParsedPrice(NO_PRICE, None, raw)
        compact = text.replace(" ", "")
        if re.fullmatch(r"\d+[.,]\d{3,}", compact):
            return ParsedPrice(AMBIGUOUS, None, raw)
        grouped = re.fullmatch(r"\d{1,3}(?: \d{3})+(?:[.,]\d{1,2})?", text)
        plain = re.fullmatch(r"-?\d+(?:[.,]\d{1,2})?", compact)
        if not (grouped or plain):
            return ParsedPrice(INVALID, None, raw)
        try:
            number = Decimal(compact.replace(",", "."))
        except InvalidOperation:
            return ParsedPrice(INVALID, None, raw)
    if not number.is_finite() or number < 0:
        return ParsedPrice(INVALID, None, raw)
    if number == 0:
        return ParsedPrice(ZERO_PRICE, None, raw)
    if number >= Decimal("10000000000"):
        return ParsedPrice(INVALID, None, raw)
    return ParsedPrice(VALID, number, raw)


def parse_qty(value) -> ParsedQty:
    raw = _text(value)
    if _is_empty(value):
        return ParsedQty(None, "", "")
    if isinstance(value, bool):
        return ParsedQty(None, "QTY_INVALID", raw)
    if isinstance(value, (int, float)):
        number = Decimal(str(value))
    else:
        if not re.fullmatch(r"-?\d+", raw.replace(" ", "")):
            return ParsedQty(None, "QTY_INVALID", raw)
        number = Decimal(raw.replace(" ", ""))
    if number < 0:
        return ParsedQty(None, "QTY_NEGATIVE", raw)
    if number != number.to_integral_value():
        return ParsedQty(None, "QTY_FRACTIONAL", raw)
    return ParsedQty(int(number), "", raw)


def _letter(index: int) -> str:
    from openpyxl.utils import get_column_letter
    return get_column_letter(index + 1)


def find_columns(sheet: SheetData, profile: PriceProfile) -> tuple[int, dict]:
    """Return (header row number, field -> column index).  Raises BatchBlocked."""
    best_problem = None
    for row in sheet.rows[: profile.header_search_rows]:
        headers = [normalize_header(value) for value in row.values]
        found: dict[str, list[int]] = {name: [] for name in REQUIRED_FIELDS}
        for index, header in enumerate(headers):
            for name in REQUIRED_FIELDS:
                if header and header in profile.headers[name]:
                    found[name].append(index)
        present = [name for name in REQUIRED_FIELDS if found[name]]
        if len(present) < len(REQUIRED_FIELDS):
            if len(present) >= 3 and best_problem is None:
                missing = [name for name in REQUIRED_FIELDS if not found[name]]
                best_problem = ("REQUIRED_COLUMN_MISSING", f"{sheet.name}, строка {row.number}: нет {missing}")
            continue
        duplicates = {name: [_letter(i) for i in idx] for name, idx in found.items() if len(idx) > 1}
        if duplicates:
            raise BatchBlocked("COLUMN_AMBIGUOUS", f"{sheet.name}, строка {row.number}: {duplicates}")
        conflicting = [(_letter(i), h) for i, h in enumerate(headers) if h in profile.conflicting_price_headers]
        if conflicting:
            raise BatchBlocked("PRICE_CURRENCY_AMBIGUOUS",
                               f"{sheet.name}: рядом с ценой есть {conflicting}; нужно правило профиля")
        return row.number, {name: found[name][0] for name in REQUIRED_FIELDS}
    code, detail = best_problem or ("HEADER_ROW_NOT_FOUND", sheet.name)
    raise BatchBlocked(code, detail)


def _cell(values: tuple, index: int):
    return values[index] if index < len(values) else None


def _article_error(raw: str) -> str:
    if re.search(r"[/\\,;\n]", raw) or len(re.findall(r"[А-ЯЁA-Z]{1,3}\s*\d{4,}", raw.upper())) > 1:
        return "ARTICLE_COMPOSITE"
    if re.fullmatch(r"\d+", raw.replace(" ", "")):
        return "ARTICLE_NO_PREFIX"
    return "ARTICLE_FORMAT"


def parse_sheets(sheets: list[SheetData], all_names: list[str], profile: PriceProfile) -> ParseResult:
    by_name = {normalize_sheet_name(sheet.name): sheet for sheet in sheets}
    missing = [name for name in profile.sheets if name not in by_name]
    if missing:
        raise BatchBlocked("SHEET_MISSING", ", ".join(missing))
    duplicates = [name for name in profile.sheets
                  if sum(1 for raw in all_names if normalize_sheet_name(raw) == name) > 1]
    if duplicates:
        raise BatchBlocked("SHEET_AMBIGUOUS", ", ".join(duplicates))
    pattern = re.compile(profile.article_pattern)
    rows: list[PriceRow] = []
    errors: list[RowError] = []
    counters: dict[str, dict] = {}
    columns: dict[str, dict] = {}
    for wanted in profile.sheets:
        sheet = by_name[wanted]
        header_row, cols = find_columns(sheet, profile)
        columns[sheet.name] = {name: f"{_letter(index)}" for name, index in cols.items()}
        counter = counters.setdefault(sheet.name, {"rows": 0, "products": 0, "hidden_products": 0,
                                                   "group_rows": 0, "errors": 0, "header_row": header_row})
        for row in sheet.rows:
            if row.number <= header_row:
                continue
            values = row.values
            raw_article = _text(_cell(values, cols["article"]))
            data_cells = [_cell(values, cols[name]) for name in ("price", "reserve", "kimry")]
            has_data = any(not _is_empty(value) for value in data_cells)
            if not raw_article and not has_data:
                continue
            counter["rows"] += 1
            display = re.sub(r"\s+", " ", raw_article).strip()
            articles = (display,) if pattern.fullmatch(display) else split_articles(raw_article, pattern)
            if not articles:
                if not has_data:
                    counter["group_rows"] += 1
                    continue
                code = "ARTICLE_MISSING" if not raw_article else _article_error(raw_article)
                errors.append(RowError(sheet.name, row.number, row.hidden, code, raw_article))
                counter["errors"] += 1
                continue
            counter["products"] += 1
            counter["hidden_products"] += int(row.hidden)
            price = parse_price(_cell(values, cols["price"]), profile.no_price_phrases)
            reserve = parse_qty(_cell(values, cols["reserve"]))
            kimry = parse_qty(_cell(values, cols["kimry"]))
            keys = tuple(map(article_key, articles))
            item = PriceRow(sheet.name, row.number, row.hidden, " / ".join(articles), keys[0],
                            _text(_cell(values, cols["name"])), price, reserve, kimry, keys)
            rows.append(item)
            for code in (price.state if price.state in PRICE_ERRORS else "", reserve.error, kimry.error):
                if code:
                    detail = price.raw if code in PRICE_ERRORS else (reserve.raw if code == reserve.error else kimry.raw)
                    errors.append(RowError(sheet.name, row.number, row.hidden, code, display, detail))
                    counter["errors"] += 1
    skipped = [name for name in all_names if normalize_sheet_name(name) not in profile.sheets]
    return ParseResult(group_records(rows, profile), rows, errors, counters, skipped, columns)


# Cyrillic letters that are typed instead of the same-looking Latin ones inside a model.
_LOOKALIKES = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")
_CYRILLIC = re.compile(r"[А-ЯЁ]")


def _model_words(name: str) -> list[str]:
    """The words of the model a name holds: «PBC 135-3200-6VL гидравлический пресс» -> [PBC, 13532006VL].

    The model is the first run of words with a Latin letter or a digit; the Russian description and everything in
    brackets (brand, analogue, date) do not belong to it, so two descriptions of one machine stay one machine.
    """
    model = []
    for word in re.sub(r"\([^)]*\)?", " ", (name or "").upper()).split():
        folded = word.translate(_LOOKALIKES) if re.search(r"[A-Z0-9]", word) else word
        if _CYRILLIC.search(folded):
            if model:
                break
            continue
        model.append(re.sub(r"[^A-Z0-9]", "", folded))
    return model


def model_of(name: str) -> str:
    """The model a row names: «PBC 135-3200-6VL гидравлический пресс» -> «PBC13532006VL».  '' when it cannot be told."""
    return "".join(_model_words(name))


def names_model(card_name: str, model: str) -> bool:
    """The site card is exactly this machine: «Пресс SMD PBC-135/3200-6VL (DELEM DA-58Tx)» names PBC13532006VL.

    Leading words without a digit may be the brand, which the price list leaves out.  Nothing else may be missing or
    extra: «KD700ZL PRO» is not KD700ZL.
    """
    words = _model_words(card_name)
    while model and words:
        if "".join(words) == model:
            return True
        if any(ch.isdigit() for ch in words[0]):
            return False
        words = words[1:]
    return False


def _agree(values: list[ParsedQty]) -> tuple[int | None, bool]:
    known = {item.value for item in values if item.value is not None and not item.error}
    if len(known) == 1:
        return known.pop(), False
    return None, len(known) > 1


def _machines(rows: list[PriceRow]) -> list[list[PriceRow]]:
    """Rows that share an article stand together, also through a row that prints both articles."""
    groups: list[tuple[set[str], list[PriceRow]]] = []
    for row in rows:
        keys, items = set(row.keys), [row]
        apart = []
        for group in groups:
            if group[0] & keys:
                keys |= group[0]
                items = group[1] + items
            else:
                apart.append(group)
        groups = [*apart, (keys, items)]
    return [items for _, items in groups]


def group_records(rows: list[PriceRow], profile: PriceProfile) -> list[ArticleRecord]:
    return build_records(_machines(rows), profile)


def build_records(groups: list[list[PriceRow]], profile: PriceProfile) -> list[ArticleRecord]:
    """One record per group of rows."""
    order = {name: position for position, name in enumerate(profile.sheets)}
    records = []
    for items in groups:
        items = sorted(items, key=lambda r: (order.get(normalize_sheet_name(r.sheet), 99), r.row))
        keys = tuple(dict.fromkeys(key for row in items for key in row.keys))
        deciding = deciding_rows(items)
        valid = [row for row in deciding if row.price.state == VALID]
        warnings: list[str] = []
        if valid:
            best = max(valid, key=lambda r: (r.price.value, -order.get(normalize_sheet_name(r.sheet), 99), -r.row))
            state, price, source = VALID, best.price.value, best
        else:
            states = {row.price.state for row in deciding}
            state = next(s for s in (INVALID, AMBIGUOUS, ZERO_PRICE, NO_PRICE) if s in states)
            price, source = None, None
        reserve, reserve_conflict = _agree([row.reserve for row in items])
        kimry, kimry_conflict = _agree([row.kimry for row in items])
        if len(items) > 1:
            warnings.append("DUPLICATE_ARTICLE")
            prices = {row.price.value for row in valid}
            if len(prices) > 1:
                warnings.append("DUPLICATE_PRICE_MAX_TAKEN")
            if len(deciding) < len(items) and any(row.hidden and row.price.state == VALID and row.price.value != price for row in items):
                warnings.append(HIDDEN_PRICE_IGNORED)
            if len({model for row in items if (model := model_of(row.name))}) > 1:
                warnings.append(DIFFERENT_MODELS)
        if reserve_conflict or kimry_conflict:
            warnings.append("DUPLICATE_STOCK_CONFLICT")
        if state == ZERO_PRICE:
            warnings.append("ZERO_PRICE")
        if any(row.hidden for row in items):
            warnings.append("HIDDEN_ROW")
        if len(keys) > 1:
            warnings.append(SEVERAL_ARTICLES)
        name_row = source or deciding[0]
        records.append(ArticleRecord(keys[0], name_row.article, name_row.name, items, state, price, source,
                                     reserve, kimry, warnings, keys))
    records.sort(key=lambda r: (order.get(normalize_sheet_name(r.rows[0].sheet), 99), r.rows[0].row))
    return records
