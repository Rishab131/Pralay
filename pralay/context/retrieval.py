"""
Retrieval (spec #11 stage). Pulls raw candidate material - the compiler
handles ranking and budget-fitting. Entity detection here is deliberately
simple (substring match against known entity names/aliases) - same
cheap-first philosophy as category routing; no embedding search needed
since this only needs to catch entities already known to the graph.
"""

import re
import sqlite3

from pralay.memory.graph import GraphDB


def detect_mentioned_entities(conn: sqlite3.Connection, text: str, min_len: int = 3) -> list[str]:
    text_lower = text.lower()
    rows = conn.execute("SELECT DISTINCT canonical_name FROM entities").fetchall()
    mentioned = [r["canonical_name"] for r in rows
                 if len(r["canonical_name"]) >= min_len and r["canonical_name"].lower() in text_lower]
    profile_query = re.search(
        r"\b(?:my (?:name|work|project|projects|preferences|job|role)|about me|"
        r"who am i|what (?:do|did) i|what am i|past conversations?)\b", text_lower
    )
    if profile_query and "user" not in mentioned:
        mentioned.append("user")
    return mentioned


def get_direct_facts(graph: GraphDB, entity_names: list[str], limit_per_entity: int = 10) -> list[dict]:
    facts = []
    for name in entity_names:
        facts.extend(graph.get_facts_about(name, limit=limit_per_entity))
    return facts


def get_related_facts(graph: GraphDB, entity_names: list[str], limit_per_entity: int = 5) -> list[dict]:
    related = []
    for name in entity_names:
        related.extend(graph.get_related_entities(name, limit=limit_per_entity))
    return related


def get_category_facts(graph: GraphDB, category_paths: list[str], limit_per_category: int = 15) -> list[dict]:
    facts = []
    for path in category_paths:
        facts.extend(graph.get_facts_for_category(path, limit=limit_per_category))
    return facts
