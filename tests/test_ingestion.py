"""Layer 1 tests: deterministic XML/ZIP/RSS/HTML ingestion, immutable SHA-256 archiving, and structural diffs."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from tax_legal_change.ingestion.archive import SnapshotArchive, SnapshotIntegrityError
from tax_legal_change.ingestion.de_bmf_bzst import DeBmfRssAdapter, DeBzstHtmlAdapter
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter, DeSolzgXmlAdapter
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.models import AuthorityTier

FIXTURES = Path(__file__).parent / "fixtures"


def _wrap_in_zip(filename: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, payload)
    return buf.getvalue()


def test_estg_xml_and_zip_parsing():
    adapter = DeEstgXmlAdapter()
    xml_bytes = (FIXTURES / "estg_50a_v1.xml").read_bytes()
    zip_bytes = _wrap_in_zip("BJNR010050934.xml", xml_bytes)

    snap_xml = adapter.load_bytes(xml_bytes, content_type="application/xml")
    snap_zip = adapter.load_bytes(zip_bytes, content_type="application/zip")

    sec_xml = adapter.parse_snapshot(snap_xml)
    sec_zip = adapter.parse_snapshot(snap_zip)

    assert [s.section_id for s in sec_xml] == ["§ 50a", "§ 50c", "§ 50d"]
    assert [s.section_id for s in sec_zip] == ["§ 50a", "§ 50c", "§ 50d"]
    assert sec_xml[0].full_text == sec_zip[0].full_text
    assert set(sec_xml[0].subsections.keys()) == {"Abs. 1", "Abs. 2", "Abs. 3"}
    assert "15 Prozent" in sec_xml[0].subsections["Abs. 2"]
    assert "250 Euro" in sec_xml[0].subsections["Abs. 2"]
    assert sec_xml[0].authority_tier == AuthorityTier.TIER_1_STATUTE


def test_solzg_xml_parsing():
    adapter = DeSolzgXmlAdapter()
    snap = adapter.load_bytes((FIXTURES / "solzg_v1.xml").read_bytes(), content_type="application/xml")
    sections = adapter.parse_snapshot(snap)
    assert len(sections) == 1
    assert sections[0].section_id == "§ 4"
    assert "5,5 Prozent" in sections[0].full_text


def test_snapshot_archive_immutability_and_corruption_detection(tmp_path: Path):
    archive = SnapshotArchive(tmp_path / "archive")
    adapter = DeEstgXmlAdapter()
    snap = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())

    blob_path = archive.archive(snap)
    assert archive.has_snapshot(snap.sha256)
    loaded = archive.load(snap.sha256)
    assert loaded.sha256 == snap.sha256
    assert loaded.raw_bytes == snap.raw_bytes

    # Tampering with archived blob must fail SHA-256 verification on read
    blob_path.write_bytes(b"corrupted-bytes")
    with pytest.raises(SnapshotIntegrityError):
        archive.load(snap.sha256)


def test_structural_section_diff_isolates_changed_absatz():
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())

    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2))
    assert len(diffs) == 1
    diff = diffs[0]
    assert diff.law_code == "EStG"
    assert diff.section_id == "§ 50a"
    assert diff.change_type == "MODIFIED"
    assert [sd.subsection_label for sd in diff.subsection_diffs] == ["Abs. 2"]
    assert "- " in diff.unified_diff or "-" in diff.unified_diff
    assert "12 Prozent" in diff.subsection_diffs[0].new_text
    assert "500 Euro" in diff.subsection_diffs[0].new_text


def test_bmf_rss_deterministic_keyword_filtering():
    adapter = DeBmfRssAdapter()
    snap = adapter.load_bytes((FIXTURES / "bmf_rss_sample.xml").read_bytes(), content_type="application/rss+xml")
    sections = adapter.parse_snapshot(snap)

    # Budget report item must be filtered out; 2 relevant § 50a / DBA items retained
    assert len(sections) == 2
    ids = [s.section_id for s in sections]
    assert "bmf-2026-50a-01" in ids
    assert "bmf-2026-dba-02" in ids
    assert "bmf-2026-budget-99" not in ids
    assert all(s.authority_tier == AuthorityTier.TIER_2_ADMIN_GUIDANCE for s in sections)
    assert "50a" in sections[0].matched_keywords
    assert "Freistellungsbescheinigung" in sections[0].matched_keywords


def test_bzst_html_deterministic_keyword_filtering():
    adapter = DeBzstHtmlAdapter()
    snap = adapter.load_bytes((FIXTURES / "bzst_listing_sample.html").read_bytes(), content_type="text/html")
    sections = adapter.parse_snapshot(snap)

    # Kindergeld link must be filtered out; 2 relevant § 50a / DBA links retained
    assert len(sections) == 2
    assert all("Kindergeld" not in s.title for s in sections)
    assert any("Freistellungsbescheinigung" in s.matched_keywords for s in sections)
    assert any("Quellensteuer" in s.matched_keywords for s in sections)
    assert all(s.source_url.startswith("https://www.bzst.de/") for s in sections)
