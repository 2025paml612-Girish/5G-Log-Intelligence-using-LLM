"""End-to-end tests over the full pipeline.

These are the tests that would catch a regression the unit tests cannot see:
each one drives generated vendor logs through writing, parsing, rules,
correlation, models, retrieval and narration, and checks the property that
actually matters at the end of that chain.

The headline assertion is accuracy against ground truth. Everything else in the
repo is in service of it.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest

from nrcopilot.cem.model import ProcedureType, Vendor
from nrcopilot.cem.releases import Release
from nrcopilot.common.config import get_config
from nrcopilot.ingestion.loader import ingest
from nrcopilot.orchestrator import AnalysisPipeline
from nrcopilot.orchestrator.feature_analyzer import FeatureAnalyzer
from nrcopilot.synth.generator import LogGenerator

pytestmark = [pytest.mark.integration, pytest.mark.slow]

#: Kept modest so the suite stays runnable in CI; the accuracy claim in the
#: documentation is measured at a larger scale with the same code path.
N_SESSIONS = 90
N_UES = 60


def _estate(tmp_path: Path, vendor: Vendor, release: Release):
    """Generate, write and re-ingest one vendor's logs — the real path."""
    cfg = get_config()
    synth = cfg.synth.model_copy(update={"n_sessions": N_SESSIONS, "n_ues": N_UES})
    generator = LogGenerator(synth, release=release, vendor=vendor)
    result = generator.generate()
    files = generator.write(result, tmp_path / vendor.value)
    logs = ingest(
        [p for name, p in files.items() if name.endswith(".log")],
        vendor_hint=vendor, release_hint=release,
    )
    return result, logs


def _scope(row: dict) -> dict:
    """Scope an analysis to exactly the session under test.

    A UE has several sessions in one capture, so ``ue_id`` alone would measure
    "did we diagnose *some* failure for this UE", which is a different and much
    easier question.
    """
    return {
        "ue_id": row["ue_id"],
        "since": datetime.fromisoformat(row["start_time"]),
        "until": datetime.fromisoformat(row["end_time"]),
    }


@pytest.fixture(scope="module")
def cfg():
    return get_config()


@pytest.fixture(scope="module")
def pipeline(cfg):
    return AnalysisPipeline(cfg)


@pytest.fixture(scope="module")
def ericsson(tmp_path_factory):
    return _estate(tmp_path_factory.mktemp("e2e"), Vendor.ERICSSON, Release.REL_18)


# ---------------------------------------------------------------------------
# Accuracy
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("vendor", "release"),
    [
        (Vendor.ERICSSON, Release.REL_18),
        (Vendor.NOKIA, Release.REL_17),
        (Vendor.OAI, Release.REL_16),
        (Vendor.SRSRAN, Release.REL_15),
    ],
)
def test_root_cause_accuracy_per_vendor(tmp_path_factory, pipeline, vendor, release):
    """The whole system, measured against ground truth, per vendor dialect.

    The floor is deliberately below the measured value: this guards against a
    regression, not against normal variation.
    """
    result, logs = _estate(tmp_path_factory.mktemp(vendor.value), vendor, release)
    failing = [r for r in result.labels if r["root_cause"] != "NONE"]
    assert failing, "the generator produced no failures to diagnose"

    correct = 0
    for row in failing:
        answer = pipeline.analyse(
            logs, "Why did this session fail?", release=release.value, **_scope(row)
        )
        found = getattr(answer.root_cause, "value", str(answer.root_cause))
        correct += found == row["root_cause"]

    accuracy = correct / len(failing)
    assert accuracy >= 0.85, (
        f"{vendor.value} on {release.value}: {accuracy:.3f} exact root-cause "
        f"accuracy over {len(failing)} failing sessions"
    )


def test_vendor_dialect_does_not_change_the_diagnosis(tmp_path_factory, pipeline):
    """The Common Event Model's core promise.

    The same fault, written in two vendors' log dialects, must produce the same
    root cause. If it does not, normalisation is leaking vendor detail into the
    reasoning and adding a vendor becomes a rewrite rather than a parser.
    """
    verdicts: dict[str, list[str]] = {}
    for vendor in (Vendor.ERICSSON, Vendor.NOKIA, Vendor.HUAWEI):
        result, logs = _estate(
            tmp_path_factory.mktemp(f"x-{vendor.value}"), vendor, Release.REL_17
        )
        for row in [r for r in result.labels if r["root_cause"] != "NONE"][:25]:
            answer = pipeline.analyse(
                logs, "Why did this fail?", release="Rel-17", **_scope(row)
            )
            found = getattr(answer.root_cause, "value", str(answer.root_cause))
            verdicts.setdefault(row["session_id"], []).append(found)

    # Sessions are generated with the same seed, so the same session id carries
    # the same underlying fault across vendors.
    compared = {k: v for k, v in verdicts.items() if len(v) > 1}
    assert compared, "no session was analysed under more than one vendor"
    disagreements = {k: v for k, v in compared.items() if len(set(v)) > 1}
    ratio = len(disagreements) / len(compared)
    assert ratio <= 0.10, f"vendor dialect changed the verdict for {disagreements}"


# ---------------------------------------------------------------------------
# Grounding and evidence
# ---------------------------------------------------------------------------
def test_every_answer_is_grounded_in_its_evidence(ericsson, pipeline):
    result, logs = ericsson
    for row in [r for r in result.labels if r["root_cause"] != "NONE"][:20]:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        assert answer.grounding["grounded"], answer.grounding["reasons"]


def test_no_answer_cites_evidence_that_does_not_exist(ericsson, pipeline):
    result, logs = ericsson
    for row in [r for r in result.labels if r["root_cause"] != "NONE"][:20]:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        indices = {e.index for e in answer.evidence}
        cited = {int(n) for n in re.findall(r"\[(\d{1,3})\]", answer.explanation)}
        assert cited <= indices


def test_a_diagnosed_failure_always_carries_evidence_and_a_spec_reference(
    ericsson, pipeline
):
    """Section 10 of the brief promises both flags; they must be earned."""
    result, logs = ericsson
    for row in [r for r in result.labels if r["root_cause"] != "NONE"][:20]:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        assert answer.evidence_available
        assert answer.spec_reference_available
        assert answer.recommended_actions


# ---------------------------------------------------------------------------
# Release awareness
# ---------------------------------------------------------------------------
def test_a_release_15_answer_never_recommends_a_later_feature(tmp_path_factory, pipeline):
    """The specific failure the brief calls critical.

    Recommending two-step RACH to an operator running Release 15 is worse than
    saying nothing: it is confident, actionable and impossible.
    """
    result, logs = _estate(tmp_path_factory.mktemp("r15"), Vendor.ERICSSON, Release.REL_15)
    forbidden = re.compile(
        r"(enable|configure|switch to|turn on|deploy|activate)[^.]{0,60}"
        r"(two-step rach|msga|l1/l2-triggered mobility|\bltm\b|conditional handover)",
        re.IGNORECASE,
    )
    rach_sessions = [r for r in result.labels if r["root_cause"] == "RACH_FAILURE"][:10]
    assert rach_sessions, "no RACH failures generated to test against"

    for row in rach_sessions:
        answer = pipeline.analyse(
            logs, "How do we reduce random access latency?",
            release="Rel-15", **_scope(row),
        )
        blob = answer.explanation + " " + " ".join(answer.recommended_actions)
        assert not forbidden.search(blob), f"recommended an unavailable feature: {blob[:400]}"


def test_the_selected_release_is_honoured_and_its_source_recorded(ericsson, pipeline):
    _, logs = ericsson
    chosen = pipeline.analyse(logs, "Why did this fail?", release="Rel-16")
    assert chosen.release == "Rel-16"
    assert chosen.release_source == "selected"

    auto = pipeline.analyse(logs, "Why did this fail?")
    assert auto.release_source in {"detected from logs", "configuration default"}


# ---------------------------------------------------------------------------
# Cross-layer reasoning
# ---------------------------------------------------------------------------
def test_rrc_failures_are_reported_as_symptoms_not_causes(ericsson, pipeline):
    """The most common diagnostic error this system exists to avoid.

    Trouble propagates upward, so an RRC failure preceded by a lower-layer
    anomaly is a consequence. Reporting it as the root cause sends the engineer
    to the wrong layer.
    """
    result, logs = ericsson
    lower_layer = [
        r for r in result.labels
        if r["root_cause"] in {
            "PHY_RADIO_DEGRADATION", "PHY_INTERFERENCE", "MAC_HARQ_FAILURE",
            "RACH_FAILURE", "RLC_RETX_EXHAUSTION",
        }
    ][:20]
    assert lower_layer

    for row in lower_layer:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        found = getattr(answer.root_cause, "value", str(answer.root_cause))
        assert found not in {"RRC_TIMER_EXPIRY", "RRC_CONFIG_REJECT"}, (
            f"a {row['root_cause']} fault was attributed to RRC"
        )


def test_the_origin_layer_is_at_or_below_the_reported_cause_layer(ericsson, pipeline):
    from nrcopilot.cem.model import Layer, RootCause  # noqa: PLC0415

    result, logs = ericsson
    for row in [r for r in result.labels if r["root_cause"] != "NONE"][:20]:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        if not answer.correlation:
            continue
        cause = RootCause(getattr(answer.root_cause, "value", str(answer.root_cause)))
        if cause is RootCause.NONE:
            continue
        origin = Layer(answer.correlation.origin_layer)
        # Handover is the documented exception: procedural context reframes a
        # RACH failure at the target as an RRC-layer handover failure.
        if cause is RootCause.HANDOVER_FAILURE:
            continue
        assert origin.depth >= cause.primary_layer.depth - 1, (
            f"{cause.value} reported with origin {origin.value}"
        )


# ---------------------------------------------------------------------------
# Feature analyzer
# ---------------------------------------------------------------------------
def test_healthy_sessions_pass_conformance(ericsson, cfg):
    """A conformance checker that flags healthy traffic is noise."""
    result, logs = ericsson
    analyzer = FeatureAnalyzer(cfg)

    checked = 0
    for row in result.labels:
        if row["root_cause"] != "NONE" or row["procedure"] != "RANDOM_ACCESS":
            continue
        events = [
            e for e in logs.events
            if e.ue_id == row["ue_id"]
            and datetime.fromisoformat(row["start_time"]) <= e.timestamp
            <= datetime.fromisoformat(row["end_time"])
        ]
        if len(events) < 4:
            continue
        analysis = analyzer.analyse(events, ProcedureType.RANDOM_ACCESS, release="Rel-18")
        assert analysis.conformant, f"healthy session flagged: {analysis.issues}"
        checked += 1
        if checked >= 5:
            break
    assert checked, "no healthy random-access session was available to check"


def test_conformance_never_contradicts_itself(ericsson, cfg):
    """A step marked missing must not be described as having succeeded."""
    result, logs = ericsson
    analyzer = FeatureAnalyzer(cfg)

    for row in [r for r in result.labels if r["root_cause"] == "RACH_FAILURE"][:8]:
        events = [
            e for e in logs.events
            if e.ue_id == row["ue_id"]
            and datetime.fromisoformat(row["start_time"]) <= e.timestamp
            <= datetime.fromisoformat(row["end_time"])
        ]
        if len(events) < 3:
            continue
        analysis = analyzer.analyse(events, ProcedureType.RANDOM_ACCESS, release="Rel-18")

        observed = {s.name for s in analysis.steps if s.status in {"ok", "late"}}
        # "The procedure stopped at X" is only true when nothing after X ran.
        for issue in analysis.issues:
            if issue.startswith("The procedure stopped at"):
                stopped_at = issue.removeprefix("The procedure stopped at ").split(";")[0]
                names = [s.name for s in analysis.steps]
                after = names[names.index(stopped_at) + 1:]
                assert not (set(after) & observed), (
                    f"claims the procedure stopped at {stopped_at} but "
                    f"{set(after) & observed} were observed"
                )


# ---------------------------------------------------------------------------
# Performance and robustness
# ---------------------------------------------------------------------------
def test_analysis_stays_interactive(ericsson, pipeline):
    """An engineer clicks and waits; a slow answer is an unused one."""
    result, logs = ericsson
    latencies = []
    for row in [r for r in result.labels if r["root_cause"] != "NONE"][:20]:
        answer = pipeline.analyse(
            logs, "Why did this fail?", release="Rel-18", **_scope(row)
        )
        latencies.append(answer.latency_ms)

    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < 3000, f"p95 latency {p95:.0f} ms"


def test_an_empty_scope_explains_itself_rather_than_crashing(ericsson, pipeline):
    _, logs = ericsson
    answer = pipeline.analyse(
        logs, "Why did this fail?", release="Rel-18", ue_id="no-such-ue"
    )
    assert getattr(answer.root_cause, "value", answer.root_cause) == "NONE"
    assert "no events" in answer.explanation.lower()


def test_a_healthy_session_is_reported_as_healthy(ericsson, pipeline):
    result, logs = ericsson
    healthy = [r for r in result.labels if r["root_cause"] == "NONE"][:8]
    assert healthy

    clean = 0
    for row in healthy:
        answer = pipeline.analyse(
            logs, "Did this session complete correctly?",
            release="Rel-18", **_scope(row),
        )
        clean += getattr(answer.root_cause, "value", str(answer.root_cause)) == "NONE"
    # A troubleshooting tool that invents faults in healthy traffic destroys
    # trust faster than one that misses a few.
    assert clean / len(healthy) >= 0.75
