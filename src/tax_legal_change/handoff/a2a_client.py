"""Standards-compliant A2A (Agent2Agent) Client for Config-Update Agent handoff."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

import httpx

from tax_legal_change.handoff.a2a_models import (
    A2AMessage,
    A2ATask,
    AgentCard,
    DataPart,
    JsonRpcRequest,
    JsonRpcResponse,
    MessageSendParams,
)
from tax_legal_change.handoff.schema_export import SCHEMA_ID, validate_payload_against_schema
from tax_legal_change.models import AuthorityTier, TaxRuleChangeSpec


class A2ACompatibilityError(RuntimeError):
    """Raised when downstream AgentCard does not advertise required skill or schema compatibility."""


class A2ADispatchError(RuntimeError):
    """Raised when A2A JSON-RPC 2.0 dispatch fails or returns a JSON-RPC error."""


class A2AConfigHandoffClient:
    """A2A protocol client: discovers AgentCard, validates schema, sends JSON-RPC 2.0 message/send."""

    REQUIRED_SKILL_ID = "apply-tax-rule-change"

    def __init__(
        self,
        *,
        schema_path: Optional[Path | str] = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.schema_path = schema_path
        self.timeout_seconds = timeout_seconds

    def discover_agent_card(self, base_url: str) -> AgentCard:
        """Fetch GET /.well-known/agent-card.json from the downstream Config-Update Agent."""
        url = f"{base_url.rstrip('/')}/.well-known/agent-card.json"
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return AgentCard.model_validate(resp.json())

    def verify_agent_compatibility(self, card: AgentCard) -> None:
        """Verify downstream AgentCard supports JSON input, required skill, and matching schema_id."""
        if "application/json" not in card.defaultInputModes:
            raise A2ACompatibilityError(
                f"Agent '{card.name}' does not support application/json input mode"
            )
        matching_skills = [s for s in card.skills if s.id == self.REQUIRED_SKILL_ID]
        if not matching_skills:
            raise A2ACompatibilityError(
                f"Agent '{card.name}' does not expose required skill '{self.REQUIRED_SKILL_ID}'"
            )
        skill = matching_skills[0]
        supported_schemas = skill.metadata.get("supported_schema_ids", [])
        advertised_schema = skill.metadata.get("schema_id")
        if SCHEMA_ID != advertised_schema and SCHEMA_ID not in supported_schemas:
            raise A2ACompatibilityError(
                f"Agent '{card.name}' skill '{skill.id}' does not support schema_id '{SCHEMA_ID}'"
            )

    def send_change_spec(
        self,
        base_url: str,
        spec: TaxRuleChangeSpec,
        *,
        require_human_approval: bool = True,
    ) -> A2ATask:
        """Discover agent, validate TaxRuleChangeSpec against JSON Schema, and send A2A message/send."""
        if spec.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING or any(
            c.citation.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING for c in spec.changes
        ):
            raise A2ADispatchError(
                f"Refusing to dispatch {spec.spec_id}: TIER_3_EARLY_WARNING is awareness-only "
                "and is strictly blocked from A2A config-update dispatch."
            )

        if require_human_approval:
            if spec.verification is None or not spec.verification.passed:
                raise A2ADispatchError(
                    f"Refusing to dispatch {spec.spec_id}: Layer 3 verification has not passed."
                )
            if not spec.human_approval_id or not spec.approved_by:
                raise A2ADispatchError(
                    f"Refusing to dispatch {spec.spec_id}: HITL human approval is required prior to A2A handoff."
                )

        # Strict outgoing JSON Schema validation against schemas/tax_rule_change_spec.schema.json
        payload = spec.model_dump(mode="json")
        validate_payload_against_schema(payload, schema_path=self.schema_path)

        # 1. Agent discovery & compatibility check
        card = self.discover_agent_card(base_url)
        self.verify_agent_compatibility(card)

        # 2. Construct A2A JSON-RPC 2.0 message/send request with structured DataPart
        req_id = f"req-{uuid.uuid4().hex[:12]}"
        msg_id = f"msg-{uuid.uuid4().hex[:12]}"
        rpc_request = JsonRpcRequest(
            id=req_id,
            method="message/send",
            params=MessageSendParams(
                message=A2AMessage(
                    messageId=msg_id,
                    role="user",
                    parts=[
                        DataPart(
                            kind="data",
                            data=payload,
                            metadata={
                                "schema_id": SCHEMA_ID,
                                "idempotency_key": spec.idempotency_key,
                                "spec_id": spec.spec_id,
                                "jurisdiction": spec.jurisdiction,
                            },
                        )
                    ],
                ),
                metadata={
                    "skill_id": self.REQUIRED_SKILL_ID,
                    "idempotency_key": spec.idempotency_key,
                },
            ),
        )

        # 3. Send JSON-RPC 2.0 POST to card.url
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(
                card.url,
                json=rpc_request.model_dump(mode="json"),
                headers={"Content-Type": "application/json"},
            )

        try:
            rpc_resp = JsonRpcResponse.model_validate(resp.json())
        except Exception as exc:
            raise A2ADispatchError(
                f"Invalid JSON-RPC response from {card.url} (HTTP {resp.status_code}): {resp.text}"
            ) from exc

        if rpc_resp.error is not None:
            raise A2ADispatchError(
                f"Downstream A2A Config-Update Agent rejected request "
                f"(code={rpc_resp.error.code}): {rpc_resp.error.message} | data={rpc_resp.error.data}"
            )

        if resp.status_code >= 400 or rpc_resp.result is None:
            raise A2ADispatchError(
                f"Unexpected A2A response status={resp.status_code} without Task result"
            )

        return rpc_resp.result
