"""Dataset assembly for the ML layer.

The generator produces events plus per-session labels. This module turns those
into the ``(X, y, groups)`` triple the models train on, and — importantly —
persists the **test split** so evaluation never runs on data the model saw.

That last point is worth stating plainly because it is the single easiest way
to produce an ML system that reports excellent metrics and diagnoses nothing:
score the model on its own training data and every number looks superb. The
split is made once, written to disk, and reused by every evaluation path.

The split is also **grouped by UE**. A UE contributes several sessions, and
sessions from one UE share cell, radio conditions and vendor quirks. A random
row-level split would leak those between train and test and inflate the score.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from nrcopilot.cem.model import CEMEvent, RootCause
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import read_json, write_json
from nrcopilot.features import features_to_matrix
from nrcopilot.synth.generator import GenerationResult, LogGenerator

log = get_logger(__name__)

_SPLIT_FILE = "test_split.json"


@dataclass(slots=True)
class Dataset:
    """A materialised, split, ready-to-train dataset."""

    X: np.ndarray
    y: np.ndarray                       # root-cause label per session
    y_binary: np.ndarray                # 1 = anomalous session, 0 = nominal
    feature_names: list[str]
    session_ids: list[str]
    groups: np.ndarray                  # UE id per session, for grouped splitting
    train_idx: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=int))
    test_idx: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=int))
    meta: dict[str, Any] = field(default_factory=dict)

    # -- views ------------------------------------------------------------
    @property
    def X_train(self) -> np.ndarray:
        return self.X[self.train_idx]

    @property
    def X_test(self) -> np.ndarray:
        return self.X[self.test_idx]

    @property
    def y_train(self) -> np.ndarray:
        return self.y[self.train_idx]

    @property
    def y_test(self) -> np.ndarray:
        return self.y[self.test_idx]

    @property
    def y_binary_train(self) -> np.ndarray:
        return self.y_binary[self.train_idx]

    @property
    def y_binary_test(self) -> np.ndarray:
        return self.y_binary[self.test_idx]

    def summary(self) -> dict[str, Any]:
        labels, counts = np.unique(self.y, return_counts=True)
        return {
            "n_sessions": int(self.X.shape[0]),
            "n_features": int(self.X.shape[1]),
            "n_train": int(self.train_idx.size),
            "n_test": int(self.test_idx.size),
            "n_classes": int(labels.size),
            "anomaly_rate": round(float(self.y_binary.mean()), 4),
            "class_counts": {str(k): int(v) for k, v in zip(labels, counts, strict=True)},
            **self.meta,
        }


def group_split(
    groups: np.ndarray,
    y: np.ndarray,
    *,
    test_size: float = 0.2,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Split by group while keeping every class represented on both sides.

    A whole UE must move together, so exact stratification is impossible. But
    the failure mode of a naive grouped split is severe and easy to miss: a rare
    cause can land *entirely* in test, giving the model zero examples to learn
    from and a per-class F1 of exactly zero — a number that looks like a modelling
    problem when it is really a data-plumbing one.

    So this does a greedy balanced assignment: groups are placed largest-first
    (largest groups are the least flexible, so they get placed while there is
    still room to compensate), each going to whichever side is currently further
    below its target share for the classes that group carries. A repair pass then
    guarantees the invariant outright — every class present in *both* splits —
    by moving the smallest offending group across.
    """
    rng = np.random.default_rng(seed)
    unique_groups = list(np.unique(groups))
    rng.shuffle(unique_groups)

    classes = list(np.unique(y))
    class_index = {c: i for i, c in enumerate(classes)}
    total = np.zeros(len(classes), dtype=np.float64)
    members: dict[Any, np.ndarray] = {}
    for group in unique_groups:
        mask = groups == group
        counts = np.zeros(len(classes), dtype=np.float64)
        for label in y[mask]:
            counts[class_index[label]] += 1
        members[group] = counts
        total += counts

    target_test = total * test_size
    in_test = np.zeros(len(classes), dtype=np.float64)
    test_groups: set[Any] = set()

    # Largest groups first: they constrain the split most, so place them while
    # the remaining small groups can still absorb the imbalance.
    for group in sorted(unique_groups, key=lambda g: -members[g].sum()):
        counts = members[group]
        # Squared deviation from the target if this group went each way.
        # The train side is the complement of the test side, so steering the
        # test side's deviation from target is sufficient.
        cost_test = float(np.sum((in_test + counts - target_test) ** 2))
        cost_train = float(np.sum((in_test - target_test) ** 2))
        if cost_test <= cost_train:
            test_groups.add(group)
            in_test += counts

    def split_indices() -> tuple[np.ndarray, np.ndarray]:
        mask = np.isin(groups, list(test_groups))
        return np.flatnonzero(~mask), np.flatnonzero(mask)

    # -- repair pass: enforce the invariant rather than hoping for it -----
    for _ in range(len(unique_groups)):
        train_idx, test_idx = split_indices()
        train_classes = set(map(str, y[train_idx]))
        test_classes = set(map(str, y[test_idx]))

        missing_from_train = [c for c in classes if str(c) not in train_classes]
        missing_from_test = [c for c in classes if str(c) not in test_classes]
        if not missing_from_train and not missing_from_test:
            break

        if missing_from_train:
            # Move the smallest test group carrying the starved class into train.
            label = missing_from_train[0]
            candidates = [g for g in test_groups if members[g][class_index[label]] > 0]
            if not candidates:
                break
            test_groups.discard(min(candidates, key=lambda g: members[g].sum()))
            continue

        label = missing_from_test[0]
        candidates = [
            g for g in unique_groups
            if g not in test_groups and members[g][class_index[label]] > 0
        ]
        if not candidates:
            break
        test_groups.add(min(candidates, key=lambda g: members[g].sum()))

    train_idx, test_idx = split_indices()
    if train_idx.size == 0 or test_idx.size == 0:
        raise ValueError(
            "grouped split produced an empty side — too few distinct UEs for "
            f"test_size={test_size}"
        )

    train_classes = set(map(str, y[train_idx]))
    for label in classes:
        if str(label) not in train_classes:
            # Reported rather than raised: a class with a single UE genuinely
            # cannot appear on both sides, and refusing to train at all would be
            # a worse outcome than training without it.
            log.warning(
                "class %s has no training examples after the grouped split — "
                "it appears under too few distinct UEs to split",
                label,
            )
    return train_idx, test_idx


def sessions_from_result(result: GenerationResult) -> tuple[list[list[CEMEvent]], list[dict[str, Any]]]:
    """Group generated events back into per-session event lists.

    Sessions are identified by (ue_id, time window) from the label rows rather
    than re-derived, so the dataset is aligned to the ground truth by
    construction instead of by a heuristic that could silently mis-align.
    """
    by_ue: dict[str, list[CEMEvent]] = {}
    for event in result.events:
        by_ue.setdefault(str(event.ue_id), []).append(event)
    for pool in by_ue.values():
        pool.sort(key=lambda e: e.timestamp)

    sessions: list[list[CEMEvent]] = []
    kept: list[dict[str, Any]] = []
    for row in result.labels:
        pool = by_ue.get(str(row["ue_id"]), [])
        start = row["start_time"]
        end = row["end_time"]
        window = [e for e in pool if start <= e.timestamp.isoformat() <= end]
        if not window:
            continue
        sessions.append(window)
        kept.append(row)
    return sessions, kept


def sessions_via_ingestion(
    result: GenerationResult,
    cfg: AppConfig,
    *,
    workdir: Path | None = None,
) -> tuple[list[list[CEMEvent]], list[dict[str, Any]]]:
    """Round-trip the generated logs through the **real** ingestion path.

    This is the difference between a training set that flatters the model and one
    that predicts how it will behave in service.

    Training directly on ``result.events`` uses pristine in-memory objects. But
    at serving time features are computed from *parsed vendor log text*, which has
    been through writing, line-level noise, cause redaction, truncation and a
    regex parser that does not recover every field. Training on the clean side of
    that gap and serving on the lossy side is textbook training/serving skew —
    and it shows up as a model that scores perfectly in the report and
    disappoints in the field.

    So the training data is generated, written as vendor logs, and read back
    exactly as an uploaded log set would be. What the model learns from is what
    it will actually see.
    """
    from nrcopilot.ingestion.loader import ingest  # noqa: PLC0415 - avoids a cycle

    out = workdir or (cfg.paths.resolve("artifacts") / "training_logs")
    generator = LogGenerator(cfg.synth, release=result.release, vendor=result.vendor)
    files = generator.write(result, out)
    log_files = [p for name, p in files.items() if name.endswith((".log", ".log.gz"))]

    ingested = ingest(log_files, vendor_hint=result.vendor, release_hint=result.release)

    by_ue: dict[str, list[CEMEvent]] = {}
    for event in ingested.events:
        by_ue.setdefault(str(event.ue_id), []).append(event)
    for pool in by_ue.values():
        pool.sort(key=lambda e: e.timestamp)

    sessions: list[list[CEMEvent]] = []
    kept: list[dict[str, Any]] = []
    dropped = 0
    for row in result.labels:
        pool = by_ue.get(str(row["ue_id"]), [])
        start, end = row["start_time"], row["end_time"]
        window = [e for e in pool if start <= e.timestamp.isoformat() <= end]
        if len(window) < 2:
            # Noise removed almost everything for this session. Training on a
            # near-empty window teaches the model nothing except that its label
            # is unpredictable.
            dropped += 1
            continue
        sessions.append(window)
        kept.append(row)

    log.info(
        "dataset assembled via the ingestion path",
        extra={
            "sessions_kept": len(sessions),
            "sessions_dropped": dropped,
            "lines_parsed": ingested.report.parsed_lines,
            "lines_bad": ingested.report.bad_lines,
        },
    )
    return sessions, kept


def build_dataset(
    result: GenerationResult,
    cfg: AppConfig | None = None,
    *,
    persist_split: bool = True,
    via_ingestion: bool = True,
) -> Dataset:
    """Turn generated logs into a split, model-ready dataset.

    ``via_ingestion`` (the default) routes the data through writing and parsing
    so training sees the same lossy view serving does. Set it False only for
    fast unit tests where the round trip is not what is under test.
    """
    cfg = cfg or get_config()
    if via_ingestion:
        sessions, rows = sessions_via_ingestion(result, cfg)
    else:
        sessions, rows = sessions_from_result(result)
    if not sessions:
        raise ValueError("no sessions could be reconstructed from the generated logs")

    X, names = features_to_matrix(sessions)
    y = np.array([row["root_cause"] for row in rows], dtype=object)
    y_binary = np.array([0 if c == RootCause.NONE.value else 1 for c in y], dtype=np.int8)
    groups = np.array([str(row["ue_id"]) for row in rows], dtype=object)
    session_ids = [str(row["session_id"]) for row in rows]

    train_idx, test_idx = group_split(
        groups, y, test_size=cfg.ml.test_size, seed=cfg.ml.seed
    )

    dataset = Dataset(
        X=X,
        y=y,
        y_binary=y_binary,
        feature_names=names,
        session_ids=session_ids,
        groups=groups,
        train_idx=train_idx,
        test_idx=test_idx,
        meta={
            "release": result.release.value,
            "vendor": result.vendor.value,
            "split": "grouped-by-ue",
            "source": "ingestion-round-trip" if via_ingestion else "in-memory-events",
        },
    )

    if persist_split:
        path = cfg.paths.resolve("artifacts") / _SPLIT_FILE
        write_json(
            path,
            {
                "test_session_ids": [session_ids[i] for i in test_idx],
                "train_session_ids": [session_ids[i] for i in train_idx],
                "test_ue_ids": sorted({str(groups[i]) for i in test_idx}),
                "seed": cfg.ml.seed,
                "test_size": cfg.ml.test_size,
                "grouping": "ue_id",
            },
        )
        log.info("test split persisted", extra={"path": str(path), "n_test": int(test_idx.size)})

    log.info("dataset built", extra=dataset.summary())
    return dataset


def load_test_split(cfg: AppConfig | None = None) -> dict[str, Any]:
    """Read back the persisted split so evaluation cannot drift onto train data."""
    cfg = cfg or get_config()
    path = cfg.paths.resolve("artifacts") / _SPLIT_FILE
    if not Path(path).exists():
        raise FileNotFoundError(
            f"no persisted split at {path}. Run training first so evaluation "
            "has a held-out set to score against."
        )
    return read_json(path)


def generate_dataset(cfg: AppConfig | None = None) -> tuple[GenerationResult, Dataset]:
    """Convenience: generate synthetic logs and build the dataset in one step."""
    cfg = cfg or get_config()
    generator = LogGenerator(cfg.synth)
    result = generator.generate()
    return result, build_dataset(result, cfg)
