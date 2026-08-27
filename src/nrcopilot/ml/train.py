"""Training entrypoint for the anomaly detector and the RCA classifier.

    python -m nrcopilot.ml.train

Runs end to end: generate synthetic logs → build a UE-grouped split → train
both models → evaluate on held-out data only → write metrics and models.

The run **fails** if macro F1 falls below ``ml.min_macro_f1``. A quality gate
that only warns gets ignored; one that fails the build keeps a regression from
reaching the API.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import numpy as np

from nrcopilot.common.config import AppConfig, get_config, ensure_dirs
from nrcopilot.common.logging import get_logger, setup_logging
from nrcopilot.common.utils import set_seed, timed, write_json
from nrcopilot.ml.anomaly import AnomalyDetector
from nrcopilot.ml.classifier import RCAClassifier
from nrcopilot.ml.dataset import Dataset, generate_dataset
from nrcopilot.ml.tracking import Tracker

log = get_logger(__name__)


def _anomaly_metrics(detector: AnomalyDetector, dataset: Dataset) -> dict[str, float]:
    """Score the detector against the known failure labels.

    The detector never sees these labels during training — it is unsupervised.
    Scoring against them afterwards is how we check that "unusual" and "faulty"
    actually coincide, which is the only claim the detector makes.
    """
    scores = detector.score(dataset.X_test)
    flagged = (scores >= detector.threshold).astype(np.int8)
    truth = dataset.y_binary_test

    tp = int(((flagged == 1) & (truth == 1)).sum())
    fp = int(((flagged == 1) & (truth == 0)).sum())
    fn = int(((flagged == 0) & (truth == 1)).sum())
    tn = int(((flagged == 0) & (truth == 0)).sum())

    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    # Separation is the metric that actually matters for the way this score is
    # used in the UI: a mean anomaly score clearly higher for faulty sessions
    # than nominal ones means the number is informative even when the binary
    # threshold is set conservatively.
    faulty_mean = float(scores[truth == 1].mean()) if (truth == 1).any() else 0.0
    nominal_mean = float(scores[truth == 0].mean()) if (truth == 0).any() else 0.0

    return {
        "anomaly_precision": round(precision, 4),
        "anomaly_recall": round(recall, 4),
        "anomaly_f1": round(f1, 4),
        "anomaly_tp": tp, "anomaly_fp": fp, "anomaly_fn": fn, "anomaly_tn": tn,
        "anomaly_mean_score_faulty": round(faulty_mean, 4),
        "anomaly_mean_score_nominal": round(nominal_mean, 4),
        "anomaly_separation": round(faulty_mean - nominal_mean, 4),
        "anomaly_threshold": round(detector.threshold, 4),
    }


def train(cfg: AppConfig | None = None, *, strict: bool = True) -> dict[str, Any]:
    """Train both models and return the full metrics report."""
    cfg = cfg or get_config()
    ensure_dirs(cfg)
    set_seed(cfg.ml.seed)

    tracker = Tracker(cfg)
    report: dict[str, Any] = {}

    with tracker.run("train", tags={"release": cfg.default_release, "env": cfg.env}):
        with timed("ml.train.dataset"):
            result, dataset = generate_dataset(cfg)

        tracker.log_params({
            "n_sessions": cfg.synth.n_sessions,
            "n_ues": cfg.synth.n_ues,
            "n_cells": cfg.synth.n_cells,
            "release": result.release.value,
            "vendor": result.vendor.value,
            "n_estimators": cfg.ml.n_estimators,
            "max_depth": cfg.ml.max_depth,
            "contamination": cfg.ml.contamination,
            "test_size": cfg.ml.test_size,
            "seed": cfg.ml.seed,
            "n_features": len(dataset.feature_names),
            "split": "grouped-by-ue",
        })

        # -- anomaly detector ---------------------------------------------
        with timed("ml.train.anomaly"):
            # Fitted on the nominal training sessions only: the detector learns
            # what healthy traffic looks like, and never sees a fault label.
            detector = AnomalyDetector(cfg).fit(
                dataset.X_train,
                dataset.feature_names,
                nominal_mask=(dataset.y_binary_train == 0),
            )
        anomaly = _anomaly_metrics(detector, dataset)
        detector.save()

        # -- RCA classifier -----------------------------------------------
        with timed("ml.train.classifier"):
            classifier = RCAClassifier(cfg).fit(
                dataset.X_train, dataset.y_train, dataset.feature_names
            )
        rca = classifier.evaluate(dataset.X_test, dataset.y_test)
        classifier.save()

        report = {
            "dataset": dataset.summary(),
            "generation": result.summary(),
            "anomaly": anomaly,
            "rca": rca,
            "top_features": [
                {"feature": name, "importance": round(value, 4)}
                for name, value in classifier.important_features(15)
            ],
        }

        tracker.log_metrics({
            **{k: v for k, v in anomaly.items() if isinstance(v, (int, float))},
            "rca_accuracy": rca["accuracy"],
            "rca_balanced_accuracy": rca["balanced_accuracy"],
            "rca_macro_f1": rca["macro_f1"],
            "rca_weighted_f1": rca["weighted_f1"],
            "rca_top2_accuracy": rca["top2_accuracy"],
        })

        metrics_path = cfg.paths.resolve("artifacts") / "metrics.json"
        write_json(metrics_path, report)
        tracker.log_artifact(metrics_path)

    macro_f1 = float(rca["macro_f1"])
    if macro_f1 < cfg.ml.min_macro_f1:
        message = (
            f"quality gate failed: macro F1 {macro_f1:.4f} is below the "
            f"configured minimum {cfg.ml.min_macro_f1:.4f}"
        )
        if strict:
            raise RuntimeError(message)
        log.warning(message)

    return report


def _print_report(report: dict[str, Any]) -> None:
    ds = report["dataset"]
    rca = report["rca"]
    an = report["anomaly"]

    print("\n" + "=" * 72)
    print("  nr-copilot — model training report")
    print("=" * 72)
    print(f"\n  Sessions      : {ds['n_sessions']}  "
          f"(train {ds['n_train']} / test {ds['n_test']}, grouped by UE)")
    print(f"  Features      : {ds['n_features']}")
    print(f"  Causes        : {ds['n_classes']}   anomaly rate {ds['anomaly_rate']:.3f}")

    print("\n  RCA classifier (held-out)")
    print(f"    accuracy            {rca['accuracy']:.4f}")
    print(f"    balanced accuracy   {rca['balanced_accuracy']:.4f}")
    print(f"    macro F1            {rca['macro_f1']:.4f}")
    print(f"    weighted F1         {rca['weighted_f1']:.4f}")
    print(f"    top-2 accuracy      {rca['top2_accuracy']:.4f}")

    print("\n  Anomaly detector (held-out, unsupervised)")
    print(f"    precision           {an['anomaly_precision']:.4f}")
    print(f"    recall              {an['anomaly_recall']:.4f}")
    print(f"    F1                  {an['anomaly_f1']:.4f}")
    print(f"    score separation    {an['anomaly_separation']:+.4f}"
          f"  (faulty {an['anomaly_mean_score_faulty']:.3f}"
          f" vs nominal {an['anomaly_mean_score_nominal']:.3f})")

    print("\n  Per-cause F1 (held-out)")
    for cause, stats in sorted(
        rca["per_class"].items(), key=lambda kv: -kv[1]["support"]
    ):
        print(f"    {cause:<32} f1={stats['f1']:.3f}  n={stats['support']}")

    print("\n  Most informative features")
    for row in report["top_features"][:10]:
        print(f"    {row['feature']:<40} {row['importance']:.4f}")
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nrcopilot.ml.train", description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument(
        "--no-strict",
        action="store_true",
        help="warn instead of failing when the quality gate is not met",
    )
    args = parser.parse_args(argv)

    setup_logging()
    cfg = get_config(args.config)
    report = train(cfg, strict=not args.no_strict)
    _print_report(report)
    print(f"  Models   → {cfg.paths.resolve('models')}")
    print(f"  Metrics  → {cfg.paths.resolve('artifacts') / 'metrics.json'}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
