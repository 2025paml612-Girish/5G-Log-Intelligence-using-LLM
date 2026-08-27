"""Prompt construction for the troubleshooting copilot.

Two design rules drive everything in this file.

**1. The model narrates; it does not diagnose.** The root cause, the origin
layer, the evidence and the spec citations are all decided by the deterministic
pipeline before the model is called. The prompt hands the model a finished
diagnosis and asks it to explain that diagnosis clearly. A model asked to
*derive* the cause from raw logs would produce a fluent answer with no
reproducibility and no audit trail — which in an operations context is worse
than a terse correct one.

**2. The release constraint is stated, not implied.** The retrieval layer
already filters and flags release-inapplicable material; the prompt repeats the
constraint in plain language because a model that sees a Release 18 feature in
its context will happily recommend it on a Release 15 network unless told not
to. That specific failure — recommending two-step RACH to an operator who
cannot enable it — is the one the design brief calls out, so it is guarded in
the retrieval layer, in the context labelling and again here.
"""

from __future__ import annotations

from typing import Any

from nrcopilot.cem.model import Layer, RCAResult, Severity
from nrcopilot.cem.releases import Release, info

SYSTEM_PROMPT = """\
You are a 5G NR troubleshooting copilot working alongside a radio network \
engineer. You explain diagnoses that have already been produced by a \
deterministic analysis pipeline: a protocol parser, a telecom rule engine, a \
cross-layer correlation engine and a release-aware 3GPP retrieval layer.

Your job is to explain, not to decide. The root cause, the origin layer and the \
evidence have been established before you were called. Do not overturn them, \
do not introduce a cause that is not in the analysis, and do not invent log \
lines, counters, parameter values or specification clauses.

How to write:
- Lead with the answer. The engineer wants the cause in the first sentence.
- Cite evidence by its bracketed index, like [1] or [3], exactly as supplied.
- Cite specifications only by the references given to you.
- Explain the causal chain across layers: what broke first, and how it \
propagated upward.
- Recommend actions that are concrete and checkable, not generic advice.
- State uncertainty plainly. "The logs do not show X" is a useful sentence; \
inventing X is not.

Hard constraints:
- Never recommend a feature that the stated 3GPP release does not support. \
Context passages marked NOT AVAILABLE describe later releases; you may mention \
that an upgrade would enable them, but never present them as an available fix.
- Never state a numeric measurement that does not appear in the evidence.
- If the evidence is insufficient for a confident answer, say what additional \
log or counter would settle it.

Write in clear technical prose. Use the engineer's vocabulary. Be brief."""


FOLLOW_UP_SYSTEM_PROMPT = """\
You are a 5G NR troubleshooting copilot answering a follow-up question about an \
analysis you have already presented.

Answer only from the analysis and the specification passages provided. If the \
question asks about something the logs do not cover, say so directly and name \
what would be needed to answer it. Do not speculate beyond the evidence, and \
never recommend a feature the stated release does not support.

Be brief and direct."""


def _layer_strip_text(result: RCAResult) -> str:
    parts = []
    for status in result.layer_status:
        layer = Layer(status.layer).value
        parts.append(f"{layer}:{status.health}")
    return "  ".join(parts) if parts else "(no layer status)"


def _findings_block(result: RCAResult, limit: int = 8) -> str:
    if not result.findings:
        return "(the rule engine produced no findings)"
    lines = []
    for finding in result.findings[:limit]:
        severity = Severity(finding.severity).value
        refs = f"  [{', '.join(finding.spec_refs)}]" if finding.spec_refs else ""
        lines.append(
            f"- ({severity}, {Layer(finding.layer).value}) {finding.title}: "
            f"{finding.description}{refs}"
        )
    return "\n".join(lines)


def _evidence_block(result: RCAResult, limit: int = 12) -> str:
    if not result.evidence:
        return "(no evidence was extracted)"
    lines = []
    for item in result.evidence[:limit]:
        layer = Layer(item.layer).value if item.layer else "-"
        when = item.timestamp.strftime("%H:%M:%S.%f")[:-3] if item.timestamp else "--:--:--"
        lines.append(f"[{item.index}] ({item.kind}, {layer}, {when}) {item.detail}")
    return "\n".join(lines)


def _correlation_block(result: RCAResult) -> str:
    if not result.correlation:
        return "(no cross-layer correlation was established)"
    chain = result.correlation
    hops = " → ".join(
        f"{hop.get('layer', '?')} ({hop.get('role', '?')})" for hop in chain.chain
    ) or "(single layer)"
    return (
        f"Origin layer : {Layer(chain.origin_layer).value}\n"
        f"Propagation  : {hops}\n"
        f"Confidence   : {chain.confidence:.2f}\n"
        f"Narrative    : {chain.narrative}"
    )


def _timeline_block(result: RCAResult, limit: int = 14) -> str:
    if not result.timeline:
        return "(no timeline available)"
    lines = []
    for entry in result.timeline[:limit]:
        lines.append(
            f"  {entry.get('time', '')}  {entry.get('layer', ''):<5} "
            f"{entry.get('message', '')}"
        )
    return "\n".join(lines)


def build_analysis_prompt(
    result: RCAResult,
    *,
    context: str = "",
    release_warnings: list[str] | None = None,
    model_prediction: dict[str, Any] | None = None,
) -> str:
    """Assemble the user prompt that narrates one completed analysis."""
    release = Release(result.release) if result.release else Release.AUTO
    release_info = info(release) if release is not Release.AUTO else None

    sections: list[str] = []

    sections.append(f"ENGINEER'S QUESTION\n{result.question}")

    scope = [f"3GPP release under analysis: {release.value}"]
    if release_info:
        scope.append(f"  ({release_info.marketing_name}, {release_info.summary})")
    if result.ue_id:
        scope.append(f"UE: {result.ue_id}")
    if result.cell_id:
        scope.append(f"Cell: {result.cell_id}")
    sections.append("SCOPE\n" + "\n".join(scope))

    verdict = [
        f"Root cause      : {result.root_cause}",
        f"Description     : {result.root_cause_text or '(none)'}",
        f"Severity        : {result.severity}",
        f"Confidence      : {result.confidence:.2f}",
        f"Layer health    : {_layer_strip_text(result)}",
    ]
    if result.anomaly_score is not None:
        verdict.append(
            f"Anomaly score   : {result.anomaly_score:.2f} "
            f"({'flagged' if result.is_anomalous else 'within normal range'})"
        )
    if model_prediction:
        top = model_prediction.get("probabilities", [])[:3]
        ranked = ", ".join(
            f"{p['root_cause']} {p['probability']:.0%}" for p in top
        )
        verdict.append(f"Model ranking   : {ranked}")
        if model_prediction.get("disagrees_with_rules"):
            verdict.append(
                "NOTE            : the statistical model and the rule engine disagree. "
                "Present the rule-based conclusion as primary and mention the "
                "model's alternative as a possibility worth ruling out."
            )
    sections.append("ESTABLISHED DIAGNOSIS (do not overturn)\n" + "\n".join(verdict))

    sections.append("RULE ENGINE FINDINGS\n" + _findings_block(result))
    sections.append("CROSS-LAYER CORRELATION\n" + _correlation_block(result))
    sections.append("EVIDENCE (cite these by index)\n" + _evidence_block(result))
    sections.append("EVENT TIMELINE\n" + _timeline_block(result))

    if context:
        sections.append(
            "3GPP SPECIFICATION CONTEXT (cite only these references)\n" + context
        )
    if release_warnings:
        sections.append(
            "RELEASE CONSTRAINTS — these features are NOT available and must not "
            "be recommended:\n" + "\n".join(f"- {w}" for w in release_warnings)
        )
    if result.recommended_actions:
        sections.append(
            "CANDIDATE ACTIONS from the runbook (refine and prioritise these)\n"
            + "\n".join(f"- {a}" for a in result.recommended_actions)
        )

    sections.append(
        "WRITE THE ANSWER using exactly these sections:\n"
        "**Root cause** — one or two sentences naming the cause and the layer it "
        "originated at.\n"
        "**What the logs show** — the causal chain across layers, citing evidence "
        "by [index].\n"
        "**Why this and not something else** — the discriminating observation "
        "that rules out the nearest alternative explanation.\n"
        "**Recommended actions** — a short numbered list, most valuable first, "
        "each one checkable.\n"
        "**Specification references** — the clauses you cited.\n\n"
        "Keep the whole answer under 400 words."
    )

    return "\n\n".join(sections)


def build_followup_prompt(
    question: str,
    result: RCAResult,
    *,
    context: str = "",
    previous_answer: str = "",
) -> str:
    """Assemble a prompt for a follow-up question about an existing analysis."""
    sections = [f"FOLLOW-UP QUESTION\n{question}"]

    if previous_answer:
        sections.append("YOUR PREVIOUS ANSWER\n" + previous_answer)

    sections.append(
        "ANALYSIS SUMMARY\n"
        f"Root cause : {result.root_cause}\n"
        f"Release    : {result.release}\n"
        f"Layers     : {_layer_strip_text(result)}"
    )
    sections.append("EVIDENCE\n" + _evidence_block(result))
    if context:
        sections.append("SPECIFICATION CONTEXT\n" + context)

    sections.append(
        "Answer the follow-up question directly. If the logs do not contain what "
        "is needed, say so and name the log or counter that would."
    )
    return "\n\n".join(sections)
