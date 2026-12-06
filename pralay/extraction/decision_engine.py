"""
Extraction Decision Engine (spec V2.1 Part 9-10).

The user runs entirely on free OpenRouter models under a strict zero-cost
requirement, so this module decides - deterministically, no LLM call - WHETHER
a session's messages are worth spending a batched LLM extraction request on
at all. Deterministic extraction (extraction/deterministic.py) ALWAYS runs
and is always free; this only gates the semantic LLM pass.

Scoring is a simple deterministic keyword/pattern heuristic over the
session's user messages, using the weights in config.settings.IMPORTANCE_SCORE_WEIGHTS.
Exact wording is intentionally simple/greppable rather than clever, matching
the project's "cheap heuristic first" philosophy used elsewhere
(routing/task_router.py, routing/category_router.py).
"""

import re
from dataclasses import dataclass, field

from pralay.config.settings import IMPORTANCE_SCORE_WEIGHTS, LLM_EXTRACTION_SCORE_THRESHOLD

# (category key into IMPORTANCE_SCORE_WEIGHTS, regex patterns)
_HIGH_PATTERNS = {
    "explicit_preference": [r"\bi prefer\b", r"\bi (?:really )?like\b", r"\bi (?:really )?hate\b",
                             r"\bmy favorite\b", r"\bi always use\b", r"\bi never use\b"],
    "explicit_decision": [r"\bi(?:'ve| have)? decided\b", r"\blet's go with\b", r"\bwe(?:'ll| will) use\b",
                           r"\bfinal(?:ized|ly settled on)\b"],
    "architecture_decision": [r"\barchitecture\b", r"\bdesign pattern\b", r"\bschema\b",
                               r"\bmicroservice\b", r"\bmonolith\b", r"\bdatabase design\b"],
}
_MEDIUM_PATTERNS = {
    "long_term_project_detail": [r"\bi(?:'m| am) working on\b", r"\bmy project\b", r"\bi(?:'m| am) (?:an? engineer|building)\b", r"\brepo\b", r"\bcodebase\b"],
    "persistent_technical_configuration": [r"\bconfig\b", r"\benvironment variable\b", r"\bversion \d",
                                            r"\bsettings\.py\b", r"\bstack\b"],
    "useful_background": [r"\bi(?:'m| am) learning\b", r"\bi use\b", r"\bi work as\b", r"\bi study\b"],
}
_LOW_PATTERNS = {
    "casual_conversation": [r"\bhow are you\b", r"\blol\b", r"\bhaha\b", r"^\s*(cool|nice|ok|okay|thanks)\s*[.!]?\s*$"],
    "greeting_small_talk": [r"^\s*(hi|hello|hey|good morning|good evening)[.! ]*$"],
}

_ALL_PATTERNS = {**_HIGH_PATTERNS, **_MEDIUM_PATTERNS, **_LOW_PATTERNS}


@dataclass
class ExtractionDecision:
    use_llm: bool
    score: float
    reasons: list[str] = field(default_factory=list)


def score_message(text: str) -> tuple[float, list[str]]:
    text_lower = text.lower()
    score = 0.0
    reasons = []
    for category, patterns in _ALL_PATTERNS.items():
        weight = IMPORTANCE_SCORE_WEIGHTS.get(category, 0)
        for pattern in patterns:
            if re.search(pattern, text_lower):
                score += weight
                reasons.append(f"{category} ({'+' if weight >= 0 else ''}{weight}): matched {pattern!r}")
                break  # one hit per category per message is enough signal
    return score, reasons


def score_session(messages: list[dict]) -> tuple[float, list[str]]:
    """messages: list of {role, content, ...}. Only user messages are scored -
    assistant text doesn't indicate what the USER finds important."""
    total = 0.0
    all_reasons: list[str] = []
    for m in messages:
        if m.get("role") != "user":
            continue
        s, reasons = score_message(m.get("content", ""))
        total += max(0.0, s)
        all_reasons.extend(reasons)
    return total, all_reasons


def decide(messages: list[dict], threshold: float = LLM_EXTRACTION_SCORE_THRESHOLD) -> ExtractionDecision:
    """Returns whether this batch of messages is worth an LLM extraction
    request. Ambiguous-but-plausibly-valuable sessions (score exactly at the
    threshold) are included, per spec Part 9's "ambiguous high-value
    information" carve-out - the threshold itself is the tuning knob, not a
    second heuristic."""
    score, reasons = score_session(messages)
    return ExtractionDecision(use_llm=score >= threshold, score=score, reasons=reasons)
