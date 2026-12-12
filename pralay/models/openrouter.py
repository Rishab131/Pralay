import json
import urllib.request
import urllib.error

from pralay.config.settings import OPENROUTER_API_KEY, OPENROUTER_BASE_URL
from pralay.models.base import BaseModelProvider, ChatResult


class OpenRouterError(Exception):
    pass


class ChatCompletionsProvider(BaseModelProvider):
    def __init__(self, base_url: str, api_key: str = ""):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = {"Content-Type": "application/json"}
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"

    def _post(self, payload: dict) -> dict:
        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=self.headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise OpenRouterError(f"HTTP {e.code} from model endpoint: {body}") from e
        except urllib.error.URLError as e:
            raise OpenRouterError(f"Network error reaching model endpoint: {e}") from e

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


class OpenRouterProvider(ChatCompletionsProvider):
    def __init__(self, api_key: str = OPENROUTER_API_KEY):
        if not api_key:
            raise OpenRouterError("Set OPENROUTER_API_KEY before running live chat.")
        super().__init__(OPENROUTER_BASE_URL, api_key)
        self.headers.update({"HTTP-Referer": "https://local.chatbot", "X-Title": "personal-terminal-chatbot-v2"})
