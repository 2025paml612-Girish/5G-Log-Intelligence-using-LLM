"""Log ingestion: archives in, sessionised Common Event Model out.

Handles the four things that make real log intake awkward:

* **Archives.** ``.zip`` and ``.gz`` are unpacked in place, with a guard
  against path traversal in malicious archive entries.
* **Mixed dialects.** Detection runs per file, so an upload containing an
  Ericsson RRC trace beside an OAI PHY trace works.
* **Lossy input.** Unparseable lines are counted, not fatal, and the bad-line
  ratio is reported so the caller can judge whether to trust the result.
* **Sessionisation.** Events are grouped into per-UE sessions using a time gap,
  because "why did UE 12345 fail" needs a bounded unit to answer about.
"""

from __future__ import annotations

import gzip
import re
import shutil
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
from nrcopilot.ingestion.detector import DetectionResult, detect

log = get_logger(__name__)

LOG_SUFFIXES = {".log", ".txt", ".csv", ".json", ".jsonl", ".trace", ".out", ""}
ARCHIVE_SUFFIXES = {".zip", ".gz", ".tgz"}


@dataclass
class IngestionReport:
    """What happened during one ingestion run."""

    total_lines: int = 0
    parsed_lines: int = 0
    bad_lines: int = 0
    files_processed: int = 0
    files_skipped: list[str] = field(default_factory=list)
    detections: list[dict[str, Any]] = field(default_factory=list)
    n_events: int = 0
    n_sessions: int = 0
    n_ues: int = 0
    n_cells: int = 0
    release_detected: str = Release.AUTO.value
    vendors: list[str] = field(default_factory=list)
    layers_seen: list[str] = field(default_factory=list)
    time_span: dict[str, str] = field(default_factory=dict)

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


def _safe_extract_zip(archive: Path, dest: Path) -> list[Path]:
    """Extract a zip, refusing entries that escape *dest*.

    A crafted archive can contain ``../../etc/passwd``; resolving each member
    against the destination and rejecting anything outside it is the standard
    defence, and it costs nothing.
    """
    out: list[Path] = []
    dest = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            target = (dest / member.filename).resolve()
            if not str(target).startswith(str(dest)):
                log.warning("refusing archive entry outside destination",
                            extra={"entry": member.filename})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    return out


def expand_archives(paths: list[Path], workdir: Path) -> list[Path]:
    """Recursively unpack archives, returning every plain file found."""
    workdir.mkdir(parents=True, exist_ok=True)
    resolved: list[Path] = []
    for path in paths:
        if path.is_dir():
            resolved.extend(expand_archives(sorted(path.rglob("*")), workdir))
            continue
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".zip":
            extracted = _safe_extract_zip(path, workdir / f"{path.stem}_unzipped")
            resolved.extend(expand_archives(extracted, workdir))
        elif suffix in (".gz", ".tgz") and not path.name.endswith(".log.gz"):
            # A .log.gz is read directly by the reader; other gzips are unpacked.
            target = workdir / path.stem
            with gzip.open(path, "rb") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            resolved.append(target)
        else:
            resolved.append(path)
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
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as fh:  # type: ignore[operator]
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
        except OSError:
            continue

    if not votes:
        return None
    year, month, day = votes.most_common(1)[0][0]
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _read_lines(path: Path, limit: int) -> list[str]:
    opener = gzip.open if path.suffix == ".gz" else open
    out: list[str] = []
    with opener(path, "rt", encoding="utf-8", errors="replace") as fh:  # type: ignore[operator]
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
    releases: list[Release] = []

    # Resolved once across the whole upload: a file with full dates supplies the
    # date for sibling files that log time-of-day only.
    inferred_date = infer_base_date(files)

    for path in files:
        if path.suffix.lower() not in LOG_SUFFIXES | {".gz"}:
            report.files_skipped.append(path.name)
            continue

        lines = _read_lines(path, cfg.ingestion.max_lines_per_file)
        if not lines:
            report.files_skipped.append(path.name)
            continue

        detection: DetectionResult = detect([path], hint=vendor_hint)
        report.detections.append({"file": path.name, **detection.as_dict()})
        vendors.add(detection.vendor.value)
        if detection.release is not Release.AUTO:
            releases.append(detection.release)

        # Time-only logs need a date. Prefer one found in the upload itself;
        # fall back to the file's modification time only if nothing said.
        base_date = inferred_date or parse_ts(
            datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))

        parsed_here = 0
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
            events.append(event)
            report.parsed_lines += 1
            parsed_here += 1

        report.files_processed += 1
        log.info("file ingested", extra={"file": path.name, "lines": len(lines),
                                         "parsed": parsed_here,
                                         "vendor": detection.vendor.value})

    if not events:
        raise IngestionError(
            "No parsable log lines were found. Check that the upload contains "
            "gNodeB logs in a supported format (.log/.txt/.csv/.json/.zip/.gz)."
        )

    if report.bad_ratio > cfg.ingestion.max_bad_line_ratio:
        message = (f"{report.bad_ratio:.1%} of lines could not be parsed, above the "
                   f"{cfg.ingestion.max_bad_line_ratio:.0%} limit")
        if cfg.ingestion.strict:
            raise IngestionError(message)
        log.warning(message)

    events.sort(key=lambda e: e.timestamp)
    sessions = sessionise(events, cfg.ingestion.session_gap_seconds)

    # Release precedence: explicit request, then what the logs said, then default.
    if release_hint is not Release.AUTO:
        release = release_hint
    elif releases:
        release = max(set(releases), key=releases.count)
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
