"""On-disk vector store for the 3GPP knowledge base.

Deliberately dependency-free: a ``.npy`` matrix beside a ``.jsonl`` of chunk
metadata and a small manifest. The corpus is a few hundred chunks, so an exact
in-memory scan is both faster and more predictable than any approximate index —
and the whole store is diffable, reviewable and reproducible, which matters more
here than raw scale.

The store also carries the BM25 statistics, so the hybrid retriever needs no
second pass over the corpus at query time.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import read_json, read_jsonl, utcnow, write_json, write_jsonl
from nrcopilot.rag.chunker import Chunk
from nrcopilot.rag.embeddings import tokenize

log = get_logger(__name__)

_VECTORS = "vectors.npy"
_CHUNKS = "chunks.jsonl"
_MANIFEST = "manifest.json"


@dataclass(slots=True)
class BM25Stats:
    """Corpus statistics for lexical scoring."""

    doc_freq: dict[str, int]
    doc_len: list[int]
    avg_doc_len: float
    n_docs: int

    @classmethod
    def build(cls, token_lists: list[list[str]]) -> "BM25Stats":
        df: Counter[str] = Counter()
        lengths: list[int] = []
        for tokens in token_lists:
            lengths.append(len(tokens))
            df.update(set(tokens))
        n = len(token_lists)
        avg = sum(lengths) / n if n else 0.0
        return cls(doc_freq=dict(df), doc_len=lengths, avg_doc_len=avg, n_docs=n)

    def idf(self, term: str) -> float:
        """Lucene-style BM25 IDF, which stays positive for very common terms."""
        df = self.doc_freq.get(term, 0)
        return math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_freq": self.doc_freq,
            "doc_len": self.doc_len,
            "avg_doc_len": self.avg_doc_len,
            "n_docs": self.n_docs,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BM25Stats":
        return cls(
            doc_freq={str(k): int(v) for k, v in data.get("doc_freq", {}).items()},
            doc_len=[int(x) for x in data.get("doc_len", [])],
            avg_doc_len=float(data.get("avg_doc_len", 0.0)),
            n_docs=int(data.get("n_docs", 0)),
        )


class VectorStore:
    """Chunks + their vectors + lexical statistics, persisted as three files."""

    def __init__(
        self,
        chunks: list[Chunk],
        vectors: np.ndarray,
        *,
        embedder_name: str = "hashing",
        dim: int | None = None,
    ) -> None:
        if len(chunks) != vectors.shape[0]:
            raise ValueError(
                f"chunk/vector mismatch: {len(chunks)} chunks, {vectors.shape[0]} vectors"
            )
        self.chunks = chunks
        self.vectors = vectors.astype(np.float32)
        self.embedder_name = embedder_name
        self.dim = int(dim if dim is not None else (vectors.shape[1] if vectors.size else 0))
        self.token_lists: list[list[str]] = [tokenize(c.text) for c in chunks]
        self.term_freqs: list[Counter[str]] = [Counter(t) for t in self.token_lists]
        self.bm25 = BM25Stats.build(self.token_lists)

    # -- introspection ----------------------------------------------------
    def __len__(self) -> int:
        return len(self.chunks)

    @property
    def specs(self) -> list[str]:
        return sorted({c.spec for c in self.chunks if c.spec})

    @property
    def layers(self) -> list[str]:
        return sorted({c.layer for c in self.chunks if c.layer})

    def stats(self) -> dict[str, Any]:
        by_spec: Counter[str] = Counter(c.spec for c in self.chunks)
        by_layer: Counter[str] = Counter(c.layer for c in self.chunks)
        return {
            "chunks": len(self.chunks),
            "documents": len({c.source_path for c in self.chunks}),
            "dim": self.dim,
            "embedder": self.embedder_name,
            "avg_tokens": round(self.bm25.avg_doc_len, 1),
            "by_spec": dict(sorted(by_spec.items())),
            "by_layer": dict(sorted(by_layer.items())),
        }

    # -- lexical scoring --------------------------------------------------
    def bm25_scores(self, query: str, *, k1: float = 1.5, b: float = 0.75) -> np.ndarray:
        """BM25 over every chunk. Returns raw (unnormalised) scores."""
        terms = tokenize(query)
        scores = np.zeros(len(self.chunks), dtype=np.float32)
        if not terms:
            return scores
        avg = self.bm25.avg_doc_len or 1.0
        for term in set(terms):
            idf = self.bm25.idf(term)
            if idf <= 0:
                continue
            for i, freqs in enumerate(self.term_freqs):
                tf = freqs.get(term, 0)
                if not tf:
                    continue
                denom = tf + k1 * (1.0 - b + b * (self.bm25.doc_len[i] / avg))
                scores[i] += idf * (tf * (k1 + 1.0)) / denom
        return scores

    # -- persistence ------------------------------------------------------
    def save(self, path: str | Path) -> Path:
        out = Path(path)
        out.mkdir(parents=True, exist_ok=True)
        np.save(out / _VECTORS, self.vectors)
        write_jsonl(out / _CHUNKS, [c.to_dict() for c in self.chunks])
        write_json(
            out / _MANIFEST,
            {
                "built_at": utcnow().isoformat(),
                "embedder": self.embedder_name,
                "dim": self.dim,
                "bm25": self.bm25.to_dict(),
                "stats": self.stats(),
            },
        )
        log.info("vector store saved", extra={"path": str(out), "chunks": len(self.chunks)})
        return out

    @classmethod
    def load(cls, path: str | Path) -> "VectorStore":
        src = Path(path)
        missing = [f for f in (_VECTORS, _CHUNKS, _MANIFEST) if not (src / f).exists()]
        if missing:
            raise FileNotFoundError(
                f"index at {src} is incomplete (missing {', '.join(missing)}). "
                "Run `python -m nrcopilot.rag.index build` first."
            )
        manifest = read_json(src / _MANIFEST)
        chunks = [Chunk.from_dict(row) for row in read_jsonl(src / _CHUNKS)]
        vectors = np.load(src / _VECTORS)
        store = cls(
            chunks,
            vectors,
            embedder_name=str(manifest.get("embedder", "hashing")),
            dim=int(manifest.get("dim", vectors.shape[1] if vectors.size else 0)),
        )
        log.info("vector store loaded", extra={"path": str(src), "chunks": len(chunks)})
        return store

    @classmethod
    def exists(cls, path: str | Path) -> bool:
        src = Path(path)
        return all((src / f).exists() for f in (_VECTORS, _CHUNKS, _MANIFEST))
