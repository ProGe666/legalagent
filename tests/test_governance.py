"""Layer 3 tests: Zero-hallucination guardrails (incl. negative tests), golden § 50a tests & HITL approval."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from tax_legal_change.analysis.extractor import DeterministicRuleExtractor
from tax_legal_change.governance.approval import ApprovalState, ApprovalStateError, ApprovalStore
from tax_legal_change.governance.golden_tests import (
    Tax50aEngineConfig,
    calculate_50a_tax,
    run_golden_regression_suite,
)
from tax_legal_change.governance.verifier import verify_change_spec
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.models import (
    AuthorityTier,
    RateParameters,
    TaxCategory50a,
    TaxRuleChangeSpec,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _build_valid_spec_and_archive(tmp_path: Path) -> tuple[TaxRuleChangeSpec, SnapshotArchive, list]:
    archive = SnapshotArchive(tmp_path / "archive")
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2)
    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2))
    spec = DeterministicRuleExtractor().extract(diffs)
    return spec, archive, diffs


def test_verifier_passes_on_valid_spec(tmp_path: Path):
    spec, archive, _ = _build_valid_spec_and_archive(tmp_path)
    summary = verify_change_spec(spec, archive)
    assert summary.passed is True
    assert summary.verbatim_citations_verified is True
    assert summary.math_checks_passed is True
    assert summary.authority_tier_eligible is True
    assert summary.ambiguity_gate_passed is True
    assert summary.errors == []


def test_negative_fabricated_non_verbatim_quote_is_rejected(tmp_path: Path):
    """Negative guardrail test: fabricated/hallucinated quote MUST be rejected by verifier.py."""
    spec, archive, _ = _build_valid_spec_and_archive(tmp_path)

    tampered_citation = spec.changes[0].citation.model_copy(
        update={
            "verbatim_quote_de": "Der Steuerabzug beträgt 12 Prozent für alle digitalen Cloud-Dienste weltweit."
        }
    )
    tampered_change = spec.changes[0].model_copy(update={"citation": tampered_citation})
    tampered_spec = spec.model_copy(update={"changes": [tampered_change, *spec.changes[1:]]})

    summary = verify_change_spec(tampered_spec, archive)
    assert summary.passed is False
    assert summary.verbatim_citations_verified is False
    assert any("verbatim_quote_de NOT found" in err for err in summary.errors)


def test_negative_combined_rate_math_mismatch_is_rejected(tmp_path: Path):
    """Negative guardrail test: wrong SolZ combined rate calculation MUST be rejected."""
    spec, archive, _ = _build_valid_spec_and_archive(tmp_path)

    bad_rates = RateParameters(
        base_wht_rate=Decimal("0.12"),
        solidarity_surcharge_rate=Decimal("0.055"),
        effective_combined_rate=Decimal("0.1270"),  # Wrong! Exact value is 0.12 * 1.055 = 0.1266
    )
    bad_change = spec.changes[0].model_copy(update={"new_rates": bad_rates})
    bad_spec = spec.model_copy(update={"changes": [bad_change, *spec.changes[1:]]})

    summary = verify_change_spec(bad_spec, archive)
    assert summary.passed is False
    assert summary.math_checks_passed is False
    assert any("effective_combined_rate" in err for err in summary.errors)


def test_negative_tier_3_early_warning_is_blocked(tmp_path: Path):
    """Negative guardrail test: TIER_3_EARLY_WARNING source MUST NEVER trigger config updates."""
    spec, archive, _ = _build_valid_spec_and_archive(tmp_path)

    tier3_changes = [
        c.model_copy(
            update={"citation": c.citation.model_copy(update={"authority_tier": AuthorityTier.TIER_3_EARLY_WARNING})}
        )
        for c in spec.changes
    ]
    tier3_spec = spec.model_copy(
        update={
            "authority_tier": AuthorityTier.TIER_3_EARLY_WARNING,
            "changes": tier3_changes,
        }
    )

    summary = verify_change_spec(tier3_spec, archive)
    assert summary.passed is False
    assert summary.authority_tier_eligible is False
    assert any("TIER_3_EARLY_WARNING" in err for err in summary.errors)


def test_negative_ambiguous_text_blocks_verification_and_dispatch(tmp_path: Path):
    """Negative guardrail test: ambiguous statutory text sets requires_legal_interpretation=True & blocks."""
    archive = SnapshotArchive(tmp_path / "archive")
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2_amb = adapter.load_bytes((FIXTURES / "estg_50a_v2_ambiguous.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2_amb)

    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2_amb))
    spec = DeterministicRuleExtractor().extract(diffs)

    assert spec.ambiguity.requires_legal_interpretation is True
    assert len(spec.ambiguity.ambiguity_flags) >= 1

    summary = verify_change_spec(spec, archive)
    assert summary.passed is False
    assert summary.ambiguity_gate_passed is False
    assert any("Ambiguity gate triggered" in err for err in summary.errors)

    # Also ensure ApprovalStore refuses transitioning failed spec to VERIFIED
    store = ApprovalStore(tmp_path / "approvals")
    store.create_detected(spec)
    with pytest.raises(ApprovalStateError):
        store.mark_verified(spec.model_copy(update={"verification": summary}))


def test_golden_regression_suite_exact_german_50a_calculations(tmp_path: Path):
    cfg = Tax50aEngineConfig()

    # 1. § 50a Abs. 1 Nr. 3 royalties: 15% + 5.5% SolZ = 15.825%
    r_nr3 = calculate_50a_tax(
        gross_amount_eur=Decimal("10000.00"),
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
        config=cfg,
    )
    assert r_nr3.wht_eur == Decimal("1500.00")
    assert r_nr3.solz_eur == Decimal("82.50")
    assert r_nr3.total_tax_eur == Decimal("1582.50")

    # 2. § 50a Abs. 1 Nr. 4 supervisory board: 30% + 5.5% SolZ = 31.65%
    r_nr4 = calculate_50a_tax(
        gross_amount_eur=Decimal("20000.00"),
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD,
        config=cfg,
    )
    assert r_nr4.wht_eur == Decimal("6000.00")
    assert r_nr4.solz_eur == Decimal("330.00")
    assert r_nr4.total_tax_eur == Decimal("6330.00")

    # 3. § 50a Abs. 2 Satz 3 €250 per-performance exemption threshold
    r_250 = calculate_50a_tax(
        gross_amount_eur=Decimal("250.00"),
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR1_PERFORMANCE,
        config=cfg,
    )
    assert r_250.total_tax_eur == Decimal("0.00")

    # 4. § 50c DTA reduced 5% rate case
    r_dta = calculate_50a_tax(
        gross_amount_eur=Decimal("10000.00"),
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
        config=cfg,
        has_50c_exemption_cert=True,
        dta_cap_rate=Decimal("0.05"),
    )
    assert r_dta.wht_eur == Decimal("500.00")
    assert r_dta.solz_eur == Decimal("0.00")
    assert r_dta.total_tax_eur == Decimal("500.00")

    # Verify old-vs-new deltas on v2 amendment (15% -> 12%, €250 -> €500)
    spec, _, _ = _build_valid_spec_and_archive(tmp_path)
    deltas = {d.case_id: d for d in run_golden_regression_suite(spec)}
    assert deltas["DE_50A_NR1_3_ROYALTY_10000"].old_total_tax_eur == Decimal("1582.50")
    assert deltas["DE_50A_NR1_3_ROYALTY_10000"].new_total_tax_eur == Decimal("1266.00")
    assert deltas["DE_50A_NR1_3_ROYALTY_10000"].delta_total_tax_eur == Decimal("-316.50")
    assert deltas["DE_50A_NR4_SUPERVISORY_BOARD_20000"].delta_total_tax_eur == Decimal("0.00")
    assert deltas["DE_50A_ABS2_S3_PERF_350_THRESHOLD_SENSITIVE"].old_total_tax_eur == Decimal("55.39")
    assert deltas["DE_50A_ABS2_S3_PERF_350_THRESHOLD_SENSITIVE"].new_total_tax_eur == Decimal("0.00")
    assert deltas["DE_50C_DTA_REDUCED_5PCT_10000"].delta_total_tax_eur == Decimal("0.00")


def test_hitl_approval_state_machine_and_review_packet(tmp_path: Path):
    spec, archive, diffs = _build_valid_spec_and_archive(tmp_path)
    summary = verify_change_spec(spec, archive)
    deltas = run_golden_regression_suite(spec)
    spec = spec.model_copy(update={"verification": summary, "golden_test_deltas": deltas})

    store = ApprovalStore(tmp_path / "approvals")
    rec = store.create_detected(spec)
    assert rec.state == ApprovalState.DETECTED

    # Illegal skip DETECTED -> DISPATCHED must raise
    with pytest.raises(ApprovalStateError):
        store.mark_dispatched(spec.spec_id, a2a_task_id="task-illegal")

    rec = store.mark_verified(spec)
    assert rec.state == ApprovalState.VERIFIED

    rec, packet_path = store.submit_for_human_approval(spec, diffs)
    assert rec.state == ApprovalState.PENDING_HUMAN_APPROVAL
    assert packet_path.exists()
    packet_md = packet_path.read_text(encoding="utf-8")
    assert "Quantified Parameter Delta" in packet_md
    assert "Official German Statutory Diff" in packet_md
    assert "Golden Regression Test Delta" in packet_md
    assert "12 Prozent" in packet_md

    rec, approved_spec = store.approve(spec, reviewer="counsel@example.de")
    assert rec.state == ApprovalState.APPROVED
    assert approved_spec.human_approval_id == rec.approval_id
    assert approved_spec.approved_by == "counsel@example.de"

    rec = store.mark_dispatched(spec.spec_id, a2a_task_id="task-123456")
    assert rec.state == ApprovalState.DISPATCHED
    assert rec.dispatched_task_id == "task-123456"
    assert len(rec.history) == 5
