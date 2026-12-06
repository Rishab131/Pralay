"""
Memory Trust Policy (spec V2.2 Part 10-14, Part 27-28).

Core principle: the chatbot must never treat its own unconfirmed statements
as authoritative facts about the user or the world. Every piece of evidence
implies an authority level, purely as a function of WHO said it
(source_role) and HOW it entered the system (source_type) - never a second,
independently-stored trust score that could drift from the provenance that
justifies it (spec Part 14: "the source of authority should ultimately be
explainable through provenance").

This is deliberately a flat lookup, not a probabilistic system (Part 28).
"""

from pralay.config.settings import AUTHORITY_LEVELS


def compute_authority(source_type: str | None, source_role: str | None) -> int:
    """Pure function of (source_type, source_role) -> an AUTHORITY_LEVELS value.

    Precedence:
      1. source_type-specific overrides that don't depend on who's "speaking"
         (an imported document or trusted tool result is equally authoritative
         regardless of source_role).
      2. Otherwise, authority follows WHO the statement came from:
         source_role == 'user'      -> USER_EXPLICIT       (the highest tier)
         source_role == 'assistant' -> ASSISTANT_GENERATED  (the lowest tier -
             this is the Part 10 rule: the model's own words about the user
             are never automatically authoritative, no matter which
             extraction path produced them)
      3. Anything else (no source_role, e.g. a hand-built fact with no
         provenance at all) falls back to SYSTEM_INFERENCE - matches how a
         provenance-less V2.1 ExtractedFact already behaved, so this doesn't
         change old behavior for callers that never adopted authority.
    """
    if source_type == "document":
        return AUTHORITY_LEVELS["TRUSTED_DOCUMENT"]
    if source_type == "tool_result":
        return AUTHORITY_LEVELS["TRUSTED_TOOL"]
    if source_type == "user_confirmation":
        return AUTHORITY_LEVELS["USER_CONFIRMED_INFERENCE"]
    if source_type == "system":
        return AUTHORITY_LEVELS["TRUSTED_DOCUMENT"]

    if source_role == "user":
        return AUTHORITY_LEVELS["USER_EXPLICIT"]
    if source_role == "assistant":
        return AUTHORITY_LEVELS["ASSISTANT_GENERATED"]

    return AUTHORITY_LEVELS["SYSTEM_INFERENCE"]


# --- V2.3 Part 10: effective authority derived from evidence ---------------
#
# THE V2.3 FIX: a fact's `authority` column (memory/schema.py) was, through
# V2.2, set once at insert time and left untouched by _touch_fact() on later
# reconfirmations - so it reflected whichever write happened to create the
# row, not the strongest evidence actually on file. If a fact was first
# written from a low-authority source and LATER reconfirmed by a real user
# statement with the same value, the cached column stayed low even though a
# user statement now backs it.
#
# Design note: effective authority is computed as MAX(evidence.authority)
# over each fact's own evidence rows - NOT by recomputing
# compute_authority(source_type, source_role) fresh from each evidence row.
# The first attempt at this did the latter and broke every caller that uses
# ExtractedFact.authority as an explicit override (memory/facts.py's
# documented escape hatch, used by extraction/confirmation.py's promotion
# path and by tests that pin an exact authority) - recomputing from
# source_type/source_role alone silently discarded that override the moment
# evidence was refreshed. Storing the authority actually used for each write
# directly on its evidence row (memory/evidence.py) means MAX() over those
# rows is always right by construction, whether that authority came from
# compute_authority() or an explicit override - there's no second
# computation to disagree with the first.

def get_effective_authority(conn, fact_id: str) -> int:
    """Recomputes authority fresh from every evidence row's stored authority
    for this fact - never trusts the cached facts.authority column blindly.
    Falls back to SYSTEM_INFERENCE if the fact has no evidence at all (e.g.
    a hand-built fact in a test that skipped add_evidence)."""
    rows = conn.execute(
        "SELECT authority FROM evidence WHERE fact_id = ? AND authority IS NOT NULL", (fact_id,)
    ).fetchall()
    if not rows:
        return AUTHORITY_LEVELS["SYSTEM_INFERENCE"]
    return max(row["authority"] for row in rows)


def refresh_effective_authority(conn, fact_id: str) -> int:
    """Recomputes and writes the cached authority column. Called after every
    evidence insertion (memory/graph.py) - safe to call redundantly, it's
    idempotent (recomputing the same evidence set yields the same result)."""
    effective = get_effective_authority(conn, fact_id)
    conn.execute("UPDATE facts SET authority = ? WHERE id = ?", (effective, fact_id))
    conn.commit()
    return effective
