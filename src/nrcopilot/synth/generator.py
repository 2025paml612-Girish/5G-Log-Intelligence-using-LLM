"""Synthetic gNodeB log generator.

Produces log files in several vendor dialects so the ingestion module has
something real to normalise, and so the whole system is runnable end to end
without anyone having to supply a proprietary trace.

Three properties make the output worth analysing rather than decorative:

**Cascades are played in causal order.** A PHY-origin fault emits its PHY
events first, then MAC, then RLC, then RRC — with realistic onset delays. The
earliest abnormality genuinely sits at the origin layer, so when the
correlation engine concludes "PHY first, RRC last, therefore RRC is a symptom",
that conclusion is true of the data rather than assumed.

**Healthy sessions are interleaved.** 55 % of sessions complete normally, so
the rule engine and the model both have to discriminate rather than flag
everything.

**The observability is imperfect.** Vendors log at different verbosity, some
omit the cause field entirely, timestamps carry per-node clock skew, and a
fraction of lines are dropped or truncated. Without this the task is trivial:
the fault name would be written in the log.
"""

from __future__ import annotations

import gzip
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from nrcopilot.cem.model import (
    CEMEvent, Direction, Layer, ProcedureType, RootCause, Severity, Vendor,
)
from nrcopilot.cem.releases import Release, info
from nrcopilot.common.config import SynthConfig
from nrcopilot.common.logging import get_logger
from nrcopilot.synth.scenarios import NOMINAL_FLOWS, SCENARIOS, LayerEffect, Scenario
from nrcopilot.synth.vendors import VENDOR_WRITERS

log = get_logger(__name__)


#: Relative frequency of each fault. Radio problems dominate in a real estate,
#: which is why PHY and MAC causes are weighted highest.
FAULT_MIX: dict[RootCause, float] = {
    RootCause.PHY_RADIO_DEGRADATION: 0.19,
    RootCause.PHY_INTERFERENCE: 0.13,
    RootCause.MAC_HARQ_FAILURE: 0.11,
    RootCause.MAC_SCHEDULING_STARVATION: 0.09,
    RootCause.RACH_FAILURE: 0.10,
    RootCause.RLC_RETX_EXHAUSTION: 0.09,
    RootCause.RLC_REASSEMBLY_TIMEOUT: 0.06,
    RootCause.PDCP_REORDERING_TIMEOUT: 0.06,
    RootCause.PDCP_INTEGRITY_FAILURE: 0.03,
    RootCause.SDAP_QOS_MAPPING_ERROR: 0.04,
    RootCause.RRC_CONFIG_REJECT: 0.05,
    RootCause.RRC_TIMER_EXPIRY: 0.04,
    RootCause.HANDOVER_FAILURE: 0.08,
    RootCause.UE_CAPABILITY_MISMATCH: 0.03,
}


@dataclass
class GenerationResult:
    events: list[CEMEvent]
    labels: list[dict[str, Any]]
    files: dict[str, Path] = field(default_factory=dict)
    release: Release = Release.REL_18
    vendor: Vendor = Vendor.GENERIC

    def summary(self) -> dict[str, Any]:
        by_cause: dict[str, int] = {}
        for row in self.labels:
            by_cause[row["root_cause"]] = by_cause.get(row["root_cause"], 0) + 1
        by_layer: dict[str, int] = {}
        for event in self.events:
            by_layer[str(event.layer)] = by_layer.get(str(event.layer), 0) + 1
        n_fail = sum(1 for r in self.labels if r["root_cause"] != RootCause.NONE.value)
        return {
            "n_sessions": len(self.labels),
            "n_events": len(self.events),
            "n_failures": n_fail,
            "failure_rate": round(n_fail / max(len(self.labels), 1), 4),
            "release": self.release.value,
            "vendor": self.vendor.value,
            "events_by_layer": dict(sorted(by_layer.items())),
            "sessions_by_root_cause": dict(sorted(by_cause.items(), key=lambda kv: -kv[1])),
        }


class LogGenerator:
    """Deterministic generator for one simulated gNB estate."""

    #: Fraction of sessions whose logs omit the explicit cause/reason field,
    #: modelling a node running at reduced verbosity.
    CAUSE_REDACTION_PROB = 0.22
    DROP_LINE_PROB = 0.012
    TRUNCATE_LINE_PROB = 0.004

    def __init__(self, cfg: SynthConfig, release: Release = Release.REL_18,
                 vendor: Vendor = Vendor.GENERIC) -> None:
        self.cfg = cfg
        self.release = release
        self.vendor = vendor
        self.rng = np.random.default_rng(cfg.seed)
        self.start = datetime(2026, 4, 14, 9, 0, 0, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=cfg.duration_minutes)

        self.gnbs = [f"gnb-{i:02d}" for i in range(1, cfg.n_gnbs + 1)]
        self.cells = [f"{i:03d}" for i in range(101, 101 + cfg.n_cells)]
        self.ues = [str(10000 + int(self.rng.integers(0, 90000))) for _ in range(cfg.n_ues)]
        # Constant per-node clock skew, as in a real collection.
        self._skew = {node: float(self.rng.normal(0, 30))
                      for node in self.gnbs + self.cells}
        # Cells that run hot, and cells with poor radio — gives faults a home.
        n_hot = max(1, cfg.n_cells // 5)
        self._congested = set(self.rng.choice(self.cells, size=n_hot, replace=False).tolist())
        self._poor_radio = set(self.rng.choice(self.cells, size=n_hot, replace=False).tolist())

    # ------------------------------------------------------------------
    # Sampling
    # ------------------------------------------------------------------

    def _sample_cause(self) -> RootCause:
        if self.rng.random() < self.cfg.success_rate:
            return RootCause.NONE
        causes = list(FAULT_MIX)
        weights = np.array([FAULT_MIX[c] for c in causes], dtype=float)
        return causes[int(self.rng.choice(len(causes), p=weights / weights.sum()))]

    def _pick_cell(self, cause: RootCause) -> str:
        """Steer radio faults onto poor cells and congestion onto hot cells."""
        if cause is RootCause.PHY_INTERFERENCE:
            # Interference is defined by healthy received power with poor signal
            # quality. Placing it on a coverage-limited cell would erase that
            # distinction and make the two PHY faults genuinely inseparable.
            healthy = sorted(set(self.cells) - self._poor_radio)
            if healthy:
                return str(self.rng.choice(healthy))
        if cause in (RootCause.PHY_RADIO_DEGRADATION, RootCause.RACH_FAILURE) \
                and self._poor_radio and self.rng.random() < 0.8:
            return str(self.rng.choice(sorted(self._poor_radio)))
        if cause is RootCause.MAC_SCHEDULING_STARVATION and self._congested and self.rng.random() < 0.85:
            return str(self.rng.choice(sorted(self._congested)))
        return str(self.rng.choice(self.cells))

    def _pick_time(self) -> datetime:
        """Busy-hour weighted start time."""
        total = int((self.end - self.start).total_seconds())
        for _ in range(6):
            offset = int(self.rng.integers(0, total))
            frac = offset / max(total, 1)
            weight = 0.4 + 0.6 * math.exp(-((frac - 0.55) ** 2) / 0.06)
            if self.rng.random() < weight:
                return self.start + timedelta(seconds=offset)
        return self.start + timedelta(seconds=int(self.rng.integers(0, total)))

    def _resolve(self, spec: object) -> Any:
        """Resolve a scenario parameter: a literal, or a ``(low, high)`` range."""
        if isinstance(spec, tuple) and len(spec) == 2:
            low, high = spec
            if isinstance(low, int) and isinstance(high, int):
                return int(self.rng.integers(low, high + 1))
            return round(float(self.rng.uniform(float(low), float(high))), 2)
        return spec

    # ------------------------------------------------------------------
    # Event construction
    # ------------------------------------------------------------------

    def _event(self, ts: datetime, layer: Layer, message: str, ue: str, cell: str,
               gnb: str, severity: Severity, direction: Direction,
               params: dict[str, Any], procedure: ProcedureType,
               redact: bool) -> CEMEvent:
        skewed = ts + timedelta(milliseconds=self._skew.get(gnb, 0.0))
        resolved = {k: self._resolve(v) for k, v in params.items()}
        if redact:
            # A node at reduced verbosity does not print the reason fields.
            for key in ("failure_reason", "rlf_cause", "release_cause",
                        "reestablishment_cause", "establishment_cause"):
                resolved.pop(key, None)
        return CEMEvent(
            timestamp=skewed, layer=layer, direction=direction, message=message,
            ue_id=ue, cell_id=cell, gnb_id=gnb, severity=severity,
            procedure=procedure, parameters=resolved,
            vendor=self.vendor, release=self.release,
        )

    def _healthy_metrics(self, cell: str) -> dict[str, Any]:
        """Normal-range radio metrics, slightly worse on the poor-radio cells."""
        poor = cell in self._poor_radio
        return {
            "sinr_db": round(float(self.rng.normal(8.0 if poor else 17.0, 3.0)), 2),
            "rsrp_dbm": round(float(self.rng.normal(-104.0 if poor else -88.0, 5.0)), 2),
            "cqi": int(np.clip(self.rng.normal(9 if poor else 13, 2), 1, 15)),
            "mcs": int(np.clip(self.rng.normal(14 if poor else 20, 3), 0, 28)),
            "bler": round(float(np.clip(self.rng.normal(0.04, 0.02), 0.0, 0.2)), 4),
            "prb_util_pct": round(float(np.clip(
                self.rng.normal(75.0 if cell in self._congested else 45.0, 12.0), 1, 100)), 1),
        }

    def _emit_nominal(self, session_index: int, cell: str, gnb: str, ue: str,
                      t0: datetime, procedure: ProcedureType,
                      redact: bool) -> list[CEMEvent]:
        """A successful session: the nominal flow plus healthy metrics."""
        flow = NOMINAL_FLOWS.get(procedure, NOMINAL_FLOWS[ProcedureType.DATA_TRANSFER])
        events: list[CEMEvent] = []
        t = t0
        metrics = self._healthy_metrics(cell)
        for layer, message in flow:
            t = t + timedelta(milliseconds=float(self.rng.uniform(4, 28)))
            params: dict[str, Any] = {}
            if layer is Layer.PHY:
                params = dict(metrics)
            elif layer is Layer.MAC:
                params = {"harq_id": int(self.rng.integers(0, 16)),
                          "harq_retx_count": int(self.rng.integers(0, 2)),
                          "prb_util_pct": metrics["prb_util_pct"]}
            elif layer is Layer.RLC:
                params = {"sn": int(self.rng.integers(0, 4096)),
                          "retx_count": int(self.rng.integers(0, 2)), "mode": "AM"}
            elif layer is Layer.PDCP:
                params = {"sn": int(self.rng.integers(0, 4096)),
                          "reorder_depth": int(self.rng.integers(0, 3))}
            elif layer is Layer.SDAP:
                params = {"qfi": int(self.rng.integers(1, 10)),
                          "drb_id": int(self.rng.integers(1, 5))}
            elif layer is Layer.RRC:
                params = {"transaction_id": int(self.rng.integers(0, 4))}
            events.append(self._event(t, layer, message, ue, cell, gnb, Severity.INFO,
                                      Direction.DL if self.rng.random() < 0.5 else Direction.UL,
                                      params, procedure, redact))
        return events

    def _emit_cascade(self, scenario: Scenario, cell: str, gnb: str, ue: str,
                      t0: datetime, redact: bool) -> list[CEMEvent]:
        """Play a fault cascade in causal order.

        A short nominal prefix runs first so the session looks like a real
        procedure that then went wrong, rather than a bare list of errors.
        """
        events = self._emit_nominal(0, cell, gnb, ue, t0, scenario.procedure, redact)
        # Keep only the opening of the nominal flow; the cascade replaces the rest.
        keep = max(1, len(events) // 3)
        events = events[:keep]
        t_cascade = events[-1].timestamp + timedelta(milliseconds=float(self.rng.uniform(5, 20)))

        for effect in scenario.cascade:
            t = t_cascade + timedelta(milliseconds=effect.onset_ms)
            for message in effect.messages:
                t = t + timedelta(milliseconds=float(self.rng.uniform(3, 22)))
                events.append(self._event(
                    t, effect.layer, message, ue, cell, gnb, effect.severity,
                    effect.direction, dict(effect.params), scenario.procedure, redact,
                ))
        return sorted(events, key=lambda e: e.timestamp)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate(self) -> GenerationResult:
        events: list[CEMEvent] = []
        labels: list[dict[str, Any]] = []

        for i in range(self.cfg.n_sessions):
            cause = self._sample_cause()
            scenario = SCENARIOS.get(cause)
            cell = self._pick_cell(cause)
            gnb = self.gnbs[int(self.rng.integers(0, len(self.gnbs)))]
            ue = str(self.rng.choice(self.ues))
            t0 = self._pick_time()
            redact = bool(self.rng.random() < self.CAUSE_REDACTION_PROB)

            if scenario is None:
                procedure = [
                    ProcedureType.RRC_SETUP, ProcedureType.DATA_TRANSFER,
                    ProcedureType.RRC_RECONFIGURATION, ProcedureType.HANDOVER,
                    ProcedureType.BEARER_SETUP, ProcedureType.RANDOM_ACCESS,
                ][int(self.rng.integers(0, 6))]
                session_events = self._emit_nominal(i, cell, gnb, ue, t0, procedure, redact)
                outcome, severity = "SUCCESS", Severity.INFO
            else:
                procedure = scenario.procedure
                session_events = self._emit_cascade(scenario, cell, gnb, ue, t0, redact)
                outcome = "FAILURE" if scenario.terminal else "DEGRADED"
                severity = scenario.severity

            events.extend(session_events)
            labels.append({
                "session_id": f"s-{i:06d}",
                "ue_id": ue,
                "cell_id": cell,
                "gnb_id": gnb,
                "procedure": procedure.value,
                "root_cause": cause.value,
                "outcome": outcome,
                "severity": severity.value,
                "start_time": session_events[0].timestamp.isoformat(),
                "end_time": session_events[-1].timestamp.isoformat(),
                "n_events": len(session_events),
                "release": self.release.value,
            })

        events.sort(key=lambda e: e.timestamp)
        log.info("synthetic generation complete",
                 extra={"n_sessions": len(labels), "n_events": len(events),
                        "release": self.release.value, "vendor": self.vendor.value})
        return GenerationResult(events=events, labels=labels,
                                release=self.release, vendor=self.vendor)

    # ------------------------------------------------------------------

    def _apply_noise(self, lines: list[str]) -> list[str]:
        """Drop and truncate a small fraction of lines, as real collection does."""
        out: list[str] = []
        for line in lines:
            u = self.rng.random()
            if u < self.DROP_LINE_PROB:
                continue
            if u < self.DROP_LINE_PROB + self.TRUNCATE_LINE_PROB:
                cut = int(len(line) * self.rng.uniform(0.3, 0.7))
                out.append(line[:cut])
                continue
            out.append(line)
        return out

    def write(self, result: GenerationResult, out_dir: str | Path,
              compress: bool = False) -> dict[str, Path]:
        """Write the events out in the configured vendor's log dialect."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        writer = VENDOR_WRITERS[self.vendor]

        # Split by layer group the way vendors actually split their files.
        buckets: dict[str, list[CEMEvent]] = {
            "rrc": [], "pdcp_rlc": [], "mac_phy": [],
        }
        for event in result.events:
            layer = Layer(event.layer)
            if layer in (Layer.RRC, Layer.SDAP, Layer.NAS):
                buckets["rrc"].append(event)
            elif layer in (Layer.PDCP, Layer.RLC):
                buckets["pdcp_rlc"].append(event)
            else:
                buckets["mac_phy"].append(event)

        files: dict[str, Path] = {}
        suffix = ".log.gz" if compress else ".log"
        for name, bucket in buckets.items():
            if not bucket:
                continue
            lines = self._apply_noise([writer(e, self.release) for e in bucket])
            filename = f"gnb_{name}{suffix}"
            path = out / filename
            payload = ("\n".join(lines) + "\n").encode("utf-8")
            if compress:
                path.write_bytes(gzip.compress(payload))
            else:
                path.write_bytes(payload)
            files[filename] = path

        from nrcopilot.common.utils import write_json, write_jsonl

        files["labels.json"] = write_json(out / "labels.json", result.labels)
        files["events.jsonl"] = write_jsonl(out / "events.jsonl", result.events)
        files["manifest.json"] = write_json(out / "manifest.json", {
            **result.summary(),
            "release_label": info(self.release).label,
            "generated_files": sorted(f for f in files if f.endswith((".log", ".log.gz"))),
        })
        result.files = files
        log.info("log files written", extra={"dir": str(out), "files": sorted(files)})
        return files
