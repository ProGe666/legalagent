"""Tier-3 Early Warning RSS/Atom/JSON feed adapter (awareness-only, strictly blocked from dispatch)."""

from __future__ import annotations

import email.utils
import hashlib
import json
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from typing import Iterable, Literal, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.ingestion.base import (
    ConditionalFetchResult,
    JurisdictionSourceAdapter,
    ParsedSection,
    RawSnapshot,
    conditional_http_fetch,
)
from tax_legal_change.ingestion.de_bmf_bzst import DEFAULT_50A_KEYWORDS, match_keywords
from tax_legal_change.models import AuthorityTier

DEFAULT_EARLY_WARNING_KEYWORDS: tuple[str, ...] = (
    *DEFAULT_50A_KEYWORDS,
    "Gesetzentwurf",
    "Referentenentwurf",
    "Jahressteuergesetz",
    "withholding tax",
    "treaty",
    "SolZ",
    "Solidaritätszuschlag",
)


class Tier3DispatchBlockedError(PermissionError):
    """Raised whenever any component attempts to convert or dispatch a Tier-3 early warning into config."""


class EarlyWarningAlert(BaseModel):
    """Structured Tier-3 awareness-only alert. Can NEVER trigger config-update dispatch."""

    model_config = ConfigDict(extra="forbid")

    alert_id: str = Field(..., min_length=4)
    jurisdiction: str = Field(..., pattern=r"^[A-Z]{2}$")
    source_id: str = Field(..., min_length=1)
    source_name: str = Field(..., min_length=1)
    authority_tier: Literal[AuthorityTier.TIER_3_EARLY_WARNING] = AuthorityTier.TIER_3_EARLY_WARNING
    title: str = Field(..., min_length=1)
    summary: str = ""
    url: str = Field(..., min_length=1)
    published_date: Optional[date] = None
    matched_keywords: list[str] = Field(default_factory=list)
    snapshot_sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    detected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    dispatch_eligible: Literal[False] = False
    governance_notice: str = (
        "AWARENESS ONLY: TIER_3_EARLY_WARNING sources (draft bills, commercial tax news, commentary) "
        "are strictly blocked by Layer 3 governance from producing TaxRuleChangeSpec or calling A2A."
    )


def enforce_tier3_awareness_only(authority_tier: AuthorityTier, *, context: str = "") -> None:
    """Layer 3 governance guard blocking any Tier-3 source from config-update promotion or A2A dispatch."""
    if authority_tier == AuthorityTier.TIER_3_EARLY_WARNING:
        detail = f" ({context})" if context else ""
        raise Tier3DispatchBlockedError(
            f"Blocked config-update dispatch{detail}: TIER_3_EARLY_WARNING is strictly awareness-only "
            "and may never generate a dispatchable TaxRuleChangeSpec or invoke Layer 4 A2A."
        )


def _parse_date_any(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    try:
        return email.utils.parsedate_to_datetime(text).date()
    except Exception:
        return None


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_feed_entries(raw_bytes: bytes, fallback_url: str) -> list[dict[str, Optional[str]]]:
    """Deterministically parse JSON feed, RSS 2.0 XML, or Atom XML into normalized item dicts."""
    stripped = raw_bytes.lstrip()
    if stripped.startswith((b"{", b"[")):
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            raw_items = payload.get("items") or payload.get("entries") or payload.get("articles") or []
        else:
            raw_items = []
        entries: list[dict[str, Optional[str]]] = []
        for idx, item in enumerate(raw_items, start=1):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or item.get("guid") or item.get("url") or f"json-item-{idx}").strip()
            title = " ".join(str(item.get("title") or "").split())
            summary = " ".join(
                str(item.get("summary") or item.get("description") or item.get("content_text") or "").split()
            )
            url = str(item.get("url") or item.get("link") or fallback_url).strip()
            pub = str(item.get("published_date") or item.get("date_published") or item.get("published") or "")
            entries.append(
                {
                    "id": item_id,
                    "title": title,
                    "summary": summary,
                    "url": url,
                    "published": pub or None,
                }
            )
        return entries

    # XML: RSS 2.0 or Atom
    root = ET.fromstring(raw_bytes)
    entries = []
    # RSS 2.0 <item>
    rss_items = root.findall(".//channel/item")
    if rss_items:
        for idx, item in enumerate(rss_items, start=1):
            title = " ".join((item.findtext("title") or "").split())
            summary = " ".join((item.findtext("description") or "").split())
            link = (item.findtext("link") or fallback_url).strip()
            guid = (item.findtext("guid") or link or f"rss-item-{idx}").strip()
            pub = item.findtext("pubDate") or item.findtext("dc:date")
            entries.append(
                {
                    "id": guid,
                    "title": title,
                    "summary": summary,
                    "url": link,
                    "published": pub,
                }
            )
        return entries

    # Atom <entry>
    for idx, child in enumerate(root, start=1):
        if _strip_ns(child.tag) != "entry":
            continue
        title = ""
        summary = ""
        link = fallback_url
        entry_id = f"atom-item-{idx}"
        pub = None
        for sub in child:
            sub_name = _strip_ns(sub.tag)
            if sub_name == "title" and sub.text:
                title = " ".join(sub.text.split())
            elif sub_name in ("summary", "content") and sub.text and not summary:
                summary = " ".join(sub.text.split())
            elif sub_name == "id" and sub.text:
                entry_id = sub.text.strip()
            elif sub_name == "link":
                href = sub.attrib.get("href") or (sub.text.strip() if sub.text else "")
                if href:
                    link = href
            elif sub_name in ("published", "updated") and sub.text and not pub:
                pub = sub.text.strip()
        entries.append(
            {
                "id": entry_id,
                "title": title,
                "summary": summary,
                "url": link,
                "published": pub,
            }
        )
    return entries


class Tier3EarlyWarningAdapter(JurisdictionSourceAdapter):
    """Generic RSS/Atom/JSON adapter for Tier-3 early-warning feeds (legislative bills, Big4/IBFD/Haufe).

    Tagged strictly as TIER_3_EARLY_WARNING. Produces structured EarlyWarningAlert records for
    human awareness ONLY and cannot produce dispatchable TaxRuleChangeSpec payloads.
    """

    authority_tier = AuthorityTier.TIER_3_EARLY_WARNING

    def __init__(
        self,
        *,
        jurisdiction: str = "DE",
        source_id: str = "de_tier3_early_warning",
        source_name: str = "Germany Tax Legislative & Commercial News Early Warning",
        law_code: str = "EARLY-WARNING-FEED",
        source_url: str = "https://early-warning.local/de/tax-news.xml",
        keywords: Iterable[str] = DEFAULT_EARLY_WARNING_KEYWORDS,
    ) -> None:
        self.jurisdiction = jurisdiction
        self.source_id = source_id
        self.source_name = source_name
        self.law_code = law_code
        self.source_url = source_url
        self.authority_tier = AuthorityTier.TIER_3_EARLY_WARNING
        self.keywords = tuple(keywords)

    def fetch_conditional(
        self,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        timeout_seconds: float = 20.0,
        use_head_precheck: bool = True,
        client: Optional[httpx.Client] = None,
    ) -> ConditionalFetchResult:
        headers = {
            "User-Agent": "tax-legal-change-agent/0.1 (tier3-early-warning)",
            "Accept": "application/rss+xml, application/atom+xml, application/json, application/xml, */*",
        }
        return conditional_http_fetch(
            source_id=self.source_id,
            jurisdiction=self.jurisdiction,
            law_code=self.law_code,
            source_url=self.source_url,
            authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
            default_content_type="application/xml",
            base_headers=headers,
            etag=etag,
            last_modified=last_modified,
            timeout_seconds=timeout_seconds,
            use_head_precheck=use_head_precheck,
            client=client,
        )

    def fetch_live(self, timeout_seconds: float = 20.0) -> RawSnapshot:
        result = self.fetch_conditional(timeout_seconds=timeout_seconds, use_head_precheck=False)
        assert result.snapshot is not None
        return result.snapshot

    def parse_snapshot(self, snapshot: RawSnapshot) -> list[ParsedSection]:
        entries = _parse_feed_entries(snapshot.raw_bytes, fallback_url=snapshot.source_url)
        sections: list[ParsedSection] = []
        for entry in entries:
            title = entry["title"] or ""
            summary = entry["summary"] or ""
            combined = f"{title}\n{summary}".strip()
            if not combined:
                continue
            hits = match_keywords(combined, self.keywords) if self.keywords else []
            if self.keywords and not hits:
                continue
            sections.append(
                ParsedSection(
                    law_code=self.law_code,
                    section_id=entry["id"] or title[:64],
                    title=title or (entry["id"] or "Early Warning Item"),
                    full_text=combined,
                    subsections={"EARLY_WARNING_ITEM": combined},
                    source_url=entry["url"] or snapshot.source_url,
                    snapshot_sha256=snapshot.sha256,
                    authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                    published_date=_parse_date_any(entry["published"]),
                    matched_keywords=hits,
                )
            )
        return sections

    def extract_alerts(
        self,
        snapshot: RawSnapshot,
        *,
        exclude_item_ids: Optional[Iterable[str]] = None,
    ) -> list[EarlyWarningAlert]:
        """Parse snapshot into awareness-only EarlyWarningAlert objects (never TaxRuleChangeSpec)."""
        excluded = set(exclude_item_ids or ())
        sections = self.parse_snapshot(snapshot)
        alerts: list[EarlyWarningAlert] = []
        for sec in sections:
            if sec.section_id in excluded:
                continue
            digest = hashlib.sha256(
                f"{self.jurisdiction}:{self.source_id}:{sec.section_id}".encode("utf-8")
            ).hexdigest()[:12].upper()
            summary = sec.full_text.split("\n", 1)[1] if "\n" in sec.full_text else sec.full_text
            alerts.append(
                EarlyWarningAlert(
                    alert_id=f"EW-{self.jurisdiction}-{digest}",
                    jurisdiction=self.jurisdiction,
                    source_id=self.source_id,
                    source_name=self.source_name,
                    title=sec.title,
                    summary=summary,
                    url=sec.source_url,
                    published_date=sec.published_date,
                    matched_keywords=sec.matched_keywords,
                    snapshot_sha256=snapshot.sha256,
                )
            )
        return alerts

    def build_dispatch_spec(self, *args, **kwargs):  # pragma: no cover - defensive guard
        """Explicitly forbidden: Tier-3 sources can never build a dispatchable TaxRuleChangeSpec."""
        enforce_tier3_awareness_only(self.authority_tier, context=f"adapter={self.source_id}")
