"""Transport-agnostic application service.

Every endpoint's real work lives here, as plain functions over plain
dictionaries. The FastAPI app in ``app.py`` and the dependency-free development
server in ``devserver.py`` are both thin adapters over this module.

**Why the indirection is worth it.** The service can be tested without starting
a web server, mocking a client or installing a framework — the behaviour under
test is a function call. It also means the application runs in an environment
where FastAPI is unavailable, which is not a hypothetical: an air-gapped
operator estate and a CI container with no package index both hit it. The API
contract is defined once and honoured by both transports, so they cannot drift.

Uploads are kept in a bounded in-memory registry keyed by an opaque id. Log sets
are large and re-parsing them for every question would dominate the latency, so
one upload is parsed once and then answered from repeatedly.
"""

from __future__ import annotations

import shutil
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from nrcopilot.cem.model import Layer, ProcedureType, Severity
from nrcopilot.cem.releases import RELEASES, Release, parse_release, selector_payload
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import utcnow
from nrcopilot.ingestion.loader import IngestedLogs, ingest
from nrcopilot.orchestrator.feature_analyzer import FeatureAnalyzer
from nrcopilot.orchestrator.pipeline import AnalysisPipeline

log = get_logger(__name__)

#: How many parsed log sets to keep. Each holds every event in memory, so this
#: is a memory bound, not a cache-hit-rate tuning knob.
MAX_UPLOADS = 8


class ServiceError(Exception):
    """An error with an HTTP status attached, so both transports agree on it."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class UploadRegistry:
    """Bounded LRU of parsed log sets, safe for concurrent request handling."""

    def __init__(self, limit: int = MAX_UPLOADS) -> None:
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._limit = limit
        self._lock = Lock()

    def put(self, upload_id: str, logs: IngestedLogs, meta: dict[str, Any]) -> None:
        with self._lock:
            self._items[upload_id] = {"logs": logs, "meta": meta}
            self._items.move_to_end(upload_id)
            while len(self._items) > self._limit:
                evicted, payload = self._items.popitem(last=False)
                # The parsed events go with it; the extracted files are removed
                # too, or a long-running server slowly fills its disk with log
                # sets nobody can reach any more.
                directory = payload["meta"].get("directory")
                if directory:
                    shutil.rmtree(directory, ignore_errors=True)
                log.info("evicted upload", extra={"upload_id": evicted})

    def get(self, upload_id: str) -> IngestedLogs:
        with self._lock:
            entry = self._items.get(upload_id)
            if entry is None:
                raise ServiceError(
                    f"Upload {upload_id!r} is not available. It may have expired — "
                    "upload the log set again.",
                    status=404,
                )
            self._items.move_to_end(upload_id)
            return entry["logs"]

    def latest(self) -> tuple[str, IngestedLogs]:
        with self._lock:
            if not self._items:
                raise ServiceError(
                    "No logs have been uploaded yet. Upload a log set, or load "
                    "the bundled sample, before asking a question.",
                    status=409,
                )
            upload_id = next(reversed(self._items))
            return upload_id, self._items[upload_id]["logs"]

    def resolve(self, upload_id: str | None) -> tuple[str, IngestedLogs]:
        if upload_id:
            return upload_id, self.get(upload_id)
        return self.latest()

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"upload_id": key, **{k: v for k, v in entry["meta"].items()
                                      if k != "directory"}}
                for key, entry in reversed(self._items.items())
            ]

    def __len__(self) -> int:
        return len(self._items)


class CopilotService:
    """The application, independent of how requests reach it."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or get_config()
        self.uploads = UploadRegistry()
        self.pipeline = AnalysisPipeline(self.cfg)
        self.features = FeatureAnalyzer(self.cfg)
        self.started_at = utcnow()

    # ===================================================================
    # Metadata
    # ===================================================================
    def health(self) -> dict[str, Any]:
        """Liveness plus which optional components actually loaded.

        Reporting *degraded* rather than failing is deliberate: the copilot
        answers questions with rules and correlation alone, so a missing model
        or index reduces the answer's corroboration without stopping the
        service. An operator needs to see that distinction.
        """
        from nrcopilot.ml.anomaly import AnomalyDetector  # noqa: PLC0415
        from nrcopilot.ml.classifier import RCAClassifier  # noqa: PLC0415
        from nrcopilot.rag.store import VectorStore  # noqa: PLC0415

        components = {
            "rules": True,
            "correlation": True,
            "knowledge_base": VectorStore.exists(self.cfg.paths.resolve("index")),
            "rca_classifier": RCAClassifier.exists(self.cfg),
            "anomaly_detector": AnomalyDetector.exists(self.cfg),
        }
        return {
            "status": "ok" if all(components.values()) else "degraded",
            "components": components,
            "llm": self.pipeline.llm.describe(),
            "uptime_seconds": round((utcnow() - self.started_at).total_seconds(), 1),
            "uploads_cached": len(self.uploads),
            "default_release": self.cfg.default_release,
        }

    def releases(self) -> dict[str, Any]:
        """The release selector the UI renders as a row of icons."""
        return {
            "releases": selector_payload(),
            "default": self.cfg.default_release,
        }

    def capabilities(self) -> dict[str, Any]:
        """Everything the UI needs to build its controls in one round trip."""
        return {
            "releases": selector_payload(),
            "default_release": self.cfg.default_release,
            "procedures": self.features.available_procedures(),
            "layers": [
                {"layer": layer.value, "depth": layer.depth}
                for layer in Layer
            ],
            "severities": [
                {"severity": s.value, "rank": s.rank, "icon": s.icon} for s in Severity
            ],
            "example_questions": [
                "Why did UE registration fail?",
                "What caused the handover failure on this cell?",
                "Why is throughput low when the radio looks healthy?",
                "Explain the radio link failure in this capture.",
                "Is the random access procedure conformant?",
            ],
        }

    def rules(self, release: str | None = None) -> dict[str, Any]:
        rel = parse_release(release) if release else parse_release(self.cfg.default_release)
        return self.pipeline.rules.describe(rel)

    def metrics(self) -> dict[str, Any]:
        """Training and robustness metrics, when a training run has produced them."""
        from nrcopilot.common.utils import read_json  # noqa: PLC0415

        out: dict[str, Any] = {}
        for name in ("metrics.json", "robustness.json"):
            path = self.cfg.paths.resolve("artifacts") / name
            if path.exists():
                out[name.removesuffix(".json")] = read_json(path)
        if not out:
            out["note"] = (
                "No model metrics yet. Run `python -m nrcopilot.ml.train` to "
                "train the models and produce them."
            )
        return out

    # ===================================================================
    # Ingestion
    # ===================================================================
    def upload(
        self,
        files: list[tuple[str, bytes]],
        *,
        release: str | None = None,
        vendor: str | None = None,
    ) -> dict[str, Any]:
        """Accept raw log files or archives and parse them into the CEM."""
        if not files:
            raise ServiceError("No files were supplied.")

        total = sum(len(payload) for _, payload in files)
        limit = self.cfg.ingestion.max_upload_mb * 1024 * 1024
        if total > limit:
            raise ServiceError(
                f"Upload is {total / 1e6:.1f} MB, above the "
                f"{self.cfg.ingestion.max_upload_mb} MB limit.",
                status=413,
            )

        upload_id = uuid.uuid4().hex[:12]
        directory = self.cfg.paths.resolve("uploads") / upload_id
        directory.mkdir(parents=True, exist_ok=True)

        written: list[Path] = []
        for name, payload in files:
            # Filenames arrive from a browser and are never trusted as paths.
            safe = Path(name).name or "upload.log"
            destination = directory / safe
            destination.write_bytes(payload)
            written.append(destination)

        return self._ingest_paths(
            upload_id, directory, written, release=release, vendor=vendor,
            source="upload",
        )

    def load_sample(self, *, release: str | None = None) -> dict[str, Any]:
        """Generate and ingest a sample log set so the UI is usable immediately.

        A troubleshooting tool with an empty state that says "upload something"
        cannot be evaluated by anyone who does not already have 5G logs to hand.
        This makes the first click productive.
        """
        from nrcopilot.cem.model import Vendor  # noqa: PLC0415
        from nrcopilot.synth.generator import LogGenerator  # noqa: PLC0415

        rel = parse_release(release) if release else parse_release(self.cfg.default_release)
        upload_id = f"sample-{uuid.uuid4().hex[:8]}"
        directory = self.cfg.paths.resolve("samples") / upload_id
        directory.mkdir(parents=True, exist_ok=True)

        synth = self.cfg.synth.model_copy(update={"n_sessions": 120, "n_ues": 80})
        generator = LogGenerator(synth, release=rel, vendor=Vendor.ERICSSON)
        result = generator.generate()
        files = generator.write(result, directory)
        log_files = [p for name, p in files.items() if name.endswith((".log", ".log.gz"))]

        payload = self._ingest_paths(
            upload_id, directory, log_files,
            release=rel.value, vendor=Vendor.ERICSSON.value, source="sample",
        )
        payload["sample"] = True
        payload["ground_truth_available"] = True
        return payload

    def _ingest_paths(
        self,
        upload_id: str,
        directory: Path,
        paths: list[Path],
        *,
        release: str | None,
        vendor: str | None,
        source: str,
    ) -> dict[str, Any]:
        from nrcopilot.cem.model import Vendor  # noqa: PLC0415

        vendor_hint = None
        if vendor:
            try:
                vendor_hint = Vendor(vendor)
            except ValueError:
                log.warning("unknown vendor hint %r, detecting instead", vendor)

        try:
            logs = ingest(
                paths,
                vendor_hint=vendor_hint,
                release_hint=parse_release(release) if release else Release.AUTO,
                upload_id=upload_id,
            )
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(directory, ignore_errors=True)
            raise ServiceError(f"Could not parse the logs: {exc}", status=422) from exc

        if not logs.events:
            shutil.rmtree(directory, ignore_errors=True)
            raise ServiceError(
                "No events could be parsed. The files may be a log format this "
                "build does not recognise — supported vendors are listed at "
                "/api/v1/capabilities.",
                status=422,
            )

        meta = {
            "source": source,
            "uploaded_at": utcnow().isoformat(),
            "n_events": len(logs.events),
            "n_sessions": len(logs.sessions),
            "release": logs.release.value,
            "directory": str(directory),
        }
        self.uploads.put(upload_id, logs, meta)

        report = logs.report.as_dict()
        if report.get("bad_line_ratio", 0) > self.cfg.ingestion.max_bad_line_ratio:
            report["warning"] = (
                f"{report['bad_line_ratio']:.1%} of lines could not be parsed. "
                "Results may be incomplete — check that the vendor was detected "
                "correctly."
            )

        return {
            "upload_id": upload_id,
            "report": report,
            "release_detected": logs.release.value,
            "sessions": self._session_summaries(logs)[:50],
        }

    @staticmethod
    def _session_summaries(logs: IngestedLogs) -> list[dict[str, Any]]:
        """Sessions ranked so the interesting ones are first.

        A capture holds hundreds of sessions and almost all of them are healthy.
        Presenting them chronologically buries the failure the engineer opened
        the tool to find.
        """
        rows: list[tuple[float, dict[str, Any]]] = []
        for session in logs.sessions:
            events = logs.events_for_session(session)
            worst = max((Severity(e.severity).rank for e in events), default=0)
            failed = session.outcome in {"FAILURE", "DEGRADED"}
            rows.append((
                (2.0 if failed else 0.0) + worst,
                {
                    "session_id": session.session_id,
                    "ue_id": session.ue_id,
                    "cell_id": session.cell_id,
                    "procedure": session.procedure,
                    "outcome": session.outcome,
                    "n_events": len(events),
                    "severity": Severity(max(
                        (Severity(e.severity) for e in events),
                        key=lambda s: s.rank, default=Severity.INFO,
                    )).value if events else Severity.INFO.value,
                    "start_time": session.start_time.isoformat(),
                    "end_time": session.end_time.isoformat(),
                },
            ))
        rows.sort(key=lambda pair: -pair[0])
        return [row for _, row in rows]

    def sessions(self, upload_id: str | None = None) -> dict[str, Any]:
        resolved, logs = self.uploads.resolve(upload_id)
        return {"upload_id": resolved, "sessions": self._session_summaries(logs)}

    def uploads_list(self) -> dict[str, Any]:
        return {"uploads": self.uploads.list()}

    # ===================================================================
    # Analysis
    # ===================================================================
    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/analyze."""
        question = str(payload.get("question", "")).strip()
        if len(question) < 3:
            raise ServiceError("Ask a question of at least three characters.")

        upload_id, logs = self.uploads.resolve(payload.get("upload_id"))
        since = _parse_time(payload.get("since"))
        until = _parse_time(payload.get("until"))

        result = self.pipeline.analyse(
            logs,
            question,
            release=payload.get("release"),
            ue_id=payload.get("ue_id") or None,
            cell_id=payload.get("cell_id") or None,
            session_id=payload.get("session_id") or None,
            since=since,
            until=until,
            top_k=int(payload.get("top_k") or self.cfg.rag.top_k),
        )

        body = result.model_dump(mode="json")
        body["upload_id"] = upload_id
        body["markdown"] = result.to_markdown()
        body["layer_strip"] = result.layer_strip()
        return body

    def feature(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v1/feature — procedure conformance."""
        procedure = str(payload.get("procedure", "")).strip().upper()
        if not procedure:
            raise ServiceError("Name the procedure to check.")
        try:
            proc = ProcedureType(procedure)
        except ValueError as exc:
            available = [p["procedure"] for p in self.features.available_procedures()]
            raise ServiceError(
                f"Unknown procedure {procedure!r}. Available: {', '.join(available)}.",
            ) from exc

        upload_id, logs = self.uploads.resolve(payload.get("upload_id"))
        events, session = self.pipeline._select_session(
            logs,
            payload.get("question", "") or "",
            payload.get("ue_id") or None,
            payload.get("cell_id") or None,
            session_id=payload.get("session_id") or None,
            since=_parse_time(payload.get("since")),
            until=_parse_time(payload.get("until")),
        )
        if not events:
            raise ServiceError(
                "No events matched that scope, so there is no procedure to check.",
                status=404,
            )

        analysis = self.features.analyse(events, proc, release=payload.get("release"))
        body = analysis.to_dict()
        body["upload_id"] = upload_id
        body["ue_id"] = session.ue_id if session else payload.get("ue_id")
        body["session_id"] = session.session_id if session else None
        return body

    def timeline(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The event timeline for one scope, for the UI's timeline panel."""
        from nrcopilot.correlation.engine import build_timeline  # noqa: PLC0415

        upload_id, logs = self.uploads.resolve(payload.get("upload_id"))
        events, session = self.pipeline._select_session(
            logs, "", payload.get("ue_id") or None, payload.get("cell_id") or None,
            session_id=payload.get("session_id") or None,
            since=_parse_time(payload.get("since")),
            until=_parse_time(payload.get("until")),
        )
        return {
            "upload_id": upload_id,
            "session_id": session.session_id if session else None,
            "ue_id": session.ue_id if session else payload.get("ue_id"),
            "n_events": len(events),
            "timeline": build_timeline(events, limit=int(payload.get("limit") or 60)),
        }

    def search(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Direct 3GPP knowledge-base search, release-aware."""
        query = str(payload.get("query", "")).strip()
        if not query:
            raise ServiceError("Supply a query.")
        retriever = self.pipeline._get_retriever()
        if retriever is None:
            raise ServiceError(
                "The knowledge base index is not built. Run "
                "`python -m nrcopilot.rag.index build`.",
                status=503,
            )
        result = retriever.retrieve(
            query,
            release=payload.get("release"),
            layer=payload.get("layer") or None,
            top_k=int(payload.get("top_k") or self.cfg.rag.top_k),
        )
        return result.to_dict()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    from nrcopilot.common.utils import parse_ts  # noqa: PLC0415

    return parse_ts(value)


#: One service instance per process. Both transports share it, so an upload made
#: through one is visible to the other.
_service: CopilotService | None = None


def get_service(cfg: AppConfig | None = None) -> CopilotService:
    global _service
    if _service is None:
        _service = CopilotService(cfg)
    return _service


def reset_service() -> None:
    """Drop the singleton — used by tests to get a clean registry."""
    global _service
    _service = None
