"""Tests for the ML layer.

The highest-value tests here are not about accuracy — accuracy is measured by
the training run and the robustness suite. These protect the *invariants* that,
when broken, make good accuracy numbers meaningless:

* the split never leaks a UE across train and test,
* every class appears on both sides,
* a model refuses to load against a changed feature schema,
* the anomaly detector actually separates faulty from nominal.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from nrcopilot.cem.model import CEMEvent, Layer, Severity
from nrcopilot.common.config import get_config
from nrcopilot.features import feature_names
from nrcopilot.ml.anomaly import AnomalyDetector
from nrcopilot.ml.classifier import RCAClassifier
from nrcopilot.ml.dataset import group_split
from nrcopilot.ml.tracking import Tracker

T0 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)


def ev(offset: float, layer: Layer, message: str, **params: float) -> CEMEvent:
    return CEMEvent(
        timestamp=T0 + timedelta(seconds=offset),
        layer=layer,
        message=message,
        severity=Severity.HIGH if "FAIL" in message else Severity.INFO,
        ue_id="ue-1",
        parameters=dict(params),
    )


# ---------------------------------------------------------------------------
# Grouped splitting — the invariants that keep metrics honest
# ---------------------------------------------------------------------------
def _toy_groups(n_ues: int = 40, per_ue: int = 6, seed: int = 0):
    rng = np.random.default_rng(seed)
    groups, y = [], []
    labels = ["NONE"] * 6 + ["PHY_INTERFERENCE"] * 2 + ["RARE_CAUSE"]
    for u in range(n_ues):
        for _ in range(per_ue):
            groups.append(f"ue-{u}")
            y.append(labels[int(rng.integers(0, len(labels)))])
    return np.array(groups, dtype=object), np.array(y, dtype=object)


def test_no_ue_appears_on_both_sides_of_the_split():
    groups, y = _toy_groups()
    train_idx, test_idx = group_split(groups, y, test_size=0.2, seed=42)
    assert not (set(groups[train_idx]) & set(groups[test_idx])), "UE leaked across the split"


def test_every_class_appears_in_both_splits():
    """The bug this guards: a rare cause landing entirely in test scores 0.0
    per-class F1 and looks like a modelling failure, not a plumbing one."""
    groups, y = _toy_groups()
    train_idx, test_idx = group_split(groups, y, test_size=0.2, seed=42)
    assert set(y[train_idx]) == set(y), "a class has no training examples"
    assert set(y[test_idx]) == set(y), "a class has no test examples"


def test_split_sizes_are_near_the_requested_ratio():
    groups, y = _toy_groups()
    train_idx, test_idx = group_split(groups, y, test_size=0.2, seed=42)
    ratio = test_idx.size / (train_idx.size + test_idx.size)
    assert 0.10 <= ratio <= 0.35, f"test share {ratio:.2f} is far from 0.20"


def test_split_covers_every_row_exactly_once():
    groups, y = _toy_groups()
    train_idx, test_idx = group_split(groups, y, test_size=0.2, seed=42)
    combined = np.sort(np.concatenate([train_idx, test_idx]))
    assert np.array_equal(combined, np.arange(len(y)))


def test_split_is_deterministic_for_a_fixed_seed():
    groups, y = _toy_groups()
    a = group_split(groups, y, test_size=0.2, seed=7)
    b = group_split(groups, y, test_size=0.2, seed=7)
    assert np.array_equal(a[0], b[0])
    assert np.array_equal(a[1], b[1])


def test_split_refuses_when_there_are_too_few_groups():
    groups = np.array(["ue-1"] * 10, dtype=object)
    y = np.array(["NONE"] * 10, dtype=object)
    with pytest.raises(ValueError, match="empty side"):
        group_split(groups, y, test_size=0.2, seed=1)


# ---------------------------------------------------------------------------
# Anomaly detector
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def toy_anomaly_data():
    """200 nominal rows plus 20 clearly different ones."""
    rng = np.random.default_rng(0)
    n_features = len(feature_names())
    nominal = rng.normal(0.0, 1.0, size=(200, n_features))
    faulty = rng.normal(6.0, 1.0, size=(20, n_features))
    X = np.vstack([nominal, faulty]).astype(np.float32)
    y = np.array([0] * 200 + [1] * 20, dtype=np.int8)
    return X, y


def test_detector_scores_faulty_rows_higher_than_nominal(toy_anomaly_data):
    X, y = toy_anomaly_data
    detector = AnomalyDetector().fit(X, nominal_mask=(y == 0))
    scores = detector.score(X)
    assert scores[y == 1].mean() > scores[y == 0].mean() + 0.2


def test_scores_are_bounded_to_the_unit_interval(toy_anomaly_data):
    X, y = toy_anomaly_data
    detector = AnomalyDetector().fit(X, nominal_mask=(y == 0))
    scores = detector.score(X)
    assert scores.min() >= 0.0
    assert scores.max() <= 1.0


def test_fitting_on_nominal_only_is_recorded(toy_anomaly_data):
    X, y = toy_anomaly_data
    assert AnomalyDetector().fit(X, nominal_mask=(y == 0)).fitted_on_nominal is True
    assert AnomalyDetector().fit(X).fitted_on_nominal is False


def test_too_few_nominal_rows_falls_back_rather_than_failing():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(60, len(feature_names()))).astype(np.float32)
    mask = np.zeros(60, dtype=bool)
    mask[:10] = True                      # only 10 nominal rows
    detector = AnomalyDetector().fit(X, nominal_mask=mask)
    assert detector.fitted_on_nominal is False
    assert detector.score(X).shape == (60,)


def test_scoring_before_training_is_an_explicit_error():
    with pytest.raises(RuntimeError, match="not trained"):
        AnomalyDetector().score(np.zeros((1, len(feature_names())), dtype=np.float32))


def test_detector_round_trips_through_disk(tmp_path, toy_anomaly_data):
    X, y = toy_anomaly_data
    detector = AnomalyDetector().fit(X, nominal_mask=(y == 0))
    path = detector.save(tmp_path / "anomaly.joblib")

    loaded = AnomalyDetector.load(path)
    assert loaded.threshold == pytest.approx(detector.threshold)
    assert np.allclose(loaded.score(X), detector.score(X))


def test_assess_reports_contributing_features():
    events = [
        ev(0, Layer.PHY, "PDSCH_DECODE_FAIL", sinr_db=-4.0, rsrp_dbm=-118.0),
        ev(1, Layer.MAC, "HARQ_RETRANSMISSION"),
        ev(2, Layer.RRC, "RADIO_LINK_FAILURE"),
    ]
    rng = np.random.default_rng(0)
    X = rng.normal(size=(200, len(feature_names()))).astype(np.float32)
    detector = AnomalyDetector().fit(X)
    verdict = detector.assess(events)

    assert 0.0 <= verdict.score <= 1.0
    assert isinstance(verdict.is_anomalous, bool)
    assert verdict.to_dict()["threshold"] == pytest.approx(round(detector.threshold, 4))


# ---------------------------------------------------------------------------
# RCA classifier
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def toy_classifier():
    """Three well-separated causes, enough members to calibrate."""
    rng = np.random.default_rng(1)
    n_features = len(feature_names())
    blocks, labels = [], []
    for i, cause in enumerate(["NONE", "PHY_INTERFERENCE", "RACH_FAILURE"]):
        blocks.append(rng.normal(i * 5.0, 1.0, size=(60, n_features)))
        labels += [cause] * 60
    X = np.vstack(blocks).astype(np.float32)
    y = np.array(labels, dtype=object)
    return RCAClassifier().fit(X, y), X, y


def test_classifier_learns_separable_classes(toy_classifier):
    clf, X, y = toy_classifier
    metrics = clf.evaluate(X, y)
    assert metrics["accuracy"] > 0.9
    assert metrics["macro_f1"] > 0.9


def test_probabilities_form_a_distribution(toy_classifier):
    clf, X, _ = toy_classifier
    proba = clf.predict_proba(X)
    assert proba.shape[1] == len(clf.classes_)
    assert np.allclose(proba.sum(axis=1), 1.0, atol=1e-6)
    assert (proba >= 0).all()


def test_evaluate_reports_a_square_confusion_matrix(toy_classifier):
    clf, X, y = toy_classifier
    metrics = clf.evaluate(X, y)
    n = len(metrics["confusion_labels"])
    matrix = np.array(metrics["confusion_matrix"])
    assert matrix.shape == (n, n)
    assert int(matrix.sum()) == len(y)


def test_top2_accuracy_is_at_least_top1(toy_classifier):
    clf, X, y = toy_classifier
    metrics = clf.evaluate(X, y)
    assert metrics["top2_accuracy"] >= metrics["accuracy"] - 1e-9


def test_prediction_margin_flags_an_ambiguous_answer(toy_classifier):
    """Low margin must not read as confident — the UI leads with confidence."""
    clf, _, _ = toy_classifier
    from nrcopilot.ml.classifier import Prediction
    from nrcopilot.cem.model import RootCause

    ambiguous = Prediction(
        root_cause=RootCause.PHY_INTERFERENCE,
        confidence=0.52,
        probabilities=[("PHY_INTERFERENCE", 0.52), ("PHY_RADIO_DEGRADATION", 0.48)],
        top_features=[],
        margin=0.04,
    )
    assert not ambiguous.is_confident


def test_uncalibrated_fallback_when_a_class_is_too_small():
    rng = np.random.default_rng(2)
    n_features = len(feature_names())
    X = np.vstack([
        rng.normal(0.0, 1.0, size=(50, n_features)),
        rng.normal(5.0, 1.0, size=(2, n_features)),      # only two members
    ]).astype(np.float32)
    y = np.array(["NONE"] * 50 + ["RARE"] * 2, dtype=object)
    clf = RCAClassifier().fit(X, y)
    assert clf.metrics["calibrated"] is False


def test_classifier_round_trips_through_disk(tmp_path, toy_classifier):
    clf, X, _ = toy_classifier
    path = clf.save(tmp_path / "rca.joblib")
    loaded = RCAClassifier.load(path)
    assert loaded.classes_ == clf.classes_
    assert np.allclose(loaded.predict_proba(X), clf.predict_proba(X))


def test_loading_rejects_a_stale_feature_schema(tmp_path, toy_classifier, monkeypatch):
    """A model trained on a different feature set must refuse to serve."""
    clf, _, _ = toy_classifier
    path = clf.save(tmp_path / "stale.joblib")

    monkeypatch.setattr(
        "nrcopilot.ml.classifier.feature_names", lambda: [*feature_names(), "new_feature"]
    )
    with pytest.raises(RuntimeError, match="feature schema has changed"):
        RCAClassifier.load(path)


def test_missing_model_explains_how_to_produce_one(tmp_path):
    with pytest.raises(FileNotFoundError, match="nrcopilot.ml.train"):
        RCAClassifier.load(tmp_path / "absent.joblib")
    with pytest.raises(FileNotFoundError, match="nrcopilot.ml.train"):
        AnomalyDetector.load(tmp_path / "absent.joblib")


# ---------------------------------------------------------------------------
# Tracking
# ---------------------------------------------------------------------------
def test_tracker_records_a_run_without_mlflow(tmp_path, monkeypatch):
    cfg = get_config()
    monkeypatch.setattr(cfg.paths, "artifacts", str(tmp_path))
    tracker = Tracker(cfg)
    with tracker.run("unit-test", tags={"env": "test"}) as t:
        t.log_params({"a": 1})
        t.log_metrics({"score": 0.5})

    lines = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert '"score": 0.5' in lines[0]


def test_tracker_never_takes_the_training_run_down(monkeypatch, tmp_path):
    """Observability must not be the reason a pipeline fails."""
    cfg = get_config()
    monkeypatch.setattr(cfg.paths, "artifacts", str(tmp_path))
    tracker = Tracker(cfg)

    class HalfBroken:
        """Starts fine, then fails on every write — the realistic outage."""

        def start_run(self, **_kwargs):
            return None

        def set_tags(self, *_a, **_k):
            return None

        def end_run(self):
            return None

        def log_params(self, *_a, **_k):
            raise RuntimeError("tracking server unreachable")

        def log_metrics(self, *_a, **_k):
            raise RuntimeError("tracking server unreachable")

        def log_artifact(self, *_a, **_k):
            raise RuntimeError("tracking server unreachable")

    tracker._mlflow = HalfBroken()
    with tracker.run("unit-test") as t:
        assert t._active, "the run should have started against the broken backend"
        t.log_params({"a": 1})              # must not raise
        t.log_metrics({"score": 1.0})       # must not raise
        t.log_artifact("nowhere.json")      # must not raise

    # The local record survives even though every remote write failed.
    lines = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert '"score": 1.0' in lines[-1]
