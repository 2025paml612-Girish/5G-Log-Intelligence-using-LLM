"""Release-aware retrieval over a curated 3GPP NR knowledge base.

    from nrcopilot.rag import ReleaseAwareRetriever, ensure_index

    retriever = ReleaseAwareRetriever(ensure_index())
    result = retriever.retrieve("why did RACH fail", release="Rel-16")
"""

from typing import Any

from nrcopilot.rag.chunker import Chunk, chunk_corpus, chunk_document, parse_front_matter
from nrcopilot.rag.embeddings import HashingEmbedder, get_embedder, tokenize
from nrcopilot.rag.retriever import (
    ReleaseAwareRetriever,
    RetrievalResult,
    RetrievedPassage,
)
from nrcopilot.rag.store import VectorStore


def __getattr__(name: str) -> Any:
    """Import the index CLI module lazily.

    ``nrcopilot.rag.index`` is runnable with ``python -m``. Importing it here
    eagerly would put it in ``sys.modules`` before runpy executes it, which
    Python warns about; deferring keeps ``python -m nrcopilot.rag.index`` clean
    while ``from nrcopilot.rag import build_index`` still works.
    """
    if name in {"build_index", "ensure_index"}:
        from nrcopilot.rag import index as _index  # noqa: PLC0415

        return getattr(_index, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "Chunk",
    "HashingEmbedder",
    "ReleaseAwareRetriever",
    "RetrievalResult",
    "RetrievedPassage",
    "VectorStore",
    "build_index",
    "chunk_corpus",
    "chunk_document",
    "ensure_index",
    "get_embedder",
    "parse_front_matter",
    "tokenize",
]
