"""Layer 4 tests: JSON Schema sync, real HTTP A2A client <-> mock server handoff, and invalid payload rejection."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tax_legal_change.analysis.extractor import DeterministicRuleExtractor
from tax_legal_change.governance.approval import ApprovalStore
from tax_legal_change.governance.golden_tests import run_golden_regression_suite
from tax_legal_change.governance.verifier import verify_change_spec
from tax_legal_change.handoff.a2a_client import A2AConfigHandoffClient, A2ADispatchError
from tax_legal_change.handoff.mock_config_agent_server import RunningMockA2AServer
from tax_legal_change.handoff.schema_export import (
    DEFAULT_SCHEMA_PATH,
    SCHEMA_ID,
    build_tax_rule_change_json_schema,
)
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.models import TaxRuleChangeSpec

FIXTURES = Path(__file__).parent / "fixtures"


def _prepare_approved_spec(tmp_path: Path) -> TaxRuleChangeSpec:
    archive = SnapshotArchive(tmp_path / "archive")
    store = ApprovalStore(tmp_path / "approvals")
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2)

    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2))
    spec = DeterministicRuleExtractor().extract(diffs)
    store.create_detected(spec)
    verification = verify_change_spec(spec, archive)
    deltas = run_golden_regression_suite(spec)
    spec = spec.model_copy(update={"verification": verification, "golden_test_deltas": deltas})
    store.mark_verified(spec)
    store.submit_for_human_approval(spec, diffs)
    _, approved_spec = store.approve(spec, reviewer="tax.director@example.de")
    return approved_spec


def test_exported_json_schema_is_present_and_in_sync():
    assert DEFAULT_SCHEMA_PATH.exists(), "schemas/tax_rule_change_spec.schema.json must be exported"
    on_disk = json.loads(DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    generated = build_tax_rule_change_json_schema()
    assert on_disk == generated
    assert on_disk["$id"] == SCHEMA_ID
    assert on_disk["additionalProperties"] is False


def test_real_end_to_end_a2a_http_handoff_and_idempotency(tmp_path: Path):
    """Real HTTP A2A test: client discovers AgentCard, validates schema, sends JSON-RPC 2.0 message/send."""
    approved_spec = _prepare_approved_spec(tmp_path)
    client = A2AConfigHandoffClient()

    with RunningMockA2AServer() as server:
        # 1. Verify /.well-known/agent-card.json discovery
        card = client.discover_agent_card(server.base_url)
        assert card.name == "tax-engine-config-update-agent"
        assert card.url == f"{server.base_url}/a2a"
        client.verify_agent_compatibility(card)

        # 2. Send approved TaxRuleChangeSpec via JSON-RPC 2.0
        task = client.send_change_spec(server.base_url, approved_spec)
        assert task.status.state == "completed"
        assert len(task.artifacts) == 1
        assert task.artifacts[0].name == "config-update-receipt"
        receipt_data = task.artifacts[0].parts[0].data
        assert receipt_data["schema_validated"] is True
        assert receipt_data["spec_id"] == approved_spec.spec_id
        assert receipt_data["idempotency_key"] == approved_spec.idempotency_key
        assert receipt_data["change_count"] == 2

        # 3. Idempotent replay returns identical A2A task ID
        replay_task = client.send_change_spec(server.base_url, approved_spec)
        assert replay_task.id == task.id


def test_negative_mock_a2a_server_rejects_invalid_json_schema_payload():
    """Negative guardrail test: invalid JSON payload MUST be rejected by the mock A2A Config-Update server."""
    with RunningMockA2AServer() as server:
        bad_rpc = {
            "jsonrpc": "2.0",
            "id": "req-invalid-001",
            "method": "message/send",
            "params": {
                "message": {
                    "kind": "message",
                    "messageId": "msg-invalid-001",
                    "role": "user",
                    "parts": [
                        {
                            "kind": "data",
                            "data": {
                                "schema_version": "1.0.0",
                                "spec_id": "BAD",
                                "jurisdiction": "GERMANY_INVALID_ISO",  # Violates ^[A-Z]{2}$
                                "unknown_hallucinated_field": True,  # Violates additionalProperties: false
                            },
                            "metadata": {
                                "schema_id": SCHEMA_ID,
                                "idempotency_key": "a" * 64,
                            },
                        }
                    ],
                }
            },
        }
        resp = httpx.post(f"{server.base_url}/a2a", json=bad_rpc, timeout=5.0)
        assert resp.status_code == 400
        body = resp.json()
        assert body["jsonrpc"] == "2.0"
        assert body["error"]["code"] == -32602
        assert "JSON Schema validation failed" in body["error"]["message"]


def test_negative_client_refuses_unapproved_spec(tmp_path: Path):
    """Client refuses to dispatch a spec that lacks human approval."""
    archive = SnapshotArchive(tmp_path / "archive")
    adapter = DeEstgXmlAdapter()
    v1 = adapter.load_bytes((FIXTURES / "estg_50a_v1.xml").read_bytes())
    v2 = adapter.load_bytes((FIXTURES / "estg_50a_v2_amended.xml").read_bytes())
    archive.archive(v1)
    archive.archive(v2)
    diffs = compute_section_diffs(adapter.parse_snapshot(v1), adapter.parse_snapshot(v2))
    unapproved_spec = DeterministicRuleExtractor().extract(diffs)

    client = A2AConfigHandoffClient()
    with RunningMockA2AServer() as server:
        with pytest.raises(A2ADispatchError):
            client.send_change_spec(server.base_url, unapproved_spec, require_human_approval=True)
