"""Command-line interface: `python -m hiplando <command>`."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from . import config as config_mod
from . import db as dbmod


def _open(args):
    cfg = config_mod.load(args.config)
    if args.db:
        cfg["database"] = args.db
    conn = dbmod.connect(cfg["database"])
    dbmod.migrate(conn)
    return cfg, conn


def _print(obj):
    print(json.dumps(obj, indent=2, default=str))


def cmd_migrate(args):
    cfg = config_mod.load(args.config)
    conn = dbmod.connect(args.db or cfg["database"])
    applied = dbmod.migrate(conn)
    _print({"applied": applied, "schema": dbmod.schema_version(conn)})


def cmd_import_results(args):
    from .importer import ResultImporter

    cfg, conn = _open(args)
    today = date.fromisoformat(args.today) if args.today else None
    _print(ResultImporter(conn, cfg, today=today).import_file(args.file, args.source, args.adapter))


def cmd_import_fx(args):
    from .importer import import_fx

    cfg, conn = _open(args)
    _print(import_fx(conn, cfg, args.file))


def cmd_import_legacy(args):
    from .importer import import_legacy

    cfg, conn = _open(args)
    _print(import_legacy(conn, cfg, args.file, entity_type=args.entity_type))


def cmd_import_schedule(args):
    from .schedule import import_schedule_file, import_schedule_live

    cfg, conn = _open(args)
    today = date.fromisoformat(args.today) if args.today else None
    if args.live:
        _print(import_schedule_live(conn, cfg, args.source, today))
    else:
        if not args.file:
            sys.exit("import-schedule needs a FILE or --live")
        _print(import_schedule_file(conn, cfg, args.file, args.source, args.adapter, not args.partial, today))


def cmd_rankings(args):
    from .rankings import compute_all

    cfg, conn = _open(args)
    week = date.fromisoformat(args.week) if args.week else None
    _print(compute_all(conn, cfg, week))


def cmd_quality(args):
    from .quality import build_report, to_markdown, write_report

    cfg, conn = _open(args)
    report = build_report(conn, args.days)
    if args.out:
        print(f"written {write_report(report, args.out)}", file=sys.stderr)
    if args.markdown:
        print(to_markdown(report))
    else:
        _print(report)


def cmd_review(args):
    from .identity import IdentityResolver

    cfg, conn = _open(args)
    resolver = IdentityResolver(conn)
    if args.action == "list":
        rows = conn.execute("SELECT * FROM identity_review_queue WHERE status = 'open' ORDER BY score DESC").fetchall()
        _print([dict(r) for r in rows])
        return
    row = conn.execute("SELECT * FROM identity_review_queue WHERE id = ?", (args.id,)).fetchone()
    if row is None:
        sys.exit(f"review item {args.id} not found")
    if args.action == "merge":
        resolver.merge(row["entity_type"], row["new_entity_id"], row["candidate_entity_id"])
    else:
        resolver.reject_review(row["id"])
    conn.commit()
    _print(dict(conn.execute("SELECT * FROM identity_review_queue WHERE id = ?", (args.id,)).fetchone()))


def cmd_merge(args):
    from .identity import IdentityResolver

    cfg, conn = _open(args)
    IdentityResolver(conn).merge(args.entity_type, args.duplicate_id, args.keep_id)
    conn.commit()
    _print({"merged": args.duplicate_id, "into": args.keep_id})


def cmd_scheduler(args):
    from . import scheduler

    cfg, conn = _open(args)
    problems = scheduler.validate_jobs(cfg)
    if args.action == "check":
        _print({"jobs": cfg["jobs"], "problems": problems})
        sys.exit(1 if problems else 0)
    if problems:
        sys.exit("invalid job configuration: " + "; ".join(problems))
    if args.action == "run-due":
        _print(scheduler.run_due(conn, cfg, only=args.job))
    elif args.action == "run":
        from datetime import datetime, timezone

        job = next((j for j in cfg["jobs"] if j["name"] == args.job), None)
        if job is None:
            sys.exit(f"no job named {args.job}")
        _print(scheduler.run_job(conn, cfg, job, datetime.now(timezone.utc).replace(tzinfo=None)))
    else:
        scheduler.loop(conn, cfg, args.interval)


def cmd_serve(args):
    from .api import serve

    cfg, conn = _open(args)
    server = serve(conn, cfg, args.host, args.port)
    host, port = server.server_address[:2]
    print(f"Hiplando Stats dashboard on http://{host}:{port}/  (API under /api/, read-only)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_demo(args):
    """Load every bundled sample file into the configured database and compute rankings."""
    from pathlib import Path

    from .importer import ResultImporter, import_fx, import_legacy
    from .rankings import compute_all
    from .schedule import import_schedule_file

    cfg, conn = _open(args)
    samples = Path(__file__).resolve().parent.parent / "samples"
    today = date(2026, 12, 6)
    out = {"fx": import_fx(conn, cfg, str(samples / "fx_rates.csv"))}
    imp = ResultImporter(conn, cfg, today=today)
    out["results_week47"] = imp.import_file(str(samples / "results_2026_w47.csv"), "results_csv")
    out["results_week48"] = imp.import_file(str(samples / "results_2026_w48.json"), "results_json")
    out["results_week48_csv_overlap"] = imp.import_file(str(samples / "results_2026_w48_partner.csv"),
                                                     "partner_results_csv")
    out["legacy"] = import_legacy(conn, cfg, str(samples / "hiplando_legacy_rankings.csv"))
    out["schedule_day1"] = import_schedule_file(conn, cfg, str(samples / "horsai_events_2026-12-05.html"),
                                                today=date(2026, 12, 5))
    out["schedule_day2"] = import_schedule_file(conn, cfg, str(samples / "horsai_events_2026-12-06.html"), today=today)
    out["rankings_w47"] = compute_all(conn, cfg, date(2026, 11, 22))
    out["rankings_w48"] = compute_all(conn, cfg, date(2026, 11, 29))
    _print(out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hiplando", description="Hiplando Stats data infrastructure")
    p.add_argument("--config", help="JSON config file (default: built-in defaults / $HIPLANDO_CONFIG)")
    p.add_argument("--db", help="SQLite database path (overrides config)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply database migrations").set_defaults(fn=cmd_migrate)

    s = sub.add_parser("import-results", help="import a results file")
    s.add_argument("file")
    s.add_argument("--source", default="results_csv")
    s.add_argument("--adapter")
    s.add_argument("--today", help="treat this date as today for future-date validation")
    s.set_defaults(fn=cmd_import_results)

    s = sub.add_parser("import-fx", help="import FX rates CSV (date,currency,units_per_base)")
    s.add_argument("file")
    s.set_defaults(fn=cmd_import_fx)

    s = sub.add_parser("import-legacy", help="preserve an existing Hiplando ranking export (read-only)")
    s.add_argument("file")
    s.add_argument("--entity-type", choices=["rider", "horse"])
    s.set_defaults(fn=cmd_import_legacy)

    s = sub.add_parser("import-schedule", help="import a schedule snapshot and detect changes")
    s.add_argument("file", nargs="?")
    s.add_argument("--source", default="horsai_events")
    s.add_argument("--adapter")
    s.add_argument("--live", action="store_true", help="fetch from the source URL if policy allows")
    s.add_argument("--partial", action="store_true", help="snapshot is not the full calendar; never mark removals")
    s.add_argument("--today")
    s.set_defaults(fn=cmd_import_schedule)

    s = sub.add_parser("rankings", help="compute weekly ranking snapshots")
    s.add_argument("--week", help="any date in the week to rank (default: last completed week)")
    s.set_defaults(fn=cmd_rankings)

    s = sub.add_parser("quality", help="data quality report")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--markdown", action="store_true")
    s.add_argument("--out", help="directory to also write the JSON report to")
    s.set_defaults(fn=cmd_quality)

    s = sub.add_parser("review", help="identity review queue")
    s.add_argument("action", choices=["list", "merge", "reject"])
    s.add_argument("id", nargs="?", type=int)
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("merge", help="merge two rider/horse identities")
    s.add_argument("entity_type", choices=["rider", "horse"])
    s.add_argument("duplicate_id", type=int)
    s.add_argument("keep_id", type=int)
    s.set_defaults(fn=cmd_merge)

    s = sub.add_parser("scheduler", help="run configured jobs")
    s.add_argument("action", choices=["check", "run-due", "run", "loop"])
    s.add_argument("--job")
    s.add_argument("--interval", type=int, default=60)
    s.set_defaults(fn=cmd_scheduler)

    s = sub.add_parser("serve", help="serve the local dashboard and read-only API")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("demo", help="load the bundled synthetic samples").set_defaults(fn=cmd_demo)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "review" and args.action != "list" and args.id is None:
        sys.exit("review merge/reject needs an id")
    args.fn(args)


if __name__ == "__main__":
    main()
