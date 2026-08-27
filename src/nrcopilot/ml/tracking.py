"""Experiment tracking that degrades gracefully.

MLflow is the intended tracker and is used whenever it is importable and a
tracking URI is reachable. When it is not — an air-gapped build, a CI job with
no network, a reviewer running the repo cold — training must still run and must
still leave an auditable record. So the fallback is a local JSON run log with
the same interface.

The rule this encodes: **observability should never be the reason a pipeline
fails.** A tracker that takes the training run down with it when the server is
unreachable is worse than no tracker.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import json_default, utcnow

log = get_logger(__name__)


@dataclass
class RunRecord:
    """One training run, in whichever backend is active."""

    run_name: str
    started_at: str
    params: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, float] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    backend: str = "local"
    finished_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_name": self.run_name,
            "backend": self.backend,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "params": self.params,
            "metrics": self.metrics,
            "tags": self.tags,
            "artifacts": self.artifacts,
        }


class Tracker:
    """MLflow if available, a local run log otherwise. Same calls either way."""

    def __init__(self, cfg: AppConfig | None = None, experiment: str = "nr-copilot") -> None:
        self.cfg = cfg or get_config()
        self.experiment = experiment
        self.record: RunRecord | None = None
        self._mlflow = None
        self._active = False

        try:  # pragma: no cover - depends on the environment
            import mlflow  # noqa: PLC0415

            mlflow.set_experiment(experiment)
            self._mlflow = mlflow
            log.info("tracking via MLflow", extra={"experiment": experiment})
        except Exception as exc:  # noqa: BLE001 - any failure means fall back
            log.info("MLflow unavailable, using local run log (%s)", type(exc).__name__)

    # -- lifecycle --------------------------------------------------------
    @contextmanager
    def run(self, run_name: str, tags: dict[str, str] | None = None) -> Iterator["Tracker"]:
        self.record = RunRecord(
            run_name=run_name,
            started_at=utcnow().isoformat(),
            tags=dict(tags or {}),
            backend="mlflow" if self._mlflow else "local",
        )
        if self._mlflow:  # pragma: no cover
            try:
                self._mlflow.start_run(run_name=run_name)
                self._active = True
                if tags:
                    self._mlflow.set_tags(tags)
            except Exception as exc:  # noqa: BLE001
                log.warning("MLflow run failed to start, continuing locally (%s)", exc)
                self._mlflow = None
                self.record.backend = "local"
        try:
            yield self
        finally:
            self.record.finished_at = utcnow().isoformat()
            if self._mlflow and self._active:  # pragma: no cover
                try:
                    self._mlflow.end_run()
                except Exception:  # noqa: BLE001
                    pass
                self._active = False
            self._flush()

    # -- logging ----------------------------------------------------------
    def log_params(self, params: dict[str, Any]) -> None:
        if self.record:
            self.record.params.update(params)
        if self._mlflow and self._active:  # pragma: no cover
            try:
                self._mlflow.log_params({k: str(v) for k, v in params.items()})
            except Exception as exc:  # noqa: BLE001
                log.warning("MLflow log_params failed: %s", exc)

    def log_metrics(self, metrics: dict[str, float], step: int | None = None) -> None:
        clean = {k: float(v) for k, v in metrics.items() if isinstance(v, (int, float))}
        if self.record:
            self.record.metrics.update(clean)
        if self._mlflow and self._active:  # pragma: no cover
            try:
                self._mlflow.log_metrics(clean, step=step)
            except Exception as exc:  # noqa: BLE001
                log.warning("MLflow log_metrics failed: %s", exc)

    def log_artifact(self, path: str | Path) -> None:
        if self.record:
            self.record.artifacts.append(str(path))
        if self._mlflow and self._active:  # pragma: no cover
            try:
                self._mlflow.log_artifact(str(path))
            except Exception as exc:  # noqa: BLE001
                log.warning("MLflow log_artifact failed: %s", exc)

    # -- local backend ----------------------------------------------------
    def _flush(self) -> None:
        if not self.record:
            return
        path = self.cfg.paths.resolve("artifacts") / "runs.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.record.to_dict(), default=json_default) + "\n")
        log.info(
            "run recorded",
            extra={
                "run": self.record.run_name,
                "backend": self.record.backend,
                "metrics": len(self.record.metrics),
            },
        )
