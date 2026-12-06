"""
Terminal chatbot V2.2 entrypoint (spec V2.2 Part 33 execution flow).

Message lifecycle (unchanged in spirit from V2.1, Part 26):
  USER MESSAGE -> generate message id + seq -> store immediately (SQLite +
  JSONL, same id in both) -> read-only local routing/retrieval -> context
  compiler -> model router (usage-tracked, per-provider-attempt) ->
  OpenRouter free model -> response -> store immediately -> update task state.

Extraction lifecycle (V2.2's actual subject, spec Part 23):
  For each of the two INDEPENDENT stages (deterministic, LLM):
    get messages after that stage's checkpoint
        -> (nothing new?) leave the stage alone, nothing to do
        -> extract -> validate -> authority-filtered idempotent graph write
        -> commit -> advance THAT stage's checkpoint (only after commit)
  Deterministic open-thread detection and user-confirmation promotion run on
  every pass, cheaply and idempotently, regardless of whether the LLM stage
  ran. Budget exhaustion is 'deferred' (not a failure - doesn't touch a
  retry counter); genuine API failures are 'retryable_failed' up to
  MAX_LLM_EXTRACTION_RETRIES, after which they become 'permanently_failed'.

Run:
    export OPENROUTER_API_KEY=sk-or-...
    pip install sentence-transformers   # optional but recommended
    python main.py
"""

import sys

from pralay.config.settings import MAX_LLM_EXTRACTION_RETRIES
from pralay.memory.database import connect
from pralay.memory.graph import GraphDB
from pralay.memory.views import write_category_view
from pralay.models.router import ModelRouter
from pralay.models.openrouter import OpenRouterError
from pralay.models.usage_tracker import BackgroundBudgetExceeded, get_usage_today
from pralay.routing.task_router import classify_task
from pralay.routing.category_router import classify_categories
from pralay.sessions.manager import (
    start_session, end_session, add_message, get_messages, get_messages_after, new_message_id,
    get_checkpoint, advance_checkpoint, record_stage_attempt, get_stage_retry_count,
    get_stage_state, get_sessions_needing_extraction,
)
from pralay.sessions.transcripts import append_to_transcript, load_session_transcript, archive_old_sessions
from pralay.sessions.task_state import load_task_state, update_task_state
from pralay.sessions import open_threads as open_thread_store
from pralay.context.compiler import ContextCompiler
from pralay.extraction.deterministic import extract_message
from pralay.extraction.decision_engine import decide
from pralay.extraction.llm_extractor import extract_session_facts
from pralay.extraction.validator import validate_and_build
from pralay.extraction.open_thread_detector import detect_open_threads
from pralay.extraction.confirmation import promote_confirmed_inferences


def _merge_open_threads(session_id: str, texts: list[str]):
    """Part 16/20: open threads are working memory, never permanent facts -
    they go into (a) this session's task state, read by the context
    compiler, and (b) the global open-thread store, which survives even if
    this session's transcript is later archived to cold storage (Part 21)."""
    if not texts:
        return
    state = load_task_state(session_id)
    existing = set(state.get("open_questions") or [])
    update_task_state(session_id, open_questions=list(existing | set(texts)))
    open_thread_store.add_open_threads(session_id, texts)


def run_deterministic_stage(graph: GraphDB, session_id: str) -> list:
    """Spec Part 6/9: only processes messages after this stage's own
    checkpoint - never the whole session again. Spec Part 7: advances the
    checkpoint only once every message's facts+evidence in this batch are
    safely committed, and does so per-message so a crash mid-batch loses at
    most the resumability of the message in flight.

    V2.3 Part 5 fix: the checkpoint advances over EVERY message examined in
    this pass (user AND assistant), not just the ones that produced facts.
    The old version filtered to user-only messages BEFORE checking whether
    there was anything to do, so an assistant-only gap (no new user messages
    after the checkpoint) returned early without advancing anything - the
    same assistant messages would be re-fetched and re-filtered-to-empty on
    every future pass, forever. Deterministic extraction still only ever
    RUNS on user messages; it now also correctly records that assistant
    messages in the gap were examined and found irrelevant.
    """
    checkpoint = get_checkpoint(graph.conn, session_id, "deterministic")
    examined_messages = get_messages_after(graph.conn, session_id, checkpoint)

    if not examined_messages:
        return []

    record_stage_attempt(graph.conn, session_id, "deterministic", "processing")
    all_facts = []
    try:
        for message in examined_messages:
            if message["role"] == "user":
                facts = extract_message(message)
                for fact in facts:
                    graph.add_fact(fact)  # idempotent; provenance carried on the fact itself
                all_facts.extend(facts)
            # Advance past THIS message regardless of role or whether it
            # produced facts - it has now been examined. Per-message so a
            # crash mid-batch loses at most the message in flight (Part 7:
            # never advance before the corresponding write, if any, is committed).
            advance_checkpoint(graph.conn, session_id, "deterministic", message["seq"])
    except Exception as e:
        record_stage_attempt(graph.conn, session_id, "deterministic", "retryable_failed", error=str(e))
        return all_facts

    record_stage_attempt(graph.conn, session_id, "deterministic", "completed")
    return all_facts


def run_llm_stage(graph: GraphDB, session_id: str, router: ModelRouter) -> tuple[list, list]:
    """Spec Part 6/9/23-25: only processes messages after the LLM stage's
    OWN checkpoint (independent of the deterministic stage's). Distinguishes
    budget deferral from genuine failure (Part 8): deferral never touches
    llm_retry_count and is immediately eligible again once budget resets."""
    checkpoint = get_checkpoint(graph.conn, session_id, "llm")
    new_messages = get_messages_after(graph.conn, session_id, checkpoint)  # both roles - the LLM needs full context

    if not new_messages:
        return [], []

    decision = decide(new_messages)  # incremental: only scores the NEW messages, not the whole session again
    print(f"[extraction decision: use_llm={decision.use_llm} score={decision.score} reasons={decision.reasons}]")

    if not decision.use_llm:
        # Not worth an LLM call yet, but these messages ARE handled - don't
        # leave the checkpoint behind, or every future pass will re-score
        # (and eventually re-batch) messages that were already judged
        # unimportant. Mark this stage idle/completed for this increment.
        max_seq = max(m["seq"] for m in new_messages)
        advance_checkpoint(graph.conn, session_id, "llm", max_seq)
        record_stage_attempt(graph.conn, session_id, "llm", "completed")
        return [], []

    try:
        record_stage_attempt(graph.conn, session_id, "llm", "processing")
        record = extract_session_facts(new_messages, session_id=session_id, router=router, is_background=True)
    except BackgroundBudgetExceeded as e:
        # Part 8: deferral, NOT a failure. No retry increment; checkpoint
        # untouched so these exact messages are retried once budget resets
        # (Part 8/Test 5) rather than silently skipped forever.
        print(f"[extraction deferred: {e}]")
        record_stage_attempt(graph.conn, session_id, "llm", "deferred", error=str(e))
        return [], []
    except OpenRouterError as e:
        retry_count = get_stage_retry_count(graph.conn, session_id, "llm")
        max_seq = max(m["seq"] for m in new_messages)
        if retry_count + 1 >= MAX_LLM_EXTRACTION_RETRIES:
            # V2.3 Part 6: a permanently-failed BATCH must not permanently
            # disable extraction for the whole session. Per the spec's
            # recommended policy - "record failure, preserve batch metadata,
            # do not retry automatically, allow future batches after the
            # failed range" - we advance the checkpoint past this failed
            # range (giving up on re-attempting THESE specific messages)
            # while still recording status='permanently_failed' and the
            # error for visibility/audit. Any messages arriving AFTER this
            # point are a fresh range and remain fully eligible.
            print(f"[LLM extraction permanently failed after {retry_count + 1} attempts "
                  f"for messages up to seq {max_seq}: {e} - giving up on this range, "
                  f"future messages remain eligible]")
            record_stage_attempt(graph.conn, session_id, "llm", "permanently_failed", error=str(e))
            advance_checkpoint(graph.conn, session_id, "llm", max_seq)
        else:
            print(f"[LLM extraction failed (retryable), raw transcript still saved: {e}]")
            record_stage_attempt(graph.conn, session_id, "llm", "retryable_failed", error=str(e))
        return [], []

    valid_facts, warnings = validate_and_build(record.get("facts", []))
    for w in warnings:
        print(f"[extraction validation warning] {w}")
    for fact in valid_facts:
        graph.add_fact(fact)  # idempotent + authority-gated (memory/facts.py)

    max_seq = max(m["seq"] for m in new_messages)
    advance_checkpoint(graph.conn, session_id, "llm", max_seq)
    record_stage_attempt(graph.conn, session_id, "llm", "completed")

    return valid_facts, record.get("open_threads", [])


def process_session_extraction(graph: GraphDB, session_id: str, router: ModelRouter):
    """Spec Part 23: runs both extraction stages incrementally and
    independently, plus the two free/local/deterministic passes (open-thread
    detection, confirmation-promotion) that never touch the LLM budget."""
    turns = load_session_transcript(session_id)  # hot -> cold, transparently (Part 12 carried over from V2.1)
    if not turns:
        return

    det_facts = run_deterministic_stage(graph, session_id)
    valid_facts, llm_open_threads = run_llm_stage(graph, session_id, router)

    # Free, local, deterministic, idempotent - run every pass regardless of
    # whether the LLM stage ran this time (spec Part 15).
    all_messages = get_messages(graph.conn, session_id)
    det_open_threads = detect_open_threads(all_messages)
    _merge_open_threads(session_id, det_open_threads + llm_open_threads)

    # Spec Part 12: cheap enough to just re-scan every pass; idempotent via
    # facts.status='inferred' -> 'promoted' (never double-promotes).
    promoted = promote_confirmed_inferences(graph, session_id, all_messages)

    touched_categories = set()
    for f in det_facts:
        touched_categories.update(f.category_paths)
    for f in valid_facts:
        touched_categories.update(f.category_paths)
    for category_path in touched_categories:
        write_category_view(graph.conn, category_path)

    n = len(det_facts) + len(valid_facts)
    if n or promoted or det_open_threads or llm_open_threads:
        print(f"[extraction pass: {n} facts ({len(det_facts)} deterministic, {len(valid_facts)} LLM), "
              f"{len(promoted)} inference(s) promoted by user confirmation]")
    for t in det_open_threads + llm_open_threads:
        print(f"  - open thread (task state, not permanent memory): {t}")


def resume_pending_sessions(graph: GraphDB, router: ModelRouter):
    """Spec Part 11-12/18/23: crash recovery - finish extraction for any
    session with unfinished work in EITHER stage, including sessions
    'deferred' on budget from a previous run (spec Part 8/Test 5). Sessions
    'permanently_failed' in a stage are intentionally excluded from THAT
    stage's retries (no infinite retry loops), but the other stage (and
    their raw transcript) is unaffected."""
    pending = get_sessions_needing_extraction(graph.conn)
    for session_id in pending:
        print(f"[resuming interrupted extraction for session {session_id}]")
        process_session_extraction(graph, session_id, router)


def main():
    conn = connect()
    graph = GraphDB(conn)

    try:
        router = ModelRouter(conn=conn)
    except OpenRouterError as e:
        print(f"Setup error: {e}")
        sys.exit(1)

    resume_pending_sessions(graph, router)

    session_id = start_session(conn)
    compiler = ContextCompiler(graph)

    usage = get_usage_today(conn)
    print(f"[session {session_id} started - type /exit to end]")
    print(f"[API usage today: {usage['total_requests']} total "
          f"({usage['chat_requests']} chat, {usage['background_requests']} background)]\n")

    try:
        while True:
            try:
                user_input = input("you> ").strip()
            except EOFError:
                break
            if user_input in ("/exit", "/quit"):
                break
            if not user_input:
                continue

            # Store raw immediately (spec Part 33) - before any processing.
            # Generate ONE message id and thread it into both storage layers
            # (spec Part 4, carried over from V2.1) so evidence.message_id
            # can be resolved in either; seq is assigned inside add_message.
            message_id = new_message_id()
            add_message(conn, session_id, "user", user_input, message_id=message_id)
            append_to_transcript(session_id, message_id, "user", user_input)

            # Local, read-only task/category analysis - no LLM call, no graph mutation.
            task_type = classify_task(user_input)
            categories = classify_categories(conn, user_input)

            # Context compiler - strictly read-only, only relevant info, not full history.
            system_prompt = compiler.build(user_input, session_id)
            recent_turns = load_session_transcript(session_id)[-6:]  # small raw tail for immediate coherence
            messages = [{"role": "system", "content": system_prompt}]
            messages += [{"role": t["role"], "content": t["content"]} for t in recent_turns]

            try:
                result = router.generate(task_type=task_type, messages=messages, is_background=False)
            except OpenRouterError as e:
                print(f"[error: {e}]")
                continue

            print(f"assistant ({task_type}/{result.model_used})> {result.content}\n")

            reply_id = new_message_id()
            add_message(conn, session_id, "assistant", result.content, message_id=reply_id,
                        meta={"task_type": task_type, "model": result.model_used, "categories": categories})
            append_to_transcript(session_id, reply_id, "assistant", result.content,
                                  meta={"task_type": task_type, "model": result.model_used})

    finally:
        end_session(conn, session_id)
        process_session_extraction(graph, session_id, router)
        archive_old_sessions()
        graph.close()


if __name__ == "__main__":
    main()
