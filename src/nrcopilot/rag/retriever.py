"""Release-aware hybrid retrieval over the 3GPP knowledge base.

Section 6 of the design brief calls release-awareness *critical*, and it is the
one requirement a general-purpose RAG stack gets wrong by default. The failure
mode is specific and damaging: a Release 15 log is diagnosed against a
Release 18 clause, and the copilot recommends a feature the deployment cannot
possibly have. Two-step RACH does not exist before Release 16; LTM does not
exist before Release 18. A confident recommendation to "enable two-step RACH"
on a Release 15 network is worse than no answer, because it looks authoritative.

So release handling here is **not** left to embedding similarity. It is a
deterministic filter and a scoring bonus applied on top of the hybrid score:

* a chunk whose front matter excludes the selected release is **dropped**;
* a chunk that names the selected release gets ``release_match_bonus``;
* a chunk from an adjacent release gets the smaller ``release_adjacent_bonus``;
* a passage describing a capability introduced *after* the selected release is
  demoted and flagged, so the generator can say so rather than recommend it.

Retrieval itself is hybrid — dense (hashing embeddings) plus lexical (BM25) —
because spec text is full of exact identifiers where lexical matching is
strongest, and full of paraphrasable explanation where vectors are.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from nrcopilot.cem.model import Layer
from nrcopilot.cem.releases import Release, introduced_in, parse_release, supports
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import truncate
from nrcopilot.rag.chunker import Chunk
from nrcopilot.rag.embeddings import cosine, get_embedder
from nrcopilot.rag.store import VectorStore

log = get_logger(__name__)


#: Capability keywords whose availability is release-gated. When one of these
#: appears in a retrieved passage, the passage is checked against the selected
#: release before it is allowed to influence a recommendation.
_GATED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "two_step_rach": ("two-step rach", "msga", "msgb", "2-step rach"),
    "ltm": ("l1/l2-triggered mobility", "ltm", "l1/l2 triggered mobility"),
    "cho": ("conditional handover", "cho"),
    "daps": ("dual active protocol stack", "daps"),
    "nr_u": ("nr-u", "unlicensed", "listen-before-talk"),
    "redcap": ("redcap", "reduced capability"),
    "ntn": ("non-terrestrial", "ntn"),
    "small_data": ("small data transmission", "sdt"),
    "pdcp_duplication_enhanced": ("enhanced duplication", "duplication enhancement"),
    "ai_ml_air_interface": ("ai/ml", "machine learning for the air interface"),
}


def _normalise(scores: np.ndarray) -> np.ndarray:
    """Min-max to [0, 1] so dense and lexical scores can be blended."""
    if scores.size == 0:
        return scores
    low, high = float(scores.min()), float(scores.max())
    if high - low < 1e-9:
        return np.zeros_like(scores)
    return (scores - low) / (high - low)


@dataclass(slots=True)
class RetrievedPassage:
    """A retrieved chunk with the full score breakdown that produced it.

    The breakdown is kept because the UI shows *why* a clause was cited, and
    because a retrieval that cannot be audited cannot be trusted in an
    operations context.
    """

    chunk: Chunk
    score: float
    dense_score: float = 0.0
    lexical_score: float = 0.0
    release_bonus: float = 0.0
    layer_bonus: float = 0.0
    release_status: str = "applicable"   # applicable | adjacent | future | unversioned
    gated_capability: str | None = None

    @property
    def citation(self) -> str:
        return self.chunk.citation

    @property
    def text(self) -> str:
        return self.chunk.text

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk.chunk_id,
            "citation": self.citation,
            "spec": self.chunk.spec,
            "clause": self.chunk.clause,
            "section": self.chunk.section,
            "layer": self.chunk.layer,
            "source_path": self.chunk.source_path,
            "releases": list(self.chunk.releases),
            "score": round(self.score, 4),
            "dense_score": round(self.dense_score, 4),
            "lexical_score": round(self.lexical_score, 4),
            "release_bonus": round(self.release_bonus, 4),
            "layer_bonus": round(self.layer_bonus, 4),
            "release_status": self.release_status,
            "gated_capability": self.gated_capability,
            "excerpt": truncate(self.chunk.text, 420),
            "text": self.chunk.text,
        }


@dataclass(slots=True)
class RetrievalResult:
    """Everything the generator and the UI need from one retrieval."""

    query: str
    release: Release
    passages: list[RetrievedPassage] = field(default_factory=list)
    filtered_out: int = 0
    release_warnings: list[str] = field(default_factory=list)

    def context_block(self, max_chars: int = 6000) -> str:
        """Citation-labelled context for the LLM prompt.

        Each passage is labelled with its spec reference so the generator can
        cite it, and future-release material is labelled as such inline — the
        model should not have to infer applicability from metadata it cannot
        see.
        """
        parts: list[str] = []
        used = 0
        for i, p in enumerate(self.passages, start=1):
            flag = ""
            if p.release_status == "future":
                flag = f"  [NOT AVAILABLE in {self.release.value}]"
            elif p.release_status == "adjacent":
                flag = "  [adjacent release]"
            block = f"[{i}] {p.citation}{flag}\n{p.chunk.text}"
            if used + len(block) > max_chars:
                break
            parts.append(block)
            used += len(block)
        return "\n\n---\n\n".join(parts)

    def citations(self) -> list[str]:
        seen: list[str] = []
        for p in self.passages:
            if p.citation not in seen:
                seen.append(p.citation)
        return seen

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "release": self.release.value,
            "passages": [p.to_dict() for p in self.passages],
            "filtered_out": self.filtered_out,
            "release_warnings": list(self.release_warnings),
            "citations": self.citations(),
        }


class ReleaseAwareRetriever:
    """Hybrid retriever that treats the 3GPP release as a first-class filter."""

    def __init__(self, store: VectorStore, cfg: AppConfig | None = None) -> None:
        self.store = store
        self.cfg = cfg or get_config()
        self.embedder = get_embedder(
            getattr(self.cfg.rag, "embedding_provider", "hashing"),
            dim=self.cfg.rag.embedding_dim,
        )

    # -- construction -----------------------------------------------------
    @classmethod
    def from_index(cls, path: str | Path | None = None, cfg: AppConfig | None = None):
        cfg = cfg or get_config()
        index_path = Path(path) if path else cfg.paths.resolve("index")
        return cls(VectorStore.load(index_path), cfg=cfg)

    # -- release scoring --------------------------------------------------
    def _release_bonus(self, chunk: Chunk, release: Release) -> tuple[float, str]:
        """Score and classify a chunk against the selected release."""
        if release is Release.AUTO or not chunk.releases:
            return 0.0, "unversioned"
        if release.value in chunk.releases:
            return self.cfg.rag.release_match_bonus, "applicable"

        numbers = [parse_release(r).number for r in chunk.releases]
        numbers = [n for n in numbers if n]
        if not numbers:
            return 0.0, "unversioned"
        if min(numbers) > release.number:
            # Material that only exists in a later release. Keep it — the
            # copilot should be able to say "this needs Rel-N" — but demote it
            # so it never outranks applicable guidance.
            return -self.cfg.rag.release_match_bonus, "future"
        if any(abs(n - release.number) == 1 for n in numbers):
            return self.cfg.rag.release_adjacent_bonus, "adjacent"
        return 0.0, "adjacent"

    def _gated_capability(self, chunk: Chunk, release: Release) -> tuple[str | None, str | None]:
        """Detect a release-gated feature mentioned in the chunk.

        Returns ``(capability, warning)``; the warning is set only when the
        selected release cannot actually use the feature.
        """
        lowered = chunk.text.lower()
        for capability, needles in _GATED_CAPABILITIES.items():
            if not any(n in lowered for n in needles):
                continue
            if release is Release.AUTO:
                return capability, None
            if supports(release, capability):
                return capability, None
            origin = introduced_in(capability)
            where = origin.value if origin else "a later release"
            return capability, (
                f"{capability.replace('_', ' ')} is introduced in {where}; "
                f"it is not available on {release.value} and must not be recommended."
            )
        return None, None

    # -- retrieval --------------------------------------------------------
    def retrieve(
        self,
        query: str,
        *,
        release: Release | str | None = None,
        top_k: int | None = None,
        layer: Layer | str | None = None,
        specs: list[str] | None = None,
        include_future: bool = True,
    ) -> RetrievalResult:
        """Retrieve the passages that answer *query* for the selected release."""
        rel = parse_release(release) if release is not None else Release.AUTO
        if rel is Release.AUTO:
            rel = parse_release(self.cfg.default_release)
        k = int(top_k or self.cfg.rag.top_k)

        result = RetrievalResult(query=query, release=rel)
        if not self.store.chunks or not query.strip():
            return result

        dense = _normalise(cosine(self.store.vectors, self.embedder.embed([query])[0]))
        lexical = _normalise(self.store.bm25_scores(query))
        alpha = float(self.cfg.rag.hybrid_alpha)
        blended = alpha * dense + (1.0 - alpha) * lexical

        want_layer = Layer(layer).value if isinstance(layer, (Layer, str)) and layer else None
        want_specs = {s.replace("TS", "").strip() for s in specs} if specs else None

        scored: list[RetrievedPassage] = []
        warnings: list[str] = []
        filtered = 0

        for i, chunk in enumerate(self.store.chunks):
            if want_specs and chunk.spec not in want_specs:
                filtered += 1
                continue

            bonus, status = self._release_bonus(chunk, rel)
            if status == "future" and not include_future:
                filtered += 1
                continue

            capability, _ = self._gated_capability(chunk, rel)

            # A small nudge toward the layer under investigation. Deliberately
            # small: cross-layer reasoning means the answer often lives one
            # layer below the symptom, and a hard filter would hide it.
            layer_bonus = 0.10 if (want_layer and chunk.layer == want_layer) else 0.0

            total = float(blended[i]) + bonus + layer_bonus
            if total < self.cfg.rag.min_score and status != "applicable":
                filtered += 1
                continue

            scored.append(
                RetrievedPassage(
                    chunk=chunk,
                    score=total,
                    dense_score=float(dense[i]),
                    lexical_score=float(lexical[i]),
                    release_bonus=bonus,
                    layer_bonus=layer_bonus,
                    release_status=status,
                    gated_capability=capability,
                )
            )

        # Deterministic ordering: score, then chunk id, so identical scores
        # never reorder between runs.
        scored.sort(key=lambda p: (-p.score, p.chunk.chunk_id))
        result.passages = self._diversify(scored, k)
        result.filtered_out = filtered

        # Warnings are derived from the passages actually returned. Warning
        # about a feature the operator will never see cited is noise, and noise
        # in a safety-shaped signal is how the signal stops being read.
        for passage in result.passages:
            _, warning = self._gated_capability(passage.chunk, rel)
            if warning and warning not in warnings:
                warnings.append(warning)
        result.release_warnings = warnings
        log.info(
            "retrieved passages",
            extra={
                "query": truncate(query, 80),
                "release": rel.value,
                "returned": len(result.passages),
                "filtered": filtered,
            },
        )
        return result

    @staticmethod
    def _diversify(passages: list[RetrievedPassage], k: int, per_doc: int = 2) -> list[RetrievedPassage]:
        """Cap passages per source document.

        Without this a single long article dominates the whole context window
        and the cross-layer picture is lost — which is exactly the reasoning
        the copilot depends on.
        """
        taken: dict[str, int] = {}
        out: list[RetrievedPassage] = []
        overflow: list[RetrievedPassage] = []
        for p in passages:
            key = p.chunk.source_path or p.chunk.spec
            if taken.get(key, 0) < per_doc:
                out.append(p)
                taken[key] = taken.get(key, 0) + 1
            else:
                overflow.append(p)
            if len(out) >= k:
                return out
        # Backfill only if diversification left us short of k.
        for p in overflow:
            if len(out) >= k:
                break
            out.append(p)
        return out

    # -- convenience for the reasoning pipeline ---------------------------
    def retrieve_for_finding(
        self,
        *,
        root_cause: str,
        layer: Layer | str | None = None,
        spec_refs: list[str] | None = None,
        release: Release | str | None = None,
        top_k: int | None = None,
    ) -> RetrievalResult:
        """Retrieval driven by a rule-engine finding rather than a user question.

        Rule findings already carry spec references, so the query is built from
        the cause, the layer and those references — a far stronger signal than
        the operator's free-text question alone.
        """
        parts = [root_cause.replace("_", " ")]
        if layer:
            parts.append(Layer(layer).value if not isinstance(layer, str) else layer)
        if spec_refs:
            parts.extend(spec_refs)
        return self.retrieve(
            " ".join(parts),
            release=release,
            layer=layer,
            top_k=top_k,
        )


_CLAUSE_QUERY = re.compile(r"\b(3[78]\.[0-9]{3})\b|§\s*([0-9]+(?:\.[0-9]+)*)")


def looks_like_spec_lookup(query: str) -> bool:
    """True when the operator is asking for a clause rather than a diagnosis."""
    return bool(_CLAUSE_QUERY.search(query))
