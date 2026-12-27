import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch


class EndpointTests(unittest.TestCase):
    def test_chat_and_extraction_over_http(self):
        from pralay.models.router import ModelRouter
        from pralay.extraction.llm_extractor import extract_session_facts

        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("Authorization"), body["model"]))
                content = '{"facts":[]}' if "extract structured facts" in body["messages"][0]["content"] else "hi"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for key in ("", "synthetic-custom-token"):
                    with patch.dict(os.environ, PRALAY_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1/",
                                    PRALAY_MODEL="example", PRALAY_API_KEY=key,
                                    OPENROUTER_API_KEY="synthetic-openrouter-token"):
                        router = ModelRouter()
                        self.assertEqual(router.generate("general", [{"role":"user","content":"hi"}]).content, "hi")
                        self.assertEqual(extract_session_facts([], router=router)["facts"], [])
                        expected = ("/v1/chat/completions", f"Bearer {key}" if key else None, "example")
                        self.assertEqual(received[-2:], [expected, expected])
            finally:
                server.shutdown()
                thread.join()

    def test_missing_model_fails_at_startup(self):
        from pralay.models.router import ModelRouter, OpenRouterError
        with patch.dict(os.environ, PRALAY_BASE_URL="http://localhost/v1", PRALAY_MODEL=""):
            with self.assertRaisesRegex(OpenRouterError, "PRALAY_MODEL"):
                ModelRouter()
