"""Strict Pydantic v2 domain models for TaxRuleChangeSpec and related governance objects."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AuthorityTier(str, Enum):
    """Legal authority hierarchy governing whether a source may drive config updates."""

    TIER_1_STATUTE = "TIER_1_STATUTE"
    TIER_2_ADMIN_GUIDANCE = "TIER_2_ADMIN_GUIDANCE"
    TIER_3_EARLY_WARNING = "TIER_3_EARLY_WARNING"


class ChangeAction(str, Enum):
    """Quantifiable configuration mutation action for downstream Config-Update Agents."""

    UPDATE_RATE = "UPDATE_RATE"
    UPDATE_THRESHOLD = "UPDATE_THRESHOLD"
    UPDATE_EXEMPTION_RULE = "UPDATE_EXEMPTION_RULE"
    NO_CONFIG_CHANGE = "NO_CONFIG_CHANGE"
    HOLD_FOR_LEGAL_REVIEW = "HOLD_FOR_LEGAL_REVIEW"


class TaxCategory50a(str, Enum):
    """German EStG § 50a / § 50c / SolZG parameter categories."""

    DE_ESTG_50A_ABS1_NR1_PERFORMANCE = "DE_ESTG_50A_ABS1_NR1_PERFORMANCE"
    DE_ESTG_50A_ABS1_NR2_EXPLOITATION = "DE_ESTG_50A_ABS1_NR2_EXPLOITATION"
    DE_ESTG_50A_ABS1_NR3_ROYALTIES = "DE_ESTG_50A_ABS1_NR3_ROYALTIES"
    DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD = "DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD"
    DE_ESTG_50A_ABS2_S3_EXEMPTION_THRESHOLD = "DE_ESTG_50A_ABS2_S3_EXEMPTION_THRESHOLD"
    DE_ESTG_50C_EXEMPTION_DTA = "DE_ESTG_50C_EXEMPTION_DTA"
    DE_SOLZG_4_SOLIDARITY_SURCHARGE = "DE_SOLZG_4_SOLIDARITY_SURCHARGE"


class LegalCitation(BaseModel):
    """Traceable primary-source citation with verbatim German quote and SHA-256 provenance."""

    model_config = ConfigDict(extra="forbid")

    law_code: str = Field(..., min_length=1, description="Statute or guidance identifier, e.g. 'EStG', 'SolZG 1995', 'BMF-Schreiben'.")
    section: str = Field(..., min_length=1, description="Pinpoint statutory section, e.g. '§ 50a Abs. 2 Satz 1'.")
    source_url: str = Field(..., min_length=1, description="Official primary source URL.")
    snapshot_sha256: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 hex digest of the archived immutable raw official snapshot.",
    )
    authority_tier: AuthorityTier
    verbatim_quote_de: str = Field(
        ...,
        min_length=5,
        description="Exact German legal excerpt verified against the archived raw snapshot.",
    )
    published_date: Optional[date] = Field(
        default=None,
        description="Official publication or amendment stand date (ISO 8601).",
    )


class RateParameters(BaseModel):
    """Exact Decimal representation of German WHT + Solidarity Surcharge rates."""

    model_config = ConfigDict(extra="forbid")

    base_wht_rate: Decimal = Field(
        ...,
        ge=Decimal("0"),
        le=Decimal("1"),
        description="Base withholding tax rate as decimal fraction (e.g. 0.15 for 15%).",
    )
    solidarity_surcharge_rate: Decimal = Field(
        ...,
        ge=Decimal("0"),
        le=Decimal("1"),
        description="Solidarity surcharge rate applied to base WHT (e.g. 0.055 for 5.5%).",
    )
    effective_combined_rate: Decimal = Field(
        ...,
        ge=Decimal("0"),
        le=Decimal("1"),
        description="Combined effective withholding rate = base_wht_rate * (1 + solidarity_surcharge_rate).",
    )


class ThresholdParameters(BaseModel):
    """Exact Decimal representation of statutory monetary thresholds (e.g., § 50a Abs. 2 Satz 3 €250)."""

    model_config = ConfigDict(extra="forbid")

    threshold_amount: Decimal = Field(
        ...,
        ge=Decimal("0"),
        description="Monetary threshold amount in specified currency.",
    )
    currency: str = Field(
        default="EUR",
        pattern=r"^[A-Z]{3}$",
        description="ISO 4217 currency code.",
    )
    per_unit: str = Field(
        ...,
        min_length=1,
        description="Threshold applicability unit, e.g. 'per_performance' or 'per_calendar_year'.",
    )


class ParameterChangeItem(BaseModel):
    """Single atomic, quantifiable tax rule parameter change."""

    model_config = ConfigDict(extra="forbid")

    parameter_key: str = Field(
        ...,
        pattern=r"^[a-z0-9_]+(\.[a-z0-9_]+)+$",
        description="Canonical dot-delimited config key consumed by downstream tax engine.",
    )
    category: TaxCategory50a
    action: ChangeAction
    old_rates: Optional[RateParameters] = None
    new_rates: Optional[RateParameters] = None
    old_threshold: Optional[ThresholdParameters] = None
    new_threshold: Optional[ThresholdParameters] = None
    effective_from: date = Field(..., description="ISO 8601 effective start date.")
    effective_until: Optional[date] = Field(
        default=None,
        description="Optional ISO 8601 effective end date.",
    )
    citation: LegalCitation
    rationale_en: str = Field(
        ...,
        min_length=5,
        description="Concise English technical summary of the statutory change.",
    )

    @field_validator("effective_until")
    @classmethod
    def _validate_date_range(cls, v: Optional[date], info) -> Optional[date]:
        effective_from = info.data.get("effective_from")
        if v is not None and effective_from is not None and v < effective_from:
            raise ValueError("effective_until must be on or after effective_from")
        return v


class AmbiguityAssessment(BaseModel):
    """Explicit ambiguity gate preventing automated dispatch when legal interpretation is needed."""

    model_config = ConfigDict(extra="forbid")

    requires_legal_interpretation: bool = Field(
        default=False,
        description="True when statutory wording is ambiguous, conditional, or unquantifiable without counsel.",
    )
    ambiguity_flags: list[str] = Field(
        default_factory=list,
        description="Machine-readable flags describing detected ambiguities.",
    )
    blocking_reason: Optional[str] = Field(
        default=None,
        description="Human-readable explanation if automated progression is halted.",
    )


class VerificationSummary(BaseModel):
    """Deterministic Layer 3 guardrail verification outcome."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    verbatim_citations_verified: bool
    math_checks_passed: bool
    authority_tier_eligible: bool
    ambiguity_gate_passed: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class GoldenTestDelta(BaseModel):
    """Old-vs-new German § 50a withholding tax simulation result for a golden regression case."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    description: str
    gross_amount_eur: Decimal
    old_wht_eur: Decimal
    old_solz_eur: Decimal
    old_total_tax_eur: Decimal
    new_wht_eur: Decimal
    new_solz_eur: Decimal
    new_total_tax_eur: Decimal
    delta_total_tax_eur: Decimal


class TaxRuleChangeSpec(BaseModel):
    """Strict, A2A-transmissible specification for quantifiable tax configuration updates."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0.0"] = "1.0.0"
    spec_id: str = Field(..., min_length=4, description="Unique identifier for this tax rule change specification.")
    idempotency_key: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="Deterministic SHA-256 idempotency key for downstream Config-Update Agent deduplication.",
    )
    jurisdiction: str = Field(
        default="DE",
        pattern=r"^[A-Z]{2}$",
        description="ISO 3166-1 alpha-2 jurisdiction code.",
    )
    tax_domain: Literal["WITHHOLDING_TAX"] = "WITHHOLDING_TAX"
    statutory_regime: str = Field(
        default="EStG § 50a / § 50c / § 50d / SolZG",
        description="Applicable statutory tax regime.",
    )
    authority_tier: AuthorityTier
    detected_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="UTC timestamp when the legal change was detected.",
    )
    source_snapshot_sha256: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 hex digest of the new official snapshot.",
    )
    previous_snapshot_sha256: Optional[str] = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 hex digest of the baseline snapshot compared against.",
    )
    changes: list[ParameterChangeItem] = Field(
        ...,
        min_length=1,
        description="List of atomic parameter changes derived from the legal diff.",
    )
    ambiguity: AmbiguityAssessment = Field(default_factory=AmbiguityAssessment)
    verification: Optional[VerificationSummary] = None
    golden_test_deltas: list[GoldenTestDelta] = Field(default_factory=list)
    human_approval_id: Optional[str] = None
    approved_by: Optional[str] = None
    approved_at: Optional[datetime] = None
