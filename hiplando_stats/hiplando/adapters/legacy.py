"""Readers for existing Hiplando datasets and for FX rate files."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Iterator

from .base import Adapter, AdapterError, LegacyRankingRecord


class HiplandoLegacyAdapter(Adapter):
    """Existing Hiplando ranking exports (CSV or JSON). Read verbatim; never modified."""

    name = "hiplando_legacy"
    kind = "legacy"

    def records(self, path: Path) -> Iterator[LegacyRankingRecord]:
        path = Path(path)
        if path.suffix.lower() == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise AdapterError(f"cannot read {path}: {exc}") from exc
            rows = data.get("rankings", data) if isinstance(data, dict) else data
        else:
            with open(path, newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
        for row in rows:
            norm = {k.strip().lower(): v for k, v in row.items()}
            entity = (norm.get("type") or norm.get("entity_type") or self.options.get("entity_type") or "").lower()
            if entity in ("riders", "athlete"):
                entity = "rider"
            if entity == "horses":
                entity = "horse"
            yield LegacyRankingRecord(
                entity_type=entity,
                period_label=str(norm.get("period") or norm.get("week") or norm.get("period_label") or ""),
                position=norm.get("rank") or norm.get("position"),
                name=norm.get("name") or norm.get("rider") or norm.get("horse") or "",
                country=norm.get("country") or norm.get("nation"),
                prize_money=norm.get("prize_money") or norm.get("prize") or norm.get("earnings"),
                currency=norm.get("currency"),
                raw=row,
            )


class FxCsvAdapter(Adapter):
    """CSV with columns date,currency,units_per_base (units of currency for 1 base unit)."""

    name = "fx_csv"
    kind = "fx"

    def records(self, path: Path):
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                yield {k.strip().lower(): (v or "").strip() for k, v in row.items()}
