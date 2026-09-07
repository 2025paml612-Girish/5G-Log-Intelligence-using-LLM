"""CSV and JSON log intake.

The vendor parsers in :mod:`nrcopilot.ingestion.parsers` are line-oriented:
they read one line of vendor text and produce one event. That is the right
shape for ``.log``/``.txt``, and the wrong shape for the two other things
operators routinely hand a troubleshooting tool:

* **KPI and counter exports** — a ``.csv``/``.tsv`` with a header row, where the
  column names differ from vendor to vendor and from release to release.
* **Structured traces** — ``.json``/``.jsonl``, either one object per line, a
  top-level array, or an object wrapping a list under some key.

Both were nominally "supported" — the suffixes were accepted — but each row was
handed to a text parser that had no idea what a header row was, so every line
was counted as bad and the upload failed with "no parsable log lines".

The design here is deliberately *alias-driven* rather than schema-driven. A
fixed schema would reject the next vendor's export, which is exactly the
failure mode this module exists to remove: an unrecognised column name lands in
``parameters`` rather than rejecting the row, so a partially-understood export
still yields usable events.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from nrcopilot.cem.model import CEMEvent, Vendor
from nrcopilot.cem.releases import Release, parse_release
from nrcopilot.common.logging import get_logger
from nrcopilot.common.utils import parse_ts
from nrcopilot.ingestion.parsers.base import (
    clean_id,
    coerce_value,
    norm_direction,
    norm_layer,
    norm_severity,
)

log = get_logger(__name__)

#: CEM field -> the column names and JSON keys seen in the wild that mean it.
#: Matching is case-insensitive and ignores ``_``, ``-``, spaces and dots, so
#: ``UE Id``, ``ue_id``, ``ue-id`` and ``ueID`` are one alias, not four.
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "timestamp": ("timestamp", "time", "ts", "datetime", "date time", "eventtime",
                  "event time", "logtime", "occurredat", "collectiontime",
                  "periodstart", "starttime", "t"),
    "layer": ("layer", "protocol", "proto", "module", "component", "subsystem",
              "stack", "entity", "logger"),
    "message": ("message", "msg", "event", "eventname", "eventtype", "text",
                "description", "procedure", "cause", "info", "log", "detail"),
    "severity": ("severity", "level", "loglevel", "sev", "priority", "alarmlevel"),
    "direction": ("direction", "dir", "linkdirection", "link"),
    "ue_id": ("ueid", "ue", "rnti", "crnti", "cRNTI", "ueindex", "ueref",
              "imsi", "supi", "subscriberid", "uecontextid"),
    "cell_id": ("cellid", "cell", "nci", "nrcellid", "nrcelldu", "pci",
                "servingcell", "cellidentity", "cellname"),
    "gnb_id": ("gnbid", "gnb", "nodeb", "enodeb", "ne", "nename", "node",
               "nodename", "bts", "site", "du", "duid"),
    "release": ("release", "rel", "specrelease", "relversion", "3gpprelease"),
    "vendor": ("vendor", "manufacturer", "oem"),
}

#: Keys that carry an identity but must not also be copied into parameters.
_PROMOTED = set(FIELD_ALIASES)

#: A JSON document may wrap its records under one of these keys.
_RECORD_CONTAINERS = ("events", "records", "logs", "entries", "rows", "data",
                      "items", "messages", "results", "trace")

#: Delimiters ``csv.Sniffer`` is asked to choose between. Pipe is included
#: because several KPI exporters use it to avoid quoting commas in cause codes.
_DELIMITERS = ",;\t|"


def _canon(name: str) -> str:
    """Normalise a column name so alias matching is spelling-insensitive."""
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


#: Precomputed reverse index: canonical spelling -> CEM field.
_ALIAS_INDEX: dict[str, str] = {
    _canon(alias): field
    for field, aliases in FIELD_ALIASES.items()
    for alias in aliases
}


def map_columns(names: list[str]) -> dict[str, str]:
    """Map source column names onto CEM fields.

    Returns ``{source_name: cem_field}`` for the columns that were recognised.
    A column may only claim a field once — the first spelling wins, so a file
    with both ``time`` and ``timestamp`` does not have its timestamp
    overwritten by whichever happened to be read last.
    """
    taken: set[str] = set()
    out: dict[str, str] = {}
    for name in names:
        field = _ALIAS_INDEX.get(_canon(name))
        if field and field not in taken:
            out[name] = field
            taken.add(field)
    return out


def _flatten(value: Any, prefix: str = "", depth: int = 0) -> dict[str, Any]:
    """Flatten nested JSON into dotted keys, so ``parameters`` stays flat.

    Downstream (rules, features, ML) reads ``event.parameters["sinr"]`` as a
    scalar. A nested ``{"radio": {"sinr": 3.1}}`` becomes ``radio.sinr``, which
    keeps that contract without discarding the structure the vendor sent.
    """
    if depth > 4:
        return {prefix: json.dumps(value)[:200]} if prefix else {}
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            out.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key),
                                depth + 1))
        return out
    if isinstance(value, list):
        if all(not isinstance(v, (dict, list)) for v in value):
            return {prefix: ", ".join(str(v) for v in value[:20])} if prefix else {}
        out = {}
        for i, item in enumerate(value[:10]):
            out.update(_flatten(item, f"{prefix}[{i}]" if prefix else str(i),
                                depth + 1))
        return out
    return {prefix: value} if prefix else {}


def record_to_event(
    record: dict[str, Any],
    *,
    base_date: datetime | None = None,
    mapping: dict[str, str] | None = None,
    raw: str = "",
    vendor: Vendor = Vendor.GENERIC,
) -> CEMEvent | None:
    """Turn one CSV row or JSON object into a CEM event, or ``None``.

    ``None`` means the row lacked the irreducible minimum — a usable timestamp,
    a recognisable layer and a message. Those three are what every downstream
    module assumes exists; a row without them is not an event, and inventing
    values for it would put fabricated data into the evidence chain.
    """
    flat = _flatten(record)
    mapping = mapping or map_columns(list(flat))

    fields: dict[str, Any] = {}
    params: dict[str, Any] = {}
    for key, value in flat.items():
        target = mapping.get(key) or _ALIAS_INDEX.get(_canon(key))
        if target and target not in fields:
            fields[target] = value
        elif value is not None and value != "":
            params[str(key).strip().lower()] = (
                coerce_value(value) if isinstance(value, str) else value)

    timestamp = parse_ts(fields.get("timestamp"), base_date)
    layer = norm_layer(fields.get("layer"))
    if layer is None:
        # A KPI export often names the layer only in the metric column
        # ("mac.harq_retx"), so fall back to the message and column names.
        for candidate in (fields.get("message"), " ".join(map(str, flat))):
            layer = norm_layer_from_text(str(candidate or ""))
            if layer is not None:
                break

    message = fields.get("message")
    if message is None or str(message).strip() == "":
        return None
    if timestamp is None or layer is None:
        return None

    release = Release.AUTO
    if fields.get("release"):
        release = parse_release(str(fields["release"]))

    resolved_vendor = vendor
    if fields.get("vendor"):
        try:
            resolved_vendor = Vendor(str(fields["vendor"]).strip().lower())
        except ValueError:
            params["vendor_reported"] = fields["vendor"]

    return CEMEvent(
        timestamp=timestamp,
        layer=layer,
        direction=norm_direction(str(fields.get("direction") or "")),
        message=str(message).strip(),
        ue_id=clean_id(_as_id(fields.get("ue_id")), "UE-", "UE:", "UE"),
        cell_id=clean_id(_as_id(fields.get("cell_id")), "CELL-", "CELL:", "CELL"),
        gnb_id=clean_id(_as_id(fields.get("gnb_id"))),
        severity=norm_severity(str(fields.get("severity") or "")),
        parameters=params,
        raw_log=raw.strip()[:2000],
        vendor=resolved_vendor,
        release=release,
    )


def _as_id(value: Any) -> str | None:
    """Identifiers arrive as ints in JSON and strings in CSV; normalise."""
    if value is None or value == "":
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


#: Layer tokens as they appear inside metric names and free text.
_LAYER_TOKENS = ("RRC", "SDAP", "PDCP", "RLC", "MAC", "PHY", "NAS", "OAM")


def norm_layer_from_text(text: str):
    """Find a layer token in free text — used when there is no layer column."""
    upper = text.upper()
    for token in _LAYER_TOKENS:
        if token in upper:
            return norm_layer(token)
    return None


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def sniff_dialect(sample: str) -> csv.Dialect | type[csv.Dialect]:
    """Choose the delimiter, falling back to comma rather than raising.

    ``csv.Sniffer`` raises on a single-column file, which is a legitimate log
    export, so its failure must not become the user's error.
    """
    try:
        return csv.Sniffer().sniff(sample, delimiters=_DELIMITERS)
    except csv.Error:
        counts = {d: sample.count(d) for d in _DELIMITERS}
        best = max(counts, key=lambda d: counts[d])

        class _Guessed(csv.excel):
            delimiter = best if counts[best] else ","

        return _Guessed


def read_csv_records(path: Path, limit: int = 2_000_000,
                     opener=None) -> Iterator[tuple[dict[str, Any], str]]:
    """Yield ``(record, raw_line)`` for each data row of a CSV/TSV export.

    Comment and banner lines before the header — common in vendor exports,
    which prepend ``# generated 2026-04-14`` — are skipped rather than treated
    as the header row.
    """
    opener = opener or (lambda p: p.open("rt", encoding="utf-8", errors="replace"))
    with opener(path) as fh:
        head = fh.read(8192)
        fh.seek(0)
        dialect = sniff_dialect(head)

        rows = csv.reader(_skip_preamble(fh), dialect=dialect)
        try:
            header = next(rows)
        except StopIteration:
            return
        header = [h.strip().lstrip("﻿") for h in header]
        if not any(header):
            return

        delimiter = getattr(dialect, "delimiter", ",")
        for i, row in enumerate(rows):
            if i >= limit:
                log.warning("csv row limit reached", extra={"path": path.name})
                break
            if not any(cell.strip() for cell in row):
                continue
            record = {header[j] if j < len(header) else f"col{j}": cell
                      for j, cell in enumerate(row)}
            yield record, delimiter.join(row)


def _skip_preamble(fh) -> Iterator[str]:
    """Drop leading blank and ``#``-commented banner lines."""
    started = False
    for line in fh:
        if not started:
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "//", ";;")):
                continue
            started = True
        yield line


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def read_json_records(path: Path, limit: int = 2_000_000,
                      opener=None) -> Iterator[tuple[dict[str, Any], str]]:
    """Yield ``(record, raw_text)`` from JSONL, a JSON array, or a wrapper object.

    JSON Lines is tried first and per-line, so a 2 GB trace never has to be
    held in memory; only if the first line is not itself an object does the
    whole document get loaded and unwrapped.
    """
    opener = opener or (lambda p: p.open("rt", encoding="utf-8", errors="replace"))

    with opener(path) as fh:
        first = fh.readline()
        second = fh.readline()
        fh.seek(0)
        # A whole document pretty-printed onto one line is a valid JSON object
        # *and* a valid JSONL first line. It is only JSONL if more records
        # follow it, or if it does not wrap a list of records itself.
        is_jsonl = _is_json_object_line(first) and (
            bool(second.strip()) or not _wraps_records(first))
        if is_jsonl:
            for i, line in enumerate(fh):
                if i >= limit:
                    log.warning("json line limit reached", extra={"path": path.name})
                    break
                text = line.strip().rstrip(",")
                if not text or text in ("[", "]"):
                    continue
                try:
                    record = json.loads(text)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record, text
            return

        try:
            document = json.load(fh)
        except ValueError as exc:
            log.warning("file is not valid JSON",
                        extra={"path": path.name, "error": str(exc)})
            return

    for record in _unwrap(document):
        yield record, json.dumps(record)[:2000]


def _is_json_object_line(line: str) -> bool:
    text = line.strip().rstrip(",")
    if not (text.startswith("{") and text.endswith("}")):
        return False
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


def _wraps_records(text: str) -> bool:
    """True when this object is a container around a list of records."""
    try:
        document = json.loads(text.strip().rstrip(","))
    except ValueError:
        return False
    if not isinstance(document, dict):
        return False
    return any(
        isinstance(value, list) and any(isinstance(v, dict) for v in value)
        for value in document.values()
    )


def _unwrap(document: Any) -> list[dict[str, Any]]:
    """Find the list of records inside a parsed JSON document."""
    if isinstance(document, list):
        return [item for item in document if isinstance(item, dict)]
    if isinstance(document, dict):
        for key in _RECORD_CONTAINERS:
            value = document.get(key)
            if isinstance(value, list) and any(isinstance(v, dict) for v in value):
                return [v for v in value if isinstance(v, dict)]
        # A single-event document is still an event.
        for value in document.values():
            if isinstance(value, list) and value and all(
                    isinstance(v, dict) for v in value):
                return value
        return [document]
    return []
