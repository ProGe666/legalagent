"""Standards-compliant A2A (Agent2Agent) protocol models over JSON-RPC 2.0."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field


class AgentSkill(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str
    description: str
    tags: list[str] = Field(default_factory=list)
    inputModes: list[str] = Field(default_factory=lambda: ["application/json"])
    outputModes: list[str] = Field(default_factory=lambda: ["application/json"])
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentCapabilities(BaseModel):
    model_config = ConfigDict(extra="allow")

    streaming: bool = False
    pushNotifications: bool = False
    stateTransitionHistory: bool = True


class AgentCard(BaseModel):
    """A2A discovery card served at GET /.well-known/agent-card.json."""

    model_config = ConfigDict(extra="allow")

    name: str
    description: str
    url: str
    version: str
    protocolVersion: str = "0.2.6"
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    defaultInputModes: list[str] = Field(default_factory=lambda: ["application/json"])
    defaultOutputModes: list[str] = Field(default_factory=lambda: ["application/json"])
    skills: list[AgentSkill] = Field(default_factory=list)


class DataPart(BaseModel):
    """A2A structured JSON data part carrying a TaxRuleChangeSpec + metadata."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["data"] = "data"
    data: dict[str, Any]
    metadata: dict[str, Any] = Field(default_factory=dict)


class TextPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["text"] = "text"
    text: str


MessagePart = Union[DataPart, TextPart]


class A2AMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["message"] = "message"
    messageId: str
    role: Literal["user", "agent"] = "user"
    parts: list[MessagePart]


class MessageSendParams(BaseModel):
    model_config = ConfigDict(extra="allow")

    message: A2AMessage
    metadata: dict[str, Any] = Field(default_factory=dict)


class JsonRpcRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jsonrpc: Literal["2.0"] = "2.0"
    id: str
    method: Literal["message/send"] = "message/send"
    params: MessageSendParams


class TaskStatus(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: Literal["submitted", "working", "input-required", "completed", "failed", "canceled"]
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    message: Optional[A2AMessage] = None


class Artifact(BaseModel):
    model_config = ConfigDict(extra="allow")

    artifactId: str
    name: str
    description: Optional[str] = None
    parts: list[MessagePart] = Field(default_factory=list)


class A2ATask(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: Literal["task"] = "task"
    id: str
    contextId: str
    status: TaskStatus
    artifacts: list[Artifact] = Field(default_factory=list)


class JsonRpcError(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: int
    message: str
    data: Optional[dict[str, Any]] = None


class JsonRpcResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    jsonrpc: Literal["2.0"] = "2.0"
    id: Optional[str] = None
    result: Optional[A2ATask] = None
    error: Optional[JsonRpcError] = None
