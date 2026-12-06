"""
ContextCompiler (spec #11, #30). Builds exactly the context needed for the
current request instead of loading a whole category or the whole
conversation history. Priority order (spec #11):
  1. Current user request (always included, not subject to budget)
  2. Active task state
  3. Directly relevant facts (entities mentioned in this message)
  4. One-hop related graph facts
  5. Recent relevant conversation turns
  6. Older historical evidence (lowest priority - only if budget remains)
Stops adding sections once the token budget runs out.
"""

from pralay.config.settings import DEFAULT_TOKEN_BUDGET, RECENT_TURNS_KEPT_RAW
from pralay.context.token_budget import TokenBudget
from pralay.context.retrieval import detect_mentioned_entities, get_direct_facts, get_related_facts, get_category_facts
from pralay.context.ranking import rank_facts, rank_facts_for_query, dedupe_facts
from pralay.memory.graph import GraphDB
from pralay.routing.category_router import classify_categories
from pralay.sessions.task_state import load_task_state
from pralay.sessions.transcripts import load_session_transcript


def _format_facts(facts: list[dict], label: str) -> str | None:
    if not facts:
        return None
    lines = [f"- {f['subject']} {f['predicate']} {f['object']}" for f in facts if f.get("object")]
    if not lines:
        return None
    return f"{label}:\n" + "\n".join(lines)


class ContextCompiler:
    def __init__(self, graph: GraphDB):
        self.graph = graph

    def build(self, user_message: str, session_id: str, token_budget: int = DEFAULT_TOKEN_BUDGET) -> str:
        budget = TokenBudget(token_budget)
        sections: list[str] = []

        # Priority 1: current user request - always included, doesn't consume budget
        # tracking here (it's added to the message list separately by the caller,
        # not to this system-prompt string) - noted for clarity of the priority order.

        # Priority 2: active task state
        task_state = load_task_state(session_id)
        active_bits = []
        if task_state.get("active_goal"):
            active_bits.append(f"Active goal: {task_state['active_goal']}")
        if task_state.get("current_problem"):
            active_bits.append(f"Current problem: {task_state['current_problem']}")
        if task_state.get("open_questions"):
            active_bits.append("Open questions: " + "; ".join(task_state["open_questions"]))
        if active_bits:
            section = "ACTIVE TASK STATE:\n" + "\n".join(active_bits)
            if budget.try_add(section):
                sections.append(section)

        # Priority 3: directly relevant facts (entities mentioned in this message)
        mentioned = detect_mentioned_entities(self.graph.conn, user_message)
        if mentioned:
            direct = dedupe_facts(rank_facts_for_query(get_direct_facts(self.graph, mentioned), user_message, mentioned))
            section = _format_facts(direct, "RELEVANT FACTS")
            if section and budget.try_add(section):
                sections.append(section)

        # Priority 4: one-hop related graph facts
        if mentioned:
            related = get_related_facts(self.graph, mentioned)
            if related:
                lines = [f"- {r['related_entity']} (via {r['predicate']})" for r in related]
                section = "RELATED ENTITIES:\n" + "\n".join(lines)
                if budget.try_add(section):
                    sections.append(section)

        # Also pull category-scoped facts for categories this message maps to -
        # cheap local routing, no LLM call (spec #14-16)
        categories = classify_categories(self.graph.conn, user_message)
        if categories and categories != ["general"]:
            # Part 17: as a category grows, arbitrary/recency-only selection
            # degrades context quality - rank by the full weighted relevance
            # score (entity overlap, keyword overlap, recency, confidence,
            # graph proximity) instead.
            cat_facts = dedupe_facts(rank_facts_for_query(get_category_facts(self.graph, categories), user_message, mentioned))
            section = _format_facts(cat_facts, f"CATEGORY CONTEXT ({', '.join(categories)})")
            if section and budget.try_add(section):
                sections.append(section)

        # Priority 5: recent relevant conversation turns (bounded, not the whole history)
        turns = load_session_transcript(session_id)[-RECENT_TURNS_KEPT_RAW:]
        if turns:
            lines = [f"{t['role'].upper()}: {t['content']}" for t in turns]
            section = "RECENT CONVERSATION:\n" + "\n".join(lines)
            if budget.try_add(section):
                sections.append(section)

        # Priority 6: older historical evidence - lowest priority, only if budget remains.
        # Left as a stub for now: querying+ranking arbitrary historical evidence
        # meaningfully (beyond what's already surfaced via facts above) needs a
        # real relevance signal (e.g. keyword/FTS over evidence.source_text) that
        # V2 intentionally defers per spec #22 (no vector DB / heavier infra yet).

        identity = (
            "You are Pralay, a personal assistant with local cross-session memory. "
            "Answer personal questions using the retrieved facts and conversation below. "
            "If a detail is missing, say you could not find it in the available context. "
            "Only claim a detail was saved when there is evidence of a completed write."
        )
        return "\n\n".join([identity, *sections])
