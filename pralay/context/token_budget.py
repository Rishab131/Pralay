"""Rough char/4 token estimate - good enough for local budgeting without a tokenizer dependency."""

CHARS_PER_TOKEN_ESTIMATE = 4


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN_ESTIMATE


class TokenBudget:
    def __init__(self, total: int):
        self.total = total
        self.used = 0

    def remaining(self) -> int:
        return max(0, self.total - self.used)

    def try_add(self, text: str) -> bool:
        """Returns True and commits the cost if it fits; False (no-op) if it doesn't."""
        cost = estimate_tokens(text)
        if cost > self.remaining():
            return False
        self.used += cost
        return True
