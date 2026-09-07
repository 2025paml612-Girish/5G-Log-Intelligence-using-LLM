"""Ingestion: vendor detection, parsing and sessionisation into the CEM."""

from nrcopilot.ingestion.binary import BinaryExtraction, extract_text
from nrcopilot.ingestion.detector import (
    DetectionResult, detect, detect_from_lines, detect_release,
)
from nrcopilot.ingestion.loader import (
    IngestedLogs, IngestionError, IngestionReport, archive_kind, content_kind,
    ingest, sessionise, skip_reason,
)
from nrcopilot.ingestion.structured import (
    map_columns, read_csv_records, read_json_records, record_to_event,
)

__all__ = [
    "BinaryExtraction", "DetectionResult", "IngestedLogs", "IngestionError",
    "IngestionReport", "archive_kind", "content_kind", "detect",
    "detect_from_lines", "detect_release", "extract_text", "ingest",
    "map_columns", "read_csv_records", "read_json_records", "record_to_event",
    "sessionise", "skip_reason",
]
