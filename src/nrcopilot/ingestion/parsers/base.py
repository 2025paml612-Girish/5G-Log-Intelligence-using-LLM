"""Parser interface and shared field normalisation.

Every parser is *total*: it returns ``None`` for a line it cannot understand
rather than raising. One malformed line in a hundred thousand must not abort an
ingestion run — but silently discarding lines is equally wrong, because a
parser that quietly drops 40 % of a new vendor's format produces a model
trained on the 40 % it happened to understand. So rejects are counted, and the
ingestion gate acts on the ratio.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from nrcopilot.cem.model import CEMEvent, Direction, Layer, Severity, Vendor
from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.utils import parse_ts

#: Vendor severity spellings mapped onto the CEM vocabulary.
_SEVERITY_ALIASES: dict[str, Severity] = {
    "TRACE": Severity.INFO, "DEBUG": Severity.INFO, "INFO": Severity.INFO,
    "I": Severity.INFO, "D": Severity.INFO, "T": Severity.INFO,
    "NOTICE": Severity.LOW, "LOW": Severity.LOW,
    "WARN": Severity.MEDIUM, "WARNING": Severity.MEDIUM, "MINOR": Severity.MEDIUM,
    "W": Severity.MEDIUM, "MEDIUM": Severity.MEDIUM,
    "ERROR": Severity.HIGH, "ERR": Severity.HIGH, "MAJOR": Severity.HIGH,
    "E": Severity.HIGH, "HIGH": Severity.HIGH,
    "CRITICAL": Severity.CRITICAL, "CRIT": Severity.CRITICAL,
    "FATAL": Severity.CRITICAL, "C": Severity.CRITICAL, "F": Severity.CRITICAL,
}

#: Vendor layer spellings mapped onto the CEM stack.
_LAYER_ALIASES: dict[str, Layer] = {
    "RRC": Layer.RRC, "NR_RRC": Layer.RRC, "RRC_NR": Layer.RRC,
    "SDAP": Layer.SDAP,
    "PDCP": Layer.PDCP, "NR_PDCP": Layer.PDCP,
    "RLC": Layer.RLC, "NR_RLC": Layer.RLC,
    "MAC": Layer.MAC, "NR_MAC": Layer.MAC, "SCHED": Layer.MAC,
    "PHY": Layer.PHY, "NR_PHY": Layer.PHY, "L1": Layer.PHY,
    "NAS": Layer.NAS, "APP": Layer.APP, "GNB_APP": Layer.OAM,
    "OAM": Layer.OAM, "OM": Layer.OAM,
}

# ``0`` and ``1`` are deliberately absent. In a 5G log they are almost always
# numbers — ``harq_id=0``, ``nack=1``, ``preamble=0``, ``sn=1`` — and coercing
# them to booleans silently destroyed every zero-valued counter downstream,
# where the rules and feature extractor expect a number.
_TRUE = {"true", "yes", "on", "enabled"}
_FALSE = {"false", "no", "off", "disabled"}


def norm_severity(value: str | None) -> Severity:
    if not value:
        return Severity.INFO
    return _SEVERITY_ALIASES.get(str(value).strip().upper(), Severity.INFO)


def norm_layer(value: str | None) -> Layer | None:
    if not value:
        return None
    return _LAYER_ALIASES.get(str(value).strip().upper().replace("-", "_"))


def norm_direction(value: str | None) -> Direction:
    if not value:
        return Direction.NA
    text = str(value).strip().upper().rstrip(":")
    if text in ("DL", "DOWNLINK", "DOWN"):
        return Direction.DL
    if text in ("UL", "UPLINK", "UP"):
        return Direction.UL
    return Direction.NA


def coerce_value(raw: str) -> Any:
    """Turn a parameter string into the most specific type that fits."""
    text = raw.strip().strip('"').strip("'")
    if not text or text == "-":
        return None
    low = text.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    try:
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        if re.fullmatch(r"-?\d*\.\d+", text):
            return float(text)
    except ValueError:
        pass
    return text


def clean_id(value: str | None, *prefixes: str) -> str | None:
    """Strip vendor prefixes from an identifier: ``UE-12345`` → ``12345``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-":
        return None
    for prefix in prefixes:
        if text.upper().startswith(prefix.upper()):
            text = text[len(prefix):]
    return text.strip(":-") or None


def parse_kv(blob: str, sep: str = "=") -> dict[str, Any]:
    """Extract ``key=value`` (or ``key:value``) pairs from a free-text tail."""
    out: dict[str, Any] = {}
    pattern = re.compile(rf'([A-Za-z_][\w.]*)\s*{re.escape(sep)}\s*("[^"]*"|\'[^\']*\'|[^\s,;}}]+)')
    for key, value in pattern.findall(blob):
        coerced = coerce_value(value)
        if coerced is not None:
            out[key.strip().lower()] = coerced
    return out


class BaseParser(ABC):
    """One vendor dialect."""

    vendor: Vendor = Vendor.UNKNOWN
    #: Substrings whose presence in a sample suggests this dialect.
    signatures: tuple[str, ...] = ()

    def detect_score(self, sample_lines: list[str]) -> float:
        """How confidently this parser claims *sample_lines*, in ``[0, 1]``.

        Signature matching alone is unreliable — several dialects contain
        ``UE=``. The decisive test is how many lines this parser can actually
        parse, so the score is dominated by real parse success and only nudged
        by the signature hints.
        """
        if not sample_lines:
            return 0.0
        hits = sum(
            1 for line in sample_lines
            if any(sig in line for sig in self.signatures)
        ) / len(sample_lines) if self.signatures else 0.0

        parsed = 0
        for line in sample_lines:
            try:
                if self.parse(line, base_date=None) is not None:
                    parsed += 1
            except Exception:
                continue
        parse_rate = parsed / len(sample_lines)
        return 0.75 * parse_rate + 0.25 * hits

    @abstractmethod
    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        """Parse one line, or return ``None`` if it is not this dialect."""

    # -- helper shared by every concrete parser -------------------------

    def _build(self, *, ts: Any, layer: Any, message: str, severity: Any = None,
               direction: Any = None, ue: str | None = None, cell: str | None = None,
               gnb: str | None = None, params: dict[str, Any] | None = None,
               raw: str = "", base_date: datetime | None = None) -> CEMEvent | None:
        timestamp = parse_ts(ts, base_date)
        resolved_layer = norm_layer(layer)
        if timestamp is None or resolved_layer is None or not message:
            return None

        params = dict(params or {})
        # The release marker is a first-class field, not a parameter.
        release = Release.AUTO
        for key in ("rel", "release", "rel_version", "spec_release"):
            if key in params:
                release = parse_release(str(params.pop(key)))
                break

        return CEMEvent(
            timestamp=timestamp,
            layer=resolved_layer,
            direction=norm_direction(direction),
            message=str(message).strip(),
            ue_id=ue, cell_id=cell, gnb_id=gnb,
            severity=norm_severity(severity),
            parameters=params,
            raw_log=raw.strip(),
            vendor=self.vendor,
            release=release,
        )
