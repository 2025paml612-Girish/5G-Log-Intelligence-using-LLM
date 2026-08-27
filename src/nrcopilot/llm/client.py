"""The client the rest of the application talks to.

It owns three things the providers deliberately do not:

* **Failover.** A hosted provider that errors falls back to the deterministic
  renderer rather than failing the request. A troubleshooting tool that returns
  nothing because a third-party API had a bad minute is not a troubleshooting
  tool.
* **Grounding verification.** Every generated answer is checked against the
  evidence it was given: does it cite indices that exist, does it quote spec
  references that were supplied, does it contain numbers that appear nowhere in
  the evidence. A fluent answer that invents a counter value is the single most
  damaging failure mode this system has, so it is measured rather than assumed.
* **Release safety.** A final check that the answer does not recommend a
  feature the selected release cannot support.

When verification fails the answer is not silently shipped: the response is
marked ungrounded, and the orchestrator falls back to the deterministic
rendering, which cannot hallucinate because it only reformats structured data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from nrcopilot.cem.model import RCAResult
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.llm.base import LLMProvider, LLMResponse, ProviderUnavailable
from nrcopilot.llm.prompts import (
    FOLLOW_UP_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_analysis_prompt,
    build_followup_prompt,
)
from nrcopilot.llm.providers import DeterministicProvider, get_provider

log = get_logger(__name__)

_CITATION = re.compile(r"\[(\d{1,3})\]")
#: Any 3GPP specification number, not only the NR access-stratum ones — the rule
#: engine legitimately cites TS 33.501 for security and TS 23.501 for the system
#: architecture, and a checker that does not know that flags a correct citation
#: as a hallucination.
_SPEC_REF = re.compile(r"TS\s*([0-9]{2}\.[0-9]{3})(?:\s*§\s*([0-9]+(?:\.[0-9]+)*))?")

#: Numbers that look like measurements: signed decimals with a unit, or bare
#: decimals. Ordinals, confidence percentages and list numbering are excluded by
#: requiring a decimal point or an explicit unit.
_MEASUREMENT = re.compile(
    r"(-?\d+\.\d+)\s*(dBm|dB|%|ms|s|MHz|kHz)?|(-?\d+)\s*(dBm|dB|ms|MHz|kHz)"
)

#: Spans that contain digits which are *identifiers*, not measurements. Left in
#: place the measurement scan reads "§5.3.10.3" as the value 10.3 and reports a
#: correct spec citation as an invented reading — a false positive that would
#: send every well-cited answer down the ungrounded path.
_NOT_A_MEASUREMENT = re.compile(
    r"TS\s*[0-9]{2}\.[0-9]{3}(?:\s*§\s*[0-9]+(?:\.[0-9]+)*)?"   # TS 38.331 §5.3.10.3
    r"|§\s*[0-9]+(?:\.[0-9]+)*"                                  # a bare clause
    r"|\[\d{1,3}\]"                                              # evidence citation
    r"|\bT3[0-9]{2}\b|\bN3[0-9]{2}\b"                            # timers and counters
    r"|\bRel-1[5-9]\b"                                           # release labels
    r"|^\s*\d+\.\s"                                              # markdown list numbering
)


def _measurable_text(answer: str) -> str:
    """Blank out identifier-shaped digits so only real readings are checked."""
    return _NOT_A_MEASUREMENT.sub(" ", answer)


@dataclass(slots=True)
class GroundingReport:
    """Whether a generated answer stayed inside its evidence."""

    grounded: bool = True
    invalid_citations: list[int] = field(default_factory=list)
    unsupported_specs: list[str] = field(default_factory=list)
    unsupported_numbers: list[str] = field(default_factory=list)
    release_violations: list[str] = field(default_factory=list)
    n_citations: int = 0

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        if self.invalid_citations:
            out.append(f"cites evidence that does not exist: {self.invalid_citations}")
        if self.unsupported_specs:
            out.append(f"cites specifications not supplied: {self.unsupported_specs}")
        if self.unsupported_numbers:
            out.append(f"states values not in the evidence: {self.unsupported_numbers}")
        if self.release_violations:
            out.append(f"recommends unavailable features: {self.release_violations}")
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "grounded": self.grounded,
            "n_citations": self.n_citations,
            "invalid_citations": self.invalid_citations,
            "unsupported_specs": self.unsupported_specs,
            "unsupported_numbers": self.unsupported_numbers,
            "release_violations": self.release_violations,
            "reasons": self.reasons,
        }


def verify_grounding(
    answer: str,
    result: RCAResult,
    *,
    context: str = "",
    release_warnings: list[str] | None = None,
) -> GroundingReport:
    """Check a generated answer against the evidence it was given."""
    report = GroundingReport()

    # -- citations --------------------------------------------------------
    valid_indices = {e.index for e in result.evidence}
    cited = [int(m) for m in _CITATION.findall(answer)]
    report.n_citations = len(cited)
    report.invalid_citations = sorted({c for c in cited if c not in valid_indices})

    # -- specification references ----------------------------------------
    allowed_specs = {
        m.group(1) for ref in result.spec_refs for m in [_SPEC_REF.search(ref)] if m
    }
    allowed_specs |= {m.group(1) for m in _SPEC_REF.finditer(context)}
    for match in _SPEC_REF.finditer(answer):
        if match.group(1) not in allowed_specs:
            report.unsupported_specs.append(match.group(0))
    report.unsupported_specs = sorted(set(report.unsupported_specs))

    # -- measurements -----------------------------------------------------
    # Everything the answer is allowed to quote: the evidence text, the
    # findings, the layer metrics and the supplied spec context.
    haystack_parts = [context]
    haystack_parts += [e.detail for e in result.evidence]
    haystack_parts += [f"{f.title} {f.description}" for f in result.findings]
    haystack_parts += [str(f.metric_value) for f in result.findings if f.metric_value is not None]
    haystack_parts += [str(f.threshold) for f in result.findings if f.threshold is not None]
    for status in result.layer_status:
        haystack_parts += [str(v) for v in status.key_metrics.values()]
    if result.correlation:
        haystack_parts.append(result.correlation.narrative)
    haystack = " ".join(haystack_parts)

    for match in _MEASUREMENT.finditer(_measurable_text(answer)):
        number = match.group(1) or match.group(3)
        if not number:
            continue
        # A value is supported if it appears in the evidence, exactly or rounded.
        try:
            value = float(number)
        except ValueError:
            continue
        candidates = {number, f"{value:.1f}", f"{value:.2f}", str(int(value)) if value.is_integer() else number}
        if not any(c in haystack for c in candidates):
            report.unsupported_numbers.append(match.group(0).strip())
    report.unsupported_numbers = sorted(set(report.unsupported_numbers))[:8]

    # -- release safety ---------------------------------------------------
    lowered = answer.lower()
    for warning in release_warnings or []:
        capability = warning.split(" is introduced")[0].strip().lower()
        if not capability or capability not in lowered:
            continue
        # Mentioning it is fine ("this would need Rel-16"); recommending it is not.
        recommending = re.search(
            rf"(enable|configure|switch to|turn on|use|deploy|activate)\b[^.]{{0,60}}"
            rf"{re.escape(capability)}",
            lowered,
        )
        if recommending:
            report.release_violations.append(capability)

    report.grounded = not (
        report.invalid_citations
        or report.unsupported_specs
        or report.unsupported_numbers
        or report.release_violations
    )
    return report


class LLMClient:
    """Generates the narrative for an analysis, with failover and verification."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or get_config()
        self.provider: LLMProvider = get_provider(self.cfg.llm)
        self.fallback = DeterministicProvider(self.cfg.llm)

    @property
    def provider_name(self) -> str:
        return self.provider.name

    def describe(self) -> dict[str, Any]:
        return {
            "configured": self.cfg.llm.provider,
            "active": self.provider.name,
            "model": self.cfg.llm.model
            if self.provider.name == "deterministic"
            else getattr(self.cfg.llm, f"{self.provider.name}_model", self.cfg.llm.model),
            "available_providers": sorted(
                name for name in ("deterministic", "openai", "anthropic", "huggingface")
            ),
        }

    # -- generation -------------------------------------------------------
    def explain(
        self,
        result: RCAResult,
        *,
        context: str = "",
        release_warnings: list[str] | None = None,
        model_prediction: dict[str, Any] | None = None,
    ) -> tuple[LLMResponse, GroundingReport]:
        """Produce the narrative explanation for a completed analysis."""
        prompt = build_analysis_prompt(
            result,
            context=context,
            release_warnings=release_warnings,
            model_prediction=model_prediction,
        )

        response = self._complete(
            SYSTEM_PROMPT,
            prompt,
            result=result,
            context=context,
            release_warnings=release_warnings,
        )

        grounding = verify_grounding(
            response.text, result, context=context, release_warnings=release_warnings
        )
        if not grounding.grounded and response.provider != "deterministic":
            log.warning(
                "generated answer failed grounding, falling back to the "
                "deterministic renderer",
                extra={"reasons": grounding.reasons},
            )
            response = self.fallback.complete(
                SYSTEM_PROMPT,
                prompt,
                result=result,
                context=context,
                release_warnings=release_warnings,
            )
            response.metadata["fallback_reason"] = "; ".join(grounding.reasons)
            grounding = verify_grounding(
                response.text, result, context=context, release_warnings=release_warnings
            )

        response.grounded = grounding.grounded
        return response, grounding

    def follow_up(
        self,
        question: str,
        result: RCAResult,
        *,
        context: str = "",
        previous_answer: str = "",
    ) -> LLMResponse:
        """Answer a follow-up question about an existing analysis."""
        prompt = build_followup_prompt(
            question, result, context=context, previous_answer=previous_answer
        )
        return self._complete(
            FOLLOW_UP_SYSTEM_PROMPT, prompt, result=result, context=context
        )

    # -- internals --------------------------------------------------------
    def _complete(self, system: str, user: str, **kwargs: Any) -> LLMResponse:
        try:
            response = self.provider.complete(system, user, **kwargs)
            if response.ok:
                return response
            log.warning(
                "provider %s returned an empty answer, falling back", self.provider.name
            )
        except ProviderUnavailable as exc:
            log.warning("provider %s unavailable (%s), falling back", self.provider.name, exc)
        except Exception as exc:  # noqa: BLE001 - never fail the request on the LLM
            log.warning("provider %s raised (%s), falling back", self.provider.name, exc)

        response = self.fallback.complete(system, user, **kwargs)
        response.metadata["fallback_from"] = self.provider.name
        return response
