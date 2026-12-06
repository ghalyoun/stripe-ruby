"""Result import adapters: flat CSV (configurable columns) and nested JSON."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, Iterator

from .base import Adapter, AdapterError, ResultRecord

# Canonical field -> header names seen in exports. Matching is case/space-insensitive.
DEFAULT_CSV_COLUMNS: Dict[str, tuple] = {
    "competition_name": ("competition", "event", "show", "competition_name"),
    "competition_start": ("start_date", "event_start", "competition_start", "from"),
    "competition_end": ("end_date", "event_end", "competition_end", "to"),
    "venue": ("venue", "location", "place"),
    "venue_country": ("venue_country", "event_country", "nation_of_event"),
    "level": ("level", "category", "stars"),
    "class_name": ("class", "class_name", "competition_class", "prize_name"),
    "class_date": ("class_date", "date"),
    "class_height_cm": ("height", "height_cm"),
    "class_prize_total": ("class_prize_total", "purse", "total_prize"),
    "rider_name": ("rider", "athlete", "rider_name"),
    "rider_country": ("nation", "rider_country", "nf", "country"),
    "rider_fei_id": ("rider_fei_id", "athlete_fei_id", "fei_id_rider"),
    "horse_name": ("horse", "horse_name"),
    "horse_fei_id": ("horse_fei_id", "fei_id_horse"),
    "horse_birth_year": ("horse_birth_year", "yob"),
    "rank": ("rank", "position", "place_rank", "pos"),
    "status": ("status", "result_status"),
    "faults": ("faults", "penalties", "pen"),
    "time_seconds": ("time", "time_seconds"),
    "prize": ("prize", "prize_money", "winnings", "money"),
    "currency": ("currency", "ccy"),
    "discipline": ("discipline",),
    "record_key": ("result_id", "id", "record_id"),
}


def _key(header: str) -> str:
    return header.strip().lower().replace(" ", "_").replace("-", "_")


class CsvResultsAdapter(Adapter):
    """Flat one-row-per-result CSV. Override columns with options["columns"]."""

    name = "csv_results"

    def records(self, path: Path) -> Iterator[ResultRecord]:
        columns = dict(DEFAULT_CSV_COLUMNS)
        for canonical, header in (self.options.get("columns") or {}).items():
            columns[canonical] = (header,)
        delimiter = self.options.get("delimiter")
        try:
            fh = open(path, newline="", encoding=self.options.get("encoding", "utf-8-sig"))
        except OSError as exc:
            raise AdapterError(f"cannot open {path}: {exc}") from exc
        with fh:
            sample = fh.read(4096)
            fh.seek(0)
            if delimiter is None:
                try:
                    delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
                except csv.Error:
                    delimiter = ","
            reader = csv.DictReader(fh, delimiter=delimiter)
            if not reader.fieldnames:
                raise AdapterError(f"{path} has no header row")
            header_map = {_key(h): h for h in reader.fieldnames}
            resolved = {}
            for canonical, names in columns.items():
                for n in names:
                    if _key(n) in header_map:
                        resolved[canonical] = header_map[_key(n)]
                        break
            missing = [c for c in ("competition_name", "rider_name", "horse_name") if c not in resolved]
            if missing:
                raise AdapterError(f"{path} lacks required columns: {', '.join(missing)}")
            for lineno, row in enumerate(reader, start=2):
                if not any((v or "").strip() for v in row.values()):
                    continue
                values = {c: (row.get(h) or "").strip() or None for c, h in resolved.items()}
                values.setdefault("class_name", values.get("competition_name"))
                values.setdefault("competition_start", values.get("class_date"))
                try:
                    yield ResultRecord(
                        competition_end=values.pop("competition_end", None),
                        venue=values.pop("venue", None),
                        venue_country=values.pop("venue_country", None),
                        level=values.pop("level", None),
                        rider_country=values.pop("rider_country", None),
                        class_date=values.pop("class_date", None),
                        raw={"_line": lineno, **row},
                        **values,
                    )
                except TypeError as exc:
                    self.note_parse_error(f"line {lineno}", str(exc), row)


class JsonResultsAdapter(Adapter):
    """Nested JSON: {"competitions": [{..., "classes": [{..., "results": [...]}]}]}."""

    name = "json_results"

    def records(self, path: Path) -> Iterator[ResultRecord]:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AdapterError(f"cannot read {path}: {exc}") from exc
        comps = data.get("competitions") if isinstance(data, dict) else data
        if not isinstance(comps, list):
            raise AdapterError(f"{path}: expected a 'competitions' list")
        default_ccy = data.get("currency") if isinstance(data, dict) else None
        for ci, comp in enumerate(comps):
            for ki, cls in enumerate(comp.get("classes") or []):
                class_total = cls.get("prize_total")
                if isinstance(class_total, dict):
                    class_total = class_total.get("amount")
                for ri, res in enumerate(cls.get("results") or []):
                    rider = res.get("rider") or {}
                    horse = res.get("horse") or {}
                    if isinstance(rider, str):
                        rider = {"name": rider}
                    if isinstance(horse, str):
                        horse = {"name": horse}
                    prize = res.get("prize")
                    currency = res.get("currency") or cls.get("currency") or comp.get("currency") or default_ccy
                    if isinstance(prize, dict):
                        currency = prize.get("currency") or currency
                        prize = prize.get("amount")
                    raw = {"competition": {k: v for k, v in comp.items() if k != "classes"},
                           "class": {k: v for k, v in cls.items() if k != "results"}, "result": res}
                    yield ResultRecord(
                        competition_name=comp.get("name"),
                        competition_start=comp.get("start_date"),
                        competition_end=comp.get("end_date"),
                        venue=comp.get("venue"),
                        venue_country=comp.get("country"),
                        level=comp.get("level"),
                        discipline=comp.get("discipline", "show_jumping"),
                        class_name=cls.get("name"),
                        class_date=cls.get("date"),
                        class_height_cm=cls.get("height_cm"),
                        class_prize_total=class_total,
                        rider_name=rider.get("name"),
                        rider_country=rider.get("nation") or rider.get("country"),
                        rider_fei_id=rider.get("fei_id"),
                        rider_source_ref=rider.get("id") and str(rider.get("id")),
                        horse_name=horse.get("name"),
                        horse_fei_id=horse.get("fei_id"),
                        horse_source_ref=horse.get("id") and str(horse.get("id")),
                        horse_birth_year=horse.get("birth_year"),
                        rank=res.get("rank"),
                        status=res.get("status"),
                        faults=res.get("faults"),
                        time_seconds=res.get("time"),
                        prize=prize,
                        currency=currency,
                        record_key=res.get("id") and str(res.get("id")),
                        raw=raw,
                    )
