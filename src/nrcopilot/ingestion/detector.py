"""Vendor auto-detection.

The UI offers a vendor dropdown that defaults to "Auto Detect". This module is
what makes that default work.

Detection is by *parse success*, not by pattern matching alone. Several
dialects share tokens like ``UE=``, so signature hits are only a tiebreaker;
the decisive evidence is how many sample lines a parser can actually turn into
valid events. A parser that recognises the shape but produces nothing usable
scores near zero, which is the correct outcome.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from nrcopilot.cem.model import Vendor
from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.logging import get_logger
from nrcopilot.ingestion.parsers import ALL_PARSERS, BaseParser

log = get_logger(__name__)

#: Lines sampled from each file when guessing. Enough to be decisive, small
#: enough that detection stays cheap on a large upload.
SAMPLE_SIZE = 60


@dataclass
class DetectionResult:
    vendor: Vendor
    parser: BaseParser
    confidence: float
    release: Release
    scores: dict[str, float]
    n_sampled: int

    def as_dict(self) -> dict[str, object]:
        return {
            "vendor": self.vendor.value,
            "confidence": round(self.confidence, 4),
            "release_detected": self.release.value,
            "n_sampled_lines": self.n_sampled,
            "scores": {k: round(v, 4) for k, v in
                       sorted(self.scores.items(), key=lambda kv: -kv[1])},
        }


def sample_lines(path: Path, limit: int = SAMPLE_SIZE) -> list[str]:
    """Read up to *limit* non-blank lines, transparently handling gzip."""
    import gzip

    opener = gzip.open if path.suffix == ".gz" else open
    out: list[str] = []
    try:
        with opener(path, "rt", encoding="utf-8", errors="replace") as fh:  # type: ignore[operator]
            for line in fh:
                text = line.strip()
                if text:
                    out.append(text)
                if len(out) >= limit:
                    break
    except OSError as exc:
        log.warning("could not sample file", extra={"path": str(path), "error": str(exc)})
    return out


def detect_release(lines: list[str]) -> Release:
    """Infer the 3GPP release from explicit markers in the log text.

    Release-aware retrieval only helps if the release is known, and the most
    reliable source is the log itself. When the logs say nothing, the caller
    falls back to the UI selection or the configured default.
    """
    import re

    counts: dict[Release, int] = {}
    pattern = re.compile(
        r"\b(?:rel|release|REL|RELEASE)[-_=:\s]*(\d{2})\b|\bRel-(\d{2})\b", re.IGNORECASE)
    for line in lines:
        for a, b in pattern.findall(line):
            release = parse_release(a or b)
            if release is not Release.AUTO:
                counts[release] = counts.get(release, 0) + 1
    if not counts:
        return Release.AUTO
    return max(counts.items(), key=lambda kv: kv[1])[0]


def detect(paths: list[Path] | Path, hint: Vendor | None = None) -> DetectionResult:
    """Pick the parser that best explains the supplied files."""
    if isinstance(paths, Path):
        paths = [paths]

    lines: list[str] = []
    for path in paths[:6]:
        lines.extend(sample_lines(path))
    return detect_from_lines(lines, hint=hint)


def detect_from_lines(lines: list[str], hint: Vendor | None = None) -> DetectionResult:
    """Detect from lines already in hand.

    Text recovered from a binary trace never existed as a readable file, so it
    cannot be sampled from disk — but it still needs a parser chosen for it.
    Keeping the decision here means binary and text intake share one detector
    rather than growing a second, divergent copy.
    """
    if not lines:
        return DetectionResult(Vendor.UNKNOWN, ALL_PARSERS[-1], 0.0,
                               Release.AUTO, {}, 0)

    if hint is not None and hint is not Vendor.UNKNOWN:
        from nrcopilot.ingestion.parsers import PARSER_BY_VENDOR

        parser = PARSER_BY_VENDOR[hint]
        score = parser.detect_score(lines)
        log.info("vendor forced by caller",
                 extra={"vendor": hint.value, "score": round(score, 3)})
        return DetectionResult(hint, parser, score, detect_release(lines),
                               {hint.value: score}, len(lines))

    scores = {p.vendor.value: p.detect_score(lines) for p in ALL_PARSERS}
    best = max(ALL_PARSERS, key=lambda p: scores[p.vendor.value])
    confidence = scores[best.vendor.value]

    # A weak best score means nothing really fits; say so rather than pretending.
    vendor = best.vendor if confidence >= 0.35 else Vendor.UNKNOWN
    release = detect_release(lines)

    log.info("vendor detected", extra={"vendor": vendor.value,
                                       "confidence": round(confidence, 3),
                                       "release": release.value})
    return DetectionResult(vendor, best, confidence, release, scores, len(lines))
