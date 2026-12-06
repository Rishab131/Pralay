"""
Active task state (spec #13): "what is the user currently trying to
accomplish?" - distinct from permanent memory. This does NOT automatically
become a fact-graph entry; it's ephemeral working memory for the current
session, persisted to disk only so a crash mid-session doesn't lose it.
"""

import json
from pathlib import Path

from pralay.config.settings import SESSIONS_HOT_DIR

DEFAULT_STATE = {
    "active_goal": None,
    "current_problem": None,
    "current_files": [],
    "current_decisions": [],
    "open_questions": [],
}


def _path(session_id: str) -> Path:
    return SESSIONS_HOT_DIR / f"{session_id}.task_state.json"


def load_task_state(session_id: str) -> dict:
    path = _path(session_id)
    if not path.exists():
        return dict(DEFAULT_STATE)
    return json.loads(path.read_text())


def save_task_state(session_id: str, state: dict):
    _path(session_id).write_text(json.dumps(state, indent=2))


def update_task_state(session_id: str, **kwargs) -> dict:
    state = load_task_state(session_id)
    state.update(kwargs)
    save_task_state(session_id, state)
    return state
