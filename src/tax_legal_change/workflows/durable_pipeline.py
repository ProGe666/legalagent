"""Pattern 3: Temporal-compatible Durable HITL Workflow & Activity Boundaries.

Design notes for direct `temporalio` mounting (zero business-logic changes required):
- Every activity input/output and signal payload is a pure JSON-serializable Pydantic v2 model.
- `PollActivity.run(PollActivityInput) -> PollActivityOutput` mounts directly onto `@activity.defn`.
- `ExtractAndVerifyActivity.run(ExtractAndVerifyInput) -> ExtractAndVerifyOutput` mounts directly onto `@activity.defn`.
- `DispatchA2AActivity.run(DispatchA2AInput) -> DispatchA2AOutput` mounts directly onto `@activity.defn`.
- `HumanApprovalSignal` mounts directly onto `@workflow.signal`, pausing the workflow durably at
  `WorkflowStatus.AWAITING_HUMAN_APPROVAL` until a tax counsel reviewer approves or rejects.
- `DurableWorkflowRunner` executes these exact boundaries in-process with JSON persistence to disk,
  allowing pause/resume across process restarts without requiring a live Temporal server.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.analysis.de_50a_parser import DEFAULT_SOLZ_RATE
from tax_legal_change.analysis.extractor import RuleChangeExtractor, create_extractor
from tax_legal_change.governance.approval import ApprovalStore, render_review_packet_markdown
from tax_legal_change.governance.golden_tests import (
    Tax50aEngineConfig,
    run_golden_regression_suite,
)
from tax_legal_change.governance.verifier import verify_change_spec
from tax_legal_change.handoff.a2a_client import A2AConfigHandoffClient
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.ingestion.registry import JurisdictionRegistry, build_default_registry
from tax_legal_change.ingestion.tier3_early_warning import enforce_tier3_awareness_only
from tax_legal_change.models import AuthorityTier, TaxRuleChangeSpec
from tax_legal_change.monitoring.poller import IncrementalMonitorPoller


class WorkflowStatus(str, Enum):
    """Durable workflow lifecycle states mirroring Temporal long-running HITL execution."""

    RUNNING = "RUNNING"
    COMPLETED_NO_CHANGE = "COMPLETED_NO_CHANGE"
    BLOCKED_BY_GUARDRAILS = "BLOCKED_BY_GUARDRAILS"
    AWAITING_HUMAN_APPROVAL = "AWAITING_HUMAN_APPROVAL"
    REJECTED_BY_HUMAN = "REJECTED_BY_HUMAN"
    COMPLETED_DISPATCHED = "COMPLETED_DISPATCHED"


class SnapshotDiffPair(BaseModel):
    """JSON-serializable reference to baseline & amended archived snapshots."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    jurisdiction: str
    authority_tier: AuthorityTier
    baseline_sha256: Optional[str] = None
    amended_sha256: str


class PollActivityInput(BaseModel):
    """Serializable input for `PollActivity`."""

    model_config = ConfigDict(extra="forbid")

    jurisdiction: str = "DE"
    state_dir: str
    out_dir: str
    offline_fixture_dir: Optional[str] = None
    alert_on_baseline: bool = False
    timeout_seconds: float = 20.0


class PollActivityOutput(BaseModel):
    """Serializable output of `PollActivity`."""

    model_config = ConfigDict(extra="forbid")

    jurisdiction: str
    changes_detected: bool
    early_warnings_detected: bool
    change_ids: list[str] = Field(default_factory=list)
    early_warnings: list[dict] = Field(default_factory=list)
    review_packet_paths: list[str] = Field(default_factory=list)
    diff_pairs: list[SnapshotDiffPair] = Field(default_factory=list)


class ExtractAndVerifyInput(BaseModel):
    """Serializable input for `ExtractAndVerifyActivity`."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    jurisdiction: str
    baseline_sha256: Optional[str] = None
    amended_sha256: str
    state_dir: str
    out_dir: str
    solz_rate: str = str(DEFAULT_SOLZ_RATE)


class ExtractAndVerifyOutput(BaseModel):
    """Serializable output of `ExtractAndVerifyActivity`."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    spec_id: str
    approval_id: str
    authority_tier: AuthorityTier
    verification_passed: bool
    verification_errors: list[str] = Field(default_factory=list)
    review_packet_path: Optional[str] = None
    spec_json: dict


class HumanApprovalSignal(BaseModel):
    """Temporal-compatible HITL workflow signal payload."""

    model_config = ConfigDict(extra="forbid")

    approved: bool
    reviewer: str = Field(..., min_length=1)
    comment: str = ""
    signaled_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class DispatchA2AInput(BaseModel):
    """Serializable input for `DispatchA2AActivity`."""

    model_config = ConfigDict(extra="forbid")

    spec_json: dict
    reviewer: str = Field(..., min_length=1)
    approval_comment: str = ""
    downstream_agent_url: str = Field(..., min_length=1)
    state_dir: str


class DispatchA2AOutput(BaseModel):
    """Serializable output of `DispatchA2AActivity`."""

    model_config = ConfigDict(extra="forbid")

    spec_id: str
    approval_id: str
    a2a_task_id: str
    a2a_status: str
    dispatched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkflowExecutionState(BaseModel):
    """Persisted JSON state for a single durable HITL workflow execution."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    jurisdiction: str
    state_dir: str
    out_dir: str
    status: WorkflowStatus = WorkflowStatus.RUNNING
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    poll_output: Optional[PollActivityOutput] = None
    extract_outputs: list[ExtractAndVerifyOutput] = Field(default_factory=list)
    human_signal: Optional[HumanApprovalSignal] = None
    dispatch_outputs: list[DispatchA2AOutput] = Field(default_factory=list)
    event_history: list[dict] = Field(default_factory=list)


class PollActivity:
    """Temporal-compatible Activity 1: Poll official legal sources incrementally."""

    def __init__(self, *, registry: Optional[JurisdictionRegistry] = None) -> None:
        self.registry = registry or build_default_registry()

    def run(self, inp: PollActivityInput) -> PollActivityOutput:
        poller = IncrementalMonitorPoller(
            state_dir=inp.state_dir,
            out_dir=inp.out_dir,
            registry=self.registry,
        )
        summary = poller.poll_once(
            jurisdiction=inp.jurisdiction,
            offline_fixture_dir=inp.offline_fixture_dir,
            alert_on_baseline=inp.alert_on_baseline,
            timeout_seconds=inp.timeout_seconds,
        )
        diff_pairs: list[SnapshotDiffPair] = []
        for sr in summary.source_results:
            if sr.status == "CHANGE_DETECTED" and sr.snapshot_sha256:
                diff_pairs.append(
                    SnapshotDiffPair(
                        source_id=sr.source_id,
                        jurisdiction=sr.jurisdiction,
                        authority_tier=sr.authority_tier,
                        baseline_sha256=sr.previous_snapshot_sha256,
                        amended_sha256=sr.snapshot_sha256,
                    )
                )
        return PollActivityOutput(
            jurisdiction=summary.jurisdiction,
            changes_detected=summary.changes_detected,
            early_warnings_detected=summary.early_warnings_detected,
            change_ids=summary.change_ids,
            early_warnings=summary.early_warnings,
            review_packet_paths=summary.review_packet_paths,
            diff_pairs=diff_pairs,
        )


class ExtractAndVerifyActivity:
    """Temporal-compatible Activity 2: Deterministic diff, extraction, Layer 3 guardrails & HITL packet."""

    def __init__(
        self,
        *,
        registry: Optional[JurisdictionRegistry] = None,
        extractor: Optional[RuleChangeExtractor] = None,
        baseline_config: Optional[Tax50aEngineConfig] = None,
    ) -> None:
        self.registry = registry or build_default_registry()
        self.extractor = extractor or create_extractor(force_deterministic=True)
        self.baseline_config = baseline_config or Tax50aEngineConfig()

    def run(self, inp: ExtractAndVerifyInput) -> ExtractAndVerifyOutput:
        source = self.registry.get_source_by_id(inp.source_id)
        if source is None:
            raise KeyError(f"Unknown source_id '{inp.source_id}' in JurisdictionRegistry")
        enforce_tier3_awareness_only(source.authority_tier, context=f"ExtractAndVerifyActivity:{inp.source_id}")

        state_root = Path(inp.state_dir)
        out_root = Path(inp.out_dir)
        out_root.mkdir(parents=True, exist_ok=True)

        archive = SnapshotArchive(state_root / "snapshots")
        approval_store = ApprovalStore(state_root / "approvals")

        amended_snap = archive.load(inp.amended_sha256)
        amended_sections = source.adapter.parse_snapshot(amended_snap)
        if inp.baseline_sha256 and archive.has_snapshot(inp.baseline_sha256):
            baseline_snap = archive.load(inp.baseline_sha256)
            baseline_sections = source.adapter.parse_snapshot(baseline_snap)
        else:
            baseline_sections = []

        diffs = compute_section_diffs(
            baseline_sections,
            amended_sections,
            jurisdiction=inp.jurisdiction,
        )
        if not diffs:
            raise ValueError(
                f"No section diffs found for {inp.source_id} between {inp.baseline_sha256} and {inp.amended_sha256}"
            )

        spec = self.extractor.extract(diffs, solz_rate=Decimal(inp.solz_rate))
        record = approval_store.create_detected(spec)
        verification = verify_change_spec(spec, archive)
        golden_deltas = run_golden_regression_suite(spec, baseline_config=self.baseline_config)
        spec = spec.model_copy(
            update={
                "verification": verification,
                "golden_test_deltas": golden_deltas,
            }
        )

        if verification.passed:
            approval_store.mark_verified(spec)
            record, _ = approval_store.submit_for_human_approval(spec, diffs)

        review_md = render_review_packet_markdown(spec, diffs, record.approval_id)
        packet_path = out_root / f"{spec.spec_id}_review.md"
        packet_path.write_text(review_md, encoding="utf-8")

        return ExtractAndVerifyOutput(
            source_id=inp.source_id,
            spec_id=spec.spec_id,
            approval_id=record.approval_id,
            authority_tier=spec.authority_tier,
            verification_passed=verification.passed,
            verification_errors=verification.errors,
            review_packet_path=str(packet_path),
            spec_json=spec.model_dump(mode="json"),
        )


class DispatchA2AActivity:
    """Temporal-compatible Activity 3: Record HITL approval & dispatch via Layer 4 A2A JSON-RPC 2.0."""

    def __init__(self, *, a2a_client: Optional[A2AConfigHandoffClient] = None) -> None:
        self.a2a_client = a2a_client or A2AConfigHandoffClient()

    def run(self, inp: DispatchA2AInput) -> DispatchA2AOutput:
        spec = TaxRuleChangeSpec.model_validate(inp.spec_json)
        enforce_tier3_awareness_only(spec.authority_tier, context=f"DispatchA2AActivity:{spec.spec_id}")

        approval_store = ApprovalStore(Path(inp.state_dir) / "approvals")
        _, approved_spec = approval_store.approve(
            spec,
            reviewer=inp.reviewer,
            note=inp.approval_comment or "Approved via durable HITL workflow signal.",
        )
        task = self.a2a_client.send_change_spec(
            inp.downstream_agent_url,
            approved_spec,
            require_human_approval=True,
        )
        dispatched = approval_store.mark_dispatched(
            approved_spec.spec_id,
            a2a_task_id=task.id,
        )
        return DispatchA2AOutput(
            spec_id=approved_spec.spec_id,
            approval_id=dispatched.approval_id,
            a2a_task_id=task.id,
            a2a_status=task.status.state,
        )


class DurableWorkflowRunner:
    """In-process persistent runner executing Temporal-compatible activities with pause/resume HITL signals."""

    def __init__(
        self,
        workflow_dir: Path | str,
        *,
        registry: Optional[JurisdictionRegistry] = None,
        extractor: Optional[RuleChangeExtractor] = None,
        a2a_client: Optional[A2AConfigHandoffClient] = None,
        baseline_config: Optional[Tax50aEngineConfig] = None,
    ) -> None:
        self.workflow_dir = Path(workflow_dir)
        self.workflow_dir.mkdir(parents=True, exist_ok=True)
        self.registry = registry or build_default_registry()
        self.poll_activity = PollActivity(registry=self.registry)
        self.extract_activity = ExtractAndVerifyActivity(
            registry=self.registry,
            extractor=extractor,
            baseline_config=baseline_config,
        )
        self.dispatch_activity = DispatchA2AActivity(a2a_client=a2a_client)

    def _workflow_path(self, workflow_id: str) -> Path:
        return self.workflow_dir / f"{workflow_id}.workflow.json"

    def _save(self, state: WorkflowExecutionState) -> None:
        state.updated_at = datetime.now(timezone.utc)
        path = self._workflow_path(state.workflow_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(state.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)

    def get_state(self, workflow_id: str) -> WorkflowExecutionState:
        path = self._workflow_path(workflow_id)
        if not path.exists():
            raise FileNotFoundError(f"Workflow '{workflow_id}' not found in {self.workflow_dir}")
        return WorkflowExecutionState.model_validate_json(path.read_text(encoding="utf-8"))

    def _record_event(self, state: WorkflowExecutionState, event_type: str, detail: dict) -> None:
        state.event_history.append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event_type": event_type,
                "detail": detail,
            }
        )

    def start_poll_workflow(
        self,
        *,
        jurisdiction: str = "DE",
        state_dir: Path | str,
        out_dir: Path | str,
        offline_fixture_dir: Optional[Path | str] = None,
        alert_on_baseline: bool = False,
        workflow_id: Optional[str] = None,
    ) -> WorkflowExecutionState:
        """Start a durable workflow: PollActivity -> ExtractAndVerifyActivity -> pause at AWAITING_HUMAN_APPROVAL."""
        wf_id = workflow_id or f"wf-{jurisdiction.lower()}-{uuid.uuid4().hex[:10]}"
        state = WorkflowExecutionState(
            workflow_id=wf_id,
            jurisdiction=jurisdiction.upper(),
            state_dir=str(state_dir),
            out_dir=str(out_dir),
            status=WorkflowStatus.RUNNING,
        )
        self._record_event(state, "WORKFLOW_STARTED", {"jurisdiction": state.jurisdiction})
        self._save(state)

        poll_out = self.poll_activity.run(
            PollActivityInput(
                jurisdiction=state.jurisdiction,
                state_dir=state.state_dir,
                out_dir=state.out_dir,
                offline_fixture_dir=str(offline_fixture_dir) if offline_fixture_dir else None,
                alert_on_baseline=alert_on_baseline,
            )
        )
        state.poll_output = poll_out
        self._record_event(
            state,
            "POLL_ACTIVITY_COMPLETED",
            {
                "changes_detected": poll_out.changes_detected,
                "change_ids": poll_out.change_ids,
                "early_warning_count": len(poll_out.early_warnings),
            },
        )

        if not poll_out.diff_pairs:
            state.status = WorkflowStatus.COMPLETED_NO_CHANGE
            self._save(state)
            return state

        return self._run_extract_and_pause(state, poll_out.diff_pairs)

    def start_from_snapshots(
        self,
        *,
        source_id: str,
        jurisdiction: str = "DE",
        baseline_sha256: Optional[str],
        amended_sha256: str,
        state_dir: Path | str,
        out_dir: Path | str,
        workflow_id: Optional[str] = None,
    ) -> WorkflowExecutionState:
        """Start a durable workflow directly from archived snapshot digests (e.g. webhook-triggered)."""
        source = self.registry.get_source_by_id(source_id)
        if source is None:
            raise KeyError(f"Unknown source_id '{source_id}' in JurisdictionRegistry")
        enforce_tier3_awareness_only(source.authority_tier, context=f"start_from_snapshots:{source_id}")

        wf_id = workflow_id or f"wf-{jurisdiction.lower()}-{uuid.uuid4().hex[:10]}"
        state = WorkflowExecutionState(
            workflow_id=wf_id,
            jurisdiction=jurisdiction.upper(),
            state_dir=str(state_dir),
            out_dir=str(out_dir),
            status=WorkflowStatus.RUNNING,
        )
        self._record_event(state, "WORKFLOW_STARTED", {"source_id": source_id})
        self._save(state)

        pair = SnapshotDiffPair(
            source_id=source_id,
            jurisdiction=state.jurisdiction,
            authority_tier=source.authority_tier,
            baseline_sha256=baseline_sha256,
            amended_sha256=amended_sha256,
        )
        return self._run_extract_and_pause(state, [pair])

    def _run_extract_and_pause(
        self,
        state: WorkflowExecutionState,
        pairs: list[SnapshotDiffPair],
    ) -> WorkflowExecutionState:
        any_verified = False
        for pair in pairs:
            ext_out = self.extract_activity.run(
                ExtractAndVerifyInput(
                    source_id=pair.source_id,
                    jurisdiction=pair.jurisdiction,
                    baseline_sha256=pair.baseline_sha256,
                    amended_sha256=pair.amended_sha256,
                    state_dir=state.state_dir,
                    out_dir=state.out_dir,
                )
            )
            state.extract_outputs.append(ext_out)
            self._record_event(
                state,
                "EXTRACT_AND_VERIFY_COMPLETED",
                {
                    "spec_id": ext_out.spec_id,
                    "verification_passed": ext_out.verification_passed,
                    "review_packet_path": ext_out.review_packet_path,
                },
            )
            if ext_out.verification_passed:
                any_verified = True

        if not any_verified:
            state.status = WorkflowStatus.BLOCKED_BY_GUARDRAILS
            self._record_event(state, "WORKFLOW_BLOCKED_BY_GUARDRAILS", {})
        else:
            state.status = WorkflowStatus.AWAITING_HUMAN_APPROVAL
            self._record_event(state, "WORKFLOW_PAUSED_AWAITING_HUMAN_APPROVAL", {})

        self._save(state)
        return state

    def submit_human_signal(
        self,
        workflow_id: str,
        *,
        approved: bool,
        reviewer: str,
        comment: str = "",
        downstream_agent_url: Optional[str] = None,
    ) -> WorkflowExecutionState:
        """Deliver a `HumanApprovalSignal` to a paused workflow, resuming into A2A dispatch or rejection."""
        state = self.get_state(workflow_id)
        if state.status != WorkflowStatus.AWAITING_HUMAN_APPROVAL:
            raise RuntimeError(
                f"Cannot signal workflow '{workflow_id}': expected status "
                f"{WorkflowStatus.AWAITING_HUMAN_APPROVAL.value}, got {state.status.value}"
            )

        signal = HumanApprovalSignal(approved=approved, reviewer=reviewer, comment=comment)
        state.human_signal = signal
        self._record_event(
            state,
            "HUMAN_APPROVAL_SIGNAL_RECEIVED",
            {"approved": approved, "reviewer": reviewer, "comment": comment},
        )

        verified_outputs = [o for o in state.extract_outputs if o.verification_passed]
        if not approved:
            approval_store = ApprovalStore(Path(state.state_dir) / "approvals")
            for ext_out in verified_outputs:
                approval_store.reject(
                    ext_out.spec_id,
                    reviewer=reviewer,
                    reason=comment or "Rejected by human tax counsel via durable workflow signal.",
                )
            state.status = WorkflowStatus.REJECTED_BY_HUMAN
            self._record_event(state, "WORKFLOW_REJECTED", {"reviewer": reviewer})
            self._save(state)
            return state

        if not downstream_agent_url:
            raise ValueError("downstream_agent_url is required when approving a durable workflow for A2A dispatch.")

        for ext_out in verified_outputs:
            dispatch_out = self.dispatch_activity.run(
                DispatchA2AInput(
                    spec_json=ext_out.spec_json,
                    reviewer=reviewer,
                    approval_comment=comment,
                    downstream_agent_url=downstream_agent_url,
                    state_dir=state.state_dir,
                )
            )
            state.dispatch_outputs.append(dispatch_out)
            self._record_event(
                state,
                "DISPATCH_A2A_COMPLETED",
                {
                    "spec_id": dispatch_out.spec_id,
                    "a2a_task_id": dispatch_out.a2a_task_id,
                    "a2a_status": dispatch_out.a2a_status,
                },
            )

        state.status = WorkflowStatus.COMPLETED_DISPATCHED
        self._save(state)
        return state
