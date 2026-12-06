"""
Ranking (spec V2.1 Part 17). Deliberately simple and deterministic - no
embedding/semantic ranking, no LLM call. Spec Part 22 explicitly says not to
introduce a vector DB; this keeps ranking in the same spirit.

V2.1 change: category-scoped fact lists can grow large as the graph grows,
and the old rank_facts() (confidence+recency only) doesn't distinguish "this
fact mentions something the user is asking about right now" from "this fact
happens to be recent". rank_facts_for_query() adds entity overlap, keyword
overlap, and graph proximity (whether the fact touches an entity the message
directly mentioned) into a configurable weighted score, per spec Part 17's
formula. Plain rank_facts() (recency+confidence only, no query) is kept for
call sites that don't have a query to rank against.
"""

import re
import time

from pralay.config.settings import RELEVANCE_WEIGHTS, RECENCY_HALF_LIFE_SECONDS


def rank_facts(facts: list[dict]) -> list[dict]:
    """No-query ranking: confidence + recency only."""
    return sorted(
        facts,
        key=lambda f: (f.get("confidence", 1.0), f.get("updated_at", 0)),
        reverse=True,
    )


def dedupe_facts(facts: list[dict]) -> list[dict]:
    seen = set()
    deduped = []
    for f in facts:
        key = (f.get("subject"), f.get("predicate"), f.get("object"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)
    return deduped


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[\w+#.]+", (text or "").lower()))


def _recency_score(updated_at: float | None) -> float:
    if not updated_at:
        return 0.0
    age = max(0.0, time.time() - updated_at)
    # exponential decay, half-life = RECENCY_HALF_LIFE_SECONDS
    return 0.5 ** (age / RECENCY_HALF_LIFE_SECONDS)


def _fact_text(fact: dict) -> str:
    return f"{fact.get('subject', '')} {fact.get('predicate', '')} {fact.get('object', '')}"


def score_fact_for_query(fact: dict, query_text: str, mentioned_entities: list[str] | None = None,
                          weights: dict | None = None) -> float:
    """RELEVANCE_SCORE = entity_relevance + keyword_relevance + recency +
    confidence + graph_proximity (spec Part 17's formula), each weighted by
    config.settings.RELEVANCE_WEIGHTS."""
    weights = weights or RELEVANCE_WEIGHTS
    mentioned_entities = mentioned_entities or []
    mentioned_lower = {e.lower() for e in mentioned_entities}

    fact_text = _fact_text(fact)
    fact_text_lower = fact_text.lower()

    # entity overlap: does this fact directly involve an entity the message mentioned?
    entity_overlap = 1.0 if any(e in fact_text_lower for e in mentioned_lower) else 0.0

    # keyword overlap: token-set Jaccard-ish overlap between query and fact text
    query_tokens = _tokenize(query_text)
    fact_tokens = _tokenize(fact_text)
    if query_tokens and fact_tokens:
        keyword_overlap = len(query_tokens & fact_tokens) / len(query_tokens | fact_tokens)
    else:
        keyword_overlap = 0.0

    recency = _recency_score(fact.get("updated_at"))
    confidence = fact.get("confidence", 1.0)

    # graph proximity: 'direction' == 'outgoing' means the mentioned entity is
    # the subject (closer/more direct than an incoming one-hop fact)
    graph_proximity = 1.0 if fact.get("direction", "outgoing") == "outgoing" else 0.5

    return (
        weights.get("entity_overlap", 0) * entity_overlap
        + weights.get("keyword_overlap", 0) * keyword_overlap
        + weights.get("recency", 0) * recency
        + weights.get("confidence", 0) * confidence
        + weights.get("graph_proximity", 0) * graph_proximity
    )


def rank_facts_for_query(facts: list[dict], query_text: str, mentioned_entities: list[str] | None = None) -> list[dict]:
    """Sorts facts by the deterministic weighted relevance score above,
    highest first. Use this wherever a category (or larger) fact set needs
    ranking against the current user message - plain rank_facts() is fine for
    the small, already-entity-scoped lists in get_direct_facts()."""
    return sorted(
        facts,
        key=lambda f: score_fact_for_query(f, query_text, mentioned_entities),
        reverse=True,
    )
