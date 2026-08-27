"""Build and inspect the 3GPP knowledge-base index.

    python -m nrcopilot.rag.index build
    python -m nrcopilot.rag.index stats
    python -m nrcopilot.rag.index query "why did RACH fail" --release Rel-16
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger, setup_logging
from nrcopilot.common.utils import timed
from nrcopilot.rag.chunker import chunk_corpus
from nrcopilot.rag.embeddings import get_embedder
from nrcopilot.rag.retriever import ReleaseAwareRetriever
from nrcopilot.rag.store import VectorStore

log = get_logger(__name__)


def build_index(
    cfg: AppConfig | None = None,
    *,
    kb_path: str | Path | None = None,
    index_path: str | Path | None = None,
) -> VectorStore:
    """Chunk the knowledge base, embed it, and persist the vector store."""
    cfg = cfg or get_config()
    kb = Path(kb_path) if kb_path else cfg.paths.resolve("knowledge_base")
    out = Path(index_path) if index_path else cfg.paths.resolve("index")

    if not kb.exists():
        raise FileNotFoundError(f"knowledge base not found at {kb}")

    with timed("rag.index.build"):
        chunks = chunk_corpus(
            kb,
            chunk_size=cfg.rag.chunk_size,
            chunk_overlap=cfg.rag.chunk_overlap,
        )
        if not chunks:
            raise RuntimeError(f"no chunks produced from {kb}")

        embedder = get_embedder(
            getattr(cfg.rag, "embedding_provider", "hashing"),
            dim=cfg.rag.embedding_dim,
        )
        vectors = embedder.embed([c.text for c in chunks])
        store = VectorStore(
            chunks,
            vectors,
            embedder_name=getattr(embedder, "name", "hashing"),
            dim=embedder.dim,
        )
        store.save(out)

    stats = store.stats()
    log.info("index built", extra=stats)
    return store


def ensure_index(cfg: AppConfig | None = None) -> VectorStore:
    """Load the index, building it on first use rather than failing."""
    cfg = cfg or get_config()
    path = cfg.paths.resolve("index")
    if VectorStore.exists(path):
        return VectorStore.load(path)
    log.info("index missing, building on demand", extra={"path": str(path)})
    return build_index(cfg)


def _print_stats(store: VectorStore) -> None:
    s = store.stats()
    print(f"\nKnowledge-base index — {s['chunks']} chunks from {s['documents']} documents")
    print(f"  embedder      : {s['embedder']} (dim {s['dim']})")
    print(f"  avg tokens    : {s['avg_tokens']}")
    print("\n  By specification:")
    for spec, n in s["by_spec"].items():
        print(f"    TS {spec or '(unspecified)':<10} {n:>4}")
    print("\n  By layer:")
    for layer, n in s["by_layer"].items():
        print(f"    {layer or '(unspecified)':<12} {n:>4}")
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nrcopilot.rag.index", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="chunk, embed and persist the knowledge base")
    p_build.add_argument("--kb", default=None, help="knowledge base directory")
    p_build.add_argument("--out", default=None, help="index output directory")

    sub.add_parser("stats", help="describe the existing index")

    p_query = sub.add_parser("query", help="run a retrieval against the index")
    p_query.add_argument("text", help="the question")
    p_query.add_argument("--release", default=None, help="Rel-15 … Rel-19, or auto")
    p_query.add_argument("--layer", default=None, help="RRC | SDAP | PDCP | RLC | MAC | PHY")
    p_query.add_argument("-k", "--top-k", type=int, default=None)

    args = parser.parse_args(argv)
    setup_logging()
    cfg = get_config()

    if args.command == "build":
        store = build_index(cfg, kb_path=args.kb, index_path=args.out)
        _print_stats(store)
        return 0

    if args.command == "stats":
        _print_stats(ensure_index(cfg))
        return 0

    retriever = ReleaseAwareRetriever(ensure_index(cfg), cfg=cfg)
    result = retriever.retrieve(
        args.text, release=args.release, layer=args.layer, top_k=args.top_k
    )
    print(f"\nQuery    : {result.query}")
    print(f"Release  : {result.release.value}   (filtered out: {result.filtered_out})")
    for warning in result.release_warnings:
        print(f"  ⚠ {warning}")
    print()
    for i, p in enumerate(result.passages, start=1):
        flag = "" if p.release_status == "applicable" else f"  [{p.release_status}]"
        print(f"[{i}] {p.citation}  score={p.score:.3f}"
              f" (dense {p.dense_score:.2f} / lex {p.lexical_score:.2f}"
              f" / rel {p.release_bonus:+.2f}){flag}")
        print(f"    {p.chunk.section}")
        excerpt = " ".join(p.chunk.text.split())[:260]
        print(f"    {excerpt}…\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
