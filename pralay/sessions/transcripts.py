"""
Raw transcript mirror, kept as plain JSONL alongside the DB `messages` table.

Why both: the `messages` table is the query-optimized, crash-tracked copy
(joined against extraction_status); the JSONL file is the plain-text,
human-auditable, portable copy per the project's "everything should be
`ls`-able and inspectable" philosophy. Neither is authoritative over the
other for facts - the fact graph is - but between these two, the DB row is
written first (transactionally tied to extraction-status tracking), so if
only one exists after a crash, trust the DB.

V2.1 change (spec Part 4 + Part 12):
  - Every JSONL record now carries the SAME `id` as its SQLite `messages` row
    (passed in by the caller - see sessions/manager.new_message_id()), so a
    fact's evidence.message_id can be resolved back to an exact line in
    either storage layer.
  - Added load_session_transcript(), the single central function the rest of
    the app (context compiler, extraction) should call instead of
    load_transcript() directly. It tries hot storage, then cold, then
    returns [] as a controlled failure - callers never need to know or care
    where a transcript physically lives.
"""

import json
import time
from pathlib import Path

from pralay.config.settings import SESSIONS_HOT_DIR, SESSIONS_COLD_DIR, HOT_SESSION_LIMIT


def append_to_transcript(session_id: str, message_id: str, role: str, content: str,
                          meta: dict | None = None):
    path = SESSIONS_HOT_DIR / f"{session_id}.jsonl"
    record = {
        "id": message_id,
        "ts": time.time(),
        "role": role,
        "content": content,
        "meta": meta or {},
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_transcript(session_id: str) -> list[dict]:
    """Hot storage only. Prefer load_session_transcript() below unless you
    specifically only care about not-yet-archived sessions."""
    path = SESSIONS_HOT_DIR / f"{session_id}.jsonl"
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_cold_transcript(session_id: str) -> list[dict]:
    import gzip
    path = SESSIONS_COLD_DIR / f"{session_id}.jsonl.gz"
    if not path.exists():
        return []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_session_transcript(session_id: str) -> list[dict]:
    """Central transcript loader (spec V2.1 Part 12). Try hot, then cold,
    then return [] as a controlled failure. No other component should need
    to know where a transcript physically lives - this is important for
    crash recovery and extraction retries, where a session may have been
    archived to cold storage between when it closed and when extraction
    finally runs (or re-runs, on retry)."""
    turns = load_transcript(session_id)
    if turns:
        return turns
    return load_cold_transcript(session_id)


def archive_old_sessions():
    """Hygiene pass (spec Part 24): gzip-compress oldest hot sessions into cold/
    once sessions/hot exceeds HOT_SESSION_LIMIT. Archiving never deletes -
    cold data remains readable via load_cold_transcript() /
    load_session_transcript()."""
    import gzip
    import shutil

    hot_files = sorted(SESSIONS_HOT_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    overflow = len(hot_files) - HOT_SESSION_LIMIT
    if overflow <= 0:
        return

    for path in hot_files[:overflow]:
        cold_path = SESSIONS_COLD_DIR / (path.name + ".gz")
        with open(path, "rb") as f_in, gzip.open(cold_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        path.unlink()
