"""
Required V2.1 tests (spec Part 29), written against the stdlib `unittest`
(no pytest dependency needed - this environment has no network access to
install one, and the project itself has zero required third-party deps
beyond the optional sentence-transformers). Run with:

    python -m unittest tests.test_v2_1 -v

Each test gets a fresh temp-dir-backed SQLite DB (see setUp), so tests never
touch the user's real ~/.chatbot_data_v2 and don't interfere with each other.
"""
import os
import sys
import shutil
import tempfile
import unittest
from pathlib import Path



class V21TestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="chatbot_v2_test_")
        os.environ["CHATBOT_DATA_DIR"] = self._tmp
        os.environ.setdefault("OPENROUTER_API_KEY", "test-key-not-used")

        # config.settings computes paths from CHATBOT_DATA_DIR at import time
        # and creates them - force a fresh import per test so each test gets
        # its own isolated directory tree instead of sharing module-level state.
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

    # --- Test 1: retrieval does not mutate the database ---------------------

    def test_1_retrieval_does_not_mutate_database(self):
        from pralay.memory.database import get_version
        version_before = get_version(self.conn)
        self.graph.get_facts_about("Something Totally Unknown")
        self.graph.get_related_entities("Something Totally Unknown")
        self.graph.get_facts_for_category("nonexistent/category")
        version_after = get_version(self.conn)
        self.assertEqual(version_before, version_after)

    # --- Test 2: unknown entity lookup --------------------------------------

    def test_2_unknown_entity_lookup_returns_none_and_creates_nothing(self):
        from pralay.memory.entity_resolution import resolve_entity
        before = self.conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
        result = resolve_entity(self.conn, "Something Unknown")
        after = self.conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
        self.assertIsNone(result)
        self.assertEqual(before, after)

    # --- Test 3: fact ingestion can create entities -------------------------

    def test_3_ingestion_can_create_entity(self):
        from pralay.memory.entity_resolution import resolve_entity, resolve_or_create_entity_for_ingestion
        self.assertIsNone(resolve_entity(self.conn, "Rust", "language"))
        entity_id = resolve_or_create_entity_for_ingestion(self.conn, "Rust", "language")
        self.assertIsNotNone(entity_id)
        self.assertEqual(resolve_entity(self.conn, "Rust", "language"), entity_id)

    # --- Test 4: exact message provenance -----------------------------------

    def test_4_fact_has_exact_message_provenance(self):
        from pralay.memory.facts import ExtractedFact
        from pralay.memory.evidence import get_evidence_for_fact
        from pralay.sessions.manager import start_session, add_message, new_message_id

        session_id = start_session(self.conn)
        message_id = new_message_id()
        add_message(self.conn, session_id, "user", "I am learning Rust.", message_id=message_id)

        fact = ExtractedFact(
            subject_name="user", subject_type="person", predicate="learning",
            object_name="Rust", object_type="language_or_skill", confidence=0.9,
            session_id=session_id, message_id=message_id,
            source_text="I am learning Rust.", source_role="user", source_type="deterministic_extraction",
        )
        fact_id = self.graph.add_fact(fact)
        evidence = get_evidence_for_fact(self.conn, fact_id)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["session_id"], session_id)
        self.assertEqual(evidence[0]["message_id"], message_id)
        self.assertEqual(evidence[0]["source_text"], "I am learning Rust.")
        self.assertEqual(evidence[0]["source_role"], "user")

    # --- Test 5: deterministic extraction provenance ------------------------

    def test_5_deterministic_extraction_does_not_cross_contaminate_messages(self):
        from pralay.extraction.deterministic import extract_message
        message_a = {"id": "msg-a", "session_id": "sess-1", "role": "user", "content": "I use Neovim."}
        message_b = {"id": "msg-b", "session_id": "sess-1", "role": "user", "content": "I am learning Python."}

        facts_a = extract_message(message_a)
        facts_b = extract_message(message_b)

        self.assertEqual(len(facts_a), 1)
        self.assertEqual(facts_a[0].message_id, "msg-a")
        self.assertTrue("Neovim" in (facts_a[0].source_text or "") or "Neovim" in (facts_a[0].object_name or ""))

        self.assertEqual(len(facts_b), 1)
        self.assertEqual(facts_b[0].message_id, "msg-b")
        self.assertNotEqual(facts_b[0].message_id, facts_a[0].message_id)

    # --- Test 6: multi-valued predicate --------------------------------------

    def test_6_multivalued_predicate_coexists(self):
        from pralay.memory.facts import ExtractedFact
        self.graph.add_fact(ExtractedFact(subject_name="user", subject_type="person",
                                           predicate="learning", object_name="C", object_type="language"))
        self.graph.add_fact(ExtractedFact(subject_name="user", subject_type="person",
                                           predicate="learning", object_name="Python", object_type="language"))
        facts = self.graph.get_facts_about("user")
        learning = [f for f in facts if f["predicate"] == "learning"]
        objects = {f["object"] for f in learning}
        self.assertIn("C", objects)
        self.assertIn("Python", objects)

    # --- Test 7: single-valued predicate supersedes --------------------------

    def test_7_single_valued_predicate_supersedes(self):
        from pralay.memory.facts import ExtractedFact
        self.graph.add_fact(ExtractedFact(subject_name="user", subject_type="person",
                                           predicate="preferred_editor", object_name="VS Code", object_type="tool"))
        self.graph.add_fact(ExtractedFact(subject_name="user", subject_type="person",
                                           predicate="preferred_editor", object_name="Neovim", object_type="tool"))
        facts = self.graph.get_facts_about("user")
        active_editors = [f for f in facts if f["predicate"] == "preferred_editor"]
        self.assertEqual(len(active_editors), 1)
        self.assertEqual(active_editors[0]["object"], "Neovim")

        row = self.conn.execute(
            "SELECT status FROM facts WHERE predicate='preferred_editor' AND object_entity_id = "
            "(SELECT id FROM entities WHERE canonical_name='VS Code')"
        ).fetchone()
        self.assertEqual(row["status"], "superseded")

    # --- Test 8: alias retrieval ----------------------------------------------

    def test_8_alias_resolves_to_canonical_entity(self):
        from pralay.memory.entity_resolution import resolve_or_create_entity_for_ingestion, create_entity_alias, resolve_entity
        entity_id = resolve_or_create_entity_for_ingestion(self.conn, "STM32F401", "chip")
        create_entity_alias(self.conn, entity_id, "F401")
        resolved = resolve_entity(self.conn, "F401")
        self.assertEqual(resolved, entity_id)

    # --- Test 9: bidirectional retrieval --------------------------------------

    def test_9_bidirectional_retrieval(self):
        from pralay.memory.facts import ExtractedFact
        self.graph.add_fact(ExtractedFact(subject_name="user", subject_type="person",
                                           predicate="uses", object_name="VS Code", object_type="tool"))

        from_subject = self.graph.get_facts_about("user")
        self.assertTrue(any(f["predicate"] == "uses" and f["object"] == "VS Code" for f in from_subject))

        from_object = self.graph.get_facts_about("VS Code")
        self.assertTrue(any(f["predicate"] == "uses" and f["subject"] == "user" for f in from_object))

    # --- Test 10: hot/cold transcript recovery --------------------------------

    def test_10_cold_transcript_is_recoverable(self):
        import pralay.config.settings as settings
        from pralay.sessions.transcripts import append_to_transcript, load_transcript, load_cold_transcript, load_session_transcript

        session_id = "cold-session-test"
        message_id = "cold-msg-1"
        append_to_transcript(session_id, message_id, "user", "hello from hot storage")

        hot_path = settings.SESSIONS_HOT_DIR / f"{session_id}.jsonl"
        self.assertTrue(hot_path.exists())

        import gzip
        cold_path = settings.SESSIONS_COLD_DIR / f"{session_id}.jsonl.gz"
        with open(hot_path, "rb") as f_in, gzip.open(cold_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        hot_path.unlink()

        self.assertEqual(load_transcript(session_id), [])
        cold_turns = load_cold_transcript(session_id)
        self.assertEqual(len(cold_turns), 1)
        self.assertEqual(cold_turns[0]["id"], message_id)

        recovered = load_session_transcript(session_id)
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["content"], "hello from hot storage")

    # --- Test 11: failed extraction retry --------------------------------------

    def test_11_extraction_retry_then_permanent_failure(self):
        from pralay.config.settings import MAX_EXTRACTION_RETRIES
        from pralay.sessions.manager import start_session, record_extraction_attempt, get_retry_count

        session_id = start_session(self.conn)
        for _ in range(MAX_EXTRACTION_RETRIES):
            record_extraction_attempt(self.conn, session_id, "retryable_failed", error="simulated transient error")

        retry_count = get_retry_count(self.conn, session_id)
        self.assertEqual(retry_count, MAX_EXTRACTION_RETRIES)

        record_extraction_attempt(self.conn, session_id, "permanently_failed", error="giving up")
        row = self.conn.execute("SELECT extraction_status FROM sessions WHERE id=?", (session_id,)).fetchone()
        self.assertEqual(row["extraction_status"], "permanently_failed")

    # --- Test 12: context compiler read-only guarantee --------------------------

    def test_12_context_compiler_is_read_only(self):
        from pralay.context.compiler import ContextCompiler
        from pralay.sessions.manager import start_session
        from pralay.memory.database import get_version

        session_id = start_session(self.conn)
        version_before = get_version(self.conn)
        entity_count_before = self.conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
        fact_count_before = self.conn.execute("SELECT COUNT(*) AS n FROM facts").fetchone()["n"]

        compiler = ContextCompiler(self.graph)
        compiler.build("Tell me about Quantum Computing and STM32F401", session_id)

        version_after = get_version(self.conn)
        entity_count_after = self.conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
        fact_count_after = self.conn.execute("SELECT COUNT(*) AS n FROM facts").fetchone()["n"]

        self.assertEqual(version_before, version_after)
        self.assertEqual(entity_count_before, entity_count_after)
        self.assertEqual(fact_count_before, fact_count_after)


if __name__ == "__main__":
    unittest.main()
