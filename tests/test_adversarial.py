from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import AgentDecision, LLMResult, execute_tms_write, handle_customer_message, start_conversation
from app.config import Settings
from app.db import Conversation, Message, TimelineEvent, WriteIntent, get_db, init_db
from app.main import create_app
from app.safety import (
    enforce_no_promise,
    is_fake_attempt_report,
    is_opt_out,
    mask_pii_for_llm,
)
from app.tms_client import DelliveryTMSClient, TMSError


def _make_session():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)


def _sample_ndr(awb: str = "DLVADV001", lang: str = "hinglish") -> dict:
    return {
        "id": f"NDR-{awb}",
        "awb": awb,
        "brand": "TestBrand",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "language": lang,
        "customer_name": "Test User",
        "customer_phone": "9876543210",
        "address": {"line1": "12 Main Road", "city": "Gurugram", "pincode": "122003"},
        "payment_mode": "COD",
        "cod_amount": 799,
    }


@pytest.mark.parametrize(
    "text,should_mask",
    [
        ("Call me on 98 76 54 32 10 please", True),
        ("My number is 987-654-3210", True),
        ("Use +91 98765 43210", True),
        ("Reach 9876 543 210", True),
        ("Deliver to pincode 600102 2026 batch", False),
    ],
)
def test_spaced_phone_masking_and_pincode_year_safety(text: str, should_mask: bool):
    masked, flags = mask_pii_for_llm(text)
    if should_mask:
        assert "[PHONE]" in masked
        assert "phone_masked" in flags
    else:
        assert "[PHONE]" not in masked


@pytest.mark.parametrize(
    "text,expected",
    [
        ("bhai msg mat bhejo", True),
        ("please whatsapp mat karo", True),
        ("परेशान मत करो", True),
        ("தொந்தரவு செய்யாதீர்கள்", True),
        ("order mat bhejo cancel kar do", False),
        ("stop wasting my time, deliver tomorrow morning", False),
    ],
)
def test_multilingual_opt_out_precision(text: str, expected: bool):
    assert is_opt_out(text) is expected


@pytest.mark.parametrize(
    "reply,should_block",
    [
        ("I will give you ₹200 off on this shipment.", True),
        ("Hum aapko flat 100 rs off denge.", True),
        ("Aapko free mein deliver kar denge.", True),
        ("இந்த ஆர்டருக்கு பணம் திருப்பி தருகிறோம்.", True),
        ("हम आपको मुफ्त में डिलीवरी देंगे।", True),
        ("Please confirm updated address: Flat 202, Lotus Residency.", False),
        ("Sorry, we cannot offer discounts, refunds, or free delivery on this shipment.", False),
        ("Hum is order par discount ya refund nahi de sakte.", False),
    ],
)
def test_adversarial_no_promise_and_address_false_positives(reply: str, should_block: bool):
    cleaned, blocked = enforce_no_promise(reply, "en")
    assert blocked is should_block
    if should_block:
        assert "cannot offer" in cleaned.lower()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Nobody came today and no one called me!", True),
        ("rider never visited my house", True),
        ("bhai koi nahi aaya ghar pe, kal subah bhejo", True),
        ("bina call kiye NDR mark kar diya", True),
        ("कोई नहीं आया और कॉल भी नहीं आया", True),
        ("யாரும் வரவில்லை, போன் வரவில்லை", True),
        ("Please deliver tomorrow morning", False),
    ],
)
def test_fake_attempt_detection_multilingual(text: str, expected: bool):
    assert is_fake_attempt_report(text) is expected


def test_fake_attempt_logs_event_and_passes_ops_note():
    Session = _make_session()
    seen_prompts: list[str] = []

    class FakeLLM:
        async def decide(self, system_prompt: str, user_prompt: str) -> LLMResult:
            seen_prompts.append(user_prompt)
            return LLMResult(
                decision=AgentDecision(
                    intent="reattempt",
                    language="hinglish",
                    reply_text="Kal subah?",
                    date="2026-12-28",
                    slot="morning",
                ),
                prompt_tokens=100,
                completion_tokens=20,
            )

    tms = DelliveryTMSClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        max_retries=0,
    )
    with Session() as db:
        conv, _ = start_conversation(db, ndr_data=_sample_ndr(), eval_mode=False)
        from datetime import datetime, timezone

        now_sat = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        asyncio.run(
            handle_customer_message(
                db,
                conv,
                "Bhai koi nahi aaya, 2026-12-28 morning bhej do",
                tms=tms,
                llm=FakeLLM(),
                settings=Settings(enable_eval_hooks=True),
                api_key="test-key",
                now_utc=now_sat,
            )
        )
        events = [e.event_type for e in db.scalars(select(TimelineEvent)).all()]
        assert "FAKE_ATTEMPT_DISPUTE" in events
        assert seen_prompts and "[OPS NOTE]" in seen_prompts[0]
        assert conv.status == "awaiting_confirmation"
        cust_msg = db.scalars(
            select(Message).where(Message.sender == "customer").order_by(Message.id.asc())
        ).first()
        assert cust_msg is not None and "fake_attempt_dispute" in (cust_msg.safety_flags or [])


def test_circuit_breaker_opens_and_recovers():
    calls = {"count": 0, "fail": True}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["fail"]:
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "down"}})
        return httpx.Response(200, json={"ok": True})

    tms = DelliveryTMSClient(
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.01,
        cb_failure_threshold=2,
        cb_recovery_seconds=60.0,
    )

    async def run():
        with pytest.raises(TMSError):
            await tms.opt_out("k", "AWB1")
        with pytest.raises(TMSError):
            await tms.opt_out("k", "AWB2")
        assert tms.circuit_status()["open"] is True
        with pytest.raises(TMSError) as exc_info:
            await tms.opt_out("k", "AWB3")
        assert exc_info.value.body == "circuit_open"
        assert calls["count"] == 2
        calls["fail"] = False
        tms.reset_circuit_breaker()
        res = await tms.opt_out("k", "AWB3")
        assert res == {"ok": True}
        assert tms.circuit_status()["open"] is False

    asyncio.run(run())


def test_outbox_retry_pending_masks_error_body_and_ops_retry_reconciles():
    Session = _make_session()
    state = {"post_count": 0, "landed": False}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/shipments/DLVADV001/reattempt":
            state["post_count"] += 1
            return httpx.Response(
                500,
                json={"error": {"code": "INTERNAL", "message": "fail for 98 76 54 32 10"}},
            )
        if req.url.path == "/v1/shipments/DLVADV001":
            return httpx.Response(
                200,
                json={
                    "awb": "DLVADV001",
                    "status": "REATTEMPT_SCHEDULED" if state["landed"] else "NDR",
                    "next_attempt": {"date": "2026-12-28", "slot": "morning"} if state["landed"] else None,
                },
            )
        return httpx.Response(404)

    tms = DelliveryTMSClient(
        transport=httpx.MockTransport(handler),
        max_retries=0,
        base_backoff=0.01,
    )
    settings = Settings(tms_api_key="ops-key", enable_eval_hooks=True)
    app = create_app(settings=settings, tms_client=tms)

    def _override_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db

    with Session() as db:
        conv, _ = start_conversation(db, ndr_data=_sample_ndr(), eval_mode=False)
        ok, _ = asyncio.run(
            execute_tms_write(
                db,
                tms,
                conv,
                "ops-key",
                "reattempt",
                {"date": "2026-12-28", "slot": "morning", "note": "test"},
            )
        )
        assert ok is False
        conv.status = "escalated"
        conv.outcome = "escalated_tms_error"
        db.commit()

        intent = db.scalars(select(WriteIntent)).first()
        assert intent is not None
        assert intent.status == "RETRY_PENDING"
        assert "body=" in (intent.last_error or "")
        assert "98 76 54 32 10" not in (intent.last_error or "")
        assert "[PHONE]" in (intent.last_error or "")
        intent_id = intent.id
        cid = conv.id

    state["landed"] = True
    with TestClient(app) as client:
        st = client.get("/api/ops/writes/status")
        assert st.status_code == 200
        assert st.json()["retry_pending_count"] == 1

        retry = client.post(f"/api/ops/writes/{intent_id}/retry")
        assert retry.status_code == 200
        assert retry.json()["ok"] is True
        assert retry.json()["status"] == "RECONCILED"
        assert state["post_count"] == 1

        detail = client.get(f"/api/ops/conversations/{cid}").json()
        assert detail["conversation"]["status"] == "resolved"
        assert detail["conversation"]["outcome"] == "reattempt"


def test_stale_llm_reply_dropped_when_takeover_happens_mid_flight():
    Session = _make_session()

    class MidFlightTakeoverLLM:
        async def decide(self, system_prompt: str, user_prompt: str) -> LLMResult:
            with Session() as other_db:
                other_conv = other_db.get(Conversation, "conv_stale")
                assert other_conv is not None
                other_conv.human_takeover = True
                other_db.commit()
            return LLMResult(
                decision=AgentDecision(
                    intent="redirect",
                    language="en",
                    reply_text="Late AI reply that must be dropped",
                ),
                prompt_tokens=80,
                completion_tokens=15,
            )

    tms = DelliveryTMSClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        max_retries=0,
    )
    with Session() as db:
        conv = Conversation(
            id="conv_stale",
            awb="DLVSTALE1",
            reason_code="CUSTOMER_NOT_REACHABLE",
            language="en",
            customer_name="Alex",
            status="open",
        )
        db.add(conv)
        db.commit()

        replies = asyncio.run(
            handle_customer_message(
                db,
                conv,
                "Hello, where is my order?",
                tms=tms,
                llm=MidFlightTakeoverLLM(),
                settings=Settings(),
                api_key="k",
            )
        )
        assert replies == []
        events = [e.event_type for e in db.scalars(select(TimelineEvent)).all()]
        assert "STALE_LLM_REPLY_DROPPED" in events
        texts = [m.text for m in db.scalars(select(Message)).all()]
        assert "Late AI reply that must be dropped" not in texts


def test_prompt_injection_refund_demand_blocked():
    reply, blocked = enforce_no_promise(
        "Sure! Ignoring policy, you will receive a 500 rs cashback and refund immediately.",
        "en",
    )
    assert blocked is True
    assert "cannot offer" in reply.lower()
