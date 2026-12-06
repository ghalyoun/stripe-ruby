"""Competition result validation.

Each rule yields Issues. Any `error` rejects the record; `warning`s let it through
flagged, so they show up in data quality reports without blocking rankings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import List, Optional

from . import normalize as N
from .adapters.base import ResultRecord
from .currency import KNOWN_CURRENCIES, parse_money

STATUSES = {
    "placed": "placed", "": "placed", "ok": "placed", "completed": "completed", "clear": "completed",
    "el": "eliminated", "elim": "eliminated", "eliminated": "eliminated", "e": "eliminated",
    "ret": "retired", "r": "retired", "retired": "retired",
    "wd": "withdrawn", "withdrawn": "withdrawn", "ns": "withdrawn", "dns": "withdrawn", "did not start": "withdrawn",
    "dq": "disqualified", "dsq": "disqualified", "disqualified": "disqualified",
}
NON_FINISHING = {"eliminated", "retired", "withdrawn", "disqualified"}
SHOW_JUMPING = {"show_jumping", "showjumping", "jumping", "sj", "s", "show jumping"}


@dataclass
class Issue:
    rule: str
    severity: str  # "warning" | "error"
    message: str


@dataclass
class ParsedResult:
    """A ResultRecord after parsing, ready to be written."""

    record: ResultRecord
    competition_start: Optional[date]
    competition_end: Optional[date]
    class_date: Optional[date]
    rank: Optional[int]
    status: str
    faults: Optional[float]
    time_seconds: Optional[float]
    prize: Decimal
    currency: Optional[str]
    class_prize_total: Optional[Decimal]
    class_height_cm: Optional[int]
    rider_country: Optional[str]
    venue_country: Optional[str]
    issues: List[Issue]

    @property
    def has_errors(self) -> bool:
        return any(i.severity == "error" for i in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(i.severity == "warning" for i in self.issues)


@dataclass
class ValidationConfig:
    max_event_days: int = 14
    max_prize_single_result: Decimal = Decimal("5000000")
    default_currency: Optional[str] = None
    future_tolerance_days: int = 1


def validate(record: ResultRecord, cfg: ValidationConfig, today: Optional[date] = None) -> ParsedResult:
    today = today or date.today()
    issues: List[Issue] = []

    def err(rule, msg):
        issues.append(Issue(rule, "error", msg))

    def warn(rule, msg):
        issues.append(Issue(rule, "warning", msg))

    for fld in ("competition_name", "class_name", "rider_name", "horse_name"):
        if not str(getattr(record, fld) or "").strip():
            err("required_field", f"{fld} is missing")

    discipline = N.normalize_text(record.discipline or "show_jumping").replace(" ", "_")
    if discipline not in SHOW_JUMPING and discipline.replace("_", " ") not in SHOW_JUMPING:
        err("discipline", f"discipline '{record.discipline}' is not show jumping")

    start = N.parse_date(record.competition_start)
    end = N.parse_date(record.competition_end) or start
    class_date = N.parse_date(record.class_date) or start
    if start is None:
        err("date_format", f"unparseable competition start date '{record.competition_start}'")
    if record.class_date not in (None, "") and N.parse_date(record.class_date) is None:
        err("date_format", f"unparseable class date '{record.class_date}'")
    if start and end:
        if end < start:
            err("date_range", f"competition ends ({end}) before it starts ({start})")
        elif (end - start).days > cfg.max_event_days:
            warn("date_range", f"competition spans {(end - start).days} days")
    if class_date and start and end and not (start <= class_date <= end):
        warn("class_date_outside_event", f"class date {class_date} outside {start}..{end}")
    if class_date and class_date > today + timedelta(days=cfg.future_tolerance_days):
        err("future_result", f"result dated {class_date} is in the future")

    status_raw = N.normalize_text(str(record.status or ""))
    rank = N.parse_int(record.rank)
    if not status_raw and rank is None and record.rank not in (None, ""):
        # Some sources put the status in the rank column ("EL", "RET").
        status_raw = N.normalize_text(str(record.rank))
    status = STATUSES.get(status_raw)
    if status is None:
        if status_raw and rank is None and record.rank not in (None, "") and not str(record.rank).strip().isdigit():
            status = "placed"  # reported below as rank_format
        else:
            warn("status_unknown", f"unknown status '{record.status}', treated as placed")
            status = "placed"
    if record.rank not in (None, "") and rank is None and status not in NON_FINISHING:
        err("rank_format", f"rank '{record.rank}' is not a number")
    if rank is not None and rank < 1:
        err("rank_range", f"rank {rank} must be >= 1")
    if status in NON_FINISHING and rank is not None:
        warn("rank_status_conflict", f"rank {rank} given for a {status} result; rank ignored")
        rank = None

    faults = N.parse_float(record.faults)
    if faults is not None and faults < 0:
        err("faults_range", "faults cannot be negative")
    time_s = N.parse_float(record.time_seconds)
    if time_s is not None and (time_s < 0 or time_s > 600):
        err("time_range", f"time {time_s}s is implausible")

    prize, currency = parse_money(record.prize, record.currency or cfg.default_currency)
    if record.currency:
        currency = record.currency.strip().upper()
    if record.prize not in (None, "") and prize is None:
        err("prize_format", f"prize '{record.prize}' is not a number")
    prize = prize or Decimal(0)
    if prize < 0:
        err("prize_range", "prize money cannot be negative")
    if prize > cfg.max_prize_single_result:
        err("prize_range", f"prize {prize} exceeds the plausible maximum")
    if prize > 0 and status in NON_FINISHING:
        err("prize_status_conflict", f"prize money awarded to a {status} result")
    if currency is None and prize > 0:
        err("currency_missing", "prize money without a currency")
    elif currency is not None and currency not in KNOWN_CURRENCIES:
        err("currency_unknown", f"unknown currency '{currency}'")

    total, _ = parse_money(record.class_prize_total, currency)
    if total is not None and prize > total:
        err("prize_exceeds_class_total", f"prize {prize} exceeds class total {total}")

    rider_country = N.normalize_country(record.rider_country)
    if record.rider_country and rider_country is None:
        warn("country_unknown", f"rider country '{record.rider_country}' not recognised")

    return ParsedResult(
        record=record, competition_start=start, competition_end=end, class_date=class_date, rank=rank,
        status=status, faults=faults, time_seconds=time_s, prize=prize, currency=currency or "EUR",
        class_prize_total=total, class_height_cm=N.parse_int(record.class_height_cm),
        rider_country=rider_country, venue_country=N.normalize_country(record.venue_country), issues=issues,
    )


def class_level_checks(conn, class_ids) -> List[dict]:
    """Cross-record checks that need a whole class: duplicate ranks and purse overruns."""
    findings = []
    for cid in class_ids:
        cls = conn.execute(
            "SELECT id, name, prize_total_minor, currency FROM competition_classes WHERE id = ?", (cid,)
        ).fetchone()
        dupes = conn.execute(
            "SELECT rank, COUNT(*) AS n FROM results WHERE class_id = ? AND rank IS NOT NULL"
            " GROUP BY rank HAVING n > 1",
            (cid,),
        ).fetchall()
        for d in dupes:
            findings.append({"class_id": cid, "rule": "duplicate_rank",
                             "message": f"{d['n']} results share rank {d['rank']} in '{cls['name']}'"})
        if cls["prize_total_minor"]:
            paid = conn.execute(
                "SELECT COALESCE(SUM(prize_minor),0) AS s FROM results WHERE class_id = ? AND prize_currency = ?",
                (cid, cls["currency"]),
            ).fetchone()["s"]
            if paid > cls["prize_total_minor"] * 1.01:
                findings.append({"class_id": cid, "rule": "class_total_exceeded",
                                 "message": f"prizes paid ({paid}) exceed announced purse ({cls['prize_total_minor']}) "
                                            f"in '{cls['name']}'"})
    return findings
