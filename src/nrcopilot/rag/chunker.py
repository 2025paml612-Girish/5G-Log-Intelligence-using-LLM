"""Markdown chunking that preserves 3GPP structure and front-matter metadata.

The knowledge base is not prose — it is specification commentary organised by
clause. A chunker that cuts on character count alone would split a clause from
its heading and hand the retriever a paragraph with no idea which section, spec
or release it belongs to.

So this chunker cuts on **headings first** and only falls back to size-based
splitting inside an oversized section, and it re-attaches the document's front
matter and the heading trail to every chunk. That metadata is what makes the
retrieval release-aware later: filtering on ``releases`` is a deterministic set
operation, not a similarity guess.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import stable_hash

log = get_logger(__name__)

_FRONT_MATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$", re.MULTILINE)
#: "§5.3.2", "5.1.4", "TS 38.331 §5.3.10" — the citable anchor inside a heading.
_CLAUSE = re.compile(r"§\s*([0-9]+(?:\.[0-9]+)*)")
_SPEC_IN_TEXT = re.compile(r"\bTS\s*(3[78]\.[0-9]{3})\b")


# ---------------------------------------------------------------------------
# Front matter
# ---------------------------------------------------------------------------
def _parse_scalar(raw: str) -> Any:
    """Minimal YAML scalar/list reader.

    The front matter we author is deliberately simple (strings and flat lists)
    so the knowledge base can be read without a YAML dependency at import time.
    """
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [item.strip().strip("\"'") for item in inner.split(",") if item.strip()]
    return raw.strip("\"'")


def parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Split ``---`` front matter from the body. Returns ``({}, text)`` if absent."""
    match = _FRONT_MATTER.match(text)
    if not match:
        return {}, text
    meta: dict[str, Any] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = _parse_scalar(value)
    return meta, text[match.end() :]


# ---------------------------------------------------------------------------
# Chunk
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class Chunk:
    """One retrievable unit of specification knowledge."""

    chunk_id: str
    text: str
    spec: str
    title: str
    layer: str
    section: str
    clause: str
    releases: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    source_path: str = ""
    token_estimate: int = 0

    # -- convenience ------------------------------------------------------
    @property
    def citation(self) -> str:
        """Human-facing spec reference, e.g. ``TS 38.331 §5.3.10``."""
        base = f"TS {self.spec}" if self.spec else "3GPP"
        return f"{base} §{self.clause}" if self.clause else base

    def covers(self, release: Release) -> bool:
        if release is Release.AUTO or not self.releases:
            return True
        return release.value in self.releases

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "text": self.text,
            "spec": self.spec,
            "title": self.title,
            "layer": self.layer,
            "section": self.section,
            "clause": self.clause,
            "releases": list(self.releases),
            "topics": list(self.topics),
            "source_path": self.source_path,
            "token_estimate": self.token_estimate,
            "citation": self.citation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Chunk":
        return cls(
            chunk_id=data["chunk_id"],
            text=data["text"],
            spec=data.get("spec", ""),
            title=data.get("title", ""),
            layer=data.get("layer", ""),
            section=data.get("section", ""),
            clause=data.get("clause", ""),
            releases=list(data.get("releases", [])),
            topics=list(data.get("topics", [])),
            source_path=data.get("source_path", ""),
            token_estimate=int(data.get("token_estimate", 0)),
        )


# ---------------------------------------------------------------------------
# Section splitting
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class _Section:
    heading: str
    level: int
    body: str
    trail: list[str]


def _split_sections(body: str) -> list[_Section]:
    """Cut the body at markdown headings, keeping the heading ancestry."""
    matches = list(_HEADING.finditer(body))
    if not matches:
        return [_Section(heading="", level=0, body=body.strip(), trail=[])]

    sections: list[_Section] = []
    preamble = body[: matches[0].start()].strip()
    if preamble:
        sections.append(_Section(heading="", level=0, body=preamble, trail=[]))

    trail: list[str] = []
    for i, match in enumerate(matches):
        level = len(match.group(1))
        heading = match.group(2).strip()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        chunk_body = body[match.end() : end].strip()

        trail = trail[: level - 1]
        while len(trail) < level - 1:
            trail.append("")
        trail.append(heading)

        if chunk_body:
            sections.append(
                _Section(
                    heading=heading,
                    level=level,
                    body=chunk_body,
                    trail=[t for t in trail if t],
                )
            )
    return sections


def _soft_split(text: str, size: int, overlap: int) -> list[str]:
    """Split an oversized section on paragraph boundaries, never mid-table."""
    if len(text) <= size:
        return [text]

    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    parts: list[str] = []
    current = ""
    for para in paragraphs:
        if current and len(current) + len(para) + 2 > size:
            parts.append(current.strip())
            # Carry the tail of the previous part so a split sentence still has
            # its lead-in when it is retrieved on its own.
            tail = current[-overlap:] if overlap else ""
            current = (tail + "\n\n" + para) if tail else para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current.strip():
        parts.append(current.strip())
    return parts


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def chunk_document(
    text: str,
    *,
    source_path: str = "",
    chunk_size: int = 1100,
    chunk_overlap: int = 150,
) -> list[Chunk]:
    """Turn one knowledge-base markdown file into retrievable chunks."""
    meta, body = parse_front_matter(text)
    spec = str(meta.get("spec", ""))
    title = str(meta.get("title", ""))
    layer = str(meta.get("layer", ""))
    releases = meta.get("releases") or []
    if isinstance(releases, str):
        releases = [releases]
    releases = [parse_release(r).value for r in releases if parse_release(r) is not Release.AUTO]
    topics = meta.get("topics") or []
    if isinstance(topics, str):
        topics = [topics]

    if not spec:
        found = _SPEC_IN_TEXT.search(body)
        spec = found.group(1) if found else ""

    chunks: list[Chunk] = []
    for section in _split_sections(body):
        clause_match = _CLAUSE.search(section.heading)
        clause = clause_match.group(1) if clause_match else ""
        section_label = " › ".join(section.trail) if section.trail else title

        for part in _soft_split(section.body, chunk_size, chunk_overlap):
            # The heading is prepended to the retrievable text so lexical
            # matching can hit clause numbers and message names that only
            # appear in the heading.
            header_line = f"[TS {spec}] {section_label}".strip()
            full = f"{header_line}\n\n{part}" if header_line else part
            chunk_id = f"{spec or 'kb'}-{stable_hash(source_path + section_label + part[:120]):x}"[:40]
            chunks.append(
                Chunk(
                    chunk_id=chunk_id,
                    text=full,
                    spec=spec,
                    title=title,
                    layer=layer,
                    section=section_label,
                    clause=clause,
                    releases=list(releases),
                    topics=[str(t) for t in topics],
                    source_path=source_path,
                    token_estimate=max(1, len(full) // 4),
                )
            )
    return chunks


def chunk_corpus(
    root: str | Path,
    *,
    chunk_size: int = 1100,
    chunk_overlap: int = 150,
) -> list[Chunk]:
    """Chunk every markdown file under *root*, deterministically ordered."""
    root = Path(root)
    files = sorted(root.rglob("*.md"))
    if not files:
        log.warning("no knowledge-base documents found", extra={"root": str(root)})
        return []

    chunks: list[Chunk] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - unreadable file
            log.warning("skipping unreadable document: %s (%s)", path, exc)
            continue
        rel = str(path.relative_to(root))
        chunks.extend(
            chunk_document(
                text,
                source_path=rel,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        )
    log.info(
        "chunked knowledge base",
        extra={"documents": len(files), "chunks": len(chunks)},
    )
    return chunks
