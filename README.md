# Dellivery NDR Rescue

Multilingual WhatsApp Non-Delivery Report (NDR) rescue agent, Gurugram Ops Console, and automated evaluation harness built with **FastAPI**, **SQLAlchemy (SQLite)**, and **Google Gemini**.

Built to contact failed COD delivery customers within 30 minutes in **English, Hinglish, Hindi, or Tamil**, resolve delivery issues (re-attempt slot, serviceable address update, COD-to-prepaid switch, or RTO confirmation), and write outcomes back to a flaky legacy TMS with zero double-bookings and cost well under **₹10 per rescued shipment**.

---

## Key Capabilities

* **Resilient TMS Integration (`app/tms_client.py`):** Per-API-key sliding-window rate limiter (<30 req/min), `Retry-After` handling on `429`, exponential backoff on `5xx`, paginated `/v1/ndr` polling (`per_page=50`), non-Sunday IST date validation (today to +3 days), and deterministic `Idempotency-Key` headers.
* **2-Layer Idempotent Write-Backs (`app/agent.py`, `app/db.py`):** Persists every write as a `WriteIntent` before calling the TMS and reconciles dropped responses via `GET /v1/shipments/{awb}` so retries never double-book a courier run.
* **Deterministic Safety Firewall (`app/safety.py`):** Pre-LLM `STOP` opt-out interception (0 LLM tokens), polite closure on abuse with no TMS write-back, phone/email/address PII masking before LLM prompts and logs, and a multilingual post-LLM no-promise guardrail blocking unauthorized discount/refund/free-delivery offers.
* **Pincode Serviceability Gate (`app/pincode.py`):** Validates 6-digit pincodes against `GET /v1/pincodes/{pincode}` before staging or writing address updates.
* **Gurugram Ops Console & WhatsApp Chat (`app/ops_routes.py`, `app/templates/`):** Live KPI strip (contacted, resolved, rescued %, median TTR, ₹ cost/rescued), filterable queue, side-by-side WhatsApp customer chat, human takeover toggle (pauses AI auto-replies), single-reminder escalation, per-shipment audit timeline, and per-brand config overrides.
* **Automated Eval Harness (`eval/run_eval.py`):** Replays labeled multilingual conversations across all 9 outcomes (`reattempt`, `address_update`, `prepaid`, `rto`, `opt_out`, `close_politely`, `no_reply`, `no_promise`, `redirect`) to track action accuracy, safety compliance, latency, and ₹ cost per rescued shipment.

---

## Project Layout

```text
app/
  config.py          # Pydantic settings & token-to-INR cost estimation
  db.py              # SQLite ledger (conversations, messages, timeline_events, write_intents, brand_configs)
  tms_client.py      # Rate-limited, retrying, idempotent async TMS client
  safety.py          # Deterministic STOP, abuse, PII masking, and no-promise guardrails
  pincode.py         # 6-digit + TMS pincode serviceability check
  agent.py           # Multilingual orchestrator, structured JSON output, 2-step confirmation & reconciliation
  main.py            # FastAPI entrypoint, webhooks, and env-gated /api/eval/* hooks
  ops_routes.py      # Ops console, TMS polling sync, metrics, brand configs, and customer chat APIs
  templates/         # Ops Console (ops.html) & WhatsApp-style customer chat (chat.html)
eval/
  run_eval.py        # Stratified / full 300-conversation evaluation harness
docs/
  discovery.md       # Problem discovery, unit economics, pilot scope, and risk mitigations
tests/               # Offline pytest suite (TMS retries, safety guardrails, eval hooks, ops/UI)
