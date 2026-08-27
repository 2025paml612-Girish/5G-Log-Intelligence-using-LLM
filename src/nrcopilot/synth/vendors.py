"""Vendor log dialects.

Six deliberately different text formats. They exist so the ingestion module has
a genuine normalisation problem to solve rather than a cosmetic one: the
delimiters differ, the field names differ, the timestamp precision differs, and
some dialects put the layer in a bracket while others put it in a column.

Each writer here has a matching parser in ``nrcopilot.ingestion.parsers``. The
pair is the contract: whatever a writer emits, its parser must recover into an
identical :class:`~nrcopilot.cem.model.CEMEvent`. A round-trip test asserts
exactly that for every vendor, which is what keeps the two halves honest.
"""

from __future__ import annotations

from typing import Callable

from nrcopilot.cem.model import CEMEvent, Layer, Vendor
from nrcopilot.cem.releases import Release


def _kv(params: dict, sep: str = "=", join: str = " ") -> str:
    """Render parameters as key=value pairs, skipping empties."""
    parts = []
    for key, value in params.items():
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append(f"{key}{sep}{value}")
    return join.join(parts)


# ---------------------------------------------------------------------------
# Ericsson-flavoured: pipe-delimited with bracketed layer
# ---------------------------------------------------------------------------

def write_ericsson(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    return (
        f"{ts} | {e.severity} | [{e.layer}] | {e.gnb_id or '-'} | CELL-{e.cell_id or '-'} | "
        f"UE-{e.ue_id or '-'} | {e.direction} | {e.message} | "
        f"REL={release.value} | {_kv(e.parameters)}"
    )


# ---------------------------------------------------------------------------
# Nokia-flavoured: fixed prefix, colon-separated params
# ---------------------------------------------------------------------------

def write_nokia(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%d/%m/%Y %H:%M:%S.%f")[:-3]
    return (
        f"{ts} {e.severity:<8} {e.layer:<5} nodeb={e.gnb_id or '-'} "
        f"cellId={e.cell_id or '-'} ueId={e.ue_id or '-'} dir={e.direction} "
        f"event=\"{e.message}\" rel={release.value} {_kv(e.parameters, sep=':')}"
    )


# ---------------------------------------------------------------------------
# Samsung-flavoured: bracketed everything
# ---------------------------------------------------------------------------

def write_samsung(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%H:%M:%S.%f")[:-3]
    return (
        f"[{ts}][{e.severity}][{e.layer}][{e.gnb_id or '-'}][CELL:{e.cell_id or '-'}]"
        f"[UE:{e.ue_id or '-'}][{e.direction}][{release.value}] {e.message} "
        f"{{{_kv(e.parameters, sep='=', join=', ')}}}"
    )


# ---------------------------------------------------------------------------
# Huawei-flavoured: comma-separated with explicit field names
# ---------------------------------------------------------------------------

def write_huawei(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return (
        f"TIME={ts},LEVEL={e.severity},LAYER={e.layer},NE={e.gnb_id or '-'},"
        f"CELL={e.cell_id or '-'},UE={e.ue_id or '-'},DIR={e.direction},"
        f"MSG={e.message},RELEASE={release.value},"
        f"{_kv(e.parameters, sep='=', join=',')}"
    )


# ---------------------------------------------------------------------------
# OpenAirInterface-flavoured: bracketed module, free-form tail
# ---------------------------------------------------------------------------

def write_oai(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%H:%M:%S.%f")[:-3]
    module = {"RRC": "RRC", "PDCP": "PDCP", "RLC": "RLC", "MAC": "MAC",
              "PHY": "PHY", "SDAP": "SDAP"}.get(str(e.layer), "GNB_APP")
    return (
        f"{ts} [{module}] {e.severity[0]} "
        f"gnb={e.gnb_id or '-'} cell={e.cell_id or '-'} rnti={e.ue_id or '-'} "
        f"{e.direction} {e.message} rel={release.value} {_kv(e.parameters)}"
    )


# ---------------------------------------------------------------------------
# srsRAN-flavoured: layer prefix then message
# ---------------------------------------------------------------------------

def write_srsran(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
    return (
        f"{ts} [{e.layer:<5}] [{e.severity[0]}] "
        f"[{e.gnb_id or '-'}/{e.cell_id or '-'}/{e.ue_id or '-'}] "
        f"{e.direction}: {e.message} ({release.value}) {_kv(e.parameters)}"
    )


# ---------------------------------------------------------------------------
# Generic: the project's own canonical text form
# ---------------------------------------------------------------------------

def write_generic(e: CEMEvent, release: Release) -> str:
    ts = e.timestamp.isoformat()
    return (
        f"{ts} | {e.severity} | {e.layer} | node={e.gnb_id or '-'} "
        f"cell={e.cell_id or '-'} ue={e.ue_id or '-'} dir={e.direction} "
        f"msg={e.message} release={release.value} {_kv(e.parameters)}"
    )


VENDOR_WRITERS: dict[Vendor, Callable[[CEMEvent, Release], str]] = {
    Vendor.ERICSSON: write_ericsson,
    Vendor.NOKIA: write_nokia,
    Vendor.SAMSUNG: write_samsung,
    Vendor.HUAWEI: write_huawei,
    Vendor.OAI: write_oai,
    Vendor.SRSRAN: write_srsran,
    Vendor.GENERIC: write_generic,
    Vendor.UNKNOWN: write_generic,
}


#: Sample lines used by the vendor auto-detector's confidence scoring and by
#: the documentation. Keeping them beside the writers means they cannot drift.
SAMPLE_LINES: dict[Vendor, str] = {
    Vendor.ERICSSON:
        "2026-04-14T09:15:22.412 | HIGH | [MAC] | gnb-01 | CELL-101 | UE-12345 | "
        "DL | HARQ_RETRANSMISSION | REL=Rel-18 | harq_id=3 rv=2 harq_retx_count=4",
    Vendor.NOKIA:
        "14/04/2026 09:15:22.412 HIGH     MAC   nodeb=gnb-01 cellId=101 ueId=12345 "
        "dir=DL event=\"HARQ_RETRANSMISSION\" rel=Rel-18 harq_id:3 rv:2",
    Vendor.SAMSUNG:
        "[09:15:22.412][HIGH][MAC][gnb-01][CELL:101][UE:12345][DL][Rel-18] "
        "HARQ_RETRANSMISSION {harq_id=3, rv=2, harq_retx_count=4}",
    Vendor.HUAWEI:
        "TIME=2026-04-14 09:15:22.412,LEVEL=HIGH,LAYER=MAC,NE=gnb-01,CELL=101,"
        "UE=12345,DIR=DL,MSG=HARQ_RETRANSMISSION,RELEASE=Rel-18,harq_id=3,rv=2",
    Vendor.OAI:
        "09:15:22.412 [MAC] H gnb=gnb-01 cell=101 rnti=12345 DL "
        "HARQ_RETRANSMISSION rel=Rel-18 harq_id=3 rv=2",
    Vendor.SRSRAN:
        "2026-04-14T09:15:22.412 [MAC  ] [H] [gnb-01/101/12345] DL: "
        "HARQ_RETRANSMISSION (Rel-18) harq_id=3 rv=2",
    Vendor.GENERIC:
        "2026-04-14T09:15:22.412000+00:00 | HIGH | MAC | node=gnb-01 cell=101 "
        "ue=12345 dir=DL msg=HARQ_RETRANSMISSION release=Rel-18 harq_id=3 rv=2",
}
