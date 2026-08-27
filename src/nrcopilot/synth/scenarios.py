"""Fault scenarios as cross-layer cascades.

This is the module that makes the demo data worth analysing. Section 4 of the
design brief is explicit that the interesting question is not "find the word
throughput" but "an anomaly appeared at PHY, propagated through MAC HARQ into
RLC retransmission, and surfaced at RRC as a failure — so RRC is a *symptom*,
not the cause".

To make that learnable and explainable, every fault here is written as a
**cascade**: an origin layer where the trouble starts, and the downstream
layers that then misbehave *because of it*. The generator plays the cascade in
timestamp order, so the earliest abnormality really does sit at the origin
layer and the correlation engine has something true to discover.

Each scenario also declares the 3GPP clauses that explain it, so retrieval can
be routed deterministically rather than by embedding luck.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from nrcopilot.cem.model import Direction, Layer, ProcedureType, RootCause, Severity
from nrcopilot.cem.releases import Release


@dataclass(frozen=True)
class LayerEffect:
    """What one layer does while a cascade is passing through it."""

    layer: Layer
    #: Message names emitted at this layer, in order.
    messages: list[str]
    severity: Severity = Severity.MEDIUM
    #: Parameter overrides applied to events at this layer. Values may be a
    #: literal, or a ``(low, high)`` tuple sampled uniformly per event.
    params: dict[str, object] = field(default_factory=dict)
    direction: Direction = Direction.NA
    #: Delay in milliseconds after the previous layer's effect begins.
    onset_ms: float = 0.0


@dataclass(frozen=True)
class Scenario:
    """One end-to-end fault, expressed as an ordered cross-layer cascade."""

    root_cause: RootCause
    title: str
    procedure: ProcedureType
    severity: Severity
    #: Ordered effects. ``cascade[0].layer`` is the origin — the true cause.
    cascade: list[LayerEffect]
    spec_refs: list[str]
    #: Knowledge-base article documenting this failure mode.
    kb_article: str
    narrative: str
    recommended_actions: list[str]
    #: Releases where this scenario is meaningful. Empty means all.
    releases: list[Release] = field(default_factory=list)
    #: Capability that must be supported for this scenario to apply.
    requires_capability: str | None = None
    #: True when the procedure ends in an unrecoverable failure.
    terminal: bool = True


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------

SCENARIOS: dict[RootCause, Scenario] = {

    # -- PHY origin: coverage / pathloss -----------------------------------
    RootCause.PHY_RADIO_DEGRADATION: Scenario(
        root_cause=RootCause.PHY_RADIO_DEGRADATION,
        title="Radio link degradation (coverage limited)",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.PHY, ["CSI_REPORT", "DL_MEASUREMENT", "PDSCH_DECODE_FAIL"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"sinr_db": (-6.0, 2.0), "rsrp_dbm": (-125.0, -113.0),
                                "cqi": (1, 5), "mcs": (0, 6), "bler": (0.18, 0.55),
                                "rank": 1}),
            LayerEffect(Layer.MAC, ["HARQ_RETRANSMISSION", "HARQ_RETRANSMISSION",
                                    "HARQ_FAILURE"],
                        Severity.HIGH, onset_ms=18.0, direction=Direction.DL,
                        params={"harq_id": (0, 15), "rv": (1, 3), "ndi": 0,
                                "harq_retx_count": (3, 6)}),
            LayerEffect(Layer.RLC, ["STATUS_PDU_NACK", "RLC_RETRANSMISSION"],
                        Severity.MEDIUM, onset_ms=26.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "nack_sn": (0, 4095),
                                "retx_count": (2, 5), "mode": "AM"}),
            LayerEffect(Layer.PDCP, ["PDCP_REORDERING"],
                        Severity.LOW, onset_ms=34.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "reorder_depth": (3, 12)}),
            LayerEffect(Layer.RRC, ["MEASUREMENT_REPORT", "RADIO_LINK_FAILURE"],
                        Severity.HIGH, onset_ms=210.0, direction=Direction.UL,
                        params={"meas_id": 1, "rlf_cause": "t310-Expiry",
                                "t310_expired": True}),
        ],
        spec_refs=["TS 38.215 §5.1.1", "TS 38.214 §5.2", "TS 38.321 §5.4.2",
                   "TS 38.322 §5.3.2", "TS 38.331 §5.3.10"],
        kb_article="KB-PHY-001",
        narrative=(
            "The earliest abnormality is at PHY: SINR and CQI collapse while RSRP "
            "falls below the coverage threshold. HARQ retransmissions rise as a "
            "direct consequence, RLC then retransmits what HARQ could not deliver, "
            "and the RRC radio link failure at the end is the final symptom rather "
            "than the cause."
        ),
        recommended_actions=[
            "Confirm the UE was at cell edge: plot RSRP against time and compare with the cell's coverage prediction.",
            "Check whether a neighbour relation exists so the UE had a handover target; a missing relation turns a coverage dip into an RLF.",
            "Review antenna tilt, SSB power and any recent physical or parameter change on the serving cell.",
            "If RSRP is healthy but SINR is poor, treat it as interference rather than coverage (see KB-PHY-002).",
        ],
    ),

    # -- PHY origin: interference (RSRP fine, SINR bad) ---------------------
    RootCause.PHY_INTERFERENCE: Scenario(
        root_cause=RootCause.PHY_INTERFERENCE,
        title="Uplink/downlink interference",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.PHY, ["CSI_REPORT", "PUSCH_DECODE_FAIL", "INTERFERENCE_MEASUREMENT"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.UL,
                        params={"sinr_db": (-4.0, 3.0), "rsrp_dbm": (-95.0, -82.0),
                                "cqi": (3, 7), "mcs": (2, 8), "bler": (0.15, 0.40),
                                "rssi_dbm": (-70.0, -55.0), "noise_interference_dbm": (-95.0, -80.0)}),
            LayerEffect(Layer.MAC, ["HARQ_RETRANSMISSION", "PHR_REPORT", "HARQ_RETRANSMISSION"],
                        Severity.HIGH, onset_ms=15.0, direction=Direction.UL,
                        params={"harq_id": (0, 15), "rv": (1, 3),
                                "phr_db": (-20, 2), "harq_retx_count": (3, 6)}),
            LayerEffect(Layer.RLC, ["STATUS_PDU_NACK", "RLC_RETRANSMISSION"],
                        Severity.MEDIUM, onset_ms=30.0, direction=Direction.UL,
                        params={"sn": (0, 4095), "retx_count": (2, 4), "mode": "AM"}),
            LayerEffect(Layer.SDAP, ["QOS_FLOW_DEGRADED"],
                        Severity.LOW, onset_ms=60.0, direction=Direction.UL,
                        params={"qfi": (1, 9), "drb_id": (1, 4)}),
        ],
        spec_refs=["TS 38.215 §5.1.3", "TS 38.213 §7.1", "TS 38.321 §5.4.2",
                   "TS 38.322 §5.2.3"],
        kb_article="KB-PHY-002",
        narrative=(
            "RSRP is healthy but SINR is poor, and RSSI is elevated — the signature "
            "of interference rather than coverage. Uplink HARQ retransmissions rise "
            "and the power headroom report goes negative, indicating the UE is "
            "already transmitting at maximum power."
        ),
        recommended_actions=[
            "Compare RSRP against SINR: normal RSRP with poor SINR is interference, not coverage.",
            "Run a PCI and PRACH root-sequence collision check against the neighbour list.",
            "Check for external interference in the band, and for a stuck or misconfigured neighbouring transmitter.",
            "Review uplink power control parameters (p0-NominalWithGrant, alpha) if PHR is persistently negative.",
        ],
        terminal=False,
    ),

    # -- MAC origin: HARQ ---------------------------------------------------
    RootCause.MAC_HARQ_FAILURE: Scenario(
        root_cause=RootCause.MAC_HARQ_FAILURE,
        title="HARQ process failure / soft-buffer corruption",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.MAC, ["HARQ_NACK", "HARQ_RETRANSMISSION",
                                    "HARQ_MAX_RETX_REACHED", "HARQ_FAILURE"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"harq_id": 3, "rv": (0, 3), "harq_retx_count": (4, 8),
                                "max_harq_tx": 4, "soft_buffer_error": True}),
            LayerEffect(Layer.RLC, ["STATUS_PDU_NACK", "RLC_RETRANSMISSION",
                                    "RLC_RETRANSMISSION"],
                        Severity.HIGH, onset_ms=22.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "retx_count": (3, 7), "mode": "AM"}),
            LayerEffect(Layer.PDCP, ["PDCP_REORDERING", "PDCP_T_REORDERING_START"],
                        Severity.MEDIUM, onset_ms=40.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "reorder_depth": (5, 20)}),
        ],
        spec_refs=["TS 38.321 §5.4.2.1", "TS 38.321 §5.3.2", "TS 38.214 §5.1",
                   "TS 38.322 §5.3.2"],
        kb_article="KB-MAC-001",
        narrative=(
            "HARQ is failing while the radio metrics stay within normal bounds — "
            "the retransmissions are not explained by SINR or CQI. A single HARQ "
            "process ID dominating the failures points at soft-buffer corruption or "
            "a scheduler defect rather than a radio problem."
        ),
        recommended_actions=[
            "Check whether the failures concentrate on one HARQ process ID; a single ID implicates the process, not the radio.",
            "Confirm PHY metrics were healthy at the time — if SINR and CQI are fine, this is not a coverage or interference fault.",
            "Review the gNB scheduler software version against the vendor's known-defect list.",
            "Check maxHARQ-Tx configuration and whether the UE's reported capability matches what the cell is configuring.",
        ],
    ),

    # -- MAC origin: scheduling starvation -----------------------------------
    RootCause.MAC_SCHEDULING_STARVATION: Scenario(
        root_cause=RootCause.MAC_SCHEDULING_STARVATION,
        title="Scheduling starvation under cell congestion",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.MEDIUM,
        cascade=[
            LayerEffect(Layer.MAC, ["BSR", "SR", "SR", "SR", "UL_GRANT_DELAYED"],
                        Severity.MEDIUM, onset_ms=0.0, direction=Direction.UL,
                        params={"bsr_buffer_bytes": (40000, 200000),
                                "sr_count": (3, 8), "grant_delay_ms": (20, 120),
                                "prb_util_pct": (88.0, 99.0), "active_ues": (180, 340)}),
            LayerEffect(Layer.RLC, ["RLC_BUFFER_BUILDUP"],
                        Severity.MEDIUM, onset_ms=45.0, direction=Direction.UL,
                        params={"buffer_bytes": (30000, 150000), "mode": "AM"}),
            LayerEffect(Layer.PDCP, ["PDCP_DISCARD_TIMER_EXPIRY"],
                        Severity.MEDIUM, onset_ms=90.0, direction=Direction.UL,
                        params={"sn": (0, 4095), "discard_timer_ms": 100}),
            LayerEffect(Layer.SDAP, ["QOS_FLOW_DEGRADED"],
                        Severity.LOW, onset_ms=110.0, direction=Direction.UL,
                        params={"qfi": (1, 9), "drb_id": (1, 4)}),
        ],
        spec_refs=["TS 38.321 §5.4.5", "TS 38.321 §5.4.4", "TS 38.323 §5.3",
                   "TS 38.300 §12"],
        kb_article="KB-MAC-002",
        narrative=(
            "The UE has data to send and is asking for grants — repeated scheduling "
            "requests and a growing buffer status report — but grants arrive late. "
            "PRB utilisation is at the admission ceiling, so this is capacity, not a "
            "radio or protocol fault. PDCP discard-timer expiry downstream is the "
            "user-visible packet loss."
        ),
        recommended_actions=[
            "Confirm PRB utilisation and active UE count against the cell's dimensioning.",
            "Check whether traffic was displaced from a neighbouring cell that failed at the same moment.",
            "Compare SR count against granted opportunities to quantify the starvation.",
            "Review logical channel prioritisation and any QoS weighting that may be starving this bearer specifically.",
        ],
        terminal=False,
    ),

    # -- MAC origin: RACH ----------------------------------------------------
    RootCause.RACH_FAILURE: Scenario(
        root_cause=RootCause.RACH_FAILURE,
        title="Random access failure",
        procedure=ProcedureType.RANDOM_ACCESS,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.PHY, ["PRACH_TRANSMISSION", "PRACH_TRANSMISSION",
                                    "PRACH_NO_RESPONSE"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.UL,
                        params={"preamble_index": (0, 63), "prach_power_dbm": (-10, 23),
                                "rsrp_dbm": (-118.0, -100.0), "ta_us": (0, 60)}),
            LayerEffect(Layer.MAC, ["RA_PREAMBLE_SENT", "RAR_WINDOW_EXPIRY",
                                    "RA_PREAMBLE_SENT", "PREAMBLE_TRANS_MAX_REACHED",
                                    "RANDOM_ACCESS_PROBLEM"],
                        Severity.CRITICAL, onset_ms=10.0, direction=Direction.UL,
                        params={"preamble_attempts": (6, 10), "preamble_trans_max": 6,
                                "ra_rnti": (1, 65535), "backoff_ms": (10, 80)}),
            LayerEffect(Layer.RRC, ["RRC_SETUP_REQUEST", "RRC_CONNECTION_FAILURE"],
                        Severity.HIGH, onset_ms=180.0, direction=Direction.UL,
                        params={"establishment_cause": "mo-Data",
                                "failure_reason": "randomAccessProblem"}),
        ],
        spec_refs=["TS 38.321 §5.1.4", "TS 38.321 §5.1.5", "TS 38.211 §6.3.3",
                   "TS 38.213 §8.1", "TS 38.331 §5.3.3"],
        kb_article="KB-MAC-003",
        narrative=(
            "The UE exhausted preambleTransMax without receiving a random access "
            "response. Because PRACH is the very first uplink transmission, nothing "
            "above MAC ever got started — the RRC failure is downstream of the RACH "
            "problem, not a separate fault."
        ),
        recommended_actions=[
            "Check the PRACH configuration index, root sequence and zeroCorrelationZoneConfig against the neighbour plan for collisions.",
            "Verify the RAR window length and whether responses are being sent but arriving late.",
            "Confirm the cell radius against the observed timing advance; a UE beyond the configured radius cannot complete RACH.",
            "Review PRACH power ramping (powerRampingStep, preambleReceivedTargetPower) if attempts show insufficient power.",
        ],
    ),

    # -- RLC origin ----------------------------------------------------------
    RootCause.RLC_RETX_EXHAUSTION: Scenario(
        root_cause=RootCause.RLC_RETX_EXHAUSTION,
        title="RLC maxRetxThreshold reached",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.CRITICAL,
        cascade=[
            LayerEffect(Layer.RLC, ["RLC_RETRANSMISSION", "T_POLL_RETRANSMIT_EXPIRY",
                                    "RLC_RETRANSMISSION", "MAX_RETX_THRESHOLD_REACHED"],
                        Severity.CRITICAL, onset_ms=0.0, direction=Direction.UL,
                        params={"sn": (0, 4095), "retx_count": (8, 12),
                                "max_retx_threshold": 8, "mode": "AM",
                                "t_poll_retransmit_ms": 80}),
            LayerEffect(Layer.RRC, ["RLF_INDICATION", "RRC_REESTABLISHMENT_REQUEST"],
                        Severity.CRITICAL, onset_ms=60.0, direction=Direction.UL,
                        params={"rlf_cause": "rlc-MaxNumRetx",
                                "reestablishment_cause": "otherFailure"}),
        ],
        spec_refs=["TS 38.322 §5.3.2", "TS 38.322 §5.2.3.1.4", "TS 38.331 §5.3.10.3",
                   "TS 38.331 §5.3.7"],
        kb_article="KB-RLC-001",
        narrative=(
            "RLC AM reached maxRetxThreshold, which per TS 38.322 §5.3.2 triggers an "
            "RLF indication to RRC. Crucially the PHY and MAC metrics stay within "
            "normal bounds throughout, so the retransmissions are not radio-driven — "
            "the poll/status exchange itself is failing."
        ),
        recommended_actions=[
            "Check whether PHY and MAC were healthy: if they were, the RLC retransmissions are not radio-driven.",
            "Review t-PollRetransmit and t-StatusProhibit; a status prohibit longer than the poll timer stalls the ARQ loop.",
            "Confirm maxRetxThreshold matches the intended bearer configuration for this DRB.",
            "Look for status PDUs being sent but lost in one direction only, which points at an asymmetric transport problem.",
        ],
    ),

    RootCause.RLC_REASSEMBLY_TIMEOUT: Scenario(
        root_cause=RootCause.RLC_REASSEMBLY_TIMEOUT,
        title="RLC t-Reassembly expiry on segmented SDU",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.RLC, ["RLC_SEGMENT_RECEIVED", "T_REASSEMBLY_START",
                                    "T_REASSEMBLY_EXPIRY", "RLC_SDU_DISCARD"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "so": (0, 1200),
                                "t_reassembly_ms": 50, "segments_missing": (1, 3),
                                "mode": "AM"}),
            LayerEffect(Layer.PDCP, ["PDCP_SDU_LOSS", "PDCP_T_REORDERING_EXPIRY"],
                        Severity.HIGH, onset_ms=55.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "t_reordering_ms": 100}),
            LayerEffect(Layer.SDAP, ["QOS_FLOW_DEGRADED"],
                        Severity.MEDIUM, onset_ms=70.0, direction=Direction.DL,
                        params={"qfi": (1, 9), "drb_id": (1, 4)}),
        ],
        spec_refs=["TS 38.322 §5.2.3.2", "TS 38.322 §7.3", "TS 38.323 §5.2.2.1",
                   "TS 38.323 §7.3"],
        kb_article="KB-RLC-002",
        narrative=(
            "A segmented RLC SDU never completed: t-Reassembly expired with segments "
            "still missing, so the partial SDU was discarded. PDCP then saw a gap and "
            "started its own reordering timer, which also expired — the loss is "
            "visible to the application as a dropped packet."
        ),
        recommended_actions=[
            "Check t-Reassembly against the observed round-trip time; a timer shorter than the retransmission cycle guarantees discards.",
            "Look at the segmentation pattern — very small segments increase the chance any one is lost.",
            "Verify the PDCP t-Reordering is longer than the RLC t-Reassembly, otherwise PDCP gives up before RLC can recover.",
            "Correlate with MAC HARQ: if HARQ is also failing, fix the radio first and this resolves downstream.",
        ],
        terminal=False,
    ),

    # -- PDCP origin ---------------------------------------------------------
    RootCause.PDCP_REORDERING_TIMEOUT: Scenario(
        root_cause=RootCause.PDCP_REORDERING_TIMEOUT,
        title="PDCP t-Reordering expiry (split bearer skew)",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.MEDIUM,
        cascade=[
            LayerEffect(Layer.PDCP, ["PDCP_PDU_RECEIVED", "PDCP_OUT_OF_ORDER",
                                     "PDCP_T_REORDERING_START", "PDCP_T_REORDERING_EXPIRY",
                                     "PDCP_SDU_DELIVERED_WITH_GAP"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"sn": (0, 4095), "count": (0, 100000),
                                "t_reordering_ms": 100, "reorder_depth": (10, 40),
                                "split_bearer": True, "leg": "secondary"}),
            LayerEffect(Layer.SDAP, ["QOS_FLOW_DEGRADED", "REFLECTIVE_QOS_UPDATE"],
                        Severity.LOW, onset_ms=30.0, direction=Direction.DL,
                        params={"qfi": (1, 9), "drb_id": (1, 4)}),
        ],
        spec_refs=["TS 38.323 §5.2.2.1", "TS 38.323 §7.3", "TS 38.323 §5.1",
                   "TS 38.300 §16.1.2"],
        kb_article="KB-PDCP-001",
        narrative=(
            "PDCP received PDUs out of order and t-Reordering expired before the gap "
            "closed. On a split bearer this usually means the two legs have different "
            "latency, so the secondary leg's PDUs arrive after PDCP has already given "
            "up waiting for them."
        ),
        recommended_actions=[
            "Compare the latency of the two legs of the split bearer; a large skew is the usual cause.",
            "Increase t-Reordering to cover the observed skew, or reduce the skew by rebalancing the split ratio.",
            "Check ul-DataSplitThreshold — a threshold that sends small volumes down both legs maximises reordering.",
            "If the bearer is not split, look for RLC out-of-order delivery instead (see KB-RLC-002).",
        ],
        terminal=False,
    ),

    RootCause.PDCP_INTEGRITY_FAILURE: Scenario(
        root_cause=RootCause.PDCP_INTEGRITY_FAILURE,
        title="PDCP integrity protection failure",
        procedure=ProcedureType.DATA_TRANSFER,
        severity=Severity.CRITICAL,
        cascade=[
            LayerEffect(Layer.PDCP, ["PDCP_PDU_RECEIVED", "INTEGRITY_CHECK_FAILURE",
                                     "PDCP_PDU_DISCARD"],
                        Severity.CRITICAL, onset_ms=0.0, direction=Direction.UL,
                        params={"sn": (0, 4095), "count": (0, 100000),
                                "integrity_algorithm": "NIA2", "mac_i_mismatch": True,
                                "bearer_id": (1, 4)}),
            LayerEffect(Layer.RRC, ["INTEGRITY_FAILURE_INDICATION",
                                    "RRC_CONNECTION_RELEASE"],
                        Severity.CRITICAL, onset_ms=25.0, direction=Direction.DL,
                        params={"release_cause": "other", "security_failure": True}),
        ],
        spec_refs=["TS 38.323 §5.8", "TS 38.323 §5.9", "TS 38.331 §5.3.4",
                   "TS 33.501 §6.5"],
        kb_article="KB-PDCP-002",
        narrative=(
            "The MAC-I on a received PDCP PDU did not match, so integrity "
            "verification failed and the PDU was discarded. Repeated failures on a "
            "signalling bearer are treated as a security event and the connection is "
            "released."
        ),
        recommended_actions=[
            "Determine whether the failures are on a signalling or data bearer; SRB failures are a security incident until ruled out.",
            "Check that the security algorithm and key set identifier agree between UE and gNB after the last key change.",
            "Look for a COUNT desynchronisation, which produces exactly this signature after a handover or re-establishment.",
            "If a single UE is affected, suspect that device; if many, suspect the key derivation or a false base station.",
        ],
    ),

    # -- SDAP origin ---------------------------------------------------------
    RootCause.SDAP_QOS_MAPPING_ERROR: Scenario(
        root_cause=RootCause.SDAP_QOS_MAPPING_ERROR,
        title="SDAP QoS flow to DRB mapping error",
        procedure=ProcedureType.BEARER_SETUP,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.SDAP, ["QOS_FLOW_ADDED", "QFI_TO_DRB_MAPPING_MISSING",
                                     "SDAP_PDU_DROPPED"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"qfi": (1, 9), "drb_id": 0, "default_drb": False,
                                "reflective_qos": True, "mapped": False}),
            LayerEffect(Layer.PDCP, ["PDCP_NO_BEARER"],
                        Severity.MEDIUM, onset_ms=12.0, direction=Direction.DL,
                        params={"bearer_id": 0}),
            LayerEffect(Layer.RRC, ["RRC_RECONFIGURATION",
                                    "RRC_RECONFIGURATION_FAILURE"],
                        Severity.HIGH, onset_ms=40.0, direction=Direction.DL,
                        params={"failure_reason": "invalidDrbConfig",
                                "transaction_id": (0, 3)}),
        ],
        spec_refs=["TS 37.324 §5.2", "TS 37.324 §5.3", "TS 38.331 §5.3.5.6",
                   "TS 38.300 §12.2"],
        kb_article="KB-SDAP-001",
        narrative=(
            "A QoS flow arrived with a QFI that has no DRB mapping configured, so "
            "SDAP had nowhere to send it and dropped the PDU. The reconfiguration "
            "that should have installed the mapping was itself rejected as invalid."
        ),
        recommended_actions=[
            "Compare the QFI list in the PDU session resource setup against the SDAP configuration actually installed.",
            "Verify a default DRB is configured; without one an unmapped QFI has no fallback.",
            "Check whether reflective QoS is enabled and whether the UE supports it in the negotiated release.",
            "Review the DRB configuration in the rejected RRCReconfiguration for the specific invalid field.",
        ],
    ),

    # -- RRC origin ----------------------------------------------------------
    RootCause.RRC_CONFIG_REJECT: Scenario(
        root_cause=RootCause.RRC_CONFIG_REJECT,
        title="RRC reconfiguration rejected by UE",
        procedure=ProcedureType.RRC_RECONFIGURATION,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.RRC, ["RRC_RECONFIGURATION",
                                    "RRC_RECONFIGURATION_FAILURE",
                                    "RRC_REESTABLISHMENT_REQUEST"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"transaction_id": (0, 3),
                                "failure_reason": "invalidConfiguration",
                                "reestablishment_cause": "reconfigurationFailure",
                                "bwp_id": (0, 3), "scell_count": (1, 4)}),
        ],
        spec_refs=["TS 38.331 §5.3.5.5", "TS 38.331 §5.3.5.8", "TS 38.331 §5.3.7",
                   "TS 38.306 §4.2"],
        kb_article="KB-RRC-001",
        narrative=(
            "The UE rejected the reconfiguration and fell back to re-establishment. "
            "The lower layers were healthy throughout, so this is a configuration "
            "compatibility problem rather than a radio one — the gNB asked for "
            "something this UE cannot do."
        ),
        recommended_actions=[
            "Compare the offered configuration against the UE capability report, field by field.",
            "Check whether the configuration uses a feature from a later release than the UE supports.",
            "Look at BWP and SCell configuration specifically; these are the most common sources of unsupported combinations.",
            "If many UEs of one model are affected, raise it with the device vendor as an interoperability defect.",
        ],
    ),

    RootCause.RRC_TIMER_EXPIRY: Scenario(
        root_cause=RootCause.RRC_TIMER_EXPIRY,
        title="RRC procedure timer expiry (no response)",
        procedure=ProcedureType.RRC_SETUP,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.RRC, ["RRC_SETUP_REQUEST", "T300_START",
                                    "RRC_SETUP_REQUEST", "T300_EXPIRY",
                                    "RRC_CONNECTION_FAILURE"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.UL,
                        params={"t300_ms": 1000, "attempts": (2, 5),
                                "establishment_cause": "mo-Signalling",
                                "failure_reason": "t300-Expiry"}),
        ],
        spec_refs=["TS 38.331 §5.3.3.7", "TS 38.331 §7.1", "TS 38.331 §5.3.3.5"],
        kb_article="KB-RRC-002",
        narrative=(
            "The UE sent RRCSetupRequest repeatedly and received no response at all — "
            "no setup, no reject. T300 expired on every attempt. The absence of any "
            "answer points at the gNB's processing or its transport towards the core, "
            "not at the radio, since the request itself was received."
        ),
        recommended_actions=[
            "Check whether the gNB received the requests: if it did, the fault is above the radio.",
            "Review gNB CPU and the NG interface state towards the AMF; a stalled core connection produces exactly this silence.",
            "Compare T300 against the gNB's actual processing latency percentiles.",
            "Check for admission control rejecting silently rather than sending an RRCReject.",
        ],
    ),

    # -- Handover ------------------------------------------------------------
    RootCause.HANDOVER_FAILURE: Scenario(
        root_cause=RootCause.HANDOVER_FAILURE,
        title="Handover failure at target cell",
        procedure=ProcedureType.HANDOVER,
        severity=Severity.HIGH,
        cascade=[
            LayerEffect(Layer.RRC, ["MEASUREMENT_REPORT", "RRC_RECONFIGURATION"],
                        Severity.INFO, onset_ms=0.0, direction=Direction.UL,
                        params={"meas_id": 1, "event": "A3",
                                "target_cell_id": (1, 200), "rsrp_target_dbm": (-105.0, -88.0)}),
            LayerEffect(Layer.PHY, ["PRACH_TRANSMISSION", "PRACH_NO_RESPONSE"],
                        Severity.HIGH, onset_ms=35.0, direction=Direction.UL,
                        params={"preamble_index": (0, 63), "target_cell": True,
                                "rsrp_dbm": (-118.0, -104.0)}),
            LayerEffect(Layer.MAC, ["RA_PREAMBLE_SENT", "RAR_WINDOW_EXPIRY",
                                    "PREAMBLE_TRANS_MAX_REACHED"],
                        Severity.CRITICAL, onset_ms=48.0, direction=Direction.UL,
                        params={"preamble_attempts": (6, 8), "preamble_trans_max": 6}),
            LayerEffect(Layer.RRC, ["T304_EXPIRY", "HANDOVER_FAILURE",
                                    "RRC_REESTABLISHMENT_REQUEST"],
                        Severity.CRITICAL, onset_ms=160.0, direction=Direction.UL,
                        params={"t304_ms": 150, "failure_stage": "target_random_access",
                                "reestablishment_cause": "handoverFailure"}),
        ],
        spec_refs=["TS 38.331 §5.3.5.5", "TS 38.331 §7.1 (T304)", "TS 38.321 §5.1.4",
                   "TS 38.213 §8.1", "TS 38.300 §9.2.3"],
        kb_article="KB-HO-001",
        narrative=(
            "The handover command was delivered and the UE attempted access to the "
            "target, but random access to the target cell never completed and T304 "
            "expired. The failure stage is target-cell random access — the source "
            "cell and the measurement report were both fine."
        ),
        recommended_actions=[
            "Identify the failure stage: measurement, command delivery, target RACH, or reconfiguration complete. Here it is target RACH.",
            "Check the target cell's PRACH configuration and whether a dedicated preamble was allocated and honoured.",
            "Verify the target cell was actually able to admit the UE — a full target rejects silently at RACH.",
            "Review the A3 offset and time-to-trigger; a late handover leaves too little margin for the target access to succeed.",
        ],
    ),

    # -- Capability ----------------------------------------------------------
    RootCause.UE_CAPABILITY_MISMATCH: Scenario(
        root_cause=RootCause.UE_CAPABILITY_MISMATCH,
        title="Configuration exceeds UE capability for the negotiated release",
        procedure=ProcedureType.RRC_RECONFIGURATION,
        severity=Severity.MEDIUM,
        cascade=[
            LayerEffect(Layer.RRC, ["UE_CAPABILITY_ENQUIRY", "UE_CAPABILITY_INFORMATION",
                                    "RRC_RECONFIGURATION", "RRC_RECONFIGURATION_FAILURE"],
                        Severity.HIGH, onset_ms=0.0, direction=Direction.DL,
                        params={"ue_release": "Rel-15", "requested_feature": "unknown",
                                "failure_reason": "capabilityMismatch",
                                "transaction_id": (0, 3)}),
        ],
        spec_refs=["TS 38.331 §5.6.1", "TS 38.306 §4.2", "TS 38.331 §5.3.5.8"],
        kb_article="KB-RRC-003",
        narrative=(
            "The gNB configured a feature the UE did not report support for. The "
            "capability exchange completed normally, so the information was "
            "available — the configuration simply did not respect it."
        ),
        recommended_actions=[
            "Diff the configured feature set against the UE capability information received moments earlier.",
            "Check the release the UE reported against the release of the feature being configured.",
            "Review any capability-override or forced-feature setting on the cell.",
            "If a whole device model is affected, add it to the capability exception list until the configuration is corrected.",
        ],
        terminal=False,
    ),
}


#: Root causes whose scenarios only make sense from a given release onward.
#: Used by the generator to avoid producing, say, an LTM failure in a Rel-16 log.
RELEASE_GATED: dict[RootCause, Release] = {}


def scenarios_for_release(release: Release) -> list[Scenario]:
    """Scenarios that are meaningful for *release*."""
    from nrcopilot.cem.releases import supports

    out: list[Scenario] = []
    for cause, scenario in SCENARIOS.items():
        gate = RELEASE_GATED.get(cause)
        if gate is not None and release.number < gate.number:
            continue
        if scenario.requires_capability and not supports(release, scenario.requires_capability):
            continue
        out.append(scenario)
    return out


def scenario_for(cause: RootCause) -> Scenario | None:
    return SCENARIOS.get(cause)


#: The nominal, healthy flow for each procedure — what a successful session
#: looks like. The Feature Analyzer checks real sessions against these.
NOMINAL_FLOWS: dict[ProcedureType, list[tuple[Layer, str]]] = {
    ProcedureType.RRC_SETUP: [
        (Layer.PHY, "PRACH_TRANSMISSION"),
        (Layer.MAC, "RA_PREAMBLE_SENT"),
        (Layer.MAC, "RAR_RECEIVED"),
        (Layer.RRC, "RRC_SETUP_REQUEST"),
        (Layer.RRC, "RRC_SETUP"),
        (Layer.RRC, "RRC_SETUP_COMPLETE"),
        (Layer.PDCP, "PDCP_ENTITY_ESTABLISHED"),
        (Layer.RLC, "RLC_ENTITY_ESTABLISHED"),
    ],
    ProcedureType.RRC_RECONFIGURATION: [
        (Layer.RRC, "RRC_RECONFIGURATION"),
        (Layer.PDCP, "PDCP_ENTITY_RECONFIGURED"),
        (Layer.RLC, "RLC_ENTITY_RECONFIGURED"),
        (Layer.MAC, "MAC_RECONFIGURED"),
        (Layer.RRC, "RRC_RECONFIGURATION_COMPLETE"),
    ],
    ProcedureType.HANDOVER: [
        (Layer.RRC, "MEASUREMENT_REPORT"),
        (Layer.RRC, "RRC_RECONFIGURATION"),
        (Layer.PHY, "PRACH_TRANSMISSION"),
        (Layer.MAC, "RA_PREAMBLE_SENT"),
        (Layer.MAC, "RAR_RECEIVED"),
        (Layer.RRC, "RRC_RECONFIGURATION_COMPLETE"),
        (Layer.PDCP, "PDCP_DATA_RECOVERY"),
    ],
    ProcedureType.RANDOM_ACCESS: [
        (Layer.PHY, "PRACH_TRANSMISSION"),
        (Layer.MAC, "RA_PREAMBLE_SENT"),
        (Layer.MAC, "RAR_RECEIVED"),
        (Layer.MAC, "MSG3_TRANSMITTED"),
        (Layer.MAC, "CONTENTION_RESOLVED"),
    ],
    ProcedureType.BEARER_SETUP: [
        (Layer.RRC, "RRC_RECONFIGURATION"),
        (Layer.SDAP, "QOS_FLOW_ADDED"),
        (Layer.SDAP, "QFI_TO_DRB_MAPPED"),
        (Layer.PDCP, "PDCP_ENTITY_ESTABLISHED"),
        (Layer.RLC, "RLC_ENTITY_ESTABLISHED"),
        (Layer.RRC, "RRC_RECONFIGURATION_COMPLETE"),
    ],
    ProcedureType.DATA_TRANSFER: [
        (Layer.SDAP, "SDAP_PDU"),
        (Layer.PDCP, "PDCP_PDU_RECEIVED"),
        (Layer.RLC, "RLC_PDU"),
        (Layer.MAC, "MAC_PDU"),
        (Layer.PHY, "PDSCH_DECODE_OK"),
    ],
}
