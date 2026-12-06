-- 003_schedule: competition calendar and change detection.

CREATE TABLE schedule_events (
    id              INTEGER PRIMARY KEY,
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    external_key    TEXT NOT NULL,
    name            TEXT NOT NULL,
    venue           TEXT,
    city            TEXT,
    country         TEXT,
    start_date      TEXT NOT NULL,
    end_date        TEXT,
    level           TEXT,
    status          TEXT NOT NULL DEFAULT 'scheduled'
                    CHECK (status IN ('scheduled', 'postponed', 'cancelled', 'removed')),
    url             TEXT,
    content_hash    TEXT NOT NULL,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    UNIQUE (source_id, external_key)
);
CREATE INDEX idx_schedule_dates ON schedule_events(start_date);

CREATE TABLE schedule_snapshots (
    id              INTEGER PRIMARY KEY,
    source_id       INTEGER NOT NULL REFERENCES sources(id),
    import_run_id   INTEGER NOT NULL REFERENCES import_runs(id),
    captured_at     TEXT NOT NULL,
    is_complete     INTEGER NOT NULL DEFAULT 1,  -- partial snapshots never mark events removed
    event_count     INTEGER NOT NULL
);

CREATE TABLE schedule_changes (
    id              INTEGER PRIMARY KEY,
    event_id        INTEGER NOT NULL REFERENCES schedule_events(id),
    snapshot_id     INTEGER NOT NULL REFERENCES schedule_snapshots(id),
    change_type     TEXT NOT NULL CHECK (change_type IN ('added', 'updated', 'cancelled', 'postponed', 'removed', 'reinstated')),
    field           TEXT,
    old_value       TEXT,
    new_value       TEXT,
    detected_at     TEXT NOT NULL
);
CREATE INDEX idx_schedule_changes_time ON schedule_changes(detected_at);
