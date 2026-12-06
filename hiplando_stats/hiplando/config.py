"""Settings: JSON file merged over defaults, with environment overrides for paths."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: Dict[str, Any] = {
    "database": str(PROJECT_ROOT / "var" / "hiplando_stats.db"),
    "base_currency": "EUR",
    "fx_max_staleness_days": 31,
    "rankings": {"top_n": 100, "windows": ["week", "ytd", "rolling_52w"], "method_version": "prize-money-v1"},
    "identity": {"auto_merge_threshold": 0.95, "review_threshold": 0.85},
    "validation": {"max_event_days": 14, "max_prize_single_result": "5000000"},
    "api": {"host": "127.0.0.1", "port": 8765},
    "fetch": {
        # Live network collection is off unless explicitly enabled for an authorized source.
        "allow_live_fetch": False,
        "user_agent": "HiplandoStatsBot/1.0 (+contact via site operator)",
        "min_interval_seconds": 10,
        "timeout_seconds": 30,
    },
    "sources": {
        "horsai_events": {
            "name": "Horsai events calendar",
            "kind": "schedule",
            "base_url": "https://horsai.co/events",
            "access_policy": "sample_only",
            "adapter": "html_events",
            "license_note": "Use only with permission of horsai.co; robots.txt is checked before any live fetch.",
        },
        "hiplando_legacy": {
            "name": "Existing Hiplando jumping stats",
            "kind": "legacy",
            "base_url": "https://hiplando-jumping-stats.hiplando-2201.chatgpt.site",
            "access_policy": "authorized_file",
            "adapter": "hiplando_legacy",
            "license_note": "Hiplando's own published statistics; preserved read-only, never overwritten.",
        },
        "results_csv": {
            "name": "Authorized results file (CSV)",
            "kind": "results",
            "access_policy": "authorized_file",
            "adapter": "csv_results",
        },
        "results_json": {
            "name": "Authorized results feed (JSON)",
            "kind": "results",
            "access_policy": "authorized_file",
            "adapter": "json_results",
        },
        "partner_results_csv": {
            "name": "Partner federation results (CSV)",
            "kind": "results",
            "access_policy": "authorized_file",
            "adapter": "csv_results",
        },
        "fx_rates": {
            "name": "FX reference rates",
            "kind": "fx",
            "access_policy": "authorized_file",
            "adapter": "fx_csv",
        },
    },
    "inbox": {
        "results_dir": str(PROJECT_ROOT / "var" / "inbox" / "results"),
        "schedule_dir": str(PROJECT_ROOT / "var" / "inbox" / "schedule"),
        "processed_dir": str(PROJECT_ROOT / "var" / "processed"),
    },
    "jobs": [
        {"name": "daily_schedule", "task": "import_schedule", "cron": "15 5 * * *", "params": {"source": "horsai_events"}},
        {"name": "results_inbox", "task": "import_results_inbox", "cron": "0 */3 * * *", "params": {}},
        {"name": "weekly_rankings", "task": "compute_rankings", "cron": "30 6 * * 1", "params": {}},
        {"name": "daily_quality_report", "task": "quality_report", "cron": "45 6 * * *", "params": {}},
    ],
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load(path: Optional[str] = None) -> Dict[str, Any]:
    path = path or os.environ.get("HIPLANDO_CONFIG")
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        cfg = _deep_merge(cfg, json.loads(Path(path).read_text(encoding="utf-8")))
    if os.environ.get("HIPLANDO_DB"):
        cfg["database"] = os.environ["HIPLANDO_DB"]
    return cfg
