"""Read-only perception over supplied observations and resolved configuration."""

from phone_agent.perception.cascade import Cascade, condition_mismatches
from phone_agent.perception.fingerprints import (
    identify_page,
    layout_signature,
    matching_pages,
    page_fingerprint,
)
from phone_agent.perception.ocr import MacVisionOCRBackend, OCRBackend, PaddleOCRBackend
from phone_agent.perception.tree import extract_package, package_from_hierarchy, parse_hierarchy
from phone_agent.perception.verify import Verification, verify

__all__ = [
    "Cascade",
    "MacVisionOCRBackend",
    "OCRBackend",
    "PaddleOCRBackend",
    "Verification",
    "condition_mismatches",
    "extract_package",
    "identify_page",
    "layout_signature",
    "matching_pages",
    "package_from_hierarchy",
    "page_fingerprint",
    "parse_hierarchy",
    "verify",
]
