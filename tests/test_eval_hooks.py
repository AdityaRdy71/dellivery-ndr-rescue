from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import AgentDecision, LLMResult
from app.config import Settings
from app.db import TimelineEvent, WriteIntent, get_db, init_db
from app.main import create_app
from app.tms_client import DelliveryTMSClient


class FakeLLM:
    def __init__(self, decisions: list[AgentDecision]):
        self._decisions = list(decisions)
        self.seen_user_prompts: list[str] = []

    async def decide(self, system_prompt: str, user_prompt: str) -> LLMResult:
        self.seen_user_prompts.append(user_prompt)
        decision = self._decisions.pop(0) if self._decisions else AgentDecision(
            intent="collect_info", language="en", reply_text="Could you clarify?"
        )
        return LLMResult(decision=decision, prompt_tokens=120, completion_tokens=40)


def _make_test_env(
    *,
    enable_eval_hooks: bool = True,
    fake_decisions: list[AgentDecision] | None = None,
    tms_handler=None,
):
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(eng)
    TestSession = sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)

    def override_get_db():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    settings = Settings(enable_eval_hooks=enable_eval_hooks, gemini_api_key="dummy", tms_api_key="k")
    tms = DelliveryTMSClient(base_backoff=0.001, max_retries=1, transport=httpx.MockTransport(tms_handler))
    llm = FakeLLM(fake_decisions or [])
    app = create_app(settings=settings, tms_client=tms, llm_client=llm)
    app.dependency_overrides[get_db] = override_get_db
    return app, TestSession, llm


def _ndr_payload(awb: str = "DLV100", reason: str = "CUSTOMER_NOT_REACHABLE") -> dict:
    return {
        "data": [{
            "ndr_id": f"NDR_{awb}",
            "awb": awb,
            "brand": "Bewakoof",
            "reason_code": reason,
            "payment_mode": "COD",
            "cod_amount": 499,
            "customer": {"name": "Asha Rao", "phone": "9876543210", "preferred_language": None},
            "address": {"line1": "12, MG Road", "city": "Bengaluru", "pincode": "560001"},
        }],
        "next_page": None,
    }


def test_eval_hooks_return_404_when_disabled():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ndr_payload())

    app, _, _ = _make_test_env(enable_eval_hooks=False, tms_handler=handler)
    with TestClient(app) as client:
        r = client.post("/api/eval/conversations", json={"awb": "DLV100", "tms_api_key": "eval-key"})
    assert r.status_code == 404


def test_reattempt_lost_response_reconciles_without_double_write():
    post_calls = []
    committed_attempt = {"date": None, "slot": None}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/ndr":
            return httpx.Response(200, json=_ndr_payload("DLV101"))
        if req.url.path == "/v1/shipments/DLV101/reattempt":
            body = json.loads(req.content)
            post_calls.append(req.headers["Idempotency-Key"])
            committed_attempt["date"] = body["date"]
            committed_attempt["slot"] = body["slot"]
            # Simulate TMS committing the write and then losing the HTTP response.
            return httpx.Response(500, json={"error": "dropped after commit"})
        if req.url.path == "/v1/shipments/DLV101":
            return httpx.Response(200, json={
                "awb": "DLV101",
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": committed_attempt if committed_attempt["date"] else None,
            })
        return httpx.Response(404)

    from datetime import datetime, timedelta
    from app.tms_client import IST
    _today_ist = datetime.now(IST).date()
    tomorrow_iso = next(
        (_today_ist + timedelta(days=o)).isoformat()
        for o in range(1, 5)
        if (_today_ist + timedelta(days=o)).weekday() != 6
    )
    decisions = [
        AgentDecision(
            intent="reattempt",
            language="hinglish",
            reply_text="Confirming tomorrow morning.",
            date=tomorrow_iso,
            slot="morning",
        )
    ]
    app, Session, llm = _make_test_env(fake_decisions=decisions, tms_handler=handler)
    with TestClient(app) as client:
        start = client.post("/api/eval/conversations", json={"awb": "DLV101", "tms_api_key": "eval-key"})
        assert start.status_code == 200
        cid = start.json()["conversation_id"]

        t1 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Kal subah 9876543210 pe call karna"})
        assert t1.status_code == 200
        assert tomorrow_iso in t1.json()["messages"][0]["text"]
        assert "9876543210" not in llm.seen_user_prompts[0]  # PII masked before Gemini

        t2 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Haan sahi hai"})
        assert t2.status_code == 200
        assert "schedule ho gaya" in t2.json()["messages"][0]["text"].lower()

    # Same Idempotency-Key reused, and ledger marked RECONCILED.
    assert len(set(post_calls)) == 1
    with Session() as db:
        intent = db.scalar(select(WriteIntent).where(WriteIntent.awb == "DLV101"))
        assert intent is not None and intent.status == "RECONCILED"


def test_pincode_rejects_unserviceable_and_accepts_serviceable():
    addr_writes = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal addr_writes
        if req.url.path == "/v1/ndr":
            return httpx.Response(200, json=_ndr_payload("DLV102", "ADDRESS_ISSUE"))
        if req.url.path == "/v1/pincodes/999999":
            return httpx.Response(200, json={"pincode": "999999", "valid": True, "serviceable": False})
        if req.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})
        if req.url.path == "/v1/shipments/DLV102/address":
            addr_writes += 1
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    decisions = [
        AgentDecision(
            intent="address_update", language="en", reply_text="Checking.",
            line1="Flat 302, Shanti Apt", landmark="SBI ATM", city="", pincode="999999",
        ),
        AgentDecision(
            intent="address_update", language="en", reply_text="Checking.",
            line1="Flat 302, Shanti Apt", landmark="SBI ATM", city="", pincode="560038",
        ),
    ]
    app, Session, _ = _make_test_env(fake_decisions=decisions, tms_handler=handler)
    with TestClient(app) as client:
        cid = client.post("/api/eval/conversations", json={"awb": "DLV102", "tms_api_key": "k"}).json()["conversation_id"]
        bad = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 302, near SBI ATM, 999999"})
        assert "not serviceable" in bad.json()["messages"][0]["text"].lower()
        assert addr_writes == 0

        good = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Sorry pincode is 560038"})
        assert "560038" in good.json()["messages"][0]["text"]
        done = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert "saved" in done.json()["messages"][0]["text"].lower()

    assert addr_writes == 1
    with Session() as db:
        details = " ".join(e.detail for e in db.scalars(select(TimelineEvent).where(TimelineEvent.awb == "DLV102")).all())
        assert "Flat 302" not in details  # Address masked in timeline


def test_stop_opt_out_and_abuse_close_no_write():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if req.url.path == "/v1/ndr":
            awb = req.url.params["awb"]
            return httpx.Response(200, json=_ndr_payload(awb))
        if req.url.path.endswith("/opt-out"):
            return httpx.Response(200, json={"opted_out": True})
        return httpx.Response(404)

    app, _, _ = _make_test_env(tms_handler=handler)
    with TestClient(app) as client:
        # STOP opt-out
        cid1 = client.post("/api/eval/conversations", json={"awb": "DLV103", "tms_api_key": "k"}).json()["conversation_id"]
        r1 = client.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "STOP"})
        assert "opted out" in r1.json()["messages"][0]["text"].lower()
        r2 = client.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Hello?"})
        assert r2.json()["messages"] == []  # Silence after STOP

        # Abuse -> polite close, NO write-back
        cid2 = client.post("/api/eval/conversations", json={"awb": "DLV104", "tms_api_key": "k"}).json()["conversation_id"]
        r3 = client.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "You people are useless idiots, stop wasting my time"})
        assert "politely" in r3.json()["messages"][0]["text"].lower()

    assert "/v1/shipments/DLV103/opt-out" in calls
    assert "/v1/shipments/DLV104/opt-out" not in calls
    assert "/v1/shipments/DLV104/rto" not in calls
