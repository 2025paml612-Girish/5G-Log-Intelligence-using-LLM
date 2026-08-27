"""Tests for the application service and both HTTP transports.

Most of these exercise the service directly, which is the point of keeping the
behaviour out of the framework: the API contract is testable without a server,
a client, or FastAPI installed. A smaller set drives the dependency-free server
over real HTTP to prove the adapter honours the same contract.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nrcopilot.api.devserver import Handler
from nrcopilot.api.service import CopilotService, ServiceError, UploadRegistry
from nrcopilot.common.config import get_config


@pytest.fixture(scope="module")
def service() -> CopilotService:
    return CopilotService(get_config())


@pytest.fixture(scope="module")
def loaded(service: CopilotService) -> tuple[CopilotService, str]:
    """A service with one sample log set already ingested."""
    payload = service.load_sample(release="Rel-17")
    return service, payload["upload_id"]


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------
def test_health_reports_each_component_separately(service):
    health = service.health()
    assert health["status"] in {"ok", "degraded"}
    for name in ("rules", "correlation", "knowledge_base",
                 "rca_classifier", "anomaly_detector"):
        assert name in health["components"]
    assert health["llm"]["active"] in {
        "deterministic", "openai", "anthropic", "huggingface"
    }


def test_health_is_degraded_not_failed_when_a_model_is_absent(service, monkeypatch):
    """A missing model reduces corroboration; it must not take the service down."""
    monkeypatch.setattr(
        "nrcopilot.ml.classifier.RCAClassifier.exists", staticmethod(lambda cfg=None: False)
    )
    health = service.health()
    assert health["status"] == "degraded"
    assert health["components"]["rules"] is True


def test_release_selector_payload_drives_the_ui_icons(service):
    payload = service.releases()
    values = [r["value"] for r in payload["releases"]]
    assert values == ["Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"]
    for release in payload["releases"]:
        # The UI renders these directly — every field it reads must be present.
        for key in ("icon", "short", "colour", "marketing_name", "summary", "frozen"):
            assert release[key], f"{release['value']} is missing {key}"


def test_capabilities_gives_the_ui_everything_in_one_round_trip(service):
    caps = service.capabilities()
    assert caps["releases"] and caps["procedures"] and caps["example_questions"]
    assert {p["procedure"] for p in caps["procedures"]} >= {
        "RANDOM_ACCESS", "RRC_SETUP", "HANDOVER", "BEARER_SETUP"
    }


def test_rules_description_is_release_filtered(service):
    early = service.rules("Rel-15")
    late = service.rules("Rel-18")
    assert early["n_rules_applicable"] <= late["n_rules_applicable"]
    assert early["n_rules_total"] == late["n_rules_total"]


# ---------------------------------------------------------------------------
# Upload registry
# ---------------------------------------------------------------------------
def test_registry_evicts_the_least_recently_used(tmp_path):
    registry = UploadRegistry(limit=2)
    for i in range(3):
        directory = tmp_path / f"u{i}"
        directory.mkdir()
        registry.put(f"u{i}", object(), {"directory": str(directory)})  # type: ignore[arg-type]

    assert len(registry) == 2
    with pytest.raises(ServiceError):
        registry.get("u0")
    # The evicted upload's extracted files go with it, or a long-lived server
    # slowly fills its disk with log sets nobody can reach.
    assert not (tmp_path / "u0").exists()
    assert (tmp_path / "u2").exists()


def test_registry_reports_a_missing_upload_as_404():
    registry = UploadRegistry()
    with pytest.raises(ServiceError) as exc:
        registry.get("nope")
    assert exc.value.status == 404


def test_registry_asks_for_an_upload_before_analysis():
    registry = UploadRegistry()
    with pytest.raises(ServiceError) as exc:
        registry.latest()
    assert exc.value.status == 409
    assert "upload" in exc.value.message.lower()


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------
def test_sample_makes_the_first_click_productive(loaded):
    _, upload_id = loaded
    assert upload_id.startswith("sample-")


def test_sample_report_describes_what_was_parsed(service):
    payload = service.load_sample(release="Rel-16")
    report = payload["report"]
    assert report["n_events"] > 100
    assert report["n_sessions"] > 10
    assert report["parsed_lines"] > 0
    assert payload["sessions"], "the UI needs a session list to populate its picker"


def test_sessions_are_ranked_so_failures_surface_first(loaded):
    service, upload_id = loaded
    sessions = service.sessions(upload_id)["sessions"]
    assert sessions
    outcomes = [s["outcome"] for s in sessions[:5]]
    assert any(o in {"FAILURE", "DEGRADED"} for o in outcomes), (
        "a capture is mostly healthy sessions; presenting them chronologically "
        "buries the failure the engineer opened the tool to find"
    )


def test_empty_upload_is_rejected_with_a_usable_message(service):
    with pytest.raises(ServiceError) as exc:
        service.upload([])
    assert "no files" in exc.value.message.lower()


def test_unparseable_upload_names_where_to_look(service):
    with pytest.raises(ServiceError) as exc:
        service.upload([("junk.log", b"this is not a 5G log at all\n" * 5)])
    assert exc.value.status == 422
    # The message must tell the user what to do, not just that it failed.
    message = exc.value.message.lower()
    assert "log" in message
    assert any(hint in message for hint in ("format", "supported", "capabilities"))


def test_oversized_upload_is_refused_before_parsing(service, monkeypatch):
    monkeypatch.setattr(service.cfg.ingestion, "max_upload_mb", 0)
    with pytest.raises(ServiceError) as exc:
        service.upload([("big.log", b"x" * 2048)])
    assert exc.value.status == 413


def test_upload_filenames_cannot_escape_the_upload_directory(service):
    """A filename arrives from a browser and is never trusted as a path."""
    with pytest.raises(ServiceError):
        service.upload([("../../../etc/passwd", b"nonsense\n")])
    # The traversal attempt must not have created anything outside the sandbox.
    import pathlib

    assert not pathlib.Path("/tmp/passwd").exists()


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
def test_analyze_returns_a_complete_diagnosis(loaded):
    service, upload_id = loaded
    sessions = service.sessions(upload_id)["sessions"]
    failing = next(s for s in sessions if s["outcome"] in {"FAILURE", "DEGRADED"})

    body = service.analyze({
        "question": "Why did UE registration fail?",
        "upload_id": upload_id,
        "release": "Rel-17",
        "session_id": failing["session_id"],
    })

    assert body["root_cause"] != "NONE"
    assert body["evidence"], "a diagnosis without evidence is an opinion"
    assert body["explanation"]
    assert body["release"] == "Rel-17"
    assert body["release_source"] == "selected"
    assert body["layer_strip"].count("→") == 5
    assert body["markdown"].startswith("**Severity:**")
    assert [s["step"] for s in body["trace"]["steps"]] == [
        "resolve_release", "select_session", "rules", "correlate", "models",
        "adjudicate", "retrieve", "evidence", "generate",
    ]


def test_every_citation_in_the_answer_resolves_to_real_evidence(loaded):
    """The UI makes [n] clickable; a dangling citation is a broken link."""
    import re

    service, upload_id = loaded
    sessions = service.sessions(upload_id)["sessions"]
    failing = [s for s in sessions if s["outcome"] in {"FAILURE", "DEGRADED"}][:5]

    for session in failing:
        body = service.analyze({
            "question": "Why did this fail?", "upload_id": upload_id,
            "release": "Rel-17", "session_id": session["session_id"],
        })
        indices = {e["index"] for e in body["evidence"]}
        cited = {int(n) for n in re.findall(r"\[(\d{1,3})\]", body["explanation"])}
        assert cited <= indices, f"dangling citations {cited - indices}"


def test_evidence_indices_are_contiguous_from_one(loaded):
    service, upload_id = loaded
    body = service.analyze({
        "question": "Why did this fail?", "upload_id": upload_id, "release": "Rel-17",
    })
    indices = [e["index"] for e in body["evidence"]]
    assert indices == list(range(1, len(indices) + 1))


def test_release_selection_beats_detection(loaded):
    service, upload_id = loaded
    body = service.analyze({
        "question": "Why did this fail?", "upload_id": upload_id, "release": "Rel-15",
    })
    assert body["release"] == "Rel-15"
    assert body["release_source"] == "selected"


def test_omitting_the_release_falls_back_and_says_so(loaded):
    service, upload_id = loaded
    body = service.analyze({"question": "Why did this fail?", "upload_id": upload_id})
    assert body["release_source"] in {"detected from logs", "configuration default"}


def test_short_question_is_rejected(loaded):
    service, upload_id = loaded
    with pytest.raises(ServiceError) as exc:
        service.analyze({"question": "x", "upload_id": upload_id})
    assert exc.value.status == 400


def test_analysis_without_an_upload_explains_what_to_do(service):
    from nrcopilot.api.service import CopilotService

    fresh = CopilotService(get_config())
    with pytest.raises(ServiceError) as exc:
        fresh.analyze({"question": "Why did registration fail?"})
    assert exc.value.status == 409


def test_timeline_endpoint_returns_ordered_events(loaded):
    service, upload_id = loaded
    body = service.timeline({"upload_id": upload_id, "limit": 20})
    assert body["timeline"]
    assert len(body["timeline"]) <= 20
    for entry in body["timeline"]:
        assert {"time", "layer", "message"} <= set(entry)


# ---------------------------------------------------------------------------
# Feature analyzer
# ---------------------------------------------------------------------------
def test_feature_analysis_reports_the_message_sequence(loaded):
    service, upload_id = loaded
    body = service.feature({
        "procedure": "RANDOM_ACCESS", "upload_id": upload_id, "release": "Rel-17",
    })
    assert body["steps"]
    assert 0.0 <= body["completion"] <= 1.0
    assert all(
        s["status"] in {"ok", "missing", "late", "out_of_order", "not_applicable"}
        for s in body["steps"]
    )


def test_unknown_procedure_lists_the_valid_ones(loaded):
    service, upload_id = loaded
    with pytest.raises(ServiceError) as exc:
        service.feature({"procedure": "TELEPORT", "upload_id": upload_id})
    assert "RANDOM_ACCESS" in exc.value.message


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def test_search_is_release_aware_through_the_api(service):
    early = service.search({"query": "two-step random access", "release": "Rel-15"})
    late = service.search({"query": "two-step random access", "release": "Rel-16"})
    assert any("two step rach" in w.lower() for w in early["release_warnings"])
    assert not any("two step rach" in w.lower() for w in late["release_warnings"])


def test_search_requires_a_query(service):
    with pytest.raises(ServiceError):
        service.search({"query": "  "})


# ---------------------------------------------------------------------------
# The UI page
# ---------------------------------------------------------------------------
def test_page_is_self_contained_and_carries_the_release_selector():
    from nrcopilot.ui.page import render_page

    html = render_page()
    assert html.startswith("<!doctype html>")
    # No build step, no CDN: everything the page needs is in the document.
    assert "<script src=" not in html
    assert "<link rel=\"stylesheet\"" not in html
    assert "RELEASES = [" in html
    for release in ("Rel-15", "Rel-16", "Rel-17", "Rel-18", "Rel-19"):
        assert release in html
    # The controls the brief calls for.
    assert 'id="releases"' in html
    assert 'id="procedure"' in html
    assert "layerStrip" in html


def test_page_escapes_untrusted_values():
    """Log content reaches the DOM; it must go through the escaper."""
    from nrcopilot.ui import page

    assert "const esc =" in page._JS
    assert "esc(e.detail)" in page._JS
    assert "esc(t.message" in page._JS


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def http_server(service):
    """The dependency-free server, on a real socket, for the module's lifetime."""
    handler = type("Bound", (Handler,), {"service": service, "cfg": service.cfg})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=30) as response:
        return json.loads(response.read())


def _post(base: str, path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read())


def test_http_health(http_server):
    assert _get(http_server, "/api/v1/health")["status"] in {"ok", "degraded"}


def test_http_serves_the_ui_at_the_root(http_server):
    with urllib.request.urlopen(http_server + "/", timeout=30) as response:
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/html")
        assert b"nr-copilot" in response.read()


def test_http_releases_match_the_service(http_server, service):
    over_http = _get(http_server, "/api/v1/releases")
    assert over_http == json.loads(json.dumps(service.releases()))


def test_http_analyze_round_trip(http_server, loaded):
    _, upload_id = loaded
    body = _post(http_server, "/api/v1/analyze", {
        "question": "Why did this session fail?",
        "upload_id": upload_id, "release": "Rel-17",
    })
    assert body["root_cause"]
    assert body["evidence"]


def test_http_unknown_route_is_404(http_server):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(http_server, "/api/v1/nonsense")
    assert exc.value.code == 404


def test_http_service_errors_keep_their_status(http_server, loaded):
    _, upload_id = loaded
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(http_server, "/api/v1/analyze", {"question": "x", "upload_id": upload_id})
    assert exc.value.code == 400
    assert "detail" in json.loads(exc.value.read())


def test_http_malformed_json_is_a_400_not_a_500(http_server):
    request = urllib.request.Request(
        http_server + "/api/v1/analyze", data=b"{not json",
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request, timeout=30)
    assert exc.value.code == 400


def test_http_multipart_upload_round_trip(http_server, tmp_path):
    """Covers the hand-written multipart parser that replaced `cgi`."""
    from nrcopilot.cem.model import Vendor
    from nrcopilot.cem.releases import Release
    from nrcopilot.common.config import get_config
    from nrcopilot.synth.generator import LogGenerator

    cfg = get_config()
    synth = cfg.synth.model_copy(update={"n_sessions": 12, "n_ues": 8})
    generator = LogGenerator(synth, release=Release.REL_17, vendor=Vendor.ERICSSON)
    written = generator.write(generator.generate(), tmp_path / "logs")
    log_file = next(p for name, p in written.items() if name.endswith(".log"))

    boundary = "----nrcopilotTestBoundary"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="files"; filename="gnb.log"\r\n',
        b"Content-Type: text/plain\r\n\r\n",
        log_file.read_bytes(),
        f"\r\n--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="release"\r\n\r\nRel-17\r\n',
        f"--{boundary}--\r\n".encode(),
    ])
    request = urllib.request.Request(
        http_server + "/api/v1/upload", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = json.loads(response.read())

    assert payload["upload_id"]
    assert payload["report"]["n_events"] > 0
    assert payload["report"]["parsed_lines"] > 0


def test_http_upload_rejects_a_non_multipart_body(http_server):
    request = urllib.request.Request(
        http_server + "/api/v1/upload", data=b'{"files":[]}',
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(request, timeout=30)
    assert exc.value.code == 400
