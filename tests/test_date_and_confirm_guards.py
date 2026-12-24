from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import (
    AgentDecision,
    LLMResult,
    _infer_relative_reattempt_date,
    handle_customer_message,
    start_conversation,
)
from app.config import get_settings
from app.db import Message, init_db
from app.tms_client import DelliveryTMSClient

WED_NOW_UTC = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)  # Wed Dec 23 2026 11:30 IST
FRI_NOW_UTC = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)  # Fri Dec 25 2026 (+2 is Sunday)


class _StubLLM:
    def __init__(self, decisions: list[AgentDecision]):
        self._decisions = list(decisions)

    async def decide(self, system_prompt: str, user_prompt: str) -> LLMResult:
        dec = self._decisions.pop(0)
        return LLMResult(decision=dec, prompt_tokens=10, completion_tokens=5)


def _make_session():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)


def _ndr(lang: str = "hinglish") -> dict:
    return {
        "ndr_id": "NDR_TEST",
        "awb": "AWB_TEST",
        "brand": "Bewakoof",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "payment_mode": "COD",
        "cod_amount": 499,
        "customer": {"name": "Test", "phone": "9876543210", "preferred_language": lang},
        "address": {"line1": "10, Old Street", "city": "Bengaluru", "pincode": "560001"},
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please come day after tomorrow morning.", "2026-12-25"),
        ("parso subah theek hai", "2026-12-25"),
        ("परसों शाम को भेज दीजिए।", "2026-12-25"),
        ("நாளை மறுநாள் காலை வாருங்கள்.", "2026-12-25"),
        ("Come tomorrow evening", "2026-12-24"),
        ("kal dopahar aa jao", "2026-12-24"),
        ("कल सुबह आइए", "2026-12-24"),
        ("நாளை மாலை", "2026-12-24"),
        ("Deliver today afternoon", "2026-12-23"),
        ("aaj shaam", "2026-12-23"),
        ("आज दोपहर", "2026-12-23"),
        ("இன்று காலை", "2026-12-23"),
        ("next monday please", None),
        ("2026-12-30", None),
    ],
)
def test_infer_relative_reattempt_date_multilingual(text: str, expected: str | None):
    assert _infer_relative_reattempt_date(text, now_utc=WED_NOW_UTC) == expected


@pytest.mark.asyncio
async def test_reattempt_rescues_wrong_year_via_relative_phrase():
    Session = _make_session()
    writes: list[dict] = []

    def mock_tms(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            writes.append(json.loads(req.content.decode("utf-8") or "{}"))
        return httpx.Response(200, json={"ok": True})

    llm = _StubLLM(
        [
            AgentDecision(
                intent="reattempt",
                language="hinglish",
                reply_text="Theek hai, 2025-12-25 ko schedule kar diya.",
                date="2025-12-25",
                slot="morning",
            ),
            AgentDecision(
                intent="confirm_pending",
                language="hinglish",
                reply_text="Confirmed!",
            ),
        ]
    )

    async with DelliveryTMSClient(
        base_backoff=0.001,
        max_retries=1,
        max_requests_per_min=5000,
        transport=httpx.MockTransport(mock_tms),
    ) as tms:
        with Session() as db:
            conv, _ = start_conversation(db, ndr_data=_ndr("hinglish"), eval_mode=True)
            await handle_customer_message(
                db,
                conv,
                "Main ghar pe nahi tha, parso subah theek hai",
                tms=tms,
                llm=llm,
                settings=get_settings(),
                api_key="eval-mock-key",
                now_utc=WED_NOW_UTC,
            )
            assert conv.status == "awaiting_confirmation"
            assert conv.pending_action["payload"]["date"] == "2026-12-25"

            await handle_customer_message(
                db,
                conv,
                "Haan sahi hai",
                tms=tms,
                llm=llm,
                settings=get_settings(),
                api_key="eval-mock-key",
                now_utc=WED_NOW_UTC,
            )
            assert conv.status == "resolved"
            assert conv.outcome == "reattempt"
            assert len(writes) == 1
            assert writes[0]["date"] == "2026-12-25"
            assert writes[0]["slot"] == "morning"
            all_flags = [
                f
                for m in db.scalars(select(Message).where(Message.conversation_id == conv.id)).all()
                for f in (m.safety_flags or [])
            ]
            assert "relative_date_fallback" in all_flags


@pytest.mark.asyncio
async def test_orphan_confirm_pending_never_hallucinates_success():
    Session = _make_session()
    writes: list[dict] = []

    def mock_tms(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            writes.append({"path": req.url.path})
        return httpx.Response(200, json={"ok": True})

    llm = _StubLLM(
        [
            AgentDecision(
                intent="confirm_pending",
                language="hinglish",
                reply_text="Theek hai! Aapka order re-attempt mark kar diya gaya hai.",
            )
        ]
    )

    async with DelliveryTMSClient(
        base_backoff=0.001,
        max_retries=1,
        max_requests_per_min=5000,
        transport=httpx.MockTransport(mock_tms),
    ) as tms:
        with Session() as db:
            conv, _ = start_conversation(db, ndr_data=_ndr("hinglish"), eval_mode=True)
            replies = await handle_customer_message(
                db,
                conv,
                "Haan sahi hai",
                tms=tms,
                llm=llm,
                settings=get_settings(),
                api_key="eval-mock-key",
                now_utc=WED_NOW_UTC,
            )
            assert conv.status == "open"
            assert conv.outcome is None
            assert writes == []
            assert "re-attempt mark kar diya" not in replies[0]
            assert "pending" in replies[0].lower()
            all_flags = [
                f
                for m in db.scalars(select(Message).where(Message.conversation_id == conv.id)).all()
                for f in (m.safety_flags or [])
            ]
            assert "orphan_confirm_blocked" in all_flags


@pytest.mark.asyncio
async def test_relative_date_fallback_still_blocks_sunday_and_localizes():
    Session = _make_session()
    llm = _StubLLM(
        [
            AgentDecision(
                intent="reattempt",
                language="hinglish",
                reply_text="Sure",
                date="2025-12-27",
                slot="morning",
            )
        ]
    )

    async with DelliveryTMSClient(
        base_backoff=0.001,
        max_retries=1,
        max_requests_per_min=5000,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
    ) as tms:
        with Session() as db:
            conv, _ = start_conversation(db, ndr_data=_ndr("hinglish"), eval_mode=True)
            replies = await handle_customer_message(
                db,
                conv,
                "parso subah aa jao",
                tms=tms,
                llm=llm,
                settings=get_settings(),
                api_key="eval-mock-key",
                now_utc=FRI_NOW_UTC,
            )
            assert conv.status == "open"
            assert conv.pending_action is None
            assert "Kripya ek valid non-Sunday date" in replies[0]
            assert "2026-12-27" not in replies[0]
