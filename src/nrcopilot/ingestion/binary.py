"""Binary trace intake — ``.bin`` and friends.

Vendor binary traces are proprietary, and nothing here pretends to decode a
format it has not been told about. What it does exploit is that the great
majority of ``.bin``/``.dat`` gNodeB captures are *framed binary around text*:
a record header, then the same log line the vendor would have written to a
``.log``. Recovering those runs turns an unreadable upload into an ordinary
parse, at the cost of losing the framing metadata — which nothing downstream
of the Common Event Model uses anyway.

Two encodings cover what turns up in practice: ASCII/UTF-8 (Linux-hosted DU and
CU processes) and UTF-16LE (Windows-hosted OAM and element-manager exports).
Both are extracted; whichever yields more log-shaped lines wins.

When a file yields nothing, the failure is reported *with evidence* — magic
bytes, printable ratio, the strings that were found — so an opaque format can
be identified and given a real decoder, rather than the user being told only
that their upload was unparsable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from nrcopilot.common.logging import get_logger

log = get_logger(__name__)

#: Shortest run of printable characters kept. Below about 8, identifier
#: fragments and struct padding dominate and the parsers see only noise.
MIN_RUN = 8

#: Bytes considered printable text: ASCII graphic plus tab.
_PRINTABLE = bytes(range(32, 127)) + b"\t"

#: File signatures worth naming back to the user, so an unhandled container is
#: identified rather than guessed at.
MAGIC_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xd4\xc3\xb2\xa1", "libpcap capture (little-endian)"),
    (b"\xa1\xb2\xc3\xd4", "libpcap capture (big-endian)"),
    (b"\x0a\x0d\x0d\x0a", "pcapng capture"),
    (b"PK\x03\x04", "zip archive misnamed as .bin"),
    (b"7z\xbc\xaf\x27\x1c", "7-Zip archive misnamed as .bin"),
    (b"\x1f\x8b", "gzip stream misnamed as .bin"),
    (b"BZh", "bzip2 stream misnamed as .bin"),
    (b"\xfd7zXZ", "xz stream misnamed as .bin"),
    (b"SQLite format 3", "SQLite database"),
    (b"\x89HDF", "HDF5 container"),
    (b"\x28\xb5\x2f\xfd", "zstd stream"),
)

#: A recovered run only counts as a log line if it looks like one: a time, or a
#: protocol layer token, or a key=value pair. Without this the extractor
#: returns symbol tables and file paths, which every parser then rejects.
_LOG_SHAPED = re.compile(
    r"\d{1,2}:\d{2}:\d{2}"                       # a time of day
    r"|\d{4}-\d{2}-\d{2}"                        # a date
    r"|\b(?:RRC|PDCP|RLC|MAC|PHY|SDAP|NAS|OAM)\b"  # a layer token
    r"|[A-Za-z_][\w.]*=[^\s]",                   # a key=value pair
    re.IGNORECASE,
)


@dataclass
class BinaryExtraction:
    """What was recovered from one binary file, and what it looked like."""

    lines: list[str] = field(default_factory=list)
    encoding: str = ""
    total_bytes: int = 0
    printable_ratio: float = 0.0
    magic: str = ""
    head_hex: str = ""
    samples: list[str] = field(default_factory=list)

    @property
    def recovered(self) -> bool:
        return bool(self.lines)

    def diagnosis(self, name: str) -> str:
        """Explain an unrecoverable file in terms its owner can act on."""
        if self.magic:
            return (f"{name} is not a text-bearing log: it looks like a "
                    f"{self.magic}. Convert or rename it, then upload again.")
        legible = [s for s in self.samples if _is_legible(s)]
        if legible:
            preview = "; ".join(s[:60] for s in legible[:3])
            return (f"{name} is a binary trace with no log-shaped text in it "
                    f"(first readable strings: {preview}). It needs the "
                    "vendor's own export to text before it can be analysed.")
        return (f"{name} is opaque binary — {self.printable_ratio:.0%} printable, "
                f"{self.total_bytes} bytes, starting with {self.head_hex or 'nothing'}. "
                "Export it to text with the vendor's trace tool, or send that "
                "header and the record layout so a decoder can be written for it.")


def _is_legible(text: str) -> bool:
    """Whether a recovered run is plausible text rather than byte noise."""
    stripped = text.strip()
    if len(stripped) < 6:
        return False
    wordish = sum(1 for ch in stripped if ch.isalnum() or ch in " ._-/:")
    return wordish / len(stripped) > 0.7


def identify_magic(head: bytes) -> str:
    """Name the container a binary file actually is, when it is a known one."""
    for signature, description in MAGIC_SIGNATURES:
        if head.startswith(signature):
            return description
    return ""


def _runs(data: bytes, min_run: int) -> list[str]:
    """Printable ASCII runs of at least *min_run* characters."""
    out: list[str] = []
    current = bytearray()
    for byte in data:
        if byte in _PRINTABLE:
            current.append(byte)
            continue
        if len(current) >= min_run:
            out.append(current.decode("ascii", errors="replace"))
        current.clear()
    if len(current) >= min_run:
        out.append(current.decode("ascii", errors="replace"))
    return out


def _utf16_runs(data: bytes, min_run: int) -> list[str]:
    """The same, for UTF-16LE text — Windows-hosted exporters produce it."""
    try:
        text = data.decode("utf-16-le", errors="replace")
    except UnicodeError:
        return []
    return [chunk for chunk in re.split(r"[\x00-\x08\x0b\x0c\x0e-\x1f�]+", text)
            if len(chunk.strip()) >= min_run]


def extract_text(path: Path, *, min_run: int = MIN_RUN,
                 max_bytes: int = 512 * 1024 * 1024) -> BinaryExtraction:
    """Recover log-shaped text lines from a binary trace.

    Both candidate encodings are tried and the one that yields more log-shaped
    lines is kept — guessing from a byte histogram is less reliable than simply
    seeing which produces parsable output.
    """
    result = BinaryExtraction()
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError as exc:
        log.warning("could not read binary file",
                    extra={"path": path.name, "error": str(exc)})
        return result

    result.total_bytes = len(data)
    if not data:
        return result

    result.magic = identify_magic(data[:16])
    result.head_hex = data[:8].hex(" ")
    result.printable_ratio = sum(1 for b in data[:65536] if b in _PRINTABLE) / min(
        len(data), 65536)

    candidates = {"ascii": _runs(data, min_run), "utf-16le": _utf16_runs(data, min_run)}
    best_encoding, best_lines = "", []
    for encoding, runs in candidates.items():
        shaped = [line.strip() for line in _split_lines(runs)
                  if _LOG_SHAPED.search(line)]
        if len(shaped) > len(best_lines):
            best_encoding, best_lines = encoding, shaped

    result.encoding = best_encoding
    result.lines = best_lines
    # Samples exist to identify an unknown format, so only the ASCII pass
    # feeds them: UTF-16 decoding of random bytes produces CJK noise that
    # looks like a clue and is not one.
    result.samples = [s.strip() for s in candidates["ascii"][:5]]

    log.info("binary text extraction", extra={
        "path": path.name, "bytes": result.total_bytes,
        "encoding": best_encoding or "none", "lines": len(best_lines),
        "magic": result.magic or "unknown",
    })
    return result


def _split_lines(runs: list[str]) -> list[str]:
    """A recovered run may itself hold several embedded newlines."""
    out: list[str] = []
    for run in runs:
        out.extend(part for part in re.split(r"[\r\n]+", run) if part.strip())
    return out


def looks_binary(path: Path, probe: int = 4096) -> bool:
    """Whether a file should go down the binary path at all."""
    try:
        with path.open("rb") as fh:
            chunk = fh.read(probe)
    except OSError:
        return False
    if not chunk:
        return False
    if b"\x00" in chunk:
        return True
    printable = sum(1 for b in chunk if b in _PRINTABLE or b in (10, 13))
    return printable / len(chunk) < 0.85
