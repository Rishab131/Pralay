"""Abstract interface so the rest of the app never depends on a specific provider."""

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ChatResult:
    model_used: str
    content: str
    raw: dict
    # V2.2 Part 18: optional - only populated when the provider's response
    # includes usage info. Never required; callers must tolerate None.
    input_tokens: int | None = None
    output_tokens: int | None = None


class BaseModelProvider(ABC):
    @abstractmethod
    def complete(self, model: str, messages: list[dict], **kwargs) -> ChatResult:
        ...

    @abstractmethod
    def complete_with_fallback(self, model_ids: list[str], messages: list[dict], **kwargs) -> ChatResult:
        ...
