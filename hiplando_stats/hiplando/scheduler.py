"""Configurable job scheduling.

Jobs are declared in config (`jobs`: name, task, 5-field cron expression, params).
`run_due` runs every job whose most recent cron slot has no recorded run, so it can be
driven either by the built-in loop (`python -m hiplando scheduler loop`) or by an
external scheduler (system cron, Kubernetes CronJob, CI) calling
`python -m hiplando scheduler run-due` every few minutes. Missed slots are caught up
once, never replayed repeatedly.
"""

from __future__ import annotations

import shutil
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from .importer import ResultImporter, log_error, utcnow


class CronError(ValueError):
    pass


def _parse_field(expr: str, lo: int, hi: int) -> Set[int]:
    values: Set[int] = set()
    for part in expr.split(","):
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            step = int(step_s)
            if step < 1:
                raise CronError(f"bad step in '{expr}'")
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = int(part)
            end = hi if step > 1 else start
        if start < lo or end > hi or start > end:
            raise CronError(f"'{expr}' out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    return values


class Cron:
    """Standard 5-field cron (minute hour day-of-month month day-of-week; 0 or 7 = Sunday), UTC."""

    def __init__(self, expr: str):
        fields = expr.split()
        if len(fields) != 5:
            raise CronError(f"cron '{expr}' must have 5 fields")
        try:
            self.minute = _parse_field(fields[0], 0, 59)
            self.hour = _parse_field(fields[1], 0, 23)
            self.dom = _parse_field(fields[2], 1, 31)
            self.month = _parse_field(fields[3], 1, 12)
            dow = _parse_field(fields[4], 0, 7)
        except ValueError as exc:
            raise CronError(f"invalid cron '{expr}': {exc}") from exc
        self.dow = {d % 7 for d in dow}
        self.dom_any = fields[2] == "*"
        self.dow_any = fields[4] == "*"

    def matches(self, t: datetime) -> bool:
        if t.minute not in self.minute or t.hour not in self.hour or t.month not in self.month:
            return False
        dom_ok = t.day in self.dom
        dow_ok = ((t.weekday() + 1) % 7) in self.dow
        # Vixie-cron rule: if both day fields are restricted, either may match.
        if not self.dom_any and not self.dow_any:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def previous(self, now: datetime, lookback_days: int = 366) -> Optional[datetime]:
        t = now.replace(second=0, microsecond=0)
        limit = t - timedelta(days=lookback_days)
        while t >= limit:
            if t.hour in self.hour and t.month in self.month:
                if self.matches(t):
                    return t
                t -= timedelta(minutes=1)
            else:
                t = t.replace(minute=0) - timedelta(minutes=1)
        return None


TaskFn = Callable[[Any, Dict[str, Any], Dict[str, Any]], str]


def _task_import_schedule(conn, cfg, params) -> str:
    from .schedule import import_schedule_file, import_schedule_live

    src = params.get("source", "horsai_events")
    inbox = Path(cfg["inbox"]["schedule_dir"])
    files = sorted(inbox.glob("*")) if inbox.exists() else []
    if files:
        msgs = []
        for f in files:
            res = import_schedule_file(conn, cfg, str(f), src)
            _archive(f, cfg)
            msgs.append(f"{f.name}: {res['status']} {res.get('changes')}")
        return "; ".join(msgs)
    res = import_schedule_live(conn, cfg, src)
    return f"live: {res['status']} {'; '.join(res['notes'])}"


def _task_import_results_inbox(conn, cfg, params) -> str:
    inbox = Path(cfg["inbox"]["results_dir"])
    if not inbox.exists():
        return "inbox missing; nothing to do"
    importer = ResultImporter(conn, cfg)
    msgs = []
    for f in sorted(p for p in inbox.iterdir() if p.suffix.lower() in (".csv", ".json")):
        source = params.get("source") or ("results_json" if f.suffix.lower() == ".json" else "results_csv")
        res = importer.import_file(str(f), source)
        if res["status"] != "failed":
            _archive(f, cfg)
        msgs.append(f"{f.name}: {res['status']} +{res['inserted']} dup={res['duplicates']} rej={res['rejected']}")
    return "; ".join(msgs) or "no files"


def _task_compute_rankings(conn, cfg, params) -> str:
    from datetime import date

    from .rankings import compute_all

    week_end = date.fromisoformat(params["week_end"]) if params.get("week_end") else None
    out = compute_all(conn, cfg, week_end)
    return ", ".join(f"{o['entity_type']}/{o['window']}:{o['status']}" for o in out)


def _task_quality_report(conn, cfg, params) -> str:
    from .quality import build_report, write_report

    report = build_report(conn, params.get("days", 7))
    directory = params.get("output_dir") or str(Path(cfg["database"]).parent / "reports")
    return f"written {write_report(report, directory)}"


TASKS: Dict[str, TaskFn] = {
    "import_schedule": _task_import_schedule,
    "import_results_inbox": _task_import_results_inbox,
    "compute_rankings": _task_compute_rankings,
    "quality_report": _task_quality_report,
}


def _archive(path: Path, cfg) -> None:
    dest = Path(cfg["inbox"]["processed_dir"]) / datetime.now(timezone.utc).strftime("%Y%m%d")
    dest.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(dest / path.name))


def validate_jobs(cfg) -> List[str]:
    problems = []
    names = set()
    for job in cfg.get("jobs", []):
        if job.get("name") in names:
            problems.append(f"duplicate job name {job.get('name')}")
        names.add(job.get("name"))
        if job.get("task") not in TASKS:
            problems.append(f"job {job.get('name')}: unknown task {job.get('task')}")
        try:
            Cron(job.get("cron", ""))
        except CronError as exc:
            problems.append(f"job {job.get('name')}: {exc}")
    return problems


def run_job(conn, cfg, job: Dict[str, Any], scheduled_for: datetime) -> Dict[str, Any]:
    run_id = conn.execute(
        "INSERT INTO job_runs(job_name, scheduled_for, started_at) VALUES (?,?,?)",
        (job["name"], scheduled_for.strftime("%Y-%m-%dT%H:%M:00Z"), utcnow()),
    ).lastrowid
    conn.commit()
    try:
        message = TASKS[job["task"]](conn, cfg, job.get("params") or {})
        status = "succeeded"
    except Exception as exc:  # a failing job must not stop the others
        conn.rollback()
        message = f"{type(exc).__name__}: {exc}"
        status = "failed"
        log_error(conn, "error", "job_failed", message, job_name=job["name"], context=traceback.format_exc())
    conn.execute("UPDATE job_runs SET finished_at = ?, status = ?, message = ? WHERE id = ?",
                 (utcnow(), status, message, run_id))
    conn.commit()
    return {"job": job["name"], "status": status, "message": message}


def run_due(conn, cfg, now: Optional[datetime] = None, only: Optional[str] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    results = []
    for job in cfg.get("jobs", []):
        if only and job["name"] != only:
            continue
        if job.get("enabled") is False:
            continue
        slot = Cron(job["cron"]).previous(now)
        if slot is None:
            continue
        done = conn.execute(
            "SELECT 1 FROM job_runs WHERE job_name = ? AND scheduled_for >= ?",
            (job["name"], slot.strftime("%Y-%m-%dT%H:%M:00Z")),
        ).fetchone()
        if not done:
            results.append(run_job(conn, cfg, job, slot))
    return results


def loop(conn, cfg, interval_seconds: int = 60) -> None:  # pragma: no cover - long-running
    while True:
        for r in run_due(conn, cfg):
            print(f"[{utcnow()}] {r['job']}: {r['status']} {r['message']}", flush=True)
        time.sleep(interval_seconds)
