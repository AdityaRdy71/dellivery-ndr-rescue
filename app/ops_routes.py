from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.agent import (
    execute_tms_write,
    handle_customer_message,
    send_reminder_or_escalate,
    start_conversation,
)
from app.db import (
    BrandConfig,
    Conversation,
    Message,
    TimelineEvent,
    WriteIntent,
    add_timeline_event,
    get_db,
    utcnow,
)
from app.safety import mask_for_logs
from app.tms_client import DelliveryTMSClient, TMSError

router = APIRouter()
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

RESCUED_OUTCOMES = {"reattempt", "address_update", "prepaid"}
RESOLVED_STATUSES = {"resolved", "opted_out", "closed_politely"}


class TakeoverRequest(BaseModel):
    enabled: bool


class TextMessageRequest(BaseModel):
    text: str = Field(..., min_length=1)


class BrandConfigIn(BaseModel):
    tone: str = "polite, clear, and concise"
    allowed_actions: list[str] = Field(
        default_factory=lambda: ["reattempt", "address_update", "prepaid", "rto"]
    )
    languages: list[str] = Field(default_factory=lambda: ["en", "hinglish", "hi", "ta"])
    ops_contact: str = "support@dellivery.in"
    max_reminders: int = Field(default=1, ge=0, le=2)


class DemoChatRequest(BaseModel):
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str = "hinglish"
    customer_name: str = "Rohan Verma"


def _mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 4:
        return "****"
    return ("*" * max(len(digits) - 4, 4)) + digits[-4:]


def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    if not start or not end:
        return None
    s = start.replace(tzinfo=None)
    e = end.replace(tzinfo=None)
    return max((e - s).total_seconds(), 0.0)


def _serialize_conversation(conv: Conversation, cost_inr: float = 0.0, msg_count: int = 0) -> dict[str, Any]:
    return {
        "id": conv.id,
        "awb": conv.awb,
        "ndr_id": conv.ndr_id,
        "brand": conv.brand,
        "reason_code": conv.reason_code,
        "language": conv.language,
        "customer_name": conv.customer_name,
        "customer_phone_masked": _mask_phone(conv.customer_phone),
        "city": (conv.original_address or {}).get("city", ""),
        "pincode": (conv.original_address or {}).get("pincode", ""),
        "payment_mode": conv.payment_mode,
        "cod_amount": conv.cod_amount,
        "status": conv.status,
        "outcome": conv.outcome,
        "pending_action": conv.pending_action,
        "human_takeover": conv.human_takeover,
        "reminder_sent": conv.reminder_sent,
        "opted_out": conv.opted_out,
        "message_count": msg_count,
        "cost_inr": round(cost_inr, 4),
        "created_at": conv.created_at.isoformat() if conv.created_at else None,
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
        "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
    }


def _active_api_key(request: Request, conv: Conversation | None = None) -> str:
    if conv and conv.tms_api_key:
        return conv.tms_api_key
    key = request.app.state.settings.tms_api_key
    if not key:
        raise HTTPException(status_code=400, detail="TMS_API_KEY is not configured in .env")
    return key


# --- TMS Polling Sync (M2) ---


@router.post("/api/ops/sync")
async def sync_ndrs_from_tms(
    request: Request,
    max_pages: int = Query(default=1, ge=1, le=5),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Poll open NDRs from TMS (primary intake since webhooks can drop events)."""
    api_key = _active_api_key(request)
    tms: DelliveryTMSClient = request.app.state.tms
    try:
        events = await tms.list_ndr_events(
            api_key, status="open", per_page=50, max_pages=max_pages
        )
    except TMSError as exc:
        raise HTTPException(status_code=502, detail=f"TMS sync failed: {exc}") from exc

    started = 0
    skipped = 0
    for ndr in events[:limit]:
        _, replies = start_conversation(db, ndr_data=ndr, eval_mode=False)
        if replies:
            started += 1
        else:
            skipped += 1

    return {
        "fetched_from_tms": len(events),
        "processed": min(len(events), limit),
        "started": started,
        "skipped_existing": skipped,
    }


# --- Ops Console Conversations, Timeline & Takeover (M4 & M5) ---


@router.get("/api/ops/conversations")
def list_conversations(
    status: str | None = None,
    reason_code: str | None = None,
    brand: str | None = None,
    language: str | None = None,
    search: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(Conversation).order_by(desc(Conversation.updated_at)).limit(limit)
    if status:
        stmt = stmt.where(Conversation.status == status)
    if reason_code:
        stmt = stmt.where(Conversation.reason_code == reason_code)
    if brand:
        stmt = stmt.where(Conversation.brand == brand)
    if language:
        stmt = stmt.where(Conversation.language == language)

    convs = list(db.scalars(stmt).all())
    if search:
        q = search.strip().lower()
        convs = [
            c
            for c in convs
            if q in c.awb.lower()
            or q in (c.customer_name or "").lower()
            or q in c.brand.lower()
        ]

    conv_ids = [c.id for c in convs]
    cost_by_id: dict[str, float] = {}
    count_by_id: dict[str, int] = {}
    if conv_ids:
        msgs = db.scalars(select(Message).where(Message.conversation_id.in_(conv_ids))).all()
        for m in msgs:
            cost_by_id[m.conversation_id] = cost_by_id.get(m.conversation_id, 0.0) + float(
                m.cost_inr or 0.0
            )
            count_by_id[m.conversation_id] = count_by_id.get(m.conversation_id, 0) + 1

    return {
        "items": [
            _serialize_conversation(
                c, cost_inr=cost_by_id.get(c.id, 0.0), msg_count=count_by_id.get(c.id, 0)
            )
            for c in convs
        ]
    }


@router.get("/api/ops/conversations/{conversation_id}")
def get_conversation_detail(
    conversation_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    msgs = list(
        db.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id)
            .order_by(Message.id.asc())
        ).all()
    )
    timeline = list(
        db.scalars(
            select(TimelineEvent)
            .where(TimelineEvent.awb == conv.awb)
            .order_by(TimelineEvent.id.asc())
        ).all()
    )
    intents = list(
        db.scalars(
            select(WriteIntent)
            .where(WriteIntent.awb == conv.awb)
            .order_by(WriteIntent.id.asc())
        ).all()
    )
    total_cost = sum(float(m.cost_inr or 0.0) for m in msgs)

    return {
        "conversation": _serialize_conversation(conv, cost_inr=total_cost, msg_count=len(msgs)),
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "text": m.text,
                "prompt_tokens": m.prompt_tokens,
                "completion_tokens": m.completion_tokens,
                "cost_inr": round(float(m.cost_inr or 0.0), 6),
                "safety_flags": m.safety_flags or [],
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
        "timeline": [
            {
                "id": t.id,
                "event_type": t.event_type,
                "detail": t.detail,
                "meta": t.meta or {},
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in timeline
        ],
        "write_intents": [
            {
                "id": w.id,
                "action": w.action,
                "status": w.status,
                "attempts": w.attempts,
                "idempotency_key": w.idempotency_key,
                "last_error": w.last_error,
            }
            for w in intents
        ],
    }


@router.post("/api/ops/conversations/{conversation_id}/takeover")
def set_human_takeover(
    conversation_id: str,
    payload: TakeoverRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    conv.human_takeover = payload.enabled
    conv.updated_at = utcnow()
    add_timeline_event(
        db,
        awb=conv.awb,
        conversation_id=conv.id,
        event_type="HUMAN_TAKEOVER_ON" if payload.enabled else "HUMAN_TAKEOVER_OFF",
        detail=(
            "Gurugram ops agent took over conversation; AI auto-replies paused."
            if payload.enabled
            else "Conversation handed back to AI agent."
        ),
    )
    db.commit()
    return {"conversation_id": conv.id, "human_takeover": conv.human_takeover}


@router.post("/api/ops/conversations/{conversation_id}/reply")
def ops_manual_reply(
    conversation_id: str,
    payload: TextMessageRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.opted_out:
        raise HTTPException(status_code=400, detail="Customer opted out (STOP); cannot message.")

    if not conv.human_takeover:
        conv.human_takeover = True

    msg = Message(
        conversation_id=conv.id,
        sender="human_ops",
        text=payload.text.strip(),
    )
    db.add(msg)
    conv.updated_at = utcnow()
    add_timeline_event(
        db,
        awb=conv.awb,
        conversation_id=conv.id,
        event_type="HUMAN_OPS_REPLY",
        detail=f"Ops agent replied: {mask_for_logs(payload.text.strip(), known_phone=conv.customer_phone)}",
    )
    db.commit()
    return {"id": msg.id, "sender": msg.sender, "text": msg.text}


@router.post("/api/ops/conversations/{conversation_id}/remind")
def trigger_reminder(
    conversation_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    reminder_text = send_reminder_or_escalate(db, conv)
    return {
        "conversation_id": conv.id,
        "status": conv.status,
        "reminder_sent": conv.reminder_sent,
        "message": reminder_text,
    }


_RETRYABLE_INTENT_STATUSES = ("RETRY_PENDING", "FAILED")
_ACTION_OUTCOME_MAP = {
    "reattempt": "reattempt",
    "address": "address_update",
    "payment-mode": "prepaid",
    "rto": "rto",
    "opt-out": "opt_out",
}


async def _retry_single_intent(
    request: Request,
    db: Session,
    intent: WriteIntent,
    *,
    force_probe: bool = False,
) -> dict[str, Any]:
    if intent.status in ("CONFIRMED", "RECONCILED"):
        return {"id": intent.id, "awb": intent.awb, "ok": True, "status": intent.status, "detail": "already_done"}
    if intent.status not in _RETRYABLE_INTENT_STATUSES:
        return {"id": intent.id, "awb": intent.awb, "ok": False, "status": intent.status, "detail": "not_retryable"}

    conv = db.get(Conversation, intent.conversation_id) if intent.conversation_id else None
    if not conv:
        conv = db.scalar(
            select(Conversation).where(Conversation.awb == intent.awb).order_by(Conversation.created_at.desc())
        )
    if not conv:
        raise HTTPException(status_code=404, detail=f"No conversation found for AWB {intent.awb}")

    api_key = _active_api_key(request, conv)
    tms: DelliveryTMSClient = request.app.state.tms
    if force_probe:
        tms.reset_circuit_breaker()

    ok, detail = await execute_tms_write(
        db, tms, conv, api_key, intent.action, intent.payload or {}
    )
    db.refresh(intent)
    if ok and conv.outcome == "escalated_tms_error" and intent.action in _ACTION_OUTCOME_MAP:
        conv.status = "opted_out" if intent.action == "opt-out" else "resolved"
        conv.outcome = _ACTION_OUTCOME_MAP[intent.action]
        conv.resolved_at = utcnow()
        conv.updated_at = utcnow()
        db.commit()
    elif ok and intent.action == "opt-out":
        add_timeline_event(
            db,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="OPT_OUT_RECONCILED",
            detail="Delayed STOP opt-out successfully synced to TMS on retry.",
        )
        db.commit()

    return {
        "id": intent.id,
        "awb": intent.awb,
        "action": intent.action,
        "ok": ok,
        "status": intent.status,
        "attempts": intent.attempts,
        "detail": detail,
    }


@router.get("/api/ops/writes/status")
def get_writes_status(
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    tms: DelliveryTMSClient = request.app.state.tms
    pending = list(
        db.scalars(
            select(WriteIntent).where(WriteIntent.status.in_(_RETRYABLE_INTENT_STATUSES))
        ).all()
    )
    return {
        "tms_circuit": tms.circuit_status(),
        "retryable_count": len(pending),
        "retry_pending_count": sum(1 for w in pending if w.status == "RETRY_PENDING"),
        "failed_count": sum(1 for w in pending if w.status == "FAILED"),
    }


@router.post("/api/ops/writes/retry-failed")
async def retry_failed_writes(
    request: Request,
    limit: int = Query(default=10, ge=1, le=25),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    tms: DelliveryTMSClient = request.app.state.tms
    intents = list(
        db.scalars(
            select(WriteIntent)
            .where(WriteIntent.status.in_(_RETRYABLE_INTENT_STATUSES))
            .order_by(WriteIntent.updated_at.asc())
            .limit(limit)
        ).all()
    )
    results: list[dict[str, Any]] = []
    circuit_stopped = False
    for intent in intents:
        if tms.circuit_status()["open"]:
            circuit_stopped = True
            break
        results.append(await _retry_single_intent(request, db, intent, force_probe=False))
        if tms.circuit_status()["open"]:
            circuit_stopped = True
            break
    return {
        "attempted": len(results),
        "succeeded": sum(1 for r in results if r["ok"]),
        "circuit_stopped": circuit_stopped,
        "tms_circuit": tms.circuit_status(),
        "results": results,
    }


@router.post("/api/ops/writes/{intent_id}/retry")
async def retry_one_write(
    intent_id: int,
    request: Request,
    force: bool = Query(default=True),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    intent = db.get(WriteIntent, intent_id)
    if not intent:
        raise HTTPException(status_code=404, detail="WriteIntent not found")
    return await _retry_single_intent(request, db, intent, force_probe=force)


@router.get("/api/ops/metrics")
def get_ops_metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
    convs = list(db.scalars(select(Conversation)).all())
    msgs = list(db.scalars(select(Message)).all())

    contacted = len(convs)
    resolved = sum(1 for c in convs if c.status in RESOLVED_STATUSES)
    rescued = sum(1 for c in convs if c.outcome in RESCUED_OUTCOMES)
    rto_confirmed = sum(1 for c in convs if c.outcome == "rto")
    escalated = sum(1 for c in convs if c.status == "escalated")
    opted_out = sum(1 for c in convs if c.opted_out)
    human_takeover = sum(1 for c in convs if c.human_takeover)

    durations = [
        sec
        for c in convs
        if (sec := _seconds_between(c.created_at, c.resolved_at)) is not None
    ]
    median_ttr_sec = round(median(durations), 1) if durations else None

    total_cost_inr = round(sum(float(m.cost_inr or 0.0) for m in msgs), 4)
    rescued_pct = round((rescued / contacted) * 100.0, 1) if contacted else 0.0
    cost_per_rescued = round(total_cost_inr / rescued, 4) if rescued else 0.0

    return {
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rescued_pct": rescued_pct,
        "rto_confirmed": rto_confirmed,
        "escalated": escalated,
        "opted_out": opted_out,
        "human_takeover_active": human_takeover,
        "median_time_to_resolve_sec": median_ttr_sec,
        "total_cost_inr": total_cost_inr,
        "cost_per_rescued_inr": cost_per_rescued,
        "under_10_inr_target": cost_per_rescued <= 10.0,
    }


# --- Per-Brand Config (G2) ---


@router.get("/api/brands")
def list_brand_configs(db: Session = Depends(get_db)) -> dict[str, Any]:
    configs = list(db.scalars(select(BrandConfig).order_by(BrandConfig.brand.asc())).all())
    return {
        "items": [
            {
                "brand": b.brand,
                "tone": b.tone,
                "allowed_actions": b.allowed_actions,
                "languages": b.languages,
                "ops_contact": b.ops_contact,
                "max_reminders": b.max_reminders,
            }
            for b in configs
        ]
    }


@router.put("/api/brands/{brand}")
def upsert_brand_config(
    brand: str,
    payload: BrandConfigIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    cfg = db.get(BrandConfig, brand)
    if not cfg:
        cfg = BrandConfig(brand=brand)
        db.add(cfg)
    cfg.tone = payload.tone
    cfg.allowed_actions = payload.allowed_actions
    cfg.languages = payload.languages
    cfg.ops_contact = payload.ops_contact
    cfg.max_reminders = payload.max_reminders
    cfg.updated_at = utcnow()
    db.commit()
    return {
        "brand": cfg.brand,
        "tone": cfg.tone,
        "allowed_actions": cfg.allowed_actions,
        "languages": cfg.languages,
        "ops_contact": cfg.ops_contact,
        "max_reminders": cfg.max_reminders,
    }


# --- WhatsApp-Style Customer Chat API ---


@router.post("/api/chat/demo")
async def create_demo_chat(
    request: Request,
    payload: DemoChatRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Spawn a fresh sandbox NDR and immediately open a WhatsApp-style chat for demos."""
    api_key = _active_api_key(request)
    tms: DelliveryTMSClient = request.app.state.tms
    try:
        ndr = await tms.create_sandbox_ndr(
            api_key,
            reason_code=payload.reason_code,
            language=payload.language,
            customer_name=payload.customer_name,
        )
    except TMSError as exc:
        raise HTTPException(status_code=502, detail=f"Failed to create sandbox NDR: {exc}") from exc

    # Ensure customer metadata is present if sandbox returns a minimal dict.
    if "customer" not in ndr:
        ndr["customer"] = {
            "name": payload.customer_name,
            "phone": None,
            "preferred_language": payload.language,
        }
    elif not ndr["customer"].get("preferred_language"):
        ndr["customer"]["preferred_language"] = payload.language

    conv, replies = start_conversation(db, ndr_data=ndr, eval_mode=False)
    return {"conversation_id": conv.id, "awb": conv.awb, "messages": [{"text": r} for r in replies]}


@router.get("/api/chat/{conversation_id}")
def get_customer_chat(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    msgs = list(
        db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conv.id,
                Message.sender.in_(["customer", "agent", "human_ops"]),
            )
            .order_by(Message.id.asc())
        ).all()
    )
    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "brand": conv.brand,
        "status": conv.status,
        "language": conv.language,
        "human_takeover": conv.human_takeover,
        "opted_out": conv.opted_out,
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "text": m.text,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


@router.post("/api/chat/{conversation_id}/messages")
async def send_customer_chat_message(
    request: Request,
    conversation_id: str,
    payload: TextMessageRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    api_key = _active_api_key(request, conv)
    replies = await handle_customer_message(
        db,
        conv,
        payload.text,
        tms=request.app.state.tms,
        llm=request.app.state.llm,
        settings=request.app.state.settings,
        api_key=api_key,
    )
    return {"status": conv.status, "messages": [{"text": r} for r in replies]}


# --- HTML UI Screens (M5 Ops Console + WhatsApp-Style Customer Chat) ---


@router.get("/", response_class=HTMLResponse)
def ops_console_page(request: Request):
    return TEMPLATES.TemplateResponse(request=request, name="ops.html", context={})


@router.get("/chat/{conversation_id}", response_class=HTMLResponse)
def customer_chat_page(
    conversation_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return TEMPLATES.TemplateResponse(
        request=request,
        name="chat.html",
        context={"conversation_id": conv.id, "awb": conv.awb, "brand": conv.brand},
    )
