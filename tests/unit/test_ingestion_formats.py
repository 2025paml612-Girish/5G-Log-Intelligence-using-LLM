"""Format intake: text, CSV, JSON and binary.

Each of these was nominally accepted by the suffix whitelist and then handed to
a line parser that could not read it, so the whole upload failed with "no
parsable log lines were found". The assertions below are about the *route* each
file takes and the fields that survive the trip into the Common Event Model.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from nrcopilot.cem.model import Direction, Layer, Severity
from nrcopilot.ingestion.binary import extract_text, identify_magic, looks_binary
from nrcopilot.ingestion.loader import IngestionError, content_kind, ingest
from nrcopilot.ingestion.parsers.base import coerce_value
from nrcopilot.ingestion.structured import map_columns, record_to_event

# ---------------------------------------------------------------------------
# Plain text
# ---------------------------------------------------------------------------


CONSOLE_LOG = """\
2026-04-14 10:21:33.124 INFO  RRC  UE 4711 cell 3 RRCSetupRequest received
2026-04-14 10:21:33.180 INFO  RRC  UE 4711 cell 3 RRCSetup sent
2026-04-14 10:21:33.402 WARN  MAC  UE 4711 HARQ NACK burst harq_id=2 nack=3
2026-04-14 10:21:34.001 ERROR RLC  UE 4711 MaxRetxThreshold reached sn=41
"""


def test_plain_console_log_without_msg_key_is_parsed(tmp_path: Path) -> None:
    """The common case: an operator's own console output, no ``msg=`` anywhere.

    Requiring ``msg=`` rejected every line of this shape, which is most of what
    an engineer actually has on disk.
    """
    path = tmp_path / "gnb_console.txt"
    path.write_text(CONSOLE_LOG, encoding="utf-8")

    assert content_kind(path) == "text"
    result = ingest([path], upload_id="test-console")

    assert len(result.events) == 4
    assert result.report.bad_lines == 0
    assert {e.layer for e in result.events} == {Layer.RRC, Layer.MAC, Layer.RLC}
    assert all(e.ue_id == "4711" for e in result.events)

    worst = max(result.events, key=lambda e: Severity(e.severity).rank)
    assert Severity(worst.severity) is Severity.HIGH
    assert "MaxRetx" in worst.message


def test_message_is_bounded_so_it_stays_a_grouping_key(tmp_path: Path) -> None:
    path = tmp_path / "long.log"
    path.write_text(
        "2026-04-14 10:21:33.124 INFO RRC " + "detail " * 80 + "\n",
        encoding="utf-8")
    result = ingest([path], upload_id="test-long")
    assert len(result.events[0].message) <= 120


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def _write_csv(path: Path) -> None:
    path.write_text(
        "# exported 2026-04-14\n"
        "Time;Level;Protocol;NE Name;Cell Id;UE Id;Link;Event;SINR;MCS;Release\n"
        "2026-04-14 10:20:10.000;WARNING;MAC;gnb-01;CELL-3;UE-5001;DL;"
        "HARQ_NACK;2.5;9;Rel-16\n"
        "2026-04-14 10:20:11.000;ERROR;RLC;gnb-01;CELL-3;UE-5001;UL;"
        "RLC_MAX_RETX;1.1;4;Rel-16\n",
        encoding="utf-8")


def test_csv_export_with_vendor_column_names(tmp_path: Path) -> None:
    path = tmp_path / "kpi_export.csv"
    _write_csv(path)

    assert content_kind(path) == "csv"
    result = ingest([path], upload_id="test-csv")

    assert len(result.events) == 2
    first = result.events[0]
    assert Layer(first.layer) is Layer.MAC
    assert Severity(first.severity) is Severity.MEDIUM
    assert first.ue_id == "5001"        # "UE-5001" — the prefix is stripped
    assert first.cell_id == "3"
    assert first.gnb_id == "gnb-01"
    assert Direction(first.direction) is Direction.DL
    assert first.message == "HARQ_NACK"
    # Unrecognised columns are kept rather than dropped.
    assert first.parameters["sinr"] == 2.5
    assert first.parameters["mcs"] == 9
    assert result.report.release_detected == "Rel-16"


def test_csv_banner_lines_are_not_mistaken_for_the_header(tmp_path: Path) -> None:
    path = tmp_path / "banner.csv"
    _write_csv(path)
    result = ingest([path], upload_id="test-banner")
    assert not any("exported" in str(e.parameters) for e in result.events)


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_csv_delimiter_is_sniffed(tmp_path: Path, delimiter: str) -> None:
    path = tmp_path / f"d{ord(delimiter)}.csv"
    header = delimiter.join(["timestamp", "layer", "ue_id", "message"])
    row = delimiter.join(["2026-04-14T10:00:00Z", "PDCP", "42", "PDCP_SDU_DISCARD"])
    path.write_text(f"{header}\n{row}\n", encoding="utf-8")

    result = ingest([path], upload_id=f"test-delim-{ord(delimiter)}")
    assert result.events[0].message == "PDCP_SDU_DISCARD"
    assert result.events[0].ue_id == "42"


def test_column_aliases_are_spelling_insensitive() -> None:
    mapped = map_columns(["UE Id", "cell-id", "Time Stamp", "PROTOCOL", "msg"])
    assert mapped["UE Id"] == "ue_id"
    assert mapped["cell-id"] == "cell_id"
    assert mapped["PROTOCOL"] == "layer"
    assert mapped["msg"] == "message"


def test_csv_holding_vendor_log_text_still_goes_to_the_line_parsers(
        tmp_path: Path) -> None:
    """A ``.csv`` is not automatically a table — Ericsson lines contain commas."""
    path = tmp_path / "actually_text.csv"
    path.write_text(
        "2026-04-14T10:21:33.124Z | INFO | [RRC] | gnb-01 | CELL-3 | UE-4711 | "
        "DL | RRC_SETUP | REL=16 | cause=mo_data\n", encoding="utf-8")
    result = ingest([path], upload_id="test-csv-text")
    assert result.events
    # It was read as a table first, found nothing, and fell back.
    assert result.report.formats == {"text": 1}


def test_csv_without_usable_columns_says_which_columns_it_saw(
        tmp_path: Path) -> None:
    path = tmp_path / "counters.csv"
    path.write_text("counter_name,value\npmRrcConnEstabAtt,4711\n", encoding="utf-8")
    with pytest.raises(IngestionError) as exc:
        ingest([path], upload_id="test-csv-bad")
    assert "counter_name" in str(exc.value)


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def test_jsonl_trace_with_nested_parameters(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text("\n".join(json.dumps({
        "timestamp": f"2026-04-14T10:30:{i:02d}.500Z",
        "layer": "PDCP", "severity": "error", "ueId": 6001,
        "cellId": "CELL-2", "direction": "UL",
        "message": "PDCP_REORDER_TIMEOUT",
        "radio": {"sinr": 1.2, "rsrp": -108},
        "release": "Rel-16",
    }) for i in range(5)), encoding="utf-8")

    assert content_kind(path) == "json"
    result = ingest([path], upload_id="test-jsonl")

    assert len(result.events) == 5
    event = result.events[0]
    assert event.ue_id == "6001"            # an int in JSON, a string in the CEM
    assert event.parameters["radio.sinr"] == 1.2
    assert event.parameters["radio.rsrp"] == -108


def test_json_array_wrapped_in_an_object(tmp_path: Path) -> None:
    """A single-line document is valid JSONL *and* a wrapper — unwrap it."""
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"meta": {"src": "cu"}, "events": [
        {"time": "2026-04-14T10:35:00Z", "protocol": "RRC", "level": "INFO",
         "ue": 7001, "cell": 2, "event": "RRC_RECONFIGURATION"},
    ]}), encoding="utf-8")

    result = ingest([path], upload_id="test-json-wrapped")
    assert len(result.events) == 1
    assert result.events[0].message == "RRC_RECONFIGURATION"
    assert result.events[0].ue_id == "7001"


def test_bare_json_array(tmp_path: Path) -> None:
    path = tmp_path / "arr.json"
    path.write_text(json.dumps([
        {"ts": "2026-04-14T10:36:00Z", "layer": "MAC", "msg": "UL_GRANT"},
    ]), encoding="utf-8")
    assert ingest([path], upload_id="test-json-array").events


def test_record_without_the_irreducible_minimum_is_rejected() -> None:
    """No timestamp, layer or message means it is not an event, not a guess."""
    assert record_to_event({"ue": 1, "sinr": 3.0}) is None
    assert record_to_event({"timestamp": "2026-04-14T10:00:00Z", "ue": 1}) is None


# ---------------------------------------------------------------------------
# Binary
# ---------------------------------------------------------------------------


def _framed_binary(path: Path, n: int = 10) -> None:
    """Records of ``magic | length | ASCII log line | padding``."""
    blocks = []
    for i in range(n):
        line = (f"2026-04-14 10:40:{i:02d}.000 INFO PHY UE 8001 "
                f"PRACH_PREAMBLE_DETECTED preamble={i} sinr=3").encode()
        blocks.append(struct.pack("<II", 0xA5A5A5A5, len(line)) + line + b"\x00\x01\x02")
    path.write_bytes(b"".join(blocks))


def test_binary_trace_yields_events_from_embedded_text(tmp_path: Path) -> None:
    path = tmp_path / "ue_trace.bin"
    _framed_binary(path)

    assert looks_binary(path)
    assert content_kind(path) == "binary"

    result = ingest([path], upload_id="test-bin")
    assert len(result.events) == 10
    assert Layer(result.events[0].layer) is Layer.PHY
    assert result.events[0].ue_id == "8001"

    recovery = result.report.binary_recovery[path.name]
    assert recovery["encoding"] == "ascii"
    assert recovery["lines_recovered"] == 10


def test_utf16_binary_trace_is_recovered(tmp_path: Path) -> None:
    """Windows-hosted element managers write UTF-16LE."""
    path = tmp_path / "oam.bin"
    text = "\n".join(
        f"2026-04-14 10:45:{i:02d}.000 WARN OAM UE 9001 CELL_UNLOCK_FAILED"
        for i in range(4))
    path.write_bytes(b"\x00\x01" + text.encode("utf-16-le") + b"\x00\x02")

    extraction = extract_text(path)
    assert extraction.recovered
    assert extraction.encoding == "utf-16le"


def test_opaque_binary_is_diagnosed_not_just_rejected(tmp_path: Path) -> None:
    path = tmp_path / "opaque.bin"
    path.write_bytes(bytes((i * 7 + 3) % 32 for i in range(4096)))

    with pytest.raises(IngestionError) as exc:
        ingest([path], upload_id="test-opaque")
    message = str(exc.value)
    assert "opaque.bin" in message
    # The diagnosis must carry evidence the format can be identified from.
    assert "printable" in message and "starting with" in message


def test_a_misnamed_archive_is_named_as_one(tmp_path: Path) -> None:
    assert "zip" in identify_magic(b"PK\x03\x04rest").lower()
    assert "gzip" in identify_magic(b"\x1f\x8b\x08").lower()

    path = tmp_path / "trace.bin"
    path.write_bytes(b"SQLite format 3\x00" + bytes(512))
    with pytest.raises(IngestionError) as exc:
        ingest([path], upload_id="test-magic")
    assert "SQLite" in str(exc.value)


# ---------------------------------------------------------------------------
# Field coercion
# ---------------------------------------------------------------------------


def test_zero_and_one_stay_numbers() -> None:
    """``harq_id=0`` is a HARQ process, not ``False``.

    Coercing them to booleans silently destroyed every zero-valued counter
    before it reached the rules and the feature extractor.
    """
    assert coerce_value("0") == 0
    assert coerce_value("1") == 1
    assert coerce_value("true") is True
    assert coerce_value("off") is False
