"""Golden Regression Test Suite for Germany EStG § 50a / § 50c / SolZG withholding tax."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from tax_legal_change.models import (
    GoldenTestDelta,
    TaxCategory50a,
    TaxRuleChangeSpec,
)

CENT = Decimal("0.01")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Tax50aEngineConfig:
    """Baseline Germany EStG § 50a + SolZG § 4 + § 50c DTA calculation parameters."""

    nr1_3_base_rate: Decimal = Decimal("0.15")
    nr4_base_rate: Decimal = Decimal("0.30")
    solz_rate: Decimal = Decimal("0.055")
    performance_exemption_threshold_eur: Decimal = Decimal("250.00")
    dta_reduced_cap_rate: Decimal = Decimal("0.05")

    def with_spec_applied(self, spec: TaxRuleChangeSpec) -> "Tax50aEngineConfig":
        """Apply quantifiable parameter changes from a TaxRuleChangeSpec to produce new engine config."""
        updated = self
        for change in spec.changes:
            if change.category in (
                TaxCategory50a.DE_ESTG_50A_ABS1_NR1_PERFORMANCE,
                TaxCategory50a.DE_ESTG_50A_ABS1_NR2_EXPLOITATION,
                TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
            ) and change.new_rates is not None:
                updated = replace(
                    updated,
                    nr1_3_base_rate=change.new_rates.base_wht_rate,
                    solz_rate=change.new_rates.solidarity_surcharge_rate,
                )
            elif change.category == TaxCategory50a.DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD and change.new_rates is not None:
                updated = replace(
                    updated,
                    nr4_base_rate=change.new_rates.base_wht_rate,
                    solz_rate=change.new_rates.solidarity_surcharge_rate,
                )
            elif change.category == TaxCategory50a.DE_ESTG_50A_ABS2_S3_EXEMPTION_THRESHOLD and change.new_threshold is not None:
                updated = replace(
                    updated,
                    performance_exemption_threshold_eur=change.new_threshold.threshold_amount,
                )
            elif change.category == TaxCategory50a.DE_SOLZG_4_SOLIDARITY_SURCHARGE and change.new_rates is not None:
                updated = replace(
                    updated,
                    solz_rate=change.new_rates.solidarity_surcharge_rate,
                )
        return updated


@dataclass(frozen=True)
class TaxCalculationResult:
    wht_eur: Decimal
    solz_eur: Decimal
    total_tax_eur: Decimal


def calculate_50a_tax(
    *,
    gross_amount_eur: Decimal,
    category: TaxCategory50a,
    config: Tax50aEngineConfig,
    has_50c_exemption_cert: bool = False,
    dta_cap_rate: Optional[Decimal] = None,
) -> TaxCalculationResult:
    """Deterministically compute German § 50a WHT + SolZ in exact Decimal EUR."""
    if gross_amount_eur <= Decimal("0"):
        return TaxCalculationResult(Decimal("0.00"), Decimal("0.00"), Decimal("0.00"))

    # § 50a Abs. 2 Satz 3: per-performance exemption threshold (applies to Abs. 1 Nr. 1 performances)
    if (
        category == TaxCategory50a.DE_ESTG_50A_ABS1_NR1_PERFORMANCE
        and gross_amount_eur <= config.performance_exemption_threshold_eur
    ):
        return TaxCalculationResult(Decimal("0.00"), Decimal("0.00"), Decimal("0.00"))

    # Determine domestic base rate
    if category == TaxCategory50a.DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD:
        base_rate = config.nr4_base_rate
    else:
        base_rate = config.nr1_3_base_rate

    domestic_wht = gross_amount_eur * base_rate
    domestic_solz = domestic_wht * config.solz_rate
    domestic_total = domestic_wht + domestic_solz

    # § 50c Abs. 2 Freistellungsbescheinigung / DTA reduced maximum withholding rate
    if has_50c_exemption_cert:
        effective_cap = dta_cap_rate if dta_cap_rate is not None else config.dta_reduced_cap_rate
        cap_total = gross_amount_eur * effective_cap
        if cap_total <= domestic_total:
            # Under German DTA relief (§ 50c), total WHT + SolZ cannot exceed the DTA ceiling
            return TaxCalculationResult(
                wht_eur=_q2(cap_total),
                solz_eur=Decimal("0.00"),
                total_tax_eur=_q2(cap_total),
            )

    wht_q = _q2(domestic_wht)
    solz_q = _q2(domestic_solz)
    return TaxCalculationResult(
        wht_eur=wht_q,
        solz_eur=solz_q,
        total_tax_eur=_q2(wht_q + solz_q),
    )


@dataclass(frozen=True)
class GoldenCase:
    case_id: str
    description: str
    category: TaxCategory50a
    gross_amount_eur: Decimal
    has_50c_exemption_cert: bool = False
    dta_cap_rate: Optional[Decimal] = None


DEFAULT_GOLDEN_CASES: tuple[GoldenCase, ...] = (
    GoldenCase(
        case_id="DE_50A_NR1_3_ROYALTY_10000",
        description="§ 50a Abs. 1 Nr. 3 cross-border software/IP royalty (EUR 10,000 gross; standard 15% + 5.5% SolZ = 15.825%)",
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
        gross_amount_eur=Decimal("10000.00"),
    ),
    GoldenCase(
        case_id="DE_50A_NR4_SUPERVISORY_BOARD_20000",
        description="§ 50a Abs. 1 Nr. 4 non-resident supervisory board fee (EUR 20,000 gross; standard 30% + 5.5% SolZ = 31.65%)",
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD,
        gross_amount_eur=Decimal("20000.00"),
    ),
    GoldenCase(
        case_id="DE_50A_ABS2_S3_PERF_250_EXEMPT",
        description="§ 50a Abs. 2 Satz 3 artistic performance at EUR 250 threshold boundary (exempt under €250 rule)",
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR1_PERFORMANCE,
        gross_amount_eur=Decimal("250.00"),
    ),
    GoldenCase(
        case_id="DE_50A_ABS2_S3_PERF_350_THRESHOLD_SENSITIVE",
        description="§ 50a Abs. 2 Satz 3 artistic performance at EUR 350 (taxable at €250 threshold; exempt if raised >= €350)",
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR1_PERFORMANCE,
        gross_amount_eur=Decimal("350.00"),
    ),
    GoldenCase(
        case_id="DE_50C_DTA_REDUCED_5PCT_10000",
        description="§ 50c Abs. 2 valid BZSt Freistellungsbescheinigung with 5% DTA royalty cap (EUR 10,000 gross)",
        category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
        gross_amount_eur=Decimal("10000.00"),
        has_50c_exemption_cert=True,
        dta_cap_rate=Decimal("0.05"),
    ),
)


def run_golden_regression_suite(
    spec: TaxRuleChangeSpec,
    *,
    baseline_config: Optional[Tax50aEngineConfig] = None,
    cases: tuple[GoldenCase, ...] = DEFAULT_GOLDEN_CASES,
) -> list[GoldenTestDelta]:
    """Run old-vs-new German § 50a tax simulations across representative golden test cases."""
    old_cfg = baseline_config or Tax50aEngineConfig()
    new_cfg = old_cfg.with_spec_applied(spec)

    deltas: list[GoldenTestDelta] = []
    for case in cases:
        old_res = calculate_50a_tax(
            gross_amount_eur=case.gross_amount_eur,
            category=case.category,
            config=old_cfg,
            has_50c_exemption_cert=case.has_50c_exemption_cert,
            dta_cap_rate=case.dta_cap_rate,
        )
        new_res = calculate_50a_tax(
            gross_amount_eur=case.gross_amount_eur,
            category=case.category,
            config=new_cfg,
            has_50c_exemption_cert=case.has_50c_exemption_cert,
            dta_cap_rate=case.dta_cap_rate,
        )
        deltas.append(
            GoldenTestDelta(
                case_id=case.case_id,
                description=case.description,
                gross_amount_eur=case.gross_amount_eur,
                old_wht_eur=old_res.wht_eur,
                old_solz_eur=old_res.solz_eur,
                old_total_tax_eur=old_res.total_tax_eur,
                new_wht_eur=new_res.wht_eur,
                new_solz_eur=new_res.solz_eur,
                new_total_tax_eur=new_res.total_tax_eur,
                delta_total_tax_eur=_q2(new_res.total_tax_eur - old_res.total_tax_eur),
            )
        )
    return deltas
