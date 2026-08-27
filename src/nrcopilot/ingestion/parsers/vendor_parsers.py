"""Concrete vendor parsers.

Each is the inverse of the matching writer in ``nrcopilot.synth.vendors``. A
round-trip test asserts that inverse relationship holds for every vendor, which
is what stops the two halves drifting apart as either side is edited.

Adding a seventh vendor means writing one class here and registering it. No
module downstream of ingestion changes, because everything after this point
consumes only the Common Event Model.
"""

from __future__ import annotations

import re
from datetime import datetime

from nrcopilot.cem.model import CEMEvent, Vendor
from nrcopilot.ingestion.parsers.base import BaseParser, clean_id, parse_kv


class EricssonParser(BaseParser):
    """``ts | SEV | [LAYER] | node | CELL-x | UE-y | DIR | MSG | REL=.. | k=v``"""

    vendor = Vendor.ERICSSON
    signatures = ("| [", "CELL-", "UE-", "REL=")

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 8:
            return None
        layer_field = parts[2]
        if not (layer_field.startswith("[") and layer_field.endswith("]")):
            return None
        return self._build(
            ts=parts[0], severity=parts[1], layer=layer_field[1:-1],
            gnb=clean_id(parts[3]), cell=clean_id(parts[4], "CELL-"),
            ue=clean_id(parts[5], "UE-"), direction=parts[6], message=parts[7],
            params=parse_kv(" ".join(parts[8:])), raw=line, base_date=base_date,
        )


class NokiaParser(BaseParser):
    """``dd/mm/yyyy HH:MM:SS.mmm SEV LAYER nodeb=.. cellId=.. event=".." k:v``"""

    vendor = Vendor.NOKIA
    signatures = ("nodeb=", "cellId=", "ueId=", "event=")

    _RE = re.compile(
        r"^(?P<ts>\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+"
        r"(?P<sev>\S+)\s+(?P<layer>\S+)\s+(?P<rest>.*)$"
    )

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        m = self._RE.match(line.strip())
        if not m:
            return None
        rest = m.group("rest")
        event = re.search(r'event="([^"]+)"', rest)
        if not event:
            return None
        head = parse_kv(rest, sep="=")
        params = parse_kv(rest, sep=":")
        # Strip the fields promoted to top level out of the parameter bag.
        for key in ("nodeb", "cellid", "ueid", "dir", "event", "rel"):
            params.pop(key, None)
        if "rel" in head:
            params["rel"] = head["rel"]
        return self._build(
            ts=m.group("ts"), severity=m.group("sev"), layer=m.group("layer"),
            gnb=clean_id(str(head.get("nodeb", ""))),
            cell=clean_id(str(head.get("cellid", ""))),
            ue=clean_id(str(head.get("ueid", ""))),
            direction=str(head.get("dir", "")), message=event.group(1),
            params=params, raw=line, base_date=base_date,
        )


class SamsungParser(BaseParser):
    """``[ts][SEV][LAYER][node][CELL:x][UE:y][DIR][REL] MSG {k=v, k=v}``"""

    vendor = Vendor.SAMSUNG
    signatures = ("][CELL:", "][UE:", "][")

    _RE = re.compile(r"^\s*((?:\[[^\]]*\]\s*)+)(?P<tail>.*)$")

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        m = self._RE.match(line)
        if not m:
            return None
        fields = re.findall(r"\[([^\]]*)\]", m.group(1))
        if len(fields) < 7:
            return None
        tail = m.group("tail").strip()
        brace = re.search(r"\{(.*)\}", tail)
        message = tail[: brace.start()].strip() if brace else tail
        if not message:
            return None
        params = parse_kv(brace.group(1)) if brace else {}
        params["rel"] = fields[7] if len(fields) > 7 else "auto"
        return self._build(
            ts=fields[0], severity=fields[1], layer=fields[2], gnb=clean_id(fields[3]),
            cell=clean_id(fields[4], "CELL:"), ue=clean_id(fields[5], "UE:"),
            direction=fields[6], message=message, params=params,
            raw=line, base_date=base_date,
        )


class HuaweiParser(BaseParser):
    """``TIME=..,LEVEL=..,LAYER=..,NE=..,CELL=..,UE=..,DIR=..,MSG=..,k=v``"""

    vendor = Vendor.HUAWEI
    signatures = ("TIME=", "LEVEL=", "LAYER=", "MSG=")

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        if "TIME=" not in line or "MSG=" not in line:
            return None
        fields: dict[str, str] = {}
        for chunk in line.strip().split(","):
            if "=" not in chunk:
                continue
            key, _, value = chunk.partition("=")
            fields[key.strip().upper()] = value.strip()
        if "TIME" not in fields or "MSG" not in fields:
            return None

        reserved = {"TIME", "LEVEL", "LAYER", "NE", "CELL", "UE", "DIR", "MSG", "RELEASE"}
        params = {k.lower(): v for k, v in fields.items() if k not in reserved}
        params = {k: v for k, v in parse_kv(
            " ".join(f"{k}={v}" for k, v in params.items())).items()}
        if "RELEASE" in fields:
            params["rel"] = fields["RELEASE"]
        return self._build(
            ts=fields["TIME"], severity=fields.get("LEVEL"), layer=fields.get("LAYER"),
            gnb=clean_id(fields.get("NE")), cell=clean_id(fields.get("CELL")),
            ue=clean_id(fields.get("UE")), direction=fields.get("DIR"),
            message=fields["MSG"], params=params, raw=line, base_date=base_date,
        )


class OAIParser(BaseParser):
    """``HH:MM:SS.mmm [MODULE] S gnb=.. cell=.. rnti=.. DIR MSG k=v``"""

    vendor = Vendor.OAI
    signatures = ("rnti=", "[RRC]", "[MAC]", "[PHY]", "[PDCP]", "[RLC]")

    _RE = re.compile(
        r"^(?P<ts>\d{2}:\d{2}:\d{2}\.\d+)\s+\[(?P<layer>[A-Z_]+)\]\s+"
        r"(?P<sev>[A-Z])\s+(?P<rest>.*)$"
    )

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        m = self._RE.match(line.strip())
        if not m:
            return None
        rest = m.group("rest")
        head = parse_kv(rest)
        # The message is the first bare token after the identifier key=values.
        after = re.sub(r"\b[A-Za-z_][\w.]*=\S+\s*", "", rest).strip()
        tokens = after.split()
        if not tokens:
            return None
        direction = tokens[0] if tokens[0] in ("DL", "UL") else ""
        message = tokens[1] if direction and len(tokens) > 1 else tokens[0]

        params = {k: v for k, v in head.items()
                  if k not in ("gnb", "cell", "rnti", "rel")}
        if "rel" in head:
            params["rel"] = head["rel"]
        return self._build(
            ts=m.group("ts"), severity=m.group("sev"), layer=m.group("layer"),
            gnb=clean_id(str(head.get("gnb", ""))),
            cell=clean_id(str(head.get("cell", ""))),
            ue=clean_id(str(head.get("rnti", ""))),
            direction=direction, message=message, params=params,
            raw=line, base_date=base_date,
        )


class SrsRANParser(BaseParser):
    """``ts [LAYER] [S] [gnb/cell/ue] DIR: MSG (Rel-xx) k=v``"""

    vendor = Vendor.SRSRAN
    signatures = ("] [", "/", "): ")

    _RE = re.compile(
        r"^(?P<ts>\S+)\s+\[(?P<layer>[A-Za-z_ ]+)\]\s+\[(?P<sev>[A-Z])\]\s+"
        r"\[(?P<ids>[^\]]*)\]\s+(?P<dir>DL|UL|NA):\s+(?P<rest>.*)$"
    )

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        m = self._RE.match(line.strip())
        if not m:
            return None
        ids = [p.strip() for p in m.group("ids").split("/")]
        rest = m.group("rest")
        release_match = re.search(r"\((Rel-\d+)\)", rest)
        message = rest.split("(")[0].strip() if release_match else rest.split()[0]
        if not message:
            return None
        params = parse_kv(rest)
        if release_match:
            params["rel"] = release_match.group(1)
        return self._build(
            ts=m.group("ts"), severity=m.group("sev"), layer=m.group("layer").strip(),
            gnb=clean_id(ids[0] if len(ids) > 0 else None),
            cell=clean_id(ids[1] if len(ids) > 1 else None),
            ue=clean_id(ids[2] if len(ids) > 2 else None),
            direction=m.group("dir"), message=message, params=params,
            raw=line, base_date=base_date,
        )


class GenericParser(BaseParser):
    """The project's canonical form, and the last-resort fallback.

    Deliberately permissive: it accepts anything with a timestamp, a
    recognisable layer token and a message, which lets an unfamiliar vendor
    still produce usable events instead of nothing.
    """

    vendor = Vendor.GENERIC
    signatures = ("msg=", "release=", "node=")

    def parse(self, line: str, base_date: datetime | None = None) -> CEMEvent | None:
        text = line.strip()
        if not text:
            return None

        if "|" in text:
            parts = [p.strip() for p in text.split("|")]
            if len(parts) >= 4:
                params = parse_kv(" ".join(parts[3:]))
                message = params.pop("msg", None) or params.pop("event", None)
                if message:
                    return self._build(
                        ts=parts[0], severity=parts[1], layer=parts[2],
                        gnb=clean_id(str(params.pop("node", "") or "")),
                        cell=clean_id(str(params.pop("cell", "") or "")),
                        ue=clean_id(str(params.pop("ue", "") or "")),
                        direction=str(params.pop("dir", "") or ""),
                        message=str(message), params=params,
                        raw=line, base_date=base_date,
                    )

        # Loosest form: find a timestamp, a layer token and a msg= field.
        ts_match = re.search(
            r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?|\d{2}:\d{2}:\d{2}\.\d+)", text)
        layer_match = re.search(r"\b(RRC|SDAP|PDCP|RLC|MAC|PHY|NAS)\b", text)
        params = parse_kv(text)
        message = params.pop("msg", None) or params.pop("event", None)
        if not (ts_match and layer_match and message):
            return None
        return self._build(
            ts=ts_match.group(1), severity=params.pop("level", None),
            layer=layer_match.group(1),
            gnb=clean_id(str(params.pop("node", "") or "")),
            cell=clean_id(str(params.pop("cell", "") or "")),
            ue=clean_id(str(params.pop("ue", "") or "")),
            direction=str(params.pop("dir", "") or ""),
            message=str(message), params=params, raw=line, base_date=base_date,
        )


#: Detection order matters: the generic parser is deliberately last, because it
#: would otherwise claim lines a specific parser handles better.
ALL_PARSERS: list[BaseParser] = [
    EricssonParser(), NokiaParser(), SamsungParser(), HuaweiParser(),
    OAIParser(), SrsRANParser(), GenericParser(),
]

PARSER_BY_VENDOR: dict[Vendor, BaseParser] = {p.vendor: p for p in ALL_PARSERS}
