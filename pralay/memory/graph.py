"""
Graph access facade (spec V2.1 Part 3: enforce a hard architectural split
between read and write operations).

  GraphReader - queries, retrieval, search, traversal. Every method is
                backed only by memory.entity_resolution.resolve_entity()
                (read-only) - it is IMPOSSIBLE for a GraphReader method to
                create an entity, fact, or bump a version.

  GraphWriter - entity creation (via ingestion), fact insertion, evidence
                insertion, supersession, category attachment, mutation.

  GraphDB     - thin backward-compatible facade combining one of each, so
                existing call sites (main.py, context/retrieval.py, tests)
                that already call graph.add_fact(...) / graph.get_facts_about(...)
                keep working unchanged. New code is encouraged to depend on
                GraphReader or GraphWriter directly and narrowly.
"""

import sqlite3

from pralay.memory.database import connect, get_version, bump_category_version
from pralay.memory.facts import ExtractedFact, merge_fact
from pralay.memory.evidence import add_evidence
from pralay.memory.categories import attach_fact_to_categories, get_facts_for_category, get_or_create_category
from pralay.memory.entity_resolution import resolve_entity
from pralay.memory.trust import refresh_effective_authority


class GraphReader:
    """Strictly read-only. No method here ever INSERTs, UPDATEs, commits, or
    bumps a graph/category version - see spec V2.1 Part 2 & Part 18."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def get_facts_about(self, entity_name: str, entity_type: str | None = None, limit: int = 20) -> list[dict]:
        """Direct facts about an entity - Priority 3 in the context
        compiler's retrieval order. Bidirectional (spec Part 15): returns
        facts where the entity is either the subject OR the object, so
        searching 'VS Code' finds 'User -> uses -> VS Code' too, not just
        facts where VS Code happens to be the subject.

        Unknown entity -> [] . Never creates the entity (spec Part 3)."""
        entity_id = resolve_entity(self.conn, entity_name, entity_type)
        if entity_id is None:
            return []
        rows = self.conn.execute(
            """SELECT s.canonical_name AS subject, f.predicate,
                      COALESCE(o.canonical_name, f.object_literal) AS object,
                      f.confidence, f.updated_at, 'outgoing' AS direction
               FROM facts f
               JOIN entities s ON s.id = f.subject_id
               LEFT JOIN entities o ON o.id = f.object_entity_id
               WHERE f.subject_id = ? AND f.status = 'active'
               UNION ALL
               SELECT s.canonical_name AS subject, f.predicate,
                      o.canonical_name AS object,
                      f.confidence, f.updated_at, 'incoming' AS direction
               FROM facts f
               JOIN entities s ON s.id = f.subject_id
               JOIN entities o ON o.id = f.object_entity_id
               WHERE f.object_entity_id = ? AND f.status = 'active'
               ORDER BY updated_at DESC
               LIMIT ?""",
            (entity_id, entity_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_facts_for_category(self, category_path: str, limit: int = 200) -> list[dict]:
        return get_facts_for_category(self.conn, category_path, limit)

    def get_related_entities(self, entity_name: str, entity_type: str | None = None, limit: int = 10) -> list[dict]:
        """One-hop related entities - Priority 4 in the context compiler's
        retrieval order. Bidirectional (spec Part 15): both the entities this
        one points AT, and the entities that point AT this one.

        Unknown entity -> [] . Never creates the entity (spec Part 3)."""
        entity_id = resolve_entity(self.conn, entity_name, entity_type)
        if entity_id is None:
            return []
        rows = self.conn.execute(
            """SELECT DISTINCT o.canonical_name AS related_entity, f.predicate, 'outgoing' AS direction
               FROM facts f
               JOIN entities o ON o.id = f.object_entity_id
               WHERE f.subject_id = ? AND f.status = 'active' AND f.object_entity_id IS NOT NULL
               UNION
               SELECT DISTINCT s.canonical_name AS related_entity, f.predicate, 'incoming' AS direction
               FROM facts f
               JOIN entities s ON s.id = f.subject_id
               WHERE f.object_entity_id = ? AND f.status = 'active'
               LIMIT ?""",
            (entity_id, entity_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_entities(self, query: str, limit: int = 20) -> list[dict]:
        from pralay.memory.entity_resolution import search_entities
        return search_entities(self.conn, query, limit)

    def version(self) -> int:
        return get_version(self.conn)


class GraphWriter:
    """The only place entity creation, fact insertion, evidence insertion,
    supersession, and version bumps happen. Deliberate-ingestion-only."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def add_fact(self, fact: ExtractedFact, session_id: str | None = None,
                 message_id: str | None = None, source_role: str | None = None,
                 source_type: str = "inference", source_text: str | None = None) -> str:
        """Merges the fact (predicate- and authority-aware cardinality/conflict
        rules, spec V2.2 Part 10-14), records evidence, and attaches
        categories. Provenance on the ExtractedFact itself (spec Part 7)
        takes precedence over the explicit kwargs here.

        V2.2 Part 20: a category version is bumped ONLY if something about
        this call actually changed graph state visible to that category -
        a new fact, a fact status change, new evidence, or a brand-new
        category attachment. Re-processing an identical message (retry,
        duplicate LLM response, crash-recovery replay) is a complete no-op
        here and correctly leaves every materialized view untouched.
        """
        fact_id, fact_mutated, authority_used = merge_fact(self.conn, fact)
        _evidence_id, evidence_created = add_evidence(
            self.conn,
            fact_id,
            session_id=fact.session_id if fact.session_id is not None else session_id,
            message_id=fact.message_id if fact.message_id is not None else message_id,
            source_role=fact.source_role if fact.source_role is not None else source_role,
            source_type=fact.source_type if fact.source_type is not None else source_type,
            source_text=fact.source_text if fact.source_text is not None else source_text,
            authority=authority_used,
        )

        # V2.3 Part 10: authority is always re-derived from ALL evidence on
        # file for this fact, not just whatever this particular write's
        # source was - so a fact first written from a low-authority source
        # and later reconfirmed by a real user statement correctly reflects
        # the user's authority afterward, not whichever wrote it first.
        if evidence_created:
            refresh_effective_authority(self.conn, fact_id)

        category_mutated = False
        if fact.category_paths:
            category_mutated = attach_fact_to_categories(self.conn, fact_id, fact.category_paths)

        real_mutation = fact_mutated or evidence_created or category_mutated
        if fact.category_paths and real_mutation:
            for path in fact.category_paths:
                category_id = get_or_create_category(self.conn, path)
                bump_category_version(self.conn, category_id)
        return fact_id


class GraphDB:
    """Backward-compatible facade. Existing callers keep using graph.add_fact(...),
    graph.get_facts_about(...), etc. exactly as before; internally these are
    now delegated to a GraphWriter/GraphReader pair so the read/write
    separation is real, not just a naming convention."""

    def __init__(self, conn: sqlite3.Connection | None = None):
        self.conn = conn or connect()
        self.reader = GraphReader(self.conn)
        self.writer = GraphWriter(self.conn)

    def add_fact(self, *args, **kwargs) -> str:
        return self.writer.add_fact(*args, **kwargs)

    def get_facts_about(self, entity_name: str, entity_type: str | None = None, limit: int = 20) -> list[dict]:
        return self.reader.get_facts_about(entity_name, entity_type, limit)

    def get_facts_for_category(self, category_path: str, limit: int = 200) -> list[dict]:
        return self.reader.get_facts_for_category(category_path, limit)

    def get_related_entities(self, entity_name: str, entity_type: str | None = None, limit: int = 10) -> list[dict]:
        return self.reader.get_related_entities(entity_name, entity_type, limit)

    def version(self) -> int:
        return self.reader.version()

    def close(self):
        self.conn.close()
