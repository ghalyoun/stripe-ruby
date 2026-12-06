"""Competition schedule import with change detection.

Each import is a snapshot. Events are matched to what we already know by
`external_key` (source id/URL, or a stable hash of name+start+venue when the
source publishes none). Field-level differences become schedule_changes rows;
events missing from a *complete* snapshot are marked removed (only if they had
not yet started, so past events are never rewritten).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import normalize as N
from .adapters import AdapterError, get_adapter, guess_adapter
from .adapters.base import ScheduleRecord, file_sha256
from .fetch import AccessRestricted, fetch_text
from .importer import ImportRun, _summary, ensure_source, log_error, utcnow

TRACKED_FIELDS = ("name", "start_date", "end_date", "venue", "city", "country", "level", "status", "url")
STATUS_MAP = {
    "": "scheduled", "eventscheduled": "scheduled", "scheduled": "scheduled", "confirmed": "scheduled",
    "eventpostponed": "postponed", "postponed": "postponed", "eventrescheduled": "scheduled",
    "eventcancelled": "cancelled", "cancelled": "cancelled", "canceled": "cancelled",
}


def _clean(rec: ScheduleRecord) -> Optional[Dict[str, Any]]:
    start = N.parse_date(rec.start_date)
    if not rec.name or start is None:
        return None
    end = N.parse_date(rec.end_date) or start
    status = STATUS_MAP.get(N.normalize_text(rec.status or "").replace(" ", ""), "scheduled")
    venue = (rec.venue or "").strip() or None
    key = rec.external_key or "h:" + hashlib.sha1(
        f"{N.normalize_text(rec.name)}|{start}|{N.normalize_text(venue or rec.city or '')}".encode()
    ).hexdigest()[:16]
    return {
        "external_key": key, "name": rec.name.strip(), "start_date": start.isoformat(), "end_date": end.isoformat(),
        "venue": venue, "city": (rec.city or "").strip() or None,
        "country": N.normalize_country(rec.country) or ((rec.country or "").strip() or None),
        "level": (str(rec.level).strip() if rec.level else None), "status": status, "url": rec.url,
    }


def _hash(ev: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps({f: ev.get(f) for f in TRACKED_FIELDS}, sort_keys=True).encode()).hexdigest()


def apply_snapshot(conn: sqlite3.Connection, source_id: int, run: ImportRun, records, complete: bool = True,
                   today: Optional[date] = None) -> Dict[str, int]:
    today = today or date.today()
    now = utcnow()
    events: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        run.counts["records_seen"] += 1
        ev = _clean(rec)
        if ev is None:
            run.counts["rejected"] += 1
            log_error(conn, "warning", "schedule_row_invalid", "event without name or parseable start date",
                      run.id, context=rec.raw)
            continue
        if ev["external_key"] in events:
            run.counts["duplicates"] += 1
            continue
        events[ev["external_key"]] = ev
    snap_id = conn.execute(
        "INSERT INTO schedule_snapshots(source_id, import_run_id, captured_at, is_complete, event_count) VALUES (?,?,?,?,?)",
        (source_id, run.id, now, int(complete), len(events)),
    ).lastrowid
    counts = {"added": 0, "updated": 0, "cancelled": 0, "postponed": 0, "removed": 0, "reinstated": 0, "unchanged": 0}

    def change(event_id, ctype, field=None, old=None, new=None):
        conn.execute(
            "INSERT INTO schedule_changes(event_id, snapshot_id, change_type, field, old_value, new_value, detected_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (event_id, snap_id, ctype, field, old, new, now),
        )

    for key, ev in events.items():
        h = _hash(ev)
        row = conn.execute("SELECT * FROM schedule_events WHERE source_id = ? AND external_key = ?",
                           (source_id, key)).fetchone()
        if row is None:
            eid = conn.execute(
                "INSERT INTO schedule_events(source_id, external_key, name, venue, city, country, start_date, end_date,"
                " level, status, url, content_hash, first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, key, ev["name"], ev["venue"], ev["city"], ev["country"], ev["start_date"], ev["end_date"],
                 ev["level"], ev["status"], ev["url"], h, now, now),
            ).lastrowid
            change(eid, "added", new=ev["name"])
            counts["added"] += 1
            run.counts["inserted"] += 1
            continue
        if row["content_hash"] == h:
            conn.execute("UPDATE schedule_events SET last_seen_at = ? WHERE id = ?", (now, row["id"]))
            counts["unchanged"] += 1
            continue
        for f in TRACKED_FIELDS:
            old, new = row[f], ev[f]
            if old == new:
                continue
            if f == "status":
                if row["status"] == "removed":
                    ctype = "reinstated"
                elif new in ("cancelled", "postponed"):
                    ctype = new
                else:
                    ctype = "reinstated" if old in ("cancelled", "postponed") else "updated"
                counts[ctype] += 1
                change(row["id"], ctype, f, old, new)
            else:
                change(row["id"], "updated", f, old, new)
        if any(row[f] != ev[f] for f in TRACKED_FIELDS if f != "status"):
            counts["updated"] += 1
        conn.execute(
            "UPDATE schedule_events SET name=?, venue=?, city=?, country=?, start_date=?, end_date=?, level=?, status=?,"
            " url=?, content_hash=?, last_seen_at=? WHERE id=?",
            (ev["name"], ev["venue"], ev["city"], ev["country"], ev["start_date"], ev["end_date"], ev["level"],
             ev["status"], ev["url"], h, now, row["id"]),
        )
        run.counts["inserted"] += 1

    if complete:
        stale = conn.execute(
            "SELECT id, external_key, status FROM schedule_events WHERE source_id = ? AND status != 'removed'"
            " AND start_date >= ?",
            (source_id, today.isoformat()),
        ).fetchall()
        for row in stale:
            if row["external_key"] in events:
                continue
            conn.execute("UPDATE schedule_events SET status = 'removed', content_hash = 'removed' WHERE id = ?",
                         (row["id"],))
            change(row["id"], "removed", "status", row["status"], "removed")
            counts["removed"] += 1
    conn.commit()
    return counts


def import_schedule_file(conn: sqlite3.Connection, cfg: Dict[str, Any], path: str, source_code: str = "horsai_events",
                         adapter_name: Optional[str] = None, complete: bool = True,
                         today: Optional[date] = None) -> Dict[str, Any]:
    source_id = ensure_source(conn, source_code, cfg)
    adapter_name = adapter_name or guess_adapter(path, "schedule")
    adapter = get_adapter(adapter_name)
    with ImportRun(conn, source_id, adapter_name, str(path), file_sha256(Path(path))) as run:
        counts = apply_snapshot(conn, source_id, run, list(adapter.records(Path(path))), complete, today)
        run.notes.append(json.dumps(counts))
    out = _summary(run)
    out["changes"] = counts if run.status != "failed" else {}
    return out


def import_schedule_live(conn: sqlite3.Connection, cfg: Dict[str, Any], source_code: str = "horsai_events",
                         today: Optional[date] = None) -> Dict[str, Any]:
    """Fetch the source page if (and only if) policy allows; otherwise log and return a skipped run."""
    src = cfg["sources"][source_code]
    source_id = ensure_source(conn, source_code, cfg)
    url = src["base_url"]
    adapter = get_adapter(src.get("adapter", "html_events"))
    with ImportRun(conn, source_id, adapter.name, url, None) as run:
        try:
            html = fetch_text(url, src, cfg["fetch"])
        except AccessRestricted as exc:
            run.status = "skipped"
            run.notes.append(str(exc))
            log_error(conn, "info", "access_restricted", str(exc), run.id, context={"url": url})
            conn.commit()
            return _summary(run)
        counts = apply_snapshot(conn, source_id, run, list(adapter.parse(html)), True, today)
        run.notes.append(json.dumps(counts))
    out = _summary(run)
    out["changes"] = counts if run.status != "failed" else {}
    return out


def upcoming(conn: sqlite3.Connection, start: str, end: Optional[str] = None) -> List[sqlite3.Row]:
    sql = "SELECT * FROM schedule_events WHERE end_date >= ?"
    args: List[Any] = [start]
    if end:
        sql += " AND start_date <= ?"
        args.append(end)
    return conn.execute(sql + " ORDER BY start_date, name", args).fetchall()


__all__ = ["apply_snapshot", "import_schedule_file", "import_schedule_live", "upcoming", "AdapterError"]
