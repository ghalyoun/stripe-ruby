"""SQLite connection handling and the migration runner."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Iterable, List, Optional

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def connect(path: str) -> sqlite3.Connection:
    """Open the database with foreign keys on and rows addressable by column name."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, detect_types=0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL lets the dashboard read while an import is writing.
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrate(conn: sqlite3.Connection, directory: Optional[Path] = None) -> List[str]:
    """Apply every migration not yet recorded in schema_migrations. Returns applied versions.

    Applied migrations are checksummed; editing one after it ran is an error,
    because silently diverging schemas are how historical data gets corrupted.
    """
    directory = directory or MIGRATIONS_DIR
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY, checksum TEXT NOT NULL,"
        " applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')))"
    )
    applied = {r["version"]: r["checksum"] for r in conn.execute("SELECT version, checksum FROM schema_migrations")}
    newly_applied = []
    for path in sorted(directory.glob("*.sql")):
        version = path.stem
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        if version in applied:
            if applied[version] != checksum:
                raise RuntimeError(
                    f"migration {version} was modified after being applied; add a new migration instead"
                )
            continue
        with conn:
            conn.execute("BEGIN")
            _apply(conn, sql)
            conn.execute("INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)", (version, checksum))
        newly_applied.append(version)
    return newly_applied


def _apply(conn: sqlite3.Connection, sql: str) -> None:
    # executescript commits implicitly, so statements are split and run inside
    # the caller's transaction to keep each migration atomic.
    for statement in split_sql(sql):
        conn.execute(statement)


def split_sql(sql: str) -> Iterable[str]:
    """Split a migration into statements, keeping trigger bodies (BEGIN ... END;) intact."""
    buf: List[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        candidate = "\n".join(buf)
        if sqlite3.complete_statement(candidate):
            yield candidate.strip().rstrip(";")
            buf = []
    if buf and "\n".join(buf).strip():
        raise ValueError("incomplete SQL statement at end of migration")


def schema_version(conn: sqlite3.Connection) -> List[str]:
    return [r["version"] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
