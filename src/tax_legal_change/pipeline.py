"""End-to-end 4-layer orchestration pipeline connecting Ingestion, Analysis, Governance & A2A Handoff."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Optional

from tax_legal_change.analysis.de_50a_parser import DEFAULT_SOLZ_RATE
from tax_legal_change.analysis.extractor import RuleChangeExtractor, create_extractor
from tax_legal_change.governance.approval import ApprovalRecord, ApprovalStore
from tax_legal_change.governance.golden_tests import (
    Tax50aEngineConfig,
    run_golden_regression_suite,
)
from tax_legal_change.governance.verifier import verify_change_spec
from tax_legal_change.handoff.a2a_client import A2AConfigHandoffClient
from tax_legal_change.handoff.a2a_models import A2ATask
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.base import (
    JurisdictionSourceAdapter,
    RawSnapshot,
    SectionDiff,
)
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.models import TaxRuleChangeSpec


@dataclass
class PipelineStageResult:
    """Artifacts produced across Layers 1–3 prior to HITL approval and Layer 4 A2A dispatch."""

    baseline_snapshot: RawSnapshot
    amended_snapshot: RawSnapshot
    diffs: list[SectionDiff]
    spec: TaxRuleChangeSpec
    approval_record: ApprovalRecord
    review_packet_path: Optional[Path] = None


class TaxLegalChangePipeline:
    """Orchestrates deterministic ingestion -> extraction -> guardrails -> HITL -> A2A handoff."""

    def __init__(
        self,
        *,
        archive: SnapshotArchive,
        approval_store: ApprovalStore,
        extractor: Optional[RuleChangeExtractor] = None,
        a2a_client: Optional[A2AConfigHandoffClient] = None,
        baseline_config: Optional[Tax50aEngineConfig] = None,
    ) -> None:
        self.archive = archive
        self.approval_store = approval_store
        self.extractor = extractor or create_extractor(force_deterministic=True)
        self.a2a_client = a2a_client or A2AConfigHandoffClient()
        self.baseline_config = baseline_config or Tax50aEngineConfig()

    def process_snapshots(
        self,
        *,
        adapter: JurisdictionSourceAdapter,
        baseline_snapshot: RawSnapshot,
        amended_snapshot: RawSnapshot,
        solz_rate: Decimal = DEFAULT_SOLZ_RATE,
        default_effective_date: Optional[date] = None,
    ) -> PipelineStageResult:
        """Execute Layers 1 -> 2 -> 3 up to PENDING_HUMAN_APPROVAL (or halt if guardrails fail)."""
        # Layer 1: Archive immutable raw snapshots & compute structural section diffs
        self.archive.archive(baseline_snapshot)
        self.archive.archive(amended_snapshot)

        baseline_sections = adapter.parse_snapshot(baseline_snapshot)
        amended_sections = adapter.parse_snapshot(amended_snapshot)
        diffs = compute_section_diffs(
            baseline_sections,
            amended_sections,
            jurisdiction=adapter.jurisdiction,
        )
        if not diffs:
            raise ValueError("No statutory section differences detected between baseline and amended snapshots.")

        # Layer 2: Extract strictly typed TaxRuleChangeSpec
        spec = self.extractor.extract(
            diffs,
            solz_rate=solz_rate,
            default_effective_date=default_effective_date,
        )

        # Layer 3: Record DETECTED, run zero-hallucination guardrails & golden regression suite
        record = self.approval_store.create_detected(spec)
        verification = verify_change_spec(spec, self.archive)
        golden_deltas = run_golden_regression_suite(spec, baseline_config=self.baseline_config)
        spec = spec.model_copy(
            update={
                "verification": verification,
                "golden_test_deltas": golden_deltas,
            }
        )

        if not verification.passed:
            # Guardrails failed (verbatim, math, Tier 3, or ambiguity gate): halt progression!
            return PipelineStageResult(
                baseline_snapshot=baseline_snapshot,
                amended_snapshot=amended_snapshot,
                diffs=diffs,
                spec=spec,
                approval_record=record,
                review_packet_path=None,
            )

        self.approval_store.mark_verified(spec)
        record, packet_path = self.approval_store.submit_for_human_approval(spec, diffs)
        return PipelineStageResult(
            baseline_snapshot=baseline_snapshot,
            amended_snapshot=amended_snapshot,
            diffs=diffs,
            spec=spec,
            approval_record=record,
            review_packet_path=packet_path,
        )

    def approve_and_dispatch(
        self,
        *,
        spec: TaxRuleChangeSpec,
        reviewer: str,
        downstream_agent_url: str,
        approval_note: str = "Approved after German statutory diff and golden test review.",
    ) -> tuple[ApprovalRecord, TaxRuleChangeSpec, A2ATask]:
        """Complete HITL human approval and dispatch via Layer 4 A2A JSON-RPC 2.0 client."""
        _, approved_spec = self.approval_store.approve(
            spec,
            reviewer=reviewer,
            note=approval_note,
        )
        a2a_task = self.a2a_client.send_change_spec(
            downstream_agent_url,
            approved_spec,
            require_human_approval=True,
        )
        dispatched_record = self.approval_store.mark_dispatched(
            approved_spec.spec_id,
            a2a_task_id=a2a_task.id,
        )
        return dispatched_record, approved_spec, a2a_task
