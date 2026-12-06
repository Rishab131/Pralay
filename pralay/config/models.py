"""
Model configuration - the ONLY file that should need editing when the
OpenRouter free-model lineup rotates (spec #20: model routing abstracted
from the rest of the app; #21: never hardcode a paid model).

Every list ends with "openrouter/free" (OpenRouter's own free-catalog
auto-router) as a last-resort catch-all so the app keeps working even if
every named model below has been pulled. Re-check
https://openrouter.ai/collections/free-models periodically.
"""

MODEL_TIERS = {
    "general": [
        "google/gemma-4-26b-a4b-it:free",
        "openai/gpt-oss-20b:free",
        "openrouter/free",
    ],
    "coding": [
        "qwen/qwen3-coder:free",
        "openai/gpt-oss-120b:free",
        "openrouter/free",
    ],
    "reasoning": [
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "qwen/qwen3-coder:free",
        "openrouter/free",
    ],
    "extraction": [
        "openai/gpt-oss-20b:free",
        "google/gemma-4-26b-a4b-it:free",
        "openrouter/free",
    ],
    "classification": [
        # used only as a last-resort fallback when local category routing
        # (routing/category_router.py) can't resolve ambiguity - spec #15
        "google/gemma-4-26b-a4b-it:free",
        "openrouter/free",
    ],
}

TASK_TYPE_TO_TIER = {
    "coding": "coding",
    "reasoning": "reasoning",
    "extraction": "extraction",
    "classification": "classification",
    "general": "general",
}
