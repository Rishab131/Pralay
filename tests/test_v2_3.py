"""
V2.3 tests - covering the fixes actually implemented in this pass:
  Part 4:  checkpoint-derived pending work (tests 1-2)
  Part 5:  assistant-only checkpoint gap (test 3)
  Part 6:  permanently-failed batch doesn't block future work (test 4)
  Part 7:  targeted confirmation - single hypothesis, multi-hypothesis guard,
           qualified confirmation, expiry (tests 5-8)
  Part 10: effective authority derived from evidence (tests 11-12)

NOT covered here - see project changelog/limitations for why:
  Part 8:  candidate accumulation buffer (spec tests 9-10)
  Part 11-12: open-thread identity/dedup/lifecycle (spec tests 13-15)
  Part 9/16-17: full transactional batch lifecycle beyond what V2.2 already
                provides (spec tests 16-17)
"""

import os
import sys
import shutil
import tempfile
import unittest
from pathlib import Path


os.environ.setdefault("OPENROUTER_API_KEY", "test-key-not-used")


class V23TestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="chatbot_v2_3_test_")
        os.environ["CHATBOT_DATA_DIR"] = self.tmpdir

        for mod in list(sys.modules):
            if mod == "pralay" or mod.startswith("pralay."):
                del sys.modules[mod]

        from pralay.memory.database import connect
        from pralay.memory.graph import GraphDB
        self.conn = connect()
        self.graph = GraphDB(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- Part 4: checkpoint-derived pending work -----------------------

    def test_profile_recall_after_restart(self):
        from pralay.context.compiler import ContextCompiler
        from pralay.main import run_deterministic_stage
        from pralay.memory.database import connect
        from pralay.memory.graph import GraphDB
        from pralay.sessions.manager import start_session, end_session, add_message

        first = start_session(self.conn)
        add_message(self.conn, first, "user", "Hello, My name is Rishab")
        run_deterministic_stage(self.graph, first)
        end_session(self.conn, first)
        with connect() as reopened:
            compiler = ContextCompiler(GraphDB(reopened))
            second = start_session(reopened)
            for query in ("What is my Name?", "What all can you remember about me?"):
                prompt = compiler.build(query, second)
                self.assertIn("user named rishab", prompt.lower())
                self.assertIn("You are Pralay", prompt)
        reopened.close()

    def test_extraction_for_project_description_after_greeting(self):
        from pralay.extraction.decision_engine import decide
        messages = [{"role": "user", "content": t} for t in (
            "Hello", "I am an engineer and I am building across domains for futuristic technologies")]
        self.assertTrue(decide(messages).use_llm)
        self.assertFalse(decide(messages[:1]).use_llm)

    def test_1_pending_work_is_checkpoint_derived_not_status(self):
        from pralay.sessions.manager import (
            start_session, add_message, advance_checkpoint, record_stage_attempt,
            has_pending_deterministic_work,
        )
        session_id = start_session(self.conn)
        add_message(self.conn, session_id, "user", "hello")
        msgs = self.conn.execute("SELECT seq FROM messages WHERE session_id=?", (session_id,)).fetchall()
        advance_checkpoint(self.conn, session_id, "deterministic", msgs[-1]["seq"])
        record_stage_attempt(self.conn, session_id, "deterministic", "completed")

        self.assertFalse(has_pending_deterministic_work(self.conn, session_id))

        # New message arrives AFTER status was already 'completed'
        add_message(self.conn, session_id, "user", "a new message")
        self.assertTrue(
            has_pending_deterministic_work(self.conn, session_id),
            "completed status incorrectly hid a new message",
        )

    def test_2_completed_status_does_not_hide_new_work_in_discovery_query(self):
        from pralay.sessions.manager import (
            start_session, add_message, advance_checkpoint, record_stage_attempt,
            get_sessions_needing_extraction,
        )
        session_id = start_session(self.conn)
        add_message(self.conn, session_id, "user", "hello")
        msgs = self.conn.execute("SELECT seq FROM messages WHERE session_id=?", (session_id,)).fetchall()
        advance_checkpoint(self.conn, session_id, "deterministic", msgs[-1]["seq"])
        advance_checkpoint(self.conn, session_id, "llm", msgs[-1]["seq"])
        record_stage_attempt(self.conn, session_id, "deterministic", "completed")
        record_stage_attempt(self.conn, session_id, "llm", "completed")

        add_message(self.conn, session_id, "user", "one more thing")

        needing = get_sessions_needing_extraction(self.conn)
        self.assertIn(session_id, needing, "a fully-'completed' session with new messages was not rediscovered")

    # --- Part 5: assistant-only gap -------------------------------------

    def test_3_assistant_only_gap_advances_checkpoint(self):
        from pralay.sessions.manager import start_session, add_message, get_checkpoint
        from pralay.main import run_deterministic_stage
        session_id = start_session(self.conn)
        for _ in range(3):
            add_message(self.conn, session_id, "assistant", "just some assistant chatter")

        facts = run_deterministic_stage(self.graph, session_id)
        self.assertEqual(facts, [])

        latest_seq = self.conn.execute(
            "SELECT MAX(seq) AS n FROM messages WHERE session_id=?", (session_id,)
        ).fetchone()["n"]
        checkpoint = get_checkpoint(self.conn, session_id, "deterministic")
        self.assertEqual(checkpoint, latest_seq,
                          "checkpoint did not advance past an assistant-only gap - would rescan forever")

        # A second call must not re-examine anything (no crash, still a no-op)
        facts_again = run_deterministic_stage(self.graph, session_id)
        self.assertEqual(facts_again, [])

    # --- Part 6: permanently-failed batch doesn't block future work -----

    def test_4_permanently_failed_batch_does_not_block_future_messages(self):
        from pralay.sessions.manager import (
            start_session, add_message, get_checkpoint, record_stage_attempt,
        )
        from unittest.mock import patch
        from pralay.models.openrouter import OpenRouterError
        import pralay.main as main_module

        session_id = start_session(self.conn)
        add_message(self.conn, session_id, "user", "I've decided to use Rust for the whole project.")

        class FakeRouter:
            pass

        with patch("pralay.main.decide") as mock_decide, \
             patch("pralay.main.extract_session_facts") as mock_extract:
            mock_decide.return_value = type("D", (), {"use_llm": True, "score": 10, "reasons": ["forced"]})()
            mock_extract.side_effect = OpenRouterError("simulated permanent provider failure")

            from pralay.config.settings import MAX_LLM_EXTRACTION_RETRIES
            for _ in range(MAX_LLM_EXTRACTION_RETRIES):
                main_module.run_llm_stage(self.graph, session_id, FakeRouter())

        status = self.conn.execute(
            "SELECT llm_status FROM sessions WHERE id=?", (session_id,)
        ).fetchone()["llm_status"]
        self.assertEqual(status, "permanently_failed")

        checkpoint_after_failure = get_checkpoint(self.conn, session_id, "llm")
        first_msg_seq = self.conn.execute(
            "SELECT seq FROM messages WHERE session_id=?", (session_id,)
        ).fetchone()["seq"]
        self.assertEqual(checkpoint_after_failure, first_msg_seq,
                          "checkpoint should advance past the permanently-failed range")

        # New message arrives - must be a genuinely fresh, eligible range
        add_message(self.conn, session_id, "user", "Also, I've decided to use SQLite for storage.")
        from pralay.sessions.manager import has_pending_llm_work
        self.assertTrue(has_pending_llm_work(self.conn, session_id),
                         "new message after a permanently-failed range was incorrectly treated as blocked")

    # --- Part 7: targeted confirmation -----------------------------------

    def _seed_inference(self, predicate, obj_literal, assistant_message_id, session_id):
        from pralay.memory.facts import ExtractedFact
        fact = ExtractedFact(
            subject_name="user", subject_type="person", predicate=predicate,
            object_literal=obj_literal, session_id=session_id,
            message_id=assistant_message_id, source_role="assistant", source_type="llm_extraction",
        )
        return self.graph.add_fact(fact)

    def test_5_single_hypothesis_plain_yes_promotes(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.confirmation import promote_confirmed_inferences

        session_id = start_session(self.conn)
        a_id = add_message(self.conn, session_id, "assistant", "Your board is STM32F401, correct?")
        self._seed_inference("uses_mcu", "STM32F401", a_id, session_id)
        u_id = add_message(self.conn, session_id, "user", "Yes.")

        messages = self.conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq", (session_id,)
        ).fetchall()
        messages = [dict(m) for m in messages]

        promoted = promote_confirmed_inferences(self.graph, session_id, messages)
        self.assertEqual(len(promoted), 1)
        active = self.graph.get_facts_about("user")
        self.assertTrue(any(f["predicate"] == "uses_mcu" and f["object"] == "STM32F401" for f in active))

    def test_6_multiple_hypotheses_plain_yes_does_not_blanket_promote(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.confirmation import promote_confirmed_inferences

        session_id = start_session(self.conn)
        a_id = add_message(self.conn, session_id, "assistant",
                            "It sounds like: 1) STM32F401 2) VS Code 3) FreeRTOS")
        self._seed_inference("uses_mcu", "STM32F401", a_id, session_id)
        self._seed_inference("preferred_editor", "VS Code", a_id, session_id)
        self._seed_inference("uses_rtos", "FreeRTOS", a_id, session_id)
        add_message(self.conn, session_id, "user", "Yes.")

        messages = [dict(m) for m in self.conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq", (session_id,)
        ).fetchall()]

        promoted = promote_confirmed_inferences(self.graph, session_id, messages)
        self.assertEqual(promoted, [], "a plain yes must not blanket-promote multiple hypotheses")
        active = self.graph.get_facts_about("user")
        self.assertFalse(any(f["predicate"] in ("uses_mcu", "preferred_editor", "uses_rtos") for f in active))

    def test_7_qualified_confirmation_does_not_promote(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.confirmation import promote_confirmed_inferences

        session_id = start_session(self.conn)
        a_id = add_message(self.conn, session_id, "assistant",
                            "It sounds like you plan to use FreeRTOS, correct?")
        self._seed_inference("uses_rtos", "FreeRTOS", a_id, session_id)
        add_message(self.conn, session_id, "user", "Yes, but I don't want to use FreeRTOS.")

        messages = [dict(m) for m in self.conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq", (session_id,)
        ).fetchall()]

        promoted = promote_confirmed_inferences(self.graph, session_id, messages)
        self.assertEqual(promoted, [], "a qualified 'yes, but...' must not unconditionally promote")

    def test_8_expired_confirmation_does_not_promote(self):
        from pralay.sessions.manager import start_session, add_message
        from pralay.extraction.confirmation import promote_confirmed_inferences

        session_id = start_session(self.conn)
        a_id = add_message(self.conn, session_id, "assistant", "Your board is STM32F401, correct?")
        self._seed_inference("uses_mcu", "STM32F401", a_id, session_id)
        # Unrelated intervening turns before the eventual "yes"
        add_message(self.conn, session_id, "user", "Actually, let's talk about something else.")
        add_message(self.conn, session_id, "assistant", "Sure, what's up?")
        add_message(self.conn, session_id, "user", "Never mind, yes.")

        messages = [dict(m) for m in self.conn.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq", (session_id,)
        ).fetchall()]

        promoted = promote_confirmed_inferences(self.graph, session_id, messages)
        self.assertEqual(promoted, [], "a 'yes' after unrelated intervening turns must not reach back to an old inference")

    # --- Part 10: effective authority derived from evidence --------------

    def test_11_effective_authority_is_max_of_evidence_not_first_writer(self):
        """Two evidence entries for the SAME fact value, weaker first: both
        must clear the active threshold on their own (TRUSTED_TOOL, then
        USER_EXPLICIT) so this exercises the exact-match reconfirmation path
        (_touch_fact) on one fact row, not two independently-created rows -
        that's where the old 'authority of whichever write happened first'
        bug actually lived."""
        from pralay.memory.facts import ExtractedFact
        from pralay.memory.trust import get_effective_authority
        from pralay.config.settings import AUTHORITY_LEVELS

        fact = ExtractedFact(subject_name="user", subject_type="person", predicate="uses",
                              object_literal="a CI pipeline tool", source_type="tool_result")
        fact_id = self.graph.add_fact(fact)
        self.assertEqual(get_effective_authority(self.conn, fact_id), AUTHORITY_LEVELS["TRUSTED_TOOL"])

        # Same exact value, reconfirmed later by an actual user statement
        fact2 = ExtractedFact(subject_name="user", subject_type="person", predicate="uses",
                               object_literal="a CI pipeline tool", source_role="user", source_type="user_statement")
        fact_id2 = self.graph.add_fact(fact2)
        self.assertEqual(fact_id, fact_id2, "should be the same fact row (multi-cardinality exact-match reconfirmation)")

        self.assertEqual(
            get_effective_authority(self.conn, fact_id), AUTHORITY_LEVELS["USER_EXPLICIT"],
            "effective authority did not rise to reflect the later, stronger evidence on the same fact",
        )

    def test_12_low_authority_still_cannot_supersede_high_authority(self):
        # Regression guard for the bug introduced and fixed within this same
        # pass: an explicit ExtractedFact.authority override (used by tests
        # and by the confirmation-promotion code path) must still work
        # correctly after the effective-authority refresh was added.
        from pralay.memory.facts import ExtractedFact
        from pralay.config.settings import AUTHORITY_LEVELS

        existing = ExtractedFact(subject_name="user2", subject_type="person", predicate="preferred_editor",
                                  object_name="VS Code", object_type="tool",
                                  source_role="user", source_type="user_statement")
        self.graph.add_fact(existing)

        challenger = ExtractedFact(subject_name="user2", subject_type="person", predicate="preferred_editor",
                                    object_name="Neovim", object_type="tool",
                                    source_role="assistant", source_type="llm_extraction")
        self.graph.add_fact(challenger)

        active = self.graph.get_facts_about("user2")
        editors = [f for f in active if f["predicate"] == "preferred_editor"]
        self.assertEqual(len(editors), 1)
        self.assertEqual(editors[0]["object"], "VS Code")


if __name__ == "__main__":
    unittest.main()
