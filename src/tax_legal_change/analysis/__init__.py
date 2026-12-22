"""Layer 2: Controlled Extraction into strict Pydantic v2 TaxRuleChangeSpec.

Supports both:
- OpenAICompatibleExtractor (structured JSON Schema output when OPENAI_API_KEY is configured)
- DeterministicRuleExtractor (offline, reproducible German § 50a/§ 50c/SolZG rule-backed extractor)
"""

from tax_legal_change.analysis.extractor import (
    DeterministicRuleExtractor,
    OpenAICompatibleExtractor,
    RuleChangeExtractor,
    create_extractor,
)

__all__ = [
    "DeterministicRuleExtractor",
    "OpenAICompatibleExtractor",
    "RuleChangeExtractor",
    "create_extractor",
]
