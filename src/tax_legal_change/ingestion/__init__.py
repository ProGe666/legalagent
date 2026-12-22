"""Layer 1: Deterministic Legal Source Ingestion, Immutable Archiving & Structural Diffing.

Zero LLM usage in this package. All fetching, SHA-256 archiving, XML/RSS/HTML parsing,
and section-level diffing are 100% deterministic and reproducible.
"""

from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.base import (
    JurisdictionSourceAdapter,
    ParsedSection,
    RawSnapshot,
    SectionDiff,
    SubsectionDiff,
)
from tax_legal_change.ingestion.de_bmf_bzst import (
    DEFAULT_50A_KEYWORDS,
    DeBmfRssAdapter,
    DeBzstHtmlAdapter,
)
from tax_legal_change.ingestion.de_estg_xml import (
    ESTG_XML_ZIP_URL,
    SOLZG_XML_ZIP_URL,
    DeEstgXmlAdapter,
    DeSolzgXmlAdapter,
)
from tax_legal_change.ingestion.diff import compute_section_diffs

__all__ = [
    "DEFAULT_50A_KEYWORDS",
    "ESTG_XML_ZIP_URL",
    "SOLZG_XML_ZIP_URL",
    "DeBmfRssAdapter",
    "DeBzstHtmlAdapter",
    "DeEstgXmlAdapter",
    "DeSolzgXmlAdapter",
    "JurisdictionSourceAdapter",
    "ParsedSection",
    "RawSnapshot",
    "SectionDiff",
    "SnapshotArchive",
    "SubsectionDiff",
    "compute_section_diffs",
]
