"""Runnable A2A-compliant Mock Downstream Config-Update Agent Server."""

from __future__ import annotations

import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import jsonschema
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tax_legal_change.handoff.a2a_models import (
    A2AMessage,
    A2ATask,
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    Artifact,
    DataPart,
    JsonRpcError,
    JsonRpcResponse,
    TaskStatus,
    TextPart,
)
from tax_legal_change.handoff.schema_export import SCHEMA_ID, validate_payload_against_schema


def create_mock_config_agent_app(
    *,
    public_base_url: str = "http://127.0.0.1:8765",
    schema_path: Optional[Path | str] = None,
) -> FastAPI:
    """Create a FastAPI A2A-compliant downstream Config-Update Agent server."""
    app = FastAPI(title="Mock Tax Config-Update Agent (A2A)", version="1.0.0")

    # Store receipts keyed by idempotency_key for deterministic deduplication & inspection in tests
    app.state.received_specs: dict[str, dict[str, Any]] = {}
    app.state.tasks_by_idempotency_key: dict[str, A2ATask] = {}

    def _build_agent_card(request: Request) -> AgentCard:
        base = str(request.base_url).rstrip("/") if request else public_base_url.rstrip("/")
        return AgentCard(
            name="tax-engine-config-update-agent",
            description=(
                "Downstream Tax Engine Config-Update Agent that strictly validates incoming "
                "TaxRuleChangeSpec payloads against JSON Schema and stages parameter updates."
            ),
            url=f"{base}/a2a",
            version="1.0.0",
            protocolVersion="0.2.6",
            capabilities=AgentCapabilities(
                streaming=False,
                pushNotifications=False,
                stateTransitionHistory=True,
            ),
            defaultInputModes=["application/json"],
            defaultOutputModes=["application/json"],
            skills=[
                AgentSkill(
                    id="apply-tax-rule-change",
                    name="Apply Quantified Tax Rule Change",
                    description="Validate TaxRuleChangeSpec against strict JSON Schema and stage config PR/update.",
                    tags=["tax", "withholding-tax", "de-estg-50a", "config-update"],
                    inputModes=["application/json"],
                    outputModes=["application/json"],
                    metadata={
                        "schema_id": SCHEMA_ID,
                        "supported_schema_ids": [SCHEMA_ID],
                    },
                )
            ],
        )

    @app.get("/.well-known/agent-card.json")
    async def get_agent_card(request: Request) -> dict[str, Any]:
        return _build_agent_card(request).model_dump(mode="json")

    def _rpc_error(
        req_id: Optional[str],
        code: int,
        message: str,
        *,
        data: Optional[dict[str, Any]] = None,
        status_code: int = 400,
    ) -> JSONResponse:
        resp = JsonRpcResponse(
            id=req_id,
            error=JsonRpcError(code=code, message=message, data=data),
        )
        return JSONResponse(status_code=status_code, content=resp.model_dump(mode="json", exclude_none=True))

    @app.post("/a2a")
    @app.post("/")
    async def handle_json_rpc(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception as exc:
            return _rpc_error(None, -32700, f"Parse error: invalid JSON ({exc})", status_code=400)

        if not isinstance(body, dict):
            return _rpc_error(None, -32600, "Invalid Request: JSON body must be an object", status_code=400)

        req_id = body.get("id")
        if body.get("jsonrpc") != "2.0":
            return _rpc_error(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'", status_code=400)

        method = body.get("method")
        if method != "message/send":
            return _rpc_error(req_id, -32601, f"Method not found: {method!r}", status_code=400)

        params = body.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("message"), dict):
            return _rpc_error(req_id, -32602, "Invalid params: missing params.message object", status_code=400)

        parts = params["message"].get("parts")
        if not isinstance(parts, list) or not parts:
            return _rpc_error(req_id, -32602, "Invalid params: message.parts must be a non-empty list", status_code=400)

        data_parts = [p for p in parts if isinstance(p, dict) and p.get("kind") == "data"]
        if not data_parts:
            return _rpc_error(
                req_id,
                -32602,
                "Invalid params: message.parts must include a structured DataPart (kind='data')",
                status_code=400,
            )

        data_part = data_parts[0]
        metadata = data_part.get("metadata") or {}
        if metadata.get("schema_id") != SCHEMA_ID:
            return _rpc_error(
                req_id,
                -32602,
                f"Invalid params: unsupported or missing metadata.schema_id (expected {SCHEMA_ID})",
                data={"received_schema_id": metadata.get("schema_id")},
                status_code=400,
            )

        idempotency_key = metadata.get("idempotency_key")
        if not isinstance(idempotency_key, str) or len(idempotency_key) != 64:
            return _rpc_error(
                req_id,
                -32602,
                "Invalid params: metadata.idempotency_key must be a 64-char SHA-256 hex string",
                status_code=400,
            )

        spec_payload = data_part.get("data")
        if not isinstance(spec_payload, dict):
            return _rpc_error(req_id, -32602, "Invalid params: DataPart.data must be a JSON object", status_code=400)

        # Strict JSON Schema validation against schemas/tax_rule_change_spec.schema.json
        try:
            validate_payload_against_schema(spec_payload, schema_path=schema_path)
        except jsonschema.ValidationError as exc:
            return _rpc_error(
                req_id,
                -32602,
                "Invalid params: TaxRuleChangeSpec JSON Schema validation failed",
                data={
                    "validation_message": exc.message,
                    "json_path": list(exc.absolute_path),
                    "schema_path": list(exc.absolute_schema_path),
                },
                status_code=400,
            )

        # Idempotent replay handling
        if idempotency_key in app.state.tasks_by_idempotency_key:
            existing_task = app.state.tasks_by_idempotency_key[idempotency_key]
            resp = JsonRpcResponse(id=req_id, result=existing_task)
            return JSONResponse(status_code=200, content=resp.model_dump(mode="json", exclude_none=True))

        # Accept & stage config update receipt
        task_id = f"task-{uuid.uuid4().hex[:12]}"
        context_id = f"ctx-{uuid.uuid4().hex[:12]}"
        applied_keys = [c["parameter_key"] for c in spec_payload.get("changes", [])]
        receipt_data = {
            "status": "STAGED_FOR_CONFIG_DEPLOY",
            "spec_id": spec_payload["spec_id"],
            "idempotency_key": idempotency_key,
            "jurisdiction": spec_payload["jurisdiction"],
            "applied_parameter_keys": applied_keys,
            "change_count": len(applied_keys),
            "human_approval_id": spec_payload.get("human_approval_id"),
            "received_at": datetime.now(timezone.utc).isoformat(),
            "schema_validated": True,
        }

        task = A2ATask(
            id=task_id,
            contextId=context_id,
            status=TaskStatus(
                state="completed",
                message=A2AMessage(
                    messageId=f"msg-{uuid.uuid4().hex[:12]}",
                    role="agent",
                    parts=[
                        TextPart(
                            text=(
                                f"Validated and staged TaxRuleChangeSpec {spec_payload['spec_id']} "
                                f"({len(applied_keys)} parameter update(s))."
                            )
                        )
                    ],
                ),
            ),
            artifacts=[
                Artifact(
                    artifactId=f"art-{uuid.uuid4().hex[:10]}",
                    name="config-update-receipt",
                    description="Validated downstream tax engine configuration update receipt.",
                    parts=[
                        DataPart(
                            kind="data",
                            data=receipt_data,
                            metadata={"schema_id": SCHEMA_ID, "idempotency_key": idempotency_key},
                        )
                    ],
                )
            ],
        )

        app.state.received_specs[idempotency_key] = spec_payload
        app.state.tasks_by_idempotency_key[idempotency_key] = task

        resp = JsonRpcResponse(id=req_id, result=task)
        return JSONResponse(status_code=200, content=resp.model_dump(mode="json", exclude_none=True))

    return app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RunningMockA2AServer:
    """Context manager running the real FastAPI/uvicorn A2A server in a background thread."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: Optional[int] = None,
        schema_path: Optional[Path | str] = None,
    ) -> None:
        self.host = host
        self.port = port or _find_free_port()
        self.base_url = f"http://{self.host}:{self.port}"
        self.app = create_mock_config_agent_app(public_base_url=self.base_url, schema_path=schema_path)
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "RunningMockA2AServer":
        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,
            log_level="error",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        # Poll /.well-known/agent-card.json until server is ready
        deadline = time.monotonic() + 10.0
        card_url = f"{self.base_url}/.well-known/agent-card.json"
        while time.monotonic() < deadline:
            try:
                r = httpx.get(card_url, timeout=0.5)
                if r.status_code == 200:
                    return self
            except Exception:
                time.sleep(0.05)
        raise RuntimeError(f"Mock A2A server failed to start at {self.base_url}")

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
