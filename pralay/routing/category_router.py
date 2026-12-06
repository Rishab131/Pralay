"""
Category routing (spec #14-16). Multi-stage, entirely local/free until the
final optional LLM fallback stage. Supports multiple relevant categories per
message rather than forcing exactly one (spec #15-16).
"""

import re
import sqlite3

from pralay.config.settings import CATEGORY_KEYWORD_SCORE_THRESHOLD, MAX_CATEGORIES_PER_MESSAGE
from pralay.memory.categories import list_categories, get_or_create_category


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[\w+#.]+", text.lower()))


def score_categories(conn: sqlite3.Connection, text: str) -> list[tuple[str, float]]:
    text_lower = text.lower()
    scores: dict[str, float] = {}

    categories = list_categories(conn)

    # Stage 1: exact path / last-segment match
    for cat in categories:
        segment = cat["path"].split("/")[-1].replace("_", " ")
        if segment and segment in text_lower:
            scores[cat["path"]] = scores.get(cat["path"], 0.0) + 1.0

    # Stage 2: known entity match -> categories that entity's facts commonly attach to
    entity_rows = conn.execute("SELECT id, canonical_name FROM entities").fetchall()
    for row in entity_rows:
        name = row["canonical_name"].lower()
        if len(name) > 2 and name in text_lower:
            cat_rows = conn.execute(
                """SELECT DISTINCT c.path FROM fact_categories fc
                   JOIN categories c ON c.id = fc.category_id
                   JOIN facts f ON f.id = fc.fact_id
                   WHERE f.subject_id = ? OR f.object_entity_id = ?""",
                (row["id"], row["id"]),
            ).fetchall()
            for cr in cat_rows:
                scores[cr["path"]] = scores.get(cr["path"], 0.0) + 0.8

    # Stage 3: keyword scoring against category descriptions
    text_words = _tokenize(text)
    for cat in categories:
        desc_words = _tokenize(cat.get("description") or "")
        if not desc_words:
            continue
        overlap = desc_words & text_words
        score = len(overlap) / len(desc_words)
        if score >= CATEGORY_KEYWORD_SCORE_THRESHOLD:
            scores[cat["path"]] = scores.get(cat["path"], 0.0) + score

    # Stage 4: category aliases
    alias_rows = conn.execute(
        """SELECT ca.alias, c.path FROM category_aliases ca
           JOIN categories c ON c.id = ca.category_id"""
    ).fetchall()
    for row in alias_rows:
        if row["alias"].lower() in text_lower:
            scores[row["path"]] = scores.get(row["path"], 0.0) + 1.0

    # Stage 5: graph relationship scoring is folded into stage 2 above
    # (entity -> category via existing facts) rather than a separate pass.

    return sorted(scores.items(), key=lambda kv: -kv[1])


def classify_categories(conn: sqlite3.Connection, text: str,
                         max_categories: int = MAX_CATEGORIES_PER_MESSAGE) -> list[str]:
    """
    Returns 0+ relevant category paths (spec #16: don't force exactly one).
    Stage 6 (ambiguous fallback): if nothing scores, returns ['general']
    rather than calling an LLM - matches the zero-budget-by-default posture.
    Wire in an LLM classification call here later if you want smarter
    fallback and can afford the request.
    """
    scored = score_categories(conn, text)
    top = [path for path, score in scored[:max_categories] if score > 0]
    if not top:
        get_or_create_category(conn, "general", "Uncategorized / fallback bucket")
        return ["general"]
    return top
