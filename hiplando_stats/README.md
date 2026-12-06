# Hiplando Stats — backend data infrastructure

Backend for Hiplando's show jumping statistics: weekly **Top 100 riders** and **Top 100 horses**
by prize money, and a **daily competition schedule** with change detection.

Pure Python 3.9+ standard library and SQLite. No third-party packages.

```
hiplando_stats/
├── migrations/          numbered SQL migrations (schema)
├── hiplando/            the package
│   ├── adapters/        source readers: CSV/JSON results, JSON-LD/JSON/CSV schedules, legacy Hiplando, FX
│   ├── importer.py      import runs, dedup, attribution, error log
│   ├── identity.py      horse & rider identity resolution, merges, review queue
│   ├── validation.py    result validation rules
│   ├── currency.py      money parsing, minor units, FX conversion
│   ├── rankings.py      weekly ranking calculation and immutable snapshots
│   ├── schedule.py      schedule snapshots and change detection
│   ├── quality.py       data quality reports
│   ├── scheduler.py     cron-configured jobs
│   ├── fetch.py         policy-gated live fetching (off by default)
│   ├── api.py           read-only JSON API + dashboard server
│   └── cli.py           `python -m hiplando …`
├── dashboard/           local single-page dashboard
├── samples/             SYNTHETIC test inputs (see samples/README.md)
├── config/              example settings
├── docs/                API.md, ARCHITECTURE.md
└── tests/               unittest suite
```

## Quick start

```bash
cd hiplando_stats
python3 -m hiplando demo          # migrate + load all synthetic samples + compute rankings
python3 -m hiplando serve         # http://127.0.0.1:8765/
python3 -m unittest discover -s tests -t tests
```

The database defaults to `var/hiplando_stats.db` (git-ignored). Override with `--db PATH`,
`$HIPLANDO_DB`, or a config file (`--config` / `$HIPLANDO_CONFIG`, see `config/settings.example.json`).

## Everyday commands

| Task | Command |
|---|---|
| Apply migrations | `python3 -m hiplando migrate` |
| Load FX rates | `python3 -m hiplando import-fx rates.csv` |
| Import results | `python3 -m hiplando import-results file.csv --source results_csv` (or `.json --source results_json`) |
| Preserve existing Hiplando rankings | `python3 -m hiplando import-legacy export.csv` |
| Import a schedule snapshot | `python3 -m hiplando import-schedule page.html` (`--partial` if not the whole calendar) |
| Fetch the schedule live (only if allowed) | `python3 -m hiplando import-schedule --live` |
| Compute rankings | `python3 -m hiplando rankings` (last completed week) or `--week 2026-11-29` |
| Data quality report | `python3 -m hiplando quality --markdown` |
| Review possible duplicates | `python3 -m hiplando review list` / `review merge ID` / `review reject ID` |
| Merge two identities by hand | `python3 -m hiplando merge rider DUPLICATE_ID KEEP_ID` |
| Check / run scheduled jobs | `python3 -m hiplando scheduler check` / `run-due` / `run --job NAME` / `loop` |

## Source access

Neither source could be reached from the environment this was built in (the network policy
refused both hosts), so nothing was scraped. All tests run on the synthetic files in `samples/`.

* **horsai.co/events** is registered with `access_policy: sample_only`. Live fetching is
  blocked unless `fetch.allow_live_fetch` is `true` **and** the source policy is changed to
  `public_robots_checked` (robots.txt is then checked for every request, with rate limiting and
  an identifying user agent) or `authorized_api`. Change it only once horsai.co has confirmed
  automated access is permitted. Until then, drop authorized exports into
  `var/inbox/schedule/` and the daily job imports them.
* The schedule adapter reads schema.org `Event` JSON-LD, a common events-page format. The real
  page's markup has not been inspected; verify it before enabling live fetches (see
  `hiplando/adapters/schedule.py`).
* **Existing Hiplando statistics** are imported from an export file into
  `legacy_hiplando_rankings`, which database triggers make append-only. Nothing in this system
  writes back to, regenerates, or publishes them, and the API has no write endpoints.

## Further reading

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): schema, data flow, identity resolution,
  validation rules, currency and ranking method, scheduling, extending adapters.
* [docs/API.md](docs/API.md): HTTP API reference.
