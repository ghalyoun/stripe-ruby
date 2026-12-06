import sqlite3
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from helpers import SAMPLES, TODAY, DbTestCase, load_all_results, load_fx, make_db, scalar, track

from hiplando import db as dbmod
from hiplando import normalize as N
from hiplando.adapters.base import ResultRecord
from hiplando.currency import CurrencyError, FxTable, parse_amount, parse_money, to_minor
from hiplando.identity import IdentityResolver, similarity
from hiplando.importer import ResultImporter, import_legacy
from hiplando.validation import ValidationConfig, validate


class MigrationTests(DbTestCase):
    def test_migrations_apply_once_and_are_idempotent(self):
        conn, _ = make_db()
        self.assertEqual(dbmod.schema_version(conn),
                         ["001_core", "002_rankings", "003_schedule", "004_quality_legacy_jobs"])
        self.assertEqual(dbmod.migrate(conn), [])

    def test_modified_migration_is_refused(self):
        conn, _ = make_db()
        conn.execute("UPDATE schema_migrations SET checksum = 'x' WHERE version = '001_core'")
        with self.assertRaises(RuntimeError):
            dbmod.migrate(conn)

    def test_migration_is_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "001_ok.sql").write_text("CREATE TABLE a (x INTEGER);")
            Path(d, "002_bad.sql").write_text("CREATE TABLE b (x INTEGER);\nCREATE TABLE a (x INTEGER);")
            conn = track(dbmod.connect(":memory:"))
            with self.assertRaises(sqlite3.OperationalError):
                dbmod.migrate(conn, Path(d))
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("a", tables)
            self.assertNotIn("b", tables)
            self.assertEqual(dbmod.schema_version(conn), ["001_ok"])


class NormalizeTests(DbTestCase):
    def test_person_names(self):
        self.assertEqual(N.normalize_person_name("HADDAD, Lina"), "lina haddad")
        self.assertEqual(N.normalize_person_name("Brandt, Sofía"), "sofia brandt")
        self.assertEqual(N.normalize_person_name("Omar Al-Fayez"), "omar al fayez")
        self.assertEqual(N.display_person_name("MOREAU, Clara"), "Clara Moreau")

    def test_horse_names_drop_country_suffix(self):
        self.assertEqual(N.normalize_horse_name("Desert Wind (KSA)"), "desert wind")
        self.assertEqual(N.display_horse_name("Desert Wind (KSA)"), "Desert Wind")

    def test_countries_and_dates(self):
        self.assertEqual(N.normalize_country("DE"), "GER")
        self.assertEqual(N.normalize_country("Saudi Arabia"), "KSA")
        self.assertEqual(N.normalize_country("Jordan"), "JOR")
        self.assertIsNone(N.normalize_country("Atlantis"))
        self.assertEqual(N.parse_date("29.11.2026"), date(2026, 11, 29))
        self.assertEqual(N.parse_date("2026-11-29T10:00:00Z"), date(2026, 11, 29))
        self.assertIsNone(N.parse_date("not a date"))


class CurrencyTests(DbTestCase):
    def test_amount_formats(self):
        self.assertEqual(parse_amount("12,500.00"), Decimal("12500.00"))
        self.assertEqual(parse_amount("12.500,50"), Decimal("12500.50"))
        self.assertEqual(parse_amount("330'000"), Decimal("330000"))
        self.assertEqual(parse_amount("12 500"), Decimal("12500"))
        self.assertEqual(parse_amount("1.5"), Decimal("1.5"))
        self.assertEqual(parse_money("€ 2.500"), (Decimal("2500"), "EUR"))
        self.assertEqual(parse_money("40000 SAR"), (Decimal("40000"), "SAR"))

    def test_minor_units_respect_currency_exponent(self):
        self.assertEqual(to_minor(Decimal("10.005"), "EUR"), 1001)
        self.assertEqual(to_minor(Decimal("1000"), "JPY"), 1000)
        self.assertEqual(to_minor(Decimal("1.2345"), "KWD"), 1235)

    def test_conversion_uses_latest_rate_on_or_before_date(self):
        conn, cfg = make_db()
        load_fx(conn, cfg)
        fx = FxTable(conn, "EUR", 31)
        conv = fx.convert(to_minor(Decimal("330000"), "SAR"), "SAR", date(2026, 11, 22))
        self.assertEqual(conv.rate_date, date(2026, 11, 16))
        self.assertEqual(conv.base_minor, to_minor(Decimal("330000") / Decimal("4.0910"), "EUR"))
        self.assertEqual(fx.convert(12345, "EUR", date(2026, 1, 1)).base_minor, 12345)

    def test_missing_or_stale_rate_raises(self):
        conn, cfg = make_db()
        load_fx(conn, cfg)
        fx = FxTable(conn, "EUR", 31)
        with self.assertRaises(CurrencyError):
            fx.convert(100, "JPY", date(2026, 11, 22))
        with self.assertRaises(CurrencyError):
            fx.convert(100, "USD", date(2026, 1, 1))
        with self.assertRaises(CurrencyError):
            fx.convert(100, "USD", date(2027, 3, 1))

    def test_invalid_fx_row_is_logged_not_stored(self):
        conn, cfg = make_db()
        res = load_fx(conn, cfg)
        self.assertEqual(res["rejected"], 1)
        self.assertEqual(scalar(conn, "SELECT COUNT(*) FROM fx_rates WHERE currency = 'XXX'"), 0)
        self.assertEqual(scalar(conn, "SELECT COUNT(*) FROM error_log WHERE code = 'fx_row_invalid'"), 1)


def _rec(**kw):
    base = dict(competition_name="Test Show", competition_start="2026-11-19", competition_end="2026-11-22",
                venue="Lyon", venue_country="FRA", level="CSI4*", class_name="GP", class_date="2026-11-22",
                rider_name="Ann Rider", rider_country="FRA", horse_name="Horse", rank=1, prize=1000, currency="EUR")
    base.update(kw)
    return ResultRecord(**base)


class ValidationTests(DbTestCase):
    cfg = ValidationConfig()

    def rules(self, **kw):
        return {(i.rule, i.severity) for i in validate(_rec(**kw), self.cfg, TODAY).issues}

    def test_valid_record(self):
        self.assertEqual(self.rules(), set())

    def test_errors(self):
        self.assertIn(("required_field", "error"), self.rules(horse_name=""))
        self.assertIn(("prize_status_conflict", "error"), self.rules(status="EL", rank=None, prize=500))
        self.assertIn(("currency_unknown", "error"), self.rules(currency="XYZ"))
        self.assertIn(("prize_range", "error"), self.rules(prize=-5))
        self.assertIn(("future_result", "error"), self.rules(class_date="2026-12-24", competition_end="2026-12-24"))
        self.assertIn(("date_range", "error"), self.rules(competition_end="2026-11-01"))
        self.assertIn(("discipline", "error"), self.rules(discipline="dressage"))
        self.assertIn(("prize_exceeds_class_total", "error"), self.rules(prize=5000, class_prize_total=4000))
        self.assertIn(("rank_format", "error"), self.rules(rank="first"))
        self.assertIn(("time_range", "error"), self.rules(time_seconds=-1))

    def test_warnings(self):
        self.assertIn(("class_date_outside_event", "warning"), self.rules(class_date="2026-11-25"))
        self.assertIn(("rank_status_conflict", "warning"), self.rules(status="RET", rank=3, prize=0))
        self.assertIn(("country_unknown", "warning"), self.rules(rider_country="Atlantis"))

    def test_status_in_rank_column(self):
        parsed = validate(_rec(rank="EL", prize=0), self.cfg, TODAY)
        self.assertEqual(parsed.status, "eliminated")
        self.assertFalse(parsed.has_errors)


class IdentityTests(DbTestCase):
    def setUp(self):
        self.conn, self.cfg = make_db()
        self.conn.execute("INSERT INTO sources(id, code, name, kind) VALUES (1, 's', 'S', 'results'), (2, 't', 'T', 'results')")
        self.r = IdentityResolver(self.conn)

    def test_exact_alias_and_accents(self):
        a = self.r.resolve_rider("Sofia Brandt", "GER", 1)
        b = self.r.resolve_rider("BRANDT, Sofía", "DE", 2)
        self.assertEqual(a.entity_id, b.entity_id)
        self.assertEqual(b.method, "exact")

    def test_fei_id_beats_name(self):
        a = self.r.resolve_rider("Lina Haddad", "KSA", 1, fei_id="F1")
        b = self.r.resolve_rider("L. Haddad-Smith", "KSA", 2, fei_id="F1")
        self.assertEqual((a.entity_id, b.method), (b.entity_id, "external_id"))

    def test_different_fei_ids_never_merge(self):
        a = self.r.resolve_horse("Cornet", 1, fei_id="H1")
        b = self.r.resolve_horse("Cornet", 1, fei_id="H2")
        self.assertNotEqual(a.entity_id, b.entity_id)

    def test_same_name_different_country_is_different_rider(self):
        a = self.r.resolve_rider("John Smith", "GBR", 1)
        b = self.r.resolve_rider("John Smith", "USA", 1)
        self.assertNotEqual(a.entity_id, b.entity_id)

    def test_source_reference(self):
        a = self.r.resolve_horse("Amira", 1, source_ref="h-77")
        b = self.r.resolve_horse("Amira II", 1, source_ref="h-77")
        self.assertEqual(a.entity_id, b.entity_id)

    def test_fuzzy_auto_merge_and_review_queue(self):
        a = self.r.resolve_rider("Pieter van Aalst", "NED", 1)
        b = self.r.resolve_rider("Peter van Aalst", "NED", 2)
        self.assertEqual((b.entity_id, b.method), (a.entity_id, "fuzzy"))
        c = self.r.resolve_rider("James Whitfield", "GBR", 1)
        d = self.r.resolve_rider("Jamie Whitfield", "GBR", 2)
        self.assertNotEqual(c.entity_id, d.entity_id)
        self.assertEqual(d.review_candidate, c.entity_id)
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM identity_review_queue WHERE status='open'"), 1)

    def test_similarity_is_order_insensitive(self):
        self.assertEqual(similarity("haddad lina", "lina haddad"), 1.0)

    def test_merge_repoints_results_and_keeps_history(self):
        conn, cfg = make_db()
        load_all_results(conn, cfg)
        james = scalar(conn, "SELECT id FROM riders WHERE display_name = 'James Whitfield'")
        jamie = scalar(conn, "SELECT id FROM riders WHERE display_name = 'Jamie Whitfield'")
        review_id = scalar(conn, "SELECT id FROM identity_review_queue WHERE new_entity_id = ?", (jamie,))
        IdentityResolver(conn).merge("rider", jamie, james)
        self.assertEqual(scalar(conn, "SELECT COUNT(*) FROM results WHERE rider_id = ?", (jamie,)), 0)
        self.assertEqual(scalar(conn, "SELECT COUNT(*) FROM results WHERE rider_id = ?", (james,)), 2)
        self.assertEqual(scalar(conn, "SELECT merged_into_id FROM riders WHERE id = ?", (jamie,)), james)
        self.assertEqual(scalar(conn, "SELECT status FROM identity_review_queue WHERE id = ?", (review_id,)), "merged")
        # The alias now resolves straight to the surviving identity.
        res = IdentityResolver(conn).resolve_rider("Jamie Whitfield", "GBR", 1)
        self.assertEqual(res.entity_id, james)


class ImportTests(DbTestCase):
    def setUp(self):
        self.conn, self.cfg = make_db()
        self.runs = load_all_results(self.conn, self.cfg)

    def test_counts(self):
        w47, w48, partner = self.runs
        self.assertEqual((w47["inserted"], w47["duplicates"], w47["rejected"]), (12, 1, 3))
        self.assertEqual((w48["inserted"], w48["rejected"]), (11, 1))
        self.assertEqual((partner["inserted"], partner["duplicates"], partner["rejected"]), (1, 5, 1))
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM results"), 24)

    def test_reimport_same_file_is_skipped(self):
        res = ResultImporter(self.conn, self.cfg, today=TODAY).import_file(
            str(SAMPLES / "results_2026_w47.csv"), "results_csv")
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM results"), 24)

    def test_same_records_in_new_file_are_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            copy_path = Path(d, "copy.csv")
            content = (SAMPLES / "results_2026_w47.csv").read_text()
            copy_path.write_text(content.replace("\n", "\r\n"))
            res = ResultImporter(self.conn, self.cfg, today=TODAY).import_file(str(copy_path), "results_csv")
        self.assertEqual(res["inserted"], 0)
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM results"), 24)

    def test_cross_source_attribution_and_conflict(self):
        reyes = scalar(self.conn, """SELECT r.id FROM results r JOIN riders ri ON ri.id = r.rider_id
                                     JOIN competition_classes c ON c.id = r.class_id
                                     WHERE ri.display_name = 'Daniel Reyes' AND c.class_date = '2026-11-29'""")
        sources = {r[0]: r[1] for r in self.conn.execute(
            "SELECT s.code, a.agrees FROM result_attributions a JOIN sources s ON s.id = a.source_id WHERE result_id = ?",
            (reyes,))}
        self.assertEqual(sources, {"results_json": 1, "partner_results_csv": 0})
        # First reported value is kept; the disagreement is logged for review.
        self.assertEqual(scalar(self.conn, "SELECT prize_minor FROM results WHERE id = ?", (reyes,)), 15000000)
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM error_log WHERE code = 'conflicting_duplicate'"), 1)

    def test_rejections_are_recorded_with_raw_payload(self):
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM raw_records WHERE outcome = 'rejected'"), 5)
        rules = {r[0] for r in self.conn.execute("SELECT rule FROM validation_issues WHERE severity = 'error'")}
        self.assertEqual(rules, {"prize_status_conflict", "currency_unknown", "required_field", "discipline",
                                 "future_result"})

    def test_currency_normalized_to_base(self):
        row = self.conn.execute(
            "SELECT prize_minor, prize_currency, prize_base_minor, fx_rate FROM results r JOIN riders ri"
            " ON ri.id = r.rider_id WHERE ri.display_name = 'Lina Haddad' AND prize_currency = 'QAR' AND rank = 1"
        ).fetchone()
        self.assertEqual(row["fx_rate"], "3.9610")
        self.assertEqual(row["prize_base_minor"], to_minor(Decimal(495000) / Decimal("3.9610"), "EUR"))

    def test_identity_resolution_across_formats(self):
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM riders WHERE display_name LIKE '%Haddad%'"), 1)
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM horses WHERE normalized_name = 'desert wind'"), 1)
        self.assertEqual(scalar(self.conn, "SELECT birth_year FROM horses WHERE normalized_name = 'desert wind'"), 2014)
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM competitions"), 4)

    def test_bad_file_is_logged_as_failed_run(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "bad.csv")
            p.write_text("foo,bar\n1,2\n")
            res = ResultImporter(self.conn, self.cfg).import_file(str(p), "results_csv")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(scalar(self.conn, "SELECT COUNT(*) FROM error_log WHERE code = 'AdapterError'"), 1)


class LegacyTests(DbTestCase):
    def test_legacy_rows_preserved_and_read_only(self):
        conn, cfg = make_db()
        load_all_results(conn, cfg)
        res = import_legacy(conn, cfg, str(SAMPLES / "hiplando_legacy_rankings.csv"))
        self.assertEqual(res["inserted"], 7)
        again = import_legacy(conn, cfg, str(SAMPLES / "hiplando_legacy_rankings.csv"))
        self.assertEqual((again["inserted"], again["duplicates"]), (0, 7))
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE legacy_hiplando_rankings SET prize_money = '0'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM legacy_hiplando_rankings")
        self.assertEqual(scalar(conn, "SELECT prize_money FROM legacy_hiplando_rankings WHERE name = 'Lina Haddad'"),
                         "412500.00")
        self.assertIsNone(scalar(conn, "SELECT matched_entity_id FROM legacy_hiplando_rankings"
                                       " WHERE name = 'Legacy-Only Rider'"))
        self.assertIsNotNone(scalar(conn, "SELECT matched_entity_id FROM legacy_hiplando_rankings"
                                          " WHERE name = 'Desert Wind'"))


if __name__ == "__main__":
    unittest.main()
