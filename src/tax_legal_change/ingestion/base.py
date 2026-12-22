"""Pluggable base abstractions for jurisdiction-specific deterministic legal source adapters."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from typing import Literal, Optional

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.models import AuthorityTier


class RawSnapshot(BaseModel):
    """Immutable raw official source payload captured with cryptographic provenance."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    jurisdiction: str
    law_code: str
    source_url: str
    authority_tier: AuthorityTier
    content_type: str
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    sha256: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    raw_bytes: bytes = Field(..., exclude=True)
    metadata: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def from_bytes(
        cls,
        *,
        source_id: str,
        jurisdiction: str,
        law_code: str,
        source_url: str,
        authority_tier: AuthorityTier,
        content_type: str,
        raw_bytes: bytes,
        fetched_at: Optional[datetime] = None,
        metadata: Optional[dict[str, str]] = None,
    ) -> "RawSnapshot":
        digest = hashlib.sha256(raw_bytes).hexdigest()
        return cls(
            source_id=source_id,
            jurisdiction=jurisdiction,
            law_code=law_code,
            source_url=source_url,
            authority_tier=authority_tier,
            content_type=content_type,
            fetched_at=fetched_at or datetime.now(timezone.utc),
            sha256=digest,
            raw_bytes=raw_bytes,
            metadata=metadata or {},
        )


class ParsedSection(BaseModel):
    """Deterministically parsed statutory section or administrative guidance entry."""

    model_config = ConfigDict(extra="forbid")

    law_code: str
    section_id: str  # e.g., "§ 50a", "§ 50c", "§ 4", or guidance item ID
    title: str = ""
    full_text: str
    subsections: dict[str, str] = Field(
        default_factory=dict,
        description="Mapping of subsection label (e.g. 'Abs. 1', 'Abs. 2') to exact text.",
    )
    source_url: str
    snapshot_sha256: str
    authority_tier: AuthorityTier
    published_date: Optional[date] = None
    stand_note: Optional[str] = None
    matched_keywords: list[str] = Field(default_factory=list)


class SubsectionDiff(BaseModel):
    """Paragraph/subsection-level structural change inside a statutory section."""

    model_config = ConfigDict(extra="forbid")

    subsection_label: str  # e.g., "Abs. 2"
    change_type: str  # "ADDED" | "REMOVED" | "MODIFIED"
    old_text: str = ""
    new_text: str = ""
    unified_diff: str = ""


class SectionDiff(BaseModel):
    """Structural diff for a single statutory section between two archived snapshots."""

    model_config = ConfigDict(extra="forbid")

    jurisdiction: str
    law_code: str
    section_id: str
    title: str = ""
    change_type: str  # "ADDED" | "REMOVED" | "MODIFIED"
    authority_tier: AuthorityTier
    source_url: str
    previous_snapshot_sha256: Optional[str] = None
    new_snapshot_sha256: str
    published_date: Optional[date] = None
    old_text: str = ""
    new_text: str = ""
    subsection_diffs: list[SubsectionDiff] = Field(default_factory=list)
    unified_diff: str = ""


class ConditionalFetchResult(BaseModel):
    """Outcome of an HTTP conditional poll (HEAD pre-check / If-None-Match / If-Modified-Since)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["MODIFIED", "NOT_MODIFIED"]
    http_status: int
    snapshot: Optional[RawSnapshot] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None

    @property
    def not_modified(self) -> bool:
        return self.status == "NOT_MODIFIED"


def conditional_http_fetch(
    *,
    source_id: str,
    jurisdiction: str,
    law_code: str,
    source_url: str,
    authority_tier: AuthorityTier,
    default_content_type: str,
    base_headers: Optional[dict[str, str]] = None,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
    timeout_seconds: float = 20.0,
    use_head_precheck: bool = True,
    client: Optional[httpx.Client] = None,
) -> ConditionalFetchResult:
    """Perform conditional HTTP fetch using HEAD pre-check and If-None-Match / If-Modified-Since.

    Short-circuits gracefully on HTTP 304 Not Modified (or matching HEAD ETag/Last-Modified)
    without downloading the response payload.
    """
    headers: dict[str, str] = dict(base_headers or {})
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    owns_client = client is None
    http_client = client or httpx.Client(follow_redirects=True, timeout=timeout_seconds)
    try:
        # Optional lightweight HEAD pre-check when we already hold cache validators
        if use_head_precheck and (etag or last_modified):
            try:
                head_resp = http_client.head(source_url, headers=headers)
                if head_resp.status_code == 304:
                    return ConditionalFetchResult(
                        status="NOT_MODIFIED",
                        http_status=304,
                        etag=head_resp.headers.get("etag") or etag,
                        last_modified=head_resp.headers.get("last-modified") or last_modified,
                    )
                if head_resp.status_code == 200:
                    resp_etag = head_resp.headers.get("etag")
                    resp_lm = head_resp.headers.get("last-modified")
                    if (etag and resp_etag and resp_etag == etag) or (
                        not etag and last_modified and resp_lm and resp_lm == last_modified
                    ):
                        return ConditionalFetchResult(
                            status="NOT_MODIFIED",
                            http_status=304,
                            etag=resp_etag or etag,
                            last_modified=resp_lm or last_modified,
                        )
            except httpx.HTTPError:
                # Some government endpoints disable or fail HEAD; fall through cleanly to GET.
                pass

        resp = http_client.get(source_url, headers=headers)
        if resp.status_code == 304:
            return ConditionalFetchResult(
                status="NOT_MODIFIED",
                http_status=304,
                etag=resp.headers.get("etag") or etag,
                last_modified=resp.headers.get("last-modified") or last_modified,
            )

        resp.raise_for_status()
        resp_etag = resp.headers.get("etag") or None
        resp_lm = resp.headers.get("last-modified") or None
        content_type = resp.headers.get("content-type", default_content_type)
        metadata: dict[str, str] = {}
        if resp_etag:
            metadata["etag"] = resp_etag
        if resp_lm:
            metadata["last_modified"] = resp_lm

        snapshot = RawSnapshot.from_bytes(
            source_id=source_id,
            jurisdiction=jurisdiction,
            law_code=law_code,
            source_url=str(resp.url),
            authority_tier=authority_tier,
            content_type=content_type,
            raw_bytes=resp.content,
            metadata=metadata,
        )
        return ConditionalFetchResult(
            status="MODIFIED",
            http_status=resp.status_code,
            snapshot=snapshot,
            etag=resp_etag,
            last_modified=resp_lm,
        )
    finally:
        if owns_client:
            http_client.close()


class JurisdictionSourceAdapter(ABC):
    """Pluggable adapter interface for country-specific official legal sources.

    Future jurisdictions (e.g. FR, UK, US, JP) implement this interface without
    modifying Layer 2 (analysis), Layer 3 (governance), or Layer 4 (A2A handoff).
    """

    jurisdiction: str
    source_id: str
    law_code: str
    source_url: str
    authority_tier: AuthorityTier

    @abstractmethod
    def fetch_live(self, timeout_seconds: float = 20.0) -> RawSnapshot:
        """Fetch raw official source bytes live from the primary government endpoint."""

    def fetch_conditional(
        self,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        timeout_seconds: float = 20.0,
        use_head_precheck: bool = True,
        client: Optional[httpx.Client] = None,
    ) -> ConditionalFetchResult:
        """Fetch conditionally with ETag/Last-Modified; default falls back to fetch_live()."""
        snapshot = self.fetch_live(timeout_seconds=timeout_seconds)
        return ConditionalFetchResult(
            status="MODIFIED",
            http_status=200,
            snapshot=snapshot,
            etag=snapshot.metadata.get("etag"),
            last_modified=snapshot.metadata.get("last_modified"),
        )

    @abstractmethod
    def parse_snapshot(self, snapshot: RawSnapshot) -> list[ParsedSection]:
        """Deterministically parse raw snapshot bytes into structured legal sections."""

    def load_bytes(
        self,
        raw_bytes: bytes,
        *,
        content_type: str = "application/xml",
        source_url: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
    ) -> RawSnapshot:
        """Create a RawSnapshot deterministically from local or fixture bytes."""
        return RawSnapshot.from_bytes(
            source_id=self.source_id,
            jurisdiction=self.jurisdiction,
            law_code=self.law_code,
            source_url=source_url or self.source_url,
            authority_tier=self.authority_tier,
            content_type=content_type,
            raw_bytes=raw_bytes,
            metadata=metadata,
        )
