"""Cross-layer correlation — section 4 of the design brief.

This is what separates the system from a log summariser. Asked "why is
throughput low", it does not search for the word *throughput*. It builds the
stack view

    RRC → SDAP → PDCP → RLC → MAC → PHY

and asks a different question: **which layer degraded first, and what did that
cause downstream?**

The reasoning rests on one physical fact about the NR stack: the layers are
ordered, and trouble propagates *upward*. A PHY problem forces HARQ
retransmission at MAC, which forces ARQ retransmission at RLC, which stalls
reordering at PDCP, which the application sees as loss. The reverse does not
happen — RLC cannot degrade SINR.

So the earliest abnormality, weighted by how far down the stack it sits, is the
best available estimate of the cause; everything above it in time and below it
in severity is a symptom. That is why an RRC radio-link failure at the end of a
session is almost never the answer, and saying so is the single most useful
thing this engine does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nrcopilot.cem.model import (
    STACK_ORDER, CEMEvent, CorrelationChain, Finding, Layer, LayerHealth,
    LayerStatus, RootCause, Severity,
)
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import clamp, safe_div

log = get_logger(__name__)


#: How much a layer's own anomaly counts towards being the origin. Lower layers
#: are weighted higher because they can cause the layers above them but not the
#: other way round.
_ORIGIN_WEIGHT: dict[Layer, float] = {
    Layer.PHY: 1.00,
    Layer.MAC: 0.92,
    Layer.RLC: 0.78,
    Layer.PDCP: 0.66,
    Layer.SDAP: 0.58,
    Layer.RRC: 0.45,
}

#: Messages that mark a layer as outright failed rather than merely degraded.
_FAILURE_MARKERS: dict[Layer, tuple[str, ...]] = {
    Layer.PHY: ("PRACH_NO_RESPONSE", "PDSCH_DECODE_FAIL", "PUSCH_DECODE_FAIL"),
    Layer.MAC: ("HARQ_MAX_RETX_REACHED", "HARQ_FAILURE",
                "PREAMBLE_TRANS_MAX_REACHED", "RANDOM_ACCESS_PROBLEM",
                "RAR_WINDOW_EXPIRY"),
    Layer.RLC: ("MAX_RETX_THRESHOLD_REACHED", "T_REASSEMBLY_EXPIRY", "RLC_SDU_DISCARD"),
    Layer.PDCP: ("INTEGRITY_CHECK_FAILURE", "PDCP_T_REORDERING_EXPIRY",
                 "PDCP_SDU_LOSS", "PDCP_NO_BEARER"),
    Layer.SDAP: ("QFI_TO_DRB_MAPPING_MISSING", "SDAP_PDU_DROPPED"),
    Layer.RRC: ("RADIO_LINK_FAILURE", "RRC_RECONFIGURATION_FAILURE",
                "HANDOVER_FAILURE", "RRC_CONNECTION_FAILURE",
                "RRC_REESTABLISHMENT_REQUEST", "T304_EXPIRY", "T300_EXPIRY"),
}

#: Messages that indicate a layer is coping but stressed.
#: Messages that indicate a layer is *struggling*.
#:
#: The distinction that matters here is between **routine signalling** and
#: **degradation**. A measurement report is how mobility is supposed to work; a
#: CSI report, a scheduling request, a power headroom report and the start of
#: T300 are all normal, healthy behaviour that appears in every good session.
#: Listing them here marked every healthy handover as DEGRADED and, through the
#: fallback in `infer_root_cause`, produced a diagnosed fault for roughly one
#: healthy session in six.
#:
#: Only messages that are abnormal *in themselves* belong here. Everything else
#: is activity, and activity is not evidence of a fault.
_DEGRADED_MARKERS: dict[Layer, tuple[str, ...]] = {
    Layer.PHY: ("INTERFERENCE_MEASUREMENT", "PDSCH_DECODE_FAIL", "PUSCH_DECODE_FAIL"),
    Layer.MAC: ("HARQ_RETRANSMISSION", "HARQ_NACK", "UL_GRANT_DELAYED"),
    Layer.RLC: ("RLC_RETRANSMISSION", "STATUS_PDU_NACK", "T_POLL_RETRANSMIT_EXPIRY",
                "RLC_BUFFER_BUILDUP"),
    Layer.PDCP: ("PDCP_OUT_OF_ORDER", "PDCP_DISCARD_TIMER_EXPIRY",
                 "PDCP_SDU_DELIVERED_WITH_GAP"),
    Layer.SDAP: ("QOS_FLOW_DEGRADED", "SDAP_PDU_DROPPED"),
    Layer.RRC: ("T310_START", "RRC_RECONFIGURATION_FAILURE"),
}

#: Causes that describe the procedural context rather than a layer symptom.
#: When one of these is found, it determines the answer regardless of which
#: layer showed the earliest anomaly, because the context explains why that
#: layer was being exercised at all.
_CONTEXT_DOMINANT: frozenset[RootCause] = frozenset({
    RootCause.HANDOVER_FAILURE,
    RootCause.PDCP_INTEGRITY_FAILURE,
    RootCause.UE_CAPABILITY_MISMATCH,
    RootCause.SDAP_QOS_MAPPING_ERROR,
})

#: Which downstream layers each origin plausibly affects. Used to write the
#: narrative and to sanity-check the chain.
_PROPAGATES_TO: dict[Layer, list[Layer]] = {
    Layer.PHY: [Layer.MAC, Layer.RLC, Layer.PDCP, Layer.SDAP, Layer.RRC],
    Layer.MAC: [Layer.RLC, Layer.PDCP, Layer.SDAP, Layer.RRC],
    Layer.RLC: [Layer.PDCP, Layer.SDAP, Layer.RRC],
    Layer.PDCP: [Layer.SDAP, Layer.RRC],
    Layer.SDAP: [Layer.RRC],
    Layer.RRC: [],
}


@dataclass
class _LayerObservation:
    layer: Layer
    events: list[CEMEvent]
    first_anomaly: datetime | None
    n_failures: int
    n_degraded: int
    score: float
    health: LayerHealth
    metrics: dict[str, Any]
    notes: list[str]


class CorrelationEngine:
    """Builds layer health and the cross-layer causality chain."""

    def __init__(self, rules_cfg: Any = None) -> None:
        # The same thresholds the rule engine uses, so "degraded" means the
        # same thing in the correlation chain as it does in a finding.
        from nrcopilot.common.config import get_config  # noqa: PLC0415

        self.rules_cfg = rules_cfg or get_config().rules

    def analyse(self, events: list[CEMEvent],
                findings: list[Finding] | None = None
                ) -> tuple[list[LayerStatus], CorrelationChain]:
        """Return per-layer status and the causality chain."""
        findings = findings or []
        observations = {
            layer: self._observe(layer, events, findings) for layer in STACK_ORDER
        }
        statuses = [self._to_status(obs) for obs in observations.values()]
        chain = self._build_chain(observations, events)
        return statuses, chain

    # ------------------------------------------------------------------
    # Per-layer observation
    # ------------------------------------------------------------------

    def _observe(self, layer: Layer, events: list[CEMEvent],
                 findings: list[Finding]) -> _LayerObservation:
        layer_events = [e for e in events if Layer(e.layer) is layer]
        failures = [e for e in layer_events
                    if e.message.upper() in _FAILURE_MARKERS.get(layer, ())
                    or Severity(e.severity).rank >= Severity.HIGH.rank]
        degraded = [e for e in layer_events
                    if (e.message.upper() in _DEGRADED_MARKERS.get(layer, ())
                        or self._metrics_breached(e))
                    and e not in failures]

        layer_findings = [f for f in findings if Layer(f.layer) is layer]
        worst_finding = max((Severity(f.severity).rank for f in layer_findings),
                            default=0)

        first_anomaly = min((e.timestamp for e in failures + degraded), default=None)

        # Health blends three signals: explicit failure markers, the rule
        # engine's verdict, and the proportion of the layer's own events that
        # are abnormal. Any one alone gives false positives.
        n = max(len(layer_events), 1)
        failure_ratio = len(failures) / n
        degraded_ratio = len(degraded) / n

        score = 1.0
        score -= 0.65 * clamp(failure_ratio * 2.0, 0.0, 1.0)
        score -= 0.25 * clamp(degraded_ratio * 1.5, 0.0, 1.0)
        if worst_finding >= Severity.CRITICAL.rank:
            score -= 0.35
        elif worst_finding >= Severity.HIGH.rank:
            score -= 0.20
        elif worst_finding >= Severity.MEDIUM.rank:
            score -= 0.08
        score = clamp(score, 0.0, 1.0)

        if not layer_events:
            health = LayerHealth.UNKNOWN
        elif failures and (failure_ratio >= 0.2 or worst_finding >= Severity.CRITICAL.rank):
            health = LayerHealth.FAILED
        elif failures or degraded or worst_finding >= Severity.MEDIUM.rank:
            health = LayerHealth.DEGRADED
        else:
            health = LayerHealth.OK

        return _LayerObservation(
            layer=layer, events=layer_events, first_anomaly=first_anomaly,
            n_failures=len(failures), n_degraded=len(degraded), score=score,
            health=health, metrics=self._metrics(layer, layer_events),
            notes=[f.title for f in layer_findings[:4]],
        )

    def _metrics_breached(self, event: CEMEvent) -> bool:
        """Whether a measurement event carries values that are actually bad.

        Message names alone cannot decide this. ``DL_MEASUREMENT`` is the
        routine periodic report every healthy session emits — but in several
        vendor dialects it is also the *only* place radio degradation appears,
        carried in its values rather than its name. Treating the name as a
        degradation marker flags every healthy session; ignoring it entirely
        loses PHY as the origin layer and misattributes coverage faults to the
        HARQ retransmissions they cause one layer up.

        So the values decide. A measurement is degradation when it breaches the
        operator's configured thresholds, and routine otherwise.
        """
        cfg = self.rules_cfg
        checks = (
            ("sinr_db", lambda v: v < cfg.sinr_low_db),
            ("rsrp_dbm", lambda v: v < cfg.rsrp_low_dbm),
            ("cqi", lambda v: v < cfg.cqi_low),
            ("bler", lambda v: v > cfg.bler_high),
            ("mcs", lambda v: v < cfg.mcs_low),
            ("phr_db", lambda v: v < 0),
            ("prb_util_pct", lambda v: v > cfg.prb_util_high_pct),
        )
        for key, breached in checks:
            value = event.numeric(key)
            if value is not None and breached(value):
                return True
        return False

    def _metrics(self, layer: Layer, events: list[CEMEvent]) -> dict[str, Any]:
        """The handful of numbers an engineer wants when they click a layer."""
        def agg(key: str, how: str = "min") -> float | None:
            values = [e.numeric(key) for e in events]
            values = [v for v in values if v is not None]
            if not values:
                return None
            return round(min(values) if how == "min" else
                         max(values) if how == "max" else
                         sum(values) / len(values), 3)

        if layer is Layer.PHY:
            return {k: v for k, v in {
                "sinr_db_min": agg("sinr_db"), "rsrp_dbm_min": agg("rsrp_dbm"),
                "cqi_min": agg("cqi"), "mcs_min": agg("mcs"),
                "bler_max": agg("bler", "max"),
            }.items() if v is not None}
        if layer is Layer.MAC:
            retx = sum(1 for e in events if "HARQ_RETRANSMISSION" in e.message.upper()
                       or "HARQ_NACK" in e.message.upper())
            return {k: v for k, v in {
                "harq_retx_events": retx,
                "harq_retx_rate": round(safe_div(retx, len(events)), 3) if events else None,
                "prb_util_pct_max": agg("prb_util_pct", "max"),
                "phr_db_min": agg("phr_db"),
                "preamble_attempts_max": agg("preamble_attempts", "max"),
            }.items() if v is not None}
        if layer is Layer.RLC:
            retx = sum(1 for e in events if "RETRANSMISSION" in e.message.upper()
                       or "NACK" in e.message.upper())
            return {k: v for k, v in {
                "rlc_retx_events": retx,
                "rlc_retx_rate": round(safe_div(retx, len(events)), 3) if events else None,
                "retx_count_max": agg("retx_count", "max"),
            }.items() if v is not None}
        if layer is Layer.PDCP:
            return {k: v for k, v in {
                "reorder_depth_max": agg("reorder_depth", "max"),
                "integrity_failures": sum(
                    1 for e in events if "INTEGRITY" in e.message.upper()),
            }.items() if v is not None}
        if layer is Layer.SDAP:
            qfis = sorted({e.param("qfi") for e in events if e.param("qfi") is not None})
            return {"qfi_seen": qfis[:8]} if qfis else {}
        if layer is Layer.RRC:
            return {"messages": sorted({e.message for e in events})[:8]}
        return {}

    def _to_status(self, obs: _LayerObservation) -> LayerStatus:
        return LayerStatus(
            layer=obs.layer, health=obs.health, score=round(obs.score, 3),
            n_events=len(obs.events), n_errors=obs.n_failures,
            findings=obs.notes, key_metrics=obs.metrics,
        )

    # ------------------------------------------------------------------
    # The causality chain
    # ------------------------------------------------------------------

    def _build_chain(self, observations: dict[Layer, _LayerObservation],
                     events: list[CEMEvent]) -> CorrelationChain:
        """Identify the origin layer and describe the propagation."""
        candidates = [o for o in observations.values()
                      if o.health in (LayerHealth.FAILED, LayerHealth.DEGRADED)
                      and o.first_anomaly is not None]
        if not candidates:
            return CorrelationChain(
                origin_layer=Layer.OAM, chain=[], confidence=0.0,
                narrative="No cross-layer anomaly was detected in this session.",
            )

        earliest = min(o.first_anomaly for o in candidates)  # type: ignore[type-var]

        def origin_score(obs: _LayerObservation) -> float:
            """Rank a layer as the origin.

            Three components, in order of importance: how early it went wrong,
            how far down the stack it sits (lower layers cause upper ones), and
            how badly it is damaged.
            """
            assert obs.first_anomaly is not None
            lateness_ms = (obs.first_anomaly - earliest).total_seconds() * 1000.0
            # 200 ms of lateness roughly halves a layer's claim to being first.
            earliness = 1.0 / (1.0 + lateness_ms / 200.0)
            depth = _ORIGIN_WEIGHT.get(obs.layer, 0.4)
            damage = 1.0 - obs.score
            return 0.45 * earliness + 0.35 * depth + 0.20 * damage

        ranked = sorted(candidates, key=origin_score, reverse=True)
        origin = ranked[0]

        # Build the hop list: the origin, then each affected layer downstream of
        # it that actually shows a problem, in stack order.
        chain: list[dict[str, Any]] = [self._hop(origin, "origin")]
        for layer in _PROPAGATES_TO.get(origin.layer, []):
            obs = observations.get(layer)
            if obs and obs.health in (LayerHealth.FAILED, LayerHealth.DEGRADED):
                chain.append(self._hop(obs, "consequence"))

        # Confidence: high when one layer is clearly earliest and clearly the
        # most damaged; low when several layers went wrong at once.
        top = origin_score(origin)
        second = origin_score(ranked[1]) if len(ranked) > 1 else 0.0
        separation = clamp((top - second) / max(top, 1e-6), 0.0, 1.0)
        confidence = clamp(0.45 + 0.40 * separation + 0.15 * (1.0 - origin.score), 0.0, 0.98)

        narrative = self._narrate(origin, chain, observations, confidence)
        downstream = [Layer(hop["layer"]) for hop in chain[1:]]

        log.info("correlation complete",
                 extra={"origin": origin.layer.value, "hops": len(chain),
                        "confidence": round(confidence, 3)})
        return CorrelationChain(
            origin_layer=origin.layer, chain=chain, narrative=narrative,
            downstream_layers=downstream, confidence=round(confidence, 3),
        )

    def _hop(self, obs: _LayerObservation, role: str) -> dict[str, Any]:
        return {
            "layer": obs.layer.value,
            "role": role,
            "health": obs.health.value,
            "first_anomaly": obs.first_anomaly.isoformat() if obs.first_anomaly else None,
            "n_failures": obs.n_failures,
            "n_degraded": obs.n_degraded,
            "observation": self._observation_text(obs),
            "metrics": obs.metrics,
        }

    def _observation_text(self, obs: _LayerObservation) -> str:
        """A short, concrete statement of what this layer did.

        Each branch prefers the metric that characterises its layer, but falls
        back to naming the failure events when that metric is *benign*. A layer
        flagged as the origin because of scheduling starvation should not be
        described by its healthy HARQ rate — "the earliest abnormality is at MAC
        (HARQ retransmissions 0 %)" reads as a contradiction and undermines the
        conclusion it is meant to support.
        """
        m = obs.metrics
        if obs.layer is Layer.PHY:
            bits = []
            if m.get("sinr_db_min") is not None:
                bits.append(f"SINR {m['sinr_db_min']:.1f} dB")
            if m.get("rsrp_dbm_min") is not None:
                bits.append(f"RSRP {m['rsrp_dbm_min']:.1f} dBm")
            if m.get("cqi_min") is not None:
                bits.append(f"CQI {m['cqi_min']:.0f}")
            if m.get("bler_max") is not None:
                bits.append(f"BLER {m['bler_max']:.0%}")
            return ", ".join(bits) or "radio measurements degraded"
        if obs.layer is Layer.MAC:
            bits = []
            rate = m.get("harq_retx_rate")
            if rate:                                   # non-zero only
                bits.append(f"HARQ retransmissions {rate:.0%} of MAC activity")
            if m.get("preamble_attempts_max"):
                bits.append(f"{m['preamble_attempts_max']:.0f} preamble attempts")
            if m.get("prb_util_pct_max") is not None and m["prb_util_pct_max"] >= 80:
                bits.append(f"PRB utilisation {m['prb_util_pct_max']:.0f}%")
            if m.get("phr_db_min") is not None and m["phr_db_min"] < 0:
                bits.append(f"power headroom {m['phr_db_min']:.0f} dB")
            return ", ".join(bits) or self._event_summary(obs, "MAC")
        if obs.layer is Layer.RLC:
            rate = m.get("rlc_retx_rate")
            if rate:
                return f"RLC retransmissions {rate:.0%} of RLC activity"
            return self._event_summary(obs, "RLC")
        if obs.layer is Layer.PDCP:
            depth = m.get("reorder_depth_max")
            if depth:
                return f"reordering depth reached {depth:.0f}"
            return self._event_summary(obs, "PDCP")
        if obs.layer is Layer.SDAP:
            return self._event_summary(obs, "SDAP") if obs.n_failures else \
                "QoS flow handling affected"
        if obs.layer is Layer.RRC:
            failures = [e.message for e in obs.events
                        if e.message.upper() in _FAILURE_MARKERS[Layer.RRC]]
            return ", ".join(sorted(set(failures))[:3]) or "RRC procedure disturbed"
        return self._event_summary(obs, obs.layer.value)

    @staticmethod
    def _event_summary(obs: _LayerObservation, layer_name: str) -> str:
        """Name the actual failure events rather than quoting a healthy metric."""
        failures = [
            e.message for e in obs.events
            if e.message.upper() in _FAILURE_MARKERS.get(obs.layer, ())
            or e.message.upper() in _DEGRADED_MARKERS.get(obs.layer, ())
        ]
        named = sorted(set(failures))[:3]
        if named:
            return ", ".join(m.replace("_", " ").lower() for m in named)
        return f"{obs.n_failures} {layer_name} failure event(s)"

    def _narrate(self, origin: _LayerObservation, chain: list[dict[str, Any]],
                 observations: dict[Layer, _LayerObservation],
                 confidence: float) -> str:
        """Write the interpretation an engineer reads first."""
        if len(chain) == 1:
            return (
                f"The anomaly is confined to {origin.layer.value}: "
                f"{self._observation_text(origin)}. No downstream layer shows a "
                f"consequential problem, so the fault is local to this layer."
            )

        downstream_names = " → ".join(hop["layer"] for hop in chain[1:])
        rrc = observations.get(Layer.RRC)
        rrc_note = ""
        if (rrc and rrc.health is LayerHealth.FAILED and origin.layer is not Layer.RRC):
            rrc_note = (
                f" The RRC failure at the end of the session is therefore a "
                f"consequence rather than the original cause — treating it as the "
                f"root cause would send the investigation to the wrong layer."
            )

        hedge = ""
        if confidence < 0.6:
            hedge = (
                " Several layers degraded within a short window, so the ordering "
                "is less clear than usual; confirm against a second failing session "
                "before acting."
            )

        return (
            f"The earliest abnormality is at {origin.layer.value} "
            f"({self._observation_text(origin)}). It propagates downstream through "
            f"{downstream_names}.{rrc_note}{hedge}"
        )

    # ------------------------------------------------------------------

    def infer_root_cause(self, chain: CorrelationChain,
                         findings: list[Finding]) -> tuple[RootCause, float]:
        """Derive a root cause from the chain and the rule findings.

        The rule engine's suggestions are the primary evidence, but only those
        that agree with the origin layer are trusted — a PDCP rule firing in a
        PHY-origin cascade is describing a symptom.
        """
        if not chain.chain:
            return RootCause.NONE, 0.0

        from nrcopilot.rules.engine import rule_specificity

        origin = Layer(chain.origin_layer)

        # Some findings describe the *procedural context*, which reframes
        # everything beneath it. A handover that failed at target random access
        # is a handover failure whose stage happens to be RACH — reporting it as
        # a plain RACH failure would send the engineer to the PRACH
        # configuration of a cell the UE was only ever passing through.
        for finding in findings:
            cause = RootCause(finding.suggests) if finding.suggests else None
            if cause in _CONTEXT_DOMINANT:
                return cause, max(chain.confidence, 0.7)

        # The models use `use_enum_values=True`, so `suggests` arrives as a
        # string. Coerce once here rather than at every comparison.
        suggested = [(f, RootCause(f.suggests)) for f in findings if f.suggests]

        def strength(pair: tuple[Finding, RootCause]) -> tuple[int, int]:
            """Rank by severity, then by how discriminating the rule is.

            Specificity is the decisive tiebreak. "RSRP normal but SINR poor,
            therefore interference" and "SINR is low" both fire at HIGH on the
            same session, but only the first one actually distinguishes the two
            causes — so it must win rather than lose a coin toss.
            """
            finding, _ = pair
            return Severity(finding.severity).rank, rule_specificity(finding.rule_id)

        # Align on the layer where the evidence was *observed*, not on the
        # cause's nominal home layer. A PHY rule reporting "PRACH received no
        # response" is direct evidence at the origin layer even though the cause
        # it implies (RACH failure) is conventionally filed under MAC.
        aligned = [(f, c) for f, c in suggested if Layer(f.layer) is origin]
        if aligned:
            _, cause = max(aligned, key=strength)
            return cause, chain.confidence

        # No rule fired at the origin layer: a rule firing downstream is
        # describing a symptom, so trust it less.
        if suggested:
            _, cause = max(suggested, key=strength)
            return cause, chain.confidence * 0.75

        # Nothing suggested a cause. Before falling back to the layer's typical
        # fault, check that a fault actually happened.
        #
        # This guard matters more than it looks. A perfectly healthy session
        # still produces a correlation chain — RRC always has the most events —
        # and without it the fallback below reported RRC_CONFIG_REJECT for one
        # healthy session in six. Inventing a fault in clean traffic destroys an
        # operator's trust far faster than missing a real one, and "nothing
        # found" is a genuinely useful answer.
        if not self._has_failure_evidence(chain):
            return RootCause.NONE, 0.0

        defaults = {
            Layer.PHY: RootCause.PHY_RADIO_DEGRADATION,
            Layer.MAC: RootCause.MAC_HARQ_FAILURE,
            Layer.RLC: RootCause.RLC_RETX_EXHAUSTION,
            Layer.PDCP: RootCause.PDCP_REORDERING_TIMEOUT,
            Layer.SDAP: RootCause.SDAP_QOS_MAPPING_ERROR,
            Layer.RRC: RootCause.RRC_CONFIG_REJECT,
        }
        return defaults.get(origin, RootCause.NONE), chain.confidence * 0.5

    @staticmethod
    def _has_failure_evidence(chain: CorrelationChain) -> bool:
        """Whether the chain describes an actual failure rather than activity.

        A hop earns this only by being marked degraded or failed, or by naming a
        role that means something went wrong. Merely having the most events at a
        layer is not evidence of a fault there.
        """
        for hop in chain.chain:
            if str(hop.get("health", "")).upper() in {"DEGRADED", "FAILED"}:
                return True
            if int(hop.get("n_failures") or 0) > 0:
                return True
        return False


def build_timeline(events: list[CEMEvent], limit: int = 40) -> list[dict[str, Any]]:
    """The clickable timeline the UI renders.

    Ranked by diagnostic value, then presented chronologically: a causal chain
    read out of order is much harder to follow, but showing forty routine
    events and hiding the reject would be worse.
    """
    def weight(event: CEMEvent) -> float:
        base = float(Severity(event.severity).rank)
        upper = event.message.upper()
        for markers, bonus in ((_FAILURE_MARKERS, 2.5), (_DEGRADED_MARKERS, 0.8)):
            if upper in markers.get(Layer(event.layer), ()):
                base += bonus
                break
        return base

    ranked = sorted(events, key=weight, reverse=True)[:limit]
    ranked.sort(key=lambda e: e.timestamp)
    return [
        {
            "timestamp": e.timestamp.isoformat(),
            "time": e.timestamp.strftime("%H:%M:%S.%f")[:-3],
            "layer": str(e.layer),
            "direction": str(e.direction),
            "message": e.message,
            "severity": str(e.severity),
            "ue_id": e.ue_id,
            "cell_id": e.cell_id,
            "parameters": e.parameters,
            "raw_log": e.raw_log,
            "source_file": e.source_file,
            "line_number": e.line_number,
        }
        for e in ranked
    ]
