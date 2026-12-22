# Pattern 2: `changedetection.io` (Playwright DOM Monitoring) -> Webhook Receiver -> Pipeline

This stack runs **three pre-wired services** on a private Docker bridge network (`tax-monitor-net`):

1. **`changedetection`** (`ghcr.io/dgtlmoon/changedetection.io`) — Web UI at `http://localhost:5000`
2. **`playwright-chrome`** (`dgtlmoon/sockpuppetbrowser`) — Headless Chromium renderer for JavaScript-heavy government portals
3. **`tax-legal-webhook`** (`tax-legal-change serve-webhook`) — FastAPI receiver at `http://tax-legal-webhook:8081/webhooks/changedetection` (host port `8081`)

---

## 1. Start the Stack

```bash
export WEBHOOK_SECRET="replace-with-strong-shared-secret"
docker compose -f deploy/changedetection/docker-compose.yml up -d --build
```

Verify the webhook receiver is healthy:

```bash
curl -s http://127.0.0.1:8081/health
```

---

## 2. Official German URLs to Watch (EStG § 50a / § 50c / BGBl.)

Open `http://localhost:5000` in your browser and add the following watches (enable **Playwright Chromium** fetcher if a portal uses dynamic rendering):

| Watch Title | Authority Tier | Official German URL | Recommended CSS / Keyword Filter |
|---|---|---|---|
| **BMF-Schreiben (Administrative Guidance)** | `TIER_2_ADMIN_GUIDANCE` | `https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html` | Trigger text: `50a`, `50c`, `Quellensteuer`, `Abzugsteuer`, `DBA` |
| **BZSt § 50a / § 50c Abzugsteuerentlastung** | `TIER_2_ADMIN_GUIDANCE` | `https://www.bzst.de/DE/Unternehmen/Abzugsteuern/Abzugsteuerentlastung/abzugsteuerentlastung_node.html` | Trigger text: `50a`, `50c`, `Freistellungsbescheinigung`, `Quellensteuer` |
| **Bundesgesetzblatt (BGBl. Official Gazette)** | `TIER_1_STATUTE` | `https://www.bgbl.de/` (and `https://www.recht.bund.de/`) | Trigger text: `Einkommensteuergesetz`, `50a`, `Solidaritätszuschlag` |

---

## 3. Configure Webhook Notification in `changedetection.io`

Under **Settings -> Notifications** (or per-watch **Notifications** tab):

- **Notification URL** (Apprise JSON webhook with shared-secret header):
  ```text
  json://tax-legal-webhook:8081/webhooks/changedetection?+X-Webhook-Secret=replace-with-strong-shared-secret
  ```
- **Notification Body Format**: `JSON`
- **Notification Body Template**:
  ```json
  {
    "watch_url": "{{watch_url}}",
    "watch_title": "{{watch_title}}",
    "watch_uuid": "{{watch_uuid}}",
    "diff": {{diff|tojson}},
    "current_snapshot": {{current_snapshot|tojson}}
  }
  ```

When `changedetection.io` detects a DOM diff on any watched portal:
1. It POSTs the JSON payload with `X-Webhook-Secret` to `http://tax-legal-webhook:8081/webhooks/changedetection`.
2. `tax-legal-webhook` authenticates the header (returning `401` on mismatch), matches `watch_url` via `JurisdictionRegistry`, archives the immutable SHA-256 raw snapshot, runs Layer 2 extraction + Layer 3 verification + golden tests, writes a Markdown HITL review packet under `/data/reports/<spec_id>_review.md`, and returns a structured JSON receipt.
3. Any watch explicitly tagged `"authority_tier": "TIER_3_EARLY_WARNING"` is routed to awareness-only `EarlyWarningAlert` output and strictly blocked from config-update dispatch.

---

## 4. Quick Local Smoke Test (Without Docker)

```bash
export WEBHOOK_SECRET="dev-local-secret"
tax-legal-change serve-webhook --host 127.0.0.1 --port 8081 --state-dir state --out-dir reports
```

In another terminal:

```bash
curl -sS -X POST http://127.0.0.1:8081/webhooks/changedetection \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Secret: dev-local-secret" \
  -d '{
    "watch_url": "https://www.bundesfinanzministerium.de/Web/DE/Service/Publikationen/BMF_Schreiben/bmf_schreiben.html",
    "watch_title": "BMF-Schreiben § 50a EStG Update",
    "diff": "+ Neues BMF-Schreiben vom 18.12.2026 zur Anwendung des § 50a EStG",
    "current_snapshot": "Neues BMF-Schreiben vom 18.12.2026 zur Anwendung des § 50a EStG bei Lizenzgebühren."
  }'
```
