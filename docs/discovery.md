# Dellivery NDR Rescue — Discovery & Scoping Note

**Prepared by:** Forward Deployed Engineer (5-day pilot placement)
**Stakeholders:** Ritu Malhotra (Head of Last-Mile Operations), Karan (TMS Engineering), Fatima (NDR Desk Lead)

## 1. Problem & Today's Process
Dellivery ships for ~2,000 D2C brands, and about **18% of COD shipments fail on the first attempt** (NDR). Currently, a **40-person NDR desk in Gurugram** calls customers manually from a spreadsheet. They reach roughly **35%** of customers, often *after* the courier has already marked the shipment for Return-to-Origin (RTO). Each RTO costs the brand **₹150–₹200** in two-way freight, driving brand churn.

**Current workflow gaps:**
- **Slow outreach:** Manual spreadsheets miss the window before courier return cutoffs.
- **Unreliable intake:** TMS webhooks occasionally drop events, so relying on webhooks alone misses NDRs.
- **Manual/fragile TMS writes:** Without idempotency keys, retried write calls have previously caused duplicate reschedules and courier penalties.
- **Language & tone friction:** North India customers frequently write in Roman-script Hinglish, Tamil Nadu customers in Tamil, and older UP/Bihar customers in Hindi script; angry/abusive replies require calm, polite closure.
- **Compliance exposure:** Sending phone numbers or addresses to third-party LLM logs violates legal policy; past unauthorized discount promises (e.g., 10% off) led to brand billing disputes.

## 2. Users & Needs
| User | Primary Need |
| :--- | :--- |
| **End customer** | Fast chat outreach in their preferred language (EN, Hinglish, Hindi script, Tamil) to pick a slot, fix an address, switch to prepaid, refuse, or opt out (`STOP`). |
| **NDR desk agent (Gurugram)** | Single live console with filters, full conversation thread, event timeline, and one-click human takeover for escalations and no-replies. |
| **Ops head (Ritu)** | Visibility into contacted, resolved, rescued %, median time-to-resolve, and **₹ cost per rescued shipment (target ≤ ₹10)**. |
| **TMS & courier ops (Karan / hubs)** | Clean, rate-limited API traffic (<30 req/min/key), verified serviceable pincodes, valid non-Sunday IST slots (today to +3 days), and zero duplicate re-attempts. |

## 3. Success Metrics & Unit Economics
| Metric | Baseline | 4-Week Pilot Target |
| :--- | :--- | :--- |
| First outreach latency | Spreadsheet queue (often post-RTO) | **≤ 30 minutes** from failed attempt |
| Pilot-brand RTO rate | **31%** | **< 24%** |
| Re-attempt success rate | ~35% customer reach | **> 70%** |
| Median time to resolve | Hours to days (manual desk) | **< 2 hours** |
| Cost per rescued shipment | Manual 40-person calling cost | **≤ ₹10 / rescued shipment** (vs. **₹150–200** freight saved per RTO) |

**Illustrative impact:** Moving 100 NDR shipments from 31% RTO to <24% saves >7 RTOs (**₹1,050–₹1,400** in freight). At ≤₹10 cost per rescue, direct automation spend yields roughly a **15x–20x return** per saved shipment before accounting for freed desk capacity.

## 4. 5-Day Pilot Scope vs. Non-Scope

### In Scope (Pilot Build)
1. **Resilient TMS integration:** Paginated polling (50/page) as source of truth, plus webhook ingestion endpoint; per-key sliding-window rate limiter (<30 req/min); exponential backoff on `5xx` and `Retry-After` on `429`; `Idempotency-Key` + local write-intent ledger + `GET` reconciliation on dropped responses.
2. **Multilingual WhatsApp-style AI agent:** Failure-reason-specific openers; EN, Hinglish, Hindi script, and Tamil replies; structured outcomes (re-attempt slot, address update with pre-write `GET /v1/pincodes/{pincode}` check, landmark capture, COD→prepaid switch, RTO confirmation); explicit confirmation step; single reminder on no-reply followed by ops handoff; polite closure on refusal/abuse.
3. **Safety & compliance (pre-LLM):** Deterministic `STOP` interception + TMS opt-out call; regex/token masking of phones and addresses before LLM prompts and logs; hard guardrail blocking refund, discount, or free-delivery promises.
4. **Ops console & audit timeline:** Filtered live list, chat view, human takeover toggle (halts bot replies), metrics dashboard, and per-shipment event timeline.
5. **Evaluation & per-brand config:** Replay harness over the 300 sample conversations reporting outcome accuracy and ₹ cost/rescued shipment; basic per-brand config (tone, allowed actions, languages).
6. **Eval contract:** Exact `/api/eval/conversations` and `/api/eval/conversations/{id}/messages` hooks behind `ENABLE_EVAL_HOOKS`, completing TMS write-backs synchronously before responding.

### Out of Scope (Non-Scope for 5 Days)
- Live Meta WhatsApp Business API approval / BSP billing setup (simulated via WhatsApp-style web chat).
- Automated outbound voice calls / IVR fallback (deferred unless core + pincode + script bonuses are complete and stable).
- Payment gateway collection flow (TMS sends the prepaid payment link after `/payment-mode` write-back).
- Full SSO/RBAC, multi-region HA, and courier-app UI changes.
- Dynamic brand discount or coupon engine (strictly disallowed by brand policy).

## 5. Key Risks & Mitigations
| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **Dropped write response / retry** | Double-booked re-attempt; courier penalty | Persist write intent locally, send deterministic `Idempotency-Key`, and verify shipment state via `GET /v1/shipments/{awb}` before retrying unknown timeouts. |
| **Dropped TMS webhook events** | Missed NDRs, breached 30-min SLA | Run paginated polling (`per_page=50`) as the primary safety net alongside optional webhook intake; dedupe on `ndr_id` / `awb`. |
| **Rate limit (`429`) & `5xx` spikes** | Delayed outreach or failed write-backs | Per-API-key limiter capped at 28 req/min, honor `Retry-After`, jittered exponential backoff on `5xx`. |
| **Unserviceable pincode / Sunday date** | Rejected TMS write or invalid courier run | Pre-check pincodes via `GET /v1/pincodes/{pincode}` and enforce IST date window (today to +3 days, excluding Sunday) in Python before calling TMS. |
| **PII leakage / policy hallucination** | Legal violation or brand billing claim | Mask phone numbers and addresses in Python before LLM calls/logs; post-check outputs for refund/discount/free-delivery phrases before sending. |
| **LLM cost overrun (>₹10/rescue)** | Finance rejects rollout | Use compact Flash-tier prompts, handle `STOP` deterministically with 0 LLM tokens, cap turns, and measure exact token cost per rescued shipment in the eval harness. |
