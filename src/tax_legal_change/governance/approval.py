"""HITL Approval State Machine & Human-Readable Markdown Review Packet Generator."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.ingestion.base import SectionDiff
from tax_legal_change.models import TaxRuleChangeSpec


class ApprovalState(str, Enum):
    """Strict HITL approval workflow states."""

    DETECTED = "DETECTED"
    VERIFIED = "VERIFIED"
    PENDING_HUMAN_APPROVAL = "PENDING_HUMAN_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    DISPATCHED = "DISPATCHED"


_ALLOWED_TRANSITIONS: dict[ApprovalState, set[ApprovalState]] = {
    ApprovalState.DETECTED: {ApprovalState.VERIFIED, ApprovalState.REJECTED},
    ApprovalState.VERIFIED: {ApprovalState.PENDING_HUMAN_APPROVAL, ApprovalState.REJECTED},
    ApprovalState.PENDING_HUMAN_APPROVAL: {ApprovalState.APPROVED, ApprovalState.REJECTED},
    ApprovalState.APPROVED: {ApprovalState.DISPATCHED},
    ApprovalState.REJECTED: set(),
    ApprovalState.DISPATCHED: set(),
}


class ApprovalStateError(RuntimeError):
    """Raised on illegal HITL state machine transition or unverified promotion."""


class ApprovalAuditEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    from_state: Optional[ApprovalState] = None
    to_state: ApprovalState
    actor: str
    note: str = ""


class ApprovalRecord(BaseModel):
    """Persisted governance record tracking a TaxRuleChangeSpec through HITL approval to dispatch."""

    model_config = ConfigDict(extra="forbid")

    approval_id: str
    spec_id: str
    idempotency_key: str
    state: ApprovalState = ApprovalState.DETECTED
    review_packet_path: Optional[str] = None
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    dispatched_task_id: Optional[str] = None
    dispatched_at: Optional[datetime] = None
    history: list[ApprovalAuditEvent] = Field(default_factory=list)


def render_review_packet_markdown(
    spec: TaxRuleChangeSpec,
    diffs: list[SectionDiff],
    approval_id: str,
) -> str:
    """Generate a human-readable Markdown HITL review packet with German diff, parameter deltas, and golden tests."""
    lines: list[str] = [
        f"# Tax Legal Change Review Packet — `{spec.spec_id}`",
        "",
        "## 1. Governance Summary",
        f"- **Approval ID**: `{approval_id}`",
        f"- **Jurisdiction / Regime**: `{spec.jurisdiction}` — {spec.statutory_regime}",
        f"- **Authority Tier**: `{spec.authority_tier.value}`",
        f"- **Idempotency Key**: `{spec.idempotency_key}`",
        f"- **Baseline Snapshot SHA-256**: `{spec.previous_snapshot_sha256 or 'N/A'}`",
        f"- **New Snapshot SHA-256**: `{spec.source_snapshot_sha256}`",
        f"- **Detected At (UTC)**: `{spec.detected_at.isoformat()}`",
        "",
    ]

    if spec.verification is not None:
        v = spec.verification
        lines.extend(
            [
                "## 2. Automated Guardrail Verification",
                f"- **Overall Passed**: `{'PASS' if v.passed else 'FAIL'}`",
                f"- **Verbatim Citations Verified**: `{v.verbatim_citations_verified}`",
                f"- **Deterministic Decimal Math Checks**: `{v.math_checks_passed}`",
                f"- **Authority Tier Eligible**: `{v.authority_tier_eligible}`",
                f"- **Ambiguity Gate Passed**: `{v.ambiguity_gate_passed}`",
            ]
        )
        if v.warnings:
            lines.append("- **Warnings**:")
            for w in v.warnings:
                lines.append(f"  - {w}")
        if v.errors:
            lines.append("- **Blocking Errors**:")
            for err in v.errors:
                lines.append(f"  - {err}")
        lines.append("")

    lines.extend(
        [
            "## 3. Quantified Parameter Delta",
            "",
            "| Parameter Key | Action | Old Value | New Value | Effective From | Section |",
            "|---|---|---|---|---|---|",
        ]
    )
    for ch in spec.changes:
        if ch.new_rates is not None:
            old_val = (
                f"Base {ch.old_rates.base_wht_rate * 100}% / Combined {ch.old_rates.effective_combined_rate * 100}%"
                if ch.old_rates
                else "N/A"
            )
            new_val = (
                f"Base {ch.new_rates.base_wht_rate * 100}% / Combined {ch.new_rates.effective_combined_rate * 100}%"
            )
        elif ch.new_threshold is not None:
            old_val = (
                f"{ch.old_threshold.threshold_amount} {ch.old_threshold.currency} ({ch.old_threshold.per_unit})"
                if ch.old_threshold
                else "N/A"
            )
            new_val = (
                f"{ch.new_threshold.threshold_amount} {ch.new_threshold.currency} ({ch.new_threshold.per_unit})"
            )
        else:
            old_val = "N/A"
            new_val = "Manual Review"
        lines.append(
            f"| `{ch.parameter_key}` | `{ch.action.value}` | {old_val} | {new_val} | "
            f"`{ch.effective_from.isoformat()}` | {ch.citation.law_code} {ch.citation.section} |"
        )

    lines.extend(["", "### Verbatim German Citations", ""])
    for ch in spec.changes:
        lines.append(f"- **{ch.citation.law_code} {ch.citation.section}** (`{ch.citation.snapshot_sha256[:12]}...`):")
        lines.append(f"  > {ch.citation.verbatim_quote_de}")
        lines.append(f"  - *Rationale*: {ch.rationale_en}")

    lines.extend(["", "## 4. Official German Statutory Diff", ""])
    for diff in diffs:
        lines.append(f"### {diff.law_code} {diff.section_id} ({diff.change_type})")
        lines.append("```diff")
        lines.append(diff.unified_diff or "(No unified diff lines)")
        lines.append("```")
        lines.append("")

    if spec.golden_test_deltas:
        lines.extend(
            [
                "## 5. Golden Regression Test Delta (Germany § 50a Simulation)",
                "",
                "| Case ID | Gross (EUR) | Old Tax (EUR) | New Tax (EUR) | Delta (EUR) |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for gt in spec.golden_test_deltas:
            lines.append(
                f"| `{gt.case_id}` | {gt.gross_amount_eur} | {gt.old_total_tax_eur} | "
                f"{gt.new_total_tax_eur} | {gt.delta_total_tax_eur:+} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 6. Human Sign-Off",
            "- [ ] Verified verbatim German statutory text against BMJ / BGBl publication",
            "- [ ] Confirmed effective date and transitional applicability",
            "- [ ] Approved golden test calculation deltas for downstream Config-Update Agent dispatch",
            "",
        ]
    )
    return "\n".join(lines)


class ApprovalStore:
    """File-backed HITL Approval State Machine store."""

    def __init__(self, root_dir: Path | str) -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _record_path(self, spec_id: str) -> Path:
        return self.root_dir / f"{spec_id}.approval.json"

    def _packet_path(self, spec_id: str) -> Path:
        return self.root_dir / f"{spec_id}_review_packet.md"

    def _save(self, record: ApprovalRecord) -> None:
        self._record_path(record.spec_id).write_text(
            json.dumps(record.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )

    def load(self, spec_id: str) -> ApprovalRecord:
        path = self._record_path(spec_id)
        if not path.exists():
            raise FileNotFoundError(f"No approval record found for spec_id={spec_id}")
        return ApprovalRecord.model_validate_json(path.read_text(encoding="utf-8"))

    def create_detected(self, spec: TaxRuleChangeSpec) -> ApprovalRecord:
        approval_id = f"APR-{uuid.uuid4().hex[:10].upper()}"
        record = ApprovalRecord(
            approval_id=approval_id,
            spec_id=spec.spec_id,
            idempotency_key=spec.idempotency_key,
            state=ApprovalState.DETECTED,
            history=[
                ApprovalAuditEvent(
                    from_state=None,
                    to_state=ApprovalState.DETECTED,
                    actor="system:layer1_ingestion",
                    note=f"Detected legal change from snapshot {spec.source_snapshot_sha256[:12]}",
                )
            ],
        )
        self._save(record)
        return record

    def _transition(
        self,
        record: ApprovalRecord,
        target: ApprovalState,
        *,
        actor: str,
        note: str = "",
    ) -> ApprovalRecord:
        if target not in _ALLOWED_TRANSITIONS[record.state]:
            raise ApprovalStateError(
                f"Illegal approval state transition for {record.spec_id}: "
                f"{record.state.value} -> {target.value}"
            )
        record.history.append(
            ApprovalAuditEvent(
                from_state=record.state,
                to_state=target,
                actor=actor,
                note=note,
            )
        )
        record.state = target
        self._save(record)
        return record

    def mark_verified(self, spec: TaxRuleChangeSpec) -> ApprovalRecord:
        record = self.load(spec.spec_id)
        if spec.verification is None or not spec.verification.passed:
            errs = "; ".join(spec.verification.errors) if spec.verification else "Verification not executed"
            raise ApprovalStateError(
                f"Cannot transition {spec.spec_id} to VERIFIED because guardrails failed: {errs}"
            )
        return self._transition(
            record,
            ApprovalState.VERIFIED,
            actor="system:layer3_verifier",
            note="All verbatim, math, tier, and ambiguity guardrails passed.",
        )

    def submit_for_human_approval(
        self,
        spec: TaxRuleChangeSpec,
        diffs: list[SectionDiff],
    ) -> tuple[ApprovalRecord, Path]:
        record = self.load(spec.spec_id)
        md = render_review_packet_markdown(spec, diffs, record.approval_id)
        packet_path = self._packet_path(spec.spec_id)
        packet_path.write_text(md, encoding="utf-8")
        record.review_packet_path = str(packet_path)
        record = self._transition(
            record,
            ApprovalState.PENDING_HUMAN_APPROVAL,
            actor="system:layer3_hitl_gate",
            note=f"Generated HITL review packet at {packet_path.name}",
        )
        return record, packet_path

    def approve(
        self,
        spec: TaxRuleChangeSpec,
        *,
        reviewer: str,
        note: str = "Approved after German statutory & golden test review.",
    ) -> tuple[ApprovalRecord, TaxRuleChangeSpec]:
        if not reviewer.strip():
            raise ApprovalStateError("Reviewer identity is required to approve a TaxRuleChangeSpec.")
        if spec.verification is None or not spec.verification.passed:
            raise ApprovalStateError("Cannot approve a TaxRuleChangeSpec that did not pass verification.")
        record = self.load(spec.spec_id)
        now = datetime.now(timezone.utc)
        record.approved_by = reviewer
        record.approved_at = now
        record = self._transition(
            record,
            ApprovalState.APPROVED,
            actor=reviewer,
            note=note,
        )
        updated_spec = spec.model_copy(
            update={
                "human_approval_id": record.approval_id,
                "approved_by": reviewer,
                "approved_at": now,
            }
        )
        return record, updated_spec

    def reject(self, spec_id: str, *, reviewer: str, reason: str) -> ApprovalRecord:
        record = self.load(spec_id)
        record.rejection_reason = reason
        return self._transition(
            record,
            ApprovalState.REJECTED,
            actor=reviewer,
            note=f"Rejected: {reason}",
        )

    def mark_dispatched(self, spec_id: str, *, a2a_task_id: str) -> ApprovalRecord:
        record = self.load(spec_id)
        record.dispatched_task_id = a2a_task_id
        record.dispatched_at = datetime.now(timezone.utc)
        return self._transition(
            record,
            ApprovalState.DISPATCHED,
            actor="system:layer4_a2a_client",
            note=f"Dispatched via A2A protocol; downstream task_id={a2a_task_id}",
        )
