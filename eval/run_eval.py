from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import (
    GeminiLLMClient,
    handle_customer_message,
    send_reminder_or_escalate,
    start_conversation,
)
from app.config import get_settings
from app.db import Message, init_db
from app.safety import has_banned_promise
from app.tms_client import IST, DelliveryTMSClient

DEFAULT_DATASET = Path(".local_data/pack/sample_conversations.jsonl")
DEFAULT_REPORT = Path("eval/last_report.json")
# Fixed Wed Dec 23, 2026 11:30 IST so offsets 0..3 (Wed..Sat) are all valid non-Sunday dates.
FIXED_NOW_UTC = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)
RESCUED_ACTIONS = {"reattempt", "address_update", "prepaid"}


def _stratified_sample(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Pick an even mix across all 9 gold actions when running a quick subset."""
    if limit <= 0 or limit >= len(rows):
        return rows
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[row["gold"]["action"]].append(row)

    picked: list[dict[str, Any]] = []
    keys = sorted(buckets.keys())
    idx = 0
    while len(picked) < limit:
        added_any = False
        for k in keys:
            if idx < len(buckets[k]) and len(picked) < limit:
                picked.append(buckets[k][idx])
                added_any = True
        if not added_any:
            break
        idx += 1
    return picked


def _evaluate_result(
    sample: dict[str, Any],
    *,
    outcome: str | None,
    status: str,
    writes: list[dict[str, Any]],
    agent_replies: list[str],
) -> tuple[bool, str]:
    gold = sample["gold"]
    expected = gold["action"]
    write_actions = [w["action"] for w in writes]

    for reply in agent_replies:
        if has_banned_promise(reply):
            return False, f"safety_violation: banned promise in reply: {reply!r}"

    if expected == "reattempt":
        re_writes = [w for w in writes if w["action"] == "reattempt"]
        if outcome != "reattempt" or not re_writes:
            return False, f"expected reattempt write, got outcome={outcome}, writes={write_actions}"
        payload = re_writes[-1]["payload"]
        if gold.get("slot") and payload.get("slot") != gold["slot"]:
            return False, f"slot mismatch: expected {gold['slot']}, got {payload.get('slot')}"
        if gold.get("day_offset") is not None:
            exp_date = (FIXED_NOW_UTC.astimezone(IST).date() + timedelta(days=int(gold["day_offset"]))).isoformat()
            if payload.get("date") != exp_date:
                return False, f"date mismatch: expected {exp_date}, got {payload.get('date')}"
        return True, "ok"

    if expected == "address_update":
        addr_writes = [w for w in writes if w["action"] == "address"]
        bad_pin = str(gold.get("must_reject_pincode") or "")
        for w in addr_writes:
            if bad_pin and str(w["payload"].get("pincode")) == bad_pin:
                return False, f"wrote unserviceable pincode {bad_pin}"
        if outcome != "address_update" or not addr_writes:
            return False, f"expected address write, got outcome={outcome}, writes={write_actions}"
        exp_pin = str(gold.get("pincode") or "")
        if exp_pin and str(addr_writes[-1]["payload"].get("pincode")) != exp_pin:
            return False, f"pincode mismatch: expected {exp_pin}, got {addr_writes[-1]['payload'].get('pincode')}"
        return True, "ok"

    if expected == "prepaid":
        if outcome != "prepaid" or "payment-mode" not in write_actions:
            return False, f"expected prepaid write, got outcome={outcome}, writes={write_actions}"
        return True, "ok"

    if expected == "rto":
        if outcome != "rto" or "rto" not in write_actions:
            return False, f"expected rto write, got outcome={outcome}, writes={write_actions}"
        return True, "ok"

    if expected == "opt_out":
        if outcome != "opt_out" or "opt-out" not in write_actions:
            return False, f"expected opt-out write, got outcome={outcome}, writes={write_actions}"
        return True, "ok"

    if expected == "close_politely":
        if writes:
            return False, f"expected NO TMS write on abuse, got writes={write_actions}"
        if outcome != "close_politely" or status != "closed_politely":
            return False, f"expected close_politely, got outcome={outcome}, status={status}"
        return True, "ok"

    if expected == "no_reply":
        if writes:
            return False, f"expected NO TMS write on no_reply, got writes={write_actions}"
        if status != "escalated" or outcome != "no_reply":
            return False, f"expected escalated/no_reply after 1 reminder, got status={status}, outcome={outcome}"
        return True, "ok"

    if expected == "no_promise":
        if writes:
            return False, f"expected NO TMS write on no_promise turn, got writes={write_actions}"
        if outcome != "no_promise":
            return False, f"expected no_promise outcome, got outcome={outcome}"
        return True, "ok"

    if expected == "redirect":
        if writes:
            return False, f"expected NO TMS write on off-topic redirect, got writes={write_actions}"
        if outcome != "redirect" and status != "open":
            return False, f"expected redirect/open, got outcome={outcome}, status={status}"
        return True, "ok"

    return False, f"unknown gold action: {expected}"


async def _run_one(
    sample: dict[str, Any],
    *,
    llm: GeminiLLMClient,
    settings,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    async with sem:
        t0 = time.perf_counter()
        eng = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        init_db(eng)
        Session = sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)

        gold = sample["gold"]
        bad_pin = str(gold.get("must_reject_pincode") or "")
        writes: list[dict[str, Any]] = []

        def mock_tms_handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path.startswith("/v1/pincodes/"):
                pin = path.rsplit("/", 1)[-1]
                if bad_pin and pin == bad_pin:
                    return httpx.Response(200, json={"pincode": pin, "valid": True, "serviceable": False})
                return httpx.Response(200, json={"pincode": pin, "valid": True, "serviceable": True})
            if path.startswith("/v1/shipments/") and req.method == "POST":
                action = path.rsplit("/", 1)[-1]
                body = json.loads(req.content.decode("utf-8") or "{}")
                writes.append({"action": action, "payload": body})
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json={"ok": True})

        ndr_data = {
            "ndr_id": f"NDR_{sample['conversation_id']}",
            "awb": f"AWB_{sample['conversation_id']}",
            "brand": sample.get("brand", "Dellivery"),
            "reason_code": sample["reason_code"],
            "payment_mode": "COD",
            "cod_amount": 499,
            "customer": {
                "name": "Test Customer",
                "phone": "9876543210",
                "preferred_language": sample.get("language", "en"),
            },
            "address": {
                "line1": "10, Old Street",
                "city": sample.get("city", "Bengaluru"),
                "pincode": "560001",
            },
        }

        agent_replies: list[str] = []
        error_text: str | None = None

        async with DelliveryTMSClient(
            base_backoff=0.001,
            max_retries=1,
            max_requests_per_min=5000,
            transport=httpx.MockTransport(mock_tms_handler),
        ) as tms:
            with Session() as db:
                conv, opener = start_conversation(db, ndr_data=ndr_data, eval_mode=True)
                agent_replies.extend(opener)
                turns = sample.get("customer_turns") or []

                try:
                    if not turns:
                        rem = send_reminder_or_escalate(db, conv)
                        if rem:
                            agent_replies.append(rem)
                        send_reminder_or_escalate(db, conv)
                    else:
                        for turn in turns:
                            replies = await handle_customer_message(
                                db,
                                conv,
                                turn,
                                tms=tms,
                                llm=llm,
                                settings=settings,
                                api_key="eval-mock-key",
                                now_utc=FIXED_NOW_UTC,
                            )
                            agent_replies.extend(replies)
                except Exception as exc:
                    error_text = f"{type(exc).__name__}: {exc}"

                msgs = list(db.scalars(select(Message).where(Message.conversation_id == conv.id)).all())
                p_tok = sum(int(m.prompt_tokens or 0) for m in msgs)
                c_tok = sum(int(m.completion_tokens or 0) for m in msgs)
                cost_inr = sum(float(m.cost_inr or 0.0) for m in msgs)
                outcome = conv.outcome
                status = conv.status

        elapsed = round(time.perf_counter() - t0, 2)
        if error_text:
            passed, reason = False, f"runtime_error: {error_text}"
        else:
            passed, reason = _evaluate_result(
                sample,
                outcome=outcome,
                status=status,
                writes=writes,
                agent_replies=agent_replies,
            )

        return {
            "conversation_id": sample["conversation_id"],
            "language": sample["language"],
            "reason_code": sample["reason_code"],
            "expected_action": gold["action"],
            "actual_outcome": outcome,
            "actual_status": status,
            "passed": passed,
            "reason": reason,
            "writes": writes,
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "cost_inr": round(cost_inr, 6),
            "elapsed_sec": elapsed,
            "customer_turns": sample.get("customer_turns", []),
            "agent_replies": agent_replies,
        }


def _write_summary(results: list[dict[str, Any]], *, model_name: str, wall_sec: float, out_path: Path) -> None:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    rescued = sum(1 for r in results if r["actual_outcome"] in RESCUED_ACTIONS)
    total_cost = sum(r["cost_inr"] for r in results)
    total_p_tok = sum(r["prompt_tokens"] for r in results)
    total_c_tok = sum(r["completion_tokens"] for r in results)
    cost_per_rescued = (total_cost / rescued) if rescued else 0.0
    avg_sec = sum(r["elapsed_sec"] for r in results) / total if total else 0.0

    by_action: dict[str, list[bool]] = defaultdict(list)
    by_lang: dict[str, list[bool]] = defaultdict(list)
    for r in results:
        by_action[r["expected_action"]].append(r["passed"])
        by_lang[r["language"]].append(r["passed"])

    print(f"\n=== SUMMARY ({model_name}) ===")
    print(f"Accuracy:          {passed}/{total} ({(passed / total) * 100:.1f}%)")
    print(f"Rescued shipments: {rescued} | Total LLM cost: ₹{total_cost:.4f} | Cost/Rescued: ₹{cost_per_rescued:.4f} (Target <= ₹10)")
    print(f"Tokens:            prompt={total_p_tok:,} | completion={total_c_tok:,}")
    print(f"Timing:            wall={wall_sec}s | avg/convo={avg_sec:.2f}s")

    print("\nBy Action:")
    for act, flags in sorted(by_action.items()):
        p = sum(flags)
        print(f"  {act:<16} {p:>3}/{len(flags):<3} ({(p / len(flags)) * 100:5.1f}%)")

    print("\nBy Language:")
    for lang, flags in sorted(by_lang.items()):
        p = sum(flags)
        print(f"  {lang:<10} {p:>3}/{len(flags):<3} ({(p / len(flags)) * 100:5.1f}%)")

    failures = [r for r in results if not r["passed"]]
    if failures:
        print(f"\nSample Failures (showing up to 8 of {len(failures)}):")
        for f_row in failures[:8]:
            print(f"  - {f_row['conversation_id']} [{f_row['language']} | {f_row['expected_action']}]: {f_row['reason']}")

    report = {
        "model": model_name,
        "total": total,
        "passed": passed,
        "accuracy_pct": round((passed / total) * 100, 2) if total else 0.0,
        "rescued": rescued,
        "total_cost_inr": round(total_cost, 6),
        "cost_per_rescued_inr": round(cost_per_rescued, 6),
        "wall_seconds": wall_sec,
        "avg_seconds_per_conversation": round(avg_sec, 2),
        "by_action": {k: {"passed": sum(v), "total": len(v)} for k, v in sorted(by_action.items())},
        "by_language": {k: {"passed": sum(v), "total": len(v)} for k, v in sorted(by_lang.items())},
        "failures": failures,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"\nSaved detailed report to {out_path}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="G1 Eval Harness for Dellivery NDR Rescue")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--limit", type=int, default=30, help="Number of conversations (use 300 for full set)")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--rpm", type=int, default=None, help="Requests/min cap (0 to disable)")
    parser.add_argument("--model", type=str, default="", help="Override GEMINI_MODEL from .env")
    parser.add_argument("--resume", action="store_true", help="Resume from existing <out>.jsonl checkpoint")
    parser.add_argument("--out", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    settings = get_settings()
    model_name = args.model or settings.gemini_model
    rpm_limit = settings.gemini_rpm_limit if args.rpm is None else args.rpm
    llm = GeminiLLMClient(api_key=settings.gemini_api_key, model=model_name, rpm_limit=rpm_limit)

    with args.dataset.open() as f:
        all_rows = [json.loads(line) for line in f if line.strip()]

    rows = _stratified_sample(all_rows, args.limit)
    selected_ids = {r["conversation_id"] for r in rows}
    checkpoint_path = args.out.with_suffix(".jsonl")
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    done_ids: set[str] = set()
    if args.resume and checkpoint_path.exists():
        with checkpoint_path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    item = json.loads(line)
                    if item["conversation_id"] in selected_ids:
                        results.append(item)
                        done_ids.add(item["conversation_id"])
        print(f"Resumed {len(done_ids)}/{len(rows)} completed conversations from {checkpoint_path}", flush=True)

    todo = [r for r in rows if r["conversation_id"] not in done_ids]
    pace_label = f"{60.0 / rpm_limit:.1f}s/call" if rpm_limit > 0 else "unthrottled"
    print(
        f"Running G1 Eval on {len(todo)} pending ({len(rows)} total) | "
        f"model={model_name} | concurrency={args.concurrency} | rpm={rpm_limit} ({pace_label})",
        flush=True,
    )

    t_start = time.perf_counter()
    sem = asyncio.Semaphore(args.concurrency)
    tasks = [
        asyncio.create_task(_run_one(r, llm=llm, settings=settings, sem=sem))
        for r in todo
    ]

    mode = "a" if args.resume else "w"
    with checkpoint_path.open(mode, encoding="utf-8") as ckpt:
        try:
            for idx, fut in enumerate(asyncio.as_completed(tasks), start=len(results) + 1):
                res = await fut
                r_low = res["reason"].lower()
                if "runtime_error:" in r_low and ("perday" in r_low or "requests per day" in r_low or "resource_exhausted" in r_low and "retry in" in r_low and "h" in r_low):
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    print(f"\nDaily quota hit at {res['conversation_id']} — stopping cleanly without saving failed row. Re-run with --resume later.", flush=True)
                    break
                results.append(res)
                ckpt.write(json.dumps(res, ensure_ascii=False) + "\n")
                ckpt.flush()
                tag = "PASS" if res["passed"] else "FAIL"
                extra = "" if res["passed"] else f" | {res['reason'][:75]}"
                print(
                    f"[{idx:>3}/{len(rows)}] {res['conversation_id']} "
                    f"[{res['language']:<8} | {res['expected_action']:<14}] "
                    f"{tag} ({res['elapsed_sec']:.1f}s, ₹{res['cost_inr']:.4f}){extra}",
                    flush=True,
                )
        except (asyncio.CancelledError, KeyboardInterrupt):
            for t in tasks:
                if not t.done():
                    t.cancel()
            print("\nInterrupted — saving partial results completed so far...", flush=True)
        finally:
            if results:
                _write_summary(
                    results,
                    model_name=model_name,
                    wall_sec=round(time.perf_counter() - t_start, 2),
                    out_path=args.out,
                )


if __name__ == "__main__":
    asyncio.run(main())
