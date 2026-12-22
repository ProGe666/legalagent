"""CLI entrypoint for tax-legal-change-agent (`python -m tax_legal_change` / `tax-legal-change`)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Optional

import typer
import uvicorn

from tax_legal_change.analysis.de_50a_parser import extract_solz_rate
from tax_legal_change.governance.approval import ApprovalStore
from tax_legal_change.handoff.mock_config_agent_server import (
    RunningMockA2AServer,
    create_mock_config_agent_app,
)
from tax_legal_change.handoff.schema_export import (
    DEFAULT_SCHEMA_PATH,
    build_tax_rule_change_json_schema,
    export_schema,
)
from tax_legal_change.ingestion.archive import SnapshotArchive
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter, DeSolzgXmlAdapter
from tax_legal_change.monitoring.poller import IncrementalMonitorPoller
from tax_legal_change.monitoring.webhook_receiver import create_webhook_receiver_app
from tax_legal_change.pipeline import TaxLegalChangePipeline

app = typer.Typer(
    name="tax-legal-change",
    help="Germany EStG § 50a Withholding Tax Legal Change Monitoring, Governance & A2A Handoff CLI.",
    no_args_is_help=True,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_demo_fixtures() -> tuple[Path, Path]:
    fixtures_dir = _repo_root() / "tests" / "fixtures"
    return (
        fixtures_dir / "estg_50a_v1.xml",
        fixtures_dir / "estg_50a_v2_amended.xml",
    )


@app.command("export-schema")
def cmd_export_schema(
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        help="Destination path for exported JSON Schema (default: schemas/tax_rule_change_spec.schema.json).",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Verify that the existing schema file on disk matches the current Pydantic v2 model.",
    ),
) -> None:
    """Export (or verify sync of) the strict TaxRuleChangeSpec JSON Schema."""
    target = output or DEFAULT_SCHEMA_PATH
    expected_text = json.dumps(build_tax_rule_change_json_schema(), indent=2, ensure_ascii=False) + "\n"

    if check:
        if not target.exists():
            typer.secho(f"FAIL: Schema file does not exist at {target}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        current_text = target.read_text(encoding="utf-8")
        if current_text != expected_text:
            typer.secho(
                f"FAIL: Schema file {target} is out of sync with Pydantic models. Run `tax-legal-change export-schema`.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        typer.secho(f"OK: {target} is strictly in sync with TaxRuleChangeSpec.", fg=typer.colors.GREEN)
        return

    written = export_schema(target)
    typer.secho(f"Exported strict TaxRuleChangeSpec JSON Schema to {written}", fg=typer.colors.GREEN)


@app.command("fetch-live")
def cmd_fetch_live(
    timeout: float = typer.Option(20.0, "--timeout", help="HTTP timeout in seconds."),
    archive_dir: Optional[Path] = typer.Option(
        None,
        "--archive-dir",
        help="Optional directory to persist immutable SHA-256 snapshots.",
    ),
) -> None:
    """Fetch live official BMJ gesetze-im-internet.de EStG (§ 50a/§ 50c/§ 50d) & SolZG (§ 4) XML."""
    estg_adapter = DeEstgXmlAdapter()
    solzg_adapter = DeSolzgXmlAdapter()
    archive = SnapshotArchive(archive_dir) if archive_dir else None

    typer.echo(f"[1/2] Fetching official BMJ EStG XML ZIP: {estg_adapter.source_url}")
    try:
        estg_snap = estg_adapter.fetch_live(timeout_seconds=timeout)
    except Exception as exc:
        typer.secho(f"Network/fetch error for EStG XML: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    if archive:
        archive.archive(estg_snap)

    estg_sections = estg_adapter.parse_snapshot(estg_snap)
    typer.secho(f"  EStG SHA-256 : {estg_snap.sha256}", fg=typer.colors.CYAN)
    typer.echo(f"  Payload Size : {len(estg_snap.raw_bytes):,} bytes")
    if estg_snap.metadata:
        typer.echo(f"  HTTP Metadata: {estg_snap.metadata}")
    typer.echo(f"  Parsed Target Sections ({len(estg_sections)}):")
    for sec in estg_sections:
        snippet = sec.full_text.replace("\n", " ")[:220]
        typer.echo(f"    - {sec.law_code} {sec.section_id} ({sec.title}) | subsections={list(sec.subsections.keys())}")
        typer.echo(f"      Snippet: {snippet}...")

    typer.echo(f"\n[2/2] Fetching official BMJ SolZG 1995 XML ZIP: {solzg_adapter.source_url}")
    try:
        solzg_snap = solzg_adapter.fetch_live(timeout_seconds=timeout)
    except Exception as exc:
        typer.secho(f"Network/fetch error for SolZG XML: {exc}", fg=typer.colors.YELLOW, err=True)
        return

    if archive:
        archive.archive(solzg_snap)

    solzg_sections = solzg_adapter.parse_snapshot(solzg_snap)
    typer.secho(f"  SolZG SHA-256: {solzg_snap.sha256}", fg=typer.colors.CYAN)
    typer.echo(f"  Payload Size : {len(solzg_snap.raw_bytes):,} bytes")
    for sec in solzg_sections:
        rate = extract_solz_rate(sec.full_text)
        snippet = sec.full_text.replace("\n", " ")[:220]
        typer.echo(
            f"    - {sec.law_code} {sec.section_id} ({sec.title}) | parsed_rate={(rate * 100) if rate else 'N/A'}%"
        )
        typer.echo(f"      Snippet: {snippet}...")


@app.command("demo-e2e")
def cmd_demo_e2e(
    work_dir: Optional[Path] = typer.Option(
        None,
        "--work-dir",
        help="Optional persistent working directory for demo archive & HITL review packet.",
    ),
    reviewer: str = typer.Option(
        "steuerberater.mueller@example.de",
        "--reviewer",
        help="Human reviewer identity recorded in the HITL approval audit trail.",
    ),
) -> None:
    """Run the full 4-layer local E2E demonstration with live local A2A JSON-RPC 2.0 handoff."""
    v1_path, v2_path = _default_demo_fixtures()
    if not v1_path.exists() or not v2_path.exists():
        typer.secho(
            f"Missing demo fixtures at {v1_path} / {v2_path}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    tmp_ctx = None
    if work_dir is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="tax_legal_change_demo_")
        base_work = Path(tmp_ctx.name)
    else:
        base_work = work_dir
        base_work.mkdir(parents=True, exist_ok=True)

    try:
        archive = SnapshotArchive(base_work / "archive")
        approval_store = ApprovalStore(base_work / "approvals")
        adapter = DeEstgXmlAdapter()

        baseline_snap = adapter.load_bytes(
            v1_path.read_bytes(),
            content_type="application/xml",
            metadata={"fixture": v1_path.name},
        )
        amended_snap = adapter.load_bytes(
            v2_path.read_bytes(),
            content_type="application/xml",
            metadata={"fixture": v2_path.name},
        )

        typer.secho("=== Layer 1: Deterministic Ingestion, Archiving & Structural Diff ===", bold=True)
        pipeline = TaxLegalChangePipeline(archive=archive, approval_store=approval_store)
        stage = pipeline.process_snapshots(
            adapter=adapter,
            baseline_snapshot=baseline_snap,
            amended_snapshot=amended_snap,
        )
        typer.echo(f"  Baseline SHA-256 : {stage.baseline_snapshot.sha256}")
        typer.echo(f"  Amended SHA-256  : {stage.amended_snapshot.sha256}")
        typer.echo(f"  Detected Diffs   : {[f'{d.law_code} {d.section_id} ({d.change_type})' for d in stage.diffs]}")
        for d in stage.diffs:
            typer.echo(f"  Changed Subsecs  : {[s.subsection_label for s in d.subsection_diffs]}")

        typer.secho("\n=== Layer 2: Structured Extraction (TaxRuleChangeSpec) ===", bold=True)
        typer.echo(f"  Spec ID          : {stage.spec.spec_id}")
        typer.echo(f"  Idempotency Key  : {stage.spec.idempotency_key}")
        typer.echo(f"  Authority Tier   : {stage.spec.authority_tier.value}")
        for ch in stage.spec.changes:
            if ch.new_rates:
                typer.echo(
                    f"  Change           : {ch.parameter_key} [{ch.action.value}] "
                    f"base {ch.old_rates.base_wht_rate * 100 if ch.old_rates else 'N/A'}% -> {ch.new_rates.base_wht_rate * 100}% "
                    f"(combined {ch.new_rates.effective_combined_rate * 100}%, effective {ch.effective_from})"
                )
            elif ch.new_threshold:
                typer.echo(
                    f"  Change           : {ch.parameter_key} [{ch.action.value}] "
                    f"{ch.old_threshold.threshold_amount if ch.old_threshold else 'N/A'} EUR -> "
                    f"{ch.new_threshold.threshold_amount} EUR ({ch.new_threshold.per_unit}, effective {ch.effective_from})"
                )

        typer.secho("\n=== Layer 3: Zero-Hallucination Guardrails, Golden Tests & HITL ===", bold=True)
        v = stage.spec.verification
        assert v is not None
        typer.echo(
            f"  Verification     : passed={v.passed} | verbatim={v.verbatim_citations_verified} | "
            f"math={v.math_checks_passed} | tier={v.authority_tier_eligible} | ambiguity={v.ambiguity_gate_passed}"
        )
        if not v.passed:
            typer.secho(f"  BLOCKED: {v.errors}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)

        typer.echo("  Golden Regression Deltas:")
        for gt in stage.spec.golden_test_deltas:
            typer.echo(
                f"    - {gt.case_id}: gross={gt.gross_amount_eur} EUR | "
                f"old={gt.old_total_tax_eur} EUR -> new={gt.new_total_tax_eur} EUR (delta={gt.delta_total_tax_eur:+} EUR)"
            )
        typer.echo(f"  HITL State       : {stage.approval_record.state.value} (approval_id={stage.approval_record.approval_id})")
        typer.echo(f"  Review Packet    : {stage.review_packet_path}")

        typer.secho("\n=== Layer 4: Human Approval & A2A JSON-RPC 2.0 Config-Update Handoff ===", bold=True)
        with RunningMockA2AServer() as server:
            typer.echo(f"  Mock A2A Agent   : {server.base_url}/.well-known/agent-card.json")
            dispatched_rec, approved_spec, a2a_task = pipeline.approve_and_dispatch(
                spec=stage.spec,
                reviewer=reviewer,
                downstream_agent_url=server.base_url,
            )
            typer.echo(f"  Approved By      : {approved_spec.approved_by} ({approved_spec.human_approval_id})")
            typer.echo(f"  Final HITL State : {dispatched_rec.state.value}")
            typer.secho(
                f"  A2A Task Receipt : task_id={a2a_task.id} | status={a2a_task.status.state} | "
                f"artifacts={[a.name for a in a2a_task.artifacts]}",
                fg=typer.colors.GREEN,
            )
            if a2a_task.artifacts and a2a_task.artifacts[0].parts:
                receipt = a2a_task.artifacts[0].parts[0].model_dump(mode="json")
                typer.echo(f"  Receipt Artifact : {json.dumps(receipt.get('data', {}), indent=2)}")
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


@app.command("serve-mock-agent")
def cmd_serve_mock_agent(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port"),
) -> None:
    """Start the standalone A2A-compliant mock downstream Config-Update Agent server."""
    base_url = f"http://{host}:{port}"
    typer.echo(f"Starting Mock A2A Config-Update Agent at {base_url}")
    typer.echo(f"AgentCard discovery URL: {base_url}/.well-known/agent-card.json")
    fastapi_app = create_mock_config_agent_app(public_base_url=base_url)
    uvicorn.run(fastapi_app, host=host, port=port)


@app.command("poll-once")
def cmd_poll_once(
    jurisdiction: str = typer.Option(
        "DE",
        "--jurisdiction",
        "-j",
        help="ISO 3166-1 alpha-2 jurisdiction code registered in JurisdictionRegistry (default: DE).",
    ),
    state_dir: Path = typer.Option(
        Path("state"),
        "--state-dir",
        help="Directory holding persistent monitor_state.json, snapshots/, and approvals/.",
    ),
    out_dir: Path = typer.Option(
        Path("reports"),
        "--out-dir",
        help="Directory where poll_summary.json and <change_id>_review.md packets are written.",
    ),
    offline_fixture_dir: Optional[Path] = typer.Option(
        None,
        "--offline-fixture-dir",
        help="Optional directory of offline source fixtures to poll without live network access.",
    ),
    alert_on_baseline: bool = typer.Option(
        False,
        "--alert-on-baseline",
        help="Emit alerts/review packets even on the very first baseline initialization run.",
    ),
    timeout: float = typer.Option(
        20.0,
        "--timeout",
        help="HTTP timeout in seconds for conditional requests.",
    ),
) -> None:
    """Run one incremental conditional-HTTP / SHA-256 monitoring cycle (Pattern 1 & GitHub Actions MVP)."""
    poller = IncrementalMonitorPoller(state_dir=state_dir, out_dir=out_dir)
    try:
        summary = poller.poll_once(
            jurisdiction=jurisdiction,
            offline_fixture_dir=offline_fixture_dir,
            alert_on_baseline=alert_on_baseline,
            timeout_seconds=timeout,
        )
    except KeyError as exc:
        typer.secho(f"ERROR: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    typer.secho(f"=== Incremental Poll Summary ({summary.jurisdiction}) ===", bold=True)
    for res in summary.source_results:
        extra = ""
        if res.change_id:
            extra = f" | change_id={res.change_id} | verified={res.verification_passed}"
        elif res.early_warning_ids:
            extra = f" | early_warnings={res.early_warning_ids} (AWARENESS ONLY)"
        elif res.error:
            extra = f" | error={res.error}"
        typer.echo(f"  - [{res.authority_tier.value}] {res.source_id}: {res.status}{extra}")

    typer.echo(f"  changes_detected        : {summary.changes_detected}")
    typer.echo(f"  change_ids              : {summary.change_ids}")
    typer.echo(f"  early_warnings_count    : {len(summary.early_warnings)}")
    typer.echo(f"  review_packet_paths     : {summary.review_packet_paths}")
    typer.secho(f"  summary_json            : {Path(out_dir) / 'poll_summary.json'}", fg=typer.colors.CYAN)


@app.command("serve-webhook")
def cmd_serve_webhook(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8081, "--port"),
    state_dir: Path = typer.Option(Path("state"), "--state-dir"),
    out_dir: Path = typer.Option(Path("reports"), "--out-dir"),
    webhook_secret: Optional[str] = typer.Option(
        None,
        "--webhook-secret",
        envvar="WEBHOOK_SECRET",
        help="Shared secret validated against the X-Webhook-Secret header.",
    ),
) -> None:
    """Start the FastAPI changedetection.io webhook receiver (Pattern 2)."""
    typer.echo(f"Starting changedetection.io Webhook Receiver at http://{host}:{port}")
    typer.echo(f"  Endpoint : POST http://{host}:{port}/webhooks/changedetection")
    typer.echo(f"  Health   : GET  http://{host}:{port}/health")
    fastapi_app = create_webhook_receiver_app(
        state_dir=state_dir,
        out_dir=out_dir,
        webhook_secret=webhook_secret,
    )
    uvicorn.run(fastapi_app, host=host, port=port)


if __name__ == "__main__":
    app()
