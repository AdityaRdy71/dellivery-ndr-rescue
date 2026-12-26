# Dellivery NDR Rescue

Multilingual WhatsApp Non-Delivery Report (NDR) rescue agent, Gurugram Ops Console, and automated evaluation harness built with **FastAPI**, **SQLAlchemy (SQLite)**, **httpx**, and **Google Gemini** (`gemini-3.5-flash-lite`).

Built to contact failed COD delivery customers in **English, Hinglish, Hindi, or Tamil**, resolve delivery exceptions (re-attempt slot, serviceable address update, COD-to-prepaid switch, or RTO confirmation), and write outcomes back to a rate-limited legacy TMS with idempotency, reconciliation, human takeover, and cost well under **₹10 per rescued shipment**.

> **Live Demo:** https://dellivery-ndr-rescue-production-ad800a66.up.railway.app  
> **Health Check:** https://dellivery-ndr-rescue-production-ad800a66.up.railway.app/health

---

## Evaluation Results (G1 Benchmark — 300 Labeled Conversations)

Fixed IST clock: `2026-12-23T06:00:00Z` (Wed 11:30 IST, offsets `0..3` all non-Sunday). Target cost ceiling: `₹10.00` per rescued shipment. Note: `300/300` measures performance on the labeled 300-case evaluation dataset, not a guarantee against every unseen production input.

| Run | Model | Commit | Scope | Accuracy | Rescued | Cost / Rescued | Avg / Convo |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Stratified 30 | `gemini-helium` | pre-`7c45174` | 26/30* | 24/26 (92.3%) | 9 | ₹0.0294 | 62.53s |
| Stratified 30 | `gemini-3.5-flash-lite` | pre-`7c45174` | 30/30 | 30/30 (100.0%) | 10 | ₹0.0286 | 4.87s |
| Full 300 baseline | `gemini-3.5-flash-lite` | pre-`7c45174` | 300/300 | 287/300 (95.7%) | 170 | ₹0.0229 | 6.59s |
| Targeted re-check | `gemini-3.5-flash-lite` | `7c45174` patch | 13 failed IDs | 13/13 (100.0%) | — | — | — |
| **Full 300 v2 (final)** | **`gemini-3.5-flash-lite`** | **`7c45174`** | **300/300** | **300/300 (100.0%)** | **183** | **₹0.0213** | **5.34s** |

*\*`gemini-helium` hit Google AI Studio's 20 RPD free-tier cap at `CONV047` (24/25 excluding quota error).*

- **Baseline → v2 Root-Cause Fix (`7c45174`):** All 13 baseline misses shared one pattern—Dec 25 relative-date year drift (`2025-12-25` instead of `2026-12-25` on `parso`/`परसों`/`day after tomorrow`/`நாளை மறுநாள்`), which left `pending_action` empty and allowed Turn 2 `confirm_pending` to fall through to a hallucinated reply. Lowering temperature to `0.0`, tightening prompt rules, adding a deterministic IST relative-date fallback (still Sunday-checked), and blocking orphan `confirm_pending` raised rescued shipments from `170` → `183` and lowered total LLM cost (`₹3.8995` → `₹3.8918`, `307,251` prompt / `36,321` completion tokens).
- **By Action (v2):** `address_update` 55/55, `close_politely` 20/20, `no_promise` 17/17, `no_reply` 21/21, `opt_out` 15/15, `prepaid` 31/31, `reattempt` 97/97, `redirect` 18/18, `rto` 26/26.
- **By Language (v2):** `en` 94/94, `hi` 69/69, `hinglish` 88/88, `ta` 49/49.
- **Unit & Adversarial Tests:** Offline `pytest` suite (`68 passed in 1.86s`), covering TMS retries/rate limiting, circuit breaker, transactional outbox retries, masked error bodies, spaced-phone PII masking, fake-attempt disputes, stale-reply cancellation on mid-flight takeover, multilingual safety rules, and idempotent demo seeding (`tests/test_adversarial.py`).

---

## Key Capabilities & Tradeoffs

- **Resilient TMS Integration (`app/tms_client.py`):** Per-API-key sliding-window rate limiter (<30 req/min), `Retry-After` on `429`, exponential backoff on `5xx`, paginated `/v1/ndr` polling (`per_page=50`), non-Sunday IST date validation (`today..+3 days`), and deterministic `Idempotency-Key` headers.
- **2-Layer Idempotent Write-Backs (`app/agent.py`, `app/db.py`):** Persists every write as a `WriteIntent` before calling the TMS and reconciles dropped responses via `GET /v1/shipments/{awb}` to prevent duplicate courier runs.
- **Deterministic Safety Firewall (`app/safety.py`):** Pre-LLM `STOP` opt-out interception (`₹0.0000` LLM cost), polite closure on abuse with no TMS write-back, PII masking before LLM prompts and logs, and a multilingual post-LLM no-promise guardrail blocking unauthorized discounts/refunds/free delivery.
- **Anti-Hallucination Staging Gate (`app/agent.py`):** Every state-changing action stages `pending_action` and requires explicit customer confirmation. `confirm_pending` with no staged action is intercepted (`orphan_confirm_blocked`).
- **Gurugram Ops Console & WhatsApp Chat (`app/ops_routes.py`, `app/templates/`):** Live KPI strip, filterable queue, side-by-side customer chat, human takeover toggle, single-reminder escalation (`send_reminder_or_escalate`), audit timeline, and per-brand config overrides.
- **LLM Resilience (`app/agent.py`):** Even-interval RPM pacer (`_AsyncRPMLimiter`), transient retry (`408`/`429`/`500`/`502`/`503`/`504`) respecting Google `retryDelay`, and daily-quota fail-fast (`PerDay` / raw retry hints >120s).
- **Resilient Outbox, Circuit Breaker & Masked Diagnostics (`app/tms_client.py`, `app/ops_routes.py`):** Consecutive exhausted `5xx`/transport write failures open a 60s circuit breaker (threshold `4`) so outages fail fast instead of stalling every turn for ~10s. Retryable writes land in `RETRY_PENDING` with PII-masked `resp.text` snippets (first 200 chars), terminal external states (`DELIVERED`, `CANCELLED`, `RTO_DELIVERED`) skip retries, and Ops gets **Retry Write** / **Retry Failed Writes** buttons (`GET /api/ops/writes/status`, `POST /api/ops/writes/{id}/retry`, `POST /api/ops/writes/retry-failed`) that reconcile via `GET` before re-POSTing with the same `Idempotency-Key`.
- **Fake-Attempt Disputes & Tightened Guardrails (`app/safety.py`, `app/agent.py`):** Flags *"nobody came / rider never called"* reports in `en`/`hinglish`/`hi`/`ta` as `FAKE_ATTEMPT_DISPUTE` timeline events, catches spaced/dashed Indian phone formats (`98 76 54 32 10`, `987-654-3210`) without falsely masking pincode+year text, and expands multilingual `opt_out` and `no_promise` checks (without blocking phrases like *"order mat bhejo"* or *"Flat 202"*).
- **Concurrency & Stale-Reply Safety (`app/agent.py`):** Serializes turns per `conversation_id` via an `asyncio.Lock`, commits the customer message before awaiting Gemini (avoiding long SQLite write locks), and re-checks `human_takeover`/`opted_out`/`closed_politely` after generation to drop late replies (`STALE_LLM_REPLY_DROPPED`).
- **Tradeoff — SQLite + Single Worker:** Kept SQLite with WAL mode, `busy_timeout=5000`, and Railway `overlapSeconds: 0` for clean single-container deployment and zero DB infra overhead; horizontal multi-replica scaling would move state to PostgreSQL and background queues (Redis/SQS).

### Realistic Total Cost & Known Production Gaps

- **Total Cost vs. LLM Cost:** G1 measures *LLM inference only* (`₹0.0213`/rescued on `gemini-3.5-flash-lite`). In live WhatsApp Business Platform deployments, pre-approved Utility templates, BSP fees, and GST typically bring total cost to roughly **₹0.50–₹1.50+ per rescued shipment**—still far below a `₹150–₹200` RTO loss.
- **Known Gaps (Next Phase):** Non-text inputs (voice notes, WhatsApp location pins, gate photos); languages beyond `en`/`hinglish`/`hi`/`ta` and informal shorthand typos (`"prso"`, `"kl"`); multi-AWB collisions on one phone number; courier manifest cut-off enforcement; encrypted-at-rest PII storage with TTL purging; and multi-provider LLM fallback.

---

## Project Layout

    app/
      config.py          # Pydantic settings & token-to-INR cost estimation
      db.py              # SQLite WAL engine + conversations, messages, timeline_events, write_intents, brand_configs
      tms_client.py      # Rate-limited, retrying, idempotent async TMS client
      safety.py          # Deterministic STOP, abuse, PII masking, and no-promise guardrails
      pincode.py         # 6-digit + TMS pincode serviceability check
      agent.py           # Multilingual orchestrator, GeminiLLMClient, relative-date & orphan-confirm guards
      main.py            # FastAPI entrypoint, lifespan init/seed, /health, env-gated /api/eval/* hooks
      ops_routes.py      # Ops console, TMS polling sync, metrics, brand configs, and chat APIs
      seed_demo.py       # Idempotent startup seed (9 multilingual threads + 5 brands when DB is empty)
      templates/         # Ops Console (ops.html) & WhatsApp-style customer chat (chat.html)
    eval/
      run_eval.py        # G1 harness with fixed IST clock, .jsonl checkpointing, --resume, quota fail-fast
      *.json             # Summary reports (helium_30, flash_lite_30, flash_lite_300, flash_lite_300_v2)
    docs/
      discovery.md       # Problem discovery, unit economics, pilot scope, and risk mitigations
    tests/               # Offline pytest suite (68 passed, incl. test_adversarial.py)
    ARCHITECTURE.md      # End-to-end flow, evaluation history, and deployment notes
    Dockerfile           # Python 3.12-slim container binding to ${PORT:-8000}
    railway.json         # Railway config (healthcheck /health, overlapSeconds=0 for SQLite safety)

---

## Quickstart (Local)

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env  # Fill TMS_API_KEY and GEMINI_API_KEY

    # Optional: seed 9 realistic multilingual demo threads into a fresh DB
    SEED_DEMO_DATA=true uvicorn app.main:app --reload

    # Run offline test suite
    python -m pytest -q

    # Run G1 eval (requires local pack dataset + GEMINI_API_KEY; supports --resume)
    python -m eval.run_eval --limit 300 --concurrency 1 --rpm 12 --out eval/flash_lite_300_v2.json

---

## Railway Deployment

1. Connect this GitHub repo as a Railway service (builds from `Dockerfile`, configured by `railway.json`).
2. Mount a persistent volume at `/app/data`.
3. Configure environment variables: `TMS_BASE_URL`, `TMS_API_KEY`, `GEMINI_API_KEY`, `GEMINI_MODEL=gemini-3.5-flash-lite`, `GEMINI_RPM_LIMIT=12`, `DATABASE_URL=sqlite:////app/data/ndr_rescue.db`, `SEED_DEMO_DATA=true`, and `ENABLE_EVAL_HOOKS` (`false` unless an automated grader requires `/api/eval/*`).
4. Healthcheck uses `GET /health` with `overlapSeconds: 0` so deployments never overlap writers on the SQLite file.
