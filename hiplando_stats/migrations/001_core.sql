-- 001_core: sources, import runs, raw records, identities, competitions, results.

CREATE TABLE sources (
    id              INTEGER PRIMARY KEY,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    base_url        TEXT,
    kind            TEXT NOT NULL CHECK (kind IN ('results', 'schedule', 'legacy', 'fx', 'manual')),
    -- How we are allowed to obtain data from this source.
    access_policy   TEXT NOT NULL DEFAULT 'sample_only'
                    CHECK (access_policy IN ('sample_only', 'authorized_file', 'authorized_api', 'public_robots_checked')),
    license_note    TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE import_runs (
    id              INTEGER PRIMARY KEY,
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    adapter         TEXT NOT NULL,
    origin          TEXT NOT NULL,            -- file path or URL the data came from
    origin_sha256   TEXT,
    started_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'succeeded', 'partial', 'failed', 'skipped')),
    records_seen    INTEGER NOT NULL DEFAULT 0,
    inserted        INTEGER NOT NULL DEFAULT 0,
    duplicates      INTEGER NOT NULL DEFAULT 0,
    rejected        INTEGER NOT NULL DEFAULT 0,
    warnings        INTEGER NOT NULL DEFAULT 0,
    notes           TEXT
);
CREATE INDEX idx_import_runs_source ON import_runs(source_id, started_at);

-- Every record exactly as received, for audit and replay. content_hash makes
-- re-imports of the same record a no-op.
CREATE TABLE raw_records (
    id              INTEGER PRIMARY KEY,
    import_run_id   INTEGER NOT NULL REFERENCES import_runs(id),
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    record_key      TEXT,
    content_hash    TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    outcome         TEXT NOT NULL DEFAULT 'pending'
                    CHECK (outcome IN ('pending', 'accepted', 'accepted_with_warnings', 'rejected', 'duplicate', 'skipped')),
    received_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (source_id, content_hash)
);

CREATE TABLE riders (
    id              INTEGER PRIMARY KEY,
    display_name    TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    country         TEXT,                     -- IOC/ISO alpha-3
    fei_id          TEXT UNIQUE,
    merged_into_id  INTEGER REFERENCES riders(id),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX idx_riders_norm ON riders(normalized_name, country);

CREATE TABLE horses (
    id              INTEGER PRIMARY KEY,
    display_name    TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    fei_id          TEXT UNIQUE,
    birth_year      INTEGER,
    sex             TEXT,
    merged_into_id  INTEGER REFERENCES horses(id),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX idx_horses_norm ON horses(normalized_name);

-- Name variants seen for an entity (across sources), used by identity resolution.
CREATE TABLE entity_aliases (
    id              INTEGER PRIMARY KEY,
    entity_type     TEXT NOT NULL CHECK (entity_type IN ('rider', 'horse')),
    entity_id       INTEGER NOT NULL,
    alias_normalized TEXT NOT NULL,
    country         TEXT NOT NULL DEFAULT '',
    source_id       INTEGER REFERENCES sources(id),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (entity_type, alias_normalized, country, entity_id)
);
CREATE INDEX idx_alias_lookup ON entity_aliases(entity_type, alias_normalized);

-- Source-specific identifiers (FEI id, source-local ids).
CREATE TABLE external_ids (
    id              INTEGER PRIMARY KEY,
    entity_type     TEXT NOT NULL CHECK (entity_type IN ('rider', 'horse', 'competition')),
    entity_id       INTEGER NOT NULL,
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    external_id     TEXT NOT NULL,
    UNIQUE (entity_type, source_id, external_id)
);

-- Low-confidence identity matches awaiting a human decision.
CREATE TABLE identity_review_queue (
    id                  INTEGER PRIMARY KEY,
    entity_type         TEXT NOT NULL CHECK (entity_type IN ('rider', 'horse')),
    new_entity_id       INTEGER NOT NULL,
    candidate_entity_id INTEGER NOT NULL,
    score               REAL NOT NULL,
    reason              TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'merged', 'rejected')),
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    resolved_at         TEXT,
    UNIQUE (entity_type, new_entity_id, candidate_entity_id)
);

CREATE TABLE venues (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    country         TEXT NOT NULL DEFAULT '',
    UNIQUE (normalized_name, country)
);

CREATE TABLE competitions (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    venue_id        INTEGER REFERENCES venues(id),
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    level           TEXT,                     -- e.g. CSI5*, CSIO4*, CSI2*
    discipline      TEXT NOT NULL DEFAULT 'show_jumping',
    UNIQUE (normalized_name, venue_id, start_date)
);

CREATE TABLE competition_classes (
    id              INTEGER PRIMARY KEY,
    competition_id  INTEGER NOT NULL REFERENCES competitions(id),
    name            TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    class_date      TEXT NOT NULL,
    height_cm       INTEGER,
    prize_total_minor INTEGER,                -- announced total purse, minor units
    currency        TEXT,
    UNIQUE (competition_id, normalized_name, class_date)
);

-- Money is stored in integer minor units (cents) to avoid float drift.
CREATE TABLE results (
    id              INTEGER PRIMARY KEY,
    class_id        INTEGER NOT NULL REFERENCES competition_classes(id),
    rider_id        INTEGER NOT NULL REFERENCES riders(id),
    horse_id        INTEGER NOT NULL REFERENCES horses(id),
    rank            INTEGER,
    status          TEXT NOT NULL DEFAULT 'placed'
                    CHECK (status IN ('placed', 'completed', 'eliminated', 'retired', 'withdrawn', 'disqualified')),
    faults          REAL,
    time_seconds    REAL,
    prize_minor     INTEGER NOT NULL DEFAULT 0,
    prize_currency  TEXT NOT NULL,
    prize_base_minor INTEGER NOT NULL DEFAULT 0,
    base_currency   TEXT NOT NULL,
    fx_rate         TEXT,                     -- decimal string actually applied
    fx_rate_date    TEXT,
    validation_status TEXT NOT NULL DEFAULT 'valid' CHECK (validation_status IN ('valid', 'warning')),
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    import_run_id   INTEGER NOT NULL REFERENCES import_runs(id),
    raw_record_id   INTEGER REFERENCES raw_records(id),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (class_id, rider_id, horse_id)
);
CREATE INDEX idx_results_rider ON results(rider_id);
CREATE INDEX idx_results_horse ON results(horse_id);

-- Every source that reported a given result, so attribution survives deduplication.
CREATE TABLE result_attributions (
    result_id       INTEGER NOT NULL REFERENCES results(id),
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    raw_record_id   INTEGER REFERENCES raw_records(id),
    import_run_id   INTEGER NOT NULL REFERENCES import_runs(id),
    agrees          INTEGER NOT NULL DEFAULT 1,  -- 0 when this source disagreed on prize/rank
    PRIMARY KEY (result_id, source_id, import_run_id)
);

CREATE TABLE fx_rates (
    currency        TEXT NOT NULL,
    rate_date       TEXT NOT NULL,
    units_per_base  TEXT NOT NULL,            -- decimal string: how many `currency` units equal 1 base unit
    base_currency   TEXT NOT NULL,
    source_id       INTEGER REFERENCES sources(id),
    PRIMARY KEY (currency, rate_date, base_currency)
);
