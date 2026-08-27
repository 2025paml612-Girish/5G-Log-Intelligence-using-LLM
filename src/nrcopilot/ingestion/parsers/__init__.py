"""Vendor parsers. Adding a vendor means one class here and nothing downstream."""

from nrcopilot.ingestion.parsers.base import BaseParser
from nrcopilot.ingestion.parsers.vendor_parsers import (
    ALL_PARSERS, PARSER_BY_VENDOR, EricssonParser, GenericParser, HuaweiParser,
    NokiaParser, OAIParser, SamsungParser, SrsRANParser,
)

__all__ = [
    "BaseParser", "ALL_PARSERS", "PARSER_BY_VENDOR", "EricssonParser",
    "GenericParser", "HuaweiParser", "NokiaParser", "OAIParser",
    "SamsungParser", "SrsRANParser",
]
