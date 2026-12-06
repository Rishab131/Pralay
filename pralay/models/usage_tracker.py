"""
Local API usage tracking (spec V2.1 Part 23). The app runs entirely on free
OpenRouter models, but "free" still has daily/per-minute ceilings - this
module tracks local usage so the app can answer "how many requests today?"
and, more importantly, so background extraction can't silently burn through
the whole day's quota and leave nothing for normal chat.

Budget split (config.settings):
  RESERVED_CHAT_REQUESTS_PER_DAY               - never counted against by background calls
  BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY - the rest of the daily ceiling

Chat requests are never blocked by this module - only background
(is_background=True) calls check the background budget before firing.
"""

import sqlite3
import time
import uuid
from datetime import date

from pralay.config.settings import BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY


class BackgroundBudgetExceeded(Exception):
    """Raised when a background (non-chat) request would exceed the daily
    background extraction budget. Callers should treat this as 'skip for
    now, try again tomorrow' rather than a hard error."""
    pass


def _today() -> str:
    return date.today().isoformat()


def record_usage(conn: sqlite3.Connection, model: str, task_type: str,
                  is_background: bool = False, success: bool = True,
                  request_id: str | None = None, attempt_number: int = 1,
                  failure_reason: str | None = None,
                  input_tokens: int | None = None, output_tokens: int | None = None):
    """V2.2 Part 18: records one ACTUAL PROVIDER ATTEMPT, not one logical
    router.generate() call. A single logical request that falls back through
    2 models produces 2 rows here (sharing `request_id`) - see
    models/router.py, which calls this once per attempt via the provider's
    on_attempt callback."""
    conn.execute(
        """INSERT INTO api_usage
           (id, request_id, date, ts, model, task_type, attempt_number,
            is_background, success, failure_reason, input_tokens, output_tokens, request_count)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (str(uuid.uuid4()), request_id, _today(), time.time(), model, task_type, attempt_number,
         int(is_background), int(success), failure_reason, input_tokens, output_tokens),
    )
    conn.commit()


def get_usage_today(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM api_usage WHERE date = ?", (_today(),)
    ).fetchone()
    total = row["n"] if row else 0

    bg_row = conn.execute(
        "SELECT COUNT(*) AS n FROM api_usage WHERE date = ? AND is_background = 1", (_today(),)
    ).fetchone()
    background = bg_row["n"] if bg_row else 0

    return {"date": _today(), "total_requests": total, "background_requests": background,
            "chat_requests": total - background}


def get_background_requests_remaining(conn: sqlite3.Connection) -> int:
    usage = get_usage_today(conn)
    return max(0, BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY - usage["background_requests"])


def check_background_budget(conn: sqlite3.Connection):
    """Raises BackgroundBudgetExceeded if a background request would exceed
    today's reserved background budget. Call BEFORE making the request."""
    if get_background_requests_remaining(conn) <= 0:
        raise BackgroundBudgetExceeded(
            f"Background extraction budget ({BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY}/day) "
            f"already used today. Extraction will resume tomorrow, or run it manually."
        )


def get_attempts_for_request(conn: sqlite3.Connection, request_id: str) -> list[dict]:
    """V2.2 Part 18: every actual provider attempt made for one logical
    generate() call, in attempt order - lets callers/tests distinguish
    "1 logical request" from "N provider attempts"."""
    rows = conn.execute(
        "SELECT * FROM api_usage WHERE request_id = ? ORDER BY attempt_number ASC", (request_id,)
    ).fetchall()
    return [dict(r) for r in rows]
