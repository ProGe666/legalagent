"""Pattern 3: Temporal-compatible durable HITL workflow activities, signals, and persistent runner."""

from tax_legal_change.workflows.durable_pipeline import (
    DispatchA2AActivity,
    DispatchA2AInput,
    DispatchA2AOutput,
    DurableWorkflowRunner,
    ExtractAndVerifyActivity,
    ExtractAndVerifyInput,
    ExtractAndVerifyOutput,
    HumanApprovalSignal,
    PollActivity,
    PollActivityInput,
    PollActivityOutput,
    SnapshotDiffPair,
    WorkflowExecutionState,
    WorkflowStatus,
)

__all__ = [
    "DispatchA2AActivity",
    "DispatchA2AInput",
    "DispatchA2AOutput",
    "DurableWorkflowRunner",
    "ExtractAndVerifyActivity",
    "ExtractAndVerifyInput",
    "ExtractAndVerifyOutput",
    "HumanApprovalSignal",
    "PollActivity",
    "PollActivityInput",
    "PollActivityOutput",
    "SnapshotDiffPair",
    "WorkflowExecutionState",
    "WorkflowStatus",
]
