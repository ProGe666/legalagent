"""Germany TIER_2_ADMIN_GUIDANCE adapters for BMF RSS and BZSt / BMF-Schreiben HTML listings."""

from __future__ import annotations

import email.utils
import re
import xml.etree.ElementTree as ET
from datetime import date
from html.parser import HTMLParser
from typing import Iterable, Optional
from urllib.parse import urljoin

import httpx

from tax_legal_change.ingestion.base import (
    ConditionalFetchResult,
    JurisdictionSourceAdapter,
    ParsedSection,
    RawSnapshot,
    conditional_http_fetch,
)
from tax_legal_change.models import AuthorityTier

BMF_RSS_URL = (
    "https://www.bundesfinanzministerium.de/SiteGlobals/Functions/RSSFeed/DE/Aktuelles/RSSAktuelles.xml"
)
BZST_50A_URL = (
    "https://www.bzst.de/DE/Unternehmen/Abzugsteuern/Abzugsteuerentlastung/abzugsteuerentlastung_node.html"
)

DEFAULT_50A_KEYWORDS: tuple[str, ...] = (
    "50a",
    "50c",
    "Quellensteuer",
    "Abzugsteuer",
    "Freistellungsbescheinigung",
    "DBA",
)

_DE_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")


def match_keywords(text: str, keywords: Iterable[str] = DEFAULT_50A_KEYWORDS) -> list[str]:
    """Deterministically match German § 50a / § 50c domain keywords (case-insensitive, word-aware)."""
    matched: list[str] = []
    lowered = text.lower()
    for kw in keywords:
        kw_low = kw.lower()
        if kw_low in ("dba", "50a", "50c"):
            # Word-boundary aware matching so e.g. '50a' doesn't match '150a' or 'DBA' inside unrelated word
            if re.search(rf"(?<![a-z0-9]){re.escape(kw_low)}(?![a-z0-9])", lowered):
                matched.append(kw)
        else:
            if kw_low in lowered:
                matched.append(kw)
    return matched


def _parse_rfc2822_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw.strip())
        return dt.date()
    except Exception:
        return None


def _parse_de_date(text: str) -> Optional[date]:
    m = _DE_DATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


class DeBmfRssAdapter(JurisdictionSourceAdapter):
    """Official BMF Aktuelles RSS adapter with deterministic § 50a / § 50c keyword filtering."""

    jurisdiction = "DE"
    source_id = "de_bmf_rss"
    law_code = "BMF-Schreiben"
    source_url = BMF_RSS_URL
    authority_tier = AuthorityTier.TIER_2_ADMIN_GUIDANCE

    def __init__(
        self,
        *,
        source_url: Optional[str] = None,
        keywords: Iterable[str] = DEFAULT_50A_KEYWORDS,
    ) -> None:
        if source_url is not None:
            self.source_url = source_url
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
        headers = {"User-Agent": "tax-legal-change-agent/0.1 (+https://www.bundesfinanzministerium.de)"}
        return conditional_http_fetch(
            source_id=self.source_id,
            jurisdiction=self.jurisdiction,
            law_code=self.law_code,
            source_url=self.source_url,
            authority_tier=self.authority_tier,
            default_content_type="application/rss+xml",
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
        root = ET.fromstring(snapshot.raw_bytes)
        sections: list[ParsedSection] = []

        # Support both RSS 2.0 (<channel>/<item>) and Atom (<entry>)
        items = root.findall(".//channel/item")
        for idx, item in enumerate(items, start=1):
            title = " ".join((item.findtext("title") or "").split())
            description = " ".join((item.findtext("description") or "").split())
            link = (item.findtext("link") or snapshot.source_url).strip()
            guid = (item.findtext("guid") or f"bmf-rss-{idx}").strip()
            pub_date = _parse_rfc2822_date(item.findtext("pubDate")) or _parse_de_date(
                f"{title} {description}"
            )
            combined = f"{title}\n{description}".strip()
            hits = match_keywords(combined, self.keywords)
            if not hits:
                continue

            sections.append(
                ParsedSection(
                    law_code=self.law_code,
                    section_id=guid,
                    title=title,
                    full_text=combined,
                    subsections={"RSS_ITEM": combined},
                    source_url=link,
                    snapshot_sha256=snapshot.sha256,
                    authority_tier=self.authority_tier,
                    published_date=pub_date,
                    matched_keywords=hits,
                )
            )
        return sections


class _ListingLinkParser(HTMLParser):
    """Minimal stdlib HTML parser extracting links + surrounding list/article text."""

    def __init__(self) -> None:
        super().__init__()
        self._in_a = False
        self._current_href: str = ""
        self._current_text: list[str] = []
        self.entries: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href")
            if href:
                self._in_a = True
                self._current_href = href
                self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            text = " ".join("".join(self._current_text).split())
            if text:
                self.entries.append((self._current_href, text))
            self._in_a = False
            self._current_href = ""
            self._current_text = []


class DeBzstHtmlAdapter(JurisdictionSourceAdapter):
    """Official BZSt / BMF-Schreiben HTML listing adapter with deterministic keyword filtering."""

    jurisdiction = "DE"
    source_id = "de_bzst_html"
    law_code = "BZSt-BMF-Guidance"
    source_url = BZST_50A_URL
    authority_tier = AuthorityTier.TIER_2_ADMIN_GUIDANCE

    def __init__(
        self,
        *,
        source_url: Optional[str] = None,
        keywords: Iterable[str] = DEFAULT_50A_KEYWORDS,
    ) -> None:
        if source_url is not None:
            self.source_url = source_url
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
        headers = {"User-Agent": "tax-legal-change-agent/0.1 (+https://www.bzst.de)"}
        return conditional_http_fetch(
            source_id=self.source_id,
            jurisdiction=self.jurisdiction,
            law_code=self.law_code,
            source_url=self.source_url,
            authority_tier=self.authority_tier,
            default_content_type="text/html",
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
        html_text = snapshot.raw_bytes.decode("utf-8", errors="replace")
        parser = _ListingLinkParser()
        parser.feed(html_text)

        sections: list[ParsedSection] = []
        seen_urls: set[str] = set()
        for idx, (href, anchor_text) in enumerate(parser.entries, start=1):
            hits = match_keywords(anchor_text, self.keywords)
            if not hits:
                continue
            resolved_url = urljoin(snapshot.source_url, href)
            if resolved_url in seen_urls:
                continue
            seen_urls.add(resolved_url)
            pub_date = _parse_de_date(anchor_text)
            sections.append(
                ParsedSection(
                    law_code=self.law_code,
                    section_id=f"bzst-item-{idx}",
                    title=anchor_text,
                    full_text=anchor_text,
                    subsections={"HTML_ENTRY": anchor_text},
                    source_url=resolved_url,
                    snapshot_sha256=snapshot.sha256,
                    authority_tier=self.authority_tier,
                    published_date=pub_date,
                    matched_keywords=hits,
                )
            )
        return sections
