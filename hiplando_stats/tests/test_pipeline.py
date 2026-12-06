import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import date, datetime
from pathlib import Path

from helpers import SAMPLES, TODAY, DbTestCase, load_all_results, make_db, scalar

from hiplando.api import serve
from hiplando.fetch import AccessRestricted, check_allowed
from hiplando.identity import IdentityResolver
from hiplando.importer import import_legacy
from hiplando.rankings import compute_all, compute_snapshot, last_completed_week_end, week_bounds
from hiplando.schedule import import_schedule_file, import_schedule_live
from hiplando.scheduler import Cron, CronError, run_due, validate_jobs

W47 = date(2026, 11, 22)
W48 = date(2026, 11, 29)


class RankingTests(DbTestCase):
    def setUp(self):
        self.conn, self.cfg = make_db()
        load_all_results(self.conn, self.cfg)

    def entries(self, snap_id):
        return self.conn.execute(
            "SELECT * FROM ranking_entries WHERE snapshot_id = ? ORDER BY position, wins DESC, display_name",
            (snap_id,)).fetchall()

    def test_week_helpers(self):
        self.assertEqual(week_bounds(date(2026, 11, 25)), (date(2026, 11, 23), W48))
        self.assertEqual(last_completed_week_end(date(2026, 12, 6)), W48)  # Sunday: week not over yet
        self.assertEqual(last_completed_week_end(date(2026, 12, 7)), date(2026, 12, 6))

    def test_weekly_and_ytd_rankings(self):
        week = compute_snapshot(self.conn, "rider", "week", W48, 100, "EUR", "v1")
        ytd = compute_snapshot(self.conn, "rider", "ytd", W48, 100, "EUR", "v1")
        week_names = [e["display_name"] for e in self.entries(week["snapshot_id"])]
        self.assertEqual(week_names[0], "Pieter van Aalst")
        self.assertNotIn("Nour Saleh", week_names[:1])
        ytd_rows = self.entries(ytd["snapshot_id"])
        haddad = next(e for e in ytd_rows if e["display_name"] == "Lina Haddad")
        self.assertEqual(haddad["results_count"], 4)
        self.assertEqual(haddad["wins"], 2)
        totals = [e["total_base_minor"] for e in ytd_rows]
        self.assertEqual(totals, sorted(totals, reverse=True))
        # Rejected and non-show-jumping records never count.
        names = {e["display_name"] for e in ytd_rows}
        self.assertNotIn("Anna Example", names)

    def test_horse_rankings(self):
        res = compute_snapshot(self.conn, "horse", "ytd", W48, 100, "EUR", "v1")
        rows = self.entries(res["snapshot_id"])
        self.assertEqual(rows[0]["display_name"], "Vivaldi Z")
        self.assertIsNone(rows[0]["country"])

    def test_top_n_and_ties(self):
        self.conn.execute("UPDATE results SET prize_base_minor = 100000")
        res = compute_snapshot(self.conn, "rider", "ytd", W48, 3, "EUR", "v1")
        rows = self.entries(res["snapshot_id"])
        # Everyone's per-result prize is equal, so totals tie by result count; positions skip after ties.
        positions = [r["position"] for r in rows]
        self.assertTrue(all(p <= 3 for p in positions))
        self.assertEqual(positions, sorted(positions))

    def test_snapshots_are_immutable_and_revised(self):
        first = compute_snapshot(self.conn, "rider", "ytd", W48, 100, "EUR", "v1")
        same = compute_snapshot(self.conn, "rider", "ytd", W48, 100, "EUR", "v1")
        self.assertEqual((same["status"], same["snapshot_id"]), ("unchanged", first["snapshot_id"]))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE ranking_entries SET position = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM ranking_snapshots")
        # A late correction (identity merge) yields revision 2; revision 1 stays as it was.
        james = scalar(self.conn, "SELECT id FROM riders WHERE display_name = 'James Whitfield'")
        jamie = scalar(self.conn, "SELECT id FROM riders WHERE display_name = 'Jamie Whitfield'")
        before = [tuple(r) for r in self.entries(first["snapshot_id"])]
        IdentityResolver(self.conn).merge("rider", jamie, james)
        second = compute_snapshot(self.conn, "rider", "ytd", W48, 100, "EUR", "v1")
        self.assertEqual((second["status"], second["revision"]), ("revised", 2))
        self.assertEqual([tuple(r) for r in self.entries(first["snapshot_id"])], before)
        merged = [e for e in self.entries(second["snapshot_id"]) if e["display_name"].endswith("Whitfield")]
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["results_count"], 2)

    def test_previous_position_tracks_movement(self):
        prev_out = compute_all(self.conn, self.cfg, W47)
        out = compute_all(self.conn, self.cfg, W48)
        pick = lambda res: next(o for o in res if o["entity_type"] == "rider" and o["window"] == "ytd")
        before = {e["display_name"]: e["position"] for e in self.entries(pick(prev_out)["snapshot_id"])}
        rows = {e["display_name"]: e for e in self.entries(pick(out)["snapshot_id"])}
        self.assertEqual(before["Clara Moreau"], 1)
        for name, row in rows.items():
            self.assertEqual(row["previous_position"], before.get(name), name)
        self.assertIsNone(rows["Hugo Lambert"]["previous_position"])

    def test_legacy_data_untouched_by_rankings(self):
        import_legacy(self.conn, self.cfg, str(SAMPLES / "hiplando_legacy_rankings.csv"))
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM legacy_hiplando_rankings ORDER BY id")]
        compute_all(self.conn, self.cfg, W48)
        after = [tuple(r) for r in self.conn.execute("SELECT * FROM legacy_hiplando_rankings ORDER BY id")]
        self.assertEqual(before, after)


class ScheduleTests(DbTestCase):
    def setUp(self):
        self.conn, self.cfg = make_db()
        self.day1 = import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-05.html"),
                                         today=date(2026, 12, 5))

    def test_first_snapshot_adds_everything(self):
        self.assertEqual(self.day1["changes"]["added"], 5)
        self.assertEqual(scalar(self.conn, "SELECT country FROM schedule_events WHERE name LIKE 'Riyadh%'"), "KSA")

    def test_changes_detected(self):
        day2 = import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-06.html"), today=TODAY)
        c = day2["changes"]
        self.assertEqual((c["added"], c["cancelled"], c["removed"], c["updated"], c["unchanged"]), (1, 1, 1, 2, 1))
        rows = {(r["change_type"], r["field"]): (r["old_value"], r["new_value"]) for r in self.conn.execute(
            "SELECT * FROM schedule_changes WHERE snapshot_id = 2")}
        self.assertEqual(rows[("updated", "start_date")], ("2026-12-10", "2026-12-11"))
        self.assertEqual(rows[("updated", "venue")], ("Old Showground", "New Royal Showground"))
        self.assertEqual(rows[("cancelled", "status")], ("scheduled", "cancelled"))
        self.assertEqual(scalar(self.conn, "SELECT status FROM schedule_events WHERE name LIKE 'Cairo%'"), "removed")

    def test_identical_snapshot_is_skipped_and_reappearance_reinstates(self):
        again = import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-05.html"),
                                     today=date(2026, 12, 5))
        self.assertEqual(again["changes"]["unchanged"], 5)
        import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-06.html"), today=TODAY)
        back = import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-05.html"), today=TODAY)
        self.assertEqual(back["changes"]["reinstated"], 2)  # Cairo (removed) and Lyon (cancelled)

    def test_partial_snapshot_never_removes(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "one.json")
            p.write_text(json.dumps({"events": [{"id": "x", "name": "Solo Synthetic Show", "start_date": "2027-03-01"}]}))
            res = import_schedule_file(self.conn, self.cfg, str(p), complete=False, today=TODAY)
        self.assertEqual(res["changes"]["removed"], 0)

    def test_past_events_are_not_marked_removed(self):
        res = import_schedule_file(self.conn, self.cfg, str(SAMPLES / "horsai_events_2026-12-06.html"),
                                   today=date(2027, 1, 20))
        self.assertEqual(res["changes"]["removed"], 0)

    def test_page_without_event_data_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "page.html")
            p.write_text("<html><body>redesigned</body></html>")
            res = import_schedule_file(self.conn, self.cfg, str(p), today=TODAY)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM schedule_events WHERE status != 'removed'"), 5)


class AccessTests(DbTestCase):
    def setUp(self):
        self.conn, self.cfg = make_db()

    def test_live_fetch_disabled_by_default(self):
        res = import_schedule_live(self.conn, self.cfg, "horsai_events", TODAY)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(scalar(self.conn, "SELECT code FROM error_log"), "access_restricted")

    def test_sample_only_policy_blocks_network(self):
        with self.assertRaises(AccessRestricted):
            check_allowed("https://horsai.co/events", {"access_policy": "sample_only"},
                          {"allow_live_fetch": True, "user_agent": "x"})

    def test_robots_txt_is_respected(self):
        def loader(text):
            def load(_url):
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(text.splitlines())
                return rp
            return load
        src = {"access_policy": "public_robots_checked"}
        fcfg = {"allow_live_fetch": True, "user_agent": "HiplandoStatsBot/1.0"}
        with self.assertRaises(AccessRestricted):
            check_allowed("https://example.invalid/events", src, fcfg, loader("User-agent: *\nDisallow: /events"))
        check_allowed("https://example.invalid/events", src, fcfg, loader("User-agent: *\nDisallow: /admin"))


class SchedulerTests(DbTestCase):
    def test_cron_parsing(self):
        c = Cron("30 6 * * 1")
        self.assertTrue(c.matches(datetime(2026, 11, 30, 6, 30)))  # Monday
        self.assertFalse(c.matches(datetime(2026, 12, 1, 6, 30)))
        self.assertEqual(Cron("0 */3 * * *").previous(datetime(2026, 12, 6, 10, 59)), datetime(2026, 12, 6, 9, 0))
        self.assertEqual(Cron("30 6 * * 1").previous(datetime(2026, 12, 6, 12, 0)), datetime(2026, 11, 30, 6, 30))
        self.assertTrue(Cron("0 0 1 * 0").matches(datetime(2026, 12, 6, 0, 0)))  # Sunday, either day field
        for bad in ("* * *", "61 * * * *", "*/0 * * * *", "a b c d e"):
            with self.assertRaises(CronError):
                Cron(bad)

    def test_default_jobs_valid(self):
        _, cfg = make_db()
        self.assertEqual(validate_jobs(cfg), [])
        cfg["jobs"].append({"name": "x", "task": "nope", "cron": "bad"})
        self.assertEqual(len(validate_jobs(cfg)), 2)

    def test_run_due_runs_each_slot_once(self):
        with tempfile.TemporaryDirectory() as d:
            conn, cfg = make_db(d)
            inbox = Path(cfg["inbox"]["results_dir"])
            inbox.mkdir(parents=True)
            (inbox / "w47.csv").write_bytes((SAMPLES / "results_2026_w47.csv").read_bytes())
            from hiplando.importer import import_fx
            import_fx(conn, cfg, str(SAMPLES / "fx_rates.csv"))
            now = datetime(2026, 12, 7, 7, 0)  # Monday after the weekly slot
            cfg["jobs"] = [j for j in cfg["jobs"] if j["task"] != "import_schedule"]
            for j in cfg["jobs"]:
                if j["task"] == "quality_report":
                    j["params"] = {"output_dir": str(Path(d, "reports"))}
            first = run_due(conn, cfg, now)
            self.assertEqual({r["job"]: r["status"] for r in first},
                             {"results_inbox": "succeeded", "weekly_rankings": "succeeded",
                              "daily_quality_report": "succeeded"})
            self.assertEqual(run_due(conn, cfg, now), [])
            self.assertFalse(any(inbox.iterdir()))  # processed files are archived
            self.assertGreater(scalar(conn, "SELECT COUNT(*) FROM results"), 0)
            self.assertGreater(scalar(conn, "SELECT COUNT(*) FROM ranking_snapshots"), 0)
            self.assertEqual(len(list(Path(d, "reports").glob("quality_*.json"))), 1)

    def test_failing_job_is_logged_and_others_continue(self):
        conn, cfg = make_db()
        cfg["jobs"] = [{"name": "broken", "task": "compute_rankings", "cron": "* * * * *",
                        "params": {"week_end": "not-a-date"}},
                       {"name": "ok", "task": "compute_rankings", "cron": "* * * * *", "params": {}}]
        res = {r["job"]: r["status"] for r in run_due(conn, cfg, datetime(2026, 12, 7, 7, 0))}
        self.assertEqual(res, {"broken": "failed", "ok": "succeeded"})
        self.assertEqual(scalar(conn, "SELECT job_name FROM error_log WHERE code = 'job_failed'"), "broken")


class ApiTests(DbTestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.cfg = make_db()
        load_all_results(cls.conn, cls.cfg)
        import_legacy(cls.conn, cls.cfg, str(SAMPLES / "hiplando_legacy_rankings.csv"))
        import_schedule_file(cls.conn, cls.cfg, str(SAMPLES / "horsai_events_2026-12-05.html"), today=date(2026, 12, 5))
        import_schedule_file(cls.conn, cls.cfg, str(SAMPLES / "horsai_events_2026-12-06.html"), today=TODAY)
        compute_all(cls.conn, cls.cfg, W47)
        compute_all(cls.conn, cls.cfg, W48)
        cls.server = serve(cls.conn, cls.cfg, "127.0.0.1", 0)
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.conn.close()

    def tearDown(self):
        pass  # the shared class connection must outlive individual tests

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_health(self):
        status, body = self.get("/api/health")
        self.assertEqual((status, body["status"]), (200, "ok"))

    def test_rankings(self):
        status, body = self.get("/api/rankings/riders?window=ytd&week=2026-11-25&limit=3")
        self.assertEqual(status, 200)
        self.assertEqual(body["snapshot"]["week_end"], "2026-11-29")
        self.assertEqual(len(body["entries"]), 3)
        top = body["entries"][0]
        self.assertEqual((top["position"], top["name"], top["currency"]), (1, "Pieter van Aalst", "EUR"))
        self.assertEqual(top["movement"], 3)
        status, body = self.get("/api/rankings/horses?window=week")
        self.assertEqual(status, 200)
        self.assertEqual(self.get("/api/rankings/riders?window=forever")[0], 400)
        self.assertEqual(self.get("/api/rankings/riders?week=2020-01-01")[0], 404)

    def test_entity_detail_includes_sources(self):
        _, search = self.get("/api/search?q=reyes")
        rid = search["riders"][0]["id"]
        status, body = self.get(f"/api/riders/{rid}")
        self.assertEqual(status, 200)
        gva = next(r for r in body["results"] if r["competition"] == "Geneva Synthetic Indoor")
        self.assertEqual(set(gva["sources"].split(",")), {"results_json", "partner_results_csv"})
        self.assertEqual(gva["prize"], "150000.00")
        self.assertTrue(body["ranking_history"])
        self.assertEqual(self.get("/api/riders/99999")[0], 404)

    def test_schedule_and_changes(self):
        _, events = self.get("/api/schedule?from=2026-12-01&days=120")
        self.assertNotIn("Cairo Synthetic Desert Cup", [e["name"] for e in events])
        _, changes = self.get("/api/schedule/changes?since=2000-01-01")
        self.assertIn("removed", {c["change_type"] for c in changes})

    def test_quality_imports_errors_review_legacy_jobs(self):
        for path in ("/api/quality", "/api/imports", "/api/errors", "/api/review-queue", "/api/legacy",
                     "/api/jobs", "/api/sources", "/api/rankings/snapshots"):
            status, _ = self.get(path)
            self.assertEqual(status, 200, path)
        _, q = self.get("/api/quality?days=30")
        self.assertEqual(q["completeness"]["results_with_source_conflicts"], 1)
        self.assertEqual(q["identity_review_open"], {"rider": 1})
        self.assertEqual(self.get("/api/errors?severity=bogus")[0], 400)

    def test_read_only_and_dashboard(self):
        req = urllib.request.Request(self.base + "/api/rankings/riders", method="POST", data=b"{}")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 405)
        with urllib.request.urlopen(self.base + "/") as r:
            self.assertIn(b"Hiplando Stats", r.read())
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.base + "/../hiplando/db.py")
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(self.get("/api/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
