import json
import urllib.request
import urllib.error

from pralay.config.settings import OPENROUTER_API_KEY, OPENROUTER_BASE_URL
from pralay.models.base import BaseModelProvider, ChatResult


class OpenRouterError(Exception):
    pass


class OpenRouterProvider(BaseModelProvider):
    def __init__(self, api_key: str = OPENROUTER_API_KEY):
        if not api_key:
            raise OpenRouterError(
                "No OPENROUTER_API_KEY set. Export it in your shell env before running."
            )
        self.api_key = api_key

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            url=f"{OPENROUTER_BASE_URL}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://local.chatbot",
                "X-Title": "personal-terminal-chatbot-v2",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise OpenRouterError(f"HTTP {e.code} from OpenRouter: {body}") from e
        except urllib.error.URLError as e:
            raise OpenRouterError(f"Network error reaching OpenRouter: {e}") from e

    def complete(self, model: str, messages: list[dict], **kwargs) -> ChatResult:
        payload = {"model": model, "messages": messages, **kwargs}
        data = self._post(payload)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise OpenRouterError(f"Unexpected response shape: {data}") from e
        usage = data.get("usage") or {}
        result = ChatResult(model_used=data.get("model", model), content=content, raw=data)
        result.input_tokens = usage.get("prompt_tokens")
        result.output_tokens = usage.get("completion_tokens")
        return result

    def complete_with_fallback(self, model_ids: list[str], messages: list[dict],
                                on_attempt=None, **kwargs) -> ChatResult:
        """V2.2 Part 18: fallback across a model chain can make several real
        provider requests for one logical call. `on_attempt`, if given, is
        invoked after EVERY attempt (both failures and the final success)
        as on_attempt(model_id, attempt_number, success, error, result) -
        this is how models/router.py records each actual attempt separately
        rather than only the outcome of the logical request as a whole."""
        last_err = None
        for attempt_number, model_id in enumerate(model_ids, start=1):
            try:
                result = self.complete(model_id, messages, **kwargs)
            except OpenRouterError as e:
                last_err = e
                if on_attempt:
                    on_attempt(model_id, attempt_number, False, str(e), None)
                continue
            if on_attempt:
                on_attempt(model_id, attempt_number, True, None, result)
            return result
        raise OpenRouterError(f"All models in fallback list failed. Last error: {last_err}")
