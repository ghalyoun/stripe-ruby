"""Prize-money parsing and conversion into the configured base currency."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional, Tuple

# ISO 4217 minor-unit exponents for currencies that are not the usual 2.
MINOR_EXPONENT = {"JPY": 0, "KRW": 0, "KWD": 3, "BHD": 3, "JOD": 3, "OMR": 3}

KNOWN_CURRENCIES = {
    "EUR", "USD", "GBP", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK", "SAR", "AED", "QAR", "KWD",
    "BHD", "JOD", "OMR", "EGP", "MAD", "CAD", "MXN", "BRL", "AUD", "NZD", "JPY", "CNY", "HKD",
    "KRW", "TRY",
}

SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP", "CHF": "CHF", "SR": "SAR", "SAR": "SAR"}

_AMOUNT = re.compile(r"-?\d[\d\s.,']*")


class CurrencyError(ValueError):
    pass


def exponent(currency: str) -> int:
    return MINOR_EXPONENT.get(currency, 2)


def to_minor(amount: Decimal, currency: str) -> int:
    scale = Decimal(10) ** exponent(currency)
    return int((amount * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def from_minor(minor: int, currency: str) -> Decimal:
    return Decimal(minor).scaleb(-exponent(currency))


def parse_amount(text) -> Optional[Decimal]:
    """Parse "12,500.00", "12.500,00", "12 500" or "12'500" into a Decimal."""
    if text is None:
        return None
    if isinstance(text, (int, float, Decimal)):
        return Decimal(str(text))
    match = _AMOUNT.search(str(text))
    if not match:
        return None
    raw = re.sub(r"[\s']", "", match.group(0))
    if "," in raw and "." in raw:
        # Whichever separator comes last is the decimal separator.
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        head, _, tail = raw.rpartition(",")
        raw = raw.replace(",", "") if len(tail) == 3 else head.replace(",", "") + "." + tail
    elif raw.count(".") > 1 or (raw.count(".") == 1 and len(raw.rpartition(".")[2]) == 3 and len(raw) > 4):
        raw = raw.replace(".", "")
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def parse_money(text, default_currency: Optional[str] = None) -> Tuple[Optional[Decimal], Optional[str]]:
    """Split a value like "€ 12.500" or "12500 SAR" into (amount, currency)."""
    if text is None or str(text).strip() == "":
        return None, default_currency
    s = str(text).strip()
    currency = None
    for token in re.findall(r"[A-Z]{3}", s.upper()):
        if token in KNOWN_CURRENCIES:
            currency = token
            break
    if currency is None:
        for symbol, code in SYMBOLS.items():
            if symbol in s:
                currency = code
                break
    return parse_amount(s), (currency or default_currency)


@dataclass
class Conversion:
    base_minor: int
    rate: Decimal
    rate_date: date


class FxTable:
    """Looks up rates stored as "units of currency per 1 base unit" on or before a date."""

    def __init__(self, conn: sqlite3.Connection, base_currency: str, max_staleness_days: int):
        self.conn = conn
        self.base = base_currency
        self.max_staleness = timedelta(days=max_staleness_days)

    def rate_for(self, currency: str, on: date) -> Tuple[Decimal, date]:
        if currency == self.base:
            return Decimal(1), on
        row = self.conn.execute(
            "SELECT units_per_base, rate_date FROM fx_rates"
            " WHERE currency = ? AND base_currency = ? AND rate_date <= ?"
            " ORDER BY rate_date DESC LIMIT 1",
            (currency, self.base, on.isoformat()),
        ).fetchone()
        if row is None:
            raise CurrencyError(f"no {currency}->{self.base} rate on or before {on}")
        rate_date = date.fromisoformat(row["rate_date"])
        if on - rate_date > self.max_staleness:
            raise CurrencyError(f"latest {currency} rate ({rate_date}) is too stale for {on}")
        return Decimal(row["units_per_base"]), rate_date

    def convert(self, minor: int, currency: str, on: date) -> Conversion:
        rate, rate_date = self.rate_for(currency, on)
        base_amount = from_minor(minor, currency) / rate
        return Conversion(to_minor(base_amount, self.base), rate, rate_date)


def store_rate(conn: sqlite3.Connection, currency: str, on: date, units_per_base: Decimal, base: str, source_id=None) -> None:
    if units_per_base <= 0:
        raise CurrencyError(f"non-positive rate for {currency} on {on}")
    conn.execute(
        "INSERT INTO fx_rates(currency, rate_date, units_per_base, base_currency, source_id) VALUES (?,?,?,?,?)"
        " ON CONFLICT(currency, rate_date, base_currency) DO UPDATE SET units_per_base = excluded.units_per_base,"
        " source_id = excluded.source_id",
        (currency, on.isoformat(), str(units_per_base), base, source_id),
    )
