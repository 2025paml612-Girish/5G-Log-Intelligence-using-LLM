"""Pluggable LLM layer with a deterministic, offline-capable default."""

from nrcopilot.llm.base import LLMProvider, LLMResponse, ProviderUnavailable
from nrcopilot.llm.client import GroundingReport, LLMClient, verify_grounding
from nrcopilot.llm.prompts import (
    FOLLOW_UP_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_analysis_prompt,
    build_followup_prompt,
)
from nrcopilot.llm.providers import (
    PROVIDERS,
    AnthropicProvider,
    DeterministicProvider,
    HuggingFaceProvider,
    OpenAIProvider,
    get_provider,
)

__all__ = [
    "FOLLOW_UP_SYSTEM_PROMPT",
    "PROVIDERS",
    "SYSTEM_PROMPT",
    "AnthropicProvider",
    "DeterministicProvider",
    "GroundingReport",
    "HuggingFaceProvider",
    "LLMClient",
    "LLMProvider",
    "LLMResponse",
    "OpenAIProvider",
    "ProviderUnavailable",
    "build_analysis_prompt",
    "build_followup_prompt",
    "get_provider",
    "verify_grounding",
]
