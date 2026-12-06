"""Text, name, country and date normalization shared by adapters and identity resolution."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Optional

_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+")
# Studbook/country suffixes appended to horse names, e.g. "Quintus (GER)" or "Quintus 'GER'".
_HORSE_SUFFIX = re.compile(r"\s*[\(\[']\s*[A-Z]{2,3}\s*[\)\]']\s*$")

# Common two-letter / alternate codes mapped to the three-letter codes used in show jumping results.
COUNTRY_ALIASES = {
    "GB": "GBR", "UK": "GBR", "ENG": "GBR", "DE": "GER", "DEU": "GER", "FR": "FRA", "NL": "NED",
    "NLD": "NED", "BE": "BEL", "CH": "SUI", "CHE": "SUI", "US": "USA", "IE": "IRL", "SE": "SWE",
    "IT": "ITA", "ES": "ESP", "SA": "KSA", "SAU": "KSA", "AE": "UAE", "ARE": "UAE", "QA": "QAT",
    "BR": "BRA", "MX": "MEX", "CA": "CAN", "AT": "AUT", "PT": "POR", "PRT": "POR", "EG": "EGY",
    "JO": "JOR", "KW": "KUW", "KWT": "KUW", "AU": "AUS", "NZ": "NZL", "JP": "JPN", "CN": "CHN",
    "PL": "POL", "CZ": "CZE", "DK": "DEN", "DNK": "DEN", "NO": "NOR", "FI": "FIN", "LB": "LIB",
    "LBN": "LIB", "MA": "MAR", "SY": "SYR",
}

COUNTRY_NAMES = {
    "germany": "GER", "france": "FRA", "netherlands": "NED", "belgium": "BEL", "switzerland": "SUI",
    "united states": "USA", "usa": "USA", "great britain": "GBR", "united kingdom": "GBR",
    "ireland": "IRL", "sweden": "SWE", "italy": "ITA", "spain": "ESP", "saudi arabia": "KSA",
    "united arab emirates": "UAE", "uae": "UAE", "qatar": "QAT", "brazil": "BRA", "mexico": "MEX",
    "canada": "CAN", "austria": "AUT", "portugal": "POR", "egypt": "EGY", "jordan": "JOR",
    "kuwait": "KUW", "australia": "AUS", "japan": "JPN", "china": "CHN", "poland": "POL",
    "denmark": "DEN", "norway": "NOR", "lebanon": "LIB", "morocco": "MAR", "syria": "SYR",
}


def strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalize_text(text: Optional[str]) -> str:
    """Lowercase, accent-free, punctuation-free, single-spaced text for comparisons."""
    if not text:
        return ""
    text = strip_accents(text).lower()
    text = _PUNCT.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def normalize_person_name(name: Optional[str]) -> str:
    """Normalize a rider name; "Last, First" becomes "first last"."""
    if not name:
        return ""
    name = name.strip()
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
        if first and last:
            name = f"{first} {last}"
    return normalize_text(name)


def normalize_horse_name(name: Optional[str]) -> str:
    if not name:
        return ""
    return normalize_text(_HORSE_SUFFIX.sub("", name.strip()))


def display_person_name(name: str) -> str:
    """Presentable "First Last" form of a possibly "LAST, First" name."""
    name = _SPACES.sub(" ", name.strip())
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
        if first and last:
            name = f"{first} {last}"
    if name.islower():
        name = name.upper()
    # Results lists often print surnames in capitals ("MOREAU, Clara").
    return " ".join(
        "-".join(p.capitalize() if p.isupper() and len(p) > 1 else p for p in word.split("-"))
        for word in name.split(" ")
    )


def display_horse_name(name: str) -> str:
    return _SPACES.sub(" ", _HORSE_SUFFIX.sub("", name.strip()))


def token_sort_key(normalized: str) -> str:
    return " ".join(sorted(normalized.split()))


def normalize_country(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    raw = value.strip()
    upper = strip_accents(raw).upper()
    if upper in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[upper]
    if len(upper) == 3 and upper.isalpha():
        return upper
    return COUNTRY_NAMES.get(normalize_text(raw))


_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y")


def parse_date(value) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if "T" in text:
        text = text.split("T", 1)[0]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_int(value) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def parse_float(value) -> Optional[float]:
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).strip().replace(",", "."))
    except ValueError:
        return None
