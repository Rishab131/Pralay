"""
Deterministic open-thread detection (spec V2.2 Part 15). Open threads and
temporary tasks should not depend entirely on an LLM extraction request -
this catches obvious "we'll pick this up later" phrasing locally, for free,
the same way extraction/deterministic.py catches obvious facts.

Deliberately conservative and pattern-based, same philosophy as the rest of
the project's zero-cost-first local heuristics (routing/, decision_engine.py).
Anything subtler is still caught by the LLM pass's own open_threads output
when that pass runs - this is a free supplement, not a replacement.
"""

import re

OPEN_THREAD_PATTERNS = [
    r"\bcontinue (?:this |debugging (?:the|this) )?(?:later|tomorrow)\b",
    r"\bwe'?ll continue\b",
    r"\bnext time\b",
    r"\bstill need to\b",
    r"\bneed to figure out\b",
    r"\bnot solved yet\b",
    r"\bcome back to this\b",
    r"\blet'?s finish (?:this )?later\b",
    r"\bpick (?:this|it) up (?:later|tomorrow|next time)\b",
]

_COMPILED = [re.compile(p, re.I) for p in OPEN_THREAD_PATTERNS]


def detect_open_threads(messages: list[dict]) -> list[str]:
    """messages: list of {role, content, ...}. Only user messages are
    scanned - an open thread is something the USER flagged as unfinished.
    Returns the raw matching sentences (trimmed), one per matching message,
    so main.py can merge them into task state exactly like an LLM-produced
    open thread - the two sources are indistinguishable once created."""
    threads = []
    for m in messages:
        if m.get("role") != "user":
            continue
        text = (m.get("content") or "").strip()
        if not text:
            continue
        for pattern in _COMPILED:
            if pattern.search(text):
                threads.append(text)
                break
    return threads
