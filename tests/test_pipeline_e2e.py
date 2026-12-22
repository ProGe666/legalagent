"""Full 4-layer pipeline and CLI integration tests."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from tax_legal_change.cli import app
from tax_legal_change.governance.approval import ApprovalState, ApprovalStore
from tax_legal_change.handoff.mock_config_agent_server import RunningMockA2AServer
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.pipeline import TaxLegalChangePipeline

FIXTURES = Path(__file__).parent / "fixtures"


def test_full_pipeline_e2e_happy_path(tmp_path: Path):
    archive = SnapshotArchive(tmp_path / "archive")
    store = ApprovalStore(tmp_path / "approvals")
    adapter = DeEstgXmlAdapter()
    pipeline = TaxLegalChangePipeline(archive=archive, approval_store=store)

    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())

    stage = pipeline.process_snapshots(
        adapter=adapter,
        baseline_snapshot=v1,
        amended_snapshot=v2,
    )
    assert stage.spec.verification is not None and stage.spec.verification.passed is True
    assert stage.approval_record.state == ApprovalState.PENDING_HUMAN_APPROVAL
    assert stage.review_packet_path is not None and stage.review_packet_path.exists()

    with RunningMockA2AServer() as server:
        dispatched_rec, approved_spec, task = pipeline.approve_and_dispatch(
            spec=stage.spec,
            reviewer="steuerberater.schmidt@example.de",
            downstream_agent_url=server.base_url,
        )
        assert dispatched_rec.state == ApprovalState.DISPATCHED
        assert dispatched_rec.dispatched_task_id == task.id
        assert task.status.state == "completed"
        assert approved_spec.idempotency_key in server.app.state.received_specs


def test_full_pipeline_halts_on_ambiguous_amendment(tmp_path: Path):
    archive = SnapshotArchive(tmp_path / "archive")
    store = ApprovalStore(tmp_path / "approvals")
    adapter = DeEstgXmlAdapter()
    pipeline = TaxLegalChangePipeline(archive=archive, approval_store=store)

    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2_amb = adapter.load_bytes((FIXTURES / "estg_50a_v2_ambiguous.xml").read_bytes())

    stage = pipeline.process_snapshots(
        adapter=adapter,
        baseline_snapshot=v1,
        amended_snapshot=v2_amb,
    )
    assert stage.spec.ambiguity.requires_legal_interpretation is True
    assert stage.spec.verification is not None and stage.spec.verification.passed is False
    assert stage.approval_record.state == ApprovalState.DETECTED
    assert stage.review_packet_path is None


def test_cli_export_schema_check_and_demo_e2e(tmp_path: Path):
    runner = CliRunner()

    res_check = runner.invoke(app, ["export-schema", "--check"])
    assert res_check.exit_code == 0, res_check.output

    res_demo = runner.invoke(app, ["demo-e2e", "--work-dir", str(tmp_path / "demo")])
    assert res_demo.exit_code == 0, res_demo.output
    assert "A2A Task Receipt" in res_demo.output
    assert "status=completed" in res_demo.output
    assert "STAGED_FOR_CONFIG_DEPLOY" in res_demo.output
