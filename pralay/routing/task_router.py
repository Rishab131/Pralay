"""
Task-type classification, feeding models.router.ModelRouter.generate(task_type=...).
Same cheap heuristic-first philosophy as category routing - swap for a
smarter classifier later if the heuristic starts misrouting noticeably.
"""

REASONING_KEYWORDS = [
    "debug", "explain why", "design", "architecture", "prove", "analyze",
    "compare", "refactor", "optimize", "algorithm",
]
CODING_KEYWORDS = [
    "code", "function", "class", "bug", "compile", "syntax", "script", "implement",
]
MAX_SIMPLE_PROMPT_CHARS = 200


def classify_task(user_message: str) -> str:
    text = user_message.lower()
    if any(kw in text for kw in CODING_KEYWORDS):
        return "coding"
    if any(kw in text for kw in REASONING_KEYWORDS):
        return "reasoning"
    if len(user_message) <= MAX_SIMPLE_PROMPT_CHARS:
        return "general"
    return "reasoning"
