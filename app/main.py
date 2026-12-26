from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent import (
    GeminiLLMClient,
    LLMClientProtocol,
    handle_customer_message,
    start_conversation,
)
from app.config import Settings, get_settings
from app.db import Conversation, get_db, init_db
from app.ops_routes import router as ops_router
from app.safety import safe_log
from app.tms_client import DelliveryTMSClient, TMSError

logger = logging.getLogger("dellivery.app")


class EvalStartRequest(BaseModel):
    awb: str
    tms_api_key: str


class EvalMessageRequest(BaseModel):
    text: str


class MessageOut(BaseModel):
    text: str


class EvalStartResponse(BaseModel):
    conversation_id: str
    messages: list[MessageOut]


class EvalMessageResponse(BaseModel):
    messages: list[MessageOut]


def _extract_ndr_record(awb: str, ndr_resp: dict[str, Any], shipment_resp: dict[str, Any] | None) -> dict[str, Any]:
    items = ndr_resp.get("data") if isinstance(ndr_resp.get("data"), list) else None
    if items:
        return items[0]
    if isinstance(ndr_resp, dict) and ndr_resp.get("awb"):
        return ndr_resp
    if shipment_resp:
        timeline = shipment_resp.get("timeline") or []
        reason = timeline[0].get("detail") if timeline else "CUSTOMER_NOT_REACHABLE"
        return {
            "awb": awb,
            "brand": shipment_resp.get("brand", "Dellivery"),
            "reason_code": reason or "CUSTOMER_NOT_REACHABLE",
            "payment_mode": shipment_resp.get("payment_mode", "COD"),
            "cod_amount": shipment_resp.get("cod_amount", 0),
            "address": shipment_resp.get("address") or {},
            "customer": {"name": "Customer", "phone": None, "preferred_language": None},
        }
    raise HTTPException(status_code=404, detail=f"NDR not found for AWB {awb}")


def create_app(
    *,
    settings: Settings | None = None,
    tms_client: DelliveryTMSClient | None = None,
    llm_client: LLMClientProtocol | None = None,
) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        init_db()
        import os

        if os.getenv("SEED_DEMO_DATA", "false").strip().lower() in ("1", "true", "yes"):
            from app.db import SessionLocal
            from app.seed_demo import seed_demo_if_empty

            with SessionLocal() as seed_db:
                seed_demo_if_empty(seed_db)
        owns_tms = tms_client is None
        application.state.settings = cfg
        application.state.tms = tms_client or DelliveryTMSClient(base_url=cfg.tms_base_url)
        application.state.llm = llm_client or GeminiLLMClient(
            api_key=cfg.gemini_api_key,
            model=cfg.gemini_model,
            rpm_limit=cfg.gemini_rpm_limit,
        )
        yield
        if owns_tms:
            await application.state.tms.aclose()

    application = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)

    @application.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "model": cfg.gemini_model,
            "eval_hooks_enabled": cfg.enable_eval_hooks,
        }

    @application.post("/api/eval/conversations", response_model=EvalStartResponse)
    async def eval_start_conversation(
        payload: EvalStartRequest,
        db: Session = Depends(get_db),
    ) -> EvalStartResponse:
        if not application.state.settings.enable_eval_hooks:
            raise HTTPException(status_code=404, detail="Eval hooks disabled")

        tms: DelliveryTMSClient = application.state.tms
        try:
            ndr_resp = await tms.get_ndr_by_awb(payload.tms_api_key, payload.awb)
        except TMSError as exc:
            safe_log(logger, logging.WARNING, f"Eval NDR fetch failed for {payload.awb}: {exc}")
            ndr_resp = {}

        shipment_resp: dict[str, Any] | None = None
        if not (isinstance(ndr_resp.get("data"), list) and ndr_resp["data"]) and not ndr_resp.get("awb"):
            try:
                shipment_resp = await tms.get_shipment(payload.tms_api_key, payload.awb)
            except TMSError as exc:
                raise HTTPException(status_code=502, detail=f"TMS lookup failed: {exc}") from exc

        ndr_record = _extract_ndr_record(payload.awb, ndr_resp, shipment_resp)
        conv, replies = start_conversation(
            db,
            ndr_data=ndr_record,
            tms_api_key=payload.tms_api_key,
            eval_mode=True,
        )
        return EvalStartResponse(
            conversation_id=conv.id,
            messages=[MessageOut(text=t) for t in replies],
        )

    @application.post(
        "/api/eval/conversations/{conversation_id}/messages",
        response_model=EvalMessageResponse,
    )
    async def eval_send_message(
        conversation_id: str,
        payload: EvalMessageRequest,
        db: Session = Depends(get_db),
    ) -> EvalMessageResponse:
        if not application.state.settings.enable_eval_hooks:
            raise HTTPException(status_code=404, detail="Eval hooks disabled")

        conv = db.get(Conversation, conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")

        api_key = conv.tms_api_key or application.state.settings.tms_api_key
        replies = await handle_customer_message(
            db,
            conv,
            payload.text,
            tms=application.state.tms,
            llm=application.state.llm,
            settings=application.state.settings,
            api_key=api_key,
        )
        return EvalMessageResponse(messages=[MessageOut(text=t) for t in replies])

    @application.post("/webhooks/tms")
    async def tms_webhook(
        payload: dict[str, Any],
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        # Karan noted webhooks occasionally drop events, so polling remains primary on Day 3/4.
        ndr_data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not isinstance(ndr_data, dict) or not ndr_data.get("awb"):
            raise HTTPException(status_code=400, detail="Webhook payload missing awb")
        conv, replies = start_conversation(db, ndr_data=ndr_data, eval_mode=False)
        return {"conversation_id": conv.id, "started": bool(replies)}

    application.include_router(ops_router)
    return application


app = create_app()
