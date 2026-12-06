"""
Global open-thread store (spec V2.2 Part 21-22).

sessions/task_state.py's per-session open_questions is convenient for the
context compiler (it reads one session's state), but it lives in
SESSIONS_HOT_DIR, filed under that one session. Spec Part 21 requires that
"globally active tasks/open threads must remain available even if the
original transcript moves to cold storage" - and Part 22 asks for a single,
clearly-owned store rather than scattering this further.

This is a small, deliberately simple JSON file at the DATA_DIR root (NOT
under sessions/hot/, so archive_old_sessions() moving *.jsonl transcripts to
cold storage can never affect it). It is additive to, not a replacement for,
task_state.py's per-session view: main.py writes to both, so existing
context-compiler behavior (which reads per-session task state) is unchanged,
while this file gives open threads a durable, session-independent home.
"""

import json
import time
import uuid
from pathlib import Path

from pralay.config.settings import DATA_DIR

_PATH = DATA_DIR / "open_threads.json"


def _load() -> list[dict]:
    if not _PATH.exists():
        return []
    return json.loads(_PATH.read_text())


def _save(threads: list[dict]):
    _PATH.write_text(json.dumps(threads, indent=2))


def add_open_threads(session_id: str, texts: list[str]) -> list[dict]:
    """Idempotent by text: re-adding the same open-thread text (e.g. from a
    re-run extraction pass) never creates a duplicate open entry."""
    if not texts:
        return _load()
    threads = _load()
    existing_open_texts = {t["text"] for t in threads if t["status"] == "open"}
    for text in texts:
        if text in existing_open_texts:
            continue
        threads.append({
            "id": str(uuid.uuid4()), "session_id": session_id, "text": text,
            "status": "open", "created_at": time.time(),
        })
        existing_open_texts.add(text)
    _save(threads)
    return threads


def list_open_threads() -> list[dict]:
    return [t for t in _load() if t["status"] == "open"]


def resolve_open_thread(thread_id: str):
    threads = _load()
    for t in threads:
        if t["id"] == thread_id:
            t["status"] = "resolved"
            t["resolved_at"] = time.time()
    _save(threads)
