# Architecture

## Data flow

```
 authorized files / inbox dirs        live URL (only if policy allows)
            │                                  │
            ▼                                  ▼
       adapters/*  ── canonical records ──  fetch.py (robots.txt, rate limit, UA)
            │
            ▼
 importer.py / schedule.py ── import_runs, raw_records (every record as received)
            │
            ├─ validation.py ── validation_issues   (errors reject, warnings flag)
            ├─ currency.py   ── fx_rates            (minor units, base currency)
            ├─ identity.py   ── riders/horses, entity_aliases, external_ids, identity_review_queue
            ▼
  competitions / competition_classes / results / result_attributions
            │
            ▼
 rankings.py ── ranking_snapshots + ranking_entries (immutable, revisioned)
            │
            ▼
 api.py (read-only) ── dashboard/        quality.py ── reports, error_log
```

`scheduler.py` runs these steps on cron schedules from config.

## Schema

Migrations live in `migrations/NNN_name.sql`, are applied in order, run inside a transaction
each, and are checksummed in `schema_migrations`. Editing an applied migration is refused;
schema changes go in a new file.

| Table | Purpose |
|---|---|
| `sources` | Every data origin, with `kind` and `access_policy` (`sample_only`, `authorized_file`, `authorized_api`, `public_robots_checked`) and a licence note |
| `import_runs` | One row per import: adapter, origin path/URL, file SHA-256, status, counters, notes |
| `raw_records` | Each record verbatim (`payload_json`) with `content_hash`, `UNIQUE(source_id, content_hash)`, and its outcome |
| `riders`, `horses` | Canonical identities; `fei_id` unique; `merged_into_id` keeps merged duplicates traceable |
| `entity_aliases` | Every normalized name (and country) an identity was seen under |
| `external_ids` | Source-specific ids for riders, horses, competitions |
| `identity_review_queue` | Low-confidence matches for a person to merge or reject |
| `venues`, `competitions`, `competition_classes` | Normalized event structure; natural-key uniques prevent duplicates |
| `results` | One row per class × rider × horse (`UNIQUE`), prize in minor units plus base-currency amount, FX rate and date used |
| `result_attributions` | Every source/run that reported a result, and whether it agreed with the stored values |
| `fx_rates` | Units of currency per 1 base unit, by date |
| `ranking_snapshots`, `ranking_entries` | Weekly rankings; UPDATE/DELETE blocked by triggers |
| `schedule_events`, `schedule_snapshots`, `schedule_changes` | Calendar state, each capture, field-level change history |
| `legacy_hiplando_rankings` | Existing Hiplando statistics, verbatim; UPDATE/DELETE blocked by triggers |
| `validation_issues`, `error_log` | Per-record rule findings; operational errors and warnings |
| `job_runs` | Scheduler history, one row per job per cron slot |

## Duplicate prevention (layers)

1. **File**: a file whose SHA-256 was already imported successfully for the source is skipped.
2. **Record**: `raw_records UNIQUE(source_id, content_hash)`. Positional metadata (CSV line numbers) is excluded from the hash, so the same row in a re-exported file is still a duplicate.
3. **Entity**: identity resolution (below) maps name variants to one rider/horse.
4. **Event structure**: venues, competitions and classes are matched on normalized natural keys. A source that omits venue or country still matches the same event.
5. **Result**: `results UNIQUE(class_id, rider_id, horse_id)`. A second report of the same result adds a `result_attributions` row instead of a new result. If it disagrees on rank or prize, it is flagged (`agrees = 0`, `conflicting_duplicate` in `error_log`) and the first value is kept until a person decides.

## Identity resolution

Names are normalized (accents removed, case-folded, punctuation removed, `LAST, First` → `first last`;
horse studbook suffixes such as `(GER)` removed). Then, strongest evidence first:

1. FEI id or a source's own id → certain match.
2. Exact normalized name / known alias with a compatible country → match. Two riders with the same name in different countries stay separate.
3. Fuzzy similarity (difflib, order-insensitive) ≥ `auto_merge_threshold` (0.95) and same country → match, alias recorded.
4. Otherwise a new identity is created. If the best candidate scored ≥ `review_threshold` (0.85), or several exact homonyms exist, the pair goes to the review queue.

Different FEI ids never merge, whatever the names say. Merging re-points results and aliases,
combines duplicate results (keeping every attribution), and marks the loser `merged_into_id`.
Nothing is deleted except the redundant result row of a pair that collapses into one.
Thresholds are configurable.

## Validation rules

Errors (record rejected and kept in `raw_records` with `outcome = rejected`):
`required_field`, `discipline` (not show jumping), `date_format`, `date_range`, `future_result`,
`rank_format`, `rank_range`, `faults_range`, `time_range`, `prize_format`, `prize_range`
(negative or above `max_prize_single_result`), `prize_status_conflict` (money to an
eliminated/retired/withdrawn/disqualified result), `currency_missing`, `currency_unknown`,
`prize_exceeds_class_total`, `fx_rate_missing` (no rate on/before the date within `fx_max_staleness_days`).

Warnings (stored, flagged `validation_status = warning`): `class_date_outside_event`,
long events, `rank_status_conflict`, `status_unknown`, `country_unknown`.

Class-level checks after each import: `duplicate_rank` and `class_total_exceeded` (sum of prizes
> announced purse), logged to `error_log`.

## Currency normalization

Amounts are parsed from `12,500.00`, `12.500,00`, `330'000`, `€ 2.500`, `40000 SAR` and similar
formats, then stored as integers in minor units (ISO 4217 exponents, so JPY 0, KWD 3).
Conversion uses the latest rate **on or before the class date**, never a later one. The rate
and its date are stored on each result, so rankings can be audited and reproduced. Base
currency is configurable (default EUR). Changing it calls for a new `method_version`.

## Ranking method (`prize-money-v1`)

* Week = ISO week, Monday–Sunday, labelled by its Sunday. The weekly job (Monday 06:30 UTC)
  ranks the week that just ended.
* Windows: `week`, `ytd`, `rolling_52w` (configurable).
* Score = Σ base-currency prize money of valid/warning results in the window, per canonical identity.
* Ordering: total desc. Equal totals share a position (1, 2, 2, 4) and are listed by wins, then name.
  Everyone with position ≤ `top_n` is included.
* `previous_position` comes from the latest revision of the previous week's snapshot for the same window.
* **Historical snapshots never change.** A recomputation with identical inputs is a no-op (`results_hash`).
  If late results or merges change the inputs, a new `revision` is written next to the old one.

## Schedule change detection

Each import is a snapshot. Events are keyed by source id/URL, or by a hash of
name + start + venue when the source publishes none. Compared with the stored state, it
records `added`, field-level `updated` (dates, venue, level, name, url, country),
`cancelled`/`postponed`, and `reinstated`. Events missing from a **complete** snapshot that
had not yet started become `removed`. Partial snapshots (`--partial`) and past events never
cause removals. A page whose layout no longer yields events fails the run without touching
stored events.

## Scheduling

Jobs are configured as data:

```json
{"name": "weekly_rankings", "task": "compute_rankings", "cron": "30 6 * * 1", "params": {}}
```

Tasks: `import_schedule` (schedule inbox, else live fetch if allowed), `import_results_inbox`,
`compute_rankings`, `quality_report`. Cron expressions are standard 5-field and in UTC.
`scheduler run-due` runs each job whose latest slot has no recorded run. It can be called from
system cron, a container CronJob or CI every few minutes, or replaced by `scheduler loop`.
A failing job is logged (`error_log.code = job_failed`) and does not stop the others. Missed
slots run once on the next call; they are not replayed. Set `"enabled": false` on a job to pause it.

## Error logs and data quality

* `error_log`: adapter failures, unreadable rows, FX problems, conflicting duplicates,
  class-level findings, access refusals (`access_restricted`), job failures.
* `validation_issues`: every rule hit, linked to the raw record.
* `quality.py` builds a report covering: per-source import counts, rejection rate,
  issues by rule, errors by code, completeness (missing countries/FEI ids, single-source
  results, cross-source conflicts, unlinked legacy rows), open reviews, schedule freshness
  and currencies. It is available via CLI (`--markdown`), API (`/api/quality`) and the daily job
  (JSON written to `var/reports/`).

## Adding a source

1. Add an entry under `sources` in config (`kind`, `adapter`, `access_policy`, `license_note`).
2. If the format is new, subclass `adapters.base.Adapter`, yield `ResultRecord` / `ScheduleRecord` /
   `LegacyRankingRecord`, and register it in `adapters/__init__.py`. Leave validation to the
   central rules; adapters only map fields.
3. For CSVs with unusual headers, `options.columns` maps canonical fields to header names without code.
4. Add a sample file and a test.

## Running in production

SQLite (WAL mode) is enough for this volume: thousands of results per week. To move to
PostgreSQL, the migrations need only light dialect changes (`INTEGER PRIMARY KEY` → identity
columns, `strftime` defaults → `now()`, triggers → plpgsql functions). The SQL in the modules
is otherwise standard.
