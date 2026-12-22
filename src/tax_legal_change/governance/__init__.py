"""Layer 3: Zero-Hallucination Guardrails, Golden § 50a Regression Tests & HITL Approval Gate."""

from tax_legal_change.governance.approval import (
    ApprovalRecord,
    ApprovalState,
    ApprovalStateError,
    ApprovalStore,
    render_review_packet_markdown,
)
from tax_legal_change.governance.golden_tests import (
    Tax50aEngineConfig,
    calculate_50a_tax,
    run_golden_regression_suite,
)
from tax_legal_change.governance.verifier import verify_change_spec

__all__ = [
    "ApprovalRecord",
    "ApprovalState",
    "ApprovalStateError",
    "ApprovalStore",
    "Tax50aEngineConfig",
    "calculate_50a_tax",
    "render_review_packet_markdown",
    "run_golden_regression_suite",
    "verify_change_spec",
]
