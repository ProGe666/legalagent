"""Layer 2 tests: deterministic extraction, ambiguity detection, and extractor factory."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from tax_legal_change.analysis.extractor import (
    DeterministicRuleExtractor,
    OpenAICompatibleExtractor,
    create_extractor,
)
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.models import ChangeAction, TaxCategory50a

FIXTURES = Path(__file__).parent / "fixtures"


def test_deterministic_extractor_extracts_exact_decimal_rates_and_threshold():
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2))

    extractor = DeterministicRuleExtractor()
    spec = extractor.extract(diffs)

    assert spec.jurisdiction == "DE"
    assert not spec.ambiguity.requires_legal_interpretation
    assert len(spec.changes) == 2

    rate_change = next(c for c in spec.changes if c.action == ChangeAction.UPDATE_RATE)
    assert rate_change.category == TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES
    assert rate_change.old_rates is not None
    assert rate_change.old_rates.base_wht_rate == Decimal("0.15")
    assert rate_change.old_rates.effective_combined_rate == Decimal("0.15825")
    assert rate_change.new_rates is not None
    assert rate_change.new_rates.base_wht_rate == Decimal("0.12")
    assert rate_change.new_rates.solidarity_surcharge_rate == Decimal("0.055")
    assert rate_change.new_rates.effective_combined_rate == Decimal("0.1266")
    assert rate_change.effective_from == date(2027, 1, 1)
    assert "12 Prozent" in rate_change.citation.verbatim_quote_de

    thresh_change = next(c for c in spec.changes if c.action == ChangeAction.UPDATE_THRESHOLD)
    assert thresh_change.old_threshold is not None
    assert thresh_change.old_threshold.threshold_amount == Decimal("250")
    assert thresh_change.new_threshold is not None
    assert thresh_change.new_threshold.threshold_amount == Decimal("500")
    assert thresh_change.new_threshold.currency == "EUR"
    assert "500 Euro" in thresh_change.citation.verbatim_quote_de


def test_deterministic_extractor_flags_ambiguous_wording():
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2_amb = adapter.load_bytes((FIXTURES / "estg_50a_v2_ambiguous.xml").read_bytes())
    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2_amb))

    spec = DeterministicRuleExtractor().extract(diffs)
    assert spec.ambiguity.requires_legal_interpretation is True
    assert "DISCRETIONARY_STANDARD_BILLIGES_ERMESSEN" in spec.ambiguity.ambiguity_flags
    assert "DEFERRED_TO_SECONDARY_REGULATION" in spec.ambiguity.ambiguity_flags
    assert all(c.action == ChangeAction.HOLD_FOR_LEGAL_REVIEW for c in spec.changes)


def test_create_extractor_switches_on_openai_api_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert isinstance(create_extractor(), DeterministicRuleExtractor)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy-key")
    assert isinstance(create_extractor(), OpenAICompatibleExtractor)
    assert isinstance(create_extractor(force_deterministic=True), DeterministicRuleExtractor)
