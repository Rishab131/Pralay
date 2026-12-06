"""
User-confirmation promotion (spec V2.2 Part 12; V2.3 Part 7 targeting fixes).

An assistant-generated inference is stored as a low-authority 'inferred'
fact (memory/facts.py's authority gate) - invisible to normal retrieval,
never able to overwrite a real fact. This module implements the ONE way
such a fact can become permanent: the user explicitly confirming it.

V2.3 Part 7 fix: the V2.2 version treated any message matching a
confirmation phrase (via unanchored regex .search()) as confirming EVERY
'inferred' fact tied to the immediately-preceding assistant message,
including a QUALIFIED confirmation like "Yes, but not the FreeRTOS part" -
which would have promoted the FreeRTOS inference too, exactly the unsafe
example the spec calls out. Three targeted fixes, chosen as the smallest
change compatible with the existing architecture (spec Part 7's "Option C":
a mechanism other than full pending_confirmation/inference_id records,
since evidence.message_id already gives every inferred fact a stable link
back to the specific assistant message that produced it - that IS the
targeting identity; we're removing the ways confirmation over-broadly
matched to it):

  1. NEGATION/QUALIFICATION GUARD: a response containing "but", "except",
     "not", "however", "actually", or an explicit "no" alongside an
     affirmation is never treated as an unqualified confirmation.
  2. MULTI-HYPOTHESIS GUARD: if the preceding assistant message produced
     MORE than one still-'inferred' fact, a plain "yes" no longer promotes
     all of them - only a single, unambiguous hypothesis is confirmable via
     this mechanism (per-hypothesis targeting via explicit ids is the
     fuller Option A the spec describes as "recommended" - deferred here,
     see the project's V2.3 changelog/limitations for why).
  3. EXPIRY: confirmation now only applies to the message IMMEDIATELY
     following the assistant inference - any intervening user message
     (confirmation or not) clears the pending link, so "yes" said much
     later in the conversation can no longer reach back to an old inference.
"""

import time
import sqlite3

from pralay.config.settings import AUTHORITY_LEVELS

CONFIRMATION_PATTERNS = [
    r"\byes\b", r"\byep\b", r"\byup\b", r"\bcorrect\b", r"\bexactly\b",
    r"\bthat'?s (?:correct|right)\b", r"\bthat is (?:correct|right)\b",
]

# V2.3 Part 7: any of these appearing alongside an affirmation means the
# response is QUALIFIED, not a clean confirmation - "yes, but...", "mostly",
# "not exactly", "actually...". Deliberately broad/conservative: when in
# doubt, refuse promotion rather than risk promoting an unconfirmed claim.
_QUALIFIER_PATTERNS = [
    r"\bbut\b", r"\bexcept\b", r"\bnot\b", r"\bhowever\b", r"\bactually\b",
    r"\bmostly\b", r"\bpartially\b", r"\bpartly\b", r"\bexcept for\b",
]

_NEGATION_PATTERNS = [
    r"^\s*no\b", r"\bthat'?s wrong\b", r"\bnot (?:correct|right)\b", r"\bincorrect\b",
]

import re as _re
_COMPILED_CONFIRMATIONS = [_re.compile(p, _re.I) for p in CONFIRMATION_PATTERNS]
_COMPILED_QUALIFIERS = [_re.compile(p, _re.I) for p in _QUALIFIER_PATTERNS]
_COMPILED_NEGATIONS = [_re.compile(p, _re.I) for p in _NEGATION_PATTERNS]


def is_negation(text: str) -> bool:
    text = (text or "").strip()
    return any(p.search(text) for p in _COMPILED_NEGATIONS)


def is_confirmation(text: str) -> bool:
    """Loose signal only: 'does this contain an affirmation word at all'.
    Use is_unqualified_confirmation() to decide whether to actually promote
    anything - this function alone is intentionally permissive so existing
    callers checking 'is this even confirmation-shaped' keep working."""
    text = (text or "").strip()
    if not text:
        return False
    return any(p.search(text) for p in _COMPILED_CONFIRMATIONS)


def is_unqualified_confirmation(text: str) -> bool:
    """V2.3 Part 7: the actual promotion gate. True only for a clean,
    unqualified affirmation - no negation, no qualifying language."""
    answer = (text or "").strip().casefold().rstrip(".!").strip()
    return _re.fullmatch(
        r"(?:yes|yep|yup|correct|exactly|that(?:'s| is) (?:correct|right))"
        r"(?:,? (?:that(?:'s| is) (?:correct|right)|correct|exactly))?", answer,
    ) is not None



def _promote_one(graph, inferred_fact_id: str, session_id: str, confirming_message_id: str,
                  confirming_text: str) -> str | None:
    from pralay.memory.facts import ExtractedFact  # local import: avoids a facts<->confirmation import cycle

    conn = graph.conn
    row = conn.execute(
        """SELECT f.predicate, f.object_literal, f.confidence,
                  s.canonical_name AS subject_name, s.entity_type AS subject_type,
                  o.canonical_name AS object_name, o.entity_type AS object_type
           FROM facts f
           JOIN entities s ON s.id = f.subject_id
           LEFT JOIN entities o ON o.id = f.object_entity_id
           WHERE f.id = ? AND f.status = 'inferred'""",
        (inferred_fact_id,),
    ).fetchone()
    if row is None:
        return None  # already promoted (or otherwise changed) by an earlier idempotent pass

    promoted_fact = ExtractedFact(
        subject_name=row["subject_name"], subject_type=row["subject_type"],
        predicate=row["predicate"], object_name=row["object_name"], object_type=row["object_type"],
        object_literal=row["object_literal"], confidence=row["confidence"],
        session_id=session_id, message_id=confirming_message_id,
        source_text=confirming_text, source_role="user", source_type="user_confirmation",
        authority=AUTHORITY_LEVELS["USER_CONFIRMED_INFERENCE"],
    )
    new_fact_id = graph.add_fact(promoted_fact)

    conn.execute(
        "UPDATE facts SET status='promoted', updated_at=? WHERE id=? AND status='inferred'",
        (time.time(), inferred_fact_id),
    )
    conn.commit()
    return new_fact_id


def promote_confirmed_inferences(graph, session_id: str, messages: list[dict]) -> list[str]:
    """Walks messages in order. A user message can only confirm the
    assistant message IMMEDIATELY BEFORE it (V2.3 Part 7 expiry fix: any
    intervening message, of either role, clears the link - a "yes" said
    many turns later can no longer reach back to an old inference).

    Promotion additionally requires (Part 7 targeting fixes):
      - the confirmation is unqualified (no "but"/"not"/negation - see
        is_unqualified_confirmation), and
      - the preceding assistant message produced EXACTLY ONE still-'inferred'
        fact - a plain "yes" after a multi-hypothesis message promotes
        nothing via this mechanism (conservative: no blanket promotion).

    Idempotent: promoting a fact flips its status from 'inferred' to
    'promoted', so re-scanning the same messages again never double-promotes.
    Returns the list of newly-created permanent fact ids."""
    conn: sqlite3.Connection = graph.conn
    promoted_ids = []
    pending_assistant_id = None  # cleared after every message, whether or not it was consumed

    for i, m in enumerate(messages):
        this_assistant_id = pending_assistant_id
        pending_assistant_id = None  # expire by default - Part 7: only the NEXT message can use it

        if m["role"] == "assistant":
            pending_assistant_id = m["id"]
            continue
        if m["role"] != "user":
            continue
        if not this_assistant_id:
            continue
        if not is_unqualified_confirmation(m["content"]):
            continue

        candidates = conn.execute(
            """SELECT DISTINCT f.id FROM facts f
               JOIN evidence e ON e.fact_id = f.id
               WHERE f.status = 'inferred' AND e.message_id = ?""",
            (this_assistant_id,),
        ).fetchall()

        if len(candidates) != 1:
            # Zero: nothing to confirm. More than one: a plain "yes" cannot
            # disambiguate which hypothesis it targets - refuse blanket
            # promotion (Part 7 Test 6) rather than guess.
            continue

        new_id = _promote_one(graph, candidates[0]["id"], session_id, m["id"], m["content"])
        if new_id:
            promoted_ids.append(new_id)

    return promoted_ids
