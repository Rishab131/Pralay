"""
Connection management + graph versioning (spec #26).

Every meaningful mutation (fact insert/supersede, category attach, etc.)
should call bump_version() so materialized views can detect staleness by
comparing their stored generated_from.graph_version against the current one.
"""

import sqlite3
from pathlib import Path

from pralay.config.settings import DB_PATH
from pralay.memory.schema import SCHEMA, DEFAULT_PREDICATES


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    _seed_predicates(conn)
    _ensure_version_row(conn)
    conn.commit()
    return conn


# --- V2.1 Part 28 / V2.2 Part 29-30: safe, additive migrations for
# pre-existing V2/V2.1 databases ---
# CREATE TABLE IF NOT EXISTS (above) only helps DBs that predate a whole
# table. A DB created by V2/V2.1 already has `sessions`/`messages`/`evidence`
# tables without the newer columns, so those need explicit ALTER TABLEs.
# Never drops or recreates anything; each step is written so re-running the
# whole migration is a safe no-op.
_SESSION_COLUMN_MIGRATIONS = [
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error", "TEXT"),
    ("last_attempt_at", "REAL"),
    # V2.2 Part 5-6: independent per-stage extraction state.
    ("deterministic_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("deterministic_checkpoint", "INTEGER NOT NULL DEFAULT 0"),
    ("deterministic_retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("deterministic_last_error", "TEXT"),
    ("deterministic_last_attempt_at", "REAL"),
    ("llm_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("llm_checkpoint", "INTEGER NOT NULL DEFAULT 0"),
    ("llm_retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("llm_last_error", "TEXT"),
    ("llm_last_attempt_at", "REAL"),
]

_MESSAGE_COLUMN_MIGRATIONS = [
    ("seq", "INTEGER"),
]

_EVIDENCE_COLUMN_MIGRATIONS = [
    ("fingerprint", "TEXT"),
    ("authority", "INTEGER"),  # V2.3 Part 10 - see memory/schema.py
]

_FACT_COLUMN_MIGRATIONS = [
    ("authority", "INTEGER NOT NULL DEFAULT 50"),
]

_API_USAGE_COLUMN_MIGRATIONS = [
    ("request_id", "TEXT"),
    ("attempt_number", "INTEGER NOT NULL DEFAULT 1"),
    ("failure_reason", "TEXT"),
    ("input_tokens", "INTEGER"),
    ("output_tokens", "INTEGER"),
]


def _add_missing_columns(conn: sqlite3.Connection, table: str, migrations: list[tuple[str, str]]):
    existing_cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, coltype in migrations:
        if column not in existing_cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def _backfill_message_sequences(conn: sqlite3.Connection):
    """V2.2 Part 6: messages need a stable, per-session monotonic `seq` for
    checkpointing. A fresh V2.2 DB gets it at insert time (sessions/manager.py);
    an upgraded V2/V2.1 DB has existing messages with seq=NULL, so backfill
    them once here, ordered by their original timestamp (the best available
    stable order for pre-existing rows). Pure Python loop rather than a SQL
    window function, so this works on any SQLite build, not just 3.25+."""
    if conn.execute("SELECT COUNT(*) AS n FROM messages WHERE seq IS NULL").fetchone()["n"] == 0:
        return
    session_ids = [r["session_id"] for r in conn.execute("SELECT DISTINCT session_id FROM messages")]
    for session_id in session_ids:
        rows = conn.execute(
            "SELECT id FROM messages WHERE session_id = ? ORDER BY ts ASC, rowid ASC", (session_id,)
        ).fetchall()
        for i, row in enumerate(rows, start=1):
            conn.execute("UPDATE messages SET seq = ? WHERE id = ? AND seq IS NULL", (i, row["id"]))


def _backfill_and_dedupe_evidence_fingerprints(conn: sqlite3.Connection):
    """V2.2 Part 4: computes the fingerprint for any evidence row that
    doesn't have one yet (pre-V2.2 rows), THEN removes any pre-existing
    logical duplicates (rows that would collide once fingerprinted) before a
    unique index is created on the column - a unique index over data that
    already contains duplicates would fail to create. Keeps the earliest
    (lowest created_at) row of each duplicate group; later duplicates are
    genuinely redundant (identical fact_id/message_id/source_type/
    source_role/source_text), so removing them loses no information."""
    from pralay.memory.evidence import compute_evidence_fingerprint

    rows = conn.execute(
        "SELECT id, fact_id, message_id, source_type, source_role, source_text, created_at "
        "FROM evidence WHERE fingerprint IS NULL"
    ).fetchall()
    for row in rows:
        fp = compute_evidence_fingerprint(
            row["fact_id"], row["message_id"], row["source_type"], row["source_role"], row["source_text"]
        )
        conn.execute("UPDATE evidence SET fingerprint = ? WHERE id = ?", (fp, row["id"]))

    dupe_groups = conn.execute(
        "SELECT fingerprint, COUNT(*) AS n FROM evidence WHERE fingerprint IS NOT NULL "
        "GROUP BY fingerprint HAVING n > 1"
    ).fetchall()
    for group in dupe_groups:
        keepers = conn.execute(
            "SELECT id FROM evidence WHERE fingerprint = ? ORDER BY created_at ASC", (group["fingerprint"],)
        ).fetchall()
        for extra in keepers[1:]:
            conn.execute("DELETE FROM evidence WHERE id = ?", (extra["id"],))

    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_evidence_fingerprint_unique ON evidence(fingerprint)")


def _migrate(conn: sqlite3.Connection):
    _add_missing_columns(conn, "sessions", _SESSION_COLUMN_MIGRATIONS)
    _add_missing_columns(conn, "messages", _MESSAGE_COLUMN_MIGRATIONS)
    _add_missing_columns(conn, "evidence", _EVIDENCE_COLUMN_MIGRATIONS)
    _add_missing_columns(conn, "facts", _FACT_COLUMN_MIGRATIONS)
    _add_missing_columns(conn, "api_usage", _API_USAGE_COLUMN_MIGRATIONS)
    _backfill_message_sequences(conn)
    _backfill_and_dedupe_evidence_fingerprints(conn)

    # These indexes reference columns added above - only safe to create now,
    # never in the static SCHEMA (which runs before this on an upgraded DB
    # where the table already existed without these columns).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_deterministic_status ON sessions(deterministic_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_llm_status ON sessions(llm_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_api_usage_request ON api_usage(request_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_seq ON messages(session_id, seq)")

    conn.commit()


def _seed_predicates(conn: sqlite3.Connection):
    for predicate, cardinality, conflict_behavior, description in DEFAULT_PREDICATES:
        conn.execute(
            """INSERT OR IGNORE INTO predicate_definitions
               (predicate, cardinality, conflict_behavior, description)
               VALUES (?, ?, ?, ?)""",
            (predicate, cardinality, conflict_behavior, description),
        )


def _ensure_version_row(conn: sqlite3.Connection):
    conn.execute(
        "INSERT OR IGNORE INTO graph_metadata (key, value) VALUES ('graph_version', '0')"
    )


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM graph_metadata WHERE key = 'graph_version'"
    ).fetchone()
    return int(row["value"]) if row else 0


def bump_version(conn: sqlite3.Connection) -> int:
    new_version = get_version(conn) + 1
    conn.execute(
        "UPDATE graph_metadata SET value = ? WHERE key = 'graph_version'",
        (str(new_version),),
    )
    conn.commit()
    return new_version


# --- V2.1 Part 21: per-category version, for scoped view invalidation ---

def get_category_version(conn: sqlite3.Connection, category_id: str) -> int:
    row = conn.execute(
        "SELECT version FROM category_versions WHERE category_id = ?", (category_id,)
    ).fetchone()
    return int(row["version"]) if row else 0


def bump_category_version(conn: sqlite3.Connection, category_id: str) -> int:
    """Bumps ONLY the given category's version, leaving sibling categories'
    materialized views untouched (spec Part 21: a hardware/stm32 fact change
    must not stale-out projects/manirents)."""
    import time as _time

    new_version = get_category_version(conn, category_id) + 1
    conn.execute(
        """INSERT INTO category_versions (category_id, version, updated_at)
           VALUES (?, ?, ?)
           ON CONFLICT(category_id) DO UPDATE SET version = ?, updated_at = ?""",
        (category_id, new_version, _time.time(), new_version, _time.time()),
    )
    conn.commit()
    return new_version
