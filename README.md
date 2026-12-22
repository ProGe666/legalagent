# `tax-legal-change-agent` — Germany EStG § 50a MVP

Production-structured Python MVP for **Tax Legal Change Monitoring, Zero-Hallucination Verification, HITL Governance & Quantifiable Config-Update A2A Handoff**, starting with **Germany Withholding Tax under EStG § 50a** (and directly linked provisions `§ 50c`, `§ 50d` EStG and `SolZG 1995 § 4` solidarity surcharge).

---

## Architecture (4 Decoupled Layers)

Deterministic legal ingestion is strictly decoupled from LLM reasoning, governed by zero-hallucination verification + HITL sign-off, and handed off to downstream Config-Update Agents via a strict JSON Schema over the **A2A (Agent2Agent) protocol** (JSON-RPC 2.0 over HTTP with `/.well-known/agent-card.json` discovery).

```
┌─────────────────────────────────────────────────────────────────────────────┐
│ Layer 1: ingestion/  (100% Deterministic — ZERO LLM)                        │
│  • Pluggable JurisdictionSourceAdapter ABC (extensible to FR, UK, US, ...)  │
│  • TIER_1_STATUTE: BMJ gesetze-im-internet.de XML ZIP (EStG § 50a/50c/50d,  │
│    SolZG 1995 § 4)                                                          │
│  • TIER_2_ADMIN_GUIDANCE: BMF Aktuelles RSS & BZSt HTML keyword filtering   │
│  • Content-addressed immutable SnapshotArchive (SHA-256 integrity verified) │
│  • Structural section (§) & subsection (Abs.) diffing                       │
└───────────────────────────────────┬─────────────────────────────────────────┘
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ Layer 2: analysis/  (Controlled Extraction -> Pydantic v2)                  │
│  • DeterministicRuleExtractor (offline, zero-API-key German § 50a parser)   │
│  • OpenAICompatibleExtractor (structured JSON Schema output when            │
│    OPENAI_API_KEY is configured)                                            │
│  • Outputs strictly typed TaxRuleChangeSpec with exact Decimal rates        │
└───────────────────────────────────┬─────────────────────────────────────────┘
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ Layer 3: governance/  (Zero-Hallucination Guardrails + HITL Gate)           │
│  • Verbatim Citation Verification: exact whitespace-normalized substring    │
│    check against immutable archived raw official snapshot                   │
│  • Deterministic Decimal Math & Rate Bounds:                                │
│    effective_combined_rate == base_wht_rate * (1 + solz_rate)               │
│  • Authority Tier Enforcement: TIER_3_EARLY_WARNING can NEVER trigger       │
│    config updates                                                           │
│  • Ambiguity Gate: requires_legal_interpretation=True halts progression     │
│  • Golden Regression Suite: old vs. new EUR tax deltas across Nr. 1–3,      │
│    Nr. 4, €250 threshold, and § 50c DTA reduced rate                        │
│  • HITL State Machine: DETECTED -> VERIFIED -> PENDING_HUMAN_APPROVAL       │
│    -> APPROVED / REJECTED -> DISPATCHED + Markdown review packet            │
└───────────────────────────────────┬─────────────────────────────────────────┘
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ Layer 4: handoff/  (Standards-Compliant A2A Protocol over JSON-RPC 2.0)     │
│  • Strict Draft 2020-12 JSON Schema: schemas/tax_rule_change_spec.schema.json│
│  • A2AConfigHandoffClient: GET /.well-known/agent-card.json discovery,      │
│    skill/schema check, outgoing jsonschema validation, JSON-RPC 2.0         │
│    `message/send` with structured DataPart + schema_id + idempotency_key    │
│  • Runnable Mock Downstream Config-Update Agent Server (FastAPI + uvicorn)  │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## Germany EStG § 50a Monitoring SOP

1. **Primary Statutory Sources (`TIER_1_STATUTE`)**:
   - **EStG XML ZIP**: `https://www.gesetze-im-internet.de/estg/xml.zip` — monitored sections: `§ 50a` (withholding tax rates & €250 per-performance threshold), `§ 50c` (BZSt exemption certificate / DTA relief), `§ 50d` (anti-treaty-shopping / DTA application).
   - **SolZG 1995 XML ZIP**: `https://www.gesetze-im-internet.de/solzg_1995/xml.zip` — monitored section: `§ 4` (solidarity surcharge rate, baseline `5.5%`).
2. **Administrative Guidance (`TIER_2_ADMIN_GUIDANCE`)**:
   - **BMF Official RSS**: `https://www.bundesfinanzministerium.de/SiteGlobals/Functions/RSSFeed/DE/Aktuelles/RSSAktuelles.xml`
   - **BZSt / BMF-Schreiben HTML Listings**: deterministically filtered for keywords `50a`, `50c`, `Quellensteuer`, `Abzugsteuer`, `Freistellungsbescheinigung`, `DBA`.
3. **Baseline Golden Tax Benchmarks**:
   - **§ 50a Abs. 1 Nr. 1–3** (performances, exploitation, royalties/licenses): `15%` WHT + `5.5%` SolZ = **`15.825%`** effective combined rate.
   - **§ 50a Abs. 1 Nr. 4** (supervisory board remuneration): `30%` WHT + `5.5%` SolZ = **`31.65%`** effective combined rate.
   - **§ 50a Abs. 2 Satz 3** (per-performance exemption threshold): **`€250.00`** per performance (`0.00 EUR` tax when gross ≤ €250).
   - **§ 50c Abs. 2** (valid BZSt *Freistellungsbescheinigung* / DTA cap): total tax capped at DTA treaty ceiling (e.g., `5%`, `0.00 EUR` SolZ).
4. **Governance & Escalation**:
   - `TIER_3_EARLY_WARNING` (draft bills / commentary) is strictly blocked from config-update dispatch.
   - Ambiguous statutory language (e.g., *nach billigem Ermessen*, *durch Rechtsverordnung näher bestimmt*) sets `requires_legal_interpretation=true` and halts automated progression.
   - All verified changes require human tax-counsel sign-off via the generated Markdown HITL review packet before A2A dispatch.

---

## JSON Schema Contract & A2A Wire Format

The canonical contract lives at [schemas/tax_rule_change_spec.schema.json](schemas/tax_rule_change_spec.schema.json) (`$id`: `https://tax-legal-change-agent.local/schemas/tax_rule_change_spec/1.0.0`, Draft 2020-12, `additionalProperties: false`).

### A2A Discovery (`GET /.well-known/agent-card.json`)

```json
{
  "name": "tax-engine-config-update-agent",
  "url": "http://127.0.0.1:8765/a2a",
  "version": "1.0.0",
  "protocolVersion": "0.2.6",
  "defaultInputModes": ["application/json"],
  "defaultOutputModes": ["application/json"],
  "skills": [
    {
      "id": "apply-tax-rule-change",
      "name": "Apply Quantified Tax Rule Change",
      "metadata": {
        "schema_id": "https://tax-legal-change-agent.local/schemas/tax_rule_change_spec/1.0.0",
        "supported_schema_ids": [
          "https://tax-legal-change-agent.local/schemas/tax_rule_change_spec/1.0.0"
        ]
      }
    }
  ]
}
```

### A2A JSON-RPC 2.0 `message/send` Request

```json
{
  "jsonrpc": "2.0",
  "id": "req-9f3a1c2d4e5b",
  "method": "message/send",
  "params": {
    "message": {
      "kind": "message",
      "messageId": "msg-7b2e8a1c3d9f",
      "role": "user",
      "parts": [
        {
          "kind": "data",
          "data": {
            "schema_version": "1.0.0",
            "spec_id": "DE-50A-...",
            "idempotency_key": "<64-char-sha256>",
            "jurisdiction": "DE",
            "tax_domain": "WITHHOLDING_TAX",
            "authority_tier": "TIER_1_STATUTE",
            "changes": [ ... ]
          },
          "metadata": {
            "schema_id": "https://tax-legal-change-agent.local/schemas/tax_rule_change_spec/1.0.0",
            "idempotency_key": "<64-char-sha256>"
          }
        }
      ]
    }
  }
}
```

---

## Quickstart

### 1. Setup Environment

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
source .venv/bin/activate
```

### 2. Run Full Test Suite (Including Negative Guardrail & Live HTTP A2A Tests)

```bash
pytest -v
```

### 3. Run End-to-End Local Demo (Layers 1 -> 2 -> 3 -> 4 + Mock A2A Server)

```bash
tax-legal-change demo-e2e
# or: python -m tax_legal_change demo-e2e
```

### 4. Fetch Live Official German BMJ XML (`gesetze-im-internet.de`)

```bash
tax-legal-change fetch-live
```

### 5. Export / Verify JSON Schema Sync

```bash
tax-legal-change export-schema
tax-legal-change export-schema --check
```

### Optional: Enable OpenAI-Compatible Structured LLM Extractor

By default (and in offline CI), Layer 2 uses `DeterministicRuleExtractor`. To activate `OpenAICompatibleExtractor`:

```bash
export OPENAI_API_KEY="sk-..."
export OPENAI_BASE_URL="https://api.openai.com/v1"   # optional
export TAX_LEGAL_CHANGE_MODEL="gpt-4o-mini"          # optional
```

---

## Automated Monitoring: GitHub Actions MVP + All 3 Multi-Country Patterns

This repository supports **GitHub Actions scheduled monitoring** out of the box alongside **all three multi-country monitoring & orchestration patterns**, while preserving the strict 4-layer architecture.

### GitHub Actions MVP (Scheduled Cron + Manual Dispatch + CI)

1. **Automated Monitor Workflow** ([.github/workflows/tax-legal-monitor.yml](.github/workflows/tax-legal-monitor.yml)):
   - Runs daily at `06:00 UTC` (`cron: '0 6 * * *'`) and supports manual `workflow_dispatch` with `jurisdiction` (default `DE`) and `dry_run` (default `false`).
   - Executes `tax-legal-change poll-once --jurisdiction <CODE> --state-dir state --out-dir reports`.
   - Persists updated `state/monitor_state.json` and immutable snapshots back to the repository (unless `dry_run=true`).
   - Uploads `reports/` (`poll_summary.json` and `<change_id>_review.md`) as a workflow artifact.
   - When `changes_detected == true`, automatically opens a GitHub Issue labeled `tax-legal-change` and `needs-human-approval` containing the Markdown HITL review packet, and optionally POSTs `reports/poll_summary.json` to `secrets.ALERT_WEBHOOK_URL` if configured.
2. **CI Workflow** ([.github/workflows/ci.yml](.github/workflows/ci.yml)):
   - Runs `pytest -v` and `tax-legal-change export-schema --check` on every push and pull request.

### Pattern 1: Scheduled `ETag` / `Last-Modified` / SHA-256 Incremental Polling (`poll-once`)

- **State & Registry**: `src/tax_legal_change/monitoring/state.py` (`state/monitor_state.json`) + `src/tax_legal_change/ingestion/registry.py` (`JurisdictionRegistry`, with `DE` registered across Tier-1/Tier-2/Tier-3 and a clean declarative interface for `UK`/`US`/`SG`).
- **Conditional HTTP**: `DeEstgXmlAdapter`, `DeSolzgXmlAdapter`, `DeBmfRssAdapter`, and `DeBzstHtmlAdapter` perform `HEAD` pre-checks and send `If-None-Match` / `If-Modified-Since`, short-circuiting cleanly on HTTP `304 Not Modified` without downloading or calling any extractor.
- **Test locally (offline fixtures)**:
  ```bash
  # 1. Initialize baseline state (no false-positive alert)
  mkdir -p /tmp/de_poll_fixtures
  cp tests/fixtures/estg_50a_v1.xml /tmp/de_poll_fixtures/de_bmj_estg_xml.xml
  cp tests/fixtures/solzg_v1.xml /tmp/de_poll_fixtures/de_bmj_solzg_xml.xml
  tax-legal-change poll-once --jurisdiction DE --state-dir /tmp/poll_state --out-dir /tmp/poll_reports --offline-fixture-dir /tmp/de_poll_fixtures

  # 2. Re-run unchanged (skips via SHA-256)
  tax-legal-change poll-once --jurisdiction DE --state-dir /tmp/poll_state --out-dir /tmp/poll_reports --offline-fixture-dir /tmp/de_poll_fixtures

  # 3. Simulate statutory amendment -> generates poll_summary.json + <change_id>_review.md
  cp tests/fixtures/estg_50a_v2_amended.xml /tmp/de_poll_fixtures/de_bmj_estg_xml.xml
  tax-legal-change poll-once --jurisdiction DE --state-dir /tmp/poll_state --out-dir /tmp/poll_reports --offline-fixture-dir /tmp/de_poll_fixtures
  cat /tmp/poll_reports/poll_summary.json
  ```

### Pattern 2: `changedetection.io` (Playwright DOM Monitoring) -> Webhook Receiver -> Pipeline

- **Webhook Receiver**: `src/tax_legal_change/monitoring/webhook_receiver.py` (`POST /webhooks/changedetection` with `X-Webhook-Secret` / `WEBHOOK_SECRET` auth + `GET /health`).
- **Docker Compose Stack**: [deploy/changedetection/docker-compose.yml](deploy/changedetection/docker-compose.yml) + [deploy/changedetection/README.md](deploy/changedetection/README.md) with `changedetection.io`, Playwright `sockpuppetbrowser`, and `tax-legal-webhook`, including exact German URLs (`bmf_schreiben.html`, `bzst.de` § 50a, `bgbl.de`).
- **Test locally**:
  ```bash
  export WEBHOOK_SECRET="dev-local-secret"
  tax-legal-change serve-webhook --host 127.0.0.1 --port 8081 --state-dir state --out-dir reports
  ```

### Pattern 3: Durable Long-Running HITL Workflow (Temporal-Compatible) + Tier-3 Early Warning

- **Durable HITL Workflow**: `src/tax_legal_change/workflows/durable_pipeline.py` defines clean JSON-serializable activity & signal boundaries (`PollActivity`, `ExtractAndVerifyActivity`, `HumanApprovalSignal`, `DispatchA2AActivity`) ready to mount directly onto `temporalio` with zero business-logic changes, plus an in-process disk-persisted `DurableWorkflowRunner` that pauses at `AWAITING_HUMAN_APPROVAL` and resumes on `submit_human_signal(workflow_id, approved=True/False, reviewer=..., comment=...)`.
- **Tier-3 Early Warning Slot**: `src/tax_legal_change/ingestion/tier3_early_warning.py` provides a generic RSS/Atom/JSON feed adapter tagged `TIER_3_EARLY_WARNING` that emits awareness-only `EarlyWarningAlert` records (`dispatch_eligible: false`) and is hard-blocked by Layer 3 governance (`verify_change_spec`, `enforce_non_tier3_dispatch_policy`) and Layer 4 (`A2AConfigHandoffClient`) from ever generating a dispatchable `TaxRuleChangeSpec` or calling A2A.
- **Test locally**:
  ```bash
  pytest -v tests/test_durable_workflow_and_tier3.py
  ```
