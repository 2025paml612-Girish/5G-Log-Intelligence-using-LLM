"""Feature Analyzer — procedure conformance rather than fault diagnosis.

The RCA pipeline answers "why did this fail?". This module answers a different
question, and one engineers ask just as often: **"is this procedure being
performed correctly?"** — including when nothing has failed yet.

The difference matters. A handover that succeeds after two retries has not
failed, so no rule fires and no root cause exists; but it is still degraded, and
it will fail under slightly worse conditions. A bearer setup that completes
without the security mode command in the right place is non-conformant even
though the UE ends up connected. Conformance checking finds the fault *before*
the outage.

Each analyzer walks the expected 3GPP message sequence for its procedure and
reports, step by step: did this happen, in this order, within the timers the
specification allows, using only capabilities the selected release provides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from nrcopilot.cem.model import CEMEvent, Layer, ProcedureType, Severity
from nrcopilot.cem.releases import Release, parse_release, supports
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger

log = get_logger(__name__)


# ---------------------------------------------------------------------------
# Step model
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class ExpectedStep:
    """One step of a 3GPP procedure, with what it means when it is missing."""

    name: str
    layer: Layer
    messages: tuple[str, ...]
    spec_ref: str
    required: bool = True
    #: Milliseconds allowed since the previous observed step, from the governing
    #: timer. ``None`` where the specification sets no bound.
    max_gap_ms: float | None = None
    timer: str = ""
    #: What it means when this step never appears — the sentence an engineer
    #: actually needs, not "step missing".
    if_missing: str = ""
    #: Only expected from this release onward.
    since: Release | None = None
    #: Messages that *prove this step failed* rather than satisfying it. A RAR
    #: window expiring is the clearest case: it is logged at the moment Msg2 was
    #: due, so a naive matcher accepts it as "Msg2 happened" when it means
    #: exactly the opposite. Recognising them turns a wrong tick into a correct
    #: cross with the reason attached.
    failure_messages: tuple[str, ...] = ()
    #: Whether the specification actually mandates this step's position in the
    #: sequence. Radio-bearer entity establishment is a good example of where it
    #: does not: RRCReconfiguration carries sdap-Config, pdcp-Config and
    #: rlc-Config together, and a node may log the resulting entity setups in any
    #: order. Flagging that as non-conformant would report a vendor's logging
    #: choice as a protocol violation — a false positive that teaches engineers
    #: to ignore the tool.
    ordered: bool = True


@dataclass(slots=True)
class StepResult:
    name: str
    status: str                      # ok | missing | late | out_of_order | not_applicable
    layer: str
    spec_ref: str
    observed_at: datetime | None = None
    gap_ms: float | None = None
    limit_ms: float | None = None
    timer: str = ""
    detail: str = ""

    @property
    def icon(self) -> str:
        return {
            "ok": "✓", "missing": "✗", "late": "⏱",
            "out_of_order": "⇄", "not_applicable": "·",
        }.get(self.status, "?")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "icon": self.icon,
            "layer": self.layer,
            "spec_ref": self.spec_ref,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "gap_ms": round(self.gap_ms, 1) if self.gap_ms is not None else None,
            "limit_ms": self.limit_ms,
            "timer": self.timer,
            "detail": self.detail,
        }


@dataclass(slots=True)
class FeatureAnalysis:
    """The conformance verdict for one procedure in one session."""

    procedure: str
    release: str
    conformant: bool
    completion: float                 # fraction of required steps observed
    steps: list[StepResult] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    spec_refs: list[str] = field(default_factory=list)
    severity: str = Severity.INFO.value
    n_events: int = 0

    def sequence_strip(self) -> str:
        """A compact, readable ``✓ ✓ ✗ ·`` strip for the UI."""
        return "  ".join(f"{s.icon} {s.name}" for s in self.steps)

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure": self.procedure,
            "release": self.release,
            "conformant": self.conformant,
            "completion": round(self.completion, 4),
            "severity": self.severity,
            "n_events": self.n_events,
            "steps": [s.to_dict() for s in self.steps],
            "issues": self.issues,
            "observations": self.observations,
            "spec_refs": self.spec_refs,
            "sequence_strip": self.sequence_strip(),
        }


# ---------------------------------------------------------------------------
# Procedure definitions
# ---------------------------------------------------------------------------
PROCEDURES: dict[ProcedureType, list[ExpectedStep]] = {
    ProcedureType.RANDOM_ACCESS: [
        ExpectedStep(
            "Msg1 preamble", Layer.MAC, ("RA_PREAMBLE_SENT", "PRACH_TRANSMISSION"),
            "TS 38.321 §5.1.2",
            if_missing="The UE never transmitted a preamble. Nothing above MAC "
                       "could proceed — check PRACH configuration and whether a "
                       "PRACH occasion existed at all.",
        ),
        ExpectedStep(
            "Msg2 RAR", Layer.MAC, ("RAR_RECEIVED", "MSG2_RECEIVED"),
            "TS 38.321 §5.1.4", max_gap_ms=40.0, timer="ra-ResponseWindow",
            failure_messages=("RAR_WINDOW_EXPIRY", "PRACH_NO_RESPONSE",
                              "PREAMBLE_TRANS_MAX_REACHED", "RANDOM_ACCESS_PROBLEM"),
            if_missing="No random access response arrived. The gNB did not hear "
                       "the preamble: coverage limit, root-sequence collision, or "
                       "a cell radius smaller than the UE's distance.",
        ),
        ExpectedStep(
            "Msg3 transmission", Layer.MAC, ("MSG3_TRANSMITTED",),
            "TS 38.321 §5.1.5", max_gap_ms=60.0,
            if_missing="The RAR was received but Msg3 never went out — the grant "
                       "was unusable or the UE had insufficient power.",
        ),
        ExpectedStep(
            "Msg4 contention resolution", Layer.MAC,
            ("CONTENTION_RESOLVED", "MSG4_RECEIVED"),
            "TS 38.321 §5.1.5", max_gap_ms=80.0,
            if_missing="Contention was never resolved. Another UE most likely "
                       "selected the same preamble.",
        ),
    ],
    ProcedureType.RRC_SETUP: [
        ExpectedStep(
            "RRCSetupRequest", Layer.RRC, ("RRC_SETUP_REQUEST",),
            "TS 38.331 §5.3.3.3", timer="T300",
            if_missing="The UE never requested a connection. Look below RRC — "
                       "random access must complete first.",
        ),
        ExpectedStep(
            "RRCSetup", Layer.RRC, ("RRC_SETUP", "RRC_REJECT"),
            "TS 38.331 §5.3.3.4", max_gap_ms=2000.0, timer="T300",
            failure_messages=("T300_EXPIRY", "RRC_CONNECTION_FAILURE"),
            if_missing="The network neither accepted nor rejected the request. "
                       "T300 will expire. This is a gNB processing or NG "
                       "interface problem, not an admission decision.",
        ),
        ExpectedStep(
            "RRCSetupComplete", Layer.RRC, ("RRC_SETUP_COMPLETE",),
            "TS 38.331 §5.3.3.4", max_gap_ms=500.0,
            if_missing="The UE did not complete the setup, so the NAS "
                       "Registration Request it carries was never delivered.",
        ),
        ExpectedStep(
            "Security mode", Layer.RRC,
            ("SECURITY_MODE_COMMAND", "SECURITY_MODE_COMPLETE", "SECURITY_MODE_FAILURE"),
            "TS 38.331 §5.3.4", required=False,
            if_missing="No AS security establishment observed in this window.",
        ),
    ],
    ProcedureType.HANDOVER: [
        ExpectedStep(
            "Measurement report", Layer.RRC, ("MEASUREMENT_REPORT",),
            "TS 38.331 §5.5.5",
            if_missing="No measurement report preceded the handover. Either the "
                       "measurement configuration is too conservative to trigger "
                       "(check a3-Offset, timeToTrigger, hysteresis) or this was "
                       "a blind handover.",
        ),
        ExpectedStep(
            "Reconfiguration with sync", Layer.RRC,
            ("RRC_RECONFIGURATION", "RECONFIGURATION_WITH_SYNC", "HANDOVER_COMMAND",
             "MOBILITY_FROM_NR_COMMAND"),
            "TS 38.331 §5.3.5.5", max_gap_ms=200.0, timer="T304",
            if_missing="A report was sent but no handover command followed. The "
                       "decision is network-side: target admission control, or a "
                       "missing Xn neighbour relation.",
        ),
        ExpectedStep(
            "Target random access", Layer.MAC,
            ("RA_PREAMBLE_SENT", "PRACH_TRANSMISSION", "RAR_RECEIVED"),
            "TS 38.321 §5.1.2", max_gap_ms=100.0, timer="T304",
            if_missing="The UE never accessed the target cell. T304 will expire "
                       "and the UE will fall back to re-establishment.",
        ),
        ExpectedStep(
            "Reconfiguration complete", Layer.RRC,
            ("RRC_RECONFIGURATION_COMPLETE",),
            "TS 38.331 §5.3.5.3", max_gap_ms=2000.0, timer="T304",
            failure_messages=("T304_EXPIRY", "HANDOVER_FAILURE"),
            if_missing="The handover did not complete at the target. This is a "
                       "T304 handover failure — investigate the target cell and "
                       "the trigger, not the source cell's RACH configuration.",
        ),
    ],
    ProcedureType.BEARER_SETUP: [
        ExpectedStep(
            "RRCReconfiguration", Layer.RRC, ("RRC_RECONFIGURATION",),
            "TS 38.331 §5.3.5.3",
            if_missing="No reconfiguration carried the bearer configuration.",
        ),
        ExpectedStep(
            "PDCP entity established", Layer.PDCP,
            ("PDCP_ENTITY_ESTABLISHED", "PDCP_ENTITY_RECONFIGURED"),
            "TS 38.323 §5.1", max_gap_ms=200.0, ordered=False,
            if_missing="The PDCP entity was never established for this bearer.",
        ),
        ExpectedStep(
            "RLC entity established", Layer.RLC,
            ("RLC_ENTITY_ESTABLISHED", "RLC_ENTITY_RECONFIGURED"),
            "TS 38.322 §5.1", max_gap_ms=200.0, ordered=False,
            if_missing="The RLC entity was never established for this bearer.",
        ),
        ExpectedStep(
            "QoS flow mapped", Layer.SDAP, ("QFI_TO_DRB_MAPPED", "QOS_FLOW_ADDED"),
            "TS 37.324 §5.1", max_gap_ms=500.0, ordered=False,
            if_missing="No QoS flow was mapped to the DRB. Traffic will fall to "
                       "the default bearer and miss any guaranteed rate, while "
                       "every radio metric stays healthy.",
        ),
        ExpectedStep(
            "Reconfiguration complete", Layer.RRC, ("RRC_RECONFIGURATION_COMPLETE",),
            "TS 38.331 §5.3.5.3", max_gap_ms=1000.0,
            if_missing="The UE did not confirm the bearer configuration.",
        ),
    ],
    ProcedureType.RRC_REESTABLISHMENT: [
        ExpectedStep(
            "Re-establishment request", Layer.RRC, ("RRC_REESTABLISHMENT_REQUEST",),
            "TS 38.331 §5.3.7.3", timer="T301",
            if_missing="No re-establishment was attempted.",
        ),
        ExpectedStep(
            "Re-establishment", Layer.RRC,
            ("RRC_REESTABLISHMENT", "RRC_REESTABLISHMENT_REJECT", "RRC_SETUP"),
            "TS 38.331 §5.3.7.4", max_gap_ms=2000.0, timer="T301",
            if_missing="The target cell did not answer. It most likely has no "
                       "context for this UE — a missing Xn relation or a stale "
                       "context after a failed handover.",
        ),
        ExpectedStep(
            "Re-establishment complete", Layer.RRC,
            ("RRC_REESTABLISHMENT_COMPLETE",),
            "TS 38.331 §5.3.7.4", max_gap_ms=500.0,
            if_missing="Recovery did not complete; the UE will go to RRC_IDLE "
                       "when T311 expires and the connection is lost outright.",
        ),
    ],
}

#: Procedures whose very existence is release-gated.
_PROCEDURE_SINCE: dict[ProcedureType, str] = {
    ProcedureType.CONDITIONAL_HANDOVER: "cho",
}


class FeatureAnalyzer:
    """Checks one procedure in one session against its 3GPP message sequence."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or get_config()

    def available_procedures(self, release: Release | str | None = None) -> list[dict[str, Any]]:
        """What the UI offers in its procedure picker, filtered by release."""
        rel = parse_release(release) if release else Release.AUTO
        out: list[dict[str, Any]] = []
        for procedure, steps in PROCEDURES.items():
            capability = _PROCEDURE_SINCE.get(procedure)
            if capability and rel is not Release.AUTO and not supports(rel, capability):
                continue
            out.append({
                "procedure": procedure.value,
                "label": procedure.value.replace("_", " ").title(),
                "n_steps": len(steps),
                "layers": sorted({s.layer.value for s in steps}),
            })
        return out

    def analyse(
        self,
        events: list[CEMEvent],
        procedure: ProcedureType | str,
        *,
        release: Release | str | None = None,
    ) -> FeatureAnalysis:
        """Walk the expected sequence and report conformance."""
        proc = ProcedureType(procedure) if not isinstance(procedure, ProcedureType) else procedure
        rel = parse_release(release) if release else parse_release(self.cfg.default_release)
        expected = PROCEDURES.get(proc)

        if not expected:
            return FeatureAnalysis(
                procedure=proc.value, release=rel.value, conformant=False,
                completion=0.0,
                issues=[f"No conformance definition exists for {proc.value}."],
            )

        events = sorted(events, key=lambda e: e.timestamp)
        analysis = FeatureAnalysis(
            procedure=proc.value, release=rel.value,
            conformant=True, completion=0.0, n_events=len(events),
        )

        # The walk is forward-only: each step is searched for *after* the
        # previous observed step. That is what makes ordering violations
        # detectable — a message that exists but arrived too early is a
        # different fault from one that is simply absent.
        cursor = 0
        anchor = 0            # last position fixed by an *ordered* step
        previous_time: datetime | None = None
        required_total = 0
        required_seen = 0
        # Once a required step is missing, every later step is unreachable. Their
        # standalone diagnostics presume the previous step succeeded, so emitting
        # them produces contradictions — "the RAR was received but Msg3 never went
        # out" printed directly beneath "no RAR arrived". After the first break,
        # later steps are reported as not reached, and only the first break is
        # raised as an issue, because that is the one an engineer should act on.
        broken_at: str | None = None

        for step in expected:
            if step.since and rel is not Release.AUTO and rel.number < step.since.number:
                analysis.steps.append(StepResult(
                    name=step.name, status="not_applicable", layer=step.layer.value,
                    spec_ref=step.spec_ref,
                    detail=f"Introduced in {step.since.value}; not applicable to {rel.value}.",
                ))
                continue

            if step.required:
                required_total += 1

            # An unordered step may appear anywhere after the last ordered
            # anchor, so it is searched from there rather than from the running
            # cursor.
            index = self._find(events, step, cursor if step.ordered else anchor)

            if index is None:
                # Look backwards too: present, but out of order.
                earlier = self._find(events, step, 0, limit=cursor)
                if earlier is not None:
                    analysis.steps.append(StepResult(
                        name=step.name, status="out_of_order", layer=step.layer.value,
                        spec_ref=step.spec_ref, observed_at=events[earlier].timestamp,
                        detail=(f"{step.name} appears before the preceding step. The "
                                f"messages are present but the sequence is wrong."),
                    ))
                    if step.required:
                        analysis.issues.append(
                            f"{step.name} is out of order ({step.spec_ref})."
                        )
                        analysis.conformant = False
                    continue

                if broken_at:
                    analysis.steps.append(StepResult(
                        name=step.name, status="missing", layer=step.layer.value,
                        spec_ref=step.spec_ref, timer=step.timer,
                        detail=(f"Not reached — the procedure had already stopped at "
                                f"{broken_at}."),
                    ))
                    if step.required:
                        analysis.conformant = False
                    continue

                proof = self._find_failure(events, step, anchor)
                status_detail = step.if_missing or f"{step.name} was not observed."
                if proof is not None:
                    observed = events[proof]
                    status_detail = (
                        f"{observed.message.replace('_', ' ').lower()} was logged "
                        f"instead — {status_detail[0].lower()}{status_detail[1:]}"
                    )
                analysis.steps.append(StepResult(
                    name=step.name, status="missing", layer=step.layer.value,
                    spec_ref=step.spec_ref, timer=step.timer, detail=status_detail,
                    observed_at=events[proof].timestamp if proof is not None else None,
                ))
                if step.required:
                    analysis.conformant = False
                    analysis.issues.append(status_detail)
                    broken_at = step.name
                continue

            event = events[index]
            gap_ms = None
            if previous_time is not None:
                gap_ms = (event.timestamp - previous_time).total_seconds() * 1000.0

            late = (
                step.max_gap_ms is not None
                and gap_ms is not None
                and gap_ms > step.max_gap_ms
            )
            analysis.steps.append(StepResult(
                name=step.name,
                status="late" if late else "ok",
                layer=step.layer.value,
                spec_ref=step.spec_ref,
                observed_at=event.timestamp,
                gap_ms=gap_ms,
                limit_ms=step.max_gap_ms,
                timer=step.timer,
                detail=(
                    f"{event.message} arrived {gap_ms:.0f} ms after the previous step, "
                    f"beyond the {step.max_gap_ms:.0f} ms allowed by {step.timer or step.spec_ref}."
                    if late else event.message
                ),
            ))
            if late:
                analysis.issues.append(
                    f"{step.name} was late ({gap_ms:.0f} ms vs {step.max_gap_ms:.0f} ms, "
                    f"{step.timer or step.spec_ref})."
                )
                # Late is a degradation, not a violation: the procedure did
                # complete. It is reported because it is the state a procedure
                # passes through on its way to failing.
            if step.required:
                required_seen += 1

            cursor = max(cursor, index + 1)
            if step.ordered:
                anchor = index + 1
            previous_time = event.timestamp

        # Only claim the procedure *stopped* when nothing after the break was
        # actually observed. A missing measurement report followed by a completed
        # handover is a real finding, but "the procedure stopped" would be a
        # plain contradiction of the ticks printed next to it.
        if broken_at:
            after_break = False
            seen_break = False
            for reported in analysis.steps:
                if reported.name == broken_at:
                    seen_break = True
                    continue
                if seen_break and reported.status in {"ok", "late"}:
                    after_break = True
                    break
            if not after_break:
                analysis.issues.insert(
                    0, f"The procedure stopped at {broken_at}; nothing after it occurred."
                )
        analysis.completion = required_seen / required_total if required_total else 1.0
        analysis.spec_refs = list(dict.fromkeys(s.spec_ref for s in expected))
        analysis.observations = self._observations(analysis, events, rel)
        analysis.severity = self._severity(analysis).value
        log.info(
            "feature analysis complete",
            extra={
                "procedure": proc.value, "release": rel.value,
                "conformant": analysis.conformant,
                "completion": round(analysis.completion, 3),
            },
        )
        return analysis

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _find(
        events: list[CEMEvent],
        step: ExpectedStep,
        start: int,
        limit: int | None = None,
    ) -> int | None:
        """Locate a step's message, matching **exactly**, not by substring.

        Substring matching is subtly wrong here and produced a real failure:
        ``RRC_RECONFIGURATION`` is a prefix of ``RRC_RECONFIGURATION_COMPLETE``,
        so the "handover command" step matched the *completion* message at the
        end of the session. The cursor jumped past everything in between and the
        analyzer reported a perfectly conformant bearer setup as four
        out-of-order steps.

        The Common Event Model already normalises vendor dialects to canonical
        message names, so exact matching is both available and correct. Accepted
        spellings are listed explicitly on each step instead.
        """
        end = limit if limit is not None else len(events)
        expected = {name.upper() for name in step.messages}
        for i in range(start, min(end, len(events))):
            event = events[i]
            if Layer(event.layer) is not step.layer:
                continue
            if event.message.upper() in expected:
                return i
        return None

    @staticmethod
    def _find_failure(events: list[CEMEvent], step: ExpectedStep, start: int) -> int | None:
        """Locate a message proving this step failed, for a better explanation."""
        if not step.failure_messages:
            return None
        expected = {name.upper() for name in step.failure_messages}
        for i in range(start, len(events)):
            if events[i].message.upper() in expected:
                return i
        return None

    def _observations(
        self, analysis: FeatureAnalysis, events: list[CEMEvent], release: Release
    ) -> list[str]:
        """Release-aware notes about how the procedure was performed."""
        notes: list[str] = []
        procedure = ProcedureType(analysis.procedure)

        if procedure is ProcedureType.RANDOM_ACCESS:
            attempts = sum(
                1 for e in events
                if "PREAMBLE" in e.message.upper() or "PRACH_TRANSMISSION" in e.message.upper()
            )
            if attempts > 1:
                notes.append(
                    f"{attempts} preamble transmissions were needed. Repeated "
                    f"ramping indicates the first attempts were not heard."
                )
            if attempts > 2 and supports(release, "two_step_rach"):
                notes.append(
                    f"{release.value} supports two-step RACH (msgA/msgB), which "
                    f"would halve the access latency for this UE class "
                    f"(TS 38.321 §5.1). Worth evaluating given the retry count."
                )
            elif attempts > 2:
                notes.append(
                    f"Two-step RACH would reduce this latency but is introduced in "
                    f"Rel-16; it is not available on {release.value}."
                )

        if procedure is ProcedureType.HANDOVER:
            if supports(release, "cho"):
                notes.append(
                    f"{release.value} supports conditional handover, which removes "
                    f"the dependency on delivering the command over a degrading link."
                )
            if supports(release, "ltm"):
                notes.append(
                    f"{release.value} supports L1/L2-triggered mobility, executing "
                    f"cell switches without an RRCReconfiguration per switch."
                )

        if procedure is ProcedureType.BEARER_SETUP:
            qfis = {e.param("qfi") for e in events if e.param("qfi") is not None}
            drbs = {e.param("drb_id") for e in events if e.param("drb_id") is not None}
            if len(qfis) > 1 and len(drbs) == 1:
                notes.append(
                    f"{len(qfis)} QoS flows were mapped onto a single DRB. Everything "
                    f"sharing a DRB shares its radio treatment, so differentiated "
                    f"classes will be served identically (TS 37.324 §5.1)."
                )

        if analysis.completion == 1.0 and analysis.conformant and not analysis.issues:
            notes.append("Every required step was observed, in order, within its timer.")
        return notes

    @staticmethod
    def _severity(analysis: FeatureAnalysis) -> Severity:
        if not analysis.conformant and analysis.completion < 0.5:
            return Severity.CRITICAL
        if not analysis.conformant:
            return Severity.HIGH
        if analysis.issues:
            return Severity.MEDIUM
        return Severity.INFO
