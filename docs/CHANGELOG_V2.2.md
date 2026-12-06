# Chatbot V2.1 → V2.2 — Idempotent Extraction & Memory Trust Update

Applied directly to the uploaded V2.1 codebase (not a rewrite). Every file
below was read in its actual V2.1 form before being changed; nothing was
deleted, and V2.1's architecture (SQLite source of truth, JSONL transcripts,
hot/cold storage, read/write graph split, predicate semantics, message-level
provenance, conditional LLM extraction, free-model routing) is unchanged in
spirit - V2.2 makes it idempotent and adds source-authority-aware trust.

## Files created

| File | Why |
|---|---|
| `memory/trust.py` | `compute_authority(source_type, source_role)` - the single pure function every authority decision in the app goes through (spec Part 11/14/28). |
| `extraction/confirmation.py` | Deterministic, idempotent user-confirmation detector + promotion logic (spec Part 12): turns a low-authority `'inferred'` fact into a permanent one, backed by new confirmation evidence, never by re-trusting the original assistant statement. |
| `extraction/open_thread_detector.py` | Deterministic, zero-cost open-thread detection (spec Part 15) - catches "we'll continue tomorrow"-style phrasing locally, no LLM call. |
| `sessions/open_threads.py` | A small, global, session-independent open-thread store (spec Part 21-22) living outside `sessions/hot/`, so archiving a session's transcript can never affect it. |
| `tests/test_v2_2.py` | The 15 required V2.2 tests (spec Part 31), stdlib `unittest` (no pytest available offline in this environment - same reasoning as V2.1). All 15 pass, alongside all 12 pre-existing V2.1 tests (27/27). |
| `CHANGELOG_V2.2.md` | This file. |

## Files modified

| File | What changed and why |
|---|---|
| `memory/schema.py` | Added: `facts.authority` (cheap cache of the authority that last wrote/touched a fact, explainable via that fact's own evidence - spec Part 14); `evidence.fingerprint` (spec Part 4 idempotency key); `messages.seq` (stable per-session monotonic sequence - the checkpoint unit, spec Part 6); ten new `sessions` columns splitting extraction state into independent `deterministic_*` / `llm_*` stages (spec Part 5), including `'deferred'` as a first-class status (spec Part 8); `api_usage` gained `request_id`/`attempt_number`/`failure_reason`/`input_tokens`/`output_tokens` (spec Part 18). New indexes on the added columns are created in `_migrate()`, not the static schema (see database.py note below). |
| `memory/database.py` | `_migrate()` now: adds all the new columns above via `ALTER TABLE` (safe/idempotent - checks `PRAGMA table_info` first); backfills `messages.seq` per-session from existing `ts` ordering (pure Python, no reliance on SQL window functions); backfills `evidence.fingerprint` for pre-V2.2 rows, **deduplicates any pre-existing logical duplicates**, then creates the unique index on it - deduping before indexing is required or the unique index creation would fail outright on a DB with duplicates. Also creates the new stage-status/request-id/seq indexes here (not in the static `CREATE TABLE IF NOT EXISTS` block) because those columns don't exist yet on an upgraded database at the point the static schema runs. |
| `memory/evidence.py` | `add_evidence()` is now idempotent (spec Part 4): computes a SHA-256 fingerprint over `(fact_id, message_id, source_type, source_role, normalized source_text)` — NULL-safe normalization so a missing field can't silently open the door to unlimited duplicates — and returns the existing row instead of inserting a duplicate. Enforced by a real unique index, not just the Python-side check (an `IntegrityError` race is caught and handled). Return type changed from `str` to `(evidence_id, created: bool)` so callers can tell a genuine insert from a no-op. |
| `memory/facts.py` | `ExtractedFact` gained an `authority: int \| None` field. `merge_fact()` is now both idempotent AND authority-aware (spec Part 10-14, 27): (1) checks for identical existing content (`'active'` or `'inferred'`) before doing anything else — a pure re-touch, no new row, `mutated=False`; (2) a fact below `PERMANENT_FACT_MIN_AUTHORITY` (an unconfirmed assistant-generated statement) is written as `status='inferred'`, never `'active'`; (3) on a single-cardinality conflict, a lower-authority incoming claim can never supersede a higher-authority existing fact — it's stored separately as `'inferred'` instead. Return type changed from `str` to `(fact_id, mutated: bool)`. |
| `memory/categories.py` | `attach_fact_to_categories()` now returns `True` only if it made a genuinely new `(fact_id, category_id)` attachment (checks `cursor.rowcount`), so a duplicate/idempotent call can be distinguished from a real one. |
| `memory/graph.py` | `GraphWriter.add_fact()` now tracks whether the merge, the evidence insert, and the category attachment were each a real mutation or a no-op, and **only bumps the category version if at least one of them was real** (spec Part 20) — a duplicate/idempotent retry no longer stale-invalidates materialized views for nothing. Public return type unchanged (`str`, the fact id) — the internal tuple returns are unwrapped here so V2.1 callers/tests keep working untouched. |
| `models/base.py` | `ChatResult` gained optional `input_tokens`/`output_tokens` fields (spec Part 18), populated only when the provider's response includes them. |
| `models/openrouter.py` | `complete()` extracts token usage from the response when present. `complete_with_fallback()` gained an `on_attempt` callback invoked after **every** attempt (success or failure), not just the final outcome — this is what makes per-provider-attempt tracking (as opposed to per-logical-request) possible. |
| `models/usage_tracker.py` | `record_usage()` extended to record one row per actual provider attempt: `request_id` (groups every attempt of one logical call), `attempt_number`, `failure_reason`, `input_tokens`/`output_tokens` (spec Part 18). Added `get_attempts_for_request()`. |
| `models/router.py` | `generate()` now mints one `request_id` per logical call and passes an `on_attempt` callback into the provider so every fallback attempt is recorded separately, not just the winning one. |
| `sessions/manager.py` | `add_message()` now assigns a stable per-session `seq` at insert time. Added `get_messages_after()` (the incremental-extraction primitive). Added a full independent-stage state machine: `get_stage_state`, `get_checkpoint`, `advance_checkpoint` (only moves forward, via `MAX()`), `record_stage_attempt` (increments that stage's retry count only for `retryable_failed`/`permanently_failed`, never for `deferred` or `completed` — spec Part 8), `get_stage_retry_count`, `get_sessions_needing_extraction` (the V2.2 resume-on-startup query, aware of `deferred`). The old `record_extraction_attempt`/`get_retry_count`/`get_pending_sessions` are kept **unchanged**, purely for V2.1 backward compatibility; a new `_sync_legacy_overall_status()` keeps the legacy `extraction_status` column roughly in sync for display, but nothing in V2.2 branches on it. |
| `config/settings.py` | Added `AUTHORITY_LEVELS` (the configurable trust hierarchy, spec Part 28), `PERMANENT_FACT_MIN_AUTHORITY` (set exactly at `SYSTEM_INFERENCE` so a bare/unlabeled V2.1-style `ExtractedFact` with no `source_role`/`source_type` behaves exactly as before), `MAX_LLM_EXTRACTION_RETRIES`. |
| `main.py` | Rewired around two independent, checkpointed extraction stages (`run_deterministic_stage`, `run_llm_stage`) instead of one whole-session pass: each only looks at messages after its OWN checkpoint (spec Part 6/9), the deterministic stage advances its checkpoint **per message** immediately after that message's facts/evidence are committed (spec Part 7 — a crash mid-batch loses at most the in-flight message, safely retryable), and budget exhaustion is classified as `'deferred'` (no retry increment, checkpoint untouched) rather than `'retryable_failed'` (spec Part 8 — this was a real V2.1 bug: budget exhaustion was previously misclassified as `retryable_failed` and *did* consume a retry). Open-thread detection and confirmation-promotion now run on every extraction pass, unconditionally and for free (spec Part 15/12). Resume-on-startup now calls the new `get_sessions_needing_extraction()`. |

## Files deleted

None.

---

## Message lifecycle (unchanged in spirit from V2.1)

```
User message
  → generate message_id (+ seq, assigned at insert time)
  → store immediately: SQLite `messages` row AND JSONL transcript line, same id in both
  → read-only local task/category routing, read-only entity detection
  → ContextCompiler (read-only, bounded token budget, relevance-ranked)
  → ModelRouter.generate(is_background=False)
      → mints one request_id
      → OpenRouterProvider.complete_with_fallback(..., on_attempt=...)
      → each attempt (success or failure) recorded to api_usage individually
  → response stored immediately (same message_id scheme)
  → active task state updated (ephemeral, separate from the fact graph)
```

## Extraction lifecycle (V2.2's actual subject)

```
For EACH of the two independent stages (deterministic, llm):

  checkpoint = get_checkpoint(session_id, stage)
  new_messages = get_messages_after(session_id, checkpoint)

  if not new_messages:
      → nothing to do, stage left exactly as it was

  DETERMINISTIC stage:
      for each new user message (one at a time):
          extract facts → idempotent authority-gated graph write → evidence
          → COMMIT → advance_checkpoint(seq of THIS message)
      (a crash between two messages loses at most the in-flight one - already
       committed messages keep their checkpoint progress; a retry only
       reprocesses the message that didn't finish, safely, because the write
       path is idempotent)

  LLM stage:
      decision = decide(new_messages)   # incremental - scores only the NEW messages
      if not decision.use_llm:
          → advance checkpoint anyway (these messages ARE handled, just not
            LLM-worthy) so they're never re-scored/re-batched forever
      else:
          check_background_budget()
              → BackgroundBudgetExceeded → status='deferred', NO retry increment,
                checkpoint untouched → eligible again next time budget resets
          → batched LLM call (one request for the whole new-message batch)
          → validate → for each fact: authority-gated idempotent graph write
          → COMMIT → advance_checkpoint(max seq in this batch)
          → OpenRouterError → status='retryable_failed' (or 'permanently_failed'
            after MAX_LLM_EXTRACTION_RETRIES) - checkpoint untouched either way

Every pass, regardless of whether the LLM stage ran:
  → detect_open_threads(all messages)          - free, local, deterministic
  → promote_confirmed_inferences(all messages) - free, local, deterministic,
        idempotent (flips 'inferred' -> 'promoted', so a fact is never
        promoted twice even if this runs on every single pass)
  → write_category_view() only for categories touched by a REAL mutation
```

Authority gate, inside every graph write (`memory/facts.py::merge_fact`):

```
authority = explicit override, or compute_authority(source_type, source_role)

if identical content already exists (active OR inferred): touch it, done (idempotent)

if authority < PERMANENT_FACT_MIN_AUTHORITY (i.e. unconfirmed assistant-generated):
    → write as status='inferred' - never 'active', invisible to normal retrieval

else, on a single-cardinality predicate conflict:
    if authority < existing_active_fact.authority:
        → do NOT supersede - store the new claim as 'inferred' instead
    else:
        → normal supersede/coexist/manual_review per predicate rules
```

## Database migration

**Schema changes:** `facts.authority`, `evidence.fingerprint` (+ a unique
index on it), `messages.seq`, ten new `sessions` columns
(`deterministic_status`/`deterministic_checkpoint`/`deterministic_retry_count`/
`deterministic_last_error`/`deterministic_last_attempt_at` and the `llm_*`
equivalents), and `api_usage.request_id`/`attempt_number`/`failure_reason`/
`input_tokens`/`output_tokens`.

**Migration steps** (all automatic, inside `memory.database.connect()` →
`_migrate()`, every time the app starts):
1. `ALTER TABLE ... ADD COLUMN` for every new column above, each individually
   guarded by a `PRAGMA table_info` check so re-running is always a no-op.
2. Backfill `messages.seq` for any pre-existing V2/V2.1 messages, ordered by
   their original `ts` per session (pure Python — no SQL window functions,
   for maximum SQLite-version portability).
3. Backfill `evidence.fingerprint` for pre-existing evidence rows, then
   **delete any pre-existing logical duplicates** (kept the earliest by
   `created_at` in each duplicate group) — this has to happen before step 4,
   or a unique index over already-duplicate data would fail to create.
4. Create the unique index on `evidence.fingerprint`, and the three other new
   indexes that reference columns which don't exist until step 1 completes
   (these are deliberately NOT in the static `CREATE TABLE IF NOT EXISTS`
   schema, since that runs *before* `_migrate()` and would fail against an
   upgraded-but-not-yet-migrated table).

**Backward compatibility:** verified directly (not just asserted) against a
real V2.1 database created by V2.1 code with an actual fact/evidence/session/
message in it (see Test Results below) — after migration, the existing fact
is untouched (still retrievable, `authority` defaulted to 50 = `SYSTEM_INFERENCE`,
which is exactly the threshold V2.1's unlabeled facts already needed to clear
to be `'active'`, so nothing about a pre-existing fact's visibility changes),
the evidence row's fingerprint was backfilled, the message's `seq` was
backfilled to `1`, the new session-stage columns default to `pending`/`0`,
and a second `connect()` on the already-migrated database succeeds without
error (idempotent). Nothing was deleted or destroyed.

## Test instructions

```bash
cd chatbot_v2
python -m unittest tests.test_v2_1 tests.test_v2_2 -v
```

(Both files use stdlib `unittest.TestCase` only — no pytest-specific API —
so `python -m pytest tests/ -v` works identically if you have network access
to install pytest.)

## Test results (actually run in this environment)

```
$ python -m unittest tests.test_v2_1 tests.test_v2_2 -v
...
----------------------------------------------------------------------
Ran 27 tests in 0.80s

OK
```

**27 passed, 0 failed** — all 12 pre-existing V2.1 tests plus all 15 new
V2.2 tests (spec Part 31, Tests 1–15). Additionally verified with live,
un-mocked-except-at-the-network-boundary runs in this environment (see
`README.md`'s verification section for the exact scenarios): migration
against a real V2.1 database, an idempotent full-session extraction re-run
(3× in a row — 0 duplicate facts, 0 duplicate evidence, unchanged graph
version), and the complete hallucination → inferred → user-confirms →
promoted-to-active lifecycle end to end.
