"""Pattern 2 tests: `changedetection.io` FastAPI webhook receiver auth, routing & HITL packet generation."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tax_legal_change.monitoring.webhook_receiver import create_webhook_receiver_app

FIXTURES = Path(__file__).parent / "fixtures"


def test_webhook_health_and_secret_auth_enforcement(tmp_path: Path):
    app = create_webhook_receiver_app(
        state_dir=tmp_path / "state",
        out_dir=tmp_path / "reports",
        webhook_secret="super-secret-token",
    )
    client = TestClient(app)

    # 1. Health endpoint
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert "DE" in body["registered_jurisdictions"]

    payload = {
        "watch_url": "https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html",
        "watch_title": "BMF-Schreiben § 50a EStG",
        "diff": "+ Neues BMF-Schreiben zu § 50a EStG",
        "current_snapshot": "Neues BMF-Schreiben zu § 50a EStG und Freistellungsbescheinigung.",
    }

    # 2. Missing secret -> 401
    r_missing = client.post("/webhooks/changedetection", json=payload)
    assert r_missing.status_code == 401

    # 3. Wrong secret -> 401
    r_wrong = client.post(
        "/webhooks/changedetection",
        json=payload,
        headers={"X-Webhook-Secret": "wrong-secret"},
    )
    assert r_wrong.status_code == 401


def test_webhook_valid_tier1_estg_payload_routes_verifies_and_writes_hitl_packet(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "env-shared-secret")
    app = create_webhook_receiver_app(
        state_dir=tmp_path / "state",
        out_dir=tmp_path / "reports",
    )
    client = TestClient(app)

    v1_xml = (FIXTURES / "estg_50a_v1.xml").read_text(encoding="utf-8")
    v2_xml = (FIXTURES / "estg_50a_v2_amended.xml").read_text(encoding="utf-8")

    resp = client.post(
        "/webhooks/changedetection",
        headers={"X-Webhook-Secret": "env-shared-secret"},
        json={
            "watch_url": "https://www.gesetze-im-internet.de/estg/xml.zip",
            "watch_title": "BMJ EStG § 50a Statutory XML",
            "previous_snapshot": v1_xml,
            "current_snapshot": v2_xml,
            "diff": "- 15 Prozent / 250 Euro\n+ 12 Prozent / 500 Euro",
        },
    )
    assert resp.status_code == 200, resp.text
    receipt = resp.json()
    assert receipt["status"] == "PENDING_HUMAN_APPROVAL"
    assert receipt["source_id"] == "de_bmj_estg_xml"
    assert receipt["jurisdiction"] == "DE"
    assert receipt["authority_tier"] == "TIER_1_STATUTE"
    assert receipt["verification_passed"] is True
    assert receipt["blocked_from_config_dispatch"] is False
    assert receipt["spec_id"] is not None
    assert receipt["approval_id"] is not None

    packet_path = Path(receipt["review_packet_path"])
    assert packet_path.exists()
    packet_md = packet_path.read_text(encoding="utf-8")
    assert "Quantified Parameter Delta" in packet_md
    assert "12 Prozent" in packet_md


def test_webhook_tier2_bmf_routing_and_tier3_early_warning_block(tmp_path: Path):
    app = create_webhook_receiver_app(
        state_dir=tmp_path / "state",
        out_dir=tmp_path / "reports",
        webhook_secret="webhook-secret-123",
    )
    client = TestClient(app)

    # Tier-2 BMF-Schreiben DOM change
    r_bmf = client.post(
        "/webhooks/changedetection",
        headers={"X-Webhook-Secret": "webhook-secret-123"},
        json={
            "watch_url": "https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html",
            "watch_title": "BMF-Schreiben § 50a EStG",
            "diff": "+ BMF-Schreiben vom 18.12.2026 zum Steuerabzug nach § 50a EStG",
            "current_snapshot": "BMF-Schreiben vom 18.12.2026 zum Steuerabzug nach § 50a EStG bei Softwarelizenzen.",
        },
    )
    assert r_bmf.status_code == 200, r_bmf.text
    bmf_receipt = r_bmf.json()
    assert bmf_receipt["source_id"] == "de_bmf_rss"
    assert bmf_receipt["authority_tier"] == "TIER_2_ADMIN_GUIDANCE"
    assert bmf_receipt["status"] == "PENDING_HUMAN_APPROVAL"
    assert Path(bmf_receipt["review_packet_path"]).exists()

    # Tier-3 Early Warning payload must be awareness-only and blocked from dispatch
    r_tier3 = client.post(
        "/webhooks/changedetection",
        headers={"X-Webhook-Secret": "webhook-secret-123"},
        json={
            "watch_url": "https://news.tax-advisory.example/de/estg-50a-bill",
            "watch_title": "Big4 Alert: Draft Bill on § 50a EStG",
            "authority_tier": "TIER_3_EARLY_WARNING",
            "jurisdiction": "DE",
            "diff": "+ Draft Referentenentwurf proposes changes to § 50a EStG",
            "current_snapshot": "Draft Referentenentwurf proposes changes to § 50a EStG Quellensteuer.",
        },
    )
    assert r_tier3.status_code == 200, r_tier3.text
    t3_receipt = r_tier3.json()
    assert t3_receipt["status"] == "EARLY_WARNING_ONLY"
    assert t3_receipt["authority_tier"] == "TIER_3_EARLY_WARNING"
    assert t3_receipt["blocked_from_config_dispatch"] is True
    assert t3_receipt["spec_id"] is None
    assert t3_receipt["early_warning"]["dispatch_eligible"] is False
    assert Path(t3_receipt["review_packet_path"]).exists()
