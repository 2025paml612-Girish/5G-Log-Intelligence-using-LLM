"""Unsupervised anomaly detection over cross-layer session features.

**Why an unsupervised model at all**, when there is already a rule engine and a
supervised classifier? Because both of those can only recognise faults someone
already thought of. The rule engine fires on 27 known signatures; the classifier
predicts one of 14 known causes. A network failing in a way nobody has enumerated
gets a confident "nothing found" from both.

The anomaly detector's job is narrow and specific: say *this session does not
look like normal traffic*, without claiming to know why. When it fires and no
rule does, that combination is the interesting one — it is the system admitting
it has found something outside its vocabulary, which is a far more useful output
than silence.

Isolation Forest is the right fit here: it needs no labels, handles the mixed
scales in the feature vector without careful preprocessing, and its score has a
natural reading (how few splits it took to isolate this point).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import QuantileTransformer

from nrcopilot.cem.model import CEMEvent
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import clamp
from nrcopilot.features import MISSING, extract_features, feature_names

log = get_logger(__name__)

MODEL_FILE = "anomaly_detector.joblib"


@dataclass(slots=True)
class AnomalyVerdict:
    """One session's anomaly assessment, with the features that drove it."""

    score: float                 # 0.0 = perfectly normal, 1.0 = maximally unusual
    is_anomalous: bool
    threshold: float
    contributing: list[tuple[str, float]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "anomaly_score": round(self.score, 4),
            "is_anomalous": self.is_anomalous,
            "threshold": round(self.threshold, 4),
            "contributing_features": [
                {"feature": name, "value": round(value, 4)}
                for name, value in self.contributing
            ],
        }


class AnomalyDetector:
    """Isolation Forest with a quantile-normalised front end."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or get_config()
        self.model: IsolationForest | None = None
        self.scaler: QuantileTransformer | None = None
        self.names: list[str] = feature_names()
        self.threshold: float = 0.5
        self.fitted_on_nominal: bool = False
        self._raw_min: float = -0.5
        self._raw_max: float = 0.5

    # -- training ---------------------------------------------------------
    def fit(
        self,
        X: np.ndarray,
        names: list[str] | None = None,
        *,
        nominal_mask: np.ndarray | None = None,
    ) -> "AnomalyDetector":
        """Fit a model of what *normal* looks like.

        When ``nominal_mask`` is supplied the forest is fitted on known-good
        sessions only, which makes this novelty detection rather than outlier
        detection. That distinction is the difference between a detector that
        works and one that does not here: the training corpus is ~44 % faulty by
        design, so a plain outlier model trained on everything learns that
        failures *are* normal and stops flagging them. Recall collapses, and the
        number that collapses is the one that matters.

        Fitting on nominal sessions costs nothing in generality — the model still
        never sees a fault label, so it still flags fault types it was never
        shown, which is the whole reason this component exists alongside the
        rules and the classifier.

        ``contamination`` then means what it should: the false-positive rate we
        are willing to accept on genuinely normal traffic.
        """
        if names:
            self.names = list(names)

        X_fit = X
        if nominal_mask is not None:
            X_fit = X[nominal_mask.astype(bool)]
            if X_fit.shape[0] < 50:
                log.warning(
                    "only %d nominal sessions available; fitting on the full set instead",
                    int(X_fit.shape[0]),
                )
                X_fit = X
            else:
                self.fitted_on_nominal = True

        # The MISSING sentinel is deliberately far outside every physical range,
        # which is right for a tree split but would dominate any distance-based
        # transform. Quantile-transforming maps it to a rank, so it becomes
        # "the lowest bucket" rather than an outlier by arithmetic accident.
        self.scaler = QuantileTransformer(
            n_quantiles=min(1000, max(10, X_fit.shape[0])),
            output_distribution="uniform",
            random_state=self.cfg.ml.seed,
            subsample=100_000,
        )
        Xs = self.scaler.fit_transform(X_fit)

        self.model = IsolationForest(
            n_estimators=self.cfg.ml.n_estimators,
            contamination=self.cfg.ml.contamination,
            max_samples="auto",
            random_state=self.cfg.ml.seed,
            n_jobs=-1,
        )
        self.model.fit(Xs)

        # Calibrate the 0–1 scale against the training distribution so the score
        # is comparable across runs rather than being raw forest output.
        raw = self.model.score_samples(Xs)
        self._raw_min = float(np.percentile(raw, 0.5))
        self._raw_max = float(np.percentile(raw, 99.5))
        # The decision threshold is the configured contamination quantile of the
        # *calibrated* score, so "flagged" always means the same thing regardless
        # of how the raw forest output happened to land this run.
        self.threshold = float(
            np.percentile(self._to_score_array(raw), 100 - self.cfg.ml.contamination * 100)
        )

        log.info(
            "anomaly detector trained",
            extra={
                "n_samples": int(X_fit.shape[0]),
                "n_features": int(X_fit.shape[1]),
                "fitted_on_nominal": self.fitted_on_nominal,
                "contamination": self.cfg.ml.contamination,
                "threshold": round(self.threshold, 4),
            },
        )
        return self

    # -- scoring ----------------------------------------------------------
    def _to_score(self, raw: float) -> float:
        """Map raw isolation score to 0 (normal) … 1 (anomalous)."""
        span = self._raw_max - self._raw_min
        if span <= 0:
            return 0.0
        return float(clamp(1.0 - (raw - self._raw_min) / span, 0.0, 1.0))

    def _to_score_array(self, raw: np.ndarray) -> np.ndarray:
        span = self._raw_max - self._raw_min
        if span <= 0:
            return np.zeros_like(raw)
        return np.clip(1.0 - (raw - self._raw_min) / span, 0.0, 1.0)

    def score(self, X: np.ndarray) -> np.ndarray:
        if self.model is None or self.scaler is None:
            raise RuntimeError("anomaly detector is not trained")
        return self._to_score_array(self.model.score_samples(self.scaler.transform(X)))

    def predict(self, X: np.ndarray) -> np.ndarray:
        """1 = anomalous, 0 = normal."""
        return (self.score(X) >= self.threshold).astype(np.int8)

    def assess(self, events: list[CEMEvent]) -> AnomalyVerdict:
        """Score one session and name the features that made it unusual."""
        vector = extract_features(events)
        X = vector.as_array().reshape(1, -1)
        score = float(self.score(X)[0])
        return AnomalyVerdict(
            score=score,
            is_anomalous=score >= self.threshold,
            threshold=self.threshold,
            contributing=self._contributors(vector.as_dict()),
        )

    def _contributors(self, features: dict[str, float], top: int = 6) -> list[tuple[str, float]]:
        """Features most likely to explain the score.

        Isolation Forest has no per-feature attribution, so this reports the
        *active* signals — non-zero, non-missing, error-and-failure oriented —
        as an honest "here is what was unusual about this session" rather than
        a claimed causal decomposition. The rule engine supplies causation; this
        supplies context.
        """
        interesting = {
            k: v
            for k, v in features.items()
            if v not in (0.0, MISSING)
            and any(
                token in k
                for token in ("error", "retx", "fail", "expiry", "timeout",
                              "min", "max", "rate", "depth", "has_")
            )
        }
        return sorted(interesting.items(), key=lambda kv: -abs(kv[1]))[:top]

    # -- persistence ------------------------------------------------------
    def save(self, path: str | Path | None = None) -> Path:
        out = Path(path) if path else self.cfg.paths.resolve("models") / MODEL_FILE
        out.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(
            {
                "model": self.model,
                "scaler": self.scaler,
                "names": self.names,
                "threshold": self.threshold,
                "fitted_on_nominal": self.fitted_on_nominal,
                "raw_min": self._raw_min,
                "raw_max": self._raw_max,
            },
            out,
        )
        log.info("anomaly detector saved", extra={"path": str(out)})
        return out

    @classmethod
    def load(cls, path: str | Path | None = None, cfg: AppConfig | None = None) -> "AnomalyDetector":
        cfg = cfg or get_config()
        src = Path(path) if path else cfg.paths.resolve("models") / MODEL_FILE
        if not src.exists():
            raise FileNotFoundError(
                f"no anomaly detector at {src}. Run `python -m nrcopilot.ml.train` first."
            )
        blob = joblib.load(src)
        detector = cls(cfg)
        detector.model = blob["model"]
        detector.scaler = blob["scaler"]
        detector.names = blob["names"]
        detector.threshold = float(blob["threshold"])
        detector.fitted_on_nominal = bool(blob.get("fitted_on_nominal", False))
        detector._raw_min = float(blob["raw_min"])
        detector._raw_max = float(blob["raw_max"])

        expected = feature_names()
        if detector.names != expected:
            raise RuntimeError(
                "feature schema has changed since this model was trained "
                f"({len(detector.names)} → {len(expected)} features). Retrain before serving."
            )
        return detector

    @staticmethod
    def exists(cfg: AppConfig | None = None) -> bool:
        cfg = cfg or get_config()
        return (cfg.paths.resolve("models") / MODEL_FILE).exists()
