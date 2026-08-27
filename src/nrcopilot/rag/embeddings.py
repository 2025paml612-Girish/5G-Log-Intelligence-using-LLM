"""Deterministic embeddings for the 3GPP corpus.

**Why not a transformer.** This system must run offline, reproducibly, in a
container with no model download and no GPU, and it must give byte-identical
results in CI. A hashing embedder does that: it is a fixed function of the text
with no learned state, so the index built on a laptop matches the one built in
the pipeline.

**Why it works well enough here.** The corpus is small, highly technical and
dominated by exact identifiers — ``T310``, ``maxRetxThreshold``,
``preambleTransMax``, ``RRCReestablishment``. Those are precisely the terms a
lexical/hashing representation captures best, and precisely where dense
sentence embeddings blur distinctions the diagnosis depends on. The hybrid
retriever pairs this with BM25 so both signals contribute.

The provider is pluggable: point ``rag.embedding_provider`` at ``sentence``
and, if ``sentence-transformers`` is installed, it is used instead — with a
graceful fall back to hashing so nothing breaks offline.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Protocol

import numpy as np

from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import stable_hash

log = get_logger(__name__)

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-_.]*")

#: Words that appear in nearly every clause and carry no discriminating power.
_STOPWORDS = frozenset(
    """a an and are as at be been but by can for from has have if in into is it
    its may must not of on or should so such that the their then there these
    this those to under upon was were when which while who with within without
    would you your""".split()
)

#: Terms whose presence should dominate similarity. Telecom identifiers are the
#: whole point of the corpus; generic English is not.
_BOOST = 2.5
_TECHNICAL = re.compile(
    r"^(t3[0-9]{2}|t-[a-z]+|n3[0-9]{2}|rrc[a-z]*|msg[0-9a-z]*|harq|rlc|pdcp|sdap|mac|phy"
    r"|rsrp|rsrq|sinr|rssi|cqi|mcs|bler|prb|prach|pucch|pusch|pdsch|pdcch|ssb|pci|dci"
    r"|rnti|drx|bsr|phr|qfi|5qi|drb|srb|bwp|tci|qcl|ltm|daps|cho|redcap|urllc|ntn"
    r"|rel-1[5-9]|[0-9]{2}\.[0-9]{3})$",
    re.IGNORECASE,
)


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens, with dotted spec numbers and hyphenated timer
    names kept intact (``38.331`` and ``t-Reordering`` are single terms)."""
    out: list[str] = []
    for raw in _TOKEN.findall(text):
        token = raw.lower().strip("._-")
        if not token or token in _STOPWORDS or len(token) == 1:
            continue
        out.append(token)
        # Split compound identifiers too, so "t-reordering" also matches
        # "reordering" without losing the exact form.
        if "-" in token or "_" in token:
            for piece in re.split(r"[-_]", token):
                if len(piece) > 2 and piece not in _STOPWORDS:
                    out.append(piece)
    return out


class Embedder(Protocol):  # pragma: no cover - structural type
    dim: int

    def embed(self, texts: list[str]) -> np.ndarray: ...


class HashingEmbedder:
    """Signed-hashing bag-of-terms projected into a fixed-dimension space.

    Each term is hashed to a bucket and to a sign, which keeps collisions from
    accumulating systematically in one direction. Sub-linear term frequency
    (``1 + log tf``) prevents a term repeated in a table from swamping a clause.
    """

    name = "hashing"

    def __init__(self, dim: int = 512) -> None:
        self.dim = int(dim)

    def embed_one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        counts = Counter(tokenize(text))
        for term, tf in counts.items():
            weight = (1.0 + math.log(tf)) * (_BOOST if _TECHNICAL.match(term) else 1.0)
            bucket = stable_hash(term, self.dim)
            sign = 1.0 if stable_hash("sign:" + term, 2) == 0 else -1.0
            vec[bucket] += sign * weight
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 0 else vec

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.vstack([self.embed_one(t) for t in texts])


class SentenceTransformerEmbedder:  # pragma: no cover - optional dependency
    """Optional dense embedder, used only when the package is installed."""

    name = "sentence-transformers"

    def __init__(self, model_name: str = "all-MiniLM-L6-v2") -> None:
        from sentence_transformers import SentenceTransformer  # noqa: PLC0415

        self._model = SentenceTransformer(model_name)
        self.dim = int(self._model.get_sentence_embedding_dimension())

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        vecs = self._model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        return np.asarray(vecs, dtype=np.float32)


def get_embedder(provider: str = "hashing", *, dim: int = 512, model: str = "") -> Embedder:
    """Build an embedder, degrading to hashing whenever the optional path fails."""
    if provider in {"sentence", "sentence-transformers", "st"}:
        try:
            return SentenceTransformerEmbedder(model or "all-MiniLM-L6-v2")
        except Exception as exc:  # noqa: BLE001 - offline is the expected case
            log.warning(
                "sentence-transformers unavailable, using hashing embedder (%s)", exc
            )
    return HashingEmbedder(dim=dim)


def cosine(matrix: np.ndarray, query: np.ndarray) -> np.ndarray:
    """Cosine similarity of every row against *query*; both are L2-normalised."""
    if matrix.size == 0:
        return np.zeros(0, dtype=np.float32)
    q = query.astype(np.float32)
    norm = float(np.linalg.norm(q))
    if norm > 0:
        q = q / norm
    return matrix.astype(np.float32) @ q
