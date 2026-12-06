"""Common adapter interface and the canonical records adapters produce."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


@dataclass
class ResultRecord:
    """One rider/horse combination's outcome in one class, in source-neutral form.

    Fields are kept as close to the source as possible (strings allowed); parsing
    and validation happen centrally so every adapter is judged by the same rules.
    """

    competition_name: str
    competition_start: Any
    competition_end: Any
    venue: Optional[str]
    venue_country: Optional[str]
    level: Optional[str]
    class_name: str
    class_date: Any
    rider_name: str
    rider_country: Optional[str]
    horse_name: str
    rank: Any = None
    status: Optional[str] = None
    faults: Any = None
    time_seconds: Any = None
    prize: Any = None
    currency: Optional[str] = None
    class_prize_total: Any = None
    class_height_cm: Any = None
    discipline: Optional[str] = "show_jumping"
    rider_fei_id: Optional[str] = None
    horse_fei_id: Optional[str] = None
    rider_source_ref: Optional[str] = None
    horse_source_ref: Optional[str] = None
    horse_birth_year: Any = None
    record_key: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def content_hash(self) -> str:
        """Hash of the source payload; identical records from the same source hash identically."""
        payload = self.raw or {k: v for k, v in asdict(self).items() if k != "raw"}
        # Keys starting with "_" are positional metadata (e.g. line numbers), not content.
        payload = {k: v for k, v in payload.items() if not str(k).startswith("_")}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


@dataclass
class ScheduleRecord:
    external_key: Optional[str]
    name: str
    start_date: Any
    end_date: Any = None
    venue: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    level: Optional[str] = None
    status: Optional[str] = None
    url: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LegacyRankingRecord:
    entity_type: str
    period_label: str
    position: Any
    name: str
    country: Optional[str]
    prize_money: Any
    currency: Optional[str]
    raw: Dict[str, Any] = field(default_factory=dict)


class AdapterError(Exception):
    """The input as a whole could not be read (as opposed to one bad record)."""


class Adapter:
    """Reads one source format. Subclasses implement `records`."""

    name = "base"
    kind = "results"

    def __init__(self, options: Optional[Dict[str, Any]] = None):
        self.options = options or {}
        self.parse_errors: List[Dict[str, Any]] = []

    def records(self, path: Path) -> Iterator[Any]:
        raise NotImplementedError

    def note_parse_error(self, location: str, message: str, raw: Any = None) -> None:
        self.parse_errors.append({"location": location, "message": message, "raw": raw})


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
