"""
Predicate semantics (spec #4). Stored in the DB (predicate_definitions
table), not hardcoded Python, so new predicates can be registered without
a code change - get_predicate_rule() falls back to a safe default
('multi'/'coexist') for any predicate not yet registered, since assuming
facts contradict by default is what caused the original bug (spec #3).
"""

import sqlite3

DEFAULT_RULE = {"cardinality": "multi", "conflict_behavior": "coexist"}


def get_predicate_rule(conn: sqlite3.Connection, predicate: str) -> dict:
    row = conn.execute(
        "SELECT cardinality, conflict_behavior FROM predicate_definitions WHERE predicate = ?",
        (predicate,),
    ).fetchone()
    if row is None:
        return dict(DEFAULT_RULE)
    return {"cardinality": row["cardinality"], "conflict_behavior": row["conflict_behavior"]}


def register_predicate(conn: sqlite3.Connection, predicate: str, cardinality: str,
                        conflict_behavior: str, description: str = ""):
    conn.execute(
        """INSERT INTO predicate_definitions (predicate, cardinality, conflict_behavior, description)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(predicate) DO UPDATE SET
             cardinality=excluded.cardinality,
             conflict_behavior=excluded.conflict_behavior,
             description=excluded.description""",
        (predicate, cardinality, conflict_behavior, description),
    )
    conn.commit()
