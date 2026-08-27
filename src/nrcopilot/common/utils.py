"""Small shared helpers: determinism, time parsing, IO, safe maths."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, TypeVar

import numpy as np

from nrcopilot.common.logging import get_logger

log = get_logger(__name__)
T = TypeVar("T")


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    os.environ["PYTHONHASHSEED"] = str(seed)


def rng(seed: int) -> np.random.Generator:
    return np.random.default_rng(seed)


def stable_hash(value: str, buckets: int | None = None) -> int:
    """Process-stable hash, unlike the built-in ``hash()``."""
    digest = hashlib.blake2b(value.encode("utf-8"), digest_size=8).digest()
    n = int.from_bytes(digest, "big")
    return n % buckets if buckets else n


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


#: Timestamp shapes that show up across vendor logs.
_TIME_PATTERNS = [
    "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S.%f", "%d/%m/%Y %H:%M:%S.%f",
    "%H:%M:%S.%f", "%H:%M:%S",
]


def parse_ts(value: Any, base_date: datetime | None = None) -> datetime | None:
    """Parse a timestamp from any of the vendor formats seen in the wild.

    Many gNB logs carry only a time of day (``10:21:33.124``) with the date
    implied by the file. *base_date* supplies that date so events still order
    correctly across a midnight boundary.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    text = str(value).strip().replace("Z", "+00:00")
    if not text:
        return None

    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass

    for pattern in _TIME_PATTERNS:
        try:
            dt = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if dt.year == 1900:
            base = base_date or utcnow()
            dt = dt.replace(year=base.year, month=base.month, day=base.day)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


@contextmanager
def timed(label: str) -> Iterator[dict[str, float]]:
    holder: dict[str, float] = {"elapsed_ms": 0.0}
    start = perf_counter()
    try:
        yield holder
    finally:
        holder["elapsed_ms"] = (perf_counter() - start) * 1000.0
        log.info("%s complete", label, extra={"elapsed_ms": round(holder["elapsed_ms"], 2)})


def json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, set):
        return sorted(obj)
    if hasattr(obj, "value"):
        return obj.value
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return str(obj)


def write_json(path: str | Path, payload: Any, indent: int = 2) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=indent, default=json_default), encoding="utf-8")
    return p


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_jsonl(path: str | Path, rows: Iterable[Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        for row in rows:
            payload = row.model_dump() if hasattr(row, "model_dump") else row
            fh.write(json.dumps(payload, default=json_default) + "\n")
    return p


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    return numerator / denominator if denominator else default


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def truncate(text: str, limit: int = 240) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def slugify(text: str) -> str:
    return re.sub(r"[^0-9a-zA-Z]+", "_", str(text)).strip("_").lower()


def chunked(items: list[T], size: int) -> Iterator[list[T]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]
