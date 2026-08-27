"""Deterministic telecom rule engine — reasoning layer 2.

Section 7 of the design brief separates three reasoning layers: a parser that
produces structure, a rule engine that validates it deterministically, and an
LLM that explains. This is the middle one, and it is what keeps the system
honest: a rule either fires or it does not, the same way every time, and every
firing cites the 3GPP clause that justifies it.

Two properties make the rules trustworthy rather than decorative:

**Release awareness.** A rule declares which releases it applies to. Flagging
"two-step RACH not attempted" against a Release 15 log would be nonsense —
two-step RACH does not exist before Release 16 — so the engine skips rules
whose required capability is unavailable in the release being analysed.

**Citation.** Every rule carries the specification clause that defines the
behaviour it checks. A finding an engineer cannot trace back to a clause is an
opinion; one that cites TS 38.322 §5.3.2 is a fact they can verify.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nrcopilot.cem.model import CEMEvent, Finding, Layer, RootCause, Severity
from nrcopilot.cem.releases import Release, supports
from nrcopilot.common.config import RulesConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import safe_div

log = get_logger(__name__)


@dataclass
class RuleContext:
    """Everything a rule can look at: the events plus derived aggregates."""

    events: list[CEMEvent]
    release: Release
    cfg: RulesConfig
    metrics: dict[str, Any] = field(default_factory=dict)

    def by_layer(self, layer: Layer) -> list[CEMEvent]:
        return [e for e in self.events if Layer(e.layer) is layer]

    def with_message(self, *needles: str) -> list[CEMEvent]:
        """Events whose message contains any of *needles* (case-insensitive)."""
        upper = [n.upper() for n in needles]
        return [e for e in self.events
                if any(n in e.message.upper() for n in upper)]

    def indices(self, events: list[CEMEvent]) -> list[int]:
        """Positions of *events* in the session, for timeline highlighting."""
        lookup = {id(e): i for i, e in enumerate(self.events)}
        return [lookup[id(e)] for e in events if id(e) in lookup]

    def numeric_series(self, key: str, layer: Layer | None = None) -> list[float]:
        pool = self.by_layer(layer) if layer else self.events
        out = []
        for event in pool:
            value = event.numeric(key)
            if value is not None:
                out.append(value)
        return out


@dataclass
class Rule:
    """One deterministic check."""

    rule_id: str
    title: str
    layer: Layer
    spec_refs: list[str]
    check: Callable[[RuleContext], Finding | None]
    #: How *discriminating* this rule is, 1 (generic) to 3 (decisive).
    #: When two rules fire at equal severity, the more specific one wins:
    #: "RSRP normal but SINR poor, therefore interference" is strictly more
    #: informative than "SINR is low", and must not lose a coin toss to it.
    specificity: int = 1
    #: Capability the rule depends on; skipped when the release lacks it.
    requires_capability: str | None = None
    #: Releases the rule applies to. Empty means all.
    releases: list[Release] = field(default_factory=list)

    def applies_to(self, release: Release) -> bool:
        if self.releases and release not in self.releases:
            return False
        if self.requires_capability and not supports(release, self.requires_capability):
            return False
        return True


def rule_specificity(rule_id: str) -> int:
    """Specificity of the rule that produced a finding."""
    rule = RULES_BY_ID.get(rule_id)
    return rule.specificity if rule else 1


def _finding(rule: Rule, ctx: RuleContext, severity: Severity, description: str,
             evidence: list[CEMEvent], metric: float | None = None,
             threshold: float | None = None,
             suggests: RootCause | None = None) -> Finding:
    return Finding(
        rule_id=rule.rule_id, title=rule.title, layer=rule.layer, severity=severity,
        description=description, evidence_event_indices=ctx.indices(evidence)[:8],
        metric_value=metric, threshold=threshold, spec_refs=rule.spec_refs,
        release_scope=rule.releases or [], suggests=suggests,
    )


# ===========================================================================
# PHY rules — TS 38.211 / 212 / 213 / 214 / 215
# ===========================================================================


def _coverage_limited(ctx: RuleContext) -> bool:
    """Is the received power itself inadequate?

    BLER, CQI and SINR all degrade under *both* poor coverage and interference,
    so none of them can tell the two apart on its own. RSRP can: it measures
    received power, which interference does not reduce. Rules that observe only
    the quality metrics therefore report the observation but defer attribution
    to PHY-003, which reads power and quality together.
    """
    rsrp = ctx.numeric_series("rsrp_dbm", Layer.PHY)
    return bool(rsrp) and min(rsrp) < ctx.cfg.rsrp_low_dbm


def _check_low_sinr(ctx: RuleContext) -> Finding | None:
    values = ctx.numeric_series("sinr_db", Layer.PHY)
    if not values:
        return None
    worst = min(values)
    mean = sum(values) / len(values)
    if worst >= ctx.cfg.sinr_low_db:
        return None
    critical = worst < ctx.cfg.sinr_critical_db
    events = [e for e in ctx.by_layer(Layer.PHY)
              if (e.numeric("sinr_db") or 99) < ctx.cfg.sinr_low_db]

    # Low SINR is a fact; what *causes* it depends on RSRP. With healthy
    # received power the degradation is interference, which PHY-003 reports
    # specifically — so this rule states the observation but declines to
    # attribute a cause it cannot distinguish. Attributing
    # PHY_RADIO_DEGRADATION here would silently outvote the correct finding.
    coverage_limited = _coverage_limited(ctx)
    suggests = RootCause.PHY_RADIO_DEGRADATION if coverage_limited else None
    qualifier = "" if coverage_limited else (
        " Received power is adequate, so the cause is signal quality rather than "
        "coverage — see PHY-003."
    )

    return _finding(
        RULES_BY_ID["PHY-001"], ctx,
        Severity.CRITICAL if critical else Severity.HIGH,
        f"SINR fell to {worst:.1f} dB (mean {mean:.1f} dB) against a "
        f"{ctx.cfg.sinr_low_db:.1f} dB threshold. At this level the modulation and "
        f"coding scheme cannot be sustained and block errors are expected."
        f"{qualifier}",
        events, worst, ctx.cfg.sinr_low_db, suggests,
    )


def _check_low_rsrp(ctx: RuleContext) -> Finding | None:
    values = ctx.numeric_series("rsrp_dbm", Layer.PHY)
    if not values:
        return None
    worst = min(values)
    if worst >= ctx.cfg.rsrp_low_dbm:
        return None
    events = [e for e in ctx.by_layer(Layer.PHY)
              if (e.numeric("rsrp_dbm") or 0) < ctx.cfg.rsrp_low_dbm]
    return _finding(
        RULES_BY_ID["PHY-002"], ctx,
        Severity.CRITICAL if worst < ctx.cfg.rsrp_critical_dbm else Severity.HIGH,
        f"RSRP fell to {worst:.1f} dBm against a {ctx.cfg.rsrp_low_dbm:.1f} dBm "
        f"threshold, indicating the UE was at or beyond the cell edge.",
        events, worst, ctx.cfg.rsrp_low_dbm, RootCause.PHY_RADIO_DEGRADATION,
    )


def _check_interference_signature(ctx: RuleContext) -> Finding | None:
    """Normal RSRP with poor SINR is interference, not coverage.

    This is the single most useful discrimination at PHY, and it is why the two
    metrics must always be read together rather than separately.
    """
    sinr = ctx.numeric_series("sinr_db", Layer.PHY)
    rsrp = ctx.numeric_series("rsrp_dbm", Layer.PHY)
    if not sinr or not rsrp:
        return None
    worst_sinr = min(sinr)
    best_rsrp = max(rsrp)
    if worst_sinr >= ctx.cfg.sinr_low_db or best_rsrp < ctx.cfg.rsrp_low_dbm:
        return None
    events = ctx.by_layer(Layer.PHY)
    return _finding(
        RULES_BY_ID["PHY-003"], ctx, Severity.HIGH,
        f"RSRP is healthy at {best_rsrp:.1f} dBm while SINR is only "
        f"{worst_sinr:.1f} dB. Adequate received power with poor signal quality is "
        f"the signature of interference rather than a coverage shortfall.",
        events, worst_sinr, ctx.cfg.sinr_low_db, RootCause.PHY_INTERFERENCE,
    )


def _check_high_bler(ctx: RuleContext) -> Finding | None:
    values = ctx.numeric_series("bler", Layer.PHY)
    if not values:
        return None
    worst = max(values)
    if worst < ctx.cfg.bler_high:
        return None
    events = [e for e in ctx.by_layer(Layer.PHY)
              if (e.numeric("bler") or 0) >= ctx.cfg.bler_high]
    return _finding(
        RULES_BY_ID["PHY-004"], ctx,
        Severity.CRITICAL if worst >= ctx.cfg.bler_critical else Severity.HIGH,
        f"Block error rate reached {worst:.1%}, above the {ctx.cfg.bler_high:.0%} "
        f"target. Link adaptation normally holds BLER near 10%; sustained excess "
        f"means the selected MCS is too aggressive for the channel.",
        events, worst, ctx.cfg.bler_high,
        # BLER rises under both coverage loss and interference, so it cannot
        # attribute a cause by itself.
        RootCause.PHY_RADIO_DEGRADATION if _coverage_limited(ctx) else None,
    )


def _check_low_cqi(ctx: RuleContext) -> Finding | None:
    values = ctx.numeric_series("cqi", Layer.PHY)
    if not values:
        return None
    worst = min(values)
    if worst > ctx.cfg.cqi_low:
        return None
    events = [e for e in ctx.by_layer(Layer.PHY)
              if (e.numeric("cqi") or 99) <= ctx.cfg.cqi_low]
    return _finding(
        RULES_BY_ID["PHY-005"], ctx,
        Severity.HIGH if worst <= ctx.cfg.cqi_critical else Severity.MEDIUM,
        f"Reported CQI fell to {worst:.0f} (threshold {ctx.cfg.cqi_low}). The UE is "
        f"asking for a very robust modulation and coding scheme, which caps "
        f"achievable throughput regardless of scheduling.",
        events, worst, float(ctx.cfg.cqi_low),
        RootCause.PHY_RADIO_DEGRADATION if _coverage_limited(ctx) else None,
    )


def _check_prach_no_response(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("PRACH_NO_RESPONSE")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["PHY-006"], ctx, Severity.HIGH,
        f"{len(events)} PRACH transmission(s) received no response. Because PRACH "
        f"is the first uplink transmission, nothing above MAC can start until it "
        f"succeeds.",
        events, float(len(events)), 1.0, RootCause.RACH_FAILURE,
    )


# ===========================================================================
# MAC rules — TS 38.321
# ===========================================================================


def _check_harq_retx_rate(ctx: RuleContext) -> Finding | None:
    mac = ctx.by_layer(Layer.MAC)
    if not mac:
        return None
    retx = ctx.with_message("HARQ_RETRANSMISSION", "HARQ_NACK")
    rate = safe_div(len(retx), len(mac))
    if rate < ctx.cfg.harq_retx_rate_high:
        return None
    return _finding(
        RULES_BY_ID["MAC-001"], ctx,
        Severity.CRITICAL if rate >= ctx.cfg.harq_retx_rate_critical else Severity.HIGH,
        f"HARQ retransmissions account for {rate:.0%} of MAC activity, above the "
        f"{ctx.cfg.harq_retx_rate_high:.0%} threshold. Each retransmission consumes "
        f"a transmission opportunity, so the effective throughput falls "
        f"proportionally.",
        retx, rate, ctx.cfg.harq_retx_rate_high, RootCause.MAC_HARQ_FAILURE,
    )


def _check_harq_max_retx(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("HARQ_MAX_RETX_REACHED", "HARQ_FAILURE")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["MAC-002"], ctx, Severity.CRITICAL,
        f"A HARQ process reached its maximum transmission count {len(events)} "
        f"time(s). The transport block was abandoned at MAC and must be recovered "
        f"by RLC ARQ, which is slower and adds latency.",
        events, float(len(events)), 1.0, RootCause.MAC_HARQ_FAILURE,
    )


def _check_harq_process_concentration(ctx: RuleContext) -> Finding | None:
    """A single HARQ process dominating failures implicates the process itself.

    If retransmissions were radio-driven they would be spread across HARQ
    process IDs. Concentration on one ID points at soft-buffer corruption or a
    scheduler defect — a genuinely different fault with a different fix.
    """
    retx = ctx.with_message("HARQ_RETRANSMISSION", "HARQ_NACK", "HARQ_FAILURE")
    if len(retx) < 4:
        return None
    counts: dict[Any, int] = {}
    for event in retx:
        hid = event.param("harq_id")
        if hid is not None:
            counts[hid] = counts.get(hid, 0) + 1
    if not counts:
        return None
    top_id, top_count = max(counts.items(), key=lambda kv: kv[1])
    share = top_count / len(retx)
    if share < 0.7 or len(counts) < 2 and len(retx) < 5:
        return None
    return _finding(
        RULES_BY_ID["MAC-003"], ctx, Severity.HIGH,
        f"HARQ process {top_id} accounts for {share:.0%} of retransmissions "
        f"({top_count} of {len(retx)}). Radio-driven retransmissions spread across "
        f"process IDs; concentration on one points at soft-buffer corruption or a "
        f"scheduler defect rather than the channel.",
        retx, share, 0.7, RootCause.MAC_HARQ_FAILURE,
    )


def _check_rach_attempts(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("PREAMBLE_TRANS_MAX_REACHED", "RANDOM_ACCESS_PROBLEM")
    attempts_events = ctx.with_message("RA_PREAMBLE_SENT", "PRACH_TRANSMISSION")
    declared = max((e.numeric("preamble_attempts") or 0) for e in ctx.events) \
        if ctx.events else 0
    attempts = max(declared, len(attempts_events))
    if not events and attempts < ctx.cfg.rach_max_attempts:
        return None
    return _finding(
        RULES_BY_ID["MAC-004"], ctx, Severity.CRITICAL,
        f"Random access reached {attempts:.0f} preamble transmissions against a "
        f"preambleTransMax of {ctx.cfg.rach_max_attempts}. Per TS 38.321 §5.1.4 the "
        f"UE then declares a random access problem to upper layers.",
        events or attempts_events, float(attempts),
        float(ctx.cfg.rach_max_attempts), RootCause.RACH_FAILURE,
    )


def _check_scheduling_starvation(ctx: RuleContext) -> Finding | None:
    """Repeated scheduling requests with a growing buffer means starvation."""
    srs = ctx.with_message("SR", "SCHEDULING_REQUEST")
    delayed = ctx.with_message("UL_GRANT_DELAYED")
    if len(srs) < 3 and not delayed:
        return None
    buffers = ctx.numeric_series("bsr_buffer_bytes")
    prb = ctx.numeric_series("prb_util_pct")
    peak_prb = max(prb) if prb else 0.0
    buffer_peak = max(buffers) if buffers else 0.0
    if len(srs) < 3 and peak_prb < ctx.cfg.prb_util_high_pct:
        return None
    return _finding(
        RULES_BY_ID["MAC-005"], ctx, Severity.MEDIUM,
        f"{len(srs)} scheduling request(s) with a buffer of {buffer_peak:,.0f} bytes "
        f"while PRB utilisation reached {peak_prb:.0f}%. The UE has data and is "
        f"asking for grants, but the cell has no capacity to give — this is "
        f"congestion rather than a radio or protocol fault.",
        srs + delayed, peak_prb, ctx.cfg.prb_util_high_pct,
        RootCause.MAC_SCHEDULING_STARVATION,
    )


def _check_negative_phr(ctx: RuleContext) -> Finding | None:
    values = ctx.numeric_series("phr_db")
    if not values:
        return None
    worst = min(values)
    if worst >= 0:
        return None
    return _finding(
        RULES_BY_ID["MAC-006"], ctx, Severity.MEDIUM,
        f"Power headroom fell to {worst:.0f} dB. A negative headroom means the UE "
        f"is already transmitting at maximum power and cannot compensate for "
        f"further pathloss or interference.",
        ctx.with_message("PHR"), worst, 0.0, RootCause.PHY_INTERFERENCE,
    )


def _check_two_step_rach_unused(ctx: RuleContext) -> Finding | None:
    """Release 16+ only — a genuine release-conditional rule.

    On a Release 15 log this rule never runs, because two-step RACH does not
    exist there. That is precisely the behaviour release-awareness is for.
    """
    rach = ctx.with_message("RA_PREAMBLE_SENT", "PRACH_TRANSMISSION")
    if len(rach) < ctx.cfg.rach_max_attempts:
        return None
    if ctx.with_message("MSGA", "TWO_STEP"):
        return None
    return _finding(
        RULES_BY_ID["MAC-007"], ctx, Severity.LOW,
        f"Four-step random access was retried {len(rach)} times without two-step "
        f"RACH being attempted. Two-step RACH is available from Release 16 and "
        f"would reduce the access latency on each retry.",
        rach, float(len(rach)), float(ctx.cfg.rach_max_attempts), None,
    )


# ===========================================================================
# RLC rules — TS 38.322
# ===========================================================================


def _check_rlc_max_retx(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("MAX_RETX_THRESHOLD_REACHED")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["RLC-001"], ctx, Severity.CRITICAL,
        f"RLC AM reached maxRetxThreshold. Per TS 38.322 §5.3.2 the entity then "
        f"indicates the failure to upper layers, which triggers RRC "
        f"re-establishment — the connection cannot continue on this bearer.",
        events, None, float(ctx.cfg.rlc_max_retx_threshold),
        RootCause.RLC_RETX_EXHAUSTION,
    )


def _check_rlc_retx_rate(ctx: RuleContext) -> Finding | None:
    rlc = ctx.by_layer(Layer.RLC)
    if not rlc:
        return None
    retx = ctx.with_message("RLC_RETRANSMISSION", "STATUS_PDU_NACK")
    rate = safe_div(len(retx), len(rlc))
    if rate < ctx.cfg.rlc_retx_rate_high:
        return None
    return _finding(
        RULES_BY_ID["RLC-002"], ctx,
        Severity.CRITICAL if rate >= ctx.cfg.rlc_retx_rate_critical else Severity.HIGH,
        f"RLC retransmissions account for {rate:.0%} of RLC activity, above the "
        f"{ctx.cfg.rlc_retx_rate_high:.0%} threshold. RLC ARQ operates above HARQ, "
        f"so this level usually means HARQ has already failed to recover the data.",
        retx, rate, ctx.cfg.rlc_retx_rate_high, RootCause.RLC_RETX_EXHAUSTION,
    )


def _check_rlc_reassembly(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("T_REASSEMBLY_EXPIRY")
    if not events:
        return None
    missing = max((e.numeric("segments_missing") or 0) for e in events)
    return _finding(
        RULES_BY_ID["RLC-003"], ctx, Severity.HIGH,
        f"t-Reassembly expired with {missing:.0f} segment(s) still missing, so the "
        f"partial SDU was discarded. TS 38.322 §5.2.3.2 requires the receiving "
        f"entity to give up at this point; the loss is visible to the application.",
        events, missing, None, RootCause.RLC_REASSEMBLY_TIMEOUT,
    )


def _check_poll_retransmit(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("T_POLL_RETRANSMIT_EXPIRY")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["RLC-004"], ctx, Severity.MEDIUM,
        f"t-PollRetransmit expired {len(events)} time(s): the transmitter polled "
        f"for a status report and none arrived in time. A status-prohibit timer "
        f"longer than the poll timer stalls the ARQ loop in exactly this way.",
        events, float(len(events)), None, RootCause.RLC_RETX_EXHAUSTION,
    )


# ===========================================================================
# PDCP rules — TS 38.323
# ===========================================================================


def _check_pdcp_reordering(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("PDCP_T_REORDERING_EXPIRY")
    if not events:
        return None
    depth = max((e.numeric("reorder_depth") or 0) for e in events)
    split = any(e.param("split_bearer") for e in events)
    context = (" On a split bearer this normally means the two legs have "
               "different latency." if split else "")
    return _finding(
        RULES_BY_ID["PDCP-001"], ctx, Severity.HIGH,
        f"PDCP t-Reordering expired with a reordering depth of {depth:.0f}. PDUs "
        f"arrived out of order and the gap did not close in time, so PDCP delivered "
        f"with a hole.{context}",
        events, depth, ctx.cfg.pdcp_reorder_timeout_ms,
        RootCause.PDCP_REORDERING_TIMEOUT,
    )


def _check_pdcp_integrity(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("INTEGRITY_CHECK_FAILURE")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["PDCP-002"], ctx, Severity.CRITICAL,
        f"PDCP integrity verification failed {len(events)} time(s): the MAC-I did "
        f"not match. TS 38.323 §5.9 requires the PDU to be discarded. Repeated "
        f"failures on a signalling bearer must be treated as a security event "
        f"until ruled out.",
        events, float(len(events)), 1.0, RootCause.PDCP_INTEGRITY_FAILURE,
    )


def _check_pdcp_discard(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("PDCP_DISCARD_TIMER_EXPIRY", "PDCP_SDU_LOSS")
    if not events:
        return None
    return _finding(
        RULES_BY_ID["PDCP-003"], ctx, Severity.MEDIUM,
        f"{len(events)} PDCP SDU(s) were discarded before transmission. The "
        f"discard timer expired while the SDU was still queued, which is the "
        f"user-visible packet loss produced by sustained scheduling delay.",
        events, float(len(events)), None, RootCause.MAC_SCHEDULING_STARVATION,
    )


# ===========================================================================
# SDAP rules — TS 37.324
# ===========================================================================


def _check_sdap_mapping(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("QFI_TO_DRB_MAPPING_MISSING", "SDAP_PDU_DROPPED")
    if not events:
        return None
    qfi = next((e.param("qfi") for e in events if e.param("qfi") is not None), "?")
    return _finding(
        RULES_BY_ID["SDAP-001"], ctx, Severity.HIGH,
        f"QoS flow {qfi} arrived with no DRB mapping configured, so SDAP had "
        f"nowhere to send it. Without a default DRB an unmapped QFI has no "
        f"fallback and the PDU is dropped.",
        events, None, None, RootCause.SDAP_QOS_MAPPING_ERROR,
    )


# ===========================================================================
# RRC rules — TS 38.331
# ===========================================================================


def _check_rlf(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("RADIO_LINK_FAILURE", "RLF_INDICATION")
    if not events:
        return None
    cause = next((e.param("rlf_cause") for e in events if e.param("rlf_cause")), None)
    detail = f" The reported cause is {cause}." if cause else \
             " No cause was logged, so the origin must be inferred from the lower layers."
    return _finding(
        RULES_BY_ID["RRC-001"], ctx, Severity.CRITICAL,
        f"Radio link failure was declared.{detail} RLF is almost always a symptom: "
        f"the useful question is which layer degraded first.",
        events, None, None, None,
    )


def _check_reconfiguration_failure(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("RRC_RECONFIGURATION_FAILURE")
    if not events:
        return None
    reason = next((e.param("failure_reason") for e in events
                   if e.param("failure_reason")), None)
    detail = f" Reported reason: {reason}." if reason else ""
    return _finding(
        RULES_BY_ID["RRC-002"], ctx, Severity.HIGH,
        f"The UE rejected an RRC reconfiguration.{detail} When the lower layers are "
        f"healthy at the same moment, this is a configuration compatibility problem "
        f"rather than a radio one.",
        events, None, None, RootCause.RRC_CONFIG_REJECT,
    )


def _check_timer_expiry(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("T300_EXPIRY", "T310_EXPIRY", "T311_EXPIRY", "T304_EXPIRY")
    if not events:
        return None
    timers = sorted({e.message.split("_")[0] for e in events})
    return _finding(
        RULES_BY_ID["RRC-003"], ctx, Severity.HIGH,
        f"RRC timer(s) {', '.join(timers)} expired. A timer expiry means the peer "
        f"never answered — distinct from an explicit reject, and it points at "
        f"processing or transport rather than at a decision.",
        events, float(len(events)), None, RootCause.RRC_TIMER_EXPIRY,
    )


def _check_handover_failure(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("HANDOVER_FAILURE", "T304_EXPIRY")
    if not events:
        return None
    stage = next((e.param("failure_stage") for e in events
                  if e.param("failure_stage")), None)
    detail = f" The failure stage is {stage}." if stage else ""
    return _finding(
        RULES_BY_ID["RRC-004"], ctx, Severity.CRITICAL,
        f"Handover failed and T304 expired.{detail} The UE falls back to "
        f"re-establishment, which costs a full connection setup.",
        events, None, None, RootCause.HANDOVER_FAILURE,
    )


def _check_reestablishment(ctx: RuleContext) -> Finding | None:
    events = ctx.with_message("RRC_REESTABLISHMENT_REQUEST")
    if not events:
        return None
    cause = next((e.param("reestablishment_cause") for e in events
                  if e.param("reestablishment_cause")), None)
    detail = f" Cause: {cause}." if cause else ""
    return _finding(
        RULES_BY_ID["RRC-005"], ctx, Severity.HIGH,
        f"The UE requested RRC re-establishment.{detail} Re-establishment is the "
        f"recovery path after RLF, handover failure or reconfiguration failure — "
        f"it confirms the connection broke.",
        events, None, None, None,
    )


def _check_capability_mismatch(ctx: RuleContext) -> Finding | None:
    events = [e for e in ctx.events
              if str(e.param("failure_reason") or "").lower() in
              ("capabilitymismatch", "unsupportedconfig")]
    if not events:
        return None
    return _finding(
        RULES_BY_ID["RRC-006"], ctx, Severity.MEDIUM,
        f"A configuration was rejected as unsupported. The capability exchange had "
        f"already completed, so the information needed to avoid this was available "
        f"to the gNB at the time.",
        events, None, None, RootCause.UE_CAPABILITY_MISMATCH,
    )


# ===========================================================================
# Registry
# ===========================================================================

RULES: list[Rule] = [
    # PHY
    Rule("PHY-001", "SINR below usable threshold", Layer.PHY,
         ["TS 38.215 §5.1.3", "TS 38.214 §5.2"], _check_low_sinr),
    Rule("PHY-002", "RSRP indicates cell-edge coverage", Layer.PHY,
         ["TS 38.215 §5.1.1", "TS 38.133 §9.2"], _check_low_rsrp),
    Rule("PHY-003", "Interference signature (RSRP normal, SINR poor)", Layer.PHY,
         ["TS 38.215 §5.1.3", "TS 38.213 §7.1"], _check_interference_signature, specificity=3),
    Rule("PHY-004", "Block error rate above target", Layer.PHY,
         ["TS 38.214 §5.1.3", "TS 38.212 §5.3"], _check_high_bler, specificity=2),
    Rule("PHY-005", "Reported CQI critically low", Layer.PHY,
         ["TS 38.214 §5.2.2", "TS 38.215 §5.1"], _check_low_cqi, specificity=2),
    Rule("PHY-006", "PRACH received no response", Layer.PHY,
         ["TS 38.211 §6.3.3", "TS 38.213 §8.1"], _check_prach_no_response, specificity=3),

    # MAC
    Rule("MAC-001", "HARQ retransmission rate above threshold", Layer.MAC,
         ["TS 38.321 §5.4.2.1", "TS 38.214 §5.1"], _check_harq_retx_rate),
    Rule("MAC-002", "HARQ maximum retransmissions reached", Layer.MAC,
         ["TS 38.321 §5.4.2.1", "TS 38.321 §5.3.2"], _check_harq_max_retx, specificity=2),
    Rule("MAC-003", "HARQ failures concentrated on one process", Layer.MAC,
         ["TS 38.321 §5.4.2.1"], _check_harq_process_concentration, specificity=3),
    Rule("MAC-004", "Random access exceeded preambleTransMax", Layer.MAC,
         ["TS 38.321 §5.1.4", "TS 38.321 §5.1.5"], _check_rach_attempts, specificity=3),
    Rule("MAC-005", "Scheduling starvation under congestion", Layer.MAC,
         ["TS 38.321 §5.4.4", "TS 38.321 §5.4.5"], _check_scheduling_starvation, specificity=3),
    Rule("MAC-006", "Negative power headroom", Layer.MAC,
         ["TS 38.321 §5.4.6", "TS 38.213 §7.1"], _check_negative_phr, specificity=2),
    Rule("MAC-007", "Two-step RACH available but not attempted", Layer.MAC,
         ["TS 38.321 §5.1.1", "TS 38.321 §5.1.3a"], _check_two_step_rach_unused,
         requires_capability="two_step_rach"),

    # RLC
    Rule("RLC-001", "RLC maxRetxThreshold reached", Layer.RLC,
         ["TS 38.322 §5.3.2", "TS 38.331 §5.3.10.3"], _check_rlc_max_retx, specificity=3),
    Rule("RLC-002", "RLC retransmission rate above threshold", Layer.RLC,
         ["TS 38.322 §5.2.3.1", "TS 38.322 §5.3.2"], _check_rlc_retx_rate),
    Rule("RLC-003", "RLC t-Reassembly expiry", Layer.RLC,
         ["TS 38.322 §5.2.3.2", "TS 38.322 §7.3"], _check_rlc_reassembly, specificity=3),
    Rule("RLC-004", "RLC t-PollRetransmit expiry", Layer.RLC,
         ["TS 38.322 §5.3.3", "TS 38.322 §7.3"], _check_poll_retransmit, specificity=2),

    # PDCP
    Rule("PDCP-001", "PDCP t-Reordering expiry", Layer.PDCP,
         ["TS 38.323 §5.2.2.1", "TS 38.323 §7.3"], _check_pdcp_reordering, specificity=2),
    Rule("PDCP-002", "PDCP integrity check failure", Layer.PDCP,
         ["TS 38.323 §5.9", "TS 33.501 §6.5"], _check_pdcp_integrity, specificity=3),
    Rule("PDCP-003", "PDCP SDU discarded", Layer.PDCP,
         ["TS 38.323 §5.3", "TS 38.323 §7.3"], _check_pdcp_discard, specificity=2),

    # SDAP
    Rule("SDAP-001", "QoS flow has no DRB mapping", Layer.SDAP,
         ["TS 37.324 §5.2", "TS 37.324 §5.3"], _check_sdap_mapping, specificity=3),

    # RRC
    Rule("RRC-001", "Radio link failure declared", Layer.RRC,
         ["TS 38.331 §5.3.10", "TS 38.331 §7.1"], _check_rlf),
    Rule("RRC-002", "RRC reconfiguration rejected", Layer.RRC,
         ["TS 38.331 §5.3.5.8", "TS 38.306 §4.2"], _check_reconfiguration_failure, specificity=2),
    Rule("RRC-003", "RRC procedure timer expiry", Layer.RRC,
         ["TS 38.331 §7.1", "TS 38.331 §5.3.3.7"], _check_timer_expiry, specificity=2),
    Rule("RRC-004", "Handover failure", Layer.RRC,
         ["TS 38.331 §5.3.5.5", "TS 38.300 §9.2.3"], _check_handover_failure, specificity=3),
    Rule("RRC-005", "RRC re-establishment requested", Layer.RRC,
         ["TS 38.331 §5.3.7"], _check_reestablishment),
    Rule("RRC-006", "Configuration exceeds UE capability", Layer.RRC,
         ["TS 38.331 §5.6.1", "TS 38.306 §4.2"], _check_capability_mismatch, specificity=3),
]

RULES_BY_ID: dict[str, Rule] = {r.rule_id: r for r in RULES}


class RuleEngine:
    """Runs every applicable rule over one session's events."""

    def __init__(self, cfg: RulesConfig | None = None) -> None:
        self.cfg = cfg or get_config().rules

    def evaluate(self, events: list[CEMEvent],
                 release: Release = Release.REL_18) -> list[Finding]:
        """Return every finding, most severe first."""
        if not events:
            return []

        ctx = RuleContext(events=events, release=release, cfg=self.cfg)
        findings: list[Finding] = []
        skipped: list[str] = []

        for rule in RULES:
            if not rule.applies_to(release):
                skipped.append(rule.rule_id)
                continue
            try:
                finding = rule.check(ctx)
            except Exception as exc:  # one bad rule must not sink the analysis
                log.warning("rule raised", extra={"rule": rule.rule_id, "error": str(exc)})
                continue
            if finding is not None:
                findings.append(finding)

        findings.sort(key=lambda f: (-Severity(f.severity).rank,
                                     -rule_specificity(f.rule_id), f.rule_id))
        log.info("rules evaluated",
                 extra={"n_events": len(events), "n_findings": len(findings),
                        "n_skipped_for_release": len(skipped), "release": release.value})
        return findings

    def applicable_rules(self, release: Release) -> list[Rule]:
        return [r for r in RULES if r.applies_to(release)]

    def describe(self, release: Release = Release.REL_18) -> dict[str, Any]:
        applicable = self.applicable_rules(release)
        return {
            "n_rules_total": len(RULES),
            "n_rules_applicable": len(applicable),
            "release": release.value,
            "skipped_for_release": [r.rule_id for r in RULES if not r.applies_to(release)],
            "by_layer": {
                layer.value: [r.rule_id for r in applicable if r.layer is layer]
                for layer in (Layer.PHY, Layer.MAC, Layer.RLC, Layer.PDCP,
                              Layer.SDAP, Layer.RRC)
            },
        }
