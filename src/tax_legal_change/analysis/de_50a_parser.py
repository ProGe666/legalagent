"""Deterministic German statutory parameter parser for EStG § 50a / § 50c / SolZG § 4."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Optional

from tax_legal_change.models import RateParameters

DEFAULT_SOLZ_RATE = Decimal("0.055")

# German statutory wording patterns
_NR1_3_RATE_RE = re.compile(
    r"Der Steuerabzug beträgt\s+(\d+(?:[.,]\d+)?)\s*Prozent",
    re.IGNORECASE,
)
_NR4_RATE_RE = re.compile(
    r"Absatzes\s+1\s+Nummer\s+4\s+beträgt\s+er\s+(\d+(?:[.,]\d+)?)\s*Prozent",
    re.IGNORECASE,
)
_THRESHOLD_250_RE = re.compile(
    r"je\s+Darbietung\s+(\d+(?:[.,]\d+)?)\s*Euro\s+nicht\s+übersteigen",
    re.IGNORECASE,
)
_SOLZ_RATE_RE = re.compile(
    r"Der Solidaritätszuschlag beträgt\s+(\d+(?:[.,]\d+)?)\s*Prozent",
    re.IGNORECASE,
)
_EFFECTIVE_DE_NUMERIC_RE = re.compile(
    r"(?:ab\s+dem|mit\s+Wirkung\s+vom|gilt\s+ab)\s+(\d{1,2})\.(\d{1,2})\.(\d{4})",
    re.IGNORECASE,
)
_GERMAN_MONTHS = {
    "januar": 1,
    "februar": 2,
    "märz": 3,
    "maerz": 3,
    "april": 4,
    "mai": 5,
    "juni": 6,
    "juli": 7,
    "august": 8,
    "september": 9,
    "oktober": 10,
    "november": 11,
    "dezember": 12,
}
_EFFECTIVE_DE_WORD_RE = re.compile(
    r"(?:ab\s+dem|mit\s+Wirkung\s+vom|gilt\s+ab)\s+(\d{1,2})\.\s*([A-Za-zÄÖÜäöü]+)\s+(\d{4})",
    re.IGNORECASE,
)

# Phrases indicating legal ambiguity requiring tax counsel interpretation before config mutation
AMBIGUITY_MARKERS: tuple[tuple[str, str], ...] = (
    ("nach billigem ermessen", "DISCRETIONARY_STANDARD_BILLIGES_ERMESSEN"),
    ("soweit angemessen", "UNQUANTIFIED_STANDARD_ANGEMESSEN"),
    ("kann im einzelfall", "CASE_BY_CASE_DISCRETION"),
    ("durch rechtsverordnung näher bestimmt", "DEFERRED_TO_SECONDARY_REGULATION"),
    ("übergangsregelung bleibt vorbehalten", "UNRESOLVED_TRANSITIONAL_RULE"),
    ("noch festzulegen", "UNSPECIFIED_NUMERIC_PARAMETER"),
    ("näheres regelt das bundesministerium", "DEFERRED_TO_BMF_GUIDANCE"),
    ("unbestimmte", "INDETERMINATE_LEGAL_CONCEPT"),
)


def parse_german_decimal(raw: str) -> Decimal:
    """Convert German decimal formatting (e.g. '5,5' or '15') into exact Decimal."""
    cleaned = raw.strip().replace(".", "").replace(",", ".") if ("," in raw and "." in raw) else raw.strip().replace(",", ".")
    return Decimal(cleaned)


def parse_percent_to_rate(raw_percent: str) -> Decimal:
    """Convert German percentage string (e.g. '15' or '5,5') to exact Decimal fraction."""
    return parse_german_decimal(raw_percent) / Decimal("100")


def compute_rate_parameters(
    base_wht_rate: Decimal,
    solidarity_surcharge_rate: Decimal = DEFAULT_SOLZ_RATE,
) -> RateParameters:
    """Compute exact Decimal combined effective withholding tax rate."""
    combined = (base_wht_rate * (Decimal("1") + solidarity_surcharge_rate)).normalize()
    return RateParameters(
        base_wht_rate=base_wht_rate.normalize(),
        solidarity_surcharge_rate=solidarity_surcharge_rate.normalize(),
        effective_combined_rate=combined,
    )


def extract_nr1_3_rate(text: str) -> Optional[Decimal]:
    m = _NR1_3_RATE_RE.search(text)
    return parse_percent_to_rate(m.group(1)) if m else None


def extract_nr4_rate(text: str) -> Optional[Decimal]:
    m = _NR4_RATE_RE.search(text)
    return parse_percent_to_rate(m.group(1)) if m else None


def extract_performance_threshold_eur(text: str) -> Optional[Decimal]:
    m = _THRESHOLD_250_RE.search(text)
    return parse_german_decimal(m.group(1)) if m else None


def extract_solz_rate(text: str) -> Optional[Decimal]:
    m = _SOLZ_RATE_RE.search(text)
    return parse_percent_to_rate(m.group(1)) if m else None


def extract_effective_date(text: str) -> Optional[date]:
    m_num = _EFFECTIVE_DE_NUMERIC_RE.search(text)
    if m_num:
        try:
            return date(int(m_num.group(3)), int(m_num.group(2)), int(m_num.group(1)))
        except ValueError:
            pass
    m_word = _EFFECTIVE_DE_WORD_RE.search(text)
    if m_word:
        month = _GERMAN_MONTHS.get(m_word.group(2).lower())
        if month:
            try:
                return date(int(m_word.group(3)), month, int(m_word.group(1)))
            except ValueError:
                pass
    return None


def detect_ambiguity_flags(text: str) -> list[str]:
    """Deterministically detect legal ambiguity phrases in German statutory text."""
    lowered = " ".join(text.lower().split())
    flags: list[str] = []
    for phrase, flag_code in AMBIGUITY_MARKERS:
        if phrase in lowered:
            flags.append(flag_code)
    return flags


def extract_matching_sentence(text: str, needle_pattern: re.Pattern[str]) -> str:
    """Return an exact verbatim substring from text containing the regex match."""
    m = needle_pattern.search(text)
    if not m:
        return text[:240].strip()
    # Expand to sentence boundaries within the same paragraph so the quote is exact and readable
    start = text.rfind(".", 0, m.start())
    start = 0 if start == -1 else start + 1
    end = text.find(".", m.end())
    end = len(text) if end == -1 else end + 1
    snippet = text[start:end].strip()
    # Keep cleanly bounded if paragraph has no periods
    if len(snippet) < 10:
        return text[max(0, m.start() - 40) : min(len(text), m.end() + 80)].strip()
    return snippet


def extract_nr1_3_quote(text: str) -> str:
    return extract_matching_sentence(text, _NR1_3_RATE_RE)


def extract_nr4_quote(text: str) -> str:
    return extract_matching_sentence(text, _NR4_RATE_RE)


def extract_threshold_quote(text: str) -> str:
    return extract_matching_sentence(text, _THRESHOLD_250_RE)


def extract_solz_quote(text: str) -> str:
    return extract_matching_sentence(text, _SOLZ_RATE_RE)
