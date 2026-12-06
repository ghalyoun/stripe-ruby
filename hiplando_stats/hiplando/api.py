"""Read-only JSON API and local dashboard server (stdlib only).

The API deliberately exposes no write endpoints: imports, merges and ranking runs
go through the CLI/scheduler, so nothing reachable over HTTP can alter or publish
statistics. It binds to 127.0.0.1 by default.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import db as dbmod
from .currency import from_minor
from .quality import build_report, recent_errors
from .rankings import get_snapshot

DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _rows(rows) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


def _int(q: Dict[str, str], key: str, default: int, lo: int = 1, hi: int = 1000) -> int:
    try:
        v = int(q.get(key, default))
    except ValueError:
        raise ApiError(400, f"'{key}' must be an integer") from None
    return max(lo, min(hi, v))


def _date(q: Dict[str, str], key: str) -> Optional[str]:
    if key not in q:
        return None
    try:
        return date.fromisoformat(q[key]).isoformat()
    except ValueError:
        raise ApiError(400, f"'{key}' must be YYYY-MM-DD") from None


class Api:
    def __init__(self, conn: sqlite3.Connection, cfg: Dict[str, Any]):
        self.conn = conn
        self.cfg = cfg
        # One shared connection serves all request threads; serialize access to it.
        self.lock = threading.Lock()
        self.routes: List[Tuple[re.Pattern, Callable]] = [
            (re.compile(r"^/api/health$"), self.health),
            (re.compile(r"^/api/sources$"), self.sources),
            (re.compile(r"^/api/rankings/snapshots$"), self.snapshots),
            (re.compile(r"^/api/rankings/(riders|horses)$"), self.rankings),
            (re.compile(r"^/api/riders/(\d+)$"), self.rider),
            (re.compile(r"^/api/horses/(\d+)$"), self.horse),
            (re.compile(r"^/api/search$"), self.search),
            (re.compile(r"^/api/schedule$"), self.schedule),
            (re.compile(r"^/api/schedule/changes$"), self.schedule_changes),
            (re.compile(r"^/api/imports$"), self.imports),
            (re.compile(r"^/api/quality$"), self.quality),
            (re.compile(r"^/api/errors$"), self.errors),
            (re.compile(r"^/api/review-queue$"), self.review_queue),
            (re.compile(r"^/api/legacy$"), self.legacy),
            (re.compile(r"^/api/jobs$"), self.jobs),
        ]

    def dispatch(self, path: str, query: Dict[str, str]) -> Any:
        for pattern, fn in self.routes:
            m = pattern.match(path)
            if m:
                with self.lock:
                    return fn(query, *m.groups())
        raise ApiError(404, f"no such endpoint: {path}")

    def _money(self, minor: int) -> str:
        return str(from_minor(minor, self.cfg["base_currency"]))

    # -- endpoints ----------------------------------------------------------

    def health(self, q):
        return {"status": "ok", "schema_versions": dbmod.schema_version(self.conn),
                "base_currency": self.cfg["base_currency"]}

    def sources(self, q):
        return _rows(self.conn.execute(
            "SELECT s.*, (SELECT MAX(started_at) FROM import_runs i WHERE i.source_id = s.id) AS last_import"
            " FROM sources s ORDER BY code"))

    def snapshots(self, q):
        sql = "SELECT id, entity_type, ranking_window, week_start, week_end, period_start, revision, top_n," \
              " base_currency, method_version, generated_at FROM ranking_snapshots WHERE 1=1"
        args: List[Any] = []
        if q.get("type") in ("rider", "horse"):
            sql += " AND entity_type = ?"
            args.append(q["type"])
        if q.get("window"):
            sql += " AND ranking_window = ?"
            args.append(q["window"])
        sql += " ORDER BY week_end DESC, entity_type, ranking_window, revision DESC LIMIT ?"
        args.append(_int(q, "limit", 200))
        return _rows(self.conn.execute(sql, args))

    def rankings(self, q, kind):
        entity = "rider" if kind == "riders" else "horse"
        window = q.get("window", "ytd")
        if window not in ("week", "ytd", "rolling_52w"):
            raise ApiError(400, "window must be week, ytd or rolling_52w")
        snap = get_snapshot(self.conn, entity, window, _date(q, "week"),
                            _int(q, "revision", 0, lo=0) or None)
        if snap is None:
            raise ApiError(404, "no ranking snapshot for those parameters")
        limit = _int(q, "limit", snap["top_n"])
        entries = self.conn.execute(
            "SELECT * FROM ranking_entries WHERE snapshot_id = ? AND position <= ? ORDER BY position, wins DESC,"
            " display_name", (snap["id"], limit)).fetchall()
        return {
            "snapshot": dict(snap),
            "entries": [{
                "position": e["position"], "id": e["entity_id"], "name": e["display_name"], "country": e["country"],
                "prize_money": self._money(e["total_base_minor"]), "currency": snap["base_currency"],
                "results": e["results_count"], "wins": e["wins"], "previous_position": e["previous_position"],
                "movement": (e["previous_position"] - e["position"]) if e["previous_position"] else None,
            } for e in entries],
        }

    def _results_for(self, column: str, entity_id: int):
        rows = _rows(self.conn.execute(
            f"""SELECT r.id, c.class_date, c.name AS class_name, comp.name AS competition, comp.level,
                       v.name AS venue, v.country AS venue_country, r.rank, r.status, r.faults, r.time_seconds,
                       r.prize_minor, r.prize_currency, r.prize_base_minor, r.base_currency, r.fx_rate,
                       ri.id AS rider_id, ri.display_name AS rider, h.id AS horse_id, h.display_name AS horse,
                       r.validation_status,
                       (SELECT GROUP_CONCAT(DISTINCT s.code) FROM result_attributions a JOIN sources s
                          ON s.id = a.source_id WHERE a.result_id = r.id) AS sources
                FROM results r JOIN competition_classes c ON c.id = r.class_id
                JOIN competitions comp ON comp.id = c.competition_id LEFT JOIN venues v ON v.id = comp.venue_id
                JOIN riders ri ON ri.id = r.rider_id JOIN horses h ON h.id = r.horse_id
                WHERE r.{column} = ? ORDER BY c.class_date DESC LIMIT 500""",
            (entity_id,)))
        for r in rows:
            r["prize"] = str(from_minor(r["prize_minor"], r["prize_currency"]))
            r["prize_base"] = str(from_minor(r["prize_base_minor"], r["base_currency"]))
        return rows

    def _entity(self, table: str, entity_type: str, column: str, entity_id: str):
        row = self.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (int(entity_id),)).fetchone()
        if row is None:
            raise ApiError(404, f"{entity_type} {entity_id} not found")
        aliases = [r["alias_normalized"] for r in self.conn.execute(
            "SELECT DISTINCT alias_normalized FROM entity_aliases WHERE entity_type = ? AND entity_id = ?",
            (entity_type, row["id"]))]
        history = _rows(self.conn.execute(
            "SELECT s.week_end, s.ranking_window, s.revision, e.position, e.total_base_minor FROM ranking_entries e"
            " JOIN ranking_snapshots s ON s.id = e.snapshot_id WHERE s.entity_type = ? AND e.entity_id = ?"
            " ORDER BY s.week_end DESC, s.revision DESC LIMIT 200",
            (entity_type, row["id"])))
        return {entity_type: dict(row), "aliases": aliases, "ranking_history": history,
                "results": self._results_for(column, row["id"])}

    def rider(self, q, rid):
        return self._entity("riders", "rider", "rider_id", rid)

    def horse(self, q, hid):
        return self._entity("horses", "horse", "horse_id", hid)

    def search(self, q):
        term = (q.get("q") or "").strip()
        if len(term) < 2:
            raise ApiError(400, "q must be at least 2 characters")
        like = f"%{term.lower()}%"
        return {
            "riders": _rows(self.conn.execute(
                "SELECT id, display_name, country FROM riders WHERE merged_into_id IS NULL AND"
                " (lower(display_name) LIKE ? OR normalized_name LIKE ?) ORDER BY display_name LIMIT 25", (like, like))),
            "horses": _rows(self.conn.execute(
                "SELECT id, display_name FROM horses WHERE merged_into_id IS NULL AND"
                " (lower(display_name) LIKE ? OR normalized_name LIKE ?) ORDER BY display_name LIMIT 25", (like, like))),
        }

    def schedule(self, q):
        start = _date(q, "from") or date.today().isoformat()
        end = _date(q, "to") or (date.fromisoformat(start) + timedelta(days=_int(q, "days", 60, hi=730))).isoformat()
        include_removed = q.get("include_removed") == "1"
        sql = ("SELECT e.*, s.code AS source FROM schedule_events e JOIN sources s ON s.id = e.source_id"
               " WHERE e.end_date >= ? AND e.start_date <= ?")
        if not include_removed:
            sql += " AND e.status != 'removed'"
        return _rows(self.conn.execute(sql + " ORDER BY e.start_date, e.name", (start, end)))

    def schedule_changes(self, q):
        since = _date(q, "since") or (date.today() - timedelta(days=7)).isoformat()
        return _rows(self.conn.execute(
            "SELECT c.*, e.name AS event_name, e.start_date, s.code AS source FROM schedule_changes c"
            " JOIN schedule_events e ON e.id = c.event_id JOIN sources s ON s.id = e.source_id"
            " WHERE c.detected_at >= ? ORDER BY c.id DESC LIMIT ?",
            (since, _int(q, "limit", 500, hi=5000))))

    def imports(self, q):
        return _rows(self.conn.execute(
            "SELECT i.*, s.code AS source FROM import_runs i JOIN sources s ON s.id = i.source_id"
            " ORDER BY i.id DESC LIMIT ?", (_int(q, "limit", 50),)))

    def quality(self, q):
        return build_report(self.conn, _int(q, "days", 7, hi=3650))

    def errors(self, q):
        sev = q.get("severity")
        if sev and sev not in ("info", "warning", "error", "critical"):
            raise ApiError(400, "bad severity")
        return _rows(recent_errors(self.conn, _int(q, "limit", 100), sev))

    def review_queue(self, q):
        status = q.get("status", "open")
        return _rows(self.conn.execute(
            """SELECT q.*, CASE q.entity_type WHEN 'rider' THEN (SELECT display_name FROM riders WHERE id = q.new_entity_id)
                      ELSE (SELECT display_name FROM horses WHERE id = q.new_entity_id) END AS new_name,
                      CASE q.entity_type WHEN 'rider' THEN (SELECT display_name FROM riders WHERE id = q.candidate_entity_id)
                      ELSE (SELECT display_name FROM horses WHERE id = q.candidate_entity_id) END AS candidate_name
               FROM identity_review_queue q WHERE q.status = ? ORDER BY q.score DESC LIMIT 500""",
            (status,)))

    def legacy(self, q):
        sql = "SELECT id, entity_type, period_label, position, name, country, prize_money, currency," \
              " matched_entity_id, imported_at FROM legacy_hiplando_rankings"
        args: List[Any] = []
        if q.get("period"):
            sql += " WHERE period_label = ?"
            args.append(q["period"])
        return _rows(self.conn.execute(sql + " ORDER BY period_label DESC, entity_type, position LIMIT ?",
                                       args + [_int(q, "limit", 500, hi=10000)]))

    def jobs(self, q):
        return {"configured": self.cfg.get("jobs", []),
                "recent_runs": _rows(self.conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 50"))}


def make_handler(api: Api):
    class Handler(BaseHTTPRequestHandler):
        server_version = "HiplandoStats/1.0"

        def log_message(self, fmt, *args):  # keep test output quiet; access logs are not needed locally
            pass

        def _send(self, status: int, body: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path.startswith("/api/"):
                query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
                try:
                    payload, status = api.dispatch(parts.path, query), 200
                except ApiError as exc:
                    payload, status = {"error": str(exc)}, exc.status
                except Exception as exc:  # surface as JSON instead of dropping the connection
                    payload, status = {"error": f"internal error: {type(exc).__name__}"}, 500
                self._send(status, json.dumps(payload, default=str).encode("utf-8"), "application/json")
                return
            name = "index.html" if parts.path in ("/", "") else parts.path.lstrip("/")
            target = (DASHBOARD_DIR / name).resolve()
            if DASHBOARD_DIR.resolve() not in target.parents or not target.is_file():
                self._send(404, b"not found", "text/plain")
                return
            ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css"}.get(
                target.suffix, "application/octet-stream")
            self._send(200, target.read_bytes(), ctype)

        def do_POST(self):
            self._send(405, b'{"error": "read-only API"}', "application/json")

        do_PUT = do_DELETE = do_PATCH = do_POST

    return Handler


def serve(conn: sqlite3.Connection, cfg: Dict[str, Any], host: Optional[str] = None, port: Optional[int] = None):
    api = Api(conn, cfg)
    server = ThreadingHTTPServer((host or cfg["api"]["host"], port if port is not None else cfg["api"]["port"]),
                                 make_handler(api))
    return server
