"""
Extraction queue (spec #17-18). The actual pending/processing/completed/failed
state lives on the `sessions` table (see sessions/manager.py) so it's
crash-safe by construction - this module just gives it a dedicated,
spec-matching name/entry point for the orchestration in main.py.
"""

from pralay.sessions.manager import (
    get_pending_sessions, set_extraction_status,
    record_extraction_attempt, get_retry_count,
)

__all__ = [
    "get_pending_sessions", "set_extraction_status",
    "record_extraction_attempt", "get_retry_count",
]
