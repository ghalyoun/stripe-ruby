"""Competition schedule adapters.

The horsai.co events page could not be inspected from the build environment, so the
HTML adapter reads the most common machine-readable form an events page carries:
schema.org Event JSON-LD. Plain JSON and CSV exports are also accepted. Once access
to the live page is authorized, verify its markup against `HtmlEventsAdapter` and
add a selector-based parser if it does not publish JSON-LD.
"""

from __future__ import annotations

import csv
import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, Iterator, List

from .base import Adapter, AdapterError, ScheduleRecord


def _record_from_mapping(item: Dict[str, Any]) -> ScheduleRecord:
    location = item.get("location") or {}
    if isinstance(location, list):
        location = location[0] if location else {}
    if isinstance(location, str):
        location = {"name": location}
    address = location.get("address") or {}
    if isinstance(address, str):
        address = {"addressLocality": address}
    status = item.get("status") or item.get("eventStatus") or ""
    status = str(status).rsplit("/", 1)[-1]
    return ScheduleRecord(
        external_key=str(item.get("id") or item.get("@id") or item.get("identifier") or item.get("url") or "") or None,
        name=item.get("name") or item.get("title") or "",
        start_date=item.get("start_date") or item.get("startDate"),
        end_date=item.get("end_date") or item.get("endDate"),
        venue=item.get("venue") or location.get("name"),
        city=item.get("city") or address.get("addressLocality"),
        country=item.get("country") or address.get("addressCountry"),
        level=item.get("level") or item.get("category") or item.get("superEvent"),
        status=status,
        url=item.get("url"),
        raw=item,
    )


class JsonEventsAdapter(Adapter):
    name = "json_events"
    kind = "schedule"

    def records(self, path: Path) -> Iterator[ScheduleRecord]:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AdapterError(f"cannot read {path}: {exc}") from exc
        items = data.get("events") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise AdapterError(f"{path}: expected an 'events' list")
        for item in items:
            yield _record_from_mapping(item)


class CsvEventsAdapter(Adapter):
    name = "csv_events"
    kind = "schedule"

    def records(self, path: Path) -> Iterator[ScheduleRecord]:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                yield _record_from_mapping({k.strip().lower(): (v or "").strip() or None for k, v in row.items()})


class _JsonLdCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks: List[str] = []
        self._in = False
        self._buf: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type", "").lower() == "application/ld+json":
            self._in, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self.blocks.append("".join(self._buf))
            self._in = False

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _walk_events(node: Any) -> Iterator[Dict[str, Any]]:
    if isinstance(node, list):
        for n in node:
            yield from _walk_events(n)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(t and str(t).endswith("Event") for t in types):
            yield node
        for key in ("@graph", "itemListElement", "item", "subEvent"):
            if key in node:
                yield from _walk_events(node[key])


class HtmlEventsAdapter(Adapter):
    name = "html_events"
    kind = "schedule"

    def records(self, path: Path) -> Iterator[ScheduleRecord]:
        html = Path(path).read_text(encoding="utf-8", errors="replace")
        yield from self.parse(html)

    def parse(self, html: str) -> Iterator[ScheduleRecord]:
        collector = _JsonLdCollector()
        collector.feed(html)
        found = 0
        for i, block in enumerate(collector.blocks):
            try:
                data = json.loads(block)
            except json.JSONDecodeError as exc:
                self.note_parse_error(f"json-ld block {i}", str(exc))
                continue
            for event in _walk_events(data):
                found += 1
                yield _record_from_mapping(event)
        if found == 0:
            raise AdapterError("no schema.org Event data found in page; the page layout may have changed")
