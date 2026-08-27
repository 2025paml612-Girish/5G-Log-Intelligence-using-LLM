"""Cross-layer feature extraction: CEM events → a fixed numeric vector.

This is the contract between the log world and the model world, and it is
deliberately written once and used by training, evaluation and serving alike.
Training/serving skew is the classic way an ML pipeline degrades silently in
production, and the only reliable defence is that both paths call the same
function — which is what ``extract_features`` is.

**What the features encode.** The design brief's central insight is that a
fault at one layer shows up as symptoms at every layer above it. The feature
vector therefore captures, per layer:

* volume and error counts (how much happened, how much went wrong),
* the characteristic metrics of that layer (SINR at PHY, HARQ rate at MAC …),
* and — the important part — **timing**: how early each layer's first anomaly
  occurred relative to the session.

That last group is what lets a model learn what the correlation engine reasons
about explicitly: the layer that broke first is usually the layer that broke.

Every feature is finite and NaN-free by construction. Missing measurements are
encoded with an explicit sentinel *and* a companion presence flag, so "no RSRP
was logged" is a distinguishable state rather than a silently imputed value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from nrcopilot.cem.model import STACK_ORDER, CEMEvent, Layer, ProcedureType, Severity
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import safe_div

log = get_logger(__name__)

#: Sentinel for "this metric was never logged". Chosen far outside every
#: physical range so a tree model can split it off cleanly, and paired with an
#: explicit ``*_present`` flag so no model has to infer that meaning.
MISSING = -999.0

#: Message fragments that mark an error at each layer. Kept here rather than in
#: the rule engine because features must stay stable even as rules are retuned.
_ERROR_MARKERS = (
    "FAIL", "FAILURE", "REJECT", "ERROR", "TIMEOUT", "EXPIRY", "EXPIRED",
    "NACK", "RETRANSMISSION", "RLF", "ABORT", "DISCARD", "LOST", "MAX",
)

_PHY_METRICS = ("sinr_db", "rsrp_dbm", "rsrq_db", "cqi", "mcs", "bler")
_MAC_METRICS = ("prb_util_pct", "phr_db", "preamble_attempts", "harq_process_id")
_RLC_METRICS = ("retx_count", "sn")
_PDCP_METRICS = ("reorder_depth", "count")


def _is_error(event: CEMEvent) -> bool:
    upper = event.message.upper()
    if any(marker in upper for marker in _ERROR_MARKERS):
        return True
    return Severity(event.severity).rank >= Severity.HIGH.rank


def _stats(values: list[float]) -> dict[str, float]:
    """min / max / mean / last / slope, with an explicit presence flag.

    ``slope`` matters more than it looks: a SINR that is *falling* through the
    session is a different fault from one that is merely low, and a single
    aggregate cannot tell them apart.
    """
    if not values:
        return {
            "min": MISSING, "max": MISSING, "mean": MISSING,
            "last": MISSING, "slope": 0.0, "present": 0.0,
        }
    arr = np.asarray(values, dtype=np.float64)
    slope = 0.0
    if arr.size >= 3:
        x = np.arange(arr.size, dtype=np.float64)
        denom = float(((x - x.mean()) ** 2).sum())
        if denom > 0:
            slope = float(((x - x.mean()) * (arr - arr.mean())).sum() / denom)
    return {
        "min": float(arr.min()),
        "max": float(arr.max()),
        "mean": float(arr.mean()),
        "last": float(arr[-1]),
        "slope": slope,
        "present": 1.0,
    }


@dataclass(slots=True)
class FeatureVector:
    """A named feature vector — names travel with values, always."""

    names: list[str]
    values: list[float]

    def as_array(self) -> np.ndarray:
        return np.asarray(self.values, dtype=np.float32)

    def as_dict(self) -> dict[str, float]:
        return dict(zip(self.names, self.values, strict=True))

    def top(self, n: int = 10) -> list[tuple[str, float]]:
        pairs = [(k, v) for k, v in self.as_dict().items() if v not in (0.0, MISSING)]
        return sorted(pairs, key=lambda kv: -abs(kv[1]))[:n]


def _numeric(events: list[CEMEvent], key: str) -> list[float]:
    out: list[float] = []
    for event in events:
        value = event.numeric(key)
        if value is not None and np.isfinite(value):
            out.append(float(value))
    return out


def extract_features(events: list[CEMEvent]) -> FeatureVector:
    """Build the cross-layer feature vector for one UE session."""
    names: list[str] = []
    values: list[float] = []

    def put(name: str, value: float) -> None:
        names.append(name)
        values.append(0.0 if value is None or not np.isfinite(value) else float(value))

    events = sorted(events, key=lambda e: e.timestamp)
    n_events = len(events)

    # -- session shape ----------------------------------------------------
    if n_events >= 2:
        duration = (events[-1].timestamp - events[0].timestamp).total_seconds()
    else:
        duration = 0.0
    put("session_n_events", float(n_events))
    put("session_duration_s", max(0.0, duration))
    put("session_event_rate", safe_div(n_events, max(duration, 1e-3)))

    errors = [e for e in events if _is_error(e)]
    put("session_n_errors", float(len(errors)))
    put("session_error_ratio", safe_div(len(errors), n_events))
    put("session_n_layers", float(len({Layer(e.layer) for e in events})))

    for severity in (Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL):
        count = sum(1 for e in events if Severity(e.severity) is severity)
        put(f"session_n_{severity.value.lower()}", float(count))

    # -- per-layer block --------------------------------------------------
    start = events[0].timestamp if events else None
    for layer in STACK_ORDER:
        prefix = f"{layer.value.lower()}_"
        layer_events = [e for e in events if Layer(e.layer) is layer]
        layer_errors = [e for e in layer_events if _is_error(e)]

        put(prefix + "n_events", float(len(layer_events)))
        put(prefix + "n_errors", float(len(layer_errors)))
        put(prefix + "error_ratio", safe_div(len(layer_errors), len(layer_events)))
        put(prefix + "share_of_session", safe_div(len(layer_events), n_events))

        # Timing — the cross-layer signal. Normalised into [0, 1] over the
        # session so it is comparable across sessions of different lengths.
        if layer_errors and start is not None and duration > 0:
            first = (layer_errors[0].timestamp - start).total_seconds()
            put(prefix + "first_error_frac", min(1.0, max(0.0, first / duration)))
            put(prefix + "first_error_s", first)
            put(prefix + "has_error", 1.0)
        else:
            put(prefix + "first_error_frac", 1.0 if not layer_errors else 0.0)
            put(prefix + "first_error_s", MISSING if not layer_errors else 0.0)
            put(prefix + "has_error", 1.0 if layer_errors else 0.0)

    # -- PHY metrics ------------------------------------------------------
    phy = [e for e in events if Layer(e.layer) is Layer.PHY]
    for metric in _PHY_METRICS:
        for stat, value in _stats(_numeric(phy, metric)).items():
            put(f"phy_{metric}_{stat}", value)

    # -- MAC metrics ------------------------------------------------------
    mac = [e for e in events if Layer(e.layer) is Layer.MAC]
    harq_retx = sum(1 for e in mac if "HARQ_RETRANSMISSION" in e.message.upper()
                    or "HARQ_NACK" in e.message.upper())
    put("mac_harq_retx_events", float(harq_retx))
    put("mac_harq_retx_rate", safe_div(harq_retx, len(mac)))
    put("mac_harq_max_reached",
        1.0 if any("MAX" in e.message.upper() and "HARQ" in e.message.upper() for e in mac) else 0.0)

    # HARQ process concentration: retransmissions piled on one process ID with
    # healthy radio is a node defect, not a radio problem (TS 38.212 §5.4.2).
    process_ids = [int(v) for v in _numeric(mac, "harq_process_id")]
    if process_ids:
        counts = np.bincount(np.asarray(process_ids, dtype=np.int64))
        put("mac_harq_process_concentration", float(counts.max() / max(1, counts.sum())))
        put("mac_harq_distinct_processes", float(int((counts > 0).sum())))
    else:
        put("mac_harq_process_concentration", 0.0)
        put("mac_harq_distinct_processes", 0.0)

    rach = [e for e in mac if "RACH" in e.message.upper() or "PREAMBLE" in e.message.upper()
            or "MSG" in e.message.upper() or "RAR" in e.message.upper()]
    put("mac_n_rach_events", float(len(rach)))
    put("mac_rar_received",
        1.0 if any("RAR" in e.message.upper() or "MSG2" in e.message.upper() for e in rach) else 0.0)
    put("mac_msg3_sent", 1.0 if any("MSG3" in e.message.upper() for e in rach) else 0.0)
    put("mac_contention_resolved",
        1.0 if any("MSG4" in e.message.upper() or "CONTENTION_RESOLUTION" in e.message.upper()
                   for e in rach) else 0.0)
    put("mac_n_scheduling_requests",
        float(sum(1 for e in mac if "SCHEDULING_REQUEST" in e.message.upper()
                  or e.message.upper() == "SR")))
    for metric in _MAC_METRICS:
        for stat, value in _stats(_numeric(mac, metric)).items():
            put(f"mac_{metric}_{stat}", value)

    # -- RLC metrics ------------------------------------------------------
    rlc = [e for e in events if Layer(e.layer) is Layer.RLC]
    rlc_retx = sum(1 for e in rlc if "RETRANSMISSION" in e.message.upper()
                   or "NACK" in e.message.upper())
    put("rlc_retx_events", float(rlc_retx))
    put("rlc_retx_rate", safe_div(rlc_retx, len(rlc)))
    put("rlc_max_retx_reached",
        1.0 if any("MAX_RETX" in e.message.upper() or "MAXRETX" in e.message.upper()
                   for e in rlc) else 0.0)
    put("rlc_reassembly_timeout",
        1.0 if any("REASSEMBL" in e.message.upper() for e in rlc) else 0.0)
    put("rlc_poll_retransmit",
        1.0 if any("POLL" in e.message.upper() for e in rlc) else 0.0)
    for metric in _RLC_METRICS:
        for stat, value in _stats(_numeric(rlc, metric)).items():
            put(f"rlc_{metric}_{stat}", value)

    # -- PDCP metrics -----------------------------------------------------
    pdcp = [e for e in events if Layer(e.layer) is Layer.PDCP]
    put("pdcp_integrity_failures",
        float(sum(1 for e in pdcp if "INTEGRITY" in e.message.upper())))
    put("pdcp_reorder_timeouts",
        float(sum(1 for e in pdcp if "REORDER" in e.message.upper()
                  and ("TIMEOUT" in e.message.upper() or "EXPIR" in e.message.upper()))))
    put("pdcp_discards",
        float(sum(1 for e in pdcp if "DISCARD" in e.message.upper())))
    put("pdcp_split_bearer",
        1.0 if any("SPLIT" in e.message.upper() for e in pdcp) else 0.0)
    for metric in _PDCP_METRICS:
        for stat, value in _stats(_numeric(pdcp, metric)).items():
            put(f"pdcp_{metric}_{stat}", value)

    # -- SDAP metrics -----------------------------------------------------
    sdap = [e for e in events if Layer(e.layer) is Layer.SDAP]
    qfis = {e.param("qfi") for e in sdap if e.param("qfi") is not None}
    drbs = {e.param("drb_id") for e in sdap if e.param("drb_id") is not None}
    put("sdap_n_qfi", float(len(qfis)))
    put("sdap_n_drb", float(len(drbs)))
    put("sdap_flows_per_drb", safe_div(len(qfis), max(1, len(drbs))))
    put("sdap_mapping_events",
        float(sum(1 for e in sdap if "MAP" in e.message.upper())))
    put("sdap_default_drb",
        1.0 if any("DEFAULT" in e.message.upper() for e in sdap) else 0.0)

    # -- RRC procedure markers --------------------------------------------
    rrc = [e for e in events if Layer(e.layer) is Layer.RRC]
    markers = {
        "rrc_setup_request": ("RRCSETUPREQUEST",),
        "rrc_setup": ("RRCSETUP",),
        "rrc_setup_complete": ("RRCSETUPCOMPLETE",),
        "rrc_reject": ("RRCREJECT",),
        "rrc_reconfiguration": ("RRCRECONFIGURATION",),
        "rrc_reconfig_complete": ("RRCRECONFIGURATIONCOMPLETE",),
        "rrc_reestablishment": ("RRCREESTABLISHMENT",),
        "rrc_release": ("RRCRELEASE",),
        "rrc_rlf": ("RLF", "RADIO_LINK_FAILURE", "RADIOLINKFAILURE"),
        "rrc_handover": ("HANDOVER", "RECONFIGURATIONWITHSYNC", "MOBILITYFROMNR"),
        "rrc_measurement_report": ("MEASUREMENTREPORT",),
        "rrc_security_mode": ("SECURITYMODE",),
        "rrc_capability": ("UECAPABILITY",),
    }
    for name, needles in markers.items():
        present = any(any(n in e.message.upper() for n in needles) for e in rrc)
        put(name, 1.0 if present else 0.0)

    timers = ("T300", "T301", "T304", "T310", "T311", "T319")
    for timer in timers:
        expired = any(timer in e.message.upper() and
                      ("EXPIR" in e.message.upper() or "TIMEOUT" in e.message.upper())
                      for e in events)
        put(f"timer_{timer.lower()}_expiry", 1.0 if expired else 0.0)

    # -- procedure one-hot ------------------------------------------------
    procedures = {ProcedureType(e.procedure) for e in events if e.procedure}
    for procedure in ProcedureType:
        put(f"proc_{procedure.value.lower()}", 1.0 if procedure in procedures else 0.0)

    # -- cross-layer summary ----------------------------------------------
    # The single most diagnostic scalar in the whole vector: the stack depth of
    # the layer whose first error came earliest. 6 = PHY, 1 = RRC, 0 = none.
    earliest_layer_depth = 0.0
    earliest_time = None
    for layer in STACK_ORDER:
        layer_errors = [e for e in events if Layer(e.layer) is layer and _is_error(e)]
        if not layer_errors:
            continue
        when = layer_errors[0].timestamp
        # Ties break toward the deeper layer, because causation runs upward.
        if earliest_time is None or when < earliest_time or (
            when == earliest_time and layer.depth > earliest_layer_depth
        ):
            earliest_time = when
            earliest_layer_depth = float(layer.depth)
    put("xlayer_earliest_error_depth", earliest_layer_depth)
    put("xlayer_n_layers_with_errors",
        float(sum(1 for layer in STACK_ORDER
                  if any(Layer(e.layer) is layer and _is_error(e) for e in events))))

    return FeatureVector(names=names, values=values)


def feature_names() -> list[str]:
    """The canonical feature order, derived from the extractor itself.

    Deriving the schema rather than hard-coding it means the two can never
    drift apart — a mismatch would otherwise surface as silently wrong
    predictions rather than as an error.
    """
    return extract_features([]).names


def features_to_matrix(sessions: list[list[CEMEvent]]) -> tuple[np.ndarray, list[str]]:
    """Feature matrix for a batch of sessions, with a schema consistency check."""
    if not sessions:
        return np.zeros((0, len(feature_names())), dtype=np.float32), feature_names()

    vectors = [extract_features(events) for events in sessions]
    names = vectors[0].names
    for i, vector in enumerate(vectors[1:], start=1):
        if vector.names != names:
            raise ValueError(f"feature schema drift at session {i}")

    matrix = np.vstack([v.as_array() for v in vectors])
    if not np.isfinite(matrix).all():
        # Should be impossible by construction; a loud failure beats a model
        # trained on quietly corrupted rows.
        bad = int((~np.isfinite(matrix)).sum())
        raise ValueError(f"feature matrix contains {bad} non-finite values")
    return matrix, names
