"""
ModelRouter - the app calls model_router.generate(task_type=..., messages=...)
and never touches model IDs or providers directly (spec Part 24).

V2.1 change (spec Part 23): generate() accepts is_background, and - when
given a DB connection - checks/records against the local usage tracker so
background extraction can never starve normal chat out of the free daily
quota. conn is optional so ModelRouter still works standalone (e.g. in
tests) without a DB.

V2.2 change (spec Part 18): every actual provider attempt is now recorded
separately (not just the logical request's final outcome), sharing one
`request_id` per generate() call - so a request that falls back through 2
models produces 2 rows in api_usage, not 1.
"""

import os
from urllib.parse import urlsplit

import sqlite3
import uuid

from pralay.config.models import MODEL_TIERS, TASK_TYPE_TO_TIER
from pralay.models.base import ChatResult
from pralay.models.openrouter import ChatCompletionsProvider, OpenRouterProvider, OpenRouterError
from pralay.models.usage_tracker import record_usage, check_background_budget, BackgroundBudgetExceeded


class ModelRouter:
    def __init__(self, provider: ChatCompletionsProvider | None = None, conn: sqlite3.Connection | None = None):
        self.custom_model = None
        if provider is None:
            url = os.getenv("PRALAY_BASE_URL", "").strip()
            model = os.getenv("PRALAY_MODEL", "").strip()
            key = os.getenv("PRALAY_API_KEY", "").strip()
            if url or model or key:
                if not url or not model:
                    raise OpenRouterError("Set both PRALAY_BASE_URL and PRALAY_MODEL for a custom endpoint.")
                try:
                    address = urlsplit(url)
                    valid = (address.scheme in ("http", "https") and address.hostname
                             and address.username is None and not address.query and not address.fragment)
                    address.port  # validates the optional port
                except ValueError:
                    valid = False
                if not valid:
                    raise OpenRouterError("PRALAY_BASE_URL must be an HTTP(S) API base URL.")
                provider = ChatCompletionsProvider(url, key)
                self.custom_model = model
            else:
                provider = OpenRouterProvider()
        self.provider = provider
        self.conn = conn

    def generate(self, task_type: str, messages: list[dict], is_background: bool = False, **kwargs) -> ChatResult:
        if is_background and self.conn is not None:
            check_background_budget(self.conn)  # raises BackgroundBudgetExceeded if over quota

        tier = TASK_TYPE_TO_TIER.get(task_type, "general")
        model_chain = [self.custom_model] if self.custom_model else MODEL_TIERS.get(tier, MODEL_TIERS["general"])
        request_id = str(uuid.uuid4())

        def on_attempt(model_id, attempt_number, success, error, result):
            if self.conn is None:
                return
            record_usage(
                self.conn, model=model_id, task_type=task_type, is_background=is_background,
                success=success, request_id=request_id, attempt_number=attempt_number,
                failure_reason=error,
                input_tokens=getattr(result, "input_tokens", None) if result else None,
                output_tokens=getattr(result, "output_tokens", None) if result else None,
            )

        return self.provider.complete_with_fallback(model_chain, messages, on_attempt=on_attempt, **kwargs)
