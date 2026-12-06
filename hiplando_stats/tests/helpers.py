from __future__ import annotations

import copy
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hiplando import config as config_mod  # noqa: E402
from hiplando import db as dbmod  # noqa: E402

SAMPLES = ROOT / "samples"
TODAY = date(2026, 12, 6)


def make_db(tmpdir=None):
    cfg = copy.deepcopy(config_mod.DEFAULTS)
    cfg["database"] = ":memory:"
    if tmpdir:
        cfg["inbox"] = {
            "results_dir": str(Path(tmpdir) / "inbox" / "results"),
            "schedule_dir": str(Path(tmpdir) / "inbox" / "schedule"),
            "processed_dir": str(Path(tmpdir) / "processed"),
        }
    conn = track(dbmod.connect(":memory:"))
    dbmod.migrate(conn)
    return conn, cfg


_OPEN = []


def track(conn):
    _OPEN.append(conn)
    return conn


class DbTestCase(unittest.TestCase):
    def tearDown(self):
        while _OPEN:
            _OPEN.pop().close()


def load_fx(conn, cfg):
    from hiplando.importer import import_fx

    return import_fx(conn, cfg, str(SAMPLES / "fx_rates.csv"))


def load_all_results(conn, cfg):
    from hiplando.importer import ResultImporter

    load_fx(conn, cfg)
    imp = ResultImporter(conn, cfg, today=TODAY)
    return [
        imp.import_file(str(SAMPLES / "results_2026_w47.csv"), "results_csv"),
        imp.import_file(str(SAMPLES / "results_2026_w48.json"), "results_json"),
        imp.import_file(str(SAMPLES / "results_2026_w48_partner.csv"), "partner_results_csv"),
    ]


def scalar(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]
