"""LLM providers: deterministic (default), OpenAI, Anthropic, Hugging Face.

The deterministic provider is first in this file because it is the one that
matters most. It produces the full structured answer — root cause, causal chain,
discriminating observation, actions, citations — with no model at all, by
rendering the analysis the pipeline already computed.

That makes the whole system runnable, testable and reproducible offline, and it
sets the floor for the hosted providers: if a hosted model cannot beat a
template, it is not earning its latency. It also means a provider outage
degrades the prose, never the diagnosis.
"""

from __future__ import annotations

import os
import re
from time import perf_counter
from typing import Any

from nrcopilot.cem.model import Layer, RCAResult, Severity
from nrcopilot.common.config import LLMConfig
from nrcopilot.common.logging import get_logger
from nrcopilot.llm.base import LLMProvider, LLMResponse, ProviderUnavailable

log = get_logger(__name__)


# ===========================================================================
# Deterministic
# ===========================================================================
class DeterministicProvider(LLMProvider):
    """Renders the analysis into prose with no model in the loop.

    It reads the structured sections out of the prompt that ``prompts.py``
    built, so it stays in step with what the hosted providers are asked for —
    and it can also be handed the ``RCAResult`` directly, which is the path the
    orchestrator uses.
    """

    name = "deterministic"

    def complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        start = perf_counter()
        result: RCAResult | None = kwargs.get("result")
        text = (
            self._render(result, kwargs.get("context", ""), kwargs.get("release_warnings"))
            if result is not None
            else self._render_from_prompt(user)
        )
        return LLMResponse(
            text=text,
            provider=self.name,
            model=self.cfg.model,
            latency_ms=(perf_counter() - start) * 1000.0,
            prompt_tokens=len(user) // 4,
            completion_tokens=len(text) // 4,
            grounded=True,
        )

    # -- rendering --------------------------------------------------------
    def _render(
        self,
        result: RCAResult,
        context: str = "",
        release_warnings: list[str] | None = None,
    ) -> str:
        parts: list[str] = []

        # -- Root cause ---------------------------------------------------
        origin = None
        if result.correlation:
            origin = Layer(result.correlation.origin_layer)
        raw_cause = (result.root_cause.value
                     if hasattr(result.root_cause, "value") else str(result.root_cause))
        cause_text = result.root_cause_text or raw_cause.replace("_", " ").lower()

        if raw_cause == "NONE":
            parts.append(
                "**Root cause**\n\n"
                "No fault was identified. The session completed its procedure and no "
                "rule fired above the reporting threshold."
            )
        else:
            # `_cause_text` may already name the origin layer. Appending it again
            # produces "…originated at the RLC layer. originating at the RLC
            # layer." — so only add it when it is genuinely missing.
            where = ""
            if origin and origin.value not in cause_text:
                where = f" This originated at the {origin.value} layer."
            severity = Severity(result.severity).value
            parts.append(
                f"**Root cause**\n\n{cause_text.rstrip('.')}.{where} "
                f"Confidence {result.confidence:.0%}, severity {severity}."
            )

        # -- What the logs show -------------------------------------------
        show: list[str] = []
        if result.correlation and result.correlation.narrative:
            show.append(result.correlation.narrative)

        cited = 0
        for finding in result.findings[:4]:
            refs = ""
            indices = [
                e.index for e in result.evidence
                if e.kind == "rule" and finding.rule_id in e.source
            ]
            if indices:
                refs = " " + " ".join(f"[{i}]" for i in indices[:2])
                cited += len(indices[:2])
            show.append(
                f"At {Layer(finding.layer).value}, {finding.description.rstrip('.')}.{refs}"
            )

        if not show:
            show.append(
                "The logs record the procedure without any rule-detectable anomaly."
            )
        parts.append("**What the logs show**\n\n" + " ".join(show))

        # -- Why this and not something else ------------------------------
        discriminator = self._discriminator(result)
        if discriminator:
            parts.append("**Why this and not something else**\n\n" + discriminator)

        # -- Recommended actions ------------------------------------------
        actions = list(result.recommended_actions)
        if release_warnings:
            actions = [a for a in actions if not self._blocked(a, release_warnings)]
        if actions:
            numbered = "\n".join(f"{i}. {a}" for i, a in enumerate(actions[:6], start=1))
            parts.append("**Recommended actions**\n\n" + numbered)

        # -- Specification references -------------------------------------
        refs = result.spec_refs or self._refs_from_context(context)
        if refs:
            parts.append(
                "**Specification references**\n\n"
                + "\n".join(f"- {ref}" for ref in dict.fromkeys(refs))
            )

        if release_warnings:
            parts.append(
                "**Release note**\n\n"
                + " ".join(w.capitalize() for w in release_warnings[:2])
            )

        return "\n\n".join(parts)

    def _discriminator(self, result: RCAResult) -> str:
        """State the observation that rules out the nearest alternative.

        This is the sentence that separates a diagnosis from a guess, so it is
        constructed from the actual discriminating metric rather than asserted.
        """
        # `use_enum_values=True` means these arrive as strings, but a caller
        # that built the result in Python may still hold the enum. Normalise.
        cause = result.root_cause.value if hasattr(result.root_cause, "value") else str(result.root_cause)
        metrics: dict[str, float] = {}
        for status in result.layer_status:
            for key, value in status.key_metrics.items():
                if isinstance(value, (int, float)):
                    metrics[key] = float(value)

        rsrp = metrics.get("rsrp_dbm_min")
        sinr = metrics.get("sinr_db_min")

        if cause == "PHY_INTERFERENCE" and rsrp is not None:
            return (
                f"BLER, CQI and SINR degrade under both weak coverage and "
                f"interference, so none of them separates the two. RSRP does: the "
                f"minimum here is {rsrp:.1f} dBm, which is healthy, so the wanted "
                f"signal is present and something else is on top of it "
                f"(TS 38.215 §5.1.1)."
            )
        if cause == "PHY_RADIO_DEGRADATION" and rsrp is not None:
            sinr_text = f" alongside SINR of {sinr:.1f} dB" if sinr is not None else ""
            return (
                f"RSRP falls to {rsrp:.1f} dBm{sinr_text}. Weak wanted power — not "
                f"interference on top of adequate power — is what distinguishes a "
                f"coverage limitation (TS 38.215 §5.1.1)."
            )
        if cause == "RACH_FAILURE":
            return (
                "PRACH is the first uplink transmission, so nothing above MAC can "
                "proceed until it succeeds. The RRC failure that follows is "
                "downstream of it, not a separate fault (TS 38.321 §5.1.4)."
            )
        if cause == "HANDOVER_FAILURE":
            return (
                "The random access failure occurred at the *target* cell during a "
                "reconfiguration with sync, which makes this a T304 handover "
                "failure. The fix belongs to the handover trigger or the target "
                "cell, not to the source cell's RACH configuration "
                "(TS 38.331 §5.3.5)."
            )
        if cause == "RRC_CONFIG_REJECT":
            return (
                "The lower layers were healthy throughout, so the reconfiguration "
                "arrived intact and was rejected on its content rather than lost "
                "to the radio — a configuration compatibility problem, not a radio "
                "one (TS 38.331 §5.3.5.8)."
            )
        if cause == "SDAP_QOS_MAPPING_ERROR":
            return (
                "Every layer from PHY to PDCP is nominal. When the radio is healthy "
                "and the service is still wrong, the fault is in the QoS flow to "
                "DRB mapping above it (TS 37.324 §5.1)."
            )
        if cause == "MAC_HARQ_FAILURE":
            return (
                "HARQ retransmission is expected behaviour at around 10 % first "
                "transmission BLER. What makes this a fault rather than normal "
                "operation is that the retransmissions did not converge before "
                "maxHARQ-Tx (TS 38.321 §5.4.2)."
            )
        if cause in {"RLC_RETX_EXHAUSTION", "RLC_REASSEMBLY_TIMEOUT"} and result.correlation:
            origin = Layer(result.correlation.origin_layer)
            if origin is Layer.RLC:
                return (
                    "The layers below RLC are healthy, so the retransmissions are "
                    "not radio-driven. That points at the poll/status loop rather "
                    "than the channel (TS 38.322 §5.3.2)."
                )
            return (
                f"RLC is retransmitting because {origin.value} is failing beneath "
                f"it. RLC is doing its job; the visible retransmissions are the "
                f"consequence, not the cause (TS 38.322 §5.3.2)."
            )
        if result.correlation and result.correlation.confidence < 0.5:
            return (
                "The evidence is consistent with more than one explanation. The "
                "ranking above reflects that; treat the leading cause as the "
                "starting hypothesis rather than a settled answer."
            )
        return ""

    @staticmethod
    def _blocked(action: str, warnings: list[str]) -> bool:
        """Drop a recommended action that the selected release cannot support."""
        lowered = action.lower()
        for warning in warnings:
            capability = warning.split(" is introduced")[0].strip().lower()
            if capability and capability in lowered:
                return True
        return False

    @staticmethod
    def _refs_from_context(context: str) -> list[str]:
        return list(dict.fromkeys(re.findall(r"TS 3[78]\.[0-9]{3}(?: §[0-9.]+)?", context)))

    def _render_from_prompt(self, user: str) -> str:
        """Fallback when only the prompt text is available.

        Used by tests and by any caller that goes through the generic
        ``complete`` interface without passing the structured result.
        """
        def section(name: str) -> str:
            match = re.search(rf"^{re.escape(name)}\n(.*?)(?=\n\n[A-Z][A-Z ']|\Z)",
                              user, re.DOTALL | re.MULTILINE)
            return match.group(1).strip() if match else ""

        verdict = section("ESTABLISHED DIAGNOSIS (do not overturn)")
        findings = section("RULE ENGINE FINDINGS")
        correlation = section("CROSS-LAYER CORRELATION")

        parts = ["**Root cause**\n"]
        cause = re.search(r"Root cause\s*:\s*(.+)", verdict)
        description = re.search(r"Description\s*:\s*(.+)", verdict)
        parts.append(
            (description.group(1) if description else
             (cause.group(1) if cause else "The analysis did not identify a cause."))
        )
        if correlation:
            parts.append("\n\n**What the logs show**\n\n" + correlation)
        if findings:
            parts.append("\n\n**Findings**\n\n" + findings)
        return "".join(parts)


# ===========================================================================
# Hosted providers
# ===========================================================================
class OpenAIProvider(LLMProvider):
    name = "openai"

    def available(self) -> bool:
        return bool(os.getenv("OPENAI_API_KEY"))

    def complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        if not self.available():
            raise ProviderUnavailable("OPENAI_API_KEY is not set")
        start = perf_counter()
        try:
            from openai import OpenAI  # noqa: PLC0415

            client = OpenAI(timeout=self.cfg.timeout_seconds)
            response = client.chat.completions.create(
                model=self.cfg.openai_model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=self.cfg.temperature,
                max_tokens=self.cfg.max_tokens,
            )
            usage = response.usage
            return LLMResponse(
                text=response.choices[0].message.content or "",
                provider=self.name,
                model=self.cfg.openai_model,
                latency_ms=(perf_counter() - start) * 1000.0,
                prompt_tokens=getattr(usage, "prompt_tokens", 0),
                completion_tokens=getattr(usage, "completion_tokens", 0),
            )
        except ImportError as exc:
            raise ProviderUnavailable("the openai package is not installed") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(f"OpenAI request failed: {exc}") from exc


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def available(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY"))

    def complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        if not self.available():
            raise ProviderUnavailable("ANTHROPIC_API_KEY is not set")
        start = perf_counter()
        try:
            import anthropic  # noqa: PLC0415

            client = anthropic.Anthropic(timeout=self.cfg.timeout_seconds)
            response = client.messages.create(
                model=self.cfg.anthropic_model,
                system=system,
                messages=[{"role": "user", "content": user}],
                temperature=self.cfg.temperature,
                max_tokens=self.cfg.max_tokens,
            )
            text = "".join(
                block.text for block in response.content if getattr(block, "type", "") == "text"
            )
            return LLMResponse(
                text=text,
                provider=self.name,
                model=self.cfg.anthropic_model,
                latency_ms=(perf_counter() - start) * 1000.0,
                prompt_tokens=response.usage.input_tokens,
                completion_tokens=response.usage.output_tokens,
            )
        except ImportError as exc:
            raise ProviderUnavailable("the anthropic package is not installed") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(f"Anthropic request failed: {exc}") from exc


class HuggingFaceProvider(LLMProvider):
    """Local open-weights inference, for an on-premises deployment.

    Operators frequently cannot send network logs to a hosted API — the logs
    contain topology and subscriber identifiers. This path keeps everything on
    the operator's own hardware.
    """

    name = "huggingface"
    _pipeline: Any = None

    def available(self) -> bool:
        try:
            import transformers  # noqa: F401, PLC0415
        except ImportError:
            return False
        return True

    def complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        if not self.available():
            raise ProviderUnavailable("the transformers package is not installed")
        start = perf_counter()
        try:
            if HuggingFaceProvider._pipeline is None:
                from transformers import pipeline  # noqa: PLC0415

                HuggingFaceProvider._pipeline = pipeline(
                    "text-generation", model=self.cfg.huggingface_model
                )
            generator = HuggingFaceProvider._pipeline
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ]
            output = generator(
                messages,
                max_new_tokens=self.cfg.max_tokens,
                temperature=max(self.cfg.temperature, 0.01),
                do_sample=self.cfg.temperature > 0,
            )
            generated = output[0]["generated_text"]
            text = generated[-1]["content"] if isinstance(generated, list) else str(generated)
            return LLMResponse(
                text=text,
                provider=self.name,
                model=self.cfg.huggingface_model,
                latency_ms=(perf_counter() - start) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(f"local inference failed: {exc}") from exc


PROVIDERS: dict[str, type[LLMProvider]] = {
    "deterministic": DeterministicProvider,
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "huggingface": HuggingFaceProvider,
}


def get_provider(cfg: LLMConfig) -> LLMProvider:
    """Build the configured provider, falling back to deterministic.

    The fallback is silent-but-logged by design: an operator who set a provider
    and lost their key should still get a diagnosis, and the response object
    records which provider actually answered so nothing is misrepresented.
    """
    name = (cfg.provider or "deterministic").lower()
    factory = PROVIDERS.get(name)
    if factory is None:
        log.warning("unknown LLM provider %r, using deterministic", name)
        return DeterministicProvider(cfg)

    provider = factory(cfg)
    if not provider.available() and name != "deterministic":
        log.warning(
            "provider %r is configured but unavailable; using the deterministic "
            "renderer instead — the diagnosis is unaffected, only the prose",
            name,
        )
        return DeterministicProvider(cfg)
    return provider
