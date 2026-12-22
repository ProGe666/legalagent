"""Pattern 2: `changedetection.io` Webhook Receiver -> Diff/Triage/Verification -> HITL Review Packet."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from tax_legal_change.analysis.de_50a_parser import DEFAULT_SOLZ_RATE
from tax_legal_change.analysis.extractor import RuleChangeExtractor, create_extractor
from tax_legal_change.governance.approval import ApprovalStore, render_review_packet_markdown
from tax_legal_change.governance.golden_tests import (
    Tax50aEngineConfig,
    run_golden_regression_suite,
)
from tax_legal_change.governance.verifier import verify_change_spec
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.base import RawSnapshot, SectionDiff, SubsectionDiff
from tax_legal_change.ingestion.de_bmf_bzst import DEFAULT_50A_KEYWORDS, match_keywords
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.ingestion.registry import (
    JurisdictionRegistry,
    RegisteredSource,
    build_default_registry,
)
from tax_legal_change.ingestion.tier3_early_warning import EarlyWarningAlert
from tax_legal_change.models import AuthorityTier
from tax_legal_change.monitoring.poller import _render_early_warning_markdown
from tax_legal_change.monitoring.state import MonitorStateStore, SourceMonitorState


class ChangeDetectionWebhookPayload(BaseModel):
    """Incoming JSON payload from `changedetection.io` (allows extra fields sent by watch templates)."""

    model_config = ConfigDict(extra="allow")

    watch_url: str = Field(..., min_length=1)
    watch_title: str = ""
    diff: str = ""
    current_snapshot: str = ""
    previous_snapshot: Optional[str] = None
    jurisdiction: Optional[str] = None
    authority_tier: Optional[AuthorityTier] = None
    watch_uuid: Optional[str] = None


class WebhookReceipt(BaseModel):
    """Structured JSON receipt returned to `changedetection.io` after pipeline triage & verification."""

    model_config = ConfigDict(extra="forbid")

    receipt_id: str
    status: Literal[
        "PENDING_HUMAN_APPROVAL",
        "HALTED_GUARDRAIL",
        "EARLY_WARNING_ONLY",
        "NO_MATERIAL_CHANGE",
    ]
    source_id: str
    jurisdiction: str
    authority_tier: AuthorityTier
    watch_url: str
    snapshot_sha256: str
    spec_id: Optional[str] = None
    approval_id: Optional[str] = None
    verification_passed: Optional[bool] = None
    verification_errors: list[str] = Field(default_factory=list)
    review_packet_path: Optional[str] = None
    blocked_from_config_dispatch: bool = False
    early_warning: Optional[dict] = None
    received_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def _derive_source_id_from_url(url: str, jurisdiction: str) -> str:
    parsed = urlparse(url)
    slug = re.sub(r"[^a-z0-9]+", "_", f"{parsed.netloc}_{parsed.path}".lower()).strip("_")
    return f"{jurisdiction.lower()}_webhook_{slug[:48] or 'watch'}"


def _try_adapter_diffs(
    *,
    matched_source: Optional[RegisteredSource],
    prev_snapshot: Optional[RawSnapshot],
    curr_snapshot: RawSnapshot,
    jurisdiction: str,
) -> list[SectionDiff]:
    if matched_source is None:
        return []
    try:
        new_sections = matched_source.adapter.parse_snapshot(curr_snapshot)
        if not new_sections:
            return []
        old_sections = matched_source.adapter.parse_snapshot(prev_snapshot) if prev_snapshot else []
        return compute_section_diffs(old_sections, new_sections, jurisdiction=jurisdiction)
    except Exception:
        return []


def create_webhook_receiver_app(
    *,
    state_dir: Path | str = "state",
    out_dir: Path | str = "reports",
    webhook_secret: Optional[str] = None,
    require_secret: bool = True,
    registry: Optional[JurisdictionRegistry] = None,
    extractor: Optional[RuleChangeExtractor] = None,
    baseline_config: Optional[Tax50aEngineConfig] = None,
    solz_rate: Decimal = DEFAULT_SOLZ_RATE,
) -> FastAPI:
    """Create FastAPI webhook receiver for `changedetection.io` Playwright DOM alerts."""
    state_root = Path(state_dir)
    out_root = Path(out_dir)
    state_root.mkdir(parents=True, exist_ok=True)
    out_root.mkdir(parents=True, exist_ok=True)

    reg = registry or build_default_registry()
    ext = extractor or create_extractor(force_deterministic=True)
    b_cfg = baseline_config or Tax50aEngineConfig()
    state_store = MonitorStateStore(state_root)
    archive = SnapshotArchive(state_root / "snapshots")
    approval_store = ApprovalStore(state_root / "approvals")

    app = FastAPI(
        title="Tax Legal Change changedetection.io Webhook Receiver",
        version="1.0.0",
    )
    app.state.receipts: list[WebhookReceipt] = []

    def _resolve_expected_secret() -> Optional[str]:
        if webhook_secret is not None:
            return webhook_secret
        return os.environ.get("WEBHOOK_SECRET") or None

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "service": "tax-legal-change-webhook-receiver",
            "registered_jurisdictions": reg.list_jurisdictions(),
        }

    @app.post("/webhooks/changedetection", response_model=WebhookReceipt)
    def receive_changedetection(
        payload: ChangeDetectionWebhookPayload,
        x_webhook_secret: Optional[str] = Header(default=None, alias="X-Webhook-Secret"),
    ) -> WebhookReceipt:
        expected_secret = _resolve_expected_secret()
        if expected_secret:
            if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, expected_secret):
                raise HTTPException(status_code=401, detail="Invalid or missing X-Webhook-Secret")
        elif require_secret:
            raise HTTPException(
                status_code=401,
                detail="Webhook secret authentication is required (set WEBHOOK_SECRET).",
            )

        matched_source = reg.match_source_by_url(payload.watch_url)
        jurisdiction = (
            payload.jurisdiction.upper().strip()
            if payload.jurisdiction
            else (matched_source.jurisdiction if matched_source else "DE")
        )
        authority_tier = (
            payload.authority_tier
            if payload.authority_tier is not None
            else (
                matched_source.authority_tier
                if matched_source
                else AuthorityTier.TIER_2_ADMIN_GUIDANCE
            )
        )
        source_id = (
            matched_source.source_id
            if matched_source
            else _derive_source_id_from_url(payload.watch_url, jurisdiction)
        )
        law_code = matched_source.law_code if matched_source else "WEBHOOK-MONITOR"

        snapshot_text = payload.current_snapshot.strip() or payload.diff.strip()
        if not snapshot_text:
            raise HTTPException(
                status_code=422,
                detail="Either current_snapshot or diff must be non-empty.",
            )

        raw_bytes = snapshot_text.encode("utf-8")
        content_type = "application/xml" if snapshot_text.lstrip().startswith("<") else "text/plain; charset=utf-8"
        curr_snapshot = RawSnapshot.from_bytes(
            source_id=source_id,
            jurisdiction=jurisdiction,
            law_code=law_code,
            source_url=payload.watch_url,
            authority_tier=authority_tier,
            content_type=content_type,
            raw_bytes=raw_bytes,
            metadata={
                "ingested_via": "changedetection.io",
                "watch_title": payload.watch_title,
                **({"watch_uuid": payload.watch_uuid} if payload.watch_uuid else {}),
            },
        )
        archive.archive(curr_snapshot)

        now = datetime.now(timezone.utc)
        receipt_id = f"WH-{uuid.uuid4().hex[:10].upper()}"

        # Tier-3 Early Warning is strictly awareness-only and blocked from TaxRuleChangeSpec / A2A
        if authority_tier == AuthorityTier.TIER_3_EARLY_WARNING:
            digest = hashlib.sha256(
                f"{jurisdiction}:{source_id}:{curr_snapshot.sha256}".encode("utf-8")
            ).hexdigest()[:12].upper()
            alert = EarlyWarningAlert(
                alert_id=f"EW-{jurisdiction}-{digest}",
                jurisdiction=jurisdiction,
                source_id=source_id,
                source_name=payload.watch_title or (matched_source.name if matched_source else source_id),
                title=payload.watch_title or f"Early warning update on {payload.watch_url}",
                summary=(payload.diff or snapshot_text)[:1000],
                url=payload.watch_url,
                matched_keywords=match_keywords(snapshot_text, DEFAULT_50A_KEYWORDS),
                snapshot_sha256=curr_snapshot.sha256,
            )
            notice_path = out_root / f"{alert.alert_id}_early_warning.md"
            notice_path.write_text(_render_early_warning_markdown(alert), encoding="utf-8")
            state_store.upsert_source(
                SourceMonitorState(
                    source_id=source_id,
                    jurisdiction=jurisdiction,
                    authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                    source_url=payload.watch_url,
                    last_snapshot_sha256=curr_snapshot.sha256,
                    last_checked_at=now,
                    last_changed_at=now,
                )
            )
            receipt = WebhookReceipt(
                receipt_id=receipt_id,
                status="EARLY_WARNING_ONLY",
                source_id=source_id,
                jurisdiction=jurisdiction,
                authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                watch_url=payload.watch_url,
                snapshot_sha256=curr_snapshot.sha256,
                review_packet_path=str(notice_path),
                blocked_from_config_dispatch=True,
                early_warning=alert.model_dump(mode="json"),
            )
            app.state.receipts.append(receipt)
            return receipt

        # Resolve previous snapshot (explicit payload field or persisted MonitorStateStore)
        prev_state = state_store.get_source(source_id)
        prev_snapshot: Optional[RawSnapshot] = None
        if payload.previous_snapshot:
            prev_snapshot = RawSnapshot.from_bytes(
                source_id=source_id,
                jurisdiction=jurisdiction,
                law_code=law_code,
                source_url=payload.watch_url,
                authority_tier=authority_tier,
                content_type=content_type,
                raw_bytes=payload.previous_snapshot.encode("utf-8"),
            )
            archive.archive(prev_snapshot)
        elif prev_state and prev_state.last_snapshot_sha256 and archive.has_snapshot(prev_state.last_snapshot_sha256):
            prev_snapshot = archive.load(prev_state.last_snapshot_sha256)

        if prev_snapshot is not None and prev_snapshot.sha256 == curr_snapshot.sha256 and not payload.diff.strip():
            receipt = WebhookReceipt(
                receipt_id=receipt_id,
                status="NO_MATERIAL_CHANGE",
                source_id=source_id,
                jurisdiction=jurisdiction,
                authority_tier=authority_tier,
                watch_url=payload.watch_url,
                snapshot_sha256=curr_snapshot.sha256,
            )
            app.state.receipts.append(receipt)
            return receipt

        # Try structured adapter parsing first (e.g. XML/RSS/HTML); fallback to direct webhook SectionDiff
        diffs = _try_adapter_diffs(
            matched_source=matched_source,
            prev_snapshot=prev_snapshot,
            curr_snapshot=curr_snapshot,
            jurisdiction=jurisdiction,
        )
        if not diffs:
            old_text = prev_snapshot.raw_bytes.decode("utf-8", errors="replace") if prev_snapshot else ""
            section_id = "§ 50a" if ("§ 50a" in snapshot_text or "50a" in payload.watch_title.lower()) and law_code == "EStG" else (payload.watch_title or source_id)
            diffs = [
                SectionDiff(
                    jurisdiction=jurisdiction,
                    law_code=law_code,
                    section_id=section_id,
                    title=payload.watch_title or source_id,
                    change_type="MODIFIED" if prev_snapshot else "ADDED",
                    authority_tier=authority_tier,
                    source_url=payload.watch_url,
                    previous_snapshot_sha256=prev_snapshot.sha256 if prev_snapshot else None,
                    new_snapshot_sha256=curr_snapshot.sha256,
                    old_text=old_text,
                    new_text=snapshot_text,
                    subsection_diffs=[
                        SubsectionDiff(
                            subsection_label="WEBHOOK_DOM_DIFF",
                            change_type="MODIFIED" if prev_snapshot else "ADDED",
                            old_text=old_text,
                            new_text=snapshot_text,
                            unified_diff=payload.diff,
                        )
                    ],
                    unified_diff=payload.diff,
                )
            ]

        spec = ext.extract(diffs, solz_rate=solz_rate)
        record = approval_store.create_detected(spec)
        verification = verify_change_spec(spec, archive)
        golden_deltas = run_golden_regression_suite(spec, baseline_config=b_cfg)
        spec = spec.model_copy(
            update={
                "verification": verification,
                "golden_test_deltas": golden_deltas,
            }
        )

        if verification.passed:
            approval_store.mark_verified(spec)
            record, _ = approval_store.submit_for_human_approval(spec, diffs)
            status: Literal["PENDING_HUMAN_APPROVAL", "HALTED_GUARDRAIL"] = "PENDING_HUMAN_APPROVAL"
        else:
            status = "HALTED_GUARDRAIL"

        review_md = render_review_packet_markdown(spec, diffs, record.approval_id)
        packet_path = out_root / f"{spec.spec_id}_review.md"
        packet_path.write_text(review_md, encoding="utf-8")

        state_store.upsert_source(
            SourceMonitorState(
                source_id=source_id,
                jurisdiction=jurisdiction,
                authority_tier=authority_tier,
                source_url=payload.watch_url,
                last_snapshot_sha256=curr_snapshot.sha256,
                seen_item_ids=list(dict.fromkeys([*(prev_state.seen_item_ids if prev_state else []), spec.spec_id])),
                last_checked_at=now,
                last_changed_at=now,
            )
        )

        receipt = WebhookReceipt(
            receipt_id=receipt_id,
            status=status,
            source_id=source_id,
            jurisdiction=jurisdiction,
            authority_tier=authority_tier,
            watch_url=payload.watch_url,
            snapshot_sha256=curr_snapshot.sha256,
            spec_id=spec.spec_id,
            approval_id=record.approval_id,
            verification_passed=verification.passed,
            verification_errors=verification.errors,
            review_packet_path=str(packet_path),
            blocked_from_config_dispatch=not verification.passed,
        )
        app.state.receipts.append(receipt)
        return receipt

    return app
