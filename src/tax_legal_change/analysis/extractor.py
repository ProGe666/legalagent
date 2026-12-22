"""Layer 2 Extractors: Deterministic local rule extractor & OpenAI-compatible structured LLM extractor."""

from __future__ import annotations

import hashlib
import json
import os
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

import httpx

from tax_legal_change.analysis.de_50a_parser import (
    DEFAULT_SOLZ_RATE,
    compute_rate_parameters,
    detect_ambiguity_flags,
    extract_effective_date,
    extract_nr1_3_quote,
    extract_nr1_3_rate,
    extract_nr4_quote,
    extract_nr4_rate,
    extract_performance_threshold_eur,
    extract_solz_quote,
    extract_solz_rate,
    extract_threshold_quote,
)
from tax_legal_change.ingestion.base import SectionDiff
from tax_legal_change.models import (
    AmbiguityAssessment,
    ChangeAction,
    LegalCitation,
    ParameterChangeItem,
    TaxCategory50a,
    TaxRuleChangeSpec,
    ThresholdParameters,
)


def compute_idempotency_key(
    *,
    jurisdiction: str,
    previous_sha: Optional[str],
    new_sha: str,
    changes: list[ParameterChangeItem],
) -> str:
    """Compute a deterministic SHA-256 idempotency key for downstream Config-Update deduplication."""
    canonical = {
        "jurisdiction": jurisdiction,
        "previous_snapshot_sha256": previous_sha,
        "source_snapshot_sha256": new_sha,
        "changes": [
            {
                "parameter_key": c.parameter_key,
                "action": c.action.value,
                "new_rates": c.new_rates.model_dump(mode="json") if c.new_rates else None,
                "new_threshold": c.new_threshold.model_dump(mode="json") if c.new_threshold else None,
                "effective_from": c.effective_from.isoformat(),
            }
            for c in changes
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class RuleChangeExtractor(ABC):
    """Abstract interface for Layer 2 legal-diff-to-TaxRuleChangeSpec extractors."""

    @abstractmethod
    def extract(
        self,
        diffs: list[SectionDiff],
        *,
        solz_rate: Decimal = DEFAULT_SOLZ_RATE,
        default_effective_date: Optional[date] = None,
    ) -> TaxRuleChangeSpec:
        """Convert structural SectionDiffs into a strict TaxRuleChangeSpec."""


class DeterministicRuleExtractor(RuleChangeExtractor):
    """Offline, zero-API-key deterministic extractor for German EStG § 50a / § 50c / SolZG § 4 diffs."""

    def extract(
        self,
        diffs: list[SectionDiff],
        *,
        solz_rate: Decimal = DEFAULT_SOLZ_RATE,
        default_effective_date: Optional[date] = None,
    ) -> TaxRuleChangeSpec:
        if not diffs:
            raise ValueError("Cannot extract TaxRuleChangeSpec from an empty diff list")

        primary_diff = diffs[0]
        changes: list[ParameterChangeItem] = []
        all_ambiguity_flags: list[str] = []

        for diff in diffs:
            eff_date = (
                extract_effective_date(diff.new_text)
                or diff.published_date
                or default_effective_date
                or date.today()
            )
            diff_flags = detect_ambiguity_flags(diff.new_text)
            for flag in diff_flags:
                if flag not in all_ambiguity_flags:
                    all_ambiguity_flags.append(flag)

            if diff.law_code == "EStG" and diff.section_id == "§ 50a":
                self._extract_estg_50a_changes(
                    diff=diff,
                    solz_rate=solz_rate,
                    effective_from=eff_date,
                    ambiguity_flags=diff_flags,
                    out_changes=changes,
                )
            elif diff.law_code == "SolZG 1995" and diff.section_id == "§ 4":
                self._extract_solzg_4_changes(
                    diff=diff,
                    effective_from=eff_date,
                    ambiguity_flags=diff_flags,
                    out_changes=changes,
                )
            else:
                # Non-quantifiable or § 50c / § 50d / Tier 2 administrative text
                quote = (diff.new_text or diff.old_text).splitlines()[0][:280].strip()
                if len(quote) < 5:
                    quote = (diff.new_text or diff.old_text)[:280].strip()
                action = (
                    ChangeAction.HOLD_FOR_LEGAL_REVIEW
                    if diff_flags
                    else ChangeAction.NO_CONFIG_CHANGE
                )
                changes.append(
                    ParameterChangeItem(
                        parameter_key=f"de.wht.{diff.law_code.lower().replace(' ', '_').replace('-', '_')}.guidance_review",
                        category=TaxCategory50a.DE_ESTG_50C_EXEMPTION_DTA,
                        action=action,
                        effective_from=eff_date,
                        citation=LegalCitation(
                            law_code=diff.law_code,
                            section=diff.section_id,
                            source_url=diff.source_url,
                            snapshot_sha256=diff.new_snapshot_sha256,
                            authority_tier=diff.authority_tier,
                            verbatim_quote_de=quote,
                            published_date=diff.published_date,
                        ),
                        rationale_en=f"Detected text update in {diff.law_code} {diff.section_id}; flagged for review.",
                    )
                )

        if not changes:
            # Section changed without numeric parameter deltas (e.g., wording or ambiguous clause)
            quote = (primary_diff.new_text or primary_diff.old_text).splitlines()[0][:280].strip()
            action = (
                ChangeAction.HOLD_FOR_LEGAL_REVIEW
                if all_ambiguity_flags
                else ChangeAction.NO_CONFIG_CHANGE
            )
            eff_date = (
                extract_effective_date(primary_diff.new_text)
                or primary_diff.published_date
                or default_effective_date
                or date.today()
            )
            changes.append(
                ParameterChangeItem(
                    parameter_key="de.wht.estg_50a.non_numeric_amendment",
                    category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
                    action=action,
                    effective_from=eff_date,
                    citation=LegalCitation(
                        law_code=primary_diff.law_code,
                        section=primary_diff.section_id,
                        source_url=primary_diff.source_url,
                        snapshot_sha256=primary_diff.new_snapshot_sha256,
                        authority_tier=primary_diff.authority_tier,
                        verbatim_quote_de=quote,
                        published_date=primary_diff.published_date,
                    ),
                    rationale_en="Statutory text changed without an unambiguous numeric parameter delta; manual legal assessment required.",
                )
            )

        requires_interp = bool(all_ambiguity_flags)
        if requires_interp:
            changes = [
                c.model_copy(update={"action": ChangeAction.HOLD_FOR_LEGAL_REVIEW})
                for c in changes
            ]
        ambiguity = AmbiguityAssessment(
            requires_legal_interpretation=requires_interp,
            ambiguity_flags=all_ambiguity_flags,
            blocking_reason=(
                f"Ambiguous statutory wording detected ({', '.join(all_ambiguity_flags)}); "
                "automated config update halted pending German tax counsel review."
                if requires_interp
                else None
            ),
        )

        idem_key = compute_idempotency_key(
            jurisdiction=primary_diff.jurisdiction,
            previous_sha=primary_diff.previous_snapshot_sha256,
            new_sha=primary_diff.new_snapshot_sha256,
            changes=changes,
        )
        spec_id = f"DE-50A-{idem_key[:12].upper()}"

        return TaxRuleChangeSpec(
            spec_id=spec_id,
            idempotency_key=idem_key,
            jurisdiction=primary_diff.jurisdiction,
            authority_tier=primary_diff.authority_tier,
            detected_at=datetime.now(timezone.utc),
            source_snapshot_sha256=primary_diff.new_snapshot_sha256,
            previous_snapshot_sha256=primary_diff.previous_snapshot_sha256,
            changes=changes,
            ambiguity=ambiguity,
        )

    def _extract_estg_50a_changes(
        self,
        *,
        diff: SectionDiff,
        solz_rate: Decimal,
        effective_from: date,
        ambiguity_flags: list[str],
        out_changes: list[ParameterChangeItem],
    ) -> None:
        old_nr1_3 = extract_nr1_3_rate(diff.old_text)
        new_nr1_3 = extract_nr1_3_rate(diff.new_text)
        if new_nr1_3 is not None and new_nr1_3 != old_nr1_3:
            old_rates = compute_rate_parameters(old_nr1_3, solz_rate) if old_nr1_3 is not None else None
            new_rates = compute_rate_parameters(new_nr1_3, solz_rate)
            action = ChangeAction.HOLD_FOR_LEGAL_REVIEW if ambiguity_flags else ChangeAction.UPDATE_RATE
            out_changes.append(
                ParameterChangeItem(
                    parameter_key="de.wht.estg_50a.nr1_3.rate",
                    category=TaxCategory50a.DE_ESTG_50A_ABS1_NR3_ROYALTIES,
                    action=action,
                    old_rates=old_rates,
                    new_rates=new_rates,
                    effective_from=effective_from,
                    citation=LegalCitation(
                        law_code=diff.law_code,
                        section="§ 50a Abs. 2 Satz 1",
                        source_url=diff.source_url,
                        snapshot_sha256=diff.new_snapshot_sha256,
                        authority_tier=diff.authority_tier,
                        verbatim_quote_de=extract_nr1_3_quote(diff.new_text),
                        published_date=diff.published_date,
                    ),
                    rationale_en=(
                        f"Updated EStG § 50a Abs. 1 Nr. 1–3 base WHT rate from "
                        f"{(old_nr1_3 * 100) if old_nr1_3 is not None else 'N/A'}% to {new_nr1_3 * 100}% "
                        f"(combined rate with {solz_rate * 100}% SolZ: {new_rates.effective_combined_rate * 100}%)."
                    ),
                )
            )

        old_nr4 = extract_nr4_rate(diff.old_text)
        new_nr4 = extract_nr4_rate(diff.new_text)
        if new_nr4 is not None and new_nr4 != old_nr4:
            old_rates = compute_rate_parameters(old_nr4, solz_rate) if old_nr4 is not None else None
            new_rates = compute_rate_parameters(new_nr4, solz_rate)
            action = ChangeAction.HOLD_FOR_LEGAL_REVIEW if ambiguity_flags else ChangeAction.UPDATE_RATE
            out_changes.append(
                ParameterChangeItem(
                    parameter_key="de.wht.estg_50a.nr4_supervisory_board.rate",
                    category=TaxCategory50a.DE_ESTG_50A_ABS1_NR4_SUPERVISORY_BOARD,
                    action=action,
                    old_rates=old_rates,
                    new_rates=new_rates,
                    effective_from=effective_from,
                    citation=LegalCitation(
                        law_code=diff.law_code,
                        section="§ 50a Abs. 2 Satz 1 (Nr. 4)",
                        source_url=diff.source_url,
                        snapshot_sha256=diff.new_snapshot_sha256,
                        authority_tier=diff.authority_tier,
                        verbatim_quote_de=extract_nr4_quote(diff.new_text),
                        published_date=diff.published_date,
                    ),
                    rationale_en=(
                        f"Updated EStG § 50a Abs. 1 Nr. 4 supervisory board base WHT rate from "
                        f"{(old_nr4 * 100) if old_nr4 is not None else 'N/A'}% to {new_nr4 * 100}% "
                        f"(combined rate with {solz_rate * 100}% SolZ: {new_rates.effective_combined_rate * 100}%)."
                    ),
                )
            )

        old_thresh = extract_performance_threshold_eur(diff.old_text)
        new_thresh = extract_performance_threshold_eur(diff.new_text)
        if new_thresh is not None and new_thresh != old_thresh:
            action = (
                ChangeAction.HOLD_FOR_LEGAL_REVIEW
                if ambiguity_flags
                else ChangeAction.UPDATE_THRESHOLD
            )
            out_changes.append(
                ParameterChangeItem(
                    parameter_key="de.wht.estg_50a.abs2_s3.exemption_threshold_eur",
                    category=TaxCategory50a.DE_ESTG_50A_ABS2_S3_EXEMPTION_THRESHOLD,
                    action=action,
                    old_threshold=(
                        ThresholdParameters(
                            threshold_amount=old_thresh,
                            currency="EUR",
                            per_unit="per_performance",
                        )
                        if old_thresh is not None
                        else None
                    ),
                    new_threshold=ThresholdParameters(
                        threshold_amount=new_thresh,
                        currency="EUR",
                        per_unit="per_performance",
                    ),
                    effective_from=effective_from,
                    citation=LegalCitation(
                        law_code=diff.law_code,
                        section="§ 50a Abs. 2 Satz 3",
                        source_url=diff.source_url,
                        snapshot_sha256=diff.new_snapshot_sha256,
                        authority_tier=diff.authority_tier,
                        verbatim_quote_de=extract_threshold_quote(diff.new_text),
                        published_date=diff.published_date,
                    ),
                    rationale_en=(
                        f"Updated EStG § 50a Abs. 2 Satz 3 per-performance exemption threshold from "
                        f"EUR {old_thresh if old_thresh is not None else 'N/A'} to EUR {new_thresh}."
                    ),
                )
            )

    def _extract_solzg_4_changes(
        self,
        *,
        diff: SectionDiff,
        effective_from: date,
        ambiguity_flags: list[str],
        out_changes: list[ParameterChangeItem],
    ) -> None:
        old_solz = extract_solz_rate(diff.old_text)
        new_solz = extract_solz_rate(diff.new_text)
        if new_solz is not None and new_solz != old_solz:
            # Show impact against standard 15% § 50a Abs. 1 Nr. 1-3 base WHT rate
            base_rate = Decimal("0.15")
            old_rates = compute_rate_parameters(base_rate, old_solz) if old_solz is not None else None
            new_rates = compute_rate_parameters(base_rate, new_solz)
            action = ChangeAction.HOLD_FOR_LEGAL_REVIEW if ambiguity_flags else ChangeAction.UPDATE_RATE
            out_changes.append(
                ParameterChangeItem(
                    parameter_key="de.wht.solzg_4.solidarity_surcharge_rate",
                    category=TaxCategory50a.DE_SOLZG_4_SOLIDARITY_SURCHARGE,
                    action=action,
                    old_rates=old_rates,
                    new_rates=new_rates,
                    effective_from=effective_from,
                    citation=LegalCitation(
                        law_code=diff.law_code,
                        section="§ 4 SolZG 1995",
                        source_url=diff.source_url,
                        snapshot_sha256=diff.new_snapshot_sha256,
                        authority_tier=diff.authority_tier,
                        verbatim_quote_de=extract_solz_quote(diff.new_text),
                        published_date=diff.published_date,
                    ),
                    rationale_en=(
                        f"Updated SolZG § 4 solidarity surcharge rate from "
                        f"{(old_solz * 100) if old_solz is not None else 'N/A'}% to {new_solz * 100}%."
                    ),
                )
            )


class OpenAICompatibleExtractor(RuleChangeExtractor):
    """Structured-output OpenAI-compatible LLM extractor activated when OPENAI_API_KEY is set."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY must be set to use OpenAICompatibleExtractor")
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.model = model or os.environ.get("TAX_LEGAL_CHANGE_MODEL", "gpt-4o-mini")
        self.timeout_seconds = timeout_seconds

    def extract(
        self,
        diffs: list[SectionDiff],
        *,
        solz_rate: Decimal = DEFAULT_SOLZ_RATE,
        default_effective_date: Optional[date] = None,
    ) -> TaxRuleChangeSpec:
        if not diffs:
            raise ValueError("Cannot extract TaxRuleChangeSpec from an empty diff list")

        schema = TaxRuleChangeSpec.model_json_schema()
        system_prompt = (
            "You are a German withholding tax legal-change extraction engine for EStG § 50a / § 50c / § 50d and SolZG. "
            "Extract strictly quantifiable tax rule changes from the provided official German statutory diffs. "
            "RULES:\n"
            "1. Every verbatim_quote_de MUST be an exact, unmodified German substring from the provided new_text.\n"
            "2. Use exact Decimal arithmetic: effective_combined_rate = base_wht_rate * (1 + solidarity_surcharge_rate).\n"
            "3. If wording is ambiguous, discretionary, or deferred to future regulation, set "
            "ambiguity.requires_legal_interpretation = true and populate ambiguity.ambiguity_flags.\n"
            "4. Never fabricate rates, dates, or quotes. Output strictly valid JSON matching the schema."
        )
        user_payload = {
            "solz_rate": str(solz_rate),
            "default_effective_date": (default_effective_date or date.today()).isoformat(),
            "section_diffs": [d.model_dump(mode="json") for d in diffs],
        }

        request_body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "TaxRuleChangeSpec",
                    "strict": False,
                    "schema": schema,
                },
            },
        }

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(f"{self.base_url}/chat/completions", headers=headers, json=request_body)
            resp.raise_for_status()
            data = resp.json()

        content = data["choices"][0]["message"]["content"]
        return TaxRuleChangeSpec.model_validate_json(content)


def create_extractor(*, force_deterministic: bool = False) -> RuleChangeExtractor:
    """Return OpenAICompatibleExtractor if OPENAI_API_KEY is configured, else DeterministicRuleExtractor."""
    if not force_deterministic and os.environ.get("OPENAI_API_KEY"):
        return OpenAICompatibleExtractor()
    return DeterministicRuleExtractor()
