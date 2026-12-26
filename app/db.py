from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.config import get_settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class BrandConfig(Base):
    __tablename__ = "brand_configs"

    brand: Mapped[str] = mapped_column(String(120), primary_key=True)
    tone: Mapped[str] = mapped_column(String(200), default="polite, clear, and concise")
    allowed_actions: Mapped[list[str]] = mapped_column(
        JSON,
        default=lambda: ["reattempt", "address_update", "prepaid", "rto"],
    )
    languages: Mapped[list[str]] = mapped_column(
        JSON,
        default=lambda: ["en", "hinglish", "hi", "ta"],
    )
    ops_contact: Mapped[str] = mapped_column(String(160), default="support@dellivery.in")
    max_reminders: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    ndr_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    brand: Mapped[str] = mapped_column(String(120), index=True, default="Dellivery")
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    language: Mapped[str] = mapped_column(String(16), default="en")

    # Local operational fields (masked/excluded before LLM calls and logs).
    customer_name: Mapped[str] = mapped_column(String(160), default="")
    customer_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    original_address: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    payment_mode: Mapped[str] = mapped_column(String(16), default="COD")
    cod_amount: Mapped[float] = mapped_column(Float, default=0.0)

    # Conversation lifecycle state.
    status: Mapped[str] = mapped_column(String(32), index=True, default="open")
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_action: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    human_takeover: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False)
    refusal_probed: Mapped[bool] = mapped_column(Boolean, default=False)

    # Eval hook session context (never returned in API responses or ops UI).
    eval_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    tms_api_key: Mapped[str | None] = mapped_column(String(256), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    sender: Mapped[str] = mapped_column(String(24))  # customer | agent | human_ops | system
    text: Mapped[str] = mapped_column(Text)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    safety_flags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TimelineEvent(Base):
    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True
    )
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    detail: Mapped[str] = mapped_column(Text)  # Always PII-masked before writing.
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WriteIntent(Base):
    __tablename__ = "write_intents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(32))  # reattempt | address | payment-mode | rto | opt-out
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")  # PENDING | CONFIRMED | RECONCILED | FAILED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


def _build_engine(database_url: str):
    is_sqlite = database_url.startswith("sqlite")
    is_file_sqlite = is_sqlite and ":memory:" not in database_url and database_url != "sqlite://"
    if is_file_sqlite:
        # Handle both relative (sqlite:///./app.db) and absolute (sqlite:////app/data/app.db) paths.
        raw_path = database_url.split("///", 1)[1] if "///" in database_url else ""
        if raw_path:
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    eng = create_engine(database_url, connect_args=connect_args, future=True)
    if is_file_sqlite:
        @event.listens_for(eng, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.close()
    return eng


engine = _build_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def init_db(target_engine=None) -> None:
    Base.metadata.create_all(bind=target_engine or engine)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def add_timeline_event(
    db: Session,
    *,
    awb: str,
    event_type: str,
    detail: str,
    conversation_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> TimelineEvent:
    event = TimelineEvent(
        awb=awb,
        conversation_id=conversation_id,
        event_type=event_type,
        detail=detail,
        meta=meta,
    )
    db.add(event)
    return event
