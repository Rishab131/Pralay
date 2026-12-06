# Chatbot V2 → V2.1 — Memory Integrity Update

This upgrade was applied directly to the existing V2 codebase (not a
rewrite). Every file below was inspected in its original form first; only
files that needed to change for one of the V2.1 requirements were touched.

## Files created

| File | Why |
|---|---|
| `extraction/decision_engine.py` | New Extraction Decision Engine (spec Part 9-10): deterministic importance scoring that decides whether a session's messages are worth an LLM extraction request, so free-tier quota isn't spent on every session by default. |
| `models/usage_tracker.py` | New local API usage tracker (spec Part 23): records every model call to a new `api_usage` table and enforces a background-vs-chat request budget split so extraction can't starve normal chat out of the daily free quota. |
| `tests/test_v2_1.py` | The 12 required V2.1 tests (spec Part 29), written against stdlib `unittest` (no pytest available in this environment). All 12 pass. |
| `CHANGELOG_V2.1.md` | This file. |

## Files modified

| File | What changed and why |
|---|---|
| `memory/entity_resolution.py` | **Core fix (spec Part 3).** Split into read-only functions (`resolve_entity`, `find_entity_by_name`, `find_entity_by_alias`, `search_entities` — none ever write) and write functions (`create_entity`, `create_entity_alias`, `resolve_or_create_entity_for_ingestion` — the only one allowed to create an entity, and only for deliberate ingestion). Also added case-insensitive and punctuation/spacing-normalized matching stages (spec Part 13), so `"STM32 F401"` and `"STM32F401"` resolve to the same entity and a type mismatch (e.g. `Python`/`programming_language` vs `Python`/`technology`) no longer fragments identity. |
| `memory/graph.py` | Split `GraphDB` into `GraphReader` (query/retrieval/search — built only on `resolve_entity`, so it is structurally incapable of creating anything) and `GraphWriter` (fact insertion, evidence, category attachment, category-version bumps). `GraphDB` is now a thin backward-compatible facade over both, so `main.py` and existing call sites didn't need to change their call shape. Retrieval (`get_facts_about`, `get_related_entities`) is now bidirectional (spec Part 15) — searching `"VS Code"` now finds `User → uses → VS Code`, not just facts where VS Code is the subject. |
| `memory/facts.py` | `ExtractedFact` gained provenance fields (`session_id`, `message_id`, `source_text`, `source_role`, `source_type` — spec Part 7), carried through from extraction all the way to evidence insertion. Now imports the explicitly-named `resolve_or_create_entity_for_ingestion` instead of the old dual-purpose name. |
| `memory/schema.py` | Added `retry_count`/`last_error`/`last_attempt_at` to `sessions` (spec Part 11), a new `category_versions` table (spec Part 21 scoped invalidation), and a new `api_usage` table (spec Part 23). |
| `memory/database.py` | Added `_migrate()` — safe, additive `ALTER TABLE` for the new `sessions` columns on a pre-existing V2 database (verified against a simulated legacy DB, see Migration section). Added `get_category_version`/`bump_category_version`. |
| `memory/categories.py` | Added `find_category_id()` — a read-only lookup, so view-staleness checks never have to go through the creating `get_or_create_category()`. |
| `memory/views.py` | Staleness now compares a **category-scoped** version (spec Part 21) instead of the global `graph_version`, so a `hardware/stm32` fact change no longer stale-invalidates `projects/manirents`'s view. Pre-V2.1 views without a recorded `category_version` fall back to the old global comparison exactly once. |
| `extraction/deterministic.py` | **Core fix (spec Part 8).** Was concatenating an entire session into one blob and attaching "first 200 chars of the session" as evidence for every fact — invalid provenance. Now `extract_message()` operates on exactly one message at a time, with evidence pinned to that message's real id/session/text. Old `extract_deterministic(text)` kept as a compatibility shim for callers with no message envelope. |
| `extraction/llm_extractor.py` | Batched input now labels each message with an explicit `MESSAGE ID`/`ROLE` header, and the prompt requires every returned fact to carry the `message_id` it came from (spec Part 10) — without this, a multi-message batch had no way to attribute a fact to one exact message. Also routes through the new background-budget check via `ModelRouter.generate(is_background=True)`. |
| `extraction/validator.py` | Now carries provenance fields (`session_id`, `message_id`, `source_text`, `source_role`, `source_type`) from the raw LLM/deterministic dict into the built `ExtractedFact` instead of dropping them (spec Part 6-7). Emits a warning (doesn't drop the fact) if `message_id` is missing, since that's a provenance gap worth surfacing but not a reason to lose the fact. |
| `context/ranking.py` | Added `score_fact_for_query()` / `rank_facts_for_query()` implementing the full relevance formula from spec Part 17 (entity overlap + keyword overlap + recency + confidence + graph proximity, all deterministic — no LLM). Old `rank_facts()` (recency+confidence only) kept for call sites with no query to rank against. |
| `context/compiler.py` | Category-scoped and directly-relevant fact sections now use `rank_facts_for_query()` instead of plain `rank_facts()`, so context quality doesn't degrade as a category grows (spec Part 17). No change to the read-only guarantee — verified by test 12. |
| `sessions/manager.py` | `add_message()` now accepts an externally-generated `message_id` (new `new_message_id()` helper) instead of always minting its own, so the *same* id can be threaded into the JSONL transcript (spec Part 4). Added `record_extraction_attempt()` / `get_retry_count()` implementing the `pending → processing → completed / retryable_failed → permanently_failed` state machine (spec Part 11). |
| `sessions/transcripts.py` | `append_to_transcript()` now takes and stores that same `message_id` in the JSONL record. Added `load_session_transcript()` — the single central hot→cold→[] loader (spec Part 12) that the rest of the app should use instead of reaching into hot storage directly. |
| `sessions/extraction_queue.py` | Re-exports the new retry-management functions from `sessions/manager.py`. |
| `models/router.py` | `ModelRouter` now optionally takes a DB connection and an `is_background` flag on `generate()`. Background calls are checked against the new usage tracker's budget *before* firing (raising `BackgroundBudgetExceeded` if the daily background quota is spent), and every call (chat or background) is recorded locally (spec Part 23). |
| `config/settings.py` | Added `MAX_EXTRACTION_RETRIES`, `IMPORTANCE_SCORE_WEIGHTS` + `LLM_EXTRACTION_SCORE_THRESHOLD` (decision engine), `RELEVANCE_WEIGHTS` + `RECENCY_HALF_LIFE_SECONDS` (ranking), and `RESERVED_CHAT_REQUESTS_PER_DAY` + `BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY` (usage budget). |
| `main.py` | Rewired to the full V2.1 flow: generates one `message_id` per turn shared by SQLite and the JSONL transcript; runs message-level deterministic extraction unconditionally; runs the decision engine and only calls the LLM extractor if it clears the threshold; classifies `OpenRouterError` into retryable vs. permanent using `MAX_EXTRACTION_RETRIES`; catches `BackgroundBudgetExceeded` as a deferral, not a crash; routes open threads from LLM extraction into the session's ephemeral task state (never the permanent fact graph — spec Part 20) instead of only printing them; prints today's usage summary on startup. |

## Files deleted

None. Nothing was removed — the update was additive/refactoring throughout, per the spec's explicit "do not delete existing user memory" / "do not create a completely unrelated architecture" constraints.

---

## Architecture summary (final V2.1 flow)

```
Message
  → generate one message_id, store immediately (SQLite `messages` + JSONL, same id in both)
  → read-only local analysis (task_router, category_router, entity detection —
    all backed by resolve_entity(), never resolve_or_create_entity_for_ingestion())
  → ContextCompiler (strictly read-only: GraphReader only, bounded token budget,
    relevance-ranked category facts)
  → ModelRouter.generate(is_background=False)  → OpenRouter free model
  → Response, stored immediately (same message_id scheme)
  → Active task state updated (ephemeral, separate from the fact graph)
  → [session close] Conditional extraction:
      → message-level deterministic extraction (always runs, zero cost, exact
        per-message evidence)
      → Extraction Decision Engine scores the session (spec Part 9-10 weights)
      → only if score ≥ threshold: batched LLM extraction
        (ModelRouter.generate(is_background=True), checked against the local
        background budget first)
      → validation (drops malformed facts, warns on missing message_id)
      → write-path entity resolution (resolve_or_create_entity_for_ingestion —
        the ONLY function allowed to create an entity)
      → predicate-aware merge (supersede / coexist / manual_review)
      → exact evidence record (session_id + message_id + source_text + source_role + source_type)
      → scoped category-version bump → only affected materialized views invalidated
```

Retrieval never touches the write path. Materialized views never feed back
into themselves — they're always `SQLite → query → deterministic render →
JSON`, regenerated from the graph, never edited or LLM-rewritten in place.

## Migration instructions (V2 → V2.1)

No manual steps are required for normal use — `memory.database.connect()`
now runs a `_migrate()` pass automatically every time the app starts, and it
is purely additive:

1. Back up `fact_graph.db` first if you want a safety net (optional — the
   migration never drops or recreates a table):
   ```bash
   cp ~/.chatbot_data_v2/fact_graph.db ~/.chatbot_data_v2/fact_graph.db.bak
   ```
2. Just run the app as before:
   ```bash
   python main.py
   ```
   On first launch against an existing V2 database, `connect()` will:
   - Create the new `category_versions` and `api_usage` tables (`CREATE TABLE IF NOT EXISTS`).
   - Add `retry_count` (default `0`), `last_error` (default `NULL`), and
     `last_attempt_at` (default `NULL`) columns to the existing `sessions`
     table via `ALTER TABLE ... ADD COLUMN`, leaving every existing row's
     other columns untouched.
3. Everything that existed before — entities, facts, evidence, aliases,
   sessions, hot/cold transcripts — is preserved exactly. Old materialized
   views (`data/views/*.json`) are still readable; the first time
   `is_view_stale()` checks one, it will not find a `category_version` field
   and will fall back to a one-time comparison against the global
   `graph_version`, then regenerate it (from then on with the new field
   populated).
4. Re-running the migration (e.g. across repeated `connect()` calls, or
   restarting the app) is a no-op — `_migrate()` checks `PRAGMA table_info`
   before adding each column.

This was verified directly (not just asserted) against a simulated
pre-V2.1 `sessions` table: a legacy row survives migration with
`retry_count=0`, and a second `connect()` on the already-migrated DB
succeeds without error.

## Test instructions

The project has no external test dependency requirement, but this
environment had no network access to install `pytest`, so the 12 required
V2.1 tests (spec Part 29) are written against the Python standard library's
`unittest`:

```bash
cd chatbot_v2
python -m unittest tests.test_v2_1 -v
```

Expected output: `Ran 12 tests ... OK`. Each test gets its own temp-directory-backed
SQLite DB (set via the `CHATBOT_DATA_DIR` env var) so tests never touch a
real `~/.chatbot_data_v2` and don't interfere with each other or with a
concurrently-running chat session.

If you'd rather use `pytest` (nicer output, fixtures, etc.) once you have
network access, `pip install pytest` and the same file runs unchanged:
`python -m pytest tests/test_v2_1.py -v` — the tests only use stdlib
`unittest.TestCase` mechanics, no pytest-specific API, so both runners work.
