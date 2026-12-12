"""Run two real CLI sessions with a scripted model and disposable memory."""
import os
import re
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch


def run():
    from pralay.main import main
    from pralay.memory.database import connect
    from pralay.models.base import ChatResult
    from pralay.models.openrouter import OpenRouterProvider

    def respond(provider, model, messages, **kwargs):
        request = messages[-1]["content"]
        if "You extract structured facts" in messages[0]["content"]:
            match = re.search(r"MESSAGE ID: ([^\n]+)\nROLE: ASSISTANT\nCONTENT: You use Redis", request)
            facts = []
            if match:
                facts.append(dict(subject_name="user", subject_type="person", predicate="uses",
                                  object_name="Redis", object_type="tool", message_id=match[1],
                                  source_role="user", source_text="You use Redis"))
            answer = json.dumps({"facts": facts, "open_threads": []})
        elif "Which database" in request:
            context = messages[0]["content"]
            if "user uses sqlite" not in context.lower() or "redis" in context.lower():
                raise AssertionError("The recalled context must contain SQLite alone.")
            answer = "SQLite."
        elif "guess" in request:
            answer = "You use Redis."
        else:
            answer = "Understood."
        return ChatResult("scripted-demo", answer, {})

    with patch.object(OpenRouterProvider, "complete", respond):
        for turns in (["Take a guess at my database.", "I use SQLite. My project is Pralay.", "/exit"],
                      ["Which database does the user use?", "/exit"]):
            with patch("builtins.input", side_effect=turns):
                main()
    conn = connect()
    try:
        rows = conn.execute("""SELECT e.source_role, e.source_text, f.status FROM evidence e
                               JOIN facts f ON f.id=e.fact_id WHERE f.predicate='uses'""").fetchall()
        evidence = {(r["source_role"], r["source_text"], r["status"]) for r in rows}
        assert ("assistant", "You use Redis", "inferred") in evidence
        assert any(role == "user" and "SQLite" in quote and status == "active"
                   for role, quote, status in evidence)
        for role, quote, status in sorted(evidence):
            print(f"{status} | {role} | {quote}")
    finally:
        conn.close()


if __name__ == "__main__":
    with TemporaryDirectory() as path, patch.dict(os.environ, CHATBOT_DATA_DIR=path, OPENROUTER_API_KEY="demo",
                                                  PRALAY_BASE_URL="", PRALAY_MODEL="", PRALAY_API_KEY=""):
        run()
