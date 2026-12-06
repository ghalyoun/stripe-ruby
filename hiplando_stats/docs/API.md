# Hiplando Stats API

Read-only JSON over HTTP, served by `python3 -m hiplando serve` (default `http://127.0.0.1:8765`).
Every non-GET request returns `405`. Errors are `{"error": "message"}` with status `400` (bad
parameter), `404` (unknown endpoint or record) or `500`.

Money in responses is a decimal **string** in the currency named next to it. Dates are
`YYYY-MM-DD`; timestamps are UTC ISO-8601.

---

## `GET /api/health`

```json
{"status": "ok", "schema_versions": ["001_core", "002_rankings", "003_schedule", "004_quality_legacy_jobs"], "base_currency": "EUR"}
```

## Rankings

### `GET /api/rankings/riders` · `GET /api/rankings/horses`

| Param | Default | Meaning |
|---|---|---|
| `window` | `ytd` | `week` (that ISO week only), `ytd` (1 Jan → week end), `rolling_52w` |
| `week` | latest | Any date in the week wanted; resolved to that week's Sunday |
| `revision` | latest | A specific revision of that week's snapshot |
| `limit` | snapshot `top_n` (100) | Maximum position returned |

```json
{
  "snapshot": {"id": 8, "entity_type": "rider", "ranking_window": "ytd", "week_start": "2026-11-23",
               "week_end": "2026-11-29", "period_start": "2026-01-01", "base_currency": "EUR",
               "top_n": 100, "revision": 1, "method_version": "prize-money-v1",
               "results_hash": "…", "generated_at": "2026-12-06T20:11:33Z"},
  "entries": [
    {"position": 1, "id": 8, "name": "Pieter van Aalst", "country": "NED", "prize_money": "411250.67",
     "currency": "EUR", "results": 2, "wins": 1, "previous_position": 4, "movement": 3}
  ]
}
```

`movement` is positive when the entity climbed since the previous week's snapshot, and `null` when it is new.
Equal totals share a position. Horse entries have `country: null`.
`404` if no snapshot matches.

### `GET /api/rankings/snapshots`

Snapshot index, newest first. Params: `type` (`rider`|`horse`), `window`, `limit` (default 200).

## Riders and horses

### `GET /api/riders/{id}` · `GET /api/horses/{id}`

```json
{
  "rider": {"id": 8, "display_name": "Pieter van Aalst", "normalized_name": "pieter van aalst", "country": "NED",
            "fei_id": "SYN-R-0008", "merged_into_id": null, "created_at": "…"},
  "aliases": ["pieter van aalst"],
  "ranking_history": [{"week_end": "2026-11-29", "ranking_window": "ytd", "revision": 1, "position": 1, "total_base_minor": 41125067}],
  "results": [
    {"id": 19, "class_date": "2026-11-29", "class_name": "Grand Prix", "competition": "Geneva Synthetic Indoor",
     "level": "CSI5*", "venue": "Geneva", "venue_country": "SUI", "rank": 1, "status": "placed",
     "faults": null, "time_seconds": null, "prize": "330000.00", "prize_currency": "CHF",
     "prize_base": "351250.67", "base_currency": "EUR", "fx_rate": "0.9395",
     "rider_id": 8, "rider": "Pieter van Aalst", "horse_id": 9, "horse": "Vivaldi Z",
     "validation_status": "valid", "sources": "results_json,partner_results_csv",
     "prize_minor": 33000000, "prize_base_minor": 35125067}
  ]
}
```

A merged (duplicate) record is still returned by id with `merged_into_id` set; its results live on the surviving record.

### `GET /api/search?q=TEXT`

At least 2 characters. Returns `{"riders": [...], "horses": [...]}` (25 each, merged records excluded).

## Competition schedule

### `GET /api/schedule`

| Param | Default | Meaning |
|---|---|---|
| `from` | today | Events ending on/after this date |
| `to` | `from` + `days` | Events starting on/before this date |
| `days` | 60 | Used when `to` is absent (max 730) |
| `include_removed` | `0` | `1` also returns events that vanished from the source |

Each event: `id, source, external_key, name, venue, city, country, start_date, end_date, level,
status (scheduled|postponed|cancelled|removed), url, first_seen_at, last_seen_at`.

### `GET /api/schedule/changes`

Params: `since` (date, default 7 days ago), `limit` (default 500).
Each change: `event_name, start_date, source, change_type (added|updated|cancelled|postponed|removed|reinstated), field, old_value, new_value, detected_at, snapshot_id`.

## Operations and data quality

| Endpoint | Returns |
|---|---|
| `GET /api/sources` | Registered sources with access policy, licence note and last import time |
| `GET /api/imports?limit=50` | Import runs: origin, file hash, status, seen/inserted/duplicates/rejected/warnings, notes |
| `GET /api/quality?days=7` | Quality report: totals, per-source import stats, rejection rate, validation issues by rule, errors by code, completeness checks, open identity reviews, schedule freshness, currencies used |
| `GET /api/errors?limit=100&severity=` | Error log (`severity`: info, warning, error, critical) |
| `GET /api/review-queue?status=open` | Possible duplicate identities with scores (`open`, `merged`, `rejected`) |
| `GET /api/legacy?period=&limit=500` | Preserved legacy Hiplando ranking rows, verbatim |
| `GET /api/jobs` | Configured jobs and the 50 most recent job runs |

## Dashboard

`GET /` serves `dashboard/index.html`, which uses only the endpoints above.
