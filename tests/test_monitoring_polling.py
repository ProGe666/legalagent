"""Pattern 1 tests: Incremental polling (`poll-once`), HTTP 304, SHA-256 skipping, state & registry."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
from typer.testing import CliRunner

from tax_legal_change.analysis.extractor import DeterministicRuleExtractor
from tax_legal_change.cli import app
from tax_legal_change.ingestion.base import JurisdictionSourceAdapter, ParsedSection, RawSnapshot
from tax_legal_change.ingestion.de_estg_xml import DeEstgXmlAdapter
from tax_legal_change.ingestion.registry import JurisdictionRegistry, build_default_registry
from tax_legal_change.models import AuthorityTier
from tax_legal_change.monitoring.poller import IncrementalMonitorPoller
from tax_legal_change.monitoring.state import MonitorStateStore

FIXTURES = Path(__file__).parent / "fixtures"


class _SpyExtractor(DeterministicRuleExtractor):
    """Wraps DeterministicRuleExtractor to verify extractor is NEVER called on 304/SHA-256 skip."""

    def __init__(self) -> None:
        self.call_count = 0

    def extract(self, *args, **kwargs):
        self.call_count += 1
        return super().extract(*args, **kwargs)


def test_poll_once_baseline_sha256_skip_and_real_diff_detection(tmp_path: Path):
    fixtures_dir = tmp_path / "offline_sources"
    fixtures_dir.mkdir()
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"

    # Seed baseline v1 XML + SolZG + BMF RSS
    shutil.copy(FIXTURES / "estg_50a_v1.xml", fixtures_dir / "de_bmj_estg_xml.xml")
    shutil.copy(FIXTURES / "solzg_v1.xml", fixtures_dir / "de_bmj_solzg_xml.xml")
    shutil.copy(FIXTURES / "bmf_rss_sample.xml", fixtures_dir / "de_bmf_rss.xml")

    spy = _SpyExtractor()
    poller = IncrementalMonitorPoller(state_dir=state_dir, out_dir=out_dir, extractor=spy)

    # 1. Baseline initialization: NO false-positive alert, zero extractor calls
    s1 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert s1.changes_detected is False
    assert s1.change_ids == []
    assert s1.review_packet_paths == []
    assert spy.call_count == 0
    assert all(r.status == "BASELINE_INITIALIZED" for r in s1.source_results)
    assert (state_dir / "monitor_state.json").exists()
    assert (out_dir / "poll_summary.json").exists()

    state_doc = MonitorStateStore(state_dir).load()
    assert "de_bmj_estg_xml" in state_doc.sources
    assert state_doc.sources["de_bmj_estg_xml"].last_snapshot_sha256 is not None
    assert state_doc.sources["de_bmj_estg_xml"].last_changed_at is None

    # 2. Unchanged second run: SHA-256 short-circuit, zero extractor calls
    s2 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert s2.changes_detected is False
    assert spy.call_count == 0
    assert all(r.status == "UNCHANGED_SHA256" for r in s2.source_results)

    # 3. Real statutory amendment (v1 -> v2_amended): triggers extraction, guardrails, golden tests & HITL packet
    shutil.copy(FIXTURES / "estg_50a_v2_amended.xml", fixtures_dir / "de_bmj_estg_xml.xml")
    s3 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert s3.changes_detected is True
    assert len(s3.change_ids) == 1
    assert spy.call_count == 1
    assert len(s3.review_packet_paths) == 1

    packet_path = Path(s3.review_packet_paths[0])
    assert packet_path.exists()
    assert packet_path.name == f"{s3.change_ids[0]}_review.md"
    packet_md = packet_path.read_text(encoding="utf-8")
    assert "Golden Regression Test Delta" in packet_md
    assert "12 Prozent" in packet_md
    assert "500 Euro" in packet_md

    summary_json = json.loads((out_dir / "poll_summary.json").read_text(encoding="utf-8"))
    assert summary_json["changes_detected"] is True
    assert summary_json["change_ids"] == s3.change_ids
    assert summary_json["review_packet_paths"] == [str(packet_path)]

    estg_result = [r for r in s3.source_results if r.source_id == "de_bmj_estg_xml"][0]
    assert estg_result.status == "CHANGE_DETECTED"
    assert estg_result.verification_passed is True
    solzg_result = [r for r in s3.source_results if r.source_id == "de_bmj_solzg_xml"][0]
    assert solzg_result.status == "UNCHANGED_SHA256"


def test_poll_once_http_304_not_modified_short_circuits_without_extractor(tmp_path: Path):
    """Conditional HTTP polling sends If-None-Match/If-Modified-Since and skips download/extractor on 304."""
    v1_bytes = (FIXTURES / "estg_50a_v1.xml").read_bytes()
    v2_bytes = (FIXTURES / "estg_50a_v2_amended.xml").read_bytes()

    server_state = {
        "etag": '"estg-v1"',
        "last_modified": "Mon, 15 Dec 2026 08:00:00 GMT",
        "body": v1_bytes,
        "requests": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        server_state["requests"].append(
            {
                "method": request.method,
                "if_none_match": request.headers.get("if-none-match"),
                "if_modified_since": request.headers.get("if-modified-since"),
            }
        )
        inm = request.headers.get("if-none-match")
        if inm == server_state["etag"]:
            return httpx.Response(
                304,
                headers={
                    "ETag": server_state["etag"],
                    "Last-Modified": server_state["last_modified"],
                },
            )
        headers = {
            "ETag": server_state["etag"],
            "Last-Modified": server_state["last_modified"],
            "Content-Type": "application/xml",
        }
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        return httpx.Response(200, content=server_state["body"], headers=headers)

    registry = JurisdictionRegistry()
    registry.register_source(
        "DE",
        DeEstgXmlAdapter(source_url="https://mock.gesetze.local/estg/xml.zip"),
        name="Mock DE EStG XML",
    )

    spy = _SpyExtractor()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = IncrementalMonitorPoller(
            state_dir=tmp_path / "state",
            out_dir=tmp_path / "reports",
            registry=registry,
            extractor=spy,
            http_client=client,
        )

        # Run 1: Baseline 200 OK
        r1 = poller.poll_once(jurisdiction="DE")
        assert r1.changes_detected is False
        assert r1.source_results[0].status == "BASELINE_INITIALIZED"
        assert spy.call_count == 0

        stored = MonitorStateStore(tmp_path / "state").get_source("de_bmj_estg_xml")
        assert stored is not None
        assert stored.etag == '"estg-v1"'
        assert stored.last_modified == "Mon, 15 Dec 2026 08:00:00 GMT"

        # Run 2: HTTP 304 Not Modified via HEAD pre-check -> no GET download, zero extractor calls
        server_state["requests"].clear()
        r2 = poller.poll_once(jurisdiction="DE")
        assert r2.changes_detected is False
        assert r2.source_results[0].status == "UNCHANGED_304"
        assert r2.source_results[0].http_status == 304
        assert spy.call_count == 0
        assert len(server_state["requests"]) == 1
        assert server_state["requests"][0]["method"] == "HEAD"
        assert server_state["requests"][0]["if_none_match"] == '"estg-v1"'
        assert server_state["requests"][0]["if_modified_since"] == "Mon, 15 Dec 2026 08:00:00 GMT"

        # Run 3: ETag changes & amended statute published -> 200 OK -> CHANGE_DETECTED
        server_state["etag"] = '"estg-v2"'
        server_state["last_modified"] = "Tue, 22 Dec 2026 06:00:00 GMT"
        server_state["body"] = v2_bytes
        r3 = poller.poll_once(jurisdiction="DE")
        assert r3.changes_detected is True
        assert len(r3.change_ids) == 1
        assert r3.source_results[0].status == "CHANGE_DETECTED"
        assert spy.call_count == 1


def test_poll_once_cli_and_alert_on_baseline(tmp_path: Path):
    fixtures_dir = tmp_path / "fixtures"
    fixtures_dir.mkdir()
    shutil.copy(FIXTURES / "estg_50a_v1.xml", fixtures_dir / "de_bmj_estg_xml.xml")

    runner = CliRunner()
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"

    # Baseline CLI run with --alert-on-baseline
    res = runner.invoke(
        app,
        [
            "poll-once",
            "--jurisdiction",
            "DE",
            "--state-dir",
            str(state_dir),
            "--out-dir",
            str(out_dir),
            "--offline-fixture-dir",
            str(fixtures_dir),
            "--alert-on-baseline",
        ],
    )
    assert res.exit_code == 0, res.output
    summary = json.loads((out_dir / "poll_summary.json").read_text(encoding="utf-8"))
    assert summary["changes_detected"] is True
    assert len(summary["change_ids"]) == 1
    assert Path(summary["review_packet_paths"][0]).exists()


def test_jurisdiction_registry_multi_country_extensibility():
    """Verify DE is registered by default and adding UK/US/SG adapters is declarative and isolated."""

    class _DummyUkAdapter(JurisdictionSourceAdapter):
        jurisdiction = "UK"
        source_id = "uk_hmrc_ita_2007"
        law_code = "ITA 2007"
        source_url = "https://www.legislation.gov.uk/ukpga/2007/3/data.xml"
        authority_tier = AuthorityTier.TIER_1_STATUTE

        def fetch_live(self, timeout_seconds: float = 20.0) -> RawSnapshot:
            raise NotImplementedError

        def parse_snapshot(self, snapshot: RawSnapshot) -> list[ParsedSection]:
            return []

    registry = build_default_registry()
    assert "DE" in registry.list_jurisdictions()
    de_sources = registry.get_sources("DE", include_disabled=True)
    de_tiers = {s.authority_tier for s in de_sources}
    assert AuthorityTier.TIER_1_STATUTE in de_tiers
    assert AuthorityTier.TIER_2_ADMIN_GUIDANCE in de_tiers
    assert AuthorityTier.TIER_3_EARLY_WARNING in de_tiers

    # Register UK declaratively
    registry.register_jurisdiction("UK", "United Kingdom — ITA 2007 Withholding Tax")
    registry.register_source("UK", _DummyUkAdapter(), name="UK Legislation ITA 2007 XML")

    assert registry.list_jurisdictions() == ["DE", "UK"]
    uk_sources = registry.get_sources("UK")
    assert len(uk_sources) == 1
    assert uk_sources[0].source_id == "uk_hmrc_ita_2007"

    # URL matching routes BMF-Schreiben cleanly to DE Tier-2 adapter
    matched = registry.match_source_by_url(
        "https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html"
    )
    assert matched is not None
    assert matched.jurisdiction == "DE"
    assert matched.authority_tier == AuthorityTier.TIER_2_ADMIN_GUIDANCE


def test_poll_once_tier2_bmf_rss_ignores_unrelated_and_alerts_on_new_50a_item(tmp_path: Path):
    fixtures_dir = tmp_path / "bmf_fixtures"
    fixtures_dir.mkdir()
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "reports"

    base_rss = (FIXTURES / "bmf_rss_sample.xml").read_text(encoding="utf-8")
    (fixtures_dir / "de_bmf_rss.xml").write_text(base_rss, encoding="utf-8")

    poller = IncrementalMonitorPoller(state_dir=state_dir, out_dir=out_dir)

    # 1. Baseline initialization
    r1 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert r1.changes_detected is False
    assert r1.source_results[0].status == "BASELINE_INITIALIZED"

    # 2. Add unrelated budget news (changes XML SHA-256, but zero new § 50a/§ 50c filtered items)
    unrelated_rss = base_rss.replace(
        "</channel>",
        """    <item>
      <title>Pressetermin Haushaltsausschuss</title>
      <link>https://www.bundesfinanzministerium.de/news/budget-2027.html</link>
      <guid>bmf-2026-budget-100</guid>
      <description>Allgemeine Presseinformation ohne Steuerabzugsbezug.</description>
    </item>
  </channel>""",
    )
    (fixtures_dir / "de_bmf_rss.xml").write_text(unrelated_rss, encoding="utf-8")
    r2 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert r2.changes_detected is False
    assert r2.source_results[0].status == "UNCHANGED_CONTENT"

    # 3. Add a new filtered § 50a / Freistellungsbescheinigung item -> triggers Tier-2 HITL review packet
    relevant_rss = unrelated_rss.replace(
        "</channel>",
        """    <item>
      <title>Neues BMF-Schreiben zur Freistellungsbescheinigung nach § 50c und § 50a EStG</title>
      <link>https://www.bundesfinanzministerium.de/news/bmf-50a-2026-12.html</link>
      <guid>bmf-2026-50a-new-03</guid>
      <pubDate>Tue, 22 Dec 2026 07:00:00 +0100</pubDate>
      <description>Aktualisierte Verwaltungsanweisung zum Quellensteuerabzug nach § 50a EStG.</description>
    </item>
  </channel>""",
    )
    (fixtures_dir / "de_bmf_rss.xml").write_text(relevant_rss, encoding="utf-8")
    r3 = poller.poll_once(jurisdiction="DE", offline_fixture_dir=fixtures_dir)
    assert r3.changes_detected is True
    assert len(r3.change_ids) == 1
    assert r3.source_results[0].status == "CHANGE_DETECTED"
    assert r3.source_results[0].new_item_ids == ["bmf-2026-50a-new-03"]
    assert Path(r3.review_packet_paths[0]).exists()
