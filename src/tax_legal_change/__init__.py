"""Tax Legal Change Monitoring & Quantifiable Config Update Handoff MVP.

Implements a 4-layer architecture starting with Germany EStG § 50a withholding tax:
1. ingestion/: Deterministic fetching, SHA-256 immutable archiving, XML/RSS/HTML parsing, structural diffs.
2. analysis/: Controlled extraction into strict Pydantic v2 TaxRuleChangeSpec (OpenAI-compatible + local deterministic).
3. governance/: Zero-hallucination verbatim verification, Decimal math & tier guardrails, ambiguity gate,
   golden § 50a regression simulations, and HITL approval state machine.
4. handoff/: Standards-compliant A2A (Agent2Agent) JSON-RPC 2.0 client & runnable mock Config-Update Agent server.
"""

from tax_legal_change.models import (
    AmbiguityAssessment,
    AuthorityTier,
    ChangeAction,
    GoldenTestDelta,
    LegalCitation,
    ParameterChangeItem,
    RateParameters,
    TaxCategory50a,
    TaxRuleChangeSpec,
    ThresholdParameters,
    VerificationSummary,
)

__all__ = [
    "AmbiguityAssessment",
    "AuthorityTier",
    "ChangeAction",
    "GoldenTestDelta",
    "LegalCitation",
    "ParameterChangeItem",
    "RateParameters",
    "TaxCategory50a",
    "TaxRuleChangeSpec",
    "ThresholdParameters",
    "VerificationSummary",
]
