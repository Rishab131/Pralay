"""
LLM extraction (spec V2.1 Part 9-10). Runs as a BATCHED call over multiple
messages at once - never one LLM request per message - but is only invoked
at all when extraction/decision_engine.py decides the batch is worth an
OpenRouter request (zero-cost-by-default posture, spec Part 9).

V2.1 change (spec Part 6-7, Part 10): the batched input now preserves each
message's id and role explicitly, and the model is required to tag every
fact it returns with the message_id it came from. Without this, a batched
multi-message extraction call has no way to attribute a fact to one exact
message - which is exactly the provenance gap spec Part 10 calls out.
"""

import json

from pralay.models.router import ModelRouter
from pralay.models.openrouter import OpenRouterError

EXTRACTION_SYSTEM_PROMPT = """You extract structured facts from a batch of chat messages.
Each input message is labeled with its MESSAGE ID and ROLE. Return ONLY valid JSON,
no prose, no markdown fences, matching this schema:

{
  "facts": [
    {
      "subject_name": str, "subject_type": str,
      "predicate": str,
      "object_name": str | null, "object_type": str | null,
      "object_literal": str | null,
      "confidence": float,
      "category_paths": [str],
      "message_id": str,
      "source_role": str,
      "source_text": str
    }
  ],
  "open_threads": [str]
}

Rules:
- Only extract facts stated or clearly decided in the transcript - never invent.
- subject_type/object_type examples: person, project, preference, decision, file, tool, language.
- Use object_name+object_type when the object is itself an entity worth tracking;
  use object_literal for plain values (numbers, short strings, dates).
- predicate should be a short snake_case verb phrase (e.g. "learning", "uses",
  "prefers", "working_on", "current_location") - reuse common predicates rather
  than inventing new ones for the same concept.
- category_paths: 0-3 short slash-paths this fact belongs to (e.g. "learning/python").
  Leave empty if genuinely uncategorizable.
- message_id: the EXACT MESSAGE ID (given in the input) that this fact came from.
  Every fact MUST reference exactly one message_id - never leave it blank, never
  invent one, never reference more than one message per fact.
- source_role: the role ("user" or "assistant") of that same message.
- source_text: the exact short quote (from that message) this fact was extracted from,
  for provenance - keep it brief.
- open_threads = unresolved questions or tasks mentioned but not closed out.
"""


def _format_batch(messages: list[dict]) -> str:
    """messages: list of {id, role, content}. Renders each with an explicit
    MESSAGE ID header so the model can tag facts with the right id."""
    parts = []
    for m in messages:
        parts.append(f"MESSAGE ID: {m['id']}\nROLE: {m['role'].upper()}\nCONTENT: {m['content']}")
    return "\n\n".join(parts)


def extract_session_facts(messages: list[dict], session_id: str | None = None,
                           router: ModelRouter | None = None, is_background: bool = True) -> dict:
    """messages must each have 'id', 'role', 'content' (spec Part 10: message
    boundaries and ids preserved through the batch). session_id is stamped
    onto every returned raw fact dict (a fact always belongs to exactly one
    session even if the message-level id disambiguates further within it).
    is_background=True routes this request through the background/extraction
    usage budget rather than the reserved-for-chat budget (spec Part 23)."""
    router = router or ModelRouter()

    convo_text = _format_batch(messages)

    llm_messages = [
        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
        {"role": "user", "content": convo_text},
    ]

    result = router.generate(task_type="extraction", messages=llm_messages, temperature=0,
                              is_background=is_background)

    try:
        parsed = json.loads(result.content)
    except json.JSONDecodeError as e:
        raise OpenRouterError(f"Extractor did not return valid JSON: {result.content!r}") from e

    if not isinstance(parsed, dict) or not isinstance(parsed.get("facts"), list):
        raise OpenRouterError("Extractor response must contain a list of facts.")
    threads = parsed.get("open_threads", [])
    if not isinstance(threads, list) or not all(isinstance(t, str) for t in threads):
        raise OpenRouterError("Extractor open_threads must contain strings.")

    sources = {m["id"]: m for m in messages}
    verified = []
    for fact in parsed["facts"]:
        if not isinstance(fact, dict) or not isinstance(fact.get("message_id"), str):
            continue
        source = sources.get(fact["message_id"])
        quote = fact.get("source_text")
        if source is None or not isinstance(quote, str) or not quote.strip():
            continue
        if quote not in source["content"] or source["role"] not in ("user", "assistant"):
            continue
        # Authority comes from the stored message envelope.
        verified.append(dict(fact, session_id=session_id, source_role=source["role"],
                             source_type="llm_extraction"))
    return {"facts": verified, "open_threads": threads, "extractor_model": result.model_used}
