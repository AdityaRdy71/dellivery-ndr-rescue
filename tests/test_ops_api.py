from __future__ import annotations

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent import AgentDecision, LLMResult
from app.config import Settings
from app.db import get_db, init_db
from app.main import create_app
from app.tms_client import DelliveryTMSClient


class StubLLM:
    async def decide(self, system_prompt: str, user_prompt: str) -> LLMResult:
        return LLMResult(
            decision=AgentDecision(
                intent="prepaid",
                language="en",
                reply_text="Confirm switching to prepaid?",
            ),
            prompt_tokens=150,
            completion_tokens=50,
        )


def _setup_app():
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

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "ndr_id": "NDR_1",
                            "awb": "DLV_OPS_1",
                            "brand": "Wakefit",
                            "reason_code": "COD_NOT_READY",
                            "payment_mode": "COD",
                            "cod_amount": 599,
                            "customer": {"name": "Neha", "phone": "9811223344", "preferred_language": "en"},
                            "address": {"line1": "12 Park St", "city": "Delhi", "pincode": "110001"},
                        },
                        {
                            "ndr_id": "NDR_2",
                            "awb": "DLV_OPS_2",
                            "brand": "Plum",
                            "reason_code": "CUSTOMER_NOT_REACHABLE",
                            "payment_mode": "COD",
                            "cod_amount": 399,
                            "customer": {"name": "Arjun", "phone": "9822334455", "preferred_language": "en"},
                            "address": {"line1": "44 Main Rd", "city": "Mumbai", "pincode": "400001"},
                        },
                    ],
                    "next_page": 2,
                },
            )
        if req.url.path == "/v1/shipments/DLV_OPS_1/payment-mode":
            return httpx.Response(200, json={"payment_mode": "PREPAID"})
        return httpx.Response(404)

    settings = Settings(tms_api_key="dev-key", gemini_api_key="dummy")
    tms = DelliveryTMSClient(base_backoff=0.001, transport=httpx.MockTransport(handler))
    app = create_app(settings=settings, tms_client=tms, llm_client=StubLLM())
    app.dependency_overrides[get_db] = override_get_db
    return app


def test_sync_takeover_reminder_metrics_and_brand_config():
    app = _setup_app()
    with TestClient(app) as client:
        # 1. Poll sync (capped at max_pages=1)
        sync = client.post("/api/ops/sync?max_pages=1&limit=10")
        assert sync.status_code == 200
        assert sync.json()["started"] == 2

        # Second sync dedupes existing open conversations
        sync2 = client.post("/api/ops/sync?max_pages=1&limit=10")
        assert sync2.json()["started"] == 0
        assert sync2.json()["skipped_existing"] == 2

        # 2. List & verify phone masking + brand filter
        wakefit_list = client.get("/api/ops/conversations?brand=Wakefit").json()["items"]
        assert len(wakefit_list) == 1
        assert wakefit_list[0]["customer_phone_masked"] == "******3344"
        assert "tms_api_key" not in wakefit_list[0]
        c1 = wakefit_list[0]["id"]

        plum_list = client.get("/api/ops/conversations?brand=Plum").json()["items"]
        c2 = plum_list[0]["id"]

        # 3. Resolve c1 via customer chat -> prepaid
        r1 = client.post(f"/api/chat/{c1}/messages", json={"text": "Can I pay online instead?"})
        assert r1.status_code == 200
        r2 = client.post(f"/api/chat/{c1}/messages", json={"text": "Yes, correct"})
        assert "prepaid" in r2.json()["messages"][0]["text"].lower()

        # 4. One reminder -> then escalate on c2
        rem1 = client.post(f"/api/ops/conversations/{c2}/remind").json()
        assert rem1["reminder_sent"] is True
        assert rem1["message"] is not None
        rem2 = client.post(f"/api/ops/conversations/{c2}/remind").json()
        assert rem2["status"] == "escalated"
        assert rem2["message"] is None

        # 5. Human takeover pauses AI replies + manual ops reply works
        tk = client.post(f"/api/ops/conversations/{c2}/takeover", json={"enabled": True})
        assert tk.json()["human_takeover"] is True
        silent = client.post(f"/api/chat/{c2}/messages", json={"text": "Hello anyone there?"})
        assert silent.json()["messages"] == []
        ops_msg = client.post(f"/api/ops/conversations/{c2}/reply", json={"text": "Hi Arjun, Fatima from Dellivery here."})
        assert ops_msg.status_code == 200
        assert ops_msg.json()["sender"] == "human_ops"

        # 6. Metrics reflect 2 contacted, 1 rescued (50%), 1 escalated, under ₹10 target
        metrics = client.get("/api/ops/metrics").json()
        assert metrics["contacted"] == 2
        assert metrics["rescued"] == 1
        assert metrics["rescued_pct"] == 50.0
        assert metrics["escalated"] == 1
        assert metrics["under_10_inr_target"] is True

        # 7. G2 Brand Config upsert & fetch
        put_cfg = client.put(
            "/api/brands/Wakefit",
            json={
                "tone": "warm and concise",
                "allowed_actions": ["reattempt", "address_update"],
                "languages": ["en", "hinglish"],
                "ops_contact": "wakefit-ops@dellivery.in",
                "max_reminders": 1,
            },
        )
        assert put_cfg.status_code == 200
        brands = client.get("/api/brands").json()["items"]
        assert brands[0]["brand"] == "Wakefit"
        assert brands[0]["allowed_actions"] == ["reattempt", "address_update"]


def test_html_ui_pages_render():
    app = _setup_app()
    with TestClient(app) as client:
        ops_page = client.get("/")
        assert ops_page.status_code == 200
        assert "Dellivery NDR Rescue" in ops_page.text

        # Missing chat returns 404
        assert client.get("/chat/does-not-exist").status_code == 404

        # Sync one NDR and render its WhatsApp customer chat
        client.post("/api/ops/sync?max_pages=1&limit=1")
        cid = client.get("/api/ops/conversations").json()["items"][0]["id"]
        chat_page = client.get(f"/chat/{cid}")
        assert chat_page.status_code == 200
        assert cid in chat_page.text
