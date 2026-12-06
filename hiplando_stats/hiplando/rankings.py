"""Weekly Top-N rider and horse rankings by show jumping prize money.

Method (prize-money-v1):
  * A ranking "week" is an ISO week, Monday..Sunday; the snapshot is labelled by its Sunday.
  * Windows: `week` (that week only), `ytd` (1 Jan..Sunday) and `rolling_52w` (52 weeks ending Sunday).
  * Score = sum of prize money converted to the base currency at the rate on the class date.
    Only results that passed validation are counted; rejected records never reach `results`.
  * Equal totals share a position (1, 2, 2, 4); ties are listed by wins, then name.
    Every entity whose position is <= top_n is included, so a tie at 100 can yield >100 rows.
  * Snapshots are immutable. Recomputing a week whose inputs changed writes revision N+1;
    recomputing with unchanged inputs is a no-op.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

WINDOWS = ("week", "ytd", "rolling_52w")


def week_bounds(any_day: date):
    start = any_day - timedelta(days=any_day.weekday())
    return start, start + timedelta(days=6)


def last_completed_week_end(today: date) -> date:
    """Sunday of the most recent fully finished week."""
    _, end = week_bounds(today)
    return end if today > end else end - timedelta(days=7)


def period_start(window: str, week_start: date, week_end: date) -> date:
    if window == "week":
        return week_start
    if window == "ytd":
        return date(week_end.year, 1, 1)
    if window == "rolling_52w":
        return week_start - timedelta(weeks=51)
    raise ValueError(f"unknown window '{window}'")


def _aggregate(conn: sqlite3.Connection, entity_type: str, start: date, end: date) -> List[sqlite3.Row]:
    if entity_type == "rider":
        join, name, country = "JOIN riders e ON e.id = r.rider_id", "e.display_name", "e.country"
        key = "r.rider_id"
    else:
        join, name, country = "JOIN horses e ON e.id = r.horse_id", "e.display_name", "NULL"
        key = "r.horse_id"
    return conn.execute(
        f"""
        SELECT {key} AS entity_id, {name} AS display_name, {country} AS country,
               SUM(r.prize_base_minor) AS total, COUNT(*) AS results_count,
               SUM(CASE WHEN r.rank = 1 THEN 1 ELSE 0 END) AS wins
        FROM results r
        JOIN competition_classes c ON c.id = r.class_id
        {join}
        WHERE c.class_date BETWEEN ? AND ? AND e.merged_into_id IS NULL
        GROUP BY {key}
        HAVING total > 0
        ORDER BY total DESC, wins DESC, display_name ASC
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()


def compute_snapshot(conn: sqlite3.Connection, entity_type: str, window: str, week_end: date, top_n: int,
                     base_currency: str, method_version: str) -> Dict[str, Any]:
    week_start, week_end = week_bounds(week_end)
    start = period_start(window, week_start, week_end)
    rows = _aggregate(conn, entity_type, start, week_end)

    entries = []
    position = 0
    previous_total = None
    for i, r in enumerate(rows, start=1):
        if r["total"] != previous_total:
            position = i
            previous_total = r["total"]
        if position > top_n:
            break
        entries.append({**dict(r), "position": position})

    inputs_hash = hashlib.sha256(json.dumps(
        [[e["entity_id"], e["total"], e["results_count"], e["wins"], e["display_name"]] for e in entries]
        + [top_n, method_version, base_currency, start.isoformat()]
    ).encode()).hexdigest()

    latest = conn.execute(
        "SELECT id, revision, results_hash FROM ranking_snapshots WHERE entity_type = ? AND ranking_window = ?"
        " AND week_end = ? ORDER BY revision DESC LIMIT 1",
        (entity_type, window, week_end.isoformat()),
    ).fetchone()
    if latest and latest["results_hash"] == inputs_hash:
        return {"snapshot_id": latest["id"], "revision": latest["revision"], "status": "unchanged",
                "entity_type": entity_type, "window": window, "week_end": week_end.isoformat(), "entries": len(entries)}

    prev = conn.execute(
        "SELECT id FROM ranking_snapshots WHERE entity_type = ? AND ranking_window = ? AND week_end = ?"
        " ORDER BY revision DESC LIMIT 1",
        (entity_type, window, (week_end - timedelta(days=7)).isoformat()),
    ).fetchone()
    prev_pos = {}
    if prev:
        prev_pos = {r["entity_id"]: r["position"] for r in conn.execute(
            "SELECT entity_id, position FROM ranking_entries WHERE snapshot_id = ?", (prev["id"],))}

    revision = (latest["revision"] + 1) if latest else 1
    with conn:
        snap_id = conn.execute(
            "INSERT INTO ranking_snapshots(entity_type, ranking_window, week_start, week_end, period_start, base_currency,"
            " top_n, revision, method_version, results_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (entity_type, window, week_start.isoformat(), week_end.isoformat(), start.isoformat(), base_currency,
             top_n, revision, method_version, inputs_hash),
        ).lastrowid
        conn.executemany(
            "INSERT INTO ranking_entries(snapshot_id, position, entity_id, display_name, country, total_base_minor,"
            " results_count, wins, previous_position) VALUES (?,?,?,?,?,?,?,?,?)",
            [(snap_id, e["position"], e["entity_id"], e["display_name"], e["country"], e["total"], e["results_count"],
              e["wins"], prev_pos.get(e["entity_id"])) for e in entries],
        )
    return {"snapshot_id": snap_id, "revision": revision, "status": "created" if revision == 1 else "revised",
            "entity_type": entity_type, "window": window, "week_end": week_end.isoformat(), "entries": len(entries)}


def compute_all(conn: sqlite3.Connection, cfg: Dict[str, Any], week_end: Optional[date] = None,
                today: Optional[date] = None) -> List[Dict[str, Any]]:
    week_end = week_end or last_completed_week_end(today or date.today())
    rcfg = cfg["rankings"]
    out = []
    for entity in ("rider", "horse"):
        for window in rcfg["windows"]:
            out.append(compute_snapshot(conn, entity, window, week_end, rcfg["top_n"], cfg["base_currency"],
                                        rcfg["method_version"]))
    return out


def get_snapshot(conn: sqlite3.Connection, entity_type: str, window: str, week_end: Optional[str] = None,
                 revision: Optional[int] = None) -> Optional[sqlite3.Row]:
    sql = "SELECT * FROM ranking_snapshots WHERE entity_type = ? AND ranking_window = ?"
    args: List[Any] = [entity_type, window]
    if week_end:
        sql += " AND week_end = ?"
        args.append(week_bounds(date.fromisoformat(week_end))[1].isoformat())
    if revision:
        sql += " AND revision = ?"
        args.append(revision)
    return conn.execute(sql + " ORDER BY week_end DESC, revision DESC LIMIT 1", args).fetchone()
