"""The agentic analysis pipeline — nine steps from raw logs to an answer.

This is the module that decides *how the system thinks*. Everything else is a
capability; this is the reasoning order, and the order is the design.

    1. Resolve the release        — which 3GPP rules even apply
    2. Select the session         — which UE, which window, which question
    3. Run the rule engine        — deterministic, explainable telecom logic
    4. Correlate across layers    — which layer broke *first*
    5. Score with the models      — anomaly detection + RCA classifier
    6. Adjudicate                 — rules vs model, with rules leading
    7. Retrieve specification     — release-aware, grounded in the finding
    8. Assemble evidence          — numbered, citable, ranked
    9. Generate and verify        — narrate, then check it stayed grounded

**Why rules lead and the model follows.** The rule engine is deterministic,
explainable and, on clean logs, more accurate than the classifier. An operator
can read a rule and disagree with it; they cannot read a forest. So the model
never overrides a confident rule-based conclusion — it corroborates it, raises
confidence when it agrees, and is reported as an *alternative to rule out* when
it does not. The one place the model leads is where the rules go silent: a
redacted or partial log where no rule can fire but the cross-layer statistics
still say something.

**Why retrieval comes after diagnosis, not before.** Retrieving on the
engineer's raw question ("why did registration fail?") returns generic material.
Retrieving on the *established finding* ("RACH failure at MAC, TS 38.321 §5.1.4,
Rel-17") returns the clause that actually explains it. The diagnosis is the
better query, so it has to exist first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any

from nrcopilot.cem.model import (
    STACK_ORDER,
    CEMEvent,
    CorrelationChain,
    Evidence,
    Finding,
    Layer,
    LayerHealth,
    RCAResult,
    RootCause,
    Severity,
    UESession,
)
from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import truncate
from nrcopilot.correlation.engine import CorrelationEngine, build_timeline
from nrcopilot.ingestion.loader import IngestedLogs
from nrcopilot.llm.client import GroundingReport, LLMClient
from nrcopilot.rules.engine import RuleEngine
from nrcopilot.rag.retriever import ReleaseAwareRetriever, RetrievalResult

log = get_logger(__name__)

#: Evidence from an unrelated configuration finding is worth reporting, but must
#: never outrank evidence for the diagnosis itself.
CONFIG_UNRELATED_BAND = 0.50

#: Below this the rule engine has not really concluded anything, and the model's
#: opinion becomes the more informative one.
RULE_SILENCE_THRESHOLD = 0.35


@dataclass(slots=True)
class PipelineTrace:
    """Per-step timings and decisions — the audit trail for one analysis."""

    steps: list[dict[str, Any]] = field(default_factory=list)

    def record(self, step: str, elapsed_ms: float, **detail: Any) -> None:
        self.steps.append({"step": step, "elapsed_ms": round(elapsed_ms, 2), **detail})

    @property
    def total_ms(self) -> float:
        return round(sum(s["elapsed_ms"] for s in self.steps), 2)

    def to_dict(self) -> dict[str, Any]:
        return {"steps": self.steps, "total_ms": self.total_ms}


class AnalysisPipeline:
    """Runs the nine-step reasoning pipeline over one ingested log set."""

    def __init__(
        self,
        cfg: AppConfig | None = None,
        *,
        retriever: ReleaseAwareRetriever | None = None,
        llm: LLMClient | None = None,
        classifier: Any = None,
        detector: Any = None,
    ) -> None:
        self.cfg = cfg or get_config()
        self.rules = RuleEngine(self.cfg.rules)
        self.correlation = CorrelationEngine()
        self.retriever = retriever
        self.llm = llm or LLMClient(self.cfg)
        self.classifier = classifier
        self.detector = detector

    # -- lazy component loading ------------------------------------------
    def _get_retriever(self) -> ReleaseAwareRetriever | None:
        if self.retriever is None:
            try:
                from nrcopilot.rag.index import ensure_index  # noqa: PLC0415

                self.retriever = ReleaseAwareRetriever(ensure_index(self.cfg), cfg=self.cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("knowledge base unavailable, answering without spec context (%s)", exc)
        return self.retriever

    def _get_models(self) -> tuple[Any, Any]:
        """Load the models if they exist. Their absence is not an error.

        The rule engine and correlation engine carry the diagnosis on their own;
        the models add corroboration. A freshly cloned repo with no trained
        artefacts should still answer questions.
        """
        if self.classifier is None:
            try:
                from nrcopilot.ml.classifier import RCAClassifier  # noqa: PLC0415

                if RCAClassifier.exists(self.cfg):
                    self.classifier = RCAClassifier.load(cfg=self.cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("RCA classifier unavailable (%s)", exc)
        if self.detector is None:
            try:
                from nrcopilot.ml.anomaly import AnomalyDetector  # noqa: PLC0415

                if AnomalyDetector.exists(self.cfg):
                    self.detector = AnomalyDetector.load(cfg=self.cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("anomaly detector unavailable (%s)", exc)
        return self.classifier, self.detector

    # ===================================================================
    # The pipeline
    # ===================================================================
    def analyse(
        self,
        logs: IngestedLogs,
        question: str,
        *,
        release: str | Release | None = None,
        ue_id: str | None = None,
        cell_id: str | None = None,
        session_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        top_k: int | None = None,
    ) -> RCAResult:
        """Answer one troubleshooting question about one ingested log set.

        Scope narrows in this order: an explicit ``session_id`` is exact; a time
        window is next; then UE and cell. A UE routinely has several sessions in
        one capture, so ``ue_id`` alone is ambiguous — it resolves to the most
        severe session for that UE, which is the right default for "why did this
        subscriber fail?" but the wrong one for "explain this specific event".
        The narrower parameters exist for the second question.
        """
        trace = PipelineTrace()
        started = perf_counter()

        # -- 1. Resolve the release ---------------------------------------
        t = perf_counter()
        resolved, source = self._resolve_release(release, logs)
        trace.record(
            "resolve_release", (perf_counter() - t) * 1000,
            release=resolved.value, source=source,
        )

        # -- 2. Select the session ----------------------------------------
        t = perf_counter()
        events, session = self._select_session(
            logs, question, ue_id, cell_id,
            session_id=session_id, since=since, until=until,
        )
        trace.record(
            "select_session", (perf_counter() - t) * 1000,
            n_events=len(events),
            ue_id=session.ue_id if session else None,
        )

        result = RCAResult(
            question=question,
            ue_id=(session.ue_id if session else ue_id),
            cell_id=(session.cell_id if session else cell_id),
            session_id=(session.session_id if session else None),
            release=resolved,
            release_source=source,
        )

        if not events:
            result.explanation = (
                "No events matched the requested scope, so there is nothing to "
                "analyse. Check the UE or cell identifier, or upload the log "
                "covering the time of the failure."
            )
            result.latency_ms = (perf_counter() - started) * 1000.0
            result.timeline = []
            return result

        # -- 3. Rules -----------------------------------------------------
        t = perf_counter()
        findings = self.rules.evaluate(events, resolved)
        trace.record("rules", (perf_counter() - t) * 1000, n_findings=len(findings))

        # -- 4. Correlate --------------------------------------------------
        t = perf_counter()
        layer_status, chain = self.correlation.analyse(events, findings)
        rule_cause, rule_confidence = self.correlation.infer_root_cause(chain, findings)
        trace.record(
            "correlate", (perf_counter() - t) * 1000,
            origin=Layer(chain.origin_layer).value if chain.chain else None,
            rule_cause=rule_cause.value,
            rule_confidence=round(rule_confidence, 3),
        )

        # -- 5. Models -----------------------------------------------------
        t = perf_counter()
        classifier, detector = self._get_models()
        prediction = None
        anomaly = None
        if classifier is not None:
            try:
                prediction = classifier.predict(events)
            except Exception as exc:  # noqa: BLE001
                log.warning("classifier prediction failed (%s)", exc)
        if detector is not None:
            try:
                anomaly = detector.assess(events)
                result.anomaly_score = anomaly.score
                result.is_anomalous = anomaly.is_anomalous
            except Exception as exc:  # noqa: BLE001
                log.warning("anomaly scoring failed (%s)", exc)
        trace.record(
            "models", (perf_counter() - t) * 1000,
            predicted=prediction.root_cause.value if prediction else None,
            anomaly_score=round(anomaly.score, 3) if anomaly else None,
        )

        # -- 6. Adjudicate --------------------------------------------------
        t = perf_counter()
        cause, confidence, adjudication = self._adjudicate(
            rule_cause, rule_confidence, prediction, findings,
            layer_status=layer_status, anomaly=anomaly,
        )
        result.root_cause = cause
        result.confidence = confidence
        result.cause_probabilities = adjudication.get("probabilities", [])
        trace.record("adjudicate", (perf_counter() - t) * 1000, **{
            k: v for k, v in adjudication.items() if k != "probabilities"
        })

        # -- 7. Retrieve ----------------------------------------------------
        t = perf_counter()
        retrieval = self._retrieve(cause, chain, findings, question, resolved, top_k)
        trace.record(
            "retrieve", (perf_counter() - t) * 1000,
            n_passages=len(retrieval.passages) if retrieval else 0,
            n_warnings=len(retrieval.release_warnings) if retrieval else 0,
        )

        # -- 8. Assemble evidence --------------------------------------------
        t = perf_counter()
        self._populate(result, events, findings, chain, layer_status, retrieval, anomaly)
        trace.record("evidence", (perf_counter() - t) * 1000, n_evidence=len(result.evidence))

        # -- 9. Generate and verify ------------------------------------------
        t = perf_counter()
        response, grounding = self.llm.explain(
            result,
            context=retrieval.context_block() if retrieval else "",
            release_warnings=retrieval.release_warnings if retrieval else [],
            model_prediction=(
                {**prediction.to_dict(),
                 "disagrees_with_rules": adjudication.get("disagreement", False)}
                if prediction else None
            ),
        )
        result.explanation = response.text
        result.llm_provider = response.provider
        trace.record(
            "generate", (perf_counter() - t) * 1000,
            provider=response.provider, grounded=grounding.grounded,
        )

        result.latency_ms = (perf_counter() - started) * 1000.0
        result.evidence_available = bool(result.evidence)
        result.spec_reference_available = bool(result.spec_refs)

        log.info(
            "analysis complete",
            extra={
                "root_cause": str(result.root_cause),
                "confidence": round(result.confidence, 3),
                "release": resolved.value,
                "latency_ms": round(result.latency_ms, 1),
                "grounded": grounding.grounded,
            },
        )
        result.trace = trace.to_dict()
        result.grounding = grounding.to_dict()
        return result

    # ===================================================================
    # Steps
    # ===================================================================
    def _resolve_release(
        self, requested: str | Release | None, logs: IngestedLogs
    ) -> tuple[Release, str]:
        """Decide which release governs this analysis, and record why.

        Precedence is explicit: what the engineer selected in the UI beats what
        was detected in the logs, which beats the configured default. Recording
        the *source* matters as much as the value — an engineer seeing a
        surprising release-gated recommendation needs to know whether they chose
        that release or the parser guessed it.
        """
        chosen = parse_release(requested) if requested is not None else Release.AUTO
        if chosen is not Release.AUTO:
            return chosen, "selected"
        detected = getattr(logs, "release", Release.AUTO)
        if detected and detected is not Release.AUTO:
            return detected, "detected from logs"
        return parse_release(self.cfg.default_release), "configuration default"

    def _select_session(
        self,
        logs: IngestedLogs,
        question: str,
        ue_id: str | None,
        cell_id: str | None,
        *,
        session_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[CEMEvent], UESession | None]:
        """Pick the events the question is about.

        An exact session identifier is definitive. Otherwise a time window, then
        UE and cell, then the question text. Failing all of those, the most
        severe failing session is chosen — an engineer who uploads a capture and
        asks "why did registration fail?" means the session that failed, not the
        first one chronologically.
        """
        # An exact session reference short-circuits everything else.
        if session_id:
            for candidate in logs.sessions:
                if candidate.session_id == session_id:
                    return logs.events_for_session(candidate), candidate
            log.warning("session %s not found in this upload", session_id)

        if ue_id is None:
            for session in logs.sessions:
                if session.ue_id and session.ue_id in question:
                    ue_id = session.ue_id
                    break

        candidates = list(logs.sessions)
        if ue_id:
            candidates = [s for s in candidates if s.ue_id == ue_id]
        if cell_id:
            candidates = [s for s in candidates if s.cell_id == cell_id]
        if since or until:
            # Overlap, not containment: a capture window rarely aligns exactly
            # with a session boundary, and requiring containment would silently
            # return nothing for a window drawn around the failure itself.
            windowed = [
                s for s in candidates
                if (until is None or s.start_time <= until)
                and (since is None or s.end_time >= since)
            ]

            # Many vendor logs (OpenAirInterface and srsRAN among them) record
            # only a time of day. Ingestion has to infer the date, and when the
            # log carries no full date anywhere it falls back to the file's
            # modification time. An absolute window supplied by the caller then
            # misses every event — not because the session is absent, but
            # because the two sides disagree about the day.
            #
            # Rather than return nothing, retry on time-of-day. A capture is
            # essentially never long enough for that to be ambiguous, and
            # silently returning no events would look like "no such session"
            # when the session is right there.
            if not windowed and candidates:
                def seconds_of_day(moment: datetime) -> float:
                    return (
                        moment.hour * 3600 + moment.minute * 60
                        + moment.second + moment.microsecond / 1e6
                    )

                low = seconds_of_day(since) if since else 0.0
                high = seconds_of_day(until) if until else 86400.0
                windowed = [
                    s for s in candidates
                    if seconds_of_day(s.start_time) <= high
                    and seconds_of_day(s.end_time) >= low
                ]
                if windowed:
                    log.info(
                        "time window matched on time-of-day; the logs carry no "
                        "date, so the ingested date was inferred",
                        extra={"n_candidates": len(windowed)},
                    )
            candidates = windowed
        if not candidates:
            scoped = logs.events
            if ue_id:
                scoped = [e for e in scoped if e.ue_id == ue_id]
            if cell_id:
                scoped = [e for e in scoped if e.cell_id == cell_id]
            if since:
                scoped = [e for e in scoped if e.timestamp >= since]
            if until:
                scoped = [e for e in scoped if e.timestamp <= until]
            return scoped, None

        def severity_of(session: UESession) -> tuple[int, int, float]:
            events = logs.events_for_session(session)
            worst = max((Severity(e.severity).rank for e in events), default=0)
            failed = 1 if session.outcome in {"FAILURE", "DEGRADED"} else 0
            return failed, worst, float(len(events))

        chosen = max(candidates, key=severity_of)
        return logs.events_for_session(chosen), chosen

    def _adjudicate(
        self,
        rule_cause: RootCause,
        rule_confidence: float,
        prediction: Any,
        findings: list[Finding],
        *,
        layer_status: list[Any] | None = None,
        anomaly: Any = None,
    ) -> tuple[RootCause, float, dict[str, Any]]:
        """Reconcile the rule-based conclusion with the model's.

        Four outcomes, each with a different confidence consequence:

        * **Agreement** — confidence rises. Two independent methods, one answer.
        * **Rules confident, model differs** — rules win. They are explainable
          and, on clean logs, more accurate; the model's answer is carried
          forward as an alternative for the engineer to rule out, not buried.
        * **Rules silent, model confident** — the model leads. This is the
          redacted-log case the classifier exists for.
        * **Both weak** — say so. A low-confidence answer honestly labelled is
          more useful than a high-confidence answer that is wrong.
        """
        detail: dict[str, Any] = {
            "rule_cause": rule_cause.value,
            "rule_confidence": round(rule_confidence, 3),
            "model_cause": prediction.root_cause.value if prediction else None,
            "model_confidence": round(prediction.confidence, 3) if prediction else None,
        }

        probabilities: list[dict[str, float]] = []
        if prediction:
            probabilities = [
                {"root_cause": cause, "probability": round(p, 4)}
                for cause, p in prediction.probabilities
            ]
        detail["probabilities"] = probabilities

        rules_silent = rule_cause is RootCause.NONE or rule_confidence < RULE_SILENCE_THRESHOLD

        # No rule fired *and* the model says the session is healthy. Two
        # independent methods agreeing on "nothing wrong" is the strongest
        # signal of health available, and it should not be overridden by the
        # correlation engine's fallback guess about which fault this layer
        # usually has.
        if prediction is not None and not findings and prediction.root_cause is RootCause.NONE:
            detail["decision"] = "no fault found (rules silent, model agrees)"
            detail["disagreement"] = False
            return RootCause.NONE, max(0.0, prediction.confidence), detail

        if prediction is None:
            detail["decision"] = "rules only (no model available)"
            detail["disagreement"] = False
            return rule_cause, rule_confidence, detail

        if rules_silent and prediction.is_confident and not findings:
            # The model may only lead when something *independently* says this
            # session is unwell: a layer marked degraded or failed, or the
            # anomaly detector flagging it against a model of normal traffic.
            #
            # Without this condition the branch fires on healthy sessions too —
            # the classifier is trained on a corpus where 44 % of sessions fail,
            # so asked about clean traffic it still names its most plausible
            # fault, confidently. That produced a diagnosed "fault" for one
            # healthy session in six. Rules going quiet because nothing is wrong
            # and rules going quiet because the log was redacted look identical
            # from the model's side; only this evidence tells them apart.
            unwell = any(
                str(getattr(s, "health", "")) in {"DEGRADED", "FAILED"}
                for s in (layer_status or [])
            ) or bool(anomaly is not None and anomaly.is_anomalous)

            if unwell:
                detail["decision"] = "model leads (rules silent, session anomalous)"
                detail["disagreement"] = False
                # Capped: a model-only answer with no rule corroboration and no
                # citable finding should never present as near-certain.
                return prediction.root_cause, min(prediction.confidence, 0.75), detail

            detail["decision"] = "no fault found (rules silent, session healthy)"
            detail["disagreement"] = False
            detail["model_suppressed"] = prediction.root_cause.value
            return RootCause.NONE, 0.0, detail

        if prediction.root_cause is rule_cause:
            detail["decision"] = "rules and model agree"
            detail["disagreement"] = False
            boosted = min(0.99, rule_confidence + 0.15 * prediction.confidence)
            return rule_cause, boosted, detail

        detail["decision"] = "rules lead, model disagrees"
        detail["disagreement"] = True
        # Disagreement is genuine information: it means the session does not look
        # like a textbook instance of the rule-based cause. Lowering confidence
        # is the honest response.
        return rule_cause, max(0.3, rule_confidence * 0.85), detail

    def _retrieve(
        self,
        cause: RootCause,
        chain: CorrelationChain,
        findings: list[Finding],
        question: str,
        release: Release,
        top_k: int | None,
    ) -> RetrievalResult | None:
        """Retrieve on the established diagnosis, not the raw question."""
        retriever = self._get_retriever()
        if retriever is None:
            return None

        spec_refs: list[str] = []
        for finding in findings[:3]:
            spec_refs.extend(finding.spec_refs)

        layer = Layer(chain.origin_layer) if chain.chain else None
        try:
            if cause is RootCause.NONE:
                # No fault: the engineer's own question is the best query there is.
                return retriever.retrieve(
                    question, release=release, layer=layer, top_k=top_k
                )
            return retriever.retrieve_for_finding(
                root_cause=cause.value,
                layer=layer,
                spec_refs=spec_refs,
                release=release,
                top_k=top_k,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("retrieval failed (%s)", exc)
            return None

    def _populate(
        self,
        result: RCAResult,
        events: list[CEMEvent],
        findings: list[Finding],
        chain: CorrelationChain,
        layer_status: list[Any],
        retrieval: RetrievalResult | None,
        anomaly: Any,
    ) -> None:
        """Fill in findings, layer status, timeline, evidence and actions."""
        result.findings = findings
        result.layer_status = layer_status
        result.correlation = chain if chain.chain else None
        result.timeline = build_timeline(events)
        result.severity = self._severity(findings, result.root_cause)
        result.root_cause_text = self._cause_text(result.root_cause, chain)
        result.evidence = self._build_evidence(events, findings, chain, retrieval, anomaly)

        refs: list[str] = []
        for finding in findings:
            refs.extend(finding.spec_refs)
        if retrieval:
            refs.extend(retrieval.citations())
        result.spec_refs = list(dict.fromkeys(refs))[:8]
        result.recommended_actions = self._actions(result.root_cause, findings, retrieval)

    def _build_evidence(
        self,
        events: list[CEMEvent],
        findings: list[Finding],
        chain: CorrelationChain,
        retrieval: RetrievalResult | None,
        anomaly: Any,
    ) -> list[Evidence]:
        """Numbered, ranked, citable evidence.

        Ranking matters more than it looks. The narrative cites by index, so the
        order decides what the engineer reads first. A configuration finding
        unrelated to the diagnosis is worth surfacing — it is a real ticket — but
        it must never appear above the evidence that explains the actual failure,
        which is why it is banded below everything else.
        """
        items: list[tuple[float, Evidence]] = []
        origin = Layer(chain.origin_layer) if chain.chain else None

        for finding in findings:
            layer = Layer(finding.layer)
            score = float(Severity(finding.severity).rank) / 4.0
            if origin and layer is origin:
                score += 0.35
            unrelated = (
                finding.suggests
                and origin
                and RootCause(finding.suggests).primary_layer is not origin
                and Severity(finding.severity).rank <= Severity.MEDIUM.rank
            )
            if unrelated:
                score = min(score, CONFIG_UNRELATED_BAND) - 0.5

            detail = finding.description
            if finding.metric_value is not None and finding.threshold is not None:
                detail += f" (measured {finding.metric_value:g}, threshold {finding.threshold:g})"
            items.append((score, Evidence(
                index=0, kind="rule", layer=layer, detail=detail,
                source=finding.rule_id, score=score,
                spec_ref=finding.spec_refs[0] if finding.spec_refs else None,
            )))

        # Raw log lines at the origin layer: the engineer wants to see the actual
        # event, not only the rule's summary of it.
        if origin:
            origin_events = [
                e for e in events
                if Layer(e.layer) is origin
                and Severity(e.severity).rank >= Severity.MEDIUM.rank
            ][:3]
            for event in origin_events:
                items.append((0.80, Evidence(
                    index=0, kind="log", layer=origin, timestamp=event.timestamp,
                    detail=f"{event.message} — {truncate(event.raw_log or str(event.parameters), 160)}",
                    source=event.source_file or "log", score=0.80,
                )))

        if chain.chain and chain.narrative:
            items.append((0.90, Evidence(
                index=0, kind="correlation", layer=origin,
                detail=chain.narrative, source="correlation-engine",
                score=chain.confidence,
            )))

        if anomaly is not None and anomaly.is_anomalous:
            drivers = ", ".join(f"{n}={v:g}" for n, v in anomaly.contributing[:3])
            items.append((0.45, Evidence(
                index=0, kind="model",
                detail=(f"Session scored {anomaly.score:.2f} against a model of normal "
                        f"traffic (threshold {anomaly.threshold:.2f}). Most unusual: {drivers}."),
                source="anomaly-detector", score=anomaly.score,
            )))

        if retrieval:
            for passage in retrieval.passages[:3]:
                if passage.release_status == "future":
                    continue
                items.append((0.55, Evidence(
                    index=0, kind="spec", detail=truncate(passage.chunk.text, 300),
                    source=passage.chunk.source_path, score=passage.score,
                    spec_ref=passage.citation,
                )))

        items.sort(key=lambda pair: -pair[0])
        evidence: list[Evidence] = []
        for i, (_, item) in enumerate(items[:12], start=1):
            item.index = i
            evidence.append(item)
        return evidence

    @staticmethod
    def _severity(findings: list[Finding], cause: RootCause) -> Severity:
        if cause is RootCause.NONE:
            return Severity.INFO
        if not findings:
            return Severity.MEDIUM
        return max((Severity(f.severity) for f in findings), key=lambda s: s.rank)

    @staticmethod
    def _cause_text(cause: RootCause, chain: CorrelationChain) -> str:
        if cause is RootCause.NONE:
            return "No fault was identified in the analysed session."
        readable = cause.value.replace("_", " ").lower()
        if chain.chain:
            origin = Layer(chain.origin_layer).value
            return (
                f"The session failed because of {readable}, which originated at "
                f"the {origin} layer and propagated upward through the stack."
            )
        return f"The session shows {readable}."

    def _actions(
        self,
        cause: RootCause,
        findings: list[Finding],
        retrieval: RetrievalResult | None,
    ) -> list[str]:
        """Concrete next steps, with anything the release forbids removed."""
        from nrcopilot.synth.scenarios import scenario_for  # noqa: PLC0415

        actions: list[str] = []
        scenario = scenario_for(cause)
        if scenario:
            actions.extend(scenario.recommended_actions)

        for finding in findings[:3]:
            if finding.spec_refs:
                actions.append(
                    f"Review {finding.spec_refs[0]} against the current "
                    f"{Layer(finding.layer).value} configuration for this cell."
                )

        if retrieval:
            for warning in retrieval.release_warnings:
                capability = warning.split(" is introduced")[0].strip().lower()
                actions = [a for a in actions if capability not in a.lower()]

        if not actions:
            actions.append(
                "Collect a full-verbosity capture covering the failure window; "
                "the current logs do not contain enough to attribute a cause."
            )
        return list(dict.fromkeys(actions))[:6]
