"""Robustness evaluation under degraded observability.

    python -m nrcopilot.ml.evaluate

**Why this file exists.** On clean held-out data the RCA classifier scores 1.000,
and that number is close to meaningless. Every synthetic fault scenario emits a
distinctive message vocabulary, so a model can identify the cause by recognising
a fingerprint rather than by reasoning about the network. Reporting 1.000 as the
headline metric would be reporting the generator's determinism, not the model's
skill.

The honest question is not "can it classify a perfect log" — the rule engine
already does that, deterministically and explainably, and it should be preferred
when it fires. The question is **how fast the model degrades as evidence
disappears**, because that is the only situation where a statistical model earns
its place over rules:

* ``dropout`` — a lossy collection pipeline, missing lines.
* ``metric_redaction`` — a node logging messages but no measurements.
* ``message_redaction`` — verbosity reduced; the discriminating message names
  are gone and only generic activity remains. This is the hard one, and the one
  that most resembles a real operator's partial capture.
* ``truncation`` — the capture was stopped, or started, mid-fault.
* ``layer_blindness`` — one layer's logs were never collected at all.

The degradation curve these produce is the model's real quality surface. A model
that holds up at 50 % dropout is genuinely useful; one that collapses the moment
the cause string is redacted was only ever reading the cause string.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from nrcopilot.cem.model import CEMEvent, Layer
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger, setup_logging
from nrcopilot.common.utils import set_seed, write_json
from nrcopilot.features import features_to_matrix
from nrcopilot.ml.classifier import RCAClassifier
from nrcopilot.ml.dataset import generate_dataset, sessions_via_ingestion

log = get_logger(__name__)

#: Messages that name their cause outright — each appears in exactly one fault
#: scenario, so recognising it *is* the diagnosis. Redacting them simulates a
#: node logging at reduced verbosity: the event still occurs and is still timed,
#: but the label that gives the answer away is gone, and the model has to work
#: from measurements, layer distribution and timing instead.
#:
#: This list is derived from the generator's actual vocabulary rather than
#: guessed, because a redaction that silently matches nothing produces a
#: reassuring 1.000 and tests precisely nothing.
_TELLTALE = (
    # PDCP
    "INTEGRITY_CHECK_FAILURE", "INTEGRITY_FAILURE_INDICATION",
    "PDCP_T_REORDERING_EXPIRY", "PDCP_OUT_OF_ORDER",
    "PDCP_SDU_DELIVERED_WITH_GAP", "PDCP_DISCARD_TIMER_EXPIRY",
    "PDCP_SDU_LOSS", "PDCP_NO_BEARER", "PDCP_PDU_DISCARD",
    # SDAP
    "QFI_TO_DRB_MAPPING_MISSING", "SDAP_PDU_DROPPED", "QOS_FLOW_DEGRADED",
    # RLC
    "MAX_RETX_THRESHOLD_REACHED", "T_POLL_RETRANSMIT_EXPIRY",
    "T_REASSEMBLY_EXPIRY", "RLC_SDU_DISCARD", "RLC_BUFFER_BUILDUP",
    # MAC
    "HARQ_MAX_RETX_REACHED", "PREAMBLE_TRANS_MAX_REACHED", "RAR_WINDOW_EXPIRY",
    "PRACH_NO_RESPONSE", "RANDOM_ACCESS_PROBLEM", "UL_GRANT_DELAYED",
    # PHY
    "INTERFERENCE_MEASUREMENT",
    # RRC
    "T304_EXPIRY", "HANDOVER_FAILURE", "T300_EXPIRY",
    "RRC_RECONFIGURATION_FAILURE", "RRC_CONNECTION_FAILURE", "RLF_INDICATION",
    "UE_CAPABILITY_ENQUIRY", "UE_CAPABILITY_INFORMATION",
)


@dataclass(slots=True)
class Perturbation:
    """One way the real world removes evidence."""

    name: str
    description: str
    apply: Callable[[list[CEMEvent], np.random.Generator], list[CEMEvent]]


def _dropout(fraction: float) -> Callable[[list[CEMEvent], np.random.Generator], list[CEMEvent]]:
    def perturb(events: list[CEMEvent], rng: np.random.Generator) -> list[CEMEvent]:
        if len(events) <= 2:
            return events
        keep = rng.random(len(events)) >= fraction
        kept = [e for e, k in zip(events, keep, strict=True) if k]
        return kept if len(kept) >= 2 else events[:2]
    return perturb


def _redact_metrics(events: list[CEMEvent], rng: np.random.Generator) -> list[CEMEvent]:
    """Keep every message, remove every measurement."""
    out: list[CEMEvent] = []
    for event in events:
        clone = event.model_copy(deep=True)
        clone.parameters = {
            k: v for k, v in clone.parameters.items()
            if not isinstance(v, (int, float)) or isinstance(v, bool)
        }
        out.append(clone)
    return out


#: Counts how many events each perturbation actually changed, so a redaction
#: that quietly matches nothing shows up as a zero rather than as a good score.
_REDACTED_COUNT: dict[str, int] = {"messages": 0}


def _redact_messages(events: list[CEMEvent], rng: np.random.Generator) -> list[CEMEvent]:
    """Replace cause-naming messages with a generic marker at the same layer."""
    out: list[CEMEvent] = []
    for event in events:
        clone = event.model_copy(deep=True)
        upper = clone.message.upper()
        if upper in _TELLTALE:
            _REDACTED_COUNT["messages"] += 1
            clone.message = f"{Layer(clone.layer).value}_EVENT"
            clone.parameters = {
                k: v for k, v in clone.parameters.items()
                if k not in {"cause", "reason", "rlf_cause", "reestablishment_cause"}
            }
        out.append(clone)
    return out


def _truncate(fraction: float) -> Callable[[list[CEMEvent], np.random.Generator], list[CEMEvent]]:
    def perturb(events: list[CEMEvent], rng: np.random.Generator) -> list[CEMEvent]:
        cut = max(2, int(len(events) * fraction))
        return events[:cut]
    return perturb


def _blind_layer(layer: Layer) -> Callable[[list[CEMEvent], np.random.Generator], list[CEMEvent]]:
    def perturb(events: list[CEMEvent], rng: np.random.Generator) -> list[CEMEvent]:
        kept = [e for e in events if Layer(e.layer) is not layer]
        return kept if len(kept) >= 2 else events
    return perturb


PERTURBATIONS: list[Perturbation] = [
    Perturbation("clean", "Full held-out logs, no degradation", lambda e, r: e),
    Perturbation("dropout_25", "25 % of log lines lost in collection", _dropout(0.25)),
    Perturbation("dropout_50", "Half the log lines lost", _dropout(0.50)),
    Perturbation("dropout_75", "Three quarters of the log lines lost", _dropout(0.75)),
    Perturbation("metrics_redacted", "Messages logged, no measurements", _redact_metrics),
    Perturbation("messages_redacted", "Reduced verbosity — cause names removed", _redact_messages),
    Perturbation("messages_and_metrics_redacted",
                 "Reduced verbosity and no measurements — the hardest case",
                 lambda e, r: _redact_metrics(_redact_messages(e, r), r)),
    Perturbation("truncated_50", "Capture stopped halfway through the session", _truncate(0.5)),
    Perturbation("no_phy", "PHY logs never collected", _blind_layer(Layer.PHY)),
    Perturbation("no_rrc", "RRC logs never collected", _blind_layer(Layer.RRC)),
]


def evaluate_robustness(cfg: AppConfig | None = None) -> dict[str, Any]:
    """Score the trained classifier under each perturbation."""
    cfg = cfg or get_config()
    set_seed(cfg.ml.seed)

    classifier = RCAClassifier.load(cfg=cfg)
    result, dataset = generate_dataset(cfg)

    # Re-derive the held-out sessions so perturbations act on events, not on
    # already-computed features.
    sessions, rows = sessions_via_ingestion(result, cfg)
    test_ids = {dataset.session_ids[i] for i in dataset.test_idx}
    held_out = [
        (events, row) for events, row in zip(sessions, rows, strict=True)
        if str(row["session_id"]) in test_ids
    ]
    if not held_out:
        raise RuntimeError("could not reconstruct the held-out sessions")

    y_true = np.array([row["root_cause"] for _, row in held_out], dtype=object)
    rng = np.random.default_rng(cfg.ml.seed)

    results: list[dict[str, Any]] = []
    baseline = None
    for perturbation in PERTURBATIONS:
        _REDACTED_COUNT["messages"] = 0
        perturbed = [perturbation.apply(list(events), rng) for events, _ in held_out]
        n_events_before = sum(len(events) for events, _ in held_out)
        n_events_after = sum(len(p) for p in perturbed)
        X, _ = features_to_matrix(perturbed)
        proba = classifier.predict_proba(X)
        pred = np.array([classifier.classes_[i] for i in proba.argmax(axis=1)], dtype=object)

        accuracy = float((pred == y_true).mean())
        confidence = float(proba.max(axis=1).mean())

        # Accuracy restricted to genuinely faulty sessions — the nominal class
        # is easy and large enough to mask real degradation in the overall number.
        faulty = y_true != "NONE"
        fault_accuracy = float((pred[faulty] == y_true[faulty]).mean()) if faulty.any() else 0.0

        if baseline is None:
            baseline = accuracy

        results.append({
            "perturbation": perturbation.name,
            "description": perturbation.description,
            "accuracy": round(accuracy, 4),
            "fault_accuracy": round(fault_accuracy, 4),
            "retained": round(accuracy / baseline, 4) if baseline else 0.0,
            "mean_confidence": round(confidence, 4),
            "n": int(len(y_true)),
            "events_removed": n_events_before - n_events_after,
            "messages_redacted": _REDACTED_COUNT["messages"],
        })
        log.info(
            "robustness case evaluated",
            extra={"case": perturbation.name, "accuracy": round(accuracy, 4)},
        )

    report = {
        "n_test_sessions": int(len(y_true)),
        "baseline_accuracy": round(float(baseline or 0.0), 4),
        "cases": results,
        "worst_case": min(results, key=lambda r: r["accuracy"])["perturbation"],
        "min_accuracy": min(r["accuracy"] for r in results),
    }
    path = cfg.paths.resolve("artifacts") / "robustness.json"
    write_json(path, report)
    log.info("robustness report written", extra={"path": str(path)})
    return report


def _print_report(report: dict[str, Any]) -> None:
    print("\n" + "=" * 78)
    print("  RCA classifier — robustness under degraded observability")
    print("=" * 78)
    print(f"\n  Held-out sessions: {report['n_test_sessions']}")
    print(f"\n  {'Case':<32}{'Acc':>8}{'Fault acc':>12}{'Retained':>11}{'Conf':>8}")
    print("  " + "-" * 74)
    for case in report["cases"]:
        print(f"  {case['perturbation']:<32}"
              f"{case['accuracy']:>8.3f}"
              f"{case['fault_accuracy']:>12.3f}"
              f"{case['retained']:>10.0%}"
              f"{case['mean_confidence']:>8.3f}")
    print("  " + "-" * 74)
    print(f"\n  Worst case: {report['worst_case']}  (accuracy {report['min_accuracy']:.3f})")
    print("\n  Reading this table: the clean-log score is not the interesting number.")
    print("  What matters is how much accuracy survives when evidence disappears —")
    print("  that is the only regime where the model adds anything over the rules.\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nrcopilot.ml.evaluate", description=__doc__)
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)

    setup_logging()
    cfg = get_config(args.config)
    _print_report(evaluate_robustness(cfg))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
