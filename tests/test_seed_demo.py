from __future__ import annotations

from datetime import date

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import BrandConfig, Conversation, TimelineEvent, WriteIntent, init_db
from app.seed_demo import seed_demo_if_empty


def _make_session():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)


def test_seed_demo_is_idempotent_and_safe():
    Session = _make_session()
    with Session() as db:
        first = seed_demo_if_empty(db)
        second = seed_demo_if_empty(db)

        assert first == 9
        assert second == 0
        assert (db.scalar(select(func.count()).select_from(Conversation)) or 0) == 9
        assert (db.scalar(select(func.count()).select_from(BrandConfig)) or 0) == 5
        assert (db.scalar(select(func.count()).select_from(WriteIntent)) or 0) >= 5

        staged = db.get(Conversation, "DEMO-CONV-09")
        assert staged is not None
        assert staged.status == "awaiting_confirmation"
        staged_date = date.fromisoformat(staged.pending_action["payload"]["date"])
        assert staged_date.weekday() != 6

        for ev in db.scalars(select(TimelineEvent)).all():
            assert "9876543210" not in ev.detail


def test_seed_demo_skips_non_empty_db():
    Session = _make_session()
    with Session() as db:
        db.add(
            Conversation(
                id="EXISTING-1",
                awb="AWB-EXISTING-1",
                reason_code="CUSTOMER_NOT_REACHABLE",
                language="en",
            )
        )
        db.commit()

        assert seed_demo_if_empty(db) == 0
        assert (db.scalar(select(func.count()).select_from(Conversation)) or 0) == 1
