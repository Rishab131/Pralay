import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock


class ReleaseTests(unittest.TestCase):
    def test_only_clear_assent_confirms(self):
        from pralay.extraction.confirmation import is_unqualified_confirmation
        for text in ("Is that correct?", "Yes?", 'She said "yes".', "Yes, but only sometimes."):
            with self.subTest(text=text):
                self.assertFalse(is_unqualified_confirmation(text))
        self.assertTrue(is_unqualified_confirmation("Yes, that's correct."))

    def test_model_attribution_verified_against_batch(self):
        from pralay.extraction.llm_extractor import extract_session_facts
        proposed = dict(message_id="a", source_text="I guess Redis", source_role="user",
                        session_id="wrong", source_type="document")
        invalid = [dict(proposed, message_id="missing"), dict(proposed, source_text="SQLite"),
                   dict(proposed, source_text=""), {}, None]
        router = Mock()
        router.generate.return_value = SimpleNamespace(
            content=json.dumps({"facts": [proposed, *invalid]}), model_used="offline")
        result = extract_session_facts([dict(id="a", role="assistant", content="I guess Redis.")],
                                       "actual", router)
        self.assertEqual(result["facts"], [dict(proposed, source_role="assistant",
                                               session_id="actual", source_type="llm_extraction")])
