"""Official Bank of Russia (CBR) exchange rates for price conversion.

Rules (ТЗ V5 §9.3):
* only the official endpoint, one request per currency per run;
* the request is made for the run date (Europe/Moscow);
* the ``Date`` in the answer is the date the rate was *set*.  On Mondays and
  after holidays it is earlier than the run date; that is the rate in force.
  A ``Date`` later than the run date is refused;
* no rate -> no conversion; a rate of another date is never substituted.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Callable
from zoneinfo import ZoneInfo

from lxml import etree

CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CBR_HOST = "www.cbr.ru"
MOSCOW = ZoneInfo("Europe/Moscow")
MAX_RESPONSE_BYTES = 256 * 1024


class FxError(RuntimeError):
    """Rate is unavailable or failed validation; the batch must be blocked."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class FxRate:
    currency: str
    nominal: int
    value: Decimal
    rate_date: date
    requested_for: date
    fetched_at: datetime
    response_sha256: str
    source_url: str

    @property
    def per_unit(self) -> Decimal:
        return self.value / Decimal(self.nominal)

    def as_dict(self) -> dict:
        return {"currency": self.currency, "nominal": self.nominal, "value": str(self.value),
                "rate_date": self.rate_date.isoformat(), "requested_for": self.requested_for.isoformat(),
                "fetched_at": self.fetched_at.isoformat(), "response_sha256": self.response_sha256,
                "source_url": self.source_url}

    @classmethod
    def from_dict(cls, data: dict) -> "FxRate":
        return cls(str(data["currency"]), int(data["nominal"]), Decimal(str(data["value"])),
                   date.fromisoformat(data["rate_date"]), date.fromisoformat(data["requested_for"]),
                   datetime.fromisoformat(data["fetched_at"]), str(data["response_sha256"]),
                   str(data.get("source_url", "")))


def moscow_today(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(MOSCOW).date()


def cbr_url(run_date: date) -> str:
    return f"{CBR_DAILY_URL}?date_req={run_date:%d/%m/%Y}"


def _decimal(text: str, field: str) -> Decimal:
    try:
        value = Decimal(str(text).strip().replace(" ", "").replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError) as error:
        raise FxError("CBR_BAD_NUMBER", field) from error
    if not value.is_finite() or value <= 0:
        raise FxError("CBR_BAD_NUMBER", field)
    return value


def parse_cbr_daily(body: bytes, currency: str, run_date: date, *, fetched_at: datetime | None = None,
                    source_url: str = "") -> FxRate:
    """Parse one currency from an ``XML_daily.asp`` answer and validate its date."""
    if not body or len(body) > MAX_RESPONSE_BYTES:
        raise FxError("CBR_BAD_RESPONSE", "empty or oversized answer")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, load_dtd=False)
    try:
        root = etree.fromstring(body, parser)
    except etree.XMLSyntaxError as error:
        raise FxError("CBR_BAD_RESPONSE", "not XML") from error
    if root.tag != "ValCurs":
        raise FxError("CBR_BAD_RESPONSE", "no ValCurs")
    try:
        rate_date = datetime.strptime(root.get("Date", ""), "%d.%m.%Y").date()
    except ValueError as error:
        raise FxError("CBR_BAD_DATE", root.get("Date", "")) from error
    if rate_date > run_date:
        raise FxError("CBR_DATE_AFTER_RUN", f"{rate_date} > {run_date}")
    code = currency.upper()
    matches = [node for node in root.findall("Valute") if (node.findtext("CharCode") or "").strip().upper() == code]
    if len(matches) != 1:
        raise FxError("CBR_CURRENCY_MISSING", code)
    node = matches[0]
    nominal = _decimal(node.findtext("Nominal") or "", "Nominal")
    if nominal != nominal.to_integral_value():
        raise FxError("CBR_BAD_NUMBER", "Nominal")
    value = _decimal(node.findtext("Value") or "", "Value")
    return FxRate(code, int(nominal), value, rate_date, run_date,
                  fetched_at or datetime.now(timezone.utc), hashlib.sha256(body).hexdigest(), source_url)


Transport = Callable[[str], bytes]


class CbrRateProvider:
    """Fetches each currency at most once per provider (= once per run)."""

    def __init__(self, transport: Transport, run_date: date):
        self.transport = transport
        self.run_date = run_date
        self.requests = 0
        self._cache: dict[str, FxRate] = {}
        self._body: bytes | None = None

    def rate(self, currency: str) -> FxRate:
        code = currency.upper()
        if code == "RUB":
            raise FxError("CBR_RUB_NOT_CONVERTED", "RUB is not converted")
        if code in self._cache:
            return self._cache[code]
        url = cbr_url(self.run_date)
        if self._body is None:
            self.requests += 1
            try:
                self._body = self.transport(url)
            except FxError:
                raise
            except Exception as error:  # network, TLS, HTTP status
                raise FxError("CBR_UNAVAILABLE", type(error).__name__) from error
        rate = parse_cbr_daily(self._body, code, self.run_date, source_url=url)
        self._cache[code] = rate
        return rate


def convert(amount: Decimal, rate: FxRate) -> Decimal:
    """Exact converted amount, not rounded."""
    return amount * rate.value / Decimal(rate.nominal)


def round_price(amount: Decimal, step: Decimal) -> Decimal:
    """ROUND_HALF_UP to ``step`` (1 = whole rubles, 0.01 = kopecks, 10 = tens)."""
    if step <= 0:
        raise ValueError("rounding step must be positive")
    return ((amount / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step).quantize(
        step if step < 1 else Decimal("1"))
