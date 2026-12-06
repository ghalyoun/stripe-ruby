# Sample files (synthetic)

Every file in this directory is **synthetic test data**. Competition names contain
"Synthetic", and riders, horses, FEI-style ids (`SYN-…`) and prize amounts are fictional.
They exist because the live sources (horsai.co events page, the existing Hiplando site)
were not reachable from the build environment, and they must never be published as
real statistics.

| File | Exercises |
|---|---|
| `fx_rates.csv` | FX import; includes one invalid row (`XXX`, negative rate) |
| `results_2026_w47.csv` | CSV adapter; prize to a retired rider, unknown currency, missing horse, an exact duplicate row |
| `results_2026_w48.json` | JSON adapter; `Last, First` names, accents, `(KSA)` horse suffix, a near-duplicate rider name (review queue), a non-show-jumping class |
| `results_2026_w48_partner.csv` | Second source, semicolon CSV, `12'000` amounts: cross-source attribution, a conflicting prize, a duplicate line, a future-dated row |
| `hiplando_legacy_rankings.csv` | Preserved legacy rankings (read-only import) |
| `horsai_events_2026-12-05.html`, `…-12-06.html` | schema.org JSON-LD schedule snapshots: date change, cancellation, removal, venue change, new event |
