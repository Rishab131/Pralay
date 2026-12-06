"""
Session/message persistence, backed by the same SQLite DB as the graph
(spec Part 11/17-18: extraction state must survive a crash). Raw message
content is stored immediately on arrival - never buffered only in memory -
so a crash mid-session loses at most the in-flight turn, never prior history.

V2.1 change: add_message() now accepts an externally-generated message_id
instead of always minting its own, so the SAME id can be threaded into the
JSONL transcript mirror (sessions/transcripts.py) - spec Part 4's
requirement that a message has one stable id shared by both storage layers.
"""

import sqlite3
import time
import uuid
import json


def start_session(conn: sqlite3.Connection, primary_category_id: str | None = None) -> str:
    session_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO sessions (id, primary_category_id, started_at, extraction_status) VALUES (?, ?, ?, 'pending')",
        (session_id, primary_category_id, time.time()),
    )
    conn.commit()
    return session_id


def end_session(conn: sqlite3.Connection, session_id: str):
    conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (time.time(), session_id))
    conn.commit()


def new_message_id() -> str:
    """Generate a message id up front, so callers can pass the SAME id to
    both add_message() and sessions.transcripts.append_to_transcript()."""
    return str(uuid.uuid4())


def add_message(conn: sqlite3.Connection, session_id: str, role: str, content: str,
                 message_id: str | None = None, meta: dict | None = None) -> str:
    message_id = message_id or new_message_id()
    # V2.2 Part 6: assign a stable, per-session monotonic seq at insert time -
    # this is the unit extraction checkpoints advance over. Computed from the
    # current max rather than a DB-level AUTOINCREMENT so it stays scoped
    # per-session (checkpoints are per-session too).
    next_seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM messages WHERE session_id = ?", (session_id,)
    ).fetchone()["n"]
    conn.execute(
        "INSERT INTO messages (id, session_id, role, content, ts, seq, meta) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (message_id, session_id, role, content, time.time(), next_seq, json.dumps(meta or {})),
    )
    conn.commit()
    return message_id


def get_messages(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY seq ASC, ts ASC", (session_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_messages_after(conn: sqlite3.Connection, session_id: str, since_seq: int) -> list[dict]:
    """V2.2 Part 6/9: the incremental-extraction primitive. Returns only
    messages with seq > since_seq, so a checkpointed extraction stage never
    re-reads (let alone re-processes) messages it already finished."""
    rows = conn.execute(
        "SELECT * FROM messages WHERE session_id = ? AND seq > ? ORDER BY seq ASC, ts ASC",
        (session_id, since_seq),
    ).fetchall()
    return [dict(r) for r in rows]


# --- Extraction status / retry management (spec V2.1 Part 11) ---
#
# States: pending -> processing -> completed
#                              \-> retryable_failed  (transient: network, rate limit, timeout)
#                                     \-> processing (retried) ... -> permanently_failed (after MAX_EXTRACTION_RETRIES)
#
# Malformed/unparseable LLM output is NOT auto-retried indefinitely either -
# see extraction/decision engine + main.py's retry classification.

def set_extraction_status(conn: sqlite3.Connection, session_id: str, status: str):
    conn.execute("UPDATE sessions SET extraction_status = ? WHERE id = ?", (status, session_id))
    conn.commit()


def record_extraction_attempt(conn: sqlite3.Connection, session_id: str, status: str,
                               error: str | None = None):
    """Records the outcome of one extraction attempt. status should be one of
    'completed', 'retryable_failed', 'permanently_failed' (or 'processing' at
    the start of an attempt). Increments retry_count for the two failure
    statuses so callers can enforce MAX_EXTRACTION_RETRIES."""
    if status in ("retryable_failed", "permanently_failed"):
        conn.execute(
            """UPDATE sessions
               SET extraction_status = ?, last_error = ?, last_attempt_at = ?,
                   retry_count = retry_count + 1
               WHERE id = ?""",
            (status, error, time.time(), session_id),
        )
    else:
        conn.execute(
            "UPDATE sessions SET extraction_status = ?, last_attempt_at = ? WHERE id = ?",
            (status, time.time(), session_id),
        )
    conn.commit()


def get_retry_count(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute("SELECT retry_count FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return int(row["retry_count"]) if row and row["retry_count"] is not None else 0


def get_pending_sessions(conn: sqlite3.Connection) -> list[str]:
    """Sessions with extraction still pending/processing/retryable - resumed
    on startup (spec Part 12/18). permanently_failed sessions are excluded:
    their raw transcript is preserved for manual inspection, but they are not
    retried forever (spec Part 11: 'do not create infinite retry loops').

    V2.2 note: this legacy overall-status function is kept for backward
    compatibility. main.py's actual resume logic now uses
    get_sessions_needing_extraction() below, which looks at the two
    independent stage statuses (and correctly resumes 'deferred' sessions,
    which this legacy query predates and doesn't know about)."""
    rows = conn.execute(
        "SELECT id FROM sessions WHERE extraction_status IN ('pending', 'processing', 'retryable_failed')"
    ).fetchall()
    return [r["id"] for r in rows]


# --- V2.2 Part 5-8: independent per-stage extraction state -----------------
#
# Each of 'deterministic' and 'llm' has its own status/checkpoint/retry_count/
# last_error, so retrying one stage never re-runs the other, and a session's
# overall legacy `extraction_status` (above) is kept in sync purely for
# display/back-compat, never used to gate behavior.
#
# Status values: pending | processing | completed | retryable_failed |
#                permanently_failed | deferred
#   - retryable_failed / permanently_failed: genuine API/network failures
#     (spec Part 8) - these DO increment {stage}_retry_count.
#   - deferred: the operation was deliberately NOT attempted (e.g. no
#     background budget left) - NOT a failure, so it does NOT increment
#     retry_count and becomes eligible again as soon as budget resets
#     (spec Part 8, tests 4-5).

_STAGES = ("deterministic", "llm")


def get_stage_state(conn: sqlite3.Connection, session_id: str, stage: str) -> dict:
    assert stage in _STAGES
    row = conn.execute(
        f"""SELECT {stage}_status AS status, {stage}_checkpoint AS checkpoint,
                   {stage}_retry_count AS retry_count, {stage}_last_error AS last_error,
                   {stage}_last_attempt_at AS last_attempt_at
            FROM sessions WHERE id = ?""",
        (session_id,),
    ).fetchone()
    if row is None:
        return {"status": "pending", "checkpoint": 0, "retry_count": 0, "last_error": None, "last_attempt_at": None}
    return dict(row)


def get_checkpoint(conn: sqlite3.Connection, session_id: str, stage: str) -> int:
    return get_stage_state(conn, session_id, stage)["checkpoint"]


def advance_checkpoint(conn: sqlite3.Connection, session_id: str, stage: str, seq: int):
    """Only call this AFTER the corresponding facts/evidence for messages up
    to `seq` are safely committed (spec Part 7/24) - never before. Uses
    MAX() so an out-of-order or repeated call can never move the checkpoint
    backwards."""
    assert stage in _STAGES
    conn.execute(
        f"UPDATE sessions SET {stage}_checkpoint = MAX({stage}_checkpoint, ?) WHERE id = ?",
        (seq, session_id),
    )
    conn.commit()


def record_stage_attempt(conn: sqlite3.Connection, session_id: str, stage: str, status: str,
                          error: str | None = None):
    """Records one stage's attempt outcome. 'retryable_failed' and
    'permanently_failed' increment that stage's retry_count; 'deferred' and
    'completed' never do (spec Part 8)."""
    assert stage in _STAGES
    if status in ("retryable_failed", "permanently_failed"):
        conn.execute(
            f"""UPDATE sessions
                SET {stage}_status = ?, {stage}_last_error = ?, {stage}_last_attempt_at = ?,
                    {stage}_retry_count = {stage}_retry_count + 1
                WHERE id = ?""",
            (status, error, time.time(), session_id),
        )
    else:
        conn.execute(
            f"UPDATE sessions SET {stage}_status = ?, {stage}_last_error = ?, {stage}_last_attempt_at = ? WHERE id = ?",
            (status, error, time.time(), session_id),
        )
    conn.commit()
    _sync_legacy_overall_status(conn, session_id)


def get_stage_retry_count(conn: sqlite3.Connection, session_id: str, stage: str) -> int:
    return get_stage_state(conn, session_id, stage)["retry_count"]


# priority order for deriving the legacy overall status - worst state wins,
# so a glance at extraction_status still tells you "is everything fine?"
_STATUS_PRIORITY = ["permanently_failed", "retryable_failed", "processing", "deferred", "pending", "completed"]


def _sync_legacy_overall_status(conn: sqlite3.Connection, session_id: str):
    """Keeps the legacy `extraction_status` column (spec V2.1, still read by
    older tooling/tests) roughly in sync with the two real stage statuses,
    for display purposes only - nothing in V2.2 branches on this column."""
    det = get_stage_state(conn, session_id, "deterministic")["status"]
    llm = get_stage_state(conn, session_id, "llm")["status"]
    worst = min((det, llm), key=lambda s: _STATUS_PRIORITY.index(s) if s in _STATUS_PRIORITY else 999)
    conn.execute("UPDATE sessions SET extraction_status = ? WHERE id = ?", (worst, session_id))
    conn.commit()


def get_sessions_needing_extraction(conn: sqlite3.Connection) -> list[str]:
    """V2.2 replacement for get_pending_sessions() as the actual resume-on-
    startup query: any session where EITHER stage still has unfinished work.
    Includes 'deferred' (spec Part 8/Test 5: becomes eligible again once
    budget resets - it was never a failure). Excludes a stage only once it's
    'completed' or 'permanently_failed' (Part 11: no infinite retry loops).

    V2.3 Part 4 fix: a status of 'completed' or 'permanently_failed' no
    longer hides a session with genuinely new messages after its checkpoint.
    Status describes what happened on the LAST attempt; it is not the
    definition of whether new work exists. This query now ORs the old
    status-based check with a direct checkpoint comparison (see
    has_pending_deterministic_work / has_pending_llm_work below), so a
    session correctly reappears here the moment new messages are added,
    regardless of what its last recorded status was."""
    unfinished = ("pending", "processing", "retryable_failed", "deferred")
    placeholders = ",".join("?" * len(unfinished))
    rows = conn.execute(
        f"""SELECT id FROM sessions
            WHERE deterministic_status IN ({placeholders})
               OR llm_status IN ({placeholders})""",
        (*unfinished, *unfinished),
    ).fetchall()
    status_flagged = {r["id"] for r in rows}

    all_session_ids = {r["id"] for r in conn.execute("SELECT id FROM sessions").fetchall()}
    checkpoint_flagged = {
        sid for sid in all_session_ids
        if has_pending_deterministic_work(conn, sid) or has_pending_llm_work(conn, sid)
    }

    return list(status_flagged | checkpoint_flagged)


# --- V2.3 Part 4: checkpoint-derived pending-work discovery -----------------
#
# THE central rule this codebase now follows: "a status tells us what
# happened previously; a checkpoint tells us what work has actually been
# completed." These two functions are the ONLY place pending-work existence
# is decided from message sequences vs checkpoints - callers (the discovery
# query above, main.py, tests) should use these rather than re-deriving the
# comparison inline, so the definition stays in one place.

def get_latest_relevant_seq(conn: sqlite3.Connection, session_id: str, stage: str) -> int:
    """The 'relevant' message set differs per stage (spec Part 4's explicit
    warning not to use one generic comparison for every stage):
      - deterministic: only USER messages are ever extracted from, so the
        latest relevant seq for detecting genuinely new *extraction* work is
        the latest USER message's seq. (Note: run_deterministic_stage itself
        still advances the checkpoint over assistant messages too, once
        examined - Part 5 - but a session with ONLY new assistant messages
        and no new user messages has no pending deterministic *work* in the
        sense this function reports, even before that examine-and-skip pass runs.)
      - llm: the LLM extractor considers full conversational context (both
        roles), so any new message of either role counts as relevant.
    """
    assert stage in _STAGES
    if stage == "deterministic":
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS n FROM messages WHERE session_id = ? AND role = 'user'",
            (session_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS n FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return int(row["n"])


def has_pending_work(conn: sqlite3.Connection, session_id: str, stage: str) -> bool:
    """THE authoritative pending-work check (spec Part 4): latest relevant
    message sequence > this stage's checkpoint - independent of status."""
    checkpoint = get_checkpoint(conn, session_id, stage)
    latest = get_latest_relevant_seq(conn, session_id, stage)
    return latest > checkpoint


def has_pending_deterministic_work(conn: sqlite3.Connection, session_id: str) -> bool:
    return has_pending_work(conn, session_id, "deterministic")


def has_pending_llm_work(conn: sqlite3.Connection, session_id: str) -> bool:
    return has_pending_work(conn, session_id, "llm")
