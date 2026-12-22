"""Deterministic structural diffing for statutory sections (§) and subsections (Abs.)."""

from __future__ import annotations

import difflib
from typing import Iterable

from tax_legal_change.ingestion.base import ParsedSection, SectionDiff, SubsectionDiff


def _normalize_for_compare(text: str) -> str:
    return " ".join(text.split())


def _build_unified_diff(old_text: str, new_text: str, label: str) -> str:
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"baseline/{label}",
            tofile=f"amended/{label}",
            lineterm="",
        )
    )
    return "\n".join(line.rstrip("\n") for line in diff_lines)


def compute_section_diffs(
    old_sections: Iterable[ParsedSection],
    new_sections: Iterable[ParsedSection],
    *,
    jurisdiction: str = "DE",
) -> list[SectionDiff]:
    """Compute deterministic structural diffs between baseline and new parsed sections."""
    old_map: dict[tuple[str, str], ParsedSection] = {
        (s.law_code, s.section_id): s for s in old_sections
    }
    new_map: dict[tuple[str, str], ParsedSection] = {
        (s.law_code, s.section_id): s for s in new_sections
    }

    diffs: list[SectionDiff] = []
    all_keys = sorted(set(old_map.keys()) | set(new_map.keys()))

    for key in all_keys:
        old_sec = old_map.get(key)
        new_sec = new_map.get(key)

        if old_sec is None and new_sec is not None:
            sub_diffs = [
                SubsectionDiff(
                    subsection_label=sub_k,
                    change_type="ADDED",
                    old_text="",
                    new_text=sub_v,
                    unified_diff=_build_unified_diff("", sub_v, f"{new_sec.section_id} {sub_k}"),
                )
                for sub_k, sub_v in new_sec.subsections.items()
            ]
            diffs.append(
                SectionDiff(
                    jurisdiction=jurisdiction,
                    law_code=new_sec.law_code,
                    section_id=new_sec.section_id,
                    title=new_sec.title,
                    change_type="ADDED",
                    authority_tier=new_sec.authority_tier,
                    source_url=new_sec.source_url,
                    previous_snapshot_sha256=None,
                    new_snapshot_sha256=new_sec.snapshot_sha256,
                    published_date=new_sec.published_date,
                    old_text="",
                    new_text=new_sec.full_text,
                    subsection_diffs=sub_diffs,
                    unified_diff=_build_unified_diff("", new_sec.full_text, new_sec.section_id),
                )
            )
            continue

        if old_sec is not None and new_sec is None:
            sub_diffs = [
                SubsectionDiff(
                    subsection_label=sub_k,
                    change_type="REMOVED",
                    old_text=sub_v,
                    new_text="",
                    unified_diff=_build_unified_diff(sub_v, "", f"{old_sec.section_id} {sub_k}"),
                )
                for sub_k, sub_v in old_sec.subsections.items()
            ]
            diffs.append(
                SectionDiff(
                    jurisdiction=jurisdiction,
                    law_code=old_sec.law_code,
                    section_id=old_sec.section_id,
                    title=old_sec.title,
                    change_type="REMOVED",
                    authority_tier=old_sec.authority_tier,
                    source_url=old_sec.source_url,
                    previous_snapshot_sha256=old_sec.snapshot_sha256,
                    new_snapshot_sha256=old_sec.snapshot_sha256,
                    published_date=old_sec.published_date,
                    old_text=old_sec.full_text,
                    new_text="",
                    subsection_diffs=sub_diffs,
                    unified_diff=_build_unified_diff(old_sec.full_text, "", old_sec.section_id),
                )
            )
            continue

        assert old_sec is not None and new_sec is not None
        if _normalize_for_compare(old_sec.full_text) == _normalize_for_compare(new_sec.full_text):
            continue

        # Compute subsection-level (Abs.) structural diffs
        sub_diffs: list[SubsectionDiff] = []
        sub_keys = list(dict.fromkeys(list(old_sec.subsections.keys()) + list(new_sec.subsections.keys())))
        for sub_k in sub_keys:
            old_sub = old_sec.subsections.get(sub_k, "")
            new_sub = new_sec.subsections.get(sub_k, "")
            if _normalize_for_compare(old_sub) == _normalize_for_compare(new_sub):
                continue
            if not old_sub:
                sub_type = "ADDED"
            elif not new_sub:
                sub_type = "REMOVED"
            else:
                sub_type = "MODIFIED"
            sub_diffs.append(
                SubsectionDiff(
                    subsection_label=sub_k,
                    change_type=sub_type,
                    old_text=old_sub,
                    new_text=new_sub,
                    unified_diff=_build_unified_diff(old_sub, new_sub, f"{new_sec.section_id} {sub_k}"),
                )
            )

        diffs.append(
            SectionDiff(
                jurisdiction=jurisdiction,
                law_code=new_sec.law_code,
                section_id=new_sec.section_id,
                title=new_sec.title or old_sec.title,
                change_type="MODIFIED",
                authority_tier=new_sec.authority_tier,
                source_url=new_sec.source_url,
                previous_snapshot_sha256=old_sec.snapshot_sha256,
                new_snapshot_sha256=new_sec.snapshot_sha256,
                published_date=new_sec.published_date,
                old_text=old_sec.full_text,
                new_text=new_sec.full_text,
                subsection_diffs=sub_diffs,
                unified_diff=_build_unified_diff(old_sec.full_text, new_sec.full_text, new_sec.section_id),
            )
        )

    return diffs
