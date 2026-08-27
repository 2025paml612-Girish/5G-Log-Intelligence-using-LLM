"""Provider-agnostic LLM interface.

The copilot must work with **no API key, no network and no downloaded model**,
because that is how a reviewer first runs it and how it runs in CI. So the
default provider is deterministic: it composes the answer from the rule engine,
the correlation chain and the retrieved spec text using templates.

That is not a degraded mode dressed up as a feature. The evidence, the root
cause, the layer attribution and the spec citations all come from the
deterministic pipeline regardless of provider — the LLM's contribution is
*narration*, turning a structured diagnosis into readable prose and answering
free-form follow-up questions. Keeping the reasoning outside the model is what
makes the answers reproducible and auditable, and it means switching providers
changes the writing, never the diagnosis.

Every provider therefore receives the same grounded context and is held to the
same contract: cite the evidence you were given, and say when you do not know.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any

from nrcopilot.common.config import LLMConfig
from nrcopilot.common.logging import get_logger

log = get_logger(__name__)


@dataclass(slots=True)
class LLMResponse:
    """What a provider returns, plus what it cost and whether it was grounded."""

    text: str
    provider: str
    model: str
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    grounded: bool = True
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.text.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "latency_ms": round(self.latency_ms, 2),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "grounded": self.grounded,
            "error": self.error,
        }


class LLMProvider(abc.ABC):
    """The one method every provider implements."""

    name: str = "base"

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg

    @abc.abstractmethod
    def complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        """Return a completion for the given system and user prompt."""

    def available(self) -> bool:
        """Whether this provider can actually be used right now."""
        return True

    def describe(self) -> dict[str, Any]:
        return {"provider": self.name, "available": self.available()}


class ProviderUnavailable(RuntimeError):
    """Raised when a configured provider cannot be reached or authenticated."""
