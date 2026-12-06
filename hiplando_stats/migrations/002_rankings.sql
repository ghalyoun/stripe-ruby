-- 002_rankings: immutable weekly ranking snapshots.

CREATE TABLE ranking_snapshots (
    id              INTEGER PRIMARY KEY,
    entity_type     TEXT NOT NULL CHECK (entity_type IN ('rider', 'horse')),
    ranking_window  TEXT NOT NULL CHECK (ranking_window IN ('week', 'ytd', 'rolling_52w')),
    week_start      TEXT NOT NULL,            -- Monday of the ISO week being ranked
    week_end        TEXT NOT NULL,            -- Sunday of that week (inclusive cut-off)
    period_start    TEXT NOT NULL,            -- first date counted for this window
    base_currency   TEXT NOT NULL,
    top_n           INTEGER NOT NULL,
    revision        INTEGER NOT NULL DEFAULT 1,
    method_version  TEXT NOT NULL,
    results_hash    TEXT NOT NULL,            -- hash of the inputs, so identical reruns are skipped
    generated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (entity_type, ranking_window, week_end, revision)
);

CREATE TABLE ranking_entries (
    snapshot_id     INTEGER NOT NULL REFERENCES ranking_snapshots(id),
    position        INTEGER NOT NULL,
    entity_id       INTEGER NOT NULL,
    display_name    TEXT NOT NULL,
    country         TEXT,
    total_base_minor INTEGER NOT NULL,
    results_count   INTEGER NOT NULL,
    wins            INTEGER NOT NULL,
    previous_position INTEGER,
    PRIMARY KEY (snapshot_id, entity_id)
);
CREATE INDEX idx_ranking_entries_pos ON ranking_entries(snapshot_id, position);

-- Snapshots are historical records: corrections produce a new revision instead.
CREATE TRIGGER ranking_snapshots_no_update BEFORE UPDATE ON ranking_snapshots
BEGIN SELECT RAISE(ABORT, 'ranking snapshots are immutable; compute a new revision'); END;
CREATE TRIGGER ranking_snapshots_no_delete BEFORE DELETE ON ranking_snapshots
BEGIN SELECT RAISE(ABORT, 'ranking snapshots are immutable'); END;
CREATE TRIGGER ranking_entries_no_update BEFORE UPDATE ON ranking_entries
BEGIN SELECT RAISE(ABORT, 'ranking entries are immutable'); END;
CREATE TRIGGER ranking_entries_no_delete BEFORE DELETE ON ranking_entries
BEGIN SELECT RAISE(ABORT, 'ranking entries are immutable'); END;
