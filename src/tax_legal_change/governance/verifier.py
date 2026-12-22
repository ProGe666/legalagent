"""Deterministic Layer 3 Zero-Hallucination Guardrails & Verifier."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal

from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import _render_element_text, extract_xml_bytes
from tax_legal_change.ingestion.tier3_early_warning import (
    EarlyWarningAlert,
    Tier3DispatchBlockedError,
    enforce_tier3_awareness_only,
)
from tax_legal_change.models import (
    AuthorityTier,
    ChangeAction,
    RateParameters,
    TaxRuleChangeSpec,
    VerificationSummary,
)


def enforce_non_tier3_dispatch_policy(obj: TaxRuleChangeSpec | EarlyWarningAlert) -> None:
    """Layer 3 hard governance gate blocking Tier-3 early warnings from config-update dispatch."""
    if isinstance(obj, EarlyWarningAlert):
        raise Tier3DispatchBlockedError(
            f"Blocked EarlyWarningAlert {obj.alert_id}: TIER_3_EARLY_WARNING is awareness-only "
            "and can never be converted into a dispatchable TaxRuleChangeSpec or sent via A2A."
        )
    enforce_tier3_awareness_only(obj.authority_tier, context=f"spec_id={obj.spec_id}")
    for change in obj.changes:
        enforce_tier3_awareness_only(
            change.citation.authority_tier,
            context=f"spec_id={obj.spec_id}, parameter_key={change.parameter_key}",
        )

MIN_VALID_DATE = date(1950, 1, 1)
MAX_VALID_DATE = date(2100, 12, 31)


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def _extract_searchable_snapshot_texts(raw_bytes: bytes) -> list[str]:
    """Build whitespace-normalized verbatim corpora directly from archived official raw bytes."""
    candidates: list[str] = []

    # 1. Extract XML bytes if ZIP-wrapped; otherwise keep raw bytes
    payload_bytes = extract_xml_bytes(raw_bytes)
    raw_decoded = payload_bytes.decode("utf-8", errors="replace")
    candidates.append(_normalize_whitespace(raw_decoded))

    # 2. If valid XML (BMJ statute XML / RSS), also flatten element text deterministically
    try:
        root = ET.fromstring(payload_bytes)
        flattened_spaced = _normalize_whitespace(_render_element_text(root))
        flattened_raw = _normalize_whitespace("".join(root.itertext()))
        candidates.append(flattened_spaced)
        candidates.append(flattened_raw)
    except ET.ParseError:
        pass

    return candidates


def _check_rate_parameters(label: str, rates: RateParameters, errors: list[str]) -> bool:
    ok = True
    for field_name, val in (
        ("base_wht_rate", rates.base_wht_rate),
        ("solidarity_surcharge_rate", rates.solidarity_surcharge_rate),
        ("effective_combined_rate", rates.effective_combined_rate),
    ):
        if val < Decimal("0") or val > Decimal("1"):
            errors.append(f"{label}.{field_name}={val} out of bounds [0, 1]")
            ok = False

    expected_combined = rates.base_wht_rate * (Decimal("1") + rates.solidarity_surcharge_rate)
    if rates.effective_combined_rate != expected_combined:
        errors.append(
            f"{label}: effective_combined_rate ({rates.effective_combined_rate}) != "
            f"base_wht_rate ({rates.base_wht_rate}) * (1 + solidarity_surcharge_rate ({rates.solidarity_surcharge_rate})) "
            f"= {expected_combined}"
        )
        ok = False
    return ok


def verify_change_spec(
    spec: TaxRuleChangeSpec,
    archive: SnapshotArchive,
) -> VerificationSummary:
    """Run all deterministic Layer 3 zero-hallucination guardrails on a TaxRuleChangeSpec.

    Checks enforced:
    1. Verbatim Citation Verification against immutable archived raw snapshot (whitespace-normalized substring).
    2. Deterministic Decimal Math & Rate Bounds (`0 <= rate <= 1`, exact combined rate formula).
    3. ISO Date sanity checks.
    4. Authority Tier enforcement (TIER_3_EARLY_WARNING can NEVER pass for config update dispatch).
    5. Ambiguity Gate (`requires_legal_interpretation` or `ambiguity_flags` halts automatic progression).
    """
    errors: list[str] = []
    warnings: list[str] = []

    verbatim_ok = True
    math_ok = True
    authority_ok = True
    ambiguity_ok = True

    # 1. Authority Tier check (spec-level & citation-level)
    if spec.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING:
        authority_ok = False
        errors.append(
            "Authority tier TIER_3_EARLY_WARNING is early-warning only and can NEVER trigger config updates."
        )
    elif spec.authority_tier == AuthorityTier.TIER_2_ADMIN_GUIDANCE:
        warnings.append(
            "Authority tier TIER_2_ADMIN_GUIDANCE requires human tax counsel verification of statutory basis."
        )

    # Cache extracted snapshot corpora by SHA-256 to avoid repeated XML parsing
    corpus_cache: dict[str, list[str]] = {}

    def _get_corpora(sha256: str) -> list[str] | None:
        if sha256 in corpus_cache:
            return corpus_cache[sha256]
        if not archive.has_snapshot(sha256):
            return None
        raw = archive.get_raw_bytes(sha256)
        corpora = _extract_searchable_snapshot_texts(raw)
        corpus_cache[sha256] = corpora
        return corpora

    if not archive.has_snapshot(spec.source_snapshot_sha256):
        verbatim_ok = False
        errors.append(
            f"Spec source_snapshot_sha256={spec.source_snapshot_sha256} does not exist in immutable archive."
        )

    # 2. Per-change verification: verbatim quote, math, dates, authority tier
    for idx, change in enumerate(spec.changes):
        prefix = f"changes[{idx}] ({change.parameter_key})"

        if change.citation.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING:
            authority_ok = False
            errors.append(
                f"{prefix}: citation authority_tier is TIER_3_EARLY_WARNING and cannot drive config updates."
            )

        # Verbatim quote verification against immutable archived raw snapshot
        corpora = _get_corpora(change.citation.snapshot_sha256)
        if corpora is None:
            verbatim_ok = False
            errors.append(
                f"{prefix}: citation snapshot_sha256={change.citation.snapshot_sha256} not found in SnapshotArchive."
            )
        else:
            norm_quote = _normalize_whitespace(change.citation.verbatim_quote_de)
            if not norm_quote or not any(norm_quote in corpus for corpus in corpora):
                verbatim_ok = False
                errors.append(
                    f"{prefix}: verbatim_quote_de NOT found as exact substring of archived snapshot "
                    f"{change.citation.snapshot_sha256[:12]}... (quote={norm_quote[:120]!r})"
                )

        # Deterministic Decimal math & bounds checks
        if change.old_rates is not None:
            if not _check_rate_parameters(f"{prefix}.old_rates", change.old_rates, errors):
                math_ok = False
        if change.new_rates is not None:
            if not _check_rate_parameters(f"{prefix}.new_rates", change.new_rates, errors):
                math_ok = False
        if change.action == ChangeAction.UPDATE_RATE and change.new_rates is None:
            math_ok = False
            errors.append(f"{prefix}: action is UPDATE_RATE but new_rates is missing.")

        if change.old_threshold is not None and change.old_threshold.threshold_amount < Decimal("0"):
            math_ok = False
            errors.append(f"{prefix}: old_threshold.threshold_amount must be >= 0.")
        if change.new_threshold is not None and change.new_threshold.threshold_amount < Decimal("0"):
            math_ok = False
            errors.append(f"{prefix}: new_threshold.threshold_amount must be >= 0.")
        if change.action == ChangeAction.UPDATE_THRESHOLD and change.new_threshold is None:
            math_ok = False
            errors.append(f"{prefix}: action is UPDATE_THRESHOLD but new_threshold is missing.")

        # ISO Date sanity checks
        if not (MIN_VALID_DATE <= change.effective_from <= MAX_VALID_DATE):
            math_ok = False
            errors.append(f"{prefix}: effective_from={change.effective_from.isoformat()} out of valid range.")
        if change.effective_until is not None and change.effective_until < change.effective_from:
            math_ok = False
            errors.append(
                f"{prefix}: effective_until ({change.effective_until}) precedes effective_from ({change.effective_from})."
            )

        if change.action == ChangeAction.HOLD_FOR_LEGAL_REVIEW:
            ambiguity_ok = False
            errors.append(f"{prefix}: action is HOLD_FOR_LEGAL_REVIEW; automated progression halted.")

    # 3. Ambiguity Gate
    if spec.ambiguity.requires_legal_interpretation or spec.ambiguity.ambiguity_flags:
        ambiguity_ok = False
        flags_str = ", ".join(spec.ambiguity.ambiguity_flags) if spec.ambiguity.ambiguity_flags else "UNSPECIFIED"
        errors.append(
            f"Ambiguity gate triggered (requires_legal_interpretation={spec.ambiguity.requires_legal_interpretation}, "
            f"flags=[{flags_str}]): {spec.ambiguity.blocking_reason or 'Legal counsel review required.'}"
        )

    passed = verbatim_ok and math_ok and authority_ok and ambiguity_ok and (len(errors) == 0)
    return VerificationSummary(
        passed=passed,
        verbatim_citations_verified=verbatim_ok,
        math_checks_passed=math_ok,
        authority_tier_eligible=authority_ok,
        ambiguity_gate_passed=ambiguity_ok,
        errors=errors,
        warnings=warnings,
    )
