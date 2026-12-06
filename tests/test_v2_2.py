"""
Required V2.2 tests (spec Part 31), written against the stdlib `unittest`
(same reasoning as tests/test_v2_1.py - no network access to install pytest
in this environment; runs unchanged under pytest too). Run with:

    python -m unittest tests.test_v2_2 -v
"""
import os
import sys
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch



class V22TestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="chatbot_v2_2_test_")
        os.environ["CHATBOT_DATA_DIR"] = self._tmp
        os.environ.setdefault("OPENROUTER_API_KEY", "test-key-not-used")

        for mod in list(sys.modules):
            if mod == "pralay" or mod.startswith("pralay."):
                del sys.modules[mod]

        from pralay.memory.database import connect
        from pralay.memory.graph import GraphDB
        self.conn = connect()
        self.graph = GraphDB(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._tmp, ignore_errors=True)

    # --- Test 1: deterministic extraction is idempotent ----------------------

    def test_1_deterministic_extraction_is_idempotent(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.deterministic import extract_message
        from pralay.memory.evidence import get_evidence_for_fact

        session_id = start_session(self.conn)
        message_id = "msg-idempotent-1"
        content = "I use Neovim."
        add_message(self.conn, session_id, "user", content, message_id=message_id)
        message = {"id": message_id, "session_id": session_id, "role": "user", "content": content}

        for _ in range(2):
            for fact in extract_message(message):
                self.graph.add_fact(fact)

        facts = self.graph.get_facts_about("user")
        neovim_facts = [f for f in facts if f["predicate"] == "uses" and f["object"] == "Neovim"]
        self.assertEqual(len(neovim_facts), 1)

        fact_row = self.conn.execute(
            "SELECT id FROM facts WHERE predicate='uses' AND object_entity_id = "
            "(SELECT id FROM entities WHERE canonical_name='Neovim')"
        ).fetchone()
        evidence = get_evidence_for_fact(self.conn, fact_row["id"])
        self.assertEqual(len(evidence), 1)

    # --- Test 2: LLM retry does not rerun completed deterministic extraction --

    def test_2_llm_retry_does_not_rerun_completed_deterministic_extraction(self):
        from pralay.sessions.manager import start_session, add_message, get_checkpoint
        import pralay.main as app_main

        session_id = start_session(self.conn)
        mid = "msg-det-once"
        add_message(self.conn, session_id, "user", "I use Neovim.", message_id=mid)
        from pralay.sessions.transcripts import append_to_transcript
        append_to_transcript(session_id, mid, "user", "I use Neovim.")

        det_facts_1 = app_main.run_deterministic_stage(self.graph, session_id)
        self.assertEqual(len(det_facts_1), 1)
        checkpoint_after_first = get_checkpoint(self.conn, session_id, "deterministic")

        with patch("pralay.main.extract_message") as mocked:
            det_facts_2 = app_main.run_deterministic_stage(self.graph, session_id)
            mocked.assert_not_called()  # no NEW messages -> deterministic extraction is not re-invoked at all

        self.assertEqual(det_facts_2, [])
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), checkpoint_after_first)

    # --- Test 3: duplicate evidence is prevented ------------------------------

    def test_3_duplicate_evidence_is_prevented(self):
        from pralay.memory.facts import ExtractedFact
        from pralay.memory.evidence import get_evidence_for_fact

        fact = ExtractedFact(subject_name="user", subject_type="person", predicate="uses",
                              object_name="VS Code", object_type="tool",
                              session_id="s1", message_id="m1", source_text="I use VS Code.",
                              source_role="user", source_type="deterministic_extraction")
        fact_id_1 = self.graph.add_fact(fact)
        fact_id_2 = self.graph.add_fact(fact)  # identical, submitted again
        self.assertEqual(fact_id_1, fact_id_2)

        evidence = get_evidence_for_fact(self.conn, fact_id_1)
        self.assertEqual(len(evidence), 1)

    # --- Test 4: budget exhaustion does not consume retries -------------------

    def test_4_budget_exhaustion_does_not_consume_retries(self):
        from pralay.models.usage_tracker import record_usage, BackgroundBudgetExceeded
        from pralay.config.settings import BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY
        from pralay.sessions.manager import start_session, record_stage_attempt, get_stage_retry_count, get_stage_state
        import pralay.main as app_main

        for _ in range(BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY):
            record_usage(self.conn, model="fake/model", task_type="extraction", is_background=True, success=True)

        session_id = start_session(self.conn)
        from pralay.sessions.manager import add_message
        from pralay.sessions.transcripts import append_to_transcript
        mid = "msg-budget-1"
        add_message(self.conn, session_id, "user", "I decided to use SQLite for storage.", message_id=mid)
        append_to_transcript(session_id, mid, "user", "I decided to use SQLite for storage.")

        router = app_main.ModelRouter(conn=self.conn)
        valid_facts, open_threads = app_main.run_llm_stage(self.graph, session_id, router)

        self.assertEqual(valid_facts, [])
        state = get_stage_state(self.conn, session_id, "llm")
        self.assertEqual(state["status"], "deferred")
        self.assertEqual(state["retry_count"], 0)

    # --- Test 5: deferred extraction resumes ----------------------------------

    def test_5_deferred_extraction_resumes_when_budget_available(self):
        from pralay.sessions.manager import start_session, add_message, record_stage_attempt, get_sessions_needing_extraction
        from pralay.sessions.transcripts import append_to_transcript

        session_id = start_session(self.conn)
        mid = "msg-resume-1"
        add_message(self.conn, session_id, "user", "hello", message_id=mid)
        append_to_transcript(session_id, mid, "user", "hello")

        record_stage_attempt(self.conn, session_id, "llm", "deferred", error="no budget")
        record_stage_attempt(self.conn, session_id, "deterministic", "completed")

        needing = get_sessions_needing_extraction(self.conn)
        self.assertIn(session_id, needing)

    # --- Test 6: incremental checkpoint ---------------------------------------

    def test_6_incremental_checkpoint_only_processes_new_messages(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.sessions.transcripts import append_to_transcript
        import pralay.main as app_main

        session_id = start_session(self.conn)
        for i in range(10):
            mid = f"m{i}"
            add_message(self.conn, session_id, "user", f"message number {i}", message_id=mid)
            append_to_transcript(session_id, mid, "user", f"message number {i}")

        app_main.run_deterministic_stage(self.graph, session_id)

        for i in range(10, 15):
            mid = f"m{i}"
            add_message(self.conn, session_id, "user", f"message number {i}", message_id=mid)
            append_to_transcript(session_id, mid, "user", f"message number {i}")

        with patch("pralay.main.extract_message", wraps=app_main.extract_message) as spy:
            app_main.run_deterministic_stage(self.graph, session_id)
            processed_ids = [call.args[0]["id"] for call in spy.call_args_list]

        self.assertEqual(sorted(processed_ids), [f"m{i}" for i in range(10, 15)])

    # --- Test 7: checkpoint does not advance before commit --------------------

    def test_7_checkpoint_does_not_advance_before_commit(self):
        from pralay.sessions.manager import start_session, add_message, get_checkpoint
        from pralay.sessions.transcripts import append_to_transcript
        import pralay.main as app_main

        session_id = start_session(self.conn)
        mid = "m-fail-1"
        add_message(self.conn, session_id, "user", "I use Neovim.", message_id=mid)
        append_to_transcript(session_id, mid, "user", "I use Neovim.")

        with patch("pralay.main.extract_message", side_effect=RuntimeError("simulated crash mid-extraction")):
            app_main.run_deterministic_stage(self.graph, session_id)

        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 0)

    # --- Test 8: retry after partial failure is safe --------------------------

    def test_8_retry_after_partial_failure_is_safe(self):
        from pralay.sessions.manager import start_session, add_message, get_checkpoint
        from pralay.sessions.transcripts import append_to_transcript
        import pralay.main as app_main
        from pralay.extraction import deterministic as det_module

        session_id = start_session(self.conn)
        mid1, mid2 = "m-a", "m-b"
        add_message(self.conn, session_id, "user", "I use Neovim.", message_id=mid1)
        append_to_transcript(session_id, mid1, "user", "I use Neovim.")
        add_message(self.conn, session_id, "user", "I use tmux.", message_id=mid2)
        append_to_transcript(session_id, mid2, "user", "I use tmux.")

        real_extract = det_module.extract_message

        def flaky(message, *a, **kw):
            if message["id"] == mid2:
                raise RuntimeError("crash processing second message")
            return real_extract(message, *a, **kw)

        with patch("pralay.main.extract_message", side_effect=flaky):
            app_main.run_deterministic_stage(self.graph, session_id)

        # first message committed + checkpointed, second was not
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 1)

        # retry: only the un-checkpointed message is retried, safely
        app_main.run_deterministic_stage(self.graph, session_id)
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 2)

        facts = self.graph.get_facts_about("user")
        tools = {f["object"] for f in facts if f["predicate"] == "uses"}
        self.assertEqual(tools, {"Neovim", "tmux"})
        # no duplicate facts from the retried message
        fact_row = self.conn.execute(
            "SELECT id FROM facts WHERE predicate='uses' AND object_entity_id = "
            "(SELECT id FROM entities WHERE canonical_name='tmux')"
        ).fetchall()
        self.assertEqual(len(fact_row), 1)

    # --- Test 9: assistant hallucination does not create a user fact ---------

    def test_9_assistant_hallucination_does_not_create_permanent_fact(self):
        from pralay.memory.facts import ExtractedFact

        hallucination = ExtractedFact(
            subject_name="user", subject_type="person", predicate="prefers",
            object_name="Neovim", object_type="tool",
            session_id="s1", message_id="assistant-msg-1",
            source_text="The user prefers Neovim.", source_role="assistant", source_type="llm_extraction",
        )
        self.graph.add_fact(hallucination)

        active_facts = self.graph.get_facts_about("user")
        self.assertFalse(any(f["predicate"] == "prefers" and f["object"] == "Neovim" for f in active_facts))

        row = self.conn.execute(
            "SELECT status FROM facts WHERE predicate='prefers' AND object_entity_id = "
            "(SELECT id FROM entities WHERE canonical_name='Neovim')"
        ).fetchone()
        self.assertEqual(row["status"], "inferred")

    # --- Test 10: user confirmation promotes inference ------------------------

    def test_10_user_confirmation_promotes_inference(self):
        from pralay.memory.facts import ExtractedFact
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.confirmation import promote_confirmed_inferences

        session_id = start_session(self.conn)
        assistant_mid = "assistant-msg-x"
        add_message(self.conn, session_id, "assistant",
                    "It sounds like you're using an STM32F401.", message_id=assistant_mid)

        inference = ExtractedFact(
            subject_name="user", subject_type="person", predicate="uses_chip",
            object_name="STM32F401", object_type="chip",
            session_id=session_id, message_id=assistant_mid,
            source_text="It sounds like you're using an STM32F401.",
            source_role="assistant", source_type="llm_extraction",
        )
        self.graph.add_fact(inference)

        confirm_mid = "user-msg-confirm"
        add_message(self.conn, session_id, "user", "Yes, that's correct.", message_id=confirm_mid)

        from pralay.sessions.manager import get_messages
        promoted = promote_confirmed_inferences(self.graph, session_id, get_messages(self.conn, session_id))
        self.assertEqual(len(promoted), 1)

        active_facts = self.graph.get_facts_about("user")
        self.assertTrue(any(f["predicate"] == "uses_chip" and f["object"] == "STM32F401" for f in active_facts))

        promoted_fact_row = self.conn.execute("SELECT * FROM facts WHERE id = ?", (promoted[0],)).fetchone()
        self.assertEqual(promoted_fact_row["status"], "active")

        from pralay.memory.evidence import get_evidence_for_fact
        evidence = get_evidence_for_fact(self.conn, promoted[0])
        self.assertTrue(any(e["source_type"] == "user_confirmation" for e in evidence))

    # --- Test 11: low authority cannot supersede high authority ---------------

    def test_11_low_authority_cannot_supersede_high_authority(self):
        from pralay.memory.facts import ExtractedFact
        from pralay.config.settings import AUTHORITY_LEVELS

        existing = ExtractedFact(subject_name="user", subject_type="person", predicate="preferred_editor",
                                  object_name="VS Code", object_type="tool",
                                  authority=AUTHORITY_LEVELS["USER_EXPLICIT"])
        self.graph.add_fact(existing)

        challenger = ExtractedFact(subject_name="user", subject_type="person", predicate="preferred_editor",
                                    object_name="Neovim", object_type="tool",
                                    authority=AUTHORITY_LEVELS["USER_CONFIRMED_INFERENCE"])
        self.graph.add_fact(challenger)

        active = self.graph.get_facts_about("user")
        active_editors = [f for f in active if f["predicate"] == "preferred_editor"]
        self.assertEqual(len(active_editors), 1)
        self.assertEqual(active_editors[0]["object"], "VS Code")

        neovim_row = self.conn.execute(
            "SELECT status FROM facts WHERE predicate='preferred_editor' AND object_entity_id = "
            "(SELECT id FROM entities WHERE canonical_name='Neovim')"
        ).fetchone()
        self.assertEqual(neovim_row["status"], "inferred")

    # --- Test 12: open thread detection without LLM ---------------------------

    def test_12_open_thread_detection_without_llm(self):
        from pralay.extraction.open_thread_detector import detect_open_threads

        messages = [
            {"role": "user", "content": "We'll continue debugging this tomorrow."},
            {"role": "assistant", "content": "Sounds good."},
        ]
        with patch("pralay.models.router.ModelRouter.generate") as mocked_generate:
            threads = detect_open_threads(messages)
            mocked_generate.assert_not_called()

        self.assertEqual(len(threads), 1)
        self.assertIn("tomorrow", threads[0].lower())

    # --- Test 13: category version idempotency --------------------------------

    def test_13_category_version_idempotency(self):
        from pralay.memory.facts import ExtractedFact
        from pralay.memory.database import get_category_version
        from pralay.memory.categories import get_or_create_category

        fact = ExtractedFact(subject_name="stm32f401", subject_type="chip", predicate="uses",
                              object_name="ARM Cortex-M4", object_type="core",
                              category_paths=["hardware/stm32"],
                              session_id="s1", message_id="m1", source_role="user", source_type="user_statement")
        self.graph.add_fact(fact)
        category_id = get_or_create_category(self.conn, "hardware/stm32")
        version_after_first = get_category_version(self.conn, category_id)

        # reprocess the IDENTICAL fact (simulating a retried/duplicated extraction)
        self.graph.add_fact(fact)
        version_after_retry = get_category_version(self.conn, category_id)

        self.assertEqual(version_after_first, version_after_retry)

    # --- Test 14: provider attempts are tracked --------------------------------

    def test_14_provider_attempts_are_tracked(self):
        from pralay.models.router import ModelRouter
        from pralay.models.openrouter import OpenRouterProvider, OpenRouterError
        from pralay.models.base import ChatResult
        from pralay.models.usage_tracker import get_attempts_for_request

        class FlakyThenGoodProvider(OpenRouterProvider):
            def __init__(self):
                pass  # skip the real __init__ (no API key needed for this fake)

            def complete(self, model, messages, **kwargs):
                if model == "model-a":
                    raise OpenRouterError("model-a temporarily unavailable")
                return ChatResult(model_used=model, content="ok", raw={})

        with patch("pralay.models.router.MODEL_TIERS", {"general": ["model-a", "model-b"]}), \
             patch("pralay.models.router.TASK_TYPE_TO_TIER", {"general": "general"}):
            router = ModelRouter(provider=FlakyThenGoodProvider(), conn=self.conn)
            result = router.generate(task_type="general", messages=[{"role": "user", "content": "hi"}])

        self.assertEqual(result.model_used, "model-b")
        rows = self.conn.execute("SELECT * FROM api_usage ORDER BY attempt_number ASC").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["model"], "model-a")
        self.assertEqual(rows[0]["success"], 0)
        self.assertEqual(rows[1]["model"], "model-b")
        self.assertEqual(rows[1]["success"], 1)
        self.assertEqual(rows[0]["request_id"], rows[1]["request_id"])

        attempts = get_attempts_for_request(self.conn, rows[0]["request_id"])
        self.assertEqual(len(attempts), 2)

    # --- Test 15: crash recovery at several points -----------------------------

    def test_15_crash_recovery_at_several_points(self):
        from pralay.sessions.manager import start_session, add_message, get_checkpoint
        from pralay.sessions.transcripts import append_to_transcript
        import pralay.main as app_main
        from pralay.extraction import deterministic as det_module

        session_id = start_session(self.conn)
        for i, text in enumerate(["I use Neovim.", "I use tmux.", "I use ripgrep."]):
            mid = f"crash-msg-{i}"
            add_message(self.conn, session_id, "user", text, message_id=mid)
            append_to_transcript(session_id, mid, "user", text)

        # (a) crash before any extraction happens at all - nothing committed, checkpoint at 0
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 0)

        # (b) crash DURING extraction of message 2 (0-indexed msg 1)
        real_extract = det_module.extract_message

        def flaky(message, *a, **kw):
            if message["id"] == "crash-msg-1":
                raise RuntimeError("simulated crash during extraction")
            return real_extract(message, *a, **kw)

        with patch("pralay.main.extract_message", side_effect=flaky):
            app_main.run_deterministic_stage(self.graph, session_id)
        # message 0 safely committed + checkpointed; message 1's crash stopped the batch
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 1)
        self.assertTrue(any(f["object"] == "Neovim" for f in self.graph.get_facts_about("user")))

        # (c) retry after the crash - safe, idempotent, completes the rest
        app_main.run_deterministic_stage(self.graph, session_id)
        self.assertEqual(get_checkpoint(self.conn, session_id, "deterministic"), 3)

        tools = {f["object"] for f in self.graph.get_facts_about("user") if f["predicate"] == "uses"}
        self.assertEqual(tools, {"Neovim", "tmux", "ripgrep"})

        # (d) one more full retry (simulating yet another crash-and-resume) must be a pure no-op
        version_before = self.conn.execute(
            "SELECT value FROM graph_metadata WHERE key='graph_version'"
        ).fetchone()["value"]
        app_main.run_deterministic_stage(self.graph, session_id)
        version_after = self.conn.execute(
            "SELECT value FROM graph_metadata WHERE key='graph_version'"
        ).fetchone()["value"]
        self.assertEqual(version_before, version_after)

        for tool in ("Neovim", "tmux", "ripgrep"):
            rows = self.conn.execute(
                "SELECT id FROM facts WHERE predicate='uses' AND object_entity_id = "
                "(SELECT id FROM entities WHERE canonical_name=?)", (tool,)
            ).fetchall()
            self.assertEqual(len(rows), 1, f"duplicate fact for {tool}")


if __name__ == "__main__":
    unittest.main()
