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
