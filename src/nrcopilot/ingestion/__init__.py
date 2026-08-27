"""Ingestion: vendor detection, parsing and sessionisation into the CEM."""

from nrcopilot.ingestion.detector import DetectionResult, detect, detect_release
from nrcopilot.ingestion.loader import (
    IngestedLogs, IngestionError, IngestionReport, ingest, sessionise,
)

__all__ = [
    "DetectionResult", "detect", "detect_release",
    "IngestedLogs", "IngestionError", "IngestionReport", "ingest", "sessionise",
]
