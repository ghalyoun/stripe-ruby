"""Data quality reporting."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional


def _one(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def build_report(conn: sqlite3.Connection, days: int = 7) -> Dict[str, Any]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    totals = {t: _one(conn, f"SELECT COUNT(*) FROM {t}") for t in (
        "sources", "riders", "horses", "competitions", "competition_classes", "results", "raw_records",
        "schedule_events", "ranking_snapshots", "legacy_hiplando_rankings")}
    totals["riders_active"] = _one(conn, "SELECT COUNT(*) FROM riders WHERE merged_into_id IS NULL")
    totals["horses_active"] = _one(conn, "SELECT COUNT(*) FROM horses WHERE merged_into_id IS NULL")

    runs = conn.execute(
        "SELECT s.code AS source, COUNT(*) AS runs, SUM(records_seen) AS seen, SUM(inserted) AS inserted,"
        " SUM(duplicates) AS duplicates, SUM(rejected) AS rejected, SUM(warnings) AS warnings,"
        " SUM(status = 'failed') AS failed, SUM(status = 'skipped') AS skipped, MAX(started_at) AS last_run"
        " FROM import_runs i JOIN sources s ON s.id = i.source_id WHERE started_at >= ? GROUP BY s.code",
        (since,),
    ).fetchall()
    seen = sum((r["seen"] or 0) for r in runs)
    rejected = sum((r["rejected"] or 0) for r in runs)

    issues = conn.execute(
        "SELECT rule, severity, COUNT(*) AS n FROM validation_issues WHERE created_at >= ?"
        " GROUP BY rule, severity ORDER BY n DESC",
        (since,),
    ).fetchall()
    errors = conn.execute(
        "SELECT severity, code, COUNT(*) AS n, MAX(created_at) AS last_seen FROM error_log WHERE created_at >= ?"
        " GROUP BY severity, code ORDER BY n DESC",
        (since,),
    ).fetchall()

    completeness = {
        "riders_without_country": _one(conn, "SELECT COUNT(*) FROM riders WHERE country IS NULL AND merged_into_id IS NULL"),
        "riders_without_fei_id": _one(conn, "SELECT COUNT(*) FROM riders WHERE fei_id IS NULL AND merged_into_id IS NULL"),
        "horses_without_fei_id": _one(conn, "SELECT COUNT(*) FROM horses WHERE fei_id IS NULL AND merged_into_id IS NULL"),
        "results_with_warnings": _one(conn, "SELECT COUNT(*) FROM results WHERE validation_status = 'warning'"),
        "results_single_source": _one(
            conn, "SELECT COUNT(*) FROM (SELECT result_id FROM result_attributions GROUP BY result_id"
                  " HAVING COUNT(DISTINCT source_id) = 1)"),
        "results_with_source_conflicts": _one(
            conn, "SELECT COUNT(DISTINCT result_id) FROM result_attributions WHERE agrees = 0"),
        "legacy_rows_unlinked": _one(conn, "SELECT COUNT(*) FROM legacy_hiplando_rankings WHERE matched_entity_id IS NULL"),
    }
    review = {r["entity_type"]: r["n"] for r in conn.execute(
        "SELECT entity_type, COUNT(*) AS n FROM identity_review_queue WHERE status = 'open' GROUP BY entity_type")}

    last_sched = conn.execute(
        "SELECT s.code, MAX(ss.captured_at) AS captured_at FROM schedule_snapshots ss JOIN sources s ON s.id = ss.source_id"
        " GROUP BY s.code").fetchall()
    sched_changes = {r["change_type"]: r["n"] for r in conn.execute(
        "SELECT change_type, COUNT(*) AS n FROM schedule_changes WHERE detected_at >= ? GROUP BY change_type", (since,))}

    fx_used = conn.execute(
        "SELECT prize_currency AS currency, COUNT(*) AS n, MAX(fx_rate_date) AS latest_rate_used FROM results"
        " GROUP BY prize_currency ORDER BY n DESC").fetchall()

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_days": days,
        "totals": totals,
        "imports": [dict(r) for r in runs],
        "rejection_rate": round(rejected / seen, 4) if seen else 0.0,
        "validation_issues": [dict(r) for r in issues],
        "errors": [dict(r) for r in errors],
        "completeness": completeness,
        "identity_review_open": review,
        "schedule": {"last_snapshots": [dict(r) for r in last_sched], "changes": sched_changes},
        "currencies": [dict(r) for r in fx_used],
    }


def write_report(report: Dict[str, Any], directory: str) -> Path:
    Path(directory).mkdir(parents=True, exist_ok=True)
    stamp = report["generated_at"].replace(":", "").replace("-", "")
    path = Path(directory) / f"quality_{stamp}.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path


def to_markdown(report: Dict[str, Any]) -> str:
    lines = [f"# Data quality report ({report['generated_at']}, last {report['window_days']} days)", ""]
    lines.append("## Totals")
    lines += [f"- {k}: {v}" for k, v in report["totals"].items()]
    lines += ["", f"Rejection rate: {report['rejection_rate']:.2%}", "", "## Imports"]
    for r in report["imports"]:
        lines.append(f"- {r['source']}: {r['runs']} runs, {r['seen']} seen, {r['inserted']} inserted, "
                     f"{r['duplicates']} duplicates, {r['rejected']} rejected, {r['failed']} failed")
    lines += ["", "## Validation issues"]
    lines += [f"- {r['severity']} {r['rule']}: {r['n']}" for r in report["validation_issues"]] or ["- none"]
    lines += ["", "## Errors"]
    lines += [f"- {r['severity']} {r['code']}: {r['n']} (last {r['last_seen']})" for r in report["errors"]] or ["- none"]
    lines += ["", "## Completeness"]
    lines += [f"- {k}: {v}" for k, v in report["completeness"].items()]
    lines += ["", f"Open identity reviews: {report['identity_review_open'] or 'none'}"]
    return "\n".join(lines) + "\n"


def recent_errors(conn: sqlite3.Connection, limit: int = 100, severity: Optional[str] = None):
    sql = "SELECT * FROM error_log"
    args: list = []
    if severity:
        sql += " WHERE severity = ?"
        args.append(severity)
    return conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
