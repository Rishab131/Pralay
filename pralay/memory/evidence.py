"""
Evidence (spec #7-8; V2.2 Part 4 idempotency). Every fact can have multiple
evidence records, each tracing back to a specific session/message/speaker and
preserving the distinction between what a user actually said vs what the
model inferred.

V2.2 change: evidence insertion is now idempotent. The same logical piece of
evidence - same fact, same message, same source type/role/text - can be
submitted any number of times (retries, duplicate LLM responses, re-run
extraction after a crash) and only ever exists once. This is enforced at the
DATABASE level via a unique index on a deterministic fingerprint
(memory/database.py's migration adds it after backfilling/deduping existing
rows), not just an application-side check - see spec Part 4's explicit
"do not rely exclusively on Python application logic" requirement.
"""

import hashlib
import sqlite3
import time
import uuid


def _normalize(value: str | None) -> str:
    """NULL/None and '' must fingerprint identically and predictably - spec
    Part 4's explicit NULL-handling warning. Also collapses whitespace/case
    so trivially-different-looking but logically-identical text still
    dedupes (e.g. a re-sent batch with different incidental whitespace)."""
    return (value or "").strip().lower()


def compute_evidence_fingerprint(fact_id: str, message_id: str | None, source_type: str | None,
                                  source_role: str | None, source_text: str | None) -> str:
    """SHA256 over normalized (fact_id, message_id, source_type, source_role,
    source_text). fact_id is required and never normalized-away (two
    otherwise-identical evidence rows for two DIFFERENT facts are not
    duplicates of each other)."""
    parts = "\x1f".join([
        fact_id,
        _normalize(message_id),
        _normalize(source_type),
        _normalize(source_role),
        _normalize(source_text),
    ])
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()


def add_evidence(conn: sqlite3.Connection, fact_id: str, session_id: str | None = None,
                  message_id: str | None = None, source_role: str | None = None,
                  source_type: str = "inference", source_text: str | None = None,
                  authority: int | None = None) -> tuple[str, bool]:
    """Idempotent insert. Returns (evidence_id, created) where created=False
    means an equivalent record already existed and nothing was inserted -
    callers (see memory/graph.py's GraphWriter) use `created` to decide
    whether a real mutation happened at all (spec Part 20: don't bump a
    category version for a no-op retry).

    V2.3 Part 10: `authority` records the exact authority value the calling
    write actually used (see memory/facts.py's merge_fact, which computes
    this - respecting any explicit ExtractedFact.authority override - and
    passes it straight through). It is NOT part of the idempotency
    fingerprint: two evidence rows with the same fact/message/source/text
    are the same evidence regardless of what authority happened to be
    computed for them, so a caller can never create a "duplicate" evidence
    row merely by passing a different authority for logically identical evidence."""
    fingerprint = compute_evidence_fingerprint(fact_id, message_id, source_type, source_role, source_text)

    existing = conn.execute("SELECT id FROM evidence WHERE fingerprint = ?", (fingerprint,)).fetchone()
    if existing:
        return existing["id"], False

    evidence_id = str(uuid.uuid4())
    try:
        conn.execute(
            """INSERT INTO evidence
               (id, fact_id, session_id, message_id, source_role, source_type, source_text,
                created_at, fingerprint, authority)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (evidence_id, fact_id, session_id, message_id, source_role, source_type,
             source_text, time.time(), fingerprint, authority),
        )
        conn.commit()
        return evidence_id, True
    except sqlite3.IntegrityError:
        # The unique index (added by memory/database.py's migration) is the
        # real guarantee; this catch handles the narrow race where two
        # inserts computed the same fingerprint between our SELECT and INSERT.
        row = conn.execute("SELECT id FROM evidence WHERE fingerprint = ?", (fingerprint,)).fetchone()
        return (row["id"], False) if row else (evidence_id, False)


def get_evidence_for_fact(conn: sqlite3.Connection, fact_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM evidence WHERE fact_id = ? ORDER BY created_at ASC", (fact_id,)
    ).fetchall()
    return [dict(r) for r in rows]
