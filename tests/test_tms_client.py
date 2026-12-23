from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from app.tms_client import (
    DelliveryTMSClient,
    valid_reattempt_dates,
    validate_reattempt_date,
)


def test_valid_reattempt_dates_excludes_sunday():
    # Saturday Dec 26, 2026 06:00 UTC == 11:30 IST
    now_sat = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    dates = [d.isoformat() for d in valid_reattempt_dates(now_sat)]
    assert dates == ["2026-12-26", "2026-12-28", "2026-12-29"]

    with pytest.raises(ValueError):
        validate_reattempt_date("2026-12-27", now_utc=now_sat)  # Sunday
    with pytest.raises(ValueError):
        validate_reattempt_date("2026-12-30", now_utc=now_sat)  # +4 days


@pytest.mark.asyncio
async def test_retries_on_500_and_429():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(500, json={"error": "boom"})
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "0.05"}, json={"error": "slow down"})
        return httpx.Response(200, json={"awb": "DLV1", "status": "open"})

    async with DelliveryTMSClient(base_backoff=0.01, transport=httpx.MockTransport(handler)) as client:
        data = await client.get_shipment("test-key", "DLV1")

    assert data["awb"] == "DLV1"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_pagination_walks_until_next_page_null():
    seen_pages = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        seen_pages.append(page)
        if page == "1":
            return httpx.Response(200, json={"items": [{"ndr_id": "N1"}], "next_page": 2})
        return httpx.Response(200, json={"items": [{"ndr_id": "N2"}], "next_page": None})

    async with DelliveryTMSClient(transport=httpx.MockTransport(handler)) as client:
        events = await client.list_ndr_events("test-key", status="open", per_page=50)

    assert seen_pages == ["1", "2"]
    assert [e["ndr_id"] for e in events] == ["N1", "N2"]


@pytest.mark.asyncio
async def test_lost_response_reuses_idempotency_key_no_double_booking():
    applied_keys: dict[str, int] = {}
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        key = request.headers["Idempotency-Key"]
        applied_keys[key] = applied_keys.get(key, 0) + 1
        # Simulate TMS executing the write on attempt 1, then dropping the response.
        if attempts == 1:
            raise httpx.ReadTimeout("connection dropped after server commit")
        return httpx.Response(200, json={"ok": True, "deduped": True})

    now_wed = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)
    async with DelliveryTMSClient(base_backoff=0.01, transport=httpx.MockTransport(handler)) as client:
        res = await client.schedule_reattempt(
            "test-key",
            "DLV99",
            "2026-12-24",
            "morning",
            note="Customer requested morning",
            now_utc=now_wed,
        )

    assert res["ok"] is True
    assert attempts == 2
    assert len(applied_keys) == 1  # Same Idempotency-Key sent on both attempts
