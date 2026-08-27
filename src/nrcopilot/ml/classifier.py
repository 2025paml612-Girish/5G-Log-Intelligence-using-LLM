"""Supervised root-cause classifier.

**Where this sits in the reasoning stack.** The rule engine already achieves
~0.98 exact root-cause accuracy on clean synthetic logs, so the classifier is
not here to beat it. It is here for the cases rules handle badly:

* **Redacted logs.** A node at reduced verbosity omits the explicit cause
  field. Rules that key on that field go quiet; the classifier still has the
  cross-layer numeric signature.
* **Partial captures.** Dropped and truncated lines break the message-sequence
  assumptions rules make. Aggregate features degrade gracefully.
* **A second opinion.** When rules and model agree, confidence goes up and the
  answer says so. When they disagree, that disagreement is itself reportable —
  and far more honest than picking one silently.

The output is a **calibrated probability distribution** over causes, not a bare
label. A diagnosis that says "70 % interference, 25 % coverage" is directly
actionable; one that says "interference" with hidden uncertainty is not.
Probabilities are calibrated because a Gradient Boosting model's raw scores are
systematically overconfident, and an overconfident troubleshooting assistant is
worse than a hedging one.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    log_loss,
)

from nrcopilot.cem.model import CEMEvent, Layer, RootCause
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.features import extract_features, feature_names

log = get_logger(__name__)

MODEL_FILE = "rca_classifier.joblib"


@dataclass(slots=True)
class Prediction:
    """A ranked root-cause prediction with its supporting features."""

    root_cause: RootCause
    confidence: float
    probabilities: list[tuple[str, float]]
    top_features: list[tuple[str, float]]
    margin: float = 0.0          # gap to the runner-up — low margin = ambiguous

    @property
    def layer(self) -> Layer | None:
        return self.root_cause.primary_layer

    @property
    def is_confident(self) -> bool:
        """Confident enough to lead with, rather than merely mention."""
        return self.confidence >= 0.55 and self.margin >= 0.15

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_cause": self.root_cause.value,
            "confidence": round(self.confidence, 4),
            "margin": round(self.margin, 4),
            "is_confident": self.is_confident,
            "layer": self.layer.value if self.layer else None,
            "probabilities": [
                {"root_cause": cause, "probability": round(p, 4)}
                for cause, p in self.probabilities
            ],
            "top_features": [
                {"feature": name, "importance": round(value, 4)}
                for name, value in self.top_features
            ],
        }


class RCAClassifier:
    """Calibrated random forest over the cross-layer feature vector."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or get_config()
        self.model: CalibratedClassifierCV | RandomForestClassifier | None = None
        self.base: RandomForestClassifier | None = None
        self.names: list[str] = feature_names()
        self.classes_: list[str] = []
        self.metrics: dict[str, Any] = {}

    # -- training ---------------------------------------------------------
    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        names: list[str] | None = None,
    ) -> "RCAClassifier":
        if names:
            self.names = list(names)

        self.base = RandomForestClassifier(
            n_estimators=self.cfg.ml.n_estimators,
            max_depth=self.cfg.ml.max_depth,
            min_samples_leaf=2,
            # The cause mix is deliberately imbalanced to mirror a real estate.
            # Without this the model would learn to under-predict the rare
            # causes, which are precisely the ones an engineer needs help with.
            class_weight="balanced_subsample",
            random_state=self.cfg.ml.seed,
            n_jobs=-1,
        )

        # Calibration needs enough members per class for its internal folds.
        _, counts = np.unique(y, return_counts=True)
        folds = int(min(5, counts.min()))
        if folds >= 3:
            self.model = CalibratedClassifierCV(self.base, method="isotonic", cv=folds)
            self.model.fit(X, y)
            self.base.fit(X, y)          # kept for feature importances
            calibrated = True
        else:
            # Too few examples of some cause to calibrate honestly. Rather than
            # fake it with a smaller fold count, fall back and record the fact.
            log.warning(
                "smallest class has %d members; skipping calibration", int(counts.min())
            )
            self.base.fit(X, y)
            self.model = self.base
            calibrated = False

        self.classes_ = [str(c) for c in self.base.classes_]
        self.metrics = {"calibrated": calibrated, "n_train": int(X.shape[0])}
        log.info(
            "RCA classifier trained",
            extra={
                "n_train": int(X.shape[0]),
                "n_classes": len(self.classes_),
                "calibrated": calibrated,
            },
        )
        return self

    # -- evaluation -------------------------------------------------------
    def evaluate(self, X: np.ndarray, y: np.ndarray) -> dict[str, Any]:
        """Score on held-out data. Never call this with training rows."""
        if self.model is None:
            raise RuntimeError("classifier is not trained")
        pred = self.model.predict(X)
        proba = self.model.predict_proba(X)

        metrics: dict[str, Any] = {
            "accuracy": float(accuracy_score(y, pred)),
            "balanced_accuracy": float(balanced_accuracy_score(y, pred)),
            "macro_f1": float(f1_score(y, pred, average="macro", zero_division=0)),
            "weighted_f1": float(f1_score(y, pred, average="weighted", zero_division=0)),
            "n_test": int(X.shape[0]),
        }
        try:
            metrics["log_loss"] = float(log_loss(y, proba, labels=self.classes_))
        except ValueError:  # a class absent from the test split
            metrics["log_loss"] = float("nan")

        # Top-2 accuracy matters operationally: the UI shows a ranked list, so
        # "the right answer was second" is still a useful session for a human.
        order = np.argsort(-proba, axis=1)[:, :2]
        top2 = np.array([[self.classes_[j] for j in row] for row in order], dtype=object)
        metrics["top2_accuracy"] = float(np.mean([y[i] in top2[i] for i in range(len(y))]))

        report = classification_report(y, pred, zero_division=0, output_dict=True)
        metrics["per_class"] = {
            str(k): {
                "precision": round(float(v["precision"]), 4),
                "recall": round(float(v["recall"]), 4),
                "f1": round(float(v["f1-score"]), 4),
                "support": int(v["support"]),
            }
            for k, v in report.items()
            if isinstance(v, dict) and k in set(self.classes_)
        }
        labels = sorted(set(map(str, y)) | set(self.classes_))
        metrics["confusion_labels"] = labels
        metrics["confusion_matrix"] = confusion_matrix(
            y, pred, labels=labels
        ).tolist()

        self.metrics.update({k: v for k, v in metrics.items() if not isinstance(v, (dict, list))})
        log.info(
            "RCA classifier evaluated",
            extra={
                "accuracy": round(metrics["accuracy"], 4),
                "macro_f1": round(metrics["macro_f1"], 4),
                "top2": round(metrics["top2_accuracy"], 4),
            },
        )
        return metrics

    # -- inference --------------------------------------------------------
    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self.model is None:
            raise RuntimeError("classifier is not trained")
        return self.model.predict_proba(X)

    def predict(self, events: list[CEMEvent], *, top: int = 5) -> Prediction:
        """Predict the root cause for one session."""
        vector = extract_features(events)
        X = vector.as_array().reshape(1, -1)
        proba = self.predict_proba(X)[0]

        order = np.argsort(-proba)
        ranked = [(self.classes_[i], float(proba[i])) for i in order[:top]]
        best_label, best_p = ranked[0]
        runner_up = ranked[1][1] if len(ranked) > 1 else 0.0

        try:
            cause = RootCause(best_label)
        except ValueError:  # pragma: no cover - taxonomy drift
            cause = RootCause.NONE

        return Prediction(
            root_cause=cause,
            confidence=best_p,
            probabilities=ranked,
            top_features=self.important_features(top=6),
            margin=best_p - runner_up,
        )

    def important_features(self, top: int = 10) -> list[tuple[str, float]]:
        """Global feature importances from the uncalibrated forest."""
        if self.base is None or not hasattr(self.base, "feature_importances_"):
            return []
        importances = self.base.feature_importances_
        order = np.argsort(-importances)[:top]
        return [(self.names[i], float(importances[i])) for i in order]

    # -- persistence ------------------------------------------------------
    def save(self, path: str | Path | None = None) -> Path:
        out = Path(path) if path else self.cfg.paths.resolve("models") / MODEL_FILE
        out.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(
            {
                "model": self.model,
                "base": self.base,
                "names": self.names,
                "classes": self.classes_,
                "metrics": self.metrics,
            },
            out,
        )
        log.info("RCA classifier saved", extra={"path": str(out)})
        return out

    @classmethod
    def load(cls, path: str | Path | None = None, cfg: AppConfig | None = None) -> "RCAClassifier":
        cfg = cfg or get_config()
        src = Path(path) if path else cfg.paths.resolve("models") / MODEL_FILE
        if not src.exists():
            raise FileNotFoundError(
                f"no RCA classifier at {src}. Run `python -m nrcopilot.ml.train` first."
            )
        blob = joblib.load(src)
        clf = cls(cfg)
        clf.model = blob["model"]
        clf.base = blob["base"]
        clf.names = blob["names"]
        clf.classes_ = blob["classes"]
        clf.metrics = blob.get("metrics", {})

        expected = feature_names()
        if clf.names != expected:
            raise RuntimeError(
                "feature schema has changed since this model was trained "
                f"({len(clf.names)} → {len(expected)} features). Retrain before serving."
            )
        return clf

    @staticmethod
    def exists(cfg: AppConfig | None = None) -> bool:
        cfg = cfg or get_config()
        return (cfg.paths.resolve("models") / MODEL_FILE).exists()
