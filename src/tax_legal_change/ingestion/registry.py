"""Declarative multi-country JurisdictionRegistry for Tier-1, Tier-2, and Tier-3 legal adapters."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import urlparse

from tax_legal_change.ingestion.base import JurisdictionSourceAdapter
from tax_legal_change.ingestion.de_bmf_bzst import (
    BMF_RSS_URL,
    BZST_50A_URL,
    DeBmfRssAdapter,
    DeBzstHtmlAdapter,
)
from tax_legal_change.ingestion.de_estg_xml import (
    ESTG_XML_ZIP_URL,
    SOLZG_XML_ZIP_URL,
    DeEstgXmlAdapter,
    DeSolzgXmlAdapter,
)
from tax_legal_change.ingestion.tier3_early_warning import Tier3EarlyWarningAdapter
from tax_legal_change.models import AuthorityTier

BMF_SCHREIBEN_LISTING_URL = (
    "https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html"
)
BGBL_OFFICIAL_URL = "https://www.recht.bund.de/"
BGBL_LEGACY_URL = "https://www.bgbl.de/"


@dataclass(frozen=True)
class RegisteredSource:
    """Declarative source entry binding an adapter to a jurisdiction, tier, URLs, and offline fixture names."""

    jurisdiction: str
    adapter: JurisdictionSourceAdapter
    name: str
    enabled_by_default: bool = True
    watch_urls: tuple[str, ...] = ()
    fixture_filenames: tuple[str, ...] = ()

    @property
    def source_id(self) -> str:
        return self.adapter.source_id

    @property
    def authority_tier(self) -> AuthorityTier:
        return self.adapter.authority_tier

    @property
    def law_code(self) -> str:
        return self.adapter.law_code


@dataclass
class JurisdictionConfig:
    """Registered country configuration holding declarative Tier-1/Tier-2/Tier-3 source adapters."""

    jurisdiction: str
    display_name: str
    sources: list[RegisteredSource] = field(default_factory=list)


def _normalize_url(url: str) -> tuple[str, str]:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/").lower()
    return host, path


class JurisdictionRegistry:
    """Multi-country declarative registry for official legal adapters (DE built-in; UK/US/SG plug-in ready)."""

    def __init__(self) -> None:
        self._jurisdictions: dict[str, JurisdictionConfig] = {}
        self._sources_by_id: dict[str, RegisteredSource] = {}

    def register_jurisdiction(self, jurisdiction: str, display_name: str) -> JurisdictionConfig:
        code = jurisdiction.upper().strip()
        if code not in self._jurisdictions:
            self._jurisdictions[code] = JurisdictionConfig(jurisdiction=code, display_name=display_name)
        else:
            self._jurisdictions[code].display_name = display_name
        return self._jurisdictions[code]

    def register_source(
        self,
        jurisdiction: str,
        adapter: JurisdictionSourceAdapter,
        *,
        name: Optional[str] = None,
        enabled_by_default: bool = True,
        watch_urls: Iterable[str] = (),
        fixture_filenames: Iterable[str] = (),
    ) -> RegisteredSource:
        code = jurisdiction.upper().strip()
        if code not in self._jurisdictions:
            self.register_jurisdiction(code, display_name=code)

        all_watch_urls = tuple(dict.fromkeys([adapter.source_url, *watch_urls]))
        entry = RegisteredSource(
            jurisdiction=code,
            adapter=adapter,
            name=name or f"{code} {adapter.law_code} ({adapter.source_id})",
            enabled_by_default=enabled_by_default,
            watch_urls=all_watch_urls,
            fixture_filenames=tuple(fixture_filenames),
        )
        cfg = self._jurisdictions[code]
        cfg.sources = [s for s in cfg.sources if s.source_id != entry.source_id]
        cfg.sources.append(entry)
        self._sources_by_id[entry.source_id] = entry
        return entry

    def list_jurisdictions(self) -> list[str]:
        return sorted(self._jurisdictions.keys())

    def has_jurisdiction(self, jurisdiction: str) -> bool:
        return jurisdiction.upper().strip() in self._jurisdictions

    def get_jurisdiction(self, jurisdiction: str) -> JurisdictionConfig:
        code = jurisdiction.upper().strip()
        if code not in self._jurisdictions:
            raise KeyError(
                f"Jurisdiction '{code}' is not registered. Available: {self.list_jurisdictions()}"
            )
        return self._jurisdictions[code]

    def get_sources(
        self,
        jurisdiction: str,
        *,
        tiers: Optional[Iterable[AuthorityTier]] = None,
        include_disabled: bool = False,
    ) -> list[RegisteredSource]:
        cfg = self.get_jurisdiction(jurisdiction)
        tier_set = set(tiers) if tiers is not None else None
        result: list[RegisteredSource] = []
        for src in cfg.sources:
            if not include_disabled and not src.enabled_by_default:
                continue
            if tier_set is not None and src.authority_tier not in tier_set:
                continue
            result.append(src)
        return result

    def get_source_by_id(self, source_id: str) -> Optional[RegisteredSource]:
        return self._sources_by_id.get(source_id)

    def match_source_by_url(self, url: str) -> Optional[RegisteredSource]:
        """Match an incoming URL (e.g. from changedetection.io webhook) to its registered source metadata."""
        target_host, target_path = _normalize_url(url)
        if not target_host:
            return None

        best_match: Optional[RegisteredSource] = None
        best_score = -1

        for src in self._sources_by_id.values():
            for candidate in src.watch_urls:
                cand_host, cand_path = _normalize_url(candidate)
                if cand_host != target_host:
                    continue
                if target_path == cand_path:
                    return src
                if cand_path and target_path.startswith(cand_path):
                    score = 100 + len(cand_path)
                elif target_path and cand_path.startswith(target_path):
                    score = 50 + len(target_path)
                else:
                    score = 10
                if score > best_score:
                    best_score = score
                    best_match = src

        return best_match


def build_default_registry() -> JurisdictionRegistry:
    """Create the default multi-country registry with Germany (DE) Tier-1/Tier-2/Tier-3 adapters registered."""
    registry = JurisdictionRegistry()
    registry.register_jurisdiction("DE", "Germany — EStG § 50a / § 50c / § 50d & SolZG 1995")

    # Tier 1: Primary Federal Statutes (BMJ gesetze-im-internet.de XML ZIP)
    registry.register_source(
        "DE",
        DeEstgXmlAdapter(),
        name="Germany EStG (§ 50a / § 50c / § 50d) Official BMJ XML",
        watch_urls=(ESTG_XML_ZIP_URL, BGBL_OFFICIAL_URL, BGBL_LEGACY_URL),
        fixture_filenames=(
            "de_bmj_estg_xml.xml",
            "de_bmj_estg_xml.zip",
            "estg_50a.xml",
            "estg.xml",
        ),
    )
    registry.register_source(
        "DE",
        DeSolzgXmlAdapter(),
        name="Germany SolZG 1995 (§ 4) Official BMJ XML",
        watch_urls=(SOLZG_XML_ZIP_URL,),
        fixture_filenames=(
            "de_bmj_solzg_xml.xml",
            "de_bmj_solzg_xml.zip",
            "solzg.xml",
            "solzg_v1.xml",
        ),
    )

    # Tier 2: Administrative Guidance (BMF RSS & BZSt / BMF-Schreiben HTML)
    registry.register_source(
        "DE",
        DeBmfRssAdapter(),
        name="Germany BMF Aktuelles RSS & BMF-Schreiben",
        watch_urls=(BMF_RSS_URL, BMF_SCHREIBEN_LISTING_URL),
        fixture_filenames=(
            "de_bmf_rss.xml",
            "bmf_rss.xml",
            "bmf_rss_sample.xml",
        ),
    )
    registry.register_source(
        "DE",
        DeBzstHtmlAdapter(),
        name="Germany BZSt § 50a / § 50c Guidance HTML",
        watch_urls=(BZST_50A_URL,),
        fixture_filenames=(
            "de_bzst_html.html",
            "bzst_listing.html",
            "bzst_listing_sample.html",
        ),
    )

    # Tier 3: Awareness-Only Early Warning Slot (enabled live only when DE_TIER3_FEED_URL is configured;
    # always discoverable in --offline-fixture-dir when a matching fixture file is present)
    tier3_url = os.environ.get("DE_TIER3_FEED_URL", "").strip()
    registry.register_source(
        "DE",
        Tier3EarlyWarningAdapter(
            jurisdiction="DE",
            source_id="de_tier3_early_warning",
            source_name="Germany Legislative Bills & Commercial Tax News (Early Warning Only)",
            source_url=tier3_url or "https://early-warning.local/de/tax-news.xml",
        ),
        name="Germany Tier-3 Early Warning Feed (Awareness Only)",
        enabled_by_default=bool(tier3_url),
        fixture_filenames=(
            "de_tier3_early_warning.xml",
            "de_tier3_early_warning.json",
            "tier3_early_warning.xml",
            "tier3_early_warning.json",
        ),
    )

    return registry
