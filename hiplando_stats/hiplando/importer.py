"""Import pipeline: source registration, run bookkeeping, deduplication, attribution."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import normalize as N
from .adapters import AdapterError, get_adapter, guess_adapter
from .adapters.base import LegacyRankingRecord, ResultRecord, file_sha256
from .currency import CurrencyError, FxTable, parse_money, store_rate, to_minor
from .identity import IdentityConfig, IdentityResolver
from .validation import Issue, ParsedResult, ValidationConfig, class_level_checks, validate


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_source(conn: sqlite3.Connection, code: str, cfg: Dict[str, Any]) -> int:
    src = cfg["sources"].get(code)
    if src is None:
        raise KeyError(f"unknown source '{code}'; add it under 'sources' in the config")
    row = conn.execute("SELECT id FROM sources WHERE code = ?", (code,)).fetchone()
    if row:
        conn.execute(
            "UPDATE sources SET name = ?, base_url = ?, kind = ?, access_policy = ?, license_note = ? WHERE id = ?",
            (src["name"], src.get("base_url"), src["kind"], src.get("access_policy", "sample_only"),
             src.get("license_note"), row["id"]),
        )
        return row["id"]
    cur = conn.execute(
        "INSERT INTO sources(code, name, base_url, kind, access_policy, license_note) VALUES (?,?,?,?,?,?)",
        (code, src["name"], src.get("base_url"), src["kind"], src.get("access_policy", "sample_only"),
         src.get("license_note")),
    )
    return cur.lastrowid


def log_error(conn: sqlite3.Connection, severity: str, code: str, message: str, run_id: Optional[int] = None,
              job_name: Optional[str] = None, context: Any = None) -> None:
    conn.execute(
        "INSERT INTO error_log(import_run_id, job_name, severity, code, message, context_json) VALUES (?,?,?,?,?,?)",
        (run_id, job_name, severity, code, message, json.dumps(context, default=str) if context is not None else None),
    )


class ImportRun:
    """Context manager wrapping one import: opens the run row, records counts, closes it."""

    def __init__(self, conn: sqlite3.Connection, source_id: int, adapter: str, origin: str, sha: Optional[str]):
        self.conn = conn
        self.counts = {"records_seen": 0, "inserted": 0, "duplicates": 0, "rejected": 0, "warnings": 0}
        self.notes: List[str] = []
        self.status: Optional[str] = None
        cur = conn.execute(
            "INSERT INTO import_runs(source_id, adapter, origin, origin_sha256) VALUES (?,?,?,?)",
            (source_id, adapter, origin, sha),
        )
        self.id = cur.lastrowid
        conn.commit()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.conn.rollback()
            log_error(self.conn, "error", type(exc).__name__, str(exc), run_id=self.id)
            self.status = "failed"
        elif self.status is None:
            self.status = "partial" if self.counts["rejected"] else "succeeded"
        self.conn.execute(
            "UPDATE import_runs SET finished_at = ?, status = ?, records_seen = ?, inserted = ?, duplicates = ?,"
            " rejected = ?, warnings = ?, notes = ? WHERE id = ?",
            (utcnow(), self.status, self.counts["records_seen"], self.counts["inserted"], self.counts["duplicates"],
             self.counts["rejected"], self.counts["warnings"], "\n".join(self.notes) or None, self.id),
        )
        self.conn.commit()
        return isinstance(exc, AdapterError)  # bad input files are logged, not raised


def _summary(run: ImportRun) -> Dict[str, Any]:
    return {"import_run_id": run.id, "status": run.status, **run.counts, "notes": run.notes}


class ResultImporter:
    def __init__(self, conn: sqlite3.Connection, cfg: Dict[str, Any], today: Optional[date] = None):
        self.conn = conn
        self.cfg = cfg
        self.today = today
        self.identity = IdentityResolver(conn, IdentityConfig(**cfg["identity"]))
        v = cfg["validation"]
        self.vcfg = ValidationConfig(max_event_days=v["max_event_days"],
                                     max_prize_single_result=Decimal(str(v["max_prize_single_result"])))
        self.fx = FxTable(conn, cfg["base_currency"], cfg["fx_max_staleness_days"])

    def import_file(self, path: str, source_code: str, adapter_name: Optional[str] = None,
                    options: Optional[dict] = None) -> Dict[str, Any]:
        src_cfg = self.cfg["sources"][source_code]
        adapter_name = adapter_name or src_cfg.get("adapter") or guess_adapter(path, "results")
        adapter = get_adapter(adapter_name, options or src_cfg.get("options"))
        source_id = ensure_source(self.conn, source_code, self.cfg)
        sha = file_sha256(Path(path))
        prior = self.conn.execute(
            "SELECT id FROM import_runs WHERE source_id = ? AND origin_sha256 = ? AND status IN ('succeeded','partial')",
            (source_id, sha),
        ).fetchone()
        with ImportRun(self.conn, source_id, adapter_name, str(path), sha) as run:
            if prior:
                run.status = "skipped"
                run.notes.append(f"identical file already imported in run {prior['id']}")
                return _summary(run)
            self.import_records(adapter.records(Path(path)), source_id, run)
            for pe in adapter.parse_errors:
                log_error(self.conn, "warning", "parse_error", pe["message"], run.id, context=pe)
        return _summary(run)

    def import_records(self, records: Iterable[ResultRecord], source_id: int, run: ImportRun) -> None:
        touched_classes = set()
        for rec in records:
            run.counts["records_seen"] += 1
            raw_hash = rec.content_hash()
            exists = self.conn.execute(
                "SELECT id FROM raw_records WHERE source_id = ? AND content_hash = ?", (source_id, raw_hash)
            ).fetchone()
            if exists:
                run.counts["duplicates"] += 1
                continue
            raw_id = self.conn.execute(
                "INSERT INTO raw_records(import_run_id, source_id, record_key, content_hash, payload_json)"
                " VALUES (?,?,?,?,?)",
                (run.id, source_id, rec.record_key, raw_hash, json.dumps(rec.raw or asdict(rec), default=str)),
            ).lastrowid
            parsed = validate(rec, self.vcfg, self.today)
            conversion = None
            if not parsed.has_errors:
                try:
                    minor = to_minor(parsed.prize, parsed.currency)
                    conversion = self.fx.convert(minor, parsed.currency, parsed.class_date or parsed.competition_start)
                except CurrencyError as exc:
                    parsed.issues.append(Issue("fx_rate_missing", "error", str(exc)))
            for issue in parsed.issues:
                self.conn.execute(
                    "INSERT INTO validation_issues(import_run_id, raw_record_id, rule, severity, message)"
                    " VALUES (?,?,?,?,?)",
                    (run.id, raw_id, issue.rule, issue.severity, issue.message),
                )
            if parsed.has_errors:
                run.counts["rejected"] += 1
                self._set_outcome(raw_id, "rejected")
                continue
            outcome = self._write_result(parsed, conversion, source_id, run, raw_id, touched_classes)
            self._set_outcome(raw_id, outcome)
            if outcome == "duplicate":
                run.counts["duplicates"] += 1
            else:
                run.counts["inserted"] += 1
                if parsed.has_warnings:
                    run.counts["warnings"] += 1
            self.conn.commit()
        for finding in class_level_checks(self.conn, touched_classes):
            log_error(self.conn, "warning", finding["rule"], finding["message"], run.id, context=finding)
        self.conn.commit()

    def _set_outcome(self, raw_id: int, outcome: str) -> None:
        self.conn.execute("UPDATE raw_records SET outcome = ? WHERE id = ?", (outcome, raw_id))

    def _write_result(self, p: ParsedResult, conv, source_id: int, run: ImportRun, raw_id: int, touched) -> str:
        rec = p.record
        venue_id = self._venue(rec.venue, p.venue_country)
        comp_id = self._competition(rec, p, venue_id)
        class_id = self._class(comp_id, rec, p)
        touched.add(class_id)
        rider = self.identity.resolve_rider(rec.rider_name, p.rider_country, source_id, rec.rider_fei_id,
                                            rec.rider_source_ref)
        horse = self.identity.resolve_horse(rec.horse_name, source_id, rec.horse_fei_id, rec.horse_source_ref,
                                            N.parse_int(rec.horse_birth_year))
        prize_minor = to_minor(p.prize, p.currency)
        existing = self.conn.execute(
            "SELECT id, prize_minor, prize_currency, rank FROM results WHERE class_id = ? AND rider_id = ? AND horse_id = ?",
            (class_id, rider.entity_id, horse.entity_id),
        ).fetchone()
        if existing:
            # Same result reported again (another source, or a re-issued file): keep the first
            # version, record the extra attribution, and flag disagreements for review.
            agrees = int(existing["prize_minor"] == prize_minor and existing["prize_currency"] == p.currency
                         and existing["rank"] == p.rank)
            self.conn.execute(
                "INSERT OR IGNORE INTO result_attributions(result_id, source_id, raw_record_id, import_run_id, agrees)"
                " VALUES (?,?,?,?,?)",
                (existing["id"], source_id, raw_id, run.id, agrees),
            )
            if not agrees:
                log_error(self.conn, "warning", "conflicting_duplicate",
                          f"result {existing['id']} re-reported with different rank/prize",
                          run.id, context={"result_id": existing["id"], "rank": p.rank, "prize_minor": prize_minor,
                                           "currency": p.currency})
            return "duplicate"
        status = "warning" if p.has_warnings else "valid"
        result_id = self.conn.execute(
            "INSERT INTO results(class_id, rider_id, horse_id, rank, status, faults, time_seconds, prize_minor,"
            " prize_currency, prize_base_minor, base_currency, fx_rate, fx_rate_date, validation_status, source_id,"
            " import_run_id, raw_record_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (class_id, rider.entity_id, horse.entity_id, p.rank, p.status, p.faults, p.time_seconds, prize_minor,
             p.currency, conv.base_minor, self.cfg["base_currency"], str(conv.rate), conv.rate_date.isoformat(),
             status, source_id, run.id, raw_id),
        ).lastrowid
        self.conn.execute(
            "INSERT INTO result_attributions(result_id, source_id, raw_record_id, import_run_id, agrees) VALUES (?,?,?,?,1)",
            (result_id, source_id, raw_id, run.id),
        )
        return "accepted_with_warnings" if p.has_warnings else "accepted"

    def _venue(self, name: Optional[str], country: Optional[str]) -> Optional[int]:
        if not name:
            return None
        norm = N.normalize_text(name)
        # A venue reported without a country is the same venue as one with it, unless
        # the name exists in several countries (then the country-less one stays separate).
        rows = self.conn.execute("SELECT id, country FROM venues WHERE normalized_name = ?", (norm,)).fetchall()
        exact = [r["id"] for r in rows if r["country"] == (country or "")]
        if exact:
            return exact[0]
        if country:
            blank = [r["id"] for r in rows if r["country"] == ""]
            if blank:
                self.conn.execute("UPDATE venues SET country = ? WHERE id = ?", (country, blank[0]))
                return blank[0]
        elif len(rows) == 1:
            return rows[0]["id"]
        return self.conn.execute("INSERT INTO venues(name, normalized_name, country) VALUES (?,?,?)",
                                 (name.strip(), norm, country or "")).lastrowid

    def _competition(self, rec: ResultRecord, p: ParsedResult, venue_id: Optional[int]) -> int:
        norm = N.normalize_text(rec.competition_name)
        start = p.competition_start.isoformat()
        # A source that omits the venue still matches the same-named event starting that day.
        row = self.conn.execute(
            "SELECT id FROM competitions WHERE normalized_name = ? AND start_date = ?"
            " AND (venue_id IS ? OR venue_id IS NULL OR ? IS NULL) ORDER BY venue_id IS NULL LIMIT 1",
            (norm, start, venue_id, venue_id),
        ).fetchone()
        if row:
            return row["id"]
        return self.conn.execute(
            "INSERT INTO competitions(name, normalized_name, venue_id, start_date, end_date, level) VALUES (?,?,?,?,?,?)",
            (rec.competition_name.strip(), norm, venue_id, start, p.competition_end.isoformat(),
             (rec.level or "").strip() or None),
        ).lastrowid

    def _class(self, comp_id: int, rec: ResultRecord, p: ParsedResult) -> int:
        norm = N.normalize_text(rec.class_name)
        cdate = (p.class_date or p.competition_start).isoformat()
        row = self.conn.execute(
            "SELECT id FROM competition_classes WHERE competition_id = ? AND normalized_name = ? AND class_date = ?",
            (comp_id, norm, cdate),
        ).fetchone()
        if row:
            return row["id"]
        total = to_minor(p.class_prize_total, p.currency) if p.class_prize_total is not None else None
        return self.conn.execute(
            "INSERT INTO competition_classes(competition_id, name, normalized_name, class_date, height_cm,"
            " prize_total_minor, currency) VALUES (?,?,?,?,?,?,?)",
            (comp_id, rec.class_name.strip(), norm, cdate, p.class_height_cm, total, p.currency),
        ).lastrowid


def import_fx(conn: sqlite3.Connection, cfg: Dict[str, Any], path: str, source_code: str = "fx_rates") -> Dict[str, Any]:
    source_id = ensure_source(conn, source_code, cfg)
    adapter = get_adapter("fx_csv")
    with ImportRun(conn, source_id, adapter.name, str(path), file_sha256(Path(path))) as run:
        for i, row in enumerate(adapter.records(Path(path)), start=2):
            run.counts["records_seen"] += 1
            try:
                on = N.parse_date(row.get("date"))
                ccy = (row.get("currency") or "").upper()
                rate = Decimal(row.get("units_per_base") or row.get("rate") or "")
                if on is None or len(ccy) != 3:
                    raise ValueError("bad date or currency")
                store_rate(conn, ccy, on, rate, row.get("base") or cfg["base_currency"], source_id)
                run.counts["inserted"] += 1
            except (ValueError, ArithmeticError, CurrencyError) as exc:
                run.counts["rejected"] += 1
                log_error(conn, "warning", "fx_row_invalid", f"line {i}: {exc}", run.id, context=row)
        conn.commit()
    return _summary(run)


def import_legacy(conn: sqlite3.Connection, cfg: Dict[str, Any], path: str, source_code: str = "hiplando_legacy",
                  entity_type: Optional[str] = None) -> Dict[str, Any]:
    """Preserve an existing Hiplando export verbatim (append-only) and link names to entities where certain."""
    source_id = ensure_source(conn, source_code, cfg)
    adapter = get_adapter("hiplando_legacy", {"entity_type": entity_type} if entity_type else None)
    with ImportRun(conn, source_id, adapter.name, str(path), file_sha256(Path(path))) as run:
        for rec in adapter.records(Path(path)):
            run.counts["records_seen"] += 1
            if rec.entity_type not in ("rider", "horse") or not rec.name:
                run.counts["rejected"] += 1
                log_error(conn, "warning", "legacy_row_invalid", "missing entity type or name", run.id, context=rec.raw)
                continue
            content_hash = hashlib.sha256(
                json.dumps(rec.raw, sort_keys=True, default=str).encode("utf-8")).hexdigest()
            if conn.execute("SELECT 1 FROM legacy_hiplando_rankings WHERE content_hash = ?", (content_hash,)).fetchone():
                run.counts["duplicates"] += 1
                continue
            amount, ccy = parse_money(rec.prize_money, rec.currency)
            conn.execute(
                "INSERT INTO legacy_hiplando_rankings(import_run_id, entity_type, period_label, position, name, country,"
                " prize_money, currency, matched_entity_id, content_hash, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run.id, rec.entity_type, rec.period_label, N.parse_int(rec.position), rec.name,
                 N.normalize_country(rec.country), str(amount) if amount is not None else rec.prize_money, ccy,
                 _match_existing(conn, rec), content_hash, json.dumps(rec.raw, default=str)),
            )
            run.counts["inserted"] += 1
        conn.commit()
    return _summary(run)


def _match_existing(conn: sqlite3.Connection, rec: LegacyRankingRecord) -> Optional[int]:
    """Link a legacy row to an entity only on an unambiguous exact name match; never creates entities."""
    if rec.entity_type == "rider":
        norm = N.normalize_person_name(rec.name)
    else:
        norm = N.normalize_horse_name(rec.name)
    rows = conn.execute(
        "SELECT DISTINCT entity_id FROM entity_aliases WHERE entity_type = ? AND alias_normalized = ?",
        (rec.entity_type, norm),
    ).fetchall()
    return rows[0]["entity_id"] if len(rows) == 1 else None
