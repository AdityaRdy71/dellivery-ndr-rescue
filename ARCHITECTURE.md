# Architecture — Dellivery NDR Rescue

Multilingual WhatsApp Non-Delivery Report (NDR) rescue agent, Gurugram Ops Console, and automated evaluation harness built with **FastAPI**, **SQLAlchemy (SQLite)**, **httpx**, and **Google Gemini** (`gemini-3.5-flash-lite`).

---

## 1. End-to-End Flow

```text
Legacy TMS (/v1/ndr, /v1/pincodes, /v1/shipments)
        │  paginated poll (per_page=50) / webhook
        ▼
  app/ops_routes.py  &  app/main.py  (FastAPI)
        │
        ▼
  1. Pre-LLM Safety Gate (app/safety.py)
     - Opt-out ("STOP") -> immediate opt-out write (0 LLM tokens)
     - Abuse -> polite close, no TMS write-back (0 LLM tokens)
     - PII masking before prompt & logs
        │
        ▼
  2. LLM Decision Layer (app/agent.py — GeminiLLMClient)
     - temperature=0.0, structured JSON output (AgentDecision)
     - Even-interval RPM pacer (_AsyncRPMLimiter, default 12 RPM)
     - Transient retry (408/429/500/502/503/504) with RetryDelay parsing
     - Daily-quota fail-fast (PerDay / >120s retry hints)
        │
        ▼
  3. Deterministic Validation & Staging Gate
     - Re-attempt: IST window (today..+3 days, no Sundays) + multilingual
       relative-date fallback when LLM drifts on year (still Sunday-checked)
     - Address: 6-digit format + GET /v1/pincodes/{pincode} serviceability
     - Confirmation: 2-step pending_action gate; orphan confirm_pending blocked
     - Post-LLM no-promise guardrail (blocks discounts/refunds/free delivery)
        │
        ▼
  4. 2-Layer Idempotent TMS Write-Back (app/db.py + app/tms_client.py)
     - Persist WriteIntent before POST with deterministic Idempotency-Key
     - Reconcile dropped responses via GET /v1/shipments/{awb}
     - Full audit trail in timeline_events & messages (token + INR cost)
