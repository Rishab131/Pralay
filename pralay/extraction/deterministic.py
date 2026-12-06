"""
Deterministic extraction (spec V2.1 Part 8). Catches obvious patterns
locally, with zero OpenRouter requests, before falling back to the LLM
extractor for anything more semantically subtle. Intentionally conservative -
only matches high-confidence, unambiguous phrasing. Anything not matched here
still gets picked up by the LLM pass, so recall isn't a concern; this is
purely a quota-saving optimization; correctness relies on the LLM pass.

V2.1 CHANGE: the V2 version concatenated an entire session into one giant
text blob and then attached "first 200 characters of the session" as
evidence for every fact extracted from it - invalid provenance, since a fact
found near the end of the session got evidence text from the beginning.

This now operates strictly at the MESSAGE level: extract_message() takes one
message dict ({id, session_id, role, content}) and returns facts whose
evidence is that exact message - never a concatenation of others.
"""

import re

from pralay.memory.facts import ExtractedFact

# (regex, subject_type, predicate, object_type) - object captured in group 1
PATTERNS = [
    (re.compile(r"\bmy name is (\w+)", re.I), "person", "named", None),
    (re.compile(r"\bi(?:'m| am) learning ([\w+.# ]+?)(?:[.,]|$)", re.I), "language_or_skill", "learning", None),
    (re.compile(r"\bi(?:'m| am) working on ([\w+.# -]+?)(?:[.,]|$)", re.I), "project", "working_on", None),
    (re.compile(r"\bi use ([\w+.# ]+?)(?:[.,]|$)", re.I), "tool", "uses", None),
    (re.compile(r"\bi prefer(?:red)? ([\w+.# ]+?)(?:[.,]|$)", re.I), "tool", "prefers", None),
]


def extract_message(message: dict, subject_name: str = "user", subject_type: str = "person") -> list[ExtractedFact]:
    """Extracts facts from ONE message, with evidence pinned to exactly that
    message's id/session/text - never a concatenation of other messages
    (spec Part 8). Only meaningful for user-authored messages; callers should
    only pass role == 'user' messages (the deterministic patterns above are
    written for first-person user statements)."""
    text = message.get("content", "")
    session_id = message.get("session_id")
    message_id = message.get("id")
    role = message.get("role", "user")

    facts = []
    for pattern, obj_type_hint, predicate, _ in PATTERNS:
        for match in pattern.finditer(text):
            object_value = match.group(1).strip()
            if not object_value:
                continue
            common_kwargs = dict(
                session_id=session_id,
                message_id=message_id,
                source_text=match.group(0).strip(),
                source_role=role,
                source_type="deterministic_extraction",
            )
            if predicate == "named":
                facts.append(ExtractedFact(
                    subject_name=subject_name, subject_type=subject_type,
                    predicate="named", object_literal=object_value, confidence=0.95,
                    **common_kwargs,
                ))
            else:
                facts.append(ExtractedFact(
                    subject_name=subject_name, subject_type=subject_type,
                    predicate=predicate, object_name=object_value,
                    object_type=obj_type_hint, confidence=0.8,
                    **common_kwargs,
                ))
    return facts


def extract_deterministic(text: str, subject_name: str = "user", subject_type: str = "person") -> list[ExtractedFact]:
    """Back-compat wrapper for callers that only have raw text and no message
    envelope (e.g. quick scripts/tests). Produces facts with NO message-level
    provenance - prefer extract_message() wherever a real message id is
    available, which is everywhere in the live pipeline (spec Part 8)."""
    return extract_message({"content": text, "session_id": None, "id": None, "role": "user"},
                            subject_name=subject_name, subject_type=subject_type)
