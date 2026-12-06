"""Adapter registry: maps adapter names used in config/CLI to classes."""

from .base import Adapter, AdapterError, LegacyRankingRecord, ResultRecord, ScheduleRecord
from .legacy import FxCsvAdapter, HiplandoLegacyAdapter
from .results import CsvResultsAdapter, JsonResultsAdapter
from .schedule import CsvEventsAdapter, HtmlEventsAdapter, JsonEventsAdapter

REGISTRY = {
    cls.name: cls
    for cls in (
        CsvResultsAdapter, JsonResultsAdapter, HtmlEventsAdapter, JsonEventsAdapter, CsvEventsAdapter,
        HiplandoLegacyAdapter, FxCsvAdapter,
    )
}


def get_adapter(name: str, options=None) -> Adapter:
    try:
        return REGISTRY[name](options)
    except KeyError:
        raise AdapterError(f"unknown adapter '{name}'; known: {', '.join(sorted(REGISTRY))}") from None


def guess_adapter(path, kind: str) -> str:
    suffix = str(path).lower().rsplit(".", 1)[-1]
    if kind == "results":
        return "json_results" if suffix == "json" else "csv_results"
    if kind == "schedule":
        return {"json": "json_events", "csv": "csv_events"}.get(suffix, "html_events")
    if kind == "legacy":
        return "hiplando_legacy"
    if kind == "fx":
        return "fx_csv"
    raise AdapterError(f"unknown source kind '{kind}'")


__all__ = [
    "Adapter", "AdapterError", "ResultRecord", "ScheduleRecord", "LegacyRankingRecord", "REGISTRY",
    "get_adapter", "guess_adapter",
]
