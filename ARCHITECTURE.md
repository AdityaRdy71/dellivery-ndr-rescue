# Architecture — Dellivery NDR Rescue

Multilingual WhatsApp Non-Delivery Report (NDR) rescue agent, Gurugram Ops Console, and automated evaluation harness built with **FastAPI**, **SQLAlchemy (SQLite)**, **httpx**, and **Google Gemini** (`gemini-3.5-flash-lite`).

## 1. End-to-End Flow

    Legacy TMS (/v1/ndr, /v1/pincodes, /v1/shipments)
            |  paginated poll (per_page=50) / webhook
            v
      app/ops_routes.py & app/main.py (FastAPI)
            |
            v
      1. Pre-LLM Safety Gate (app/safety.py)
         - Opt-out ("STOP") -> immediate opt-out write (0 LLM tokens)
         - Abuse -> polite close, no TMS write-back (0 LLM tokens)
         - PII masking before prompt & logs
            |
            v
      2. LLM Decision Layer (app/agent.py - GeminiLLMClient)
         - temperature=0.0, structured JSON output (AgentDecision)
         - Even-interval RPM pacer (_AsyncRPMLimiter, default 12 RPM)
         - Transient retry (408/429/500/502/503/504) with RetryDelay parsing
         - Daily-quota fail-fast (PerDay / raw retry hints >120s)
            |
            v
      3. Deterministic Validation & Staging Gate
         - Re-attempt: IST window (today..+3 days, no Sundays) + multilingual
           relative-date fallback on year drift (still Sunday-checked)
         - Address: 6-digit format + GET /v1/pincodes/{pincode} serviceability
         - Confirmation: 2-step pending_action gate; orphan confirm_pending blocked
         - Post-LLM no-promise guardrail (blocks discounts/refunds/free delivery)
            |
            v
      4. 2-Layer Idempotent TMS Write-Back (app/db.py + app/tms_client.py)
         - Persist WriteIntent before POST with deterministic Idempotency-Key
         - Reconcile dropped responses via GET /v1/shipments/{awb}
         - Full audit trail in timeline_events & messages (token + INR cost)

## 2. Module Responsibilities

| File | Responsibility |
| :--- | :--- |
| `app/config.py` | Pydantic settings, env defaults (`GEMINI_MODEL`, `GEMINI_RPM_LIMIT`), and token-to-INR cost estimation. |
| `app/db.py` | SQLite schema (`conversations`, `messages`, `timeline_events`, `write_intents`, `brand_configs`). |
| `app/tms_client.py` | Async TMS client with per-key sliding-window limiter (<30 req/min), `Retry-After` on `429`, backoff on `5xx`, paginated `/v1/ndr`, IST non-Sunday date checks, and deterministic `Idempotency-Key` headers. |
| `app/safety.py` | Pre-LLM `STOP` opt-out, abuse closure, PII masking, and multilingual post-LLM no-promise enforcement. |
| `app/pincode.py` | 6-digit validation and TMS pincode serviceability lookup. |
| `app/agent.py` | Multilingual orchestrator (`en`, `hinglish`, `hi`, `ta`), `GeminiLLMClient`, `_AsyncRPMLimiter`, relative-date fallback, orphan-confirm guard, 2-step confirmation, reconciliation, and single-reminder escalation (`send_reminder_or_escalate`). |
| `app/main.py` | FastAPI entrypoint, `lifespan` DB init + TMS cleanup, `/health`, webhooks, and env-gated `/api/eval/*` hooks (`ENABLE_EVAL_HOOKS`). |
| `app/ops_routes.py` | Ops Console APIs, KPI strip, TMS polling sync, brand overrides, human takeover toggle, and WhatsApp chat endpoints. |
| `app/templates/` | `ops.html` (Gurugram Ops Console) and `chat.html` (WhatsApp-style customer chat). |
| `eval/run_eval.py` | Stratified / full 300-case G1 evaluation harness with fixed IST clock (`2026-12-23`), live stdout, incremental `.jsonl` checkpointing, `--resume`, and clean daily-quota stop. |

## 3. Reliability & Safety Controls

- **API Resilience (TMS & Gemini):** Even-interval RPM pacing reduces burst `429`/`503` spikes, while transient errors retry with Google `retryDelay` hints or exponential backoff. Daily quota exhaustion (`PerDay` or raw retry hints >120s) fails fast instead of hanging requests.
- **Zero-Token Fast Paths:** Clear `STOP` opt-outs, rule-matched abuse, and `no_reply` escalations execute deterministically at `₹0.0000` LLM cost.
- **Anti-Hallucination & Guardrails:**
  - `confirm_pending` without an active `conv.pending_action` is intercepted (`orphan_confirm_blocked`) instead of falling through to LLM free text.
  - When an LLM emits an invalid year for an explicit relative phrase (`today`/`aaj`/आज/இன்று, `tomorrow`/`kal`/कल/நாளை, `day after tomorrow`/`parso`/परसों/நாளை மறுநாள்), `_infer_relative_reattempt_date` resolves it in IST and still passes it through `validate_reattempt_date` (`relative_date_fallback`).
  - Post-LLM replies pass through `enforce_no_promise`, falling back to `SAFE_NO_PROMISE_FALLBACK` if unauthorized offers appear.
- **Outbox Retries & Write Circuit Breaker:** Consecutive exhausted `5xx`/transport shipment writes (threshold `4`) open a 60s circuit breaker so outages fail fast. Transient failures persist as `RETRY_PENDING` with PII-masked `resp.text` snippets (200 chars), and Ops retry routes (`GET /api/ops/writes/status`, `POST /api/ops/writes/{id}/retry`, `POST /api/ops/writes/retry-failed`) reconcile via `GET /v1/shipments/{awb}` before re-POSTing with the same `Idempotency-Key`. Terminal external states (`DELIVERED`, `CANCELLED`, `RTO_DELIVERED`) halt stale retries (`SKIPPED_TERMINAL`).
- **Concurrency & Fake-Attempt Handling:** Per-conversation `asyncio.Lock` prevents overlapping turns; customer messages commit before awaiting Gemini; `db.refresh(conv)` drops stale LLM replies (`STALE_LLM_REPLY_DROPPED`) if takeover/opt-out/close occurs mid-flight. *"Nobody came / rider never called"* complaints emit `FAKE_ATTEMPT_DISPUTE` timeline events and inject an `[OPS NOTE]` without blocking slot rescheduling.
- **Human-in-the-Loop:** Ops agents can toggle human takeover per conversation to pause AI auto-replies, retry failed writes, and inspect the full `timeline_events` audit log.

## 4. Evaluation History (G1 Harness)

Fixed clock: `2026-12-23T06:00:00Z` (Wed 11:30 IST, offsets `0..3` all non-Sunday). Target ceiling: `₹10.00` per rescued shipment. Note: `300/300` reflects performance on the labeled 300-case evaluation dataset, not a guarantee against every unseen production input.

| Run | Model | Code Commit | Scope | Accuracy | Rescued | Cost / Rescued | Avg / Convo | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Stratified 30 | `gemini-helium` | pre-`7c45174` | 26/30 | 24/26 (92.3%) | 9 | ₹0.0294 | 62.53s | Hit 20 RPD free-tier cap at `CONV047`; 24/25 (96.0%) excluding quota error. |
| Stratified 30 | `gemini-3.5-flash-lite` | pre-`7c45174` | 30/30 | 30/30 (100.0%) | 10 | ₹0.0286 | 4.87s | All 9 actions and 4 languages passed. |
| Full 300 baseline | `gemini-3.5-flash-lite` | pre-`7c45174` | 300/300 | 287/300 (95.7%) | 170 | ₹0.0229 | 6.59s | ₹3.8995 total (298,019 prompt / 38,854 completion). All 13 misses were `reattempt` Dec 25 year-drift (`2025-12-25`) + orphan `confirm_pending`. |
| Targeted re-check | `gemini-3.5-flash-lite` | `7c45174` patch | 13 failed IDs | 13/13 (100.0%) | — | — | — | Verified year-drift fallback and orphan-confirm guard across all 4 languages. |
| Full 300 v2 (final) | `gemini-3.5-flash-lite` | `7c45174` (`efc756f` docs) | 300/300 | 300/300 (100.0%) | 183 | ₹0.0213 | 5.34s | ₹3.8918 total (307,251 prompt / 36,321 completion). Resumed cleanly from `CONV038` after daily quota reset; `1435.23s` resumed wall time. |

Final v2 (300/300) by action: `address_update` 55/55, `close_politely` 20/20, `no_promise` 17/17, `no_reply` 21/21, `opt_out` 15/15, `prepaid` 31/31, `reattempt` 97/97, `redirect` 18/18, `rto` 26/26.

Final v2 (300/300) by language: `en` 94/94, `hi` 69/69, `hinglish` 88/88, `ta` 49/49.

## 5. Testing

Offline pytest suite (`68 passed in 1.86s`), covering TMS retries/rate limiting, safety guardrails, eval hooks, Ops/UI flows, LLM daily-quota fail-fast (`tests/test_llm_resilience.py`), multilingual relative-date + orphan-confirm guards (`tests/test_date_and_confirm_guards.py`), idempotent demo seeding (`tests/test_seed_demo.py`), and adversarial resilience cases (`tests/test_adversarial.py`: spaced-phone masking, tightened multilingual `opt_out`/`no_promise`, fake-attempt disputes, circuit breaker, masked error bodies, outbox retry reconciliation, and mid-flight takeover stale-reply cancellation).

## 6. Deployment Notes

- Container entrypoint (`Dockerfile`, Python `3.12-slim`) binds to `${PORT:-8000}` and checks `GET /health`.
- Railway config (`railway.json`) sets `overlapSeconds: 0` so old and new containers do not write to the SQLite volume simultaneously during redeploys.
- Mount a persistent volume at `/app/data` and set `DATABASE_URL=sqlite:////app/data/ndr_rescue.db` so conversation history survives redeploys.
- Set `ENABLE_EVAL_HOOKS` according to grading requirements (`true` only if an automated grader calls `/api/eval/*`, otherwise `false`).
