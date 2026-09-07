"""Log ingestion: archives in, sessionised Common Event Model out.

Handles the four things that make real log intake awkward:

* **Archives.** ``.zip``, ``.7z``, ``.tar``/``.tar.gz``/``.tar.bz2``/
  ``.tar.xz`` and the single-file compressors ``.gz``/``.bz2``/``.xz`` are
  unpacked in place (recursively, to a bounded depth), with a guard against
  path traversal in malicious archive entries.
* **Mixed dialects.** Detection runs per file, so an upload containing an
  Ericsson RRC trace beside an OAI PHY trace works.
* **Mixed formats.** Each file is routed by what it *is*, not what it is
  called: line-oriented text (``.log``/``.txt``) to the vendor parsers,
  ``.csv``/``.tsv`` and ``.json``/``.jsonl`` to the structured reader, and
  ``.bin``/``.dat`` through binary text recovery first.
* **Lossy input.** Unparseable lines are counted, not fatal, and the bad-line
  ratio is reported so the caller can judge whether to trust the result.
* **Sessionisation.** Events are grouped into per-UE sessions using a time gap,
  because "why did UE 12345 fail" needs a bounded unit to answer about.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import re
import shutil
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nrcopilot.cem.model import CEMEvent, Layer, ProcedureType, Severity, UESession, Vendor
from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.config import get_config
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import parse_ts
from nrcopilot.ingestion.binary import extract_text, looks_binary
from nrcopilot.ingestion.detector import (
    SAMPLE_SIZE,
    DetectionResult,
    detect,
    detect_from_lines,
    detect_release,
)
from nrcopilot.ingestion.structured import (
    map_columns,
    read_csv_records,
    read_json_records,
    record_to_event,
)

log = get_logger(__name__)

LOG_SUFFIXES = {".log", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".ndjson",
                ".trace", ".out", ".evt", ".text", ""}

#: Structured tabular and record formats, read by ``ingestion.structured``
#: rather than by the line parsers.
CSV_SUFFIXES = {".csv", ".tsv"}
JSON_SUFFIXES = {".json", ".jsonl", ".ndjson"}

#: Binary trace containers. Not rejected: text is recovered from them first,
#: and only a file with no log-shaped text in it is reported as unreadable.
BINARY_LOG_SUFFIXES = {".bin", ".dat", ".raw", ".dmp", ".dump"}

#: Single-file compressors. These wrap exactly one log, and the readers below
#: open them transparently.
COMPRESSED_SUFFIXES = {".gz", ".bz2", ".xz", ".lzma"}

#: Container archives that are unpacked before parsing. ``.7z`` is the one the
#: standard library cannot open; see :func:`_extract_7z`.
ARCHIVE_SUFFIXES = ({".zip", ".7z", ".tar", ".tgz", ".tbz2", ".txz"}
                    | COMPRESSED_SUFFIXES)

#: Sidecars produced alongside generated log sets. Parsing them yields nothing
#: and inflates the bad-line ratio, so they are excluded by name.
SIDECAR_NAMES = {"labels.json", "manifest.json", "events.jsonl",
                 "test_split.json"}

#: Formats that are not text at all. Skipped with a reason rather than fed to
#: the parsers as mojibake.
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".pdf", ".xlsx",
                   ".docx", ".pptx", ".so", ".dll", ".exe", ".pyc",
                   ".npy", ".npz", ".parquet", ".db", ".sqlite", ".pcap",
                   ".pcapng", ".class", ".jar"}

#: How deep archive-inside-archive nesting is followed before giving up.
MAX_ARCHIVE_DEPTH = 4

#: Decompressors for the single-file compressors, used for both extraction and
#: direct text reads.
_DECOMPRESSORS = {".gz": gzip.open, ".bz2": bz2.open,
                  ".xz": lzma.open, ".lzma": lzma.open}


@dataclass
class IngestionReport:
    """What happened during one ingestion run."""

    total_lines: int = 0
    parsed_lines: int = 0
    bad_lines: int = 0
    files_processed: int = 0
    files_skipped: list[str] = field(default_factory=list)
    #: file name -> why it was not parsed, so a failed upload can say which
    #: file was rejected and what to do about it.
    skip_reasons: dict[str, str] = field(default_factory=dict)
    #: How many files each intake route handled: text, csv, json, binary.
    formats: dict[str, int] = field(default_factory=dict)
    #: file name -> what binary text recovery managed to get out of it.
    binary_recovery: dict[str, Any] = field(default_factory=dict)
    detections: list[dict[str, Any]] = field(default_factory=list)
    n_events: int = 0
    n_sessions: int = 0
    n_ues: int = 0
    n_cells: int = 0
    release_detected: str = Release.AUTO.value
    vendors: list[str] = field(default_factory=list)
    layers_seen: list[str] = field(default_factory=list)
    time_span: dict[str, str] = field(default_factory=dict)

    def record_format(self, kind: str) -> None:
        self.formats[kind] = self.formats.get(kind, 0) + 1

    def skip(self, name: str, reason: str) -> None:
        """Record a file that was not parsed, with the reason why."""
        self.files_skipped.append(name)
        self.skip_reasons[name] = reason
        log.info("file skipped", extra={"file": name, "reason": reason})

    @property
    def bad_ratio(self) -> float:
        return self.bad_lines / self.total_lines if self.total_lines else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_lines": self.total_lines,
            "parsed_lines": self.parsed_lines,
            "bad_lines": self.bad_lines,
            "bad_line_ratio": round(self.bad_ratio, 5),
            "files_processed": self.files_processed,
            "files_skipped": self.files_skipped,
            "skip_reasons": self.skip_reasons,
            "formats": self.formats,
            "binary_recovery": self.binary_recovery,
            "detections": self.detections,
            "n_events": self.n_events,
            "n_sessions": self.n_sessions,
            "n_ues": self.n_ues,
            "n_cells": self.n_cells,
            "release_detected": self.release_detected,
            "vendors": self.vendors,
            "layers_seen": self.layers_seen,
            "time_span": self.time_span,
        }


class IngestionError(RuntimeError):
    """Raised when ingestion cannot produce anything usable."""


# ---------------------------------------------------------------------------
# Archive handling
# ---------------------------------------------------------------------------


def _is_within(target: Path, dest: Path) -> bool:
    """True when *target* stays inside *dest* once both are resolved.

    A prefix string comparison is not enough: ``/tmp/dest-evil`` starts with
    ``/tmp/dest`` yet is outside it. ``is_relative_to`` compares path parts.
    """
    try:
        return target.resolve().is_relative_to(dest.resolve())
    except (OSError, ValueError):
        return False


def _unique(path: Path) -> Path:
    """A free name near *path*, so two archive members sharing a basename do
    not silently overwrite each other."""
    if not path.exists():
        return path
    for n in range(1, 10_000):
        candidate = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not candidate.exists():
            return candidate
    return path


def archive_kind(path: Path) -> str | None:
    """Classify *path* as an archive, or ``None`` when it is a plain file.

    Matching is on the whole name, not just ``Path.suffix``, because a
    ``.tar.gz`` has suffix ``.gz`` and unpacking it with gzip alone leaves an
    unread ``.tar`` behind — which is exactly how tarballs used to ingest zero
    lines.
    """
    name = path.name.lower()
    if name.endswith((".tar.gz", ".tar.bz2", ".tar.xz", ".tar.lzma",
                      ".tgz", ".tbz2", ".tbz", ".txz", ".tar")):
        return "tar"
    suffix = path.suffix.lower()
    if suffix == ".zip":
        return "zip"
    if suffix == ".7z":
        return "sevenzip"
    if suffix in COMPRESSED_SUFFIXES:
        return "compressed"
    return None


def _safe_extract_zip(archive: Path, dest: Path) -> list[Path]:
    """Extract a zip, refusing entries that escape *dest*.

    A crafted archive can contain ``../../etc/passwd``; resolving each member
    against the destination and rejecting anything outside it is the standard
    defence, and it costs nothing.
    """
    out: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            target = dest / member.filename
            if not _is_within(target, dest):
                log.warning("refusing archive entry outside destination",
                            extra={"entry": member.filename})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    return out


def _safe_extract_tar(archive: Path, dest: Path) -> list[Path]:
    """Extract a tarball — plain or gz/bz2/xz compressed — with the same guard.

    ``r:*`` lets tarfile sniff the compression, so ``.tar``, ``.tar.gz``,
    ``.tgz``, ``.tar.bz2`` and ``.tar.xz`` all take this one path. Symlinks and
    device nodes are ignored: only regular files can hold log text, and
    extracting the rest is how tar extraction turns into a vulnerability.
    """
    out: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            target = dest / member.name
            if not _is_within(target, dest):
                log.warning("refusing archive entry outside destination",
                            extra={"entry": member.name})
                continue
            source = tf.extractfile(member)
            if source is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, target.open("wb") as dst:
                shutil.copyfileobj(source, dst)
            out.append(target)
    return out


def _extract_7z(archive: Path, dest: Path) -> list[Path]:
    """Extract a ``.7z``.

    7-Zip is the one common container the standard library cannot open, so this
    prefers the optional ``py7zr`` package and falls back to a ``7z``/``7za``/
    ``7zr`` binary on PATH. When neither is available the archive is rejected
    with an actionable message — previously it was silently skipped, and the
    upload failed with a misleading "no parsable log lines were found".
    """
    dest.mkdir(parents=True, exist_ok=True)
    try:
        import py7zr  # noqa: PLC0415
    except ImportError:
        py7zr = None  # type: ignore[assignment]

    if py7zr is not None:
        with py7zr.SevenZipFile(archive, mode="r") as zf:
            zf.extractall(path=dest)
    else:
        binary = next((b for b in ("7z", "7za", "7zr") if shutil.which(b)), None)
        if binary is None:
            raise IngestionError(
                f"{archive.name} is a 7-Zip archive, which this build cannot "
                "open. Install the optional dependency with "
                "`pip install py7zr` (or `pip install -e .[archives]`), or "
                "install 7-Zip and put `7z` on PATH, or re-pack the logs as "
                ".zip / .tar.gz."
            )
        result = subprocess.run(
            [binary, "x", "-y", f"-o{dest}", str(archive)],
            capture_output=True, text=True, timeout=600, check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise IngestionError(
                f"Could not extract {archive.name} with {binary}: {detail}")

    return [item for item in sorted(dest.rglob("*"))
            if item.is_file() and _is_within(item, dest)]


def _decompress(path: Path, dest: Path) -> Path:
    """Expand a single-file ``.gz``/``.bz2``/``.xz`` into *dest*."""
    dest.mkdir(parents=True, exist_ok=True)
    inner = path.name[: -len(path.suffix)] or path.stem or "decompressed.log"
    target = _unique(dest / inner)
    opener = _DECOMPRESSORS[path.suffix.lower()]
    with opener(path, "rb") as src, target.open("wb") as dst:  # type: ignore[operator]
        shutil.copyfileobj(src, dst)
    return target


def expand_archives(paths: list[Path], workdir: Path, depth: int = 0) -> list[Path]:
    """Recursively unpack archives, returning every plain file found.

    An archive that cannot be opened raises rather than being dropped: a user
    who uploaded one file and got "nothing was parsable" has no way to tell
    that their container format was simply never read.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    resolved: list[Path] = []

    for path in paths:
        if path.is_dir():
            resolved.extend(
                expand_archives(sorted(path.rglob("*")), workdir, depth + 1))
            continue
        if not path.is_file():
            continue

        kind = archive_kind(path)
        if kind is None:
            resolved.append(path)
            continue

        # A .log.gz is read directly by the reader; no need to materialise it.
        if kind == "compressed" and path.name.lower().endswith(
                (".log.gz", ".txt.gz", ".csv.gz", ".jsonl.gz")):
            resolved.append(path)
            continue

        if depth >= MAX_ARCHIVE_DEPTH:
            log.warning("archive nesting limit reached, not unpacking",
                        extra={"path": path.name, "depth": depth})
            resolved.append(path)
            continue

        out = workdir / f"{path.name.replace('.', '_')}__{kind}"
        try:
            if kind == "zip":
                members = _safe_extract_zip(path, out)
            elif kind == "tar":
                members = _safe_extract_tar(path, out)
            elif kind == "sevenzip":
                members = _extract_7z(path, out)
            else:
                members = [_decompress(path, out)]
        except IngestionError:
            raise
        except Exception as exc:  # a corrupt archive must name itself
            raise IngestionError(
                f"Could not open {path.name} as a {kind} archive: {exc}"
            ) from exc

        if not members:
            raise IngestionError(
                f"{path.name} contained no usable files. It may be empty, or "
                "every entry was refused as an unsafe path."
            )

        log.info("archive expanded", extra={"archive": path.name, "kind": kind,
                                            "members": len(members)})
        resolved.extend(expand_archives(members, workdir, depth + 1))

    return resolved


#: A full calendar date appearing anywhere in a log line.
_DATE_RE = re.compile(
    r"\b(\d{4})[-/](\d{2})[-/](\d{2})\b"        # 2026-04-14 or 2026/04/14
    r"|\b(\d{2})/(\d{2})/(\d{4})\b"             # 14/04/2026
)


def infer_base_date(paths: list[Path], sample: int = 200) -> datetime | None:
    """Find the calendar date these logs belong to.

    Several vendor dialects — Samsung and OAI among them — timestamp lines with
    the time of day only, leaving the date implied by the file. Falling straight
    back to the file's modification time is the usual heuristic, but it is wrong
    whenever logs are analysed some time after they were captured, which is the
    normal case for a troubleshooting tool.

    So the log set is searched first: if *any* file in the upload carries a full
    date, that date is used for the files that do not. Only when nothing in the
    logs says a date does the mtime fallback apply.
    """
    from collections import Counter

    votes: Counter[tuple[int, int, int]] = Counter()
    for path in paths[:8]:
        try:
            with _open_text(path) as fh:
                for i, line in enumerate(fh):
                    if i >= sample:
                        break
                    m = _DATE_RE.search(line)
                    if not m:
                        continue
                    if m.group(1):
                        votes[(int(m.group(1)), int(m.group(2)), int(m.group(3)))] += 1
                    else:
                        votes[(int(m.group(6)), int(m.group(5)), int(m.group(4)))] += 1
        except (OSError, EOFError, UnicodeError):
            continue

    if not votes:
        return None
    year, month, day = votes.most_common(1)[0][0]
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _open_text(path: Path):
    """Open a log as text, transparently decompressing .gz/.bz2/.xz.

    Detection and reading must agree on this, or a compressed file is sampled
    as binary noise and every parser scores zero on it.
    """
    opener = _DECOMPRESSORS.get(path.suffix.lower(), open)
    return opener(path, "rt", encoding="utf-8", errors="replace")  # type: ignore[operator]


def _looks_like_text(path: Path, probe: int = 4096) -> bool:
    """Cheap binary sniff, so an unfamiliar extension is still given a chance.

    Whitelisting extensions alone rejects perfectly readable logs named
    ``gnb.log.1``, ``trace.out.0`` or with no extension at all inside an
    archive, and all the user sees is "no parsable lines".
    """
    try:
        with path.open("rb") as fh:
            chunk = fh.read(probe)
    except OSError:
        return False
    if not chunk or b"\x00" in chunk:
        return False
    printable = sum(1 for c in chunk if c >= 32 or c in (9, 10, 13))
    return printable / len(chunk) > 0.85


def effective_suffix(path: Path) -> str:
    """The suffix that says what a file *contains*, ignoring compression.

    ``kpi_export.csv.gz`` is a CSV; routing on ``Path.suffix`` alone would send
    it to the line parsers as if it were an opaque ``.gz``.
    """
    name = path.name.lower()
    for compressed in COMPRESSED_SUFFIXES:
        if name.endswith(compressed):
            name = name[: -len(compressed)]
            break
    return Path(name).suffix


def skip_reason(path: Path) -> str | None:
    """Why this file is not worth parsing, or ``None`` to parse it."""
    if path.name.lower() in SIDECAR_NAMES:
        return "sidecar metadata, not a log"
    suffix = effective_suffix(path)
    if suffix in BINARY_SUFFIXES:
        return (f"{suffix} is a packet capture; export it to text first"
                if suffix in {".pcap", ".pcapng"}
                else f"{suffix} is not a log format")
    if (suffix in LOG_SUFFIXES or suffix in BINARY_LOG_SUFFIXES
            or path.suffix.lower() in COMPRESSED_SUFFIXES):
        return None
    if _looks_like_text(path):
        return None
    # An unknown suffix holding binary is still worth a text-recovery attempt
    # before it is written off — that is the whole point of the binary route.
    if looks_binary(path):
        return None
    return f"{suffix or 'extensionless file'} does not look like a text log"


def content_kind(path: Path) -> str:
    """Which intake route this file takes: ``text``, ``csv``, ``json`` or ``binary``.

    Routing is by content where the extension is ambiguous. A ``.csv`` that is
    really comma-containing vendor log text goes to the line parsers, and a
    file with no useful extension that turns out to be binary still gets text
    recovery instead of a rejection.
    """
    suffix = effective_suffix(path)
    compressed = path.suffix.lower() in COMPRESSED_SUFFIXES

    if suffix in JSON_SUFFIXES:
        return "json"
    if suffix in CSV_SUFFIXES:
        # Always tried as a table first. A ``.csv`` that turns out to be vendor
        # log text with commas in it falls back to the line parsers in
        # :func:`ingest`, which is cheaper than guessing here and being wrong.
        return "csv"
    if compressed:
        return "text"
    if suffix in BINARY_LOG_SUFFIXES:
        return "binary" if looks_binary(path) else "text"
    return "binary" if looks_binary(path) else "text"


def _read_lines(path: Path, limit: int) -> list[str]:
    out: list[str] = []
    with _open_text(path) as fh:
        for i, line in enumerate(fh):
            if i >= limit:
                log.warning("line limit reached, truncating file",
                            extra={"path": path.name, "limit": limit})
                break
            text = line.rstrip("\n")
            if text.strip():
                out.append(text)
    return out


# ---------------------------------------------------------------------------
# Sessionisation
# ---------------------------------------------------------------------------


def _infer_procedure(events: list[CEMEvent]) -> ProcedureType:
    """Name the procedure a session represents from the messages it contains."""
    messages = {e.message.upper() for e in events}

    if {"MEASUREMENT_REPORT"} & messages and any(
            "RECONFIGURATION" in m for m in messages):
        return ProcedureType.HANDOVER
    if any("HANDOVER" in m or "T304" in m for m in messages):
        return ProcedureType.HANDOVER
    if any("REESTABLISHMENT" in m for m in messages):
        return ProcedureType.RRC_REESTABLISHMENT
    if any("RECONFIGURATION" in m for m in messages):
        return ProcedureType.RRC_RECONFIGURATION
    if any("QOS_FLOW" in m or "QFI" in m for m in messages):
        return ProcedureType.BEARER_SETUP
    if any(m.startswith("RRC_SETUP") for m in messages):
        return ProcedureType.RRC_SETUP
    if any("PREAMBLE" in m or "PRACH" in m or m.startswith("RA_") for m in messages):
        return ProcedureType.RANDOM_ACCESS
    if any("RELEASE" in m for m in messages):
        return ProcedureType.RRC_RELEASE
    if any(m.startswith(("PDCP_", "RLC_", "MAC_", "HARQ", "SDAP_")) for m in messages):
        return ProcedureType.DATA_TRANSFER
    return ProcedureType.UNKNOWN


def sessionise(events: list[CEMEvent], gap_seconds: float = 5.0) -> list[UESession]:
    """Group events into per-UE sessions separated by an idle gap.

    A gap is the right boundary rather than a fixed window: a UE that goes
    quiet for several seconds and then starts a fresh procedure should not have
    the two attempts merged into one, because the whole point of a session is
    that it is *one* attempt to diagnose.
    """
    by_ue: dict[str, list[CEMEvent]] = {}
    for event in events:
        if event.ue_id:
            by_ue.setdefault(event.ue_id, []).append(event)

    gap = timedelta(seconds=gap_seconds)
    sessions: list[UESession] = []
    counter = 0

    for ue_id, ue_events in by_ue.items():
        ue_events.sort(key=lambda e: e.timestamp)
        bucket: list[CEMEvent] = []
        for event in ue_events:
            if bucket and (event.timestamp - bucket[-1].timestamp) > gap:
                sessions.append(_make_session(counter, ue_id, bucket))
                counter += 1
                bucket = []
            bucket.append(event)
        if bucket:
            sessions.append(_make_session(counter, ue_id, bucket))
            counter += 1

    sessions.sort(key=lambda s: s.start_time)
    return sessions


def _make_session(index: int, ue_id: str, events: list[CEMEvent]) -> UESession:
    cells = [e.cell_id for e in events if e.cell_id]
    gnbs = [e.gnb_id for e in events if e.gnb_id]
    has_failure = any(Severity(e.severity).rank >= Severity.HIGH.rank for e in events)
    has_warning = any(Severity(e.severity).rank == Severity.MEDIUM.rank for e in events)
    return UESession(
        session_id=f"sess-{index:06d}",
        ue_id=ue_id,
        cell_id=cells[0] if cells else None,
        gnb_id=gnbs[0] if gnbs else None,
        start_time=events[0].timestamp,
        end_time=events[-1].timestamp,
        procedure=_infer_procedure(events),
        n_events=len(events),
        layers_seen=sorted({Layer(e.layer) for e in events}, key=lambda l: l.depth),
        outcome="FAILURE" if has_failure else ("DEGRADED" if has_warning else "SUCCESS"),
    )


# ---------------------------------------------------------------------------
# Per-file intake routes
# ---------------------------------------------------------------------------


def _ingest_text(path: Path, kind: str, base_date: datetime | None, *,
                 report: IngestionReport, vendor_hint: Vendor | None,
                 cfg: Any) -> list[CEMEvent] | None:
    """Line-oriented intake: ``.log``/``.txt``, and text recovered from binary.

    Returns ``None`` when the file was skipped — the reason is on the report.
    """
    if kind == "binary":
        extraction = extract_text(path)
        if not extraction.recovered:
            report.skip(path.name, extraction.diagnosis(path.name))
            return None
        lines = extraction.lines[: cfg.ingestion.max_lines_per_file]
        report.binary_recovery[path.name] = {
            "encoding": extraction.encoding,
            "bytes": extraction.total_bytes,
            "lines_recovered": len(extraction.lines),
            "printable_ratio": round(extraction.printable_ratio, 3),
            "container": extraction.magic or "unrecognised",
        }
        detection: DetectionResult = detect_from_lines(
            lines[: SAMPLE_SIZE * 4], hint=vendor_hint)
    else:
        lines = _read_lines(path, cfg.ingestion.max_lines_per_file)
        if not lines:
            report.skip(path.name, "file is empty")
            return None
        detection = detect([path], hint=vendor_hint)

    report.detections.append({"file": path.name, "kind": kind,
                              **detection.as_dict()})

    out: list[CEMEvent] = []
    for line_no, line in enumerate(lines, start=1):
        report.total_lines += 1
        event = None
        try:
            event = detection.parser.parse(line, base_date=base_date)
        except Exception as exc:  # a parser bug must not abort the upload
            log.debug("parser raised", extra={"error": str(exc), "line": line[:120]})
        if event is None:
            report.bad_lines += 1
            continue
        event.source_file = path.name
        event.line_number = line_no
        out.append(event)
        report.parsed_lines += 1

    log.info("file ingested", extra={"file": path.name, "kind": kind,
                                     "lines": len(lines), "parsed": len(out),
                                     "vendor": detection.vendor.value})
    return out


def _ingest_records_then_text(
    path: Path, kind: str, base_date: datetime | None, *,
    report: IngestionReport, vendor_hint: Vendor | None, cfg: Any,
) -> tuple[list[CEMEvent] | None, str]:
    """Read a ``.csv``/``.json`` as records, falling back to the line parsers.

    A ``.csv`` of Ericsson log lines and a ``.csv`` of KPI counters are the same
    file type and completely different content, and no cheap header test tells
    them apart reliably. Trying the record reader first and falling back costs
    one extra pass over a file that was going to fail anyway, and it means
    neither shape has to be declared by the user.

    On fallback the record reader's line tallies are rolled back, so the report
    describes the pass that actually produced the events.
    """
    checkpoint = (report.total_lines, report.parsed_lines, report.bad_lines)
    produced = _ingest_structured(path, kind, base_date, report)
    if produced:
        return produced, kind

    structured_reason = report.skip_reasons.pop(path.name, None)
    if path.name in report.files_skipped:
        report.files_skipped.remove(path.name)
    report.total_lines, report.parsed_lines, report.bad_lines = checkpoint

    fallback = _ingest_text(path, "text", base_date, report=report,
                            vendor_hint=vendor_hint, cfg=cfg)
    if fallback:
        log.info("record read found nothing; line parsers used instead",
                 extra={"file": path.name, "declared": kind})
        return fallback, "text"

    # Neither route worked. The record reader's complaint names the columns,
    # which is the more useful of the two explanations.
    if structured_reason:
        report.skip_reasons.pop(path.name, None)
        if path.name in report.files_skipped:
            report.files_skipped.remove(path.name)
        report.skip(path.name, structured_reason)
    return None, kind


def _ingest_structured(path: Path, kind: str, base_date: datetime | None,
                       report: IngestionReport) -> list[CEMEvent] | None:
    """Record-oriented intake: CSV/TSV exports and JSON/JSONL traces.

    The vendor parsers are bypassed entirely — a record already *is* a set of
    named fields, and re-serialising it into vendor text so a regex could take
    it apart again would lose types and invent formatting.
    """
    reader = read_json_records if kind == "json" else read_csv_records
    mapping: dict[str, str] | None = None
    unmapped_reported = False

    out: list[CEMEvent] = []
    release_hints: list[str] = []

    for index, (record, raw) in enumerate(reader(path, opener=_open_text), start=1):
        report.total_lines += 1
        if mapping is None:
            mapping = map_columns(list(record))
            if not unmapped_reported and "timestamp" not in mapping.values():
                log.warning("no timestamp column recognised",
                            extra={"path": path.name,
                                   "columns": list(record)[:20]})
                unmapped_reported = True
        try:
            event = record_to_event(record, base_date=base_date,
                                    mapping=mapping, raw=raw)
        except Exception as exc:  # one bad row must not abort the file
            log.debug("record rejected", extra={"error": str(exc)})
            event = None
        if event is None:
            report.bad_lines += 1
            continue
        event.source_file = path.name
        event.line_number = index
        out.append(event)
        report.parsed_lines += 1
        release_hints.append(str(event.release))

    if not out:
        columns = ""
        try:
            for record, _ in reader(path, limit=1, opener=_open_text):
                columns = ", ".join(list(record)[:12])
                break
        except Exception:  # diagnostics only; never fail the run for a hint
            columns = ""
        report.skip(
            path.name,
            "no row had a usable timestamp, layer and message"
            + (f" (columns seen: {columns})" if columns else ""),
        )
        return None

    report.detections.append({
        "file": path.name, "kind": kind,
        "vendor": Vendor.GENERIC.value,
        "columns_mapped": mapping or {},
        "release_detected": detect_release(release_hints).value,
        "n_sampled_lines": len(out),
    })
    log.info("file ingested", extra={"file": path.name, "kind": kind,
                                     "records": report.total_lines,
                                     "parsed": len(out)})
    return out


# ---------------------------------------------------------------------------
# The public entry point
# ---------------------------------------------------------------------------


@dataclass
class IngestedLogs:
    """Everything one upload produced."""

    events: list[CEMEvent]
    sessions: list[UESession]
    report: IngestionReport
    release: Release
    upload_id: str = ""

    def events_for_ue(self, ue_id: str) -> list[CEMEvent]:
        return [e for e in self.events if e.ue_id == ue_id]

    def events_for_session(self, session: UESession) -> list[CEMEvent]:
        return [
            e for e in self.events
            if e.ue_id == session.ue_id
            and session.start_time <= e.timestamp <= session.end_time
        ]


#: What the upload accepts, quoted back to the user when nothing parsed.
SUPPORTED_INPUT = (
    "Supported input: .log/.txt/.csv/.json text logs, optionally packed as "
    ".zip, .7z, .tar/.tar.gz/.tar.bz2/.tar.xz, or compressed with "
    ".gz/.bz2/.xz."
)


def _no_events_message(report: IngestionReport) -> str:
    """Explain *why* nothing parsed, which is the useful half of the error.

    The two failure modes need different fixes and used to share one message:
    nothing was read at all (wrong container or file type), versus lines were
    read but no vendor dialect matched them (wrong parser or not gNodeB logs).
    """
    if report.total_lines and report.files_processed:
        return (
            f"Read {report.total_lines} lines from {report.files_processed} "
            "file(s), but none matched a known gNodeB log format. Pick the "
            "vendor explicitly instead of Auto-detect, or check that these are "
            "gNB/UE traces rather than KPI or config dumps — the supported "
            "vendor dialects are listed at /api/v1/capabilities."
        )

    detail = ""
    if report.skip_reasons:
        listed = "; ".join(f"{name} ({why})" for name, why
                           in list(report.skip_reasons.items())[:5])
        more = (f" and {len(report.skip_reasons) - 5} more"
                if len(report.skip_reasons) > 5 else "")
        detail = f" Nothing in the upload could be read — skipped {listed}{more}."

    return f"No parsable log lines were found.{detail} {SUPPORTED_INPUT}"


def ingest(paths: list[Path] | Path, vendor_hint: Vendor | None = None,
           release_hint: Release = Release.AUTO,
           upload_id: str = "") -> IngestedLogs:
    """Parse one or more log files or archives into the Common Event Model."""
    cfg = get_config()
    if isinstance(paths, Path):
        paths = [paths]

    workdir = cfg.paths.resolve("uploads") / (upload_id or "_scratch") / "_expanded"
    files = expand_archives(list(paths), workdir)

    report = IngestionReport()
    events: list[CEMEvent] = []
    vendors: set[str] = set()
    #: Release marker -> how many events carried it. Counted as strings and
    #: parsed once at the end, so a million-event upload does not pay for a
    #: release parse per event.
    release_counts: dict[str, int] = {}

    # Resolved once across the whole upload: a file with full dates supplies the
    # date for sibling files that log time-of-day only.
    inferred_date = infer_base_date(files)

    for path in files:
        reason = skip_reason(path)
        if reason:
            report.skip(path.name, reason)
            continue

        kind = content_kind(path)

        # Time-only logs need a date. Prefer one found in the upload itself;
        # fall back to the file's modification time only if nothing said.
        base_date = inferred_date or parse_ts(
            datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))

        try:
            if kind in ("csv", "json"):
                produced, kind = _ingest_records_then_text(
                    path, kind, base_date, report=report,
                    vendor_hint=vendor_hint, cfg=cfg)
            else:
                produced = _ingest_text(path, kind, base_date, report=report,
                                        vendor_hint=vendor_hint, cfg=cfg)
        except IngestionError:
            raise
        except (OSError, EOFError, UnicodeError) as exc:
            report.skip(path.name, f"unreadable: {exc}")
            continue

        if produced is None:      # the file was skipped, with a reason recorded
            continue

        for event in produced:
            vendors.add(str(event.vendor))
            marker = str(event.release)
            release_counts[marker] = release_counts.get(marker, 0) + 1
        events.extend(produced)
        report.files_processed += 1
        report.record_format(kind)

    if not events:
        raise IngestionError(_no_events_message(report))

    if report.bad_ratio > cfg.ingestion.max_bad_line_ratio:
        message = (f"{report.bad_ratio:.1%} of lines could not be parsed, above the "
                   f"{cfg.ingestion.max_bad_line_ratio:.0%} limit")
        if cfg.ingestion.strict:
            raise IngestionError(message)
        log.warning(message)

    events.sort(key=lambda e: e.timestamp)
    sessions = sessionise(events, cfg.ingestion.session_gap_seconds)

    # Release precedence: explicit request, then what the logs said, then default.
    voted = {marker: count for marker, count in release_counts.items()
             if parse_release(marker) is not Release.AUTO}
    if release_hint is not Release.AUTO:
        release = release_hint
    elif voted:
        release = parse_release(max(voted, key=lambda m: voted[m]))
    else:
        release = parse_release(cfg.default_release)

    report.n_events = len(events)
    report.n_sessions = len(sessions)
    report.n_ues = len({e.ue_id for e in events if e.ue_id})
    report.n_cells = len({e.cell_id for e in events if e.cell_id})
    report.release_detected = release.value
    report.vendors = sorted(vendors)
    report.layers_seen = sorted({str(e.layer) for e in events})
    report.time_span = {
        "from": events[0].timestamp.isoformat(),
        "to": events[-1].timestamp.isoformat(),
    }

    log.info("ingestion complete", extra=report.as_dict())
    return IngestedLogs(events=events, sessions=sessions, report=report,
                        release=release, upload_id=upload_id)
