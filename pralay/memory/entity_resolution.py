"""
Entity resolution (spec V2.1 Part 3, Part 13, Part 14). Entities are GLOBAL -
"Python" is one entity regardless of how many categories/facts reference it.

V2.1 CHANGE: this module used to expose a single resolve_or_create_entity()
that both READ and WROTE the graph, and it was being called from retrieval
paths (memory/graph.py's get_facts_about / get_related_entities). That let a
user simply *asking about* something unknown silently create a permanent
entity - a direct violation of "read operations must never mutate long-term
memory" (spec Part 2/3).

This module now has a hard split:

    READ-ONLY (never write anything, ever):
        resolve_entity()
        find_entity_by_name()
        find_entity_by_alias()
        search_entities()

    WRITE (only for deliberate graph ingestion - fact merge, explicit
    import, explicit memory creation - never from retrieval/routing/search):
        create_entity()
        create_entity_alias()
        resolve_or_create_entity_for_ingestion()

Matching pipeline (spec Part 13), cheapest/most-precise first:
  1. Exact canonical_name match (same entity_type)
  2. Exact alias match
  3. Normalized case-insensitive match
  4. Normalized punctuation/spacing match (e.g. "STM32 F401" ~ "STM32F401")
  5. Entity-type-aware re-ranking (type improves confidence, doesn't fragment identity)
  6. Local/free embedding similarity (optional, degrades gracefully if unavailable)
"""

import re
import sqlite3
import time
import uuid
import json

from pralay.config.settings import EMBEDDING_MATCH_THRESHOLD
from pralay.memory import embeddings as emb
from pralay.memory.database import bump_version

_PUNCT_SPACE_RE = re.compile(r"[\s\-_./]+")


def _normalize_casefold(name: str) -> str:
    return name.strip().casefold()


def _normalize_loose(name: str) -> str:
    """Collapses whitespace/punctuation so 'STM32 F401' and 'STM32-F401' and
    'stm32f401' all compare equal (spec Part 13 stage 4)."""
    return _PUNCT_SPACE_RE.sub("", name.strip().casefold())


# ---------------------------------------------------------------------------
# READ-ONLY: safe to call from retrieval, routing, context compilation, search.
# None of these ever INSERT, UPDATE, commit(), or bump_version().
# ---------------------------------------------------------------------------

def find_entity_by_name(conn: sqlite3.Connection, name: str, entity_type: str | None = None) -> str | None:
    """Stage 1: exact canonical_name match. entity_type optional - if given,
    narrows the match; if None, matches by name across all types."""
    if entity_type is not None:
        row = conn.execute(
            "SELECT id FROM entities WHERE canonical_name = ? AND entity_type = ?",
            (name, entity_type),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM entities WHERE canonical_name = ?", (name,)
        ).fetchone()
    return row["id"] if row else None


def find_entity_by_alias(conn: sqlite3.Connection, alias: str) -> str | None:
    """Stage 2: exact alias match."""
    row = conn.execute(
        "SELECT entity_id FROM entity_aliases WHERE alias = ?", (alias,)
    ).fetchone()
    return row["entity_id"] if row else None


def _find_by_casefold(conn: sqlite3.Connection, name: str, entity_type: str | None) -> str | None:
    """Stage 3: case-insensitive match against canonical names and aliases."""
    target = _normalize_casefold(name)
    if entity_type is not None:
        rows = conn.execute(
            "SELECT id, canonical_name FROM entities WHERE entity_type = ?", (entity_type,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT id, canonical_name FROM entities").fetchall()
    for row in rows:
        if _normalize_casefold(row["canonical_name"]) == target:
            return row["id"]

    alias_rows = conn.execute("SELECT entity_id, alias FROM entity_aliases").fetchall()
    for row in alias_rows:
        if _normalize_casefold(row["alias"]) == target:
            return row["entity_id"]
    return None


def _find_by_loose_normalization(conn: sqlite3.Connection, name: str, entity_type: str | None) -> str | None:
    """Stage 4: punctuation/spacing-insensitive match, e.g. STM32F401 vs
    'STM32 F401'. Entity-type-aware (stage 5): if entity_type is given and
    multiple loose matches exist, prefer the one with a matching type instead
    of unnecessarily fragmenting identity across near-identical spellings."""
    target = _normalize_loose(name)
    if not target:
        return None

    rows = conn.execute("SELECT id, canonical_name, entity_type FROM entities").fetchall()
    matches = [r for r in rows if _normalize_loose(r["canonical_name"]) == target]

    alias_rows = conn.execute(
        """SELECT ea.entity_id AS id, ea.alias AS canonical_name, e.entity_type AS entity_type
           FROM entity_aliases ea JOIN entities e ON e.id = ea.entity_id"""
    ).fetchall()
    matches += [r for r in alias_rows if _normalize_loose(r["canonical_name"]) == target]

    if not matches:
        return None
    if entity_type is not None:
        typed = [m for m in matches if m["entity_type"] == entity_type]
        if typed:
            return typed[0]["id"]
    return matches[0]["id"]


def _find_by_embedding(conn: sqlite3.Connection, name: str, entity_type: str | None) -> tuple[str | None, list[float] | None]:
    """Stage 6: local/free embedding similarity. Never requires a paid API;
    silently degrades to no-match if sentence-transformers isn't installed."""
    if not emb.is_available():
        return None, None
    try:
        candidate_vec = emb.embed(name)
    except emb.EmbeddingUnavailable:
        return None, None

    if entity_type is not None:
        rows = conn.execute(
            "SELECT id, embedding FROM entities WHERE entity_type = ? AND embedding IS NOT NULL",
            (entity_type,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, embedding FROM entities WHERE embedding IS NOT NULL"
        ).fetchall()

    best_id, best_score = None, 0.0
    for row in rows:
        existing_vec = json.loads(row["embedding"])
        score = emb.cosine_similarity(candidate_vec, existing_vec)
        if score > best_score:
            best_score, best_id = score, row["id"]

    if best_id is not None and best_score >= EMBEDDING_MATCH_THRESHOLD:
        return best_id, candidate_vec
    return None, candidate_vec


def resolve_entity(conn: sqlite3.Connection, name: str, entity_type: str | None = None) -> str | None:
    """READ-ONLY. Runs the full matching pipeline (stages 1-6) and returns an
    existing entity id, or None if nothing matches. NEVER creates anything -
    safe to call from retrieval, category/task routing, entity detection, or
    graph search. Asking about an unknown entity just returns None; it does
    not conjure the entity into existence (spec Part 3's core example)."""
    entity_id = find_entity_by_name(conn, name, entity_type)
    if entity_id:
        return entity_id

    entity_id = find_entity_by_alias(conn, name)
    if entity_id:
        return entity_id

    entity_id = _find_by_casefold(conn, name, entity_type)
    if entity_id:
        return entity_id

    entity_id = _find_by_loose_normalization(conn, name, entity_type)
    if entity_id:
        return entity_id

    entity_id, _candidate_vec = _find_by_embedding(conn, name, entity_type)
    return entity_id


def search_entities(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[dict]:
    """READ-ONLY substring search over canonical names + aliases, for
    entity-detection style lookups. Never creates anything."""
    q = f"%{query.lower()}%"
    rows = conn.execute(
        """SELECT DISTINCT e.id, e.canonical_name, e.entity_type FROM entities e
           LEFT JOIN entity_aliases ea ON ea.entity_id = e.id
           WHERE LOWER(e.canonical_name) LIKE ? OR LOWER(ea.alias) LIKE ?
           LIMIT ?""",
        (q, q, limit),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# WRITE: only for deliberate graph ingestion (fact merge, explicit import,
# explicit memory creation). NEVER call these from retrieval/search/routing.
# ---------------------------------------------------------------------------

def create_entity(conn: sqlite3.Connection, name: str, entity_type: str,
                   embedding: list[float] | None = None) -> str:
    """WRITE. Unconditionally creates a new entity row. Callers doing
    ingestion should normally go through resolve_or_create_entity_for_ingestion
    instead, which checks for an existing match first."""
    entity_id = str(uuid.uuid4())
    embedding_json = json.dumps(embedding) if embedding is not None else None
    conn.execute(
        """INSERT INTO entities (id, canonical_name, entity_type, embedding, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (entity_id, name, entity_type, embedding_json, time.time()),
    )
    conn.commit()
    bump_version(conn)
    return entity_id


def create_entity_alias(conn: sqlite3.Connection, entity_id: str, alias: str):
    """WRITE. Idempotent: no-ops if the alias is already recorded."""
    existing = conn.execute(
        "SELECT id FROM entity_aliases WHERE entity_id = ? AND alias = ?",
        (entity_id, alias),
    ).fetchone()
    if existing:
        return
    conn.execute(
        "INSERT INTO entity_aliases (id, entity_id, alias, created_at) VALUES (?, ?, ?, ?)",
        (str(uuid.uuid4()), entity_id, alias, time.time()),
    )
    conn.commit()


# kept as the public name used elsewhere in this codebase/spec for aliasing
add_alias = create_entity_alias


def resolve_or_create_entity_for_ingestion(conn: sqlite3.Connection, name: str, entity_type: str) -> str:
    """WRITE (conditionally). The ONLY function allowed to create an entity
    as a side effect of "looking it up". Legal call sites: fact ingestion,
    LLM-extraction ingestion, deterministic-extraction ingestion, explicit
    memory creation, explicit import. NOT legal from retrieval, context
    compilation, search, routing, or entity detection - use resolve_entity()
    there instead.

    Runs the same read-only matching pipeline as resolve_entity() first, and
    only creates a new entity if every stage misses.
    """
    entity_id = find_entity_by_name(conn, name, entity_type)
    if entity_id:
        return entity_id

    entity_id = find_entity_by_alias(conn, name)
    if entity_id:
        return entity_id

    entity_id = _find_by_casefold(conn, name, entity_type)
    if entity_id:
        return entity_id

    entity_id = _find_by_loose_normalization(conn, name, entity_type)
    if entity_id:
        # Record this surface form as an alias so future exact/alias lookups
        # (stages 1-2, the cheapest ones) catch it directly next time.
        create_entity_alias(conn, entity_id, name)
        return entity_id

    entity_id, candidate_vec = _find_by_embedding(conn, name, entity_type)
    if entity_id:
        create_entity_alias(conn, entity_id, name)
        return entity_id

    # Every stage missed - this is genuinely a new entity.
    return create_entity(conn, name, entity_type, embedding=candidate_vec)


# --- Backward-compatibility shim -------------------------------------------
# V2 code (and any external callers) may still import resolve_or_create_entity
# by its old name. Keep it working, but make it point at the explicitly-named
# ingestion function so nothing new accidentally wires it into a read path.
resolve_or_create_entity = resolve_or_create_entity_for_ingestion
