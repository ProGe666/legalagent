"""Germany TIER_1_STATUTE adapters for BMJ gesetze-im-internet.de XML bundles (EStG & SolZG 1995)."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from typing import Iterable, Optional

import httpx

from tax_legal_change.ingestion.base import (
    ConditionalFetchResult,
    JurisdictionSourceAdapter,
    ParsedSection,
    RawSnapshot,
    conditional_http_fetch,
)
from tax_legal_change.models import AuthorityTier

ESTG_XML_ZIP_URL = "https://www.gesetze-im-internet.de/estg/xml.zip"
SOLZG_XML_ZIP_URL = "https://www.gesetze-im-internet.de/solzg_1995/xml.zip"

DEFAULT_ESTG_TARGET_SECTIONS: tuple[str, ...] = ("§ 50a", "§ 50c", "§ 50d")
DEFAULT_SOLZG_TARGET_SECTIONS: tuple[str, ...] = ("§ 4",)

_ABS_PATTERN = re.compile(r"^\((\d+[a-z]?)\)\s*(.*)", re.DOTALL)
_GERMAN_DATE_PATTERN = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
_ISO_DATE_PATTERN = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def extract_xml_bytes(raw_bytes: bytes) -> bytes:
    """Extract XML bytes from either a gesetze-im-internet.de ZIP bundle or raw XML bytes."""
    if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            xml_names = [name for name in zf.namelist() if name.lower().endswith(".xml")]
            if not xml_names:
                raise ValueError("ZIP archive does not contain an XML statute document")
            return zf.read(xml_names[0])
    return raw_bytes


def _render_element_text(elem: ET.Element) -> str:
    """Deterministically flatten XML paragraph text, inserting clean spacing around <SUP> sentence numbers."""
    parts: list[str] = []
    if elem.text:
        parts.append(elem.text)
    for child in elem:
        child_text = _render_element_text(child)
        if child.tag.upper() == "SUP":
            # BMJ XML uses <SUP>1</SUP>Der Steuerabzug... — separate cleanly for readable text
            if parts and not parts[-1].endswith((" ", "\n", "(")):
                parts.append(" ")
            parts.append(child_text)
            if child.tail and not child.tail.startswith((" ", ".", ",", ";", ":")):
                parts.append(" ")
        else:
            parts.append(child_text)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _extract_date_from_text(text: Optional[str]) -> Optional[date]:
    if not text:
        return None
    m_iso = _ISO_DATE_PATTERN.search(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass
    m_de = _GERMAN_DATE_PATTERN.search(text)
    if m_de:
        try:
            return date(int(m_de.group(3)), int(m_de.group(2)), int(m_de.group(1)))
        except ValueError:
            pass
    return None


def parse_bmj_xml_sections(
    snapshot: RawSnapshot,
    *,
    target_sections: Optional[Iterable[str]] = None,
) -> list[ParsedSection]:
    """Parse official BMJ gesetze-im-internet.de XML (<norm>/<enbez>/<textdaten>/<Content>/<P>)."""
    xml_bytes = extract_xml_bytes(snapshot.raw_bytes)
    root = ET.fromstring(xml_bytes)

    targets = set(target_sections) if target_sections is not None else None
    global_stand_note: Optional[str] = None
    global_pub_date: Optional[date] = None

    # First norm in BMJ XML usually carries global statute metadata & standangabe
    for norm in root.findall("norm"):
        stand = norm.findtext("metadaten/standangabe/standkommentar")
        if stand and not global_stand_note:
            global_stand_note = " ".join(stand.split())
            global_pub_date = _extract_date_from_text(global_stand_note)
        ausfert = norm.findtext("metadaten/ausfertigung-datum")
        if ausfert and not global_pub_date:
            global_pub_date = _extract_date_from_text(ausfert)
        if global_stand_note and global_pub_date:
            break

    sections: list[ParsedSection] = []
    for norm in root.findall("norm"):
        enbez = (norm.findtext("metadaten/enbez") or "").strip()
        if not enbez:
            continue
        if targets is not None and enbez not in targets:
            continue

        titel = " ".join((norm.findtext("metadaten/titel") or "").split())
        stand_local = norm.findtext("metadaten/standangabe/standkommentar")
        stand_note = " ".join(stand_local.split()) if stand_local else global_stand_note
        pub_date = _extract_date_from_text(stand_note) or global_pub_date

        paragraphs: list[str] = []
        subsections: dict[str, str] = {}

        p_elements = norm.findall(".//textdaten//Content//P")
        if not p_elements:
            # Fallback if a simplified XML omits <Content>
            p_elements = norm.findall(".//textdaten//P")

        fallback_idx = 1
        for p in p_elements:
            raw_p = " ".join(_render_element_text(p).split())
            if not raw_p:
                continue
            paragraphs.append(raw_p)
            m_abs = _ABS_PATTERN.match(raw_p)
            if m_abs:
                label = f"Abs. {m_abs.group(1)}"
            else:
                label = f"P{fallback_idx}"
                fallback_idx += 1
            if label in subsections:
                subsections[label] = f"{subsections[label]}\n{raw_p}"
            else:
                subsections[label] = raw_p

        full_text = "\n".join(paragraphs)
        sections.append(
            ParsedSection(
                law_code=snapshot.law_code,
                section_id=enbez,
                title=titel,
                full_text=full_text,
                subsections=subsections,
                source_url=snapshot.source_url,
                snapshot_sha256=snapshot.sha256,
                authority_tier=snapshot.authority_tier,
                published_date=pub_date,
                stand_note=stand_note,
            )
        )

    return sections


class _BaseBmjXmlAdapter(JurisdictionSourceAdapter):
    jurisdiction = "DE"
    authority_tier = AuthorityTier.TIER_1_STATUTE
    target_sections: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        source_url: Optional[str] = None,
        target_sections: Optional[Iterable[str]] = None,
    ) -> None:
        if source_url is not None:
            self.source_url = source_url
        if target_sections is not None:
            self.target_sections = tuple(target_sections)

    def _request_headers(self) -> dict[str, str]:
        return {
            "User-Agent": "tax-legal-change-agent/0.1 (+https://www.gesetze-im-internet.de)",
            "Accept": "application/zip, application/xml, */*",
        }

    def fetch_conditional(
        self,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        timeout_seconds: float = 20.0,
        use_head_precheck: bool = True,
        client: Optional[httpx.Client] = None,
    ) -> ConditionalFetchResult:
        return conditional_http_fetch(
            source_id=self.source_id,
            jurisdiction=self.jurisdiction,
            law_code=self.law_code,
            source_url=self.source_url,
            authority_tier=self.authority_tier,
            default_content_type="application/zip",
            base_headers=self._request_headers(),
            etag=etag,
            last_modified=last_modified,
            timeout_seconds=timeout_seconds,
            use_head_precheck=use_head_precheck,
            client=client,
        )

    def fetch_live(self, timeout_seconds: float = 20.0) -> RawSnapshot:
        result = self.fetch_conditional(timeout_seconds=timeout_seconds, use_head_precheck=False)
        assert result.snapshot is not None
        return result.snapshot

    def parse_snapshot(self, snapshot: RawSnapshot) -> list[ParsedSection]:
        return parse_bmj_xml_sections(snapshot, target_sections=self.target_sections)


class DeEstgXmlAdapter(_BaseBmjXmlAdapter):
    """Official BMJ EStG XML adapter extracting § 50a, § 50c, and § 50d."""

    source_id = "de_bmj_estg_xml"
    law_code = "EStG"
    source_url = ESTG_XML_ZIP_URL
    target_sections = DEFAULT_ESTG_TARGET_SECTIONS


class DeSolzgXmlAdapter(_BaseBmjXmlAdapter):
    """Official BMJ SolZG 1995 XML adapter extracting § 4 solidarity surcharge rate."""

    source_id = "de_bmj_solzg_xml"
    law_code = "SolZG 1995"
    source_url = SOLZG_XML_ZIP_URL
    target_sections = DEFAULT_SOLZG_TARGET_SECTIONS
