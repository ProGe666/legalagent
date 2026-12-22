"""Pattern 3 tests: Durable Temporal-compatible HITL workflow & Tier-3 Early Warning governance blocks."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tax_legal_change.analysis.extractor import DeterministicRuleExtractor
from tax_legal_change.governance.approval import ApprovalState, ApprovalStore
from tax_legal_change.governance.verifier import (
    enforce_non_tier3_dispatch_policy,
    verify_change_spec,
)
from tax_legal_change.handoff.a2a_client import A2AConfigHandoffClient, A2ADispatchError
from tax_legal_change.handoff.mock_config_agent_server import RunningMockA2AServer
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.ingestion.tier3_early_warning import (
    Tier3DispatchBlockedError,
    Tier3EarlyWarningAdapter,
)
from tax_legal_change.models import AuthorityTier
from tax_legal_change.monitoring.poller import IncrementalMonitorPoller
from tax_legal_change.workflows.durable_pipeline import (
    DurableWorkflowRunner,
    ExtractAndVerifyActivity,
    ExtractAndVerifyInput,
    WorkflowStatus,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _seed_v1_and_v2_snapshots(state_dir: Path) -> tuple[str, str]:
    archive = SnapshotArchive(state_dir / "snapshots")
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2)
    return v1.sha256, v2.sha256


def test_durable_workflow_pause_restart_approve_signal_and_a2a_dispatch(tmp_path: Path):
    """Pause at AWAITING_HUMAN_APPROVAL, reload from disk on a fresh runner, approve -> A2A dispatch."""
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"
    wf_dir = tmp_path / "workflows"
    v1_sha, v2_sha = _seed_v1_and_v2_snapshots(state_dir)

    runner_1 = DurableWorkflowRunner(wf_dir)
    paused = runner_1.start_from_snapshots(
        workflow_id="wf-de-50a-approve-01",
        source_id="de_bmj_estg_xml",
        jurisdiction="DE",
        baseline_sha256=v1_sha,
        amended_sha256=v2_sha,
        state_dir=state_dir,
        out_dir=out_dir,
    )
    assert paused.status == WorkflowStatus.AWAITING_HUMAN_APPROVAL
    assert len(paused.extract_outputs) == 1
    assert paused.extract_outputs[0].verification_passed is True
    assert Path(paused.extract_outputs[0].review_packet_path).exists()

    # Simulate process restart: instantiate a brand-new DurableWorkflowRunner pointing to wf_dir
    runner_2 = DurableWorkflowRunner(wf_dir)
    reloaded = runner_2.get_state("wf-de-50a-approve-01")
    assert reloaded.status == WorkflowStatus.AWAITING_HUMAN_APPROVAL

    with RunningMockA2AServer() as server:
        completed = runner_2.submit_human_signal(
            "wf-de-50a-approve-01",
            approved=True,
            reviewer="steuerberater.weber@example.de",
            comment="Verified against BGBl. I and approved golden deltas.",
            downstream_agent_url=server.base_url,
        )
        assert completed.status == WorkflowStatus.COMPLETED_DISPATCHED
        assert completed.human_signal is not None and completed.human_signal.approved is True
        assert len(completed.dispatch_outputs) == 1
        assert completed.dispatch_outputs[0].a2a_status == "completed"

        spec_id = completed.dispatch_outputs[0].spec_id
        approval_rec = ApprovalStore(state_dir / "approvals").load(spec_id)
        assert approval_rec.state == ApprovalState.DISPATCHED
        assert len(server.app.state.received_specs) == 1


def test_durable_workflow_human_rejection_path(tmp_path: Path):
    """Submitting approved=False transitions workflow to REJECTED_BY_HUMAN with zero A2A dispatch."""
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"
    wf_dir = tmp_path / "workflows"
    v1_sha, v2_sha = _seed_v1_and_v2_snapshots(state_dir)

    runner = DurableWorkflowRunner(wf_dir)
    paused = runner.start_from_snapshots(
        workflow_id="wf-de-50a-reject-01",
        source_id="de_bmj_estg_xml",
        jurisdiction="DE",
        baseline_sha256=v1_sha,
        amended_sha256=v2_sha,
        state_dir=state_dir,
        out_dir=out_dir,
    )
    assert paused.status == WorkflowStatus.AWAITING_HUMAN_APPROVAL

    rejected = runner.submit_human_signal(
        "wf-de-50a-reject-01",
        approved=False,
        reviewer="tax.counsel@example.de",
        comment="Transitional effective date still pending Bundesrat confirmation.",
    )
    assert rejected.status == WorkflowStatus.REJECTED_BY_HUMAN
    assert rejected.dispatch_outputs == []
    assert rejected.human_signal is not None and rejected.human_signal.approved is False

    spec_id = rejected.extract_outputs[0].spec_id
    approval_rec = ApprovalStore(state_dir / "approvals").load(spec_id)
    assert approval_rec.state == ApprovalState.REJECTED
    assert "Bundesrat" in (approval_rec.rejection_reason or "")


def test_durable_workflow_poll_activity_integration_and_ambiguous_block(tmp_path: Path):
    """DurableWorkflowRunner works end-to-end with PollActivity and halts on ambiguous wording."""
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"
    wf_dir = tmp_path / "workflows"

    shutil.copy(FIXTURES / "estg_50a_v1.xml", fixtures_dir / "de_bmj_estg_xml.xml")
    runner = DurableWorkflowRunner(wf_dir)

    # First poll initializes baseline -> COMPLETED_NO_CHANGE
    wf_base = runner.start_poll_workflow(
        jurisdiction="DE",
        state_dir=state_dir,
        out_dir=out_dir,
        offline_fixture_dir=fixtures_dir,
    )
    assert wf_base.status == WorkflowStatus.COMPLETED_NO_CHANGE

    # Ambiguous update -> BLOCKED_BY_GUARDRAILS (cannot be signaled to approve)
    shutil.copy(FIXTURES / "estg_50a_v2_ambiguous.xml", fixtures_dir / "de_bmj_estg_xml.xml")
    wf_amb = runner.start_poll_workflow(
        jurisdiction="DE",
        state_dir=state_dir,
        out_dir=out_dir,
        offline_fixture_dir=fixtures_dir,
    )
    assert wf_amb.status == WorkflowStatus.BLOCKED_BY_GUARDRAILS
    with pytest.raises(RuntimeError):
        runner.submit_human_signal(
            wf_amb.workflow_id,
            approved=True,
            reviewer="counsel@example.de",
            downstream_agent_url="http://127.0.0.1:9999",
        )


def test_tier3_early_warning_adapter_and_strict_dispatch_blocks(tmp_path: Path):
    """Tier-3 RSS/JSON feeds produce EarlyWarningAlert awareness records and are strictly blocked from dispatch."""
    adapter = Tier3EarlyWarningAdapter(
        jurisdiction="DE",
        source_id="de_tier3_early_warning",
        source_name="Big4 & Legislative Bill Tracker (DE)",
    )

    json_feed = json.dumps(
        {
            "items": [
                {
                    "id": "bill-2026-jstg-50a",
                    "title": "Referentenentwurf Jahressteuergesetz 2027: Mögliche Anpassung § 50a EStG",
                    "summary": "Entwurf diskutiert Quellensteuer-Satz und Freigrenze nach § 50a EStG.",
                    "url": "https://tax-news.example/de/jstg-2027-50a",
                    "published_date": "2026-12-20",
                },
                {
                    "id": "unrelated-sports-01",
                    "title": "Unrelated corporate event announcement",
                    "summary": "Nothing related to tax.",
                    "url": "https://tax-news.example/de/other",
                    "published_date": "2026-12-19",
                },
            ]
        }
    ).encode("utf-8")

    snap = adapter.load_bytes(json_feed, content_type="application/json")
    alerts = adapter.extract_alerts(snap)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING
    assert alert.dispatch_eligible is False
    assert "50a" in alert.matched_keywords

    # 1. Layer 3 governance helper hard-blocks EarlyWarningAlert
    with pytest.raises(Tier3DispatchBlockedError):
        enforce_non_tier3_dispatch_policy(alert)

    # 2. ExtractAndVerifyActivity hard-blocks Tier-3 source
    with pytest.raises(Tier3DispatchBlockedError):
        ExtractAndVerifyActivity().run(
            ExtractAndVerifyInput(
                source_id="de_tier3_early_warning",
                jurisdiction="DE",
                baseline_sha256=None,
                amended_sha256=snap.sha256,
                state_dir=str(tmp_path / "state"),
                out_dir=str(tmp_path / "reports"),
            )
        )

    # 3. Poll-once writes Tier-3 alerts ONLY to `early_warnings` and NEVER to `change_ids`
    fixtures_dir = tmp_path / "t3_fixtures"
    fixtures_dir.mkdir()
    (fixtures_dir / "de_tier3_early_warning.json").write_bytes(json_feed)
    poller = IncrementalMonitorPoller(state_dir=tmp_path / "p_state", out_dir=tmp_path / "p_reports")
    summary = poller.poll_once(
        jurisdiction="DE",
        offline_fixture_dir=fixtures_dir,
        alert_on_baseline=True,
    )
    assert summary.changes_detected is False
    assert summary.change_ids == []
    assert summary.early_warnings_detected is True
    assert len(summary.early_warnings) == 1
    assert summary.early_warnings[0]["authority_tier"] == "TIER_3_EARLY_WARNING"
    assert summary.early_warnings[0]["dispatch_eligible"] is False

    # 4. Even if someone forcefully crafts a TIER_3_EARLY_WARNING TaxRuleChangeSpec,
    #    both Layer 3 verifier AND Layer 4 A2A client block dispatch (even with require_human_approval=False).
    archive = SnapshotArchive(tmp_path / "a_archive")
    estg = DeEstgXmlAdapter()
    v1 = estg.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = estg.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2)
    diffs = compute_section_diffs(estg.parse_snapshot(v1), estg.parse_snapshot(v2))
    spec = DeterministicRuleExtractor().extract(diffs)
    tier3_spec = spec.model_copy(update={"authority_tier": AuthorityTier.TIER_3_EARLY_WARNING})

    v_res = verify_change_spec(tier3_spec, archive)
    assert v_res.passed is False
    assert v_res.authority_tier_eligible is False

    with pytest.raises(Tier3DispatchBlockedError):
        enforce_non_tier3_dispatch_policy(tier3_spec)

    with pytest.raises(A2ADispatchError, match="TIER_3_EARLY_WARNING"):
        A2AConfigHandoffClient().send_change_spec(
            "http://127.0.0.1:9999",
            tier3_spec,
            require_human_approval=False,
        )
