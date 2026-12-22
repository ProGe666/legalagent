"""Layer 4: Standards-Compliant A2A (Agent2Agent) Protocol Handoff & Mock Downstream Server."""

from tax_legal_change.handoff.a2a_client import (
    A2ACompatibilityError,
    A2AConfigHandoffClient,
    A2ADispatchError,
)
from tax_legal_change.handoff.a2a_models import (
    A2AMessage,
    A2ATask,
    AgentCapabilities,
    AgentCard,
    AgentSkill,
    Artifact,
    DataPart,
    JsonRpcError,
    JsonRpcRequest,
    JsonRpcResponse,
    TaskStatus,
    TextPart,
)
from tax_legal_change.handoff.mock_config_agent_server import (
    RunningMockA2AServer,
    create_mock_config_agent_app,
)
from tax_legal_change.handoff.schema_export import (
    DEFAULT_SCHEMA_PATH,
    SCHEMA_ID,
    build_tax_rule_change_json_schema,
    export_schema,
    load_schema,
    validate_payload_against_schema,
)

__all__ = [
    "A2ACompatibilityError",
    "A2AConfigHandoffClient",
    "A2ADispatchError",
    "A2AMessage",
    "A2ATask",
    "AgentCapabilities",
    "AgentCard",
    "AgentSkill",
    "Artifact",
    "DEFAULT_SCHEMA_PATH",
    "DataPart",
    "JsonRpcError",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "RunningMockA2AServer",
    "SCHEMA_ID",
    "TaskStatus",
    "TextPart",
    "build_tax_rule_change_json_schema",
    "create_mock_config_agent_app",
    "export_schema",
    "load_schema",
    "validate_payload_against_schema",
]
