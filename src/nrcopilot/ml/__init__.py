"""Anomaly detection and root-cause classification over cross-layer features."""

from typing import Any

from nrcopilot.ml.anomaly import AnomalyDetector, AnomalyVerdict
from nrcopilot.ml.classifier import Prediction, RCAClassifier
from nrcopilot.ml.dataset import Dataset, build_dataset, generate_dataset, load_test_split
from nrcopilot.ml.tracking import Tracker

__all__ = [
    "AnomalyDetector",
    "AnomalyVerdict",
    "Dataset",
    "Prediction",
    "RCAClassifier",
    "Tracker",
    "build_dataset",
    "generate_dataset",
    "load_test_split",
    "train",
]


def __getattr__(name: str) -> Any:
    """Defer the training module so ``python -m nrcopilot.ml.train`` stays clean."""
    if name == "train":
        from nrcopilot.ml import train as _train  # noqa: PLC0415

        return _train.train
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
