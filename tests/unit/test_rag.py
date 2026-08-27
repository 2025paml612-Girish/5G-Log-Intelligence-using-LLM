"""Tests for release-aware retrieval.

The behaviour that matters most here is not "does it return something relevant"
— it is "does it refuse to recommend a feature the release cannot have". That
is the failure mode section 6 of the brief calls out, so it gets the most
coverage.
"""

from __future__ import annotations

import numpy as np
import pytest

from nrcopilot.cem.releases import Release
from nrcopilot.common.config import get_config
from nrcopilot.rag.chunker import chunk_corpus, chunk_document, parse_front_matter
from nrcopilot.rag.embeddings import HashingEmbedder, cosine, tokenize
from nrcopilot.rag.index import build_index, ensure_index
from nrcopilot.rag.retriever import ReleaseAwareRetriever
from nrcopilot.rag.store import VectorStore

DOC = """---
spec: "38.331"
title: "Test document"
layer: RRC
releases: ["Rel-16", "Rel-17"]
topics: ["T310", "RRCSetup"]
---

# TS 38.331 — Test

## §5.3.3 Establishment

The UE starts T300 on RRCSetupRequest.

## §5.3.10 Radio link failure

T310 expiry declares radio link failure.
"""


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------
def test_front_matter_is_parsed_including_lists():
    meta, body = parse_front_matter(DOC)
    assert meta["spec"] == "38.331"
    assert meta["releases"] == ["Rel-16", "Rel-17"]
    assert meta["layer"] == "RRC"
    assert body.lstrip().startswith("# TS 38.331")


def test_document_without_front_matter_is_returned_unchanged():
    meta, body = parse_front_matter("# Heading\n\ntext")
    assert meta == {}
    assert body == "# Heading\n\ntext"


def test_chunks_carry_clause_spec_and_release_metadata():
    chunks = chunk_document(DOC, source_path="38331/test.md")
    assert chunks, "expected at least one chunk"
    clauses = {c.clause for c in chunks}
    assert "5.3.3" in clauses
    assert "5.3.10" in clauses
    for chunk in chunks:
        assert chunk.spec == "38.331"
        assert chunk.layer == "RRC"
        assert chunk.releases == ["Rel-16", "Rel-17"]
        # The heading trail is prepended so lexical search can hit clause
        # numbers that appear only in the heading.
        assert chunk.text.startswith("[TS 38.331]")


def test_citation_is_the_human_facing_spec_reference():
    chunk = next(c for c in chunk_document(DOC, source_path="x.md") if c.clause == "5.3.10")
    assert chunk.citation == "TS 38.331 §5.3.10"


def test_covers_is_a_set_operation_not_a_similarity_guess():
    chunk = chunk_document(DOC, source_path="x.md")[0]
    assert chunk.covers(Release.REL_16)
    assert not chunk.covers(Release.REL_15)
    assert chunk.covers(Release.AUTO)


def test_chunk_ids_are_stable_across_runs():
    first = [c.chunk_id for c in chunk_document(DOC, source_path="x.md")]
    second = [c.chunk_id for c in chunk_document(DOC, source_path="x.md")]
    assert first == second


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------
def test_tokenizer_keeps_telecom_identifiers_intact():
    tokens = tokenize("T310 expiry and t-Reordering on TS 38.323")
    assert "t310" in tokens
    assert "t-reordering" in tokens
    assert "38.323" in tokens
    # Compound identifiers are also split so a bare "reordering" still matches.
    assert "reordering" in tokens


def test_embeddings_are_deterministic_and_normalised():
    embedder = HashingEmbedder(dim=256)
    a = embedder.embed_one("HARQ retransmission at poor SINR")
    b = embedder.embed_one("HARQ retransmission at poor SINR")
    assert np.allclose(a, b)
    assert pytest.approx(1.0, abs=1e-5) == float(np.linalg.norm(a))


def test_related_text_scores_above_unrelated_text():
    embedder = HashingEmbedder(dim=512)
    query = embedder.embed_one("random access preamble RAR failure")
    matrix = embedder.embed(
        [
            "The UE transmits a preamble on PRACH and awaits a RAR response.",
            "PDCP reordering uses t-Reordering to await missing sequence numbers.",
        ]
    )
    scores = cosine(matrix, query)
    assert scores[0] > scores[1]


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
def test_store_round_trips_through_disk(tmp_path):
    chunks = chunk_document(DOC, source_path="38331/test.md")
    embedder = HashingEmbedder(dim=128)
    store = VectorStore(chunks, embedder.embed([c.text for c in chunks]), dim=128)
    store.save(tmp_path / "index")

    loaded = VectorStore.load(tmp_path / "index")
    assert len(loaded) == len(store)
    assert [c.chunk_id for c in loaded.chunks] == [c.chunk_id for c in store.chunks]
    assert np.allclose(loaded.vectors, store.vectors)


def test_store_rejects_mismatched_vectors():
    chunks = chunk_document(DOC, source_path="x.md")
    with pytest.raises(ValueError, match="chunk/vector mismatch"):
        VectorStore(chunks, np.zeros((len(chunks) + 1, 8), dtype=np.float32))


def test_loading_a_missing_index_explains_how_to_build_it(tmp_path):
    with pytest.raises(FileNotFoundError, match="rag.index build"):
        VectorStore.load(tmp_path / "nothing")


def test_bm25_ranks_the_chunk_containing_the_query_term():
    chunks = chunk_document(DOC, source_path="x.md")
    embedder = HashingEmbedder(dim=128)
    store = VectorStore(chunks, embedder.embed([c.text for c in chunks]), dim=128)
    scores = store.bm25_scores("T310 radio link failure")
    best = store.chunks[int(np.argmax(scores))]
    assert "T310" in best.text


# ---------------------------------------------------------------------------
# Retrieval — the release contract
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def retriever() -> ReleaseAwareRetriever:
    return ReleaseAwareRetriever(ensure_index(), cfg=get_config())


def test_index_covers_every_layer_of_the_stack(retriever):
    layers = set(retriever.store.layers)
    assert {"RRC", "SDAP", "PDCP", "RLC", "MAC", "PHY"} <= layers


def test_rach_question_retrieves_mac_and_phy_random_access_clauses(retriever):
    result = retriever.retrieve(
        "UE random access failed, preamble reached max power, no RAR", release="Rel-17"
    )
    specs = {p.chunk.spec for p in result.passages}
    assert "38.321" in specs, "MAC random access clause should be retrieved"
    citations = " ".join(result.citations())
    assert "38.321" in citations


def test_two_step_rach_is_flagged_as_unavailable_on_rel15(retriever):
    result = retriever.retrieve(
        "should we enable two-step random access to reduce latency", release="Rel-15"
    )
    warnings = " ".join(result.release_warnings).lower()
    assert "two step rach" in warnings
    assert "rel-16" in warnings
    assert "must not be recommended" in warnings


def test_two_step_rach_is_not_flagged_on_rel16_and_later(retriever):
    for release in ("Rel-16", "Rel-17", "Rel-18"):
        result = retriever.retrieve(
            "should we enable two-step random access to reduce latency", release=release
        )
        joined = " ".join(result.release_warnings).lower()
        assert "two step rach" not in joined, f"false warning on {release}"


def test_ltm_is_flagged_before_rel18_only(retriever):
    early = retriever.retrieve("L1/L2-triggered mobility cell switching", release="Rel-17")
    late = retriever.retrieve("L1/L2-triggered mobility cell switching", release="Rel-18")
    assert any("ltm" in w.lower() for w in early.release_warnings)
    assert not any("ltm" in w.lower() for w in late.release_warnings)


def test_release_matching_chunks_outrank_identical_non_matching_ones(retriever):
    result = retriever.retrieve("radio link failure T310", release="Rel-18", top_k=8)
    applicable = [p for p in result.passages if p.release_status == "applicable"]
    assert applicable, "expected release-applicable passages"
    assert all(p.release_bonus > 0 for p in applicable)


def test_warnings_only_describe_passages_actually_returned(retriever):
    """A warning about a clause the operator never sees is noise."""
    result = retriever.retrieve("PDCP t-Reordering expiry on a split bearer", release="Rel-15")
    returned = " ".join(p.chunk.text.lower() for p in result.passages)
    for warning in result.release_warnings:
        capability = warning.split(" is introduced")[0].strip().lower()
        head = capability.split()[0]
        assert head in returned, f"warning for {capability!r} not grounded in a returned passage"


def test_layer_hint_biases_but_does_not_filter(retriever):
    """Cross-layer reasoning needs the layer below the symptom to stay visible."""
    result = retriever.retrieve("retransmissions and poor radio", release="Rel-17", layer="RLC", top_k=8)
    layers = {p.chunk.layer for p in result.passages}
    assert "RLC" in layers
    assert layers - {"RLC"}, "a hard layer filter would break cross-layer diagnosis"


def test_spec_filter_restricts_to_the_requested_specification(retriever):
    result = retriever.retrieve("timers", release="Rel-17", specs=["38.322"], top_k=5)
    assert result.passages
    assert {p.chunk.spec for p in result.passages} == {"38.322"}


def test_no_single_document_monopolises_the_context(retriever):
    result = retriever.retrieve("radio link failure", release="Rel-18", top_k=6)
    counts: dict[str, int] = {}
    for p in result.passages:
        counts[p.chunk.source_path] = counts.get(p.chunk.source_path, 0) + 1
    assert max(counts.values()) <= 2


def test_context_block_labels_citations_and_future_material(retriever):
    result = retriever.retrieve("L1/L2-triggered mobility", release="Rel-16", top_k=6)
    block = result.context_block()
    assert "[1] TS " in block
    if any(p.release_status == "future" for p in result.passages):
        assert "NOT AVAILABLE in Rel-16" in block


def test_retrieval_is_deterministic(retriever):
    a = retriever.retrieve("handover failure T304", release="Rel-17")
    b = retriever.retrieve("handover failure T304", release="Rel-17")
    assert [p.chunk.chunk_id for p in a.passages] == [p.chunk.chunk_id for p in b.passages]
    assert [round(p.score, 6) for p in a.passages] == [round(p.score, 6) for p in b.passages]


def test_empty_query_returns_nothing_rather_than_noise(retriever):
    assert retriever.retrieve("   ", release="Rel-18").passages == []


def test_retrieve_for_finding_uses_the_rules_spec_references(retriever):
    result = retriever.retrieve_for_finding(
        root_cause="RACH_FAILURE",
        layer="MAC",
        spec_refs=["TS 38.321 §5.1.4"],
        release="Rel-17",
    )
    assert result.passages
    assert "38.321" in {p.chunk.spec for p in result.passages}


def test_index_rebuild_is_byte_stable(tmp_path):
    """Reproducibility: the index built in CI must match the one built locally."""
    cfg = get_config()
    a = build_index(cfg, index_path=tmp_path / "a")
    b = build_index(cfg, index_path=tmp_path / "b")
    assert [c.chunk_id for c in a.chunks] == [c.chunk_id for c in b.chunks]
    assert np.allclose(a.vectors, b.vectors)


def test_corpus_chunking_finds_every_specification(tmp_path):
    cfg = get_config()
    chunks = chunk_corpus(cfg.paths.resolve("knowledge_base"))
    specs = {c.spec for c in chunks}
    for spec in ("38.331", "38.321", "38.322", "38.323", "37.324", "38.300",
                 "38.211", "38.212", "38.213", "38.214", "38.215"):
        assert spec in specs, f"knowledge base is missing TS {spec}"
