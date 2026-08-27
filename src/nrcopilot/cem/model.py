"""The Common Event Model.

Section 2 of the design brief identifies the central problem: gNodeB logs are
vendor-specific, and no LLM should be asked to interpret raw Ericsson, Nokia,
Samsung, Huawei, OAI or srsRAN text directly. Every parser therefore normalises
into *one* structure, defined here, and every module downstream — rules,
correlation, ML, RAG, LLM — consumes only this.

The consequence is that adding a vendor is a parser, not a rewrite. Nothing
after ingestion knows or cares which vendor produced a line.

Layer vocabulary and message names follow the NR user-plane stack in TS 38.300,
with per-layer detail from TS 38.331 (RRC), TS 38.323 (PDCP), TS 38.322 (RLC),
TS 38.321 (MAC) and the 38.211/212/213/214/215 physical-layer set.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from nrcopilot.cem.releases import Release


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Layer(str, Enum):
    """Protocol layer, ordered top-down as the stack in TS 38.300 §4.4.

    The ordering matters: the correlation engine walks it to decide whether an
    anomaly at one layer is upstream or downstream of another.
    """

    APP = "APP"
    NAS = "NAS"
    RRC = "RRC"
    SDAP = "SDAP"
    PDCP = "PDCP"
    RLC = "RLC"
    MAC = "MAC"
    PHY = "PHY"
    OAM = "OAM"

    @property
    def depth(self) -> int:
        """Position in the stack; higher means closer to the radio."""
        return _LAYER_DEPTH[self]


_LAYER_DEPTH: dict[Layer, int] = {
    Layer.APP: 0,
    Layer.NAS: 1,
    Layer.RRC: 2,
    Layer.SDAP: 3,
    Layer.PDCP: 4,
    Layer.RLC: 5,
    Layer.MAC: 6,
    Layer.PHY: 7,
    Layer.OAM: 8,
}

#: The user-plane chain the correlation engine walks, top to bottom.
STACK_ORDER: list[Layer] = [
    Layer.RRC, Layer.SDAP, Layer.PDCP, Layer.RLC, Layer.MAC, Layer.PHY
]


class Direction(str, Enum):
    DL = "DL"
    UL = "UL"
    NA = "NA"


class Severity(str, Enum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}[self.value]

    @property
    def icon(self) -> str:
        return {"INFO": "⚪", "LOW": "🔵", "MEDIUM": "🟡",
                "HIGH": "🟠", "CRITICAL": "🔴"}[self.value]


class LayerHealth(str, Enum):
    """Per-layer verdict rendered as the coloured strip in the UI."""

    OK = "OK"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"

    @property
    def icon(self) -> str:
        return {"OK": "🟢", "DEGRADED": "🟠", "FAILED": "🔴", "UNKNOWN": "⚪"}[self.value]

    @property
    def mark(self) -> str:
        """Compact glyph for the RRC → PDCP → RLC → MAC → PHY strip."""
        return {"OK": "✓", "DEGRADED": "⚠", "FAILED": "✗", "UNKNOWN": "·"}[self.value]


class Vendor(str, Enum):
    ERICSSON = "ericsson"
    NOKIA = "nokia"
    SAMSUNG = "samsung"
    HUAWEI = "huawei"
    OAI = "oai"
    SRSRAN = "srsran"
    GENERIC = "generic"
    UNKNOWN = "unknown"


class ProcedureType(str, Enum):
    """End-to-end procedures the Feature Analyzer can check."""

    RRC_SETUP = "RRC_SETUP"
    RRC_RECONFIGURATION = "RRC_RECONFIGURATION"
    RRC_REESTABLISHMENT = "RRC_REESTABLISHMENT"
    HANDOVER = "HANDOVER"
    CONDITIONAL_HANDOVER = "CONDITIONAL_HANDOVER"
    RANDOM_ACCESS = "RANDOM_ACCESS"
    BEARER_SETUP = "BEARER_SETUP"
    DATA_TRANSFER = "DATA_TRANSFER"
    RRC_RELEASE = "RRC_RELEASE"
    UNKNOWN = "UNKNOWN"


class RootCause(str, Enum):
    """Root-cause taxonomy — the supervised target of the RCA classifier.

    Every member maps onto a fault scenario in the synthetic generator, a rule
    family in the rule engine, and a runbook in the knowledge base. That
    three-way correspondence is what makes deterministic retrieval routing
    possible.
    """

    NONE = "NONE"
    PHY_RADIO_DEGRADATION = "PHY_RADIO_DEGRADATION"
    PHY_INTERFERENCE = "PHY_INTERFERENCE"
    MAC_HARQ_FAILURE = "MAC_HARQ_FAILURE"
    MAC_SCHEDULING_STARVATION = "MAC_SCHEDULING_STARVATION"
    RACH_FAILURE = "RACH_FAILURE"
    RLC_RETX_EXHAUSTION = "RLC_RETX_EXHAUSTION"
    RLC_REASSEMBLY_TIMEOUT = "RLC_REASSEMBLY_TIMEOUT"
    PDCP_REORDERING_TIMEOUT = "PDCP_REORDERING_TIMEOUT"
    PDCP_INTEGRITY_FAILURE = "PDCP_INTEGRITY_FAILURE"
    SDAP_QOS_MAPPING_ERROR = "SDAP_QOS_MAPPING_ERROR"
    RRC_CONFIG_REJECT = "RRC_CONFIG_REJECT"
    RRC_TIMER_EXPIRY = "RRC_TIMER_EXPIRY"
    HANDOVER_FAILURE = "HANDOVER_FAILURE"
    UE_CAPABILITY_MISMATCH = "UE_CAPABILITY_MISMATCH"

    @property
    def primary_layer(self) -> Layer:
        """Which layer this cause originates in."""
        return _CAUSE_LAYER.get(self, Layer.OAM)


_CAUSE_LAYER: dict[RootCause, Layer] = {
    RootCause.PHY_RADIO_DEGRADATION: Layer.PHY,
    RootCause.PHY_INTERFERENCE: Layer.PHY,
    RootCause.MAC_HARQ_FAILURE: Layer.MAC,
    RootCause.MAC_SCHEDULING_STARVATION: Layer.MAC,
    RootCause.RACH_FAILURE: Layer.MAC,
    RootCause.RLC_RETX_EXHAUSTION: Layer.RLC,
    RootCause.RLC_REASSEMBLY_TIMEOUT: Layer.RLC,
    RootCause.PDCP_REORDERING_TIMEOUT: Layer.PDCP,
    RootCause.PDCP_INTEGRITY_FAILURE: Layer.PDCP,
    RootCause.SDAP_QOS_MAPPING_ERROR: Layer.SDAP,
    RootCause.RRC_CONFIG_REJECT: Layer.RRC,
    RootCause.RRC_TIMER_EXPIRY: Layer.RRC,
    RootCause.HANDOVER_FAILURE: Layer.RRC,
    RootCause.UE_CAPABILITY_MISMATCH: Layer.RRC,
    RootCause.NONE: Layer.OAM,
}


# ---------------------------------------------------------------------------
# The event
# ---------------------------------------------------------------------------


class CEMEvent(BaseModel):
    """One normalised protocol event — the atom of the whole system.

    Whatever the vendor wrote, it arrives here as this. The ``parameters``
    mapping carries layer-specific detail (HARQ id, RLC SN, SINR, MCS…) without
    forcing every layer's fields into the top level.
    """

    model_config = ConfigDict(use_enum_values=True)

    timestamp: datetime = Field(..., description="UTC event time")
    layer: Layer
    direction: Direction = Direction.NA
    message: str = Field(..., description="Protocol message or event name")

    ue_id: str | None = Field(None, description="UE identity as logged (C-RNTI, UE index)")
    cell_id: str | None = None
    gnb_id: str | None = None
    du_id: str | None = None

    severity: Severity = Severity.INFO
    procedure: ProcedureType | None = None
    transaction_id: int | None = None

    #: Layer-specific payload. Keys are documented per layer in the parsers.
    parameters: dict[str, Any] = Field(default_factory=dict)

    #: Provenance — kept so every finding can be traced to the original line.
    raw_log: str = ""
    source_file: str = ""
    line_number: int | None = None
    vendor: Vendor = Vendor.UNKNOWN
    release: Release = Release.AUTO

    # -- convenience ----------------------------------------------------

    def param(self, key: str, default: Any = None) -> Any:
        return self.parameters.get(key, default)

    def numeric(self, key: str) -> float | None:
        """Read a parameter as a float, or ``None`` if absent/unparseable."""
        value = self.parameters.get(key)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @property
    def is_failure(self) -> bool:
        return Severity(self.severity).rank >= Severity.HIGH.rank

    def short(self) -> str:
        """One-line rendering used in timelines and evidence lists."""
        ts = self.timestamp.strftime("%H:%M:%S.%f")[:-3]
        ue = f" UE={self.ue_id}" if self.ue_id else ""
        return f"{ts} [{self.layer}] {self.message}{ue}"


# ---------------------------------------------------------------------------
# Aggregates
# ---------------------------------------------------------------------------


class UESession(BaseModel):
    """All events for one UE within one analysis window.

    This is the unit of root-cause analysis: the question "why did UE 12345
    fail" resolves to exactly one of these.
    """

    model_config = ConfigDict(use_enum_values=True)

    session_id: str
    ue_id: str
    cell_id: str | None = None
    gnb_id: str | None = None
    start_time: datetime
    end_time: datetime
    procedure: ProcedureType = ProcedureType.UNKNOWN
    n_events: int = 0
    layers_seen: list[Layer] = Field(default_factory=list)
    outcome: str = "UNKNOWN"
    #: Ground truth when the data came from the generator; empty for real logs.
    label: RootCause | None = None

    @property
    def duration_ms(self) -> float:
        return (self.end_time - self.start_time).total_seconds() * 1000.0


class LayerStatus(BaseModel):
    """Health of one layer, with the reasons behind the verdict."""

    model_config = ConfigDict(use_enum_values=True)

    layer: Layer
    health: LayerHealth = LayerHealth.UNKNOWN
    score: float = Field(1.0, description="1.0 healthy, 0.0 failed")
    n_events: int = 0
    n_errors: int = 0
    findings: list[str] = Field(default_factory=list)
    key_metrics: dict[str, Any] = Field(default_factory=dict)

    def render(self) -> str:
        return f"{LayerHealth(self.health).icon} {self.layer}"


class Finding(BaseModel):
    """One rule-engine result — a deterministic, citable observation."""

    model_config = ConfigDict(use_enum_values=True)

    rule_id: str
    title: str
    layer: Layer
    severity: Severity
    description: str
    #: Timestamps of the events that triggered it, for the timeline.
    evidence_event_indices: list[int] = Field(default_factory=list)
    metric_value: float | None = None
    threshold: float | None = None
    spec_refs: list[str] = Field(default_factory=list)
    release_scope: list[Release] = Field(default_factory=list)
    suggests: RootCause | None = None

    def render(self) -> str:
        return f"{Severity(self.severity).icon} [{self.rule_id}] {self.title}"


class Evidence(BaseModel):
    """A citable fact shown to the operator and given to the LLM."""

    model_config = ConfigDict(use_enum_values=True)

    index: int = Field(..., description="1-based ordinal used for [n] citations")
    kind: str = Field(..., description="log | metric | rule | correlation | spec | model")
    layer: Layer | None = None
    timestamp: datetime | None = None
    detail: str
    source: str = ""
    score: float = 0.0
    spec_ref: str | None = None

    def render(self) -> str:
        ts = self.timestamp.strftime("%H:%M:%S.%f")[:-3] + "  " if self.timestamp else ""
        ref = f"  (ref: {self.spec_ref})" if self.spec_ref else ""
        return f"[{self.index}] {ts}{self.detail}{ref}"


class CorrelationChain(BaseModel):
    """The cross-layer causality chain — section 4 of the design brief."""

    model_config = ConfigDict(use_enum_values=True)

    origin_layer: Layer
    chain: list[dict[str, Any]] = Field(
        default_factory=list, description="Ordered hops, each with layer, observation, time"
    )
    narrative: str = ""
    downstream_layers: list[Layer] = Field(default_factory=list)
    confidence: float = 0.0

    def render(self) -> str:
        return " → ".join(str(hop.get("layer")) for hop in self.chain)


def _value(item: Any) -> str:
    """Render an enum or a raw string as its value.

    ``use_enum_values=True`` means these fields normally hold plain strings, but
    a result assembled in Python may still carry the enum member. Formatting it
    directly produces "RootCause.RACH_FAILURE" in a report meant for an
    engineer, so every user-facing render goes through here.
    """
    return item.value if hasattr(item, "value") else str(item)


class RCAResult(BaseModel):
    """The complete analysis for one question — what the API returns."""

    model_config = ConfigDict(use_enum_values=True)

    question: str
    ue_id: str | None = None
    cell_id: str | None = None
    session_id: str | None = None
    release: Release = Release.AUTO
    release_source: str = Field("default", description="How the release was chosen")

    severity: Severity = Severity.INFO
    root_cause: RootCause = RootCause.NONE
    root_cause_text: str = ""
    confidence: float = 0.0
    #: Ranked alternatives as ``{"root_cause": str, "probability": float}``.
    #: Typed as ``Any`` because the rows are heterogeneous — a ``dict[str, float]``
    #: annotation makes pydantic warn on every serialisation of the label.
    cause_probabilities: list[dict[str, Any]] = Field(default_factory=list)

    explanation: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    layer_status: list[LayerStatus] = Field(default_factory=list)
    correlation: CorrelationChain | None = None
    timeline: list[dict[str, Any]] = Field(default_factory=list)

    spec_refs: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)

    anomaly_score: float | None = None
    is_anomalous: bool | None = None

    llm_provider: str = "deterministic"
    latency_ms: float = 0.0
    evidence_available: bool = False
    spec_reference_available: bool = False

    #: Per-step timings and decisions from the orchestrator. This is the audit
    #: trail: an engineer who disagrees with an answer can see which step
    #: produced it, and an operator can see where the latency went.
    trace: dict[str, Any] = Field(default_factory=dict)

    #: Whether the generated narrative stayed inside the evidence it was given.
    #: Surfaced rather than hidden — an ungrounded answer that admits it is
    #: ungrounded is safe; one that does not is the worst output this system
    #: can produce.
    grounding: dict[str, Any] = Field(default_factory=dict)

    def layer_strip(self) -> str:
        """`RRC → SDAP → PDCP → RLC → MAC → PHY` with health marks beneath."""
        by_layer = {s.layer: s for s in self.layer_status}
        names, marks = [], []
        for layer in STACK_ORDER:
            status = by_layer.get(layer.value) or by_layer.get(layer)
            names.append(f"{layer.value:^6}")
            health = LayerHealth(status.health) if status else LayerHealth.UNKNOWN
            marks.append(f"{health.mark:^6}")
        return " → ".join(names) + "\n" + "   ".join(marks)

    def to_markdown(self) -> str:
        """Render in the report shape section 10 of the brief specifies."""
        sev = Severity(self.severity)
        lines = [
            f"**Severity:** {sev.icon} {sev.value}",
            "",
            f"**Root Cause:** {_value(self.root_cause)}",
            "",
            self.root_cause_text,
            "",
            "**Layer status**",
            "```",
            self.layer_strip(),
            "```",
            "",
        ]
        if self.explanation:
            lines += ["**Detailed explanation**", self.explanation, ""]

        lines.append("**Evidence**")
        if self.evidence:
            lines += [f"{e.index}. {e.detail}" for e in self.evidence]
        else:
            lines.append("1. No corroborating evidence was found.")
        lines.append("")

        if self.correlation and self.correlation.chain:
            lines += ["**Cross-layer interpretation**", "```",
                      self.correlation.render(), "```",
                      self.correlation.narrative, ""]

        lines.append("**Recommended action**")
        lines += [f"- {a}" for a in self.recommended_actions] or ["- Escalate for manual review."]
        lines.append("")

        if self.spec_refs:
            lines += ["**3GPP references**", ", ".join(self.spec_refs), ""]

        lines += [
            f"**Confidence:** {self.confidence:.0%}",
            f"**Evidence available:** {'YES' if self.evidence_available else 'NO'}",
            f"**Spec reference available:** {'YES' if self.spec_reference_available else 'NO'}",
            f"**Release applied:** {self.release} ({self.release_source})",
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# API contracts
# ---------------------------------------------------------------------------


class AnalyzeRequest(BaseModel):
    """POST /api/v1/analyze — ask a question about an uploaded log set."""

    question: str = Field(..., min_length=3,
                          examples=["Why did UE 12345 fail during RRC Reconfiguration?"])
    upload_id: str | None = Field(None, description="Which uploaded log set to analyse")
    ue_id: str | None = None
    cell_id: str | None = None
    release: str = Field("auto", description="auto | Rel-15 … Rel-19")
    top_k: int = Field(6, ge=1, le=20)


class FeatureAnalysisRequest(BaseModel):
    """POST /api/v1/feature — run a procedure conformance check."""

    procedure: str = Field(..., examples=["HANDOVER"])
    upload_id: str | None = None
    ue_id: str | None = None
    release: str = "auto"
