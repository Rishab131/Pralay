"""
Categories (spec #5-6, #14-16). Categories attach to FACTS, not entities -
"Python" the entity is global; a specific fact about Python may belong to
multiple categories (learning/python AND projects/ai_agent).
"""

import sqlite3
import uuid


def find_category_id(conn: sqlite3.Connection, path: str) -> str | None:
    """READ-ONLY lookup - never creates a category. Safe for view-staleness
    checks and other read paths that shouldn't conjure a category into
    existence just by asking about it."""
    row = conn.execute("SELECT id FROM categories WHERE path = ?", (path,)).fetchone()
    return row["id"] if row else None


def get_or_create_category(conn: sqlite3.Connection, path: str, description: str = "") -> str:
    row = conn.execute("SELECT id FROM categories WHERE path = ?", (path,)).fetchone()
    if row:
        return row["id"]

    parent_id = None
    if "/" in path:
        parent_path = path.rsplit("/", 1)[0]
        parent_id = get_or_create_category(conn, parent_path)

    category_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO categories (id, path, parent_id, description) VALUES (?, ?, ?, ?)",
        (category_id, path, parent_id, description),
    )
    conn.commit()
    return category_id


def attach_fact_to_categories(conn: sqlite3.Connection, fact_id: str, category_paths: list[str]) -> bool:
    """Idempotent (INSERT OR IGNORE on the (fact_id, category_id) primary
    key). Returns True if at least one NEW attachment was made, False if
    every path was already attached - so callers (memory/graph.py) can tell
    a genuine mutation from a no-op retry (spec V2.2 Part 20)."""
    any_new = False
    for path in category_paths:
        category_id = get_or_create_category(conn, path)
        cur = conn.execute(
            "INSERT OR IGNORE INTO fact_categories (fact_id, category_id) VALUES (?, ?)",
            (fact_id, category_id),
        )
        if cur.rowcount > 0:
            any_new = True
    conn.commit()
    return any_new


def add_category_alias(conn: sqlite3.Connection, category_path: str, alias: str):
    category_id = get_or_create_category(conn, category_path)
    existing = conn.execute(
        "SELECT id FROM category_aliases WHERE category_id = ? AND alias = ?",
        (category_id, alias),
    ).fetchone()
    if existing:
        return
    conn.execute(
        "INSERT INTO category_aliases (id, category_id, alias) VALUES (?, ?, ?)",
        (str(uuid.uuid4()), category_id, alias),
    )
    conn.commit()


def list_categories(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT id, path, parent_id, description FROM categories").fetchall()
    return [dict(r) for r in rows]


def get_facts_for_category(conn: sqlite3.Connection, category_path: str, limit: int = 200) -> list[dict]:
    rows = conn.execute(
        """SELECT f.id, s.canonical_name AS subject, f.predicate,
                  COALESCE(o.canonical_name, f.object_literal) AS object,
                  f.confidence, f.updated_at, f.status
           FROM facts f
           JOIN fact_categories fc ON fc.fact_id = f.id
           JOIN categories c ON c.id = fc.category_id
           JOIN entities s ON s.id = f.subject_id
           LEFT JOIN entities o ON o.id = f.object_entity_id
           WHERE c.path = ? AND f.status = 'active'
           ORDER BY f.updated_at DESC
           LIMIT ?""",
        (category_path, limit),
    ).fetchall()
    return [dict(r) for r in rows]
