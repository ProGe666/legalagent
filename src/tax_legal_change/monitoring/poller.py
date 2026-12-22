"""Pattern 1: Incremental conditional HTTP / SHA-256 polling engine (`poll-once`)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional

import httpx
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
from tax_legal_change.ingestion.base import RawSnapshot
from tax_legal_change.ingestion.diff import compute_section_diffs
from tax_legal_change.ingestion.registry import (
    JurisdictionRegistry,
    RegisteredSource,
    build_default_registry,
)
from tax_legal_change.ingestion.tier3_early_warning import (
    EarlyWarningAlert,
    Tier3EarlyWarningAdapter,
)
from tax_legal_change.models import AuthorityTier
from tax_legal_change.monitoring.state import (
    MonitorStateStore,
    SourceMonitorState,
)


class PollSourceResult(BaseModel):
    """Per-source incremental polling outcome."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    jurisdiction: str
    authority_tier: AuthorityTier
    source_url: str
    status: Literal[
        "BASELINE_INITIALIZED",
        "UNCHANGED_304",
        "UNCHANGED_SHA256",
        "UNCHANGED_CONTENT",
        "CHANGE_DETECTED",
        "EARLY_WARNING",
        "ERROR",
    ]
    http_status: Optional[int] = None
    previous_snapshot_sha256: Optional[str] = None
    snapshot_sha256: Optional[str] = None
    change_id: Optional[str] = None
    approval_id: Optional[str] = None
    verification_passed: Optional[bool] = None
    review_packet_path: Optional[str] = None
    new_item_ids: list[str] = Field(default_factory=list)
    early_warning_ids: list[str] = Field(default_factory=list)
    error: Optional[str] = None


class PollSummary(BaseModel):
    """Summary JSON written to `<out_dir>/poll_summary.json` after each `poll-once` run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0.0"] = "1.0.0"
    jurisdiction: str
    polled_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    changes_detected: bool = False
    early_warnings_detected: bool = False
    change_ids: list[str] = Field(default_factory=list)
    early_warnings: list[dict] = Field(default_factory=list)
    review_packet_paths: list[str] = Field(default_factory=list)
    source_results: list[PollSourceResult] = Field(default_factory=list)


def _guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".zip":
        return "application/zip"
    if suffix == ".json":
        return "application/json"
    if suffix in (".html", ".htm"):
        return "text/html"
    return "application/xml"


def _find_offline_fixture(offline_dir: Path, source: RegisteredSource) -> Optional[Path]:
    candidates: list[str] = list(source.fixture_filenames)
    for ext in (".xml", ".zip", ".html", ".json"):
        cand = f"{source.source_id}{ext}"
        if cand not in candidates:
            candidates.insert(0, cand)
    for name in candidates:
        path = offline_dir / name
        if path.is_file():
            return path
    return None


def _render_early_warning_markdown(alert: EarlyWarningAlert) -> str:
    lines = [
        f"# Tier-3 Early Warning Notice — `{alert.alert_id}`",
        "",
        "> **GOVERNANCE NOTICE (AWARENESS ONLY)**:",
        f"> {alert.governance_notice}",
        "",
        f"- **Jurisdiction**: `{alert.jurisdiction}`",
        f"- **Authority Tier**: `{alert.authority_tier.value}`",
        f"- **Dispatch Eligible**: `{alert.dispatch_eligible}` (HARD BLOCKED)",
        f"- **Source**: {alert.source_name} (`{alert.source_id}`)",
        f"- **Published Date**: `{alert.published_date.isoformat() if alert.published_date else 'N/A'}`",
        f"- **Matched Keywords**: {', '.join(alert.matched_keywords) or 'N/A'}",
        f"- **Reference URL**: {alert.url}",
        f"- **Snapshot SHA-256**: `{alert.snapshot_sha256}`",
        "",
        "## Headline & Summary",
        f"**{alert.title}**",
        "",
        alert.summary or "(No summary text)",
        "",
    ]
    return "\n".join(lines)


class IncrementalMonitorPoller:
    """Runs incremental conditional HTTP / SHA-256 polling across all registered sources for a jurisdiction."""

    def __init__(
        self,
        *,
        state_dir: Path | str,
        out_dir: Path | str,
        registry: Optional[JurisdictionRegistry] = None,
        extractor: Optional[RuleChangeExtractor] = None,
        baseline_config: Optional[Tax50aEngineConfig] = None,
        solz_rate: Decimal = DEFAULT_SOLZ_RATE,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.out_dir = Path(out_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self.state_store = MonitorStateStore(self.state_dir)
        self.archive = SnapshotArchive(self.state_dir / "snapshots")
        self.approval_store = ApprovalStore(self.state_dir / "approvals")
        self.registry = registry or build_default_registry()
        self.extractor = extractor or create_extractor(force_deterministic=True)
        self.baseline_config = baseline_config or Tax50aEngineConfig()
        self.solz_rate = solz_rate
        self.http_client = http_client

    def poll_once(
        self,
        *,
        jurisdiction: str = "DE",
        offline_fixture_dir: Optional[Path | str] = None,
        alert_on_baseline: bool = False,
        timeout_seconds: float = 20.0,
    ) -> PollSummary:
        """Execute one incremental polling cycle, updating state and emitting reports when changes occur."""
        code = jurisdiction.upper().strip()
        offline_dir = Path(offline_fixture_dir) if offline_fixture_dir is not None else None
        sources = self.registry.get_sources(code, include_disabled=(offline_dir is not None))

        state_doc = self.state_store.load()
        summary = PollSummary(jurisdiction=code)

        for source in sources:
            result, new_alerts = self._poll_source(
                source=source,
                prev_state=state_doc.sources.get(source.source_id),
                offline_dir=offline_dir,
                alert_on_baseline=alert_on_baseline,
                timeout_seconds=timeout_seconds,
                state_sources=state_doc.sources,
            )
            if result is None:
                continue
            summary.source_results.append(result)
            if result.change_id:
                summary.change_ids.append(result.change_id)
                summary.changes_detected = True
            if result.review_packet_path:
                summary.review_packet_paths.append(result.review_packet_path)
            if new_alerts:
                for alert in new_alerts:
                    summary.early_warnings.append(alert.model_dump(mode="json"))
                summary.early_warnings_detected = True

        self.state_store.save(state_doc)

        summary_path = self.out_dir / "poll_summary.json"
        summary_path.write_text(
            json.dumps(summary.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return summary

    def _poll_source(
        self,
        *,
        source: RegisteredSource,
        prev_state: Optional[SourceMonitorState],
        offline_dir: Optional[Path],
        alert_on_baseline: bool,
        timeout_seconds: float,
        state_sources: dict[str, SourceMonitorState],
    ) -> tuple[Optional[PollSourceResult], list[EarlyWarningAlert]]:
        now = datetime.now(timezone.utc)
        adapter = source.adapter

        # 1. Fetch snapshot (offline fixture or live conditional HTTP)
        http_status: Optional[int] = None
        etag: Optional[str] = prev_state.etag if prev_state else None
        last_modified: Optional[str] = prev_state.last_modified if prev_state else None

        if offline_dir is not None:
            fixture_path = _find_offline_fixture(offline_dir, source)
            if fixture_path is None:
                return None, []
            snapshot = adapter.load_bytes(
                fixture_path.read_bytes(),
                content_type=_guess_content_type(fixture_path),
                metadata={"offline_fixture": fixture_path.name},
            )
        else:
            try:
                fetch_res = adapter.fetch_conditional(
                    etag=prev_state.etag if prev_state else None,
                    last_modified=prev_state.last_modified if prev_state else None,
                    timeout_seconds=timeout_seconds,
                    client=self.http_client,
                )
            except Exception as exc:
                return (
                    PollSourceResult(
                        source_id=source.source_id,
                        jurisdiction=source.jurisdiction,
                        authority_tier=source.authority_tier,
                        source_url=adapter.source_url,
                        status="ERROR",
                        error=str(exc),
                    ),
                    [],
                )

            http_status = fetch_res.http_status
            etag = fetch_res.etag or etag
            last_modified = fetch_res.last_modified or last_modified

            if fetch_res.not_modified:
                if prev_state is not None:
                    state_sources[source.source_id] = prev_state.model_copy(
                        update={
                            "etag": etag,
                            "last_modified": last_modified,
                            "last_checked_at": now,
                        }
                    )
                return (
                    PollSourceResult(
                        source_id=source.source_id,
                        jurisdiction=source.jurisdiction,
                        authority_tier=source.authority_tier,
                        source_url=adapter.source_url,
                        status="UNCHANGED_304",
                        http_status=304,
                        previous_snapshot_sha256=prev_state.last_snapshot_sha256 if prev_state else None,
                        snapshot_sha256=prev_state.last_snapshot_sha256 if prev_state else None,
                    ),
                    [],
                )
            assert fetch_res.snapshot is not None
            snapshot = fetch_res.snapshot

        # 2. Fast SHA-256 unchanged short-circuit (zero parsing, zero extractor calls)
        if prev_state is not None and prev_state.last_snapshot_sha256 == snapshot.sha256:
            state_sources[source.source_id] = prev_state.model_copy(
                update={
                    "etag": etag,
                    "last_modified": last_modified,
                    "last_checked_at": now,
                }
            )
            return (
                PollSourceResult(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=source.authority_tier,
                    source_url=snapshot.source_url,
                    status="UNCHANGED_SHA256",
                    http_status=http_status,
                    previous_snapshot_sha256=prev_state.last_snapshot_sha256,
                    snapshot_sha256=snapshot.sha256,
                ),
                [],
            )

        # 3. Archive immutable raw snapshot
        self.archive.archive(snapshot)

        # 4. Tier-3 Early Warning branch (awareness-only, strictly blocked from TaxRuleChangeSpec & A2A)
        if source.authority_tier == AuthorityTier.TIER_3_EARLY_WARNING:
            return self._handle_tier3_snapshot(
                source=source,
                snapshot=snapshot,
                prev_state=prev_state,
                etag=etag,
                last_modified=last_modified,
                http_status=http_status,
                now=now,
                alert_on_baseline=alert_on_baseline,
                state_sources=state_sources,
            )

        # 5. Tier-1 / Tier-2 parsing & baseline handling
        new_sections = adapter.parse_snapshot(snapshot)
        new_section_ids = [s.section_id for s in new_sections]

        is_baseline = prev_state is None or prev_state.last_snapshot_sha256 is None
        if is_baseline and not alert_on_baseline:
            state_sources[source.source_id] = SourceMonitorState(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=source.authority_tier,
                source_url=snapshot.source_url,
                etag=etag,
                last_modified=last_modified,
                last_snapshot_sha256=snapshot.sha256,
                seen_item_ids=list(dict.fromkeys(new_section_ids)),
                last_checked_at=now,
                last_changed_at=None,
            )
            return (
                PollSourceResult(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=source.authority_tier,
                    source_url=snapshot.source_url,
                    status="BASELINE_INITIALIZED",
                    http_status=http_status,
                    snapshot_sha256=snapshot.sha256,
                ),
                [],
            )

        # 6. Compute material diffs against baseline
        prev_sha = prev_state.last_snapshot_sha256 if prev_state else None
        prev_seen = set(prev_state.seen_item_ids) if prev_state else set()
        if prev_sha and self.archive.has_snapshot(prev_sha):
            baseline_snapshot = self.archive.load(prev_sha)
            baseline_sections = adapter.parse_snapshot(baseline_snapshot)
        else:
            baseline_sections = []

        if source.authority_tier == AuthorityTier.TIER_2_ADMIN_GUIDANCE and not is_baseline:
            # Only alert when new filtered administrative guidance items appear
            unseen_sections = [s for s in new_sections if s.section_id not in prev_seen]
            if not unseen_sections:
                merged_seen = list(dict.fromkeys([*(prev_state.seen_item_ids if prev_state else []), *new_section_ids]))
                state_sources[source.source_id] = SourceMonitorState(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=source.authority_tier,
                    source_url=snapshot.source_url,
                    etag=etag,
                    last_modified=last_modified,
                    last_snapshot_sha256=snapshot.sha256,
                    seen_item_ids=merged_seen,
                    last_checked_at=now,
                    last_changed_at=prev_state.last_changed_at if prev_state else None,
                )
                return (
                    PollSourceResult(
                        source_id=source.source_id,
                        jurisdiction=source.jurisdiction,
                        authority_tier=source.authority_tier,
                        source_url=snapshot.source_url,
                        status="UNCHANGED_CONTENT",
                        http_status=http_status,
                        previous_snapshot_sha256=prev_sha,
                        snapshot_sha256=snapshot.sha256,
                    ),
                    [],
                )
            diffs = compute_section_diffs([], unseen_sections, jurisdiction=source.jurisdiction)
            new_item_ids = [s.section_id for s in unseen_sections]
        else:
            diffs = compute_section_diffs(baseline_sections, new_sections, jurisdiction=source.jurisdiction)
            new_item_ids = [d.section_id for d in diffs]

        merged_seen = list(dict.fromkeys([*(prev_state.seen_item_ids if prev_state else []), *new_section_ids]))
        if not diffs:
            state_sources[source.source_id] = SourceMonitorState(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=source.authority_tier,
                source_url=snapshot.source_url,
                etag=etag,
                last_modified=last_modified,
                last_snapshot_sha256=snapshot.sha256,
                seen_item_ids=merged_seen,
                last_checked_at=now,
                last_changed_at=prev_state.last_changed_at if prev_state else None,
            )
            return (
                PollSourceResult(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=source.authority_tier,
                    source_url=snapshot.source_url,
                    status="UNCHANGED_CONTENT",
                    http_status=http_status,
                    previous_snapshot_sha256=prev_sha,
                    snapshot_sha256=snapshot.sha256,
                ),
                [],
            )

        # 7. Material change detected -> Layer 2 Extraction + Layer 3 Verification + Golden Tests + HITL Packet
        spec = self.extractor.extract(diffs, solz_rate=self.solz_rate)
        record = self.approval_store.create_detected(spec)
        verification = verify_change_spec(spec, self.archive)
        golden_deltas = run_golden_regression_suite(spec, baseline_config=self.baseline_config)
        spec = spec.model_copy(
            update={
                "verification": verification,
                "golden_test_deltas": golden_deltas,
            }
        )

        if verification.passed:
            self.approval_store.mark_verified(spec)
            record, _ = self.approval_store.submit_for_human_approval(spec, diffs)

        # Always write the Markdown HITL review packet to `<out_dir>/<change_id>_review.md`
        review_md = render_review_packet_markdown(spec, diffs, record.approval_id)
        report_packet_path = self.out_dir / f"{spec.spec_id}_review.md"
        report_packet_path.write_text(review_md, encoding="utf-8")

        state_sources[source.source_id] = SourceMonitorState(
            source_id=source.source_id,
            jurisdiction=source.jurisdiction,
            authority_tier=source.authority_tier,
            source_url=snapshot.source_url,
            etag=etag,
            last_modified=last_modified,
            last_snapshot_sha256=snapshot.sha256,
            seen_item_ids=merged_seen,
            last_checked_at=now,
            last_changed_at=now,
        )

        return (
            PollSourceResult(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=source.authority_tier,
                source_url=snapshot.source_url,
                status="CHANGE_DETECTED",
                http_status=http_status,
                previous_snapshot_sha256=prev_sha,
                snapshot_sha256=snapshot.sha256,
                change_id=spec.spec_id,
                approval_id=record.approval_id,
                verification_passed=verification.passed,
                review_packet_path=str(report_packet_path),
                new_item_ids=new_item_ids,
            ),
            [],
        )

    def _handle_tier3_snapshot(
        self,
        *,
        source: RegisteredSource,
        snapshot: RawSnapshot,
        prev_state: Optional[SourceMonitorState],
        etag: Optional[str],
        last_modified: Optional[str],
        http_status: Optional[int],
        now: datetime,
        alert_on_baseline: bool,
        state_sources: dict[str, SourceMonitorState],
    ) -> tuple[PollSourceResult, list[EarlyWarningAlert]]:
        adapter = source.adapter
        sections = adapter.parse_snapshot(snapshot)
        all_item_ids = [s.section_id for s in sections]
        prev_seen = set(prev_state.seen_item_ids) if prev_state else set()
        is_baseline = prev_state is None or prev_state.last_snapshot_sha256 is None

        if is_baseline and not alert_on_baseline:
            state_sources[source.source_id] = SourceMonitorState(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                source_url=snapshot.source_url,
                etag=etag,
                last_modified=last_modified,
                last_snapshot_sha256=snapshot.sha256,
                seen_item_ids=list(dict.fromkeys(all_item_ids)),
                last_checked_at=now,
                last_changed_at=None,
            )
            return (
                PollSourceResult(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                    source_url=snapshot.source_url,
                    status="BASELINE_INITIALIZED",
                    http_status=http_status,
                    snapshot_sha256=snapshot.sha256,
                ),
                [],
            )

        if isinstance(adapter, Tier3EarlyWarningAdapter):
            alerts = adapter.extract_alerts(snapshot, exclude_item_ids=prev_seen)
        else:
            alerts = []
            for sec in sections:
                if sec.section_id in prev_seen:
                    continue
                digest = hashlib.sha256(
                    f"{source.jurisdiction}:{source.source_id}:{sec.section_id}".encode("utf-8")
                ).hexdigest()[:12].upper()
                alerts.append(
                    EarlyWarningAlert(
                        alert_id=f"EW-{source.jurisdiction}-{digest}",
                        jurisdiction=source.jurisdiction,
                        source_id=source.source_id,
                        source_name=source.name,
                        title=sec.title,
                        summary=sec.full_text,
                        url=sec.source_url,
                        published_date=sec.published_date,
                        matched_keywords=sec.matched_keywords,
                        snapshot_sha256=snapshot.sha256,
                    )
                )

        merged_seen = list(dict.fromkeys([*(prev_state.seen_item_ids if prev_state else []), *all_item_ids]))
        if not alerts:
            state_sources[source.source_id] = SourceMonitorState(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                source_url=snapshot.source_url,
                etag=etag,
                last_modified=last_modified,
                last_snapshot_sha256=snapshot.sha256,
                seen_item_ids=merged_seen,
                last_checked_at=now,
                last_changed_at=prev_state.last_changed_at if prev_state else None,
            )
            return (
                PollSourceResult(
                    source_id=source.source_id,
                    jurisdiction=source.jurisdiction,
                    authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                    source_url=snapshot.source_url,
                    status="UNCHANGED_CONTENT",
                    http_status=http_status,
                    previous_snapshot_sha256=prev_state.last_snapshot_sha256 if prev_state else None,
                    snapshot_sha256=snapshot.sha256,
                ),
                [],
            )

        for alert in alerts:
            notice_path = self.out_dir / f"{alert.alert_id}_early_warning.md"
            notice_path.write_text(_render_early_warning_markdown(alert), encoding="utf-8")

        state_sources[source.source_id] = SourceMonitorState(
            source_id=source.source_id,
            jurisdiction=source.jurisdiction,
            authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
            source_url=snapshot.source_url,
            etag=etag,
            last_modified=last_modified,
            last_snapshot_sha256=snapshot.sha256,
            seen_item_ids=merged_seen,
            last_checked_at=now,
            last_changed_at=now,
        )

        return (
            PollSourceResult(
                source_id=source.source_id,
                jurisdiction=source.jurisdiction,
                authority_tier=AuthorityTier.TIER_3_EARLY_WARNING,
                source_url=snapshot.source_url,
                status="EARLY_WARNING",
                http_status=http_status,
                previous_snapshot_sha256=prev_state.last_snapshot_sha256 if prev_state else None,
                snapshot_sha256=snapshot.sha256,
                new_item_ids=[s.section_id for s in sections if s.section_id not in prev_seen],
                early_warning_ids=[a.alert_id for a in alerts],
            ),
            alerts,
        )
