"""
Fact merge logic (spec #3-4 fix; V2.2 Part 10-14/27 memory trust + Part 4
idempotency).

The V1 bug: (same subject + same predicate + different object) was always
treated as a contradiction requiring supersession. V2 fixed that with
predicate-aware cardinality ('single' | 'multi') and conflict_behavior
('supersede' | 'coexist' | 'manual_review').

V2.2 adds a second axis on top: SOURCE AUTHORITY (memory/trust.py). Two
principles, in order:
  1. A fact whose authority is below PERMANENT_FACT_MIN_AUTHORITY (i.e. an
     unconfirmed assistant-generated statement) is never written as a normal
     'active' fact - it's stored as 'inferred' instead, invisible to normal
     retrieval, until it's independently confirmed (extraction/confirmation.py).
  2. Even an authoritative-enough fact cannot supersede an EXISTING active
     fact of higher authority on a single-cardinality predicate - the
     lower-authority claim is kept only as a separate, clearly-marked
     'inferred' record instead of silently overwriting the trusted one.

Every merge is also idempotent (spec Part 3/4): re-submitting the exact same
(subject, predicate, object) - active OR inferred - never creates a second
row; it just touches the existing one and reports "no real mutation"
(the (fact_id, mutated) return tuple) so callers like memory/graph.py can
skip a category-version bump for pure retries (spec Part 20).
"""

import sqlite3
import time
import uuid
from dataclasses import dataclass, field

from pralay.memory.entity_resolution import resolve_or_create_entity_for_ingestion
from pralay.memory.predicates import get_predicate_rule
from pralay.memory.database import bump_version
from pralay.memory.trust import compute_authority
from pralay.config.settings import PERMANENT_FACT_MIN_AUTHORITY


@dataclass
class ExtractedFact:
    subject_name: str
    subject_type: str
    predicate: str
    object_name: str | None = None
    object_type: str | None = None
    object_literal: str | None = None
    confidence: float = 1.0
    category_paths: list[str] = field(default_factory=list)

    # --- Provenance (spec V2.1 Part 4-7) ---
    session_id: str | None = None
    message_id: str | None = None
    source_text: str | None = None
    source_role: str | None = None
    source_type: str | None = None

    # --- V2.2 Part 14: explicit authority override ---
    # Normally left None and computed from (source_type, source_role) via
    # memory.trust.compute_authority() at merge time. Only set this directly
    # for a deliberate, out-of-band promotion (see extraction/confirmation.py,
    # which sets it to USER_CONFIRMED_INFERENCE) or a test that wants to pin
    # an exact authority value.
    authority: int | None = None


def _find_exact_fact(conn, subject_id, predicate, object_entity_id, object_literal, status="active"):
    if object_entity_id is not None:
        return conn.execute(
            """SELECT * FROM facts WHERE subject_id=? AND predicate=? AND object_entity_id=? AND status=?""",
            (subject_id, predicate, object_entity_id, status),
        ).fetchone()
    return conn.execute(
        """SELECT * FROM facts WHERE subject_id=? AND predicate=? AND object_literal=? AND status=?""",
        (subject_id, predicate, object_literal, status),
    ).fetchone()


def _find_any_active_fact_for_predicate(conn, subject_id, predicate):
    return conn.execute(
        "SELECT * FROM facts WHERE subject_id=? AND predicate=? AND status='active'",
        (subject_id, predicate),
    ).fetchone()


def _insert_fact(conn, subject_id, predicate, object_entity_id, object_literal, confidence,
                  authority: int, status="active") -> str:
    fact_id = str(uuid.uuid4())
    now = time.time()
    conn.execute(
        """INSERT INTO facts
           (id, subject_id, predicate, object_entity_id, object_literal, status,
            confidence, authority, created_at, updated_at, valid_from, valid_to)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
        (fact_id, subject_id, predicate, object_entity_id, object_literal, status,
         confidence, authority, now, now, now),
    )
    conn.commit()
    return fact_id


def _touch_fact(conn, fact_id: str):
    conn.execute("UPDATE facts SET updated_at = ? WHERE id = ?", (time.time(), fact_id))
    conn.commit()


def _supersede_fact(conn, fact_id: str):
    now = time.time()
    conn.execute(
        "UPDATE facts SET status='superseded', valid_to=?, updated_at=? WHERE id=?",
        (now, now, fact_id),
    )
    conn.commit()


def merge_fact(conn: sqlite3.Connection, fact: ExtractedFact) -> tuple[str, bool, int]:
    """
    Merges one extracted fact into the graph using predicate-aware AND
    authority-aware rules. Returns (fact_id, mutated, authority) where
    mutated is False for a pure idempotent re-touch (no new row, no status
    change) and True for any real write (insert, supersede, or a new
    inferred/disputed row); authority is the exact value this call used for
    its decision (respecting an explicit ExtractedFact.authority override) -
    callers (memory/graph.py) record this SAME value on the evidence row, so
    effective-authority (memory/trust.py) is always consistent with what
    this function actually decided (V2.3 Part 10).
    """
    subject_id = resolve_or_create_entity_for_ingestion(conn, fact.subject_name, fact.subject_type)
    object_entity_id = None
    if fact.object_name is not None:
        object_entity_id = resolve_or_create_entity_for_ingestion(conn, fact.object_name, fact.object_type or "entity")

    authority = fact.authority if fact.authority is not None else compute_authority(fact.source_type, fact.source_role)

    # --- Idempotency first (spec Part 3-4): identical content already on file? ---
    existing_active = _find_exact_fact(conn, subject_id, fact.predicate, object_entity_id, fact.object_literal, status="active")
    if existing_active:
        _touch_fact(conn, existing_active["id"])
        return existing_active["id"], False, authority

    existing_inferred = _find_exact_fact(conn, subject_id, fact.predicate, object_entity_id, fact.object_literal, status="inferred")
    if existing_inferred and authority < PERMANENT_FACT_MIN_AUTHORITY:
        _touch_fact(conn, existing_inferred["id"])
        return existing_inferred["id"], False, authority
    # else: an inferred duplicate exists but the NEW authority is high enough
    # to be permanent - fall through and create/merge the real active fact;
    # the old inferred row is left in place as a historical trace.

    # --- Memory trust gate (spec Part 10-11): not authoritative enough to be
    # a permanent fact at all - store as 'inferred', never 'active'. ---
    if authority < PERMANENT_FACT_MIN_AUTHORITY:
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="inferred")
        bump_version(conn)
        return fact_id, True, authority

    rule = get_predicate_rule(conn, fact.predicate)

    if rule["cardinality"] == "multi":
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="active")
        bump_version(conn)
        return fact_id, True, authority

    # --- cardinality == 'single' ---
    existing = _find_any_active_fact_for_predicate(conn, subject_id, fact.predicate)
    new_value = object_entity_id if object_entity_id else fact.object_literal

    if existing is None:
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="active")
        bump_version(conn)
        return fact_id, True, authority

    existing_value = existing["object_entity_id"] or existing["object_literal"]
    if existing_value == new_value:
        _touch_fact(conn, existing["id"])
        return existing["id"], False, authority

    # --- genuine conflict on a single-cardinality predicate ---
    existing_authority = existing["authority"] if existing["authority"] is not None else PERMANENT_FACT_MIN_AUTHORITY
    if authority < existing_authority:
        # spec Part 13/27: lower authority must NOT automatically overwrite
        # higher authority. Keep the existing fact untouched; store the new
        # claim only as a clearly-marked, separately-retrievable inference.
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="inferred")
        bump_version(conn)
        return fact_id, True, authority

    if rule["conflict_behavior"] == "supersede":
        _supersede_fact(conn, existing["id"])
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="active")
    elif rule["conflict_behavior"] == "manual_review":
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="disputed")
    else:  # 'coexist' registered on a single-cardinality predicate - unusual but don't crash
        fact_id = _insert_fact(conn, subject_id, fact.predicate, object_entity_id,
                                fact.object_literal, fact.confidence, authority, status="active")

    bump_version(conn)
    return fact_id, True, authority
