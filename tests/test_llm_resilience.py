from __future__ import annotations

import json

import pytest

from app.agent import GeminiLLMClient, _extract_retry_delay_seconds


class _FakeAPIError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def test_extract_retry_delay_parses_google_formats():
    e1 = _FakeAPIError(429, "Quota exceeded. Please retry in 23.1165s.")
    e2 = _FakeAPIError(429, "{'retryDelay': '15s'}")
    e3 = _FakeAPIError(503, "UNAVAILABLE")
    assert _extract_retry_delay_seconds(e1) == pytest.approx(23.6165, rel=1e-3)
    assert _extract_retry_delay_seconds(e2) == pytest.approx(15.5, rel=1e-3)
    assert _extract_retry_delay_seconds(e3) is None


@pytest.mark.asyncio
async def test_gemini_retries_on_503_and_429_then_succeeds():
    llm = GeminiLLMClient(api_key="", model="test-model", rpm_limit=0, max_retries=3, base_backoff=0.01)
    attempts = 0

    def fake_call(system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _FakeAPIError(503, "503 UNAVAILABLE")
        if attempts == 2:
            raise _FakeAPIError(429, "429 RESOURCE_EXHAUSTED. Please retry in 0.02s.")
        payload = json.dumps({"intent": "redirect", "language": "en", "reply_text": "Back to delivery."})
        return payload, 100, 20

    llm._call_sync = fake_call  # type: ignore[method-assign]
    res = await llm.decide("sys", "user")

    assert attempts == 3
    assert res.decision.intent == "redirect"
    assert res.prompt_tokens == 100


@pytest.mark.asyncio
async def test_gemini_does_not_retry_permanent_401():
    llm = GeminiLLMClient(api_key="", model="test-model", rpm_limit=0, max_retries=3, base_backoff=0.01)
    attempts = 0

    def fake_call(system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        nonlocal attempts
        attempts += 1
        raise _FakeAPIError(401, "UNAUTHENTICATED")

    llm._call_sync = fake_call  # type: ignore[method-assign]
    with pytest.raises(_FakeAPIError):
        await llm.decide("sys", "user")

    assert attempts == 1


@pytest.mark.asyncio
async def test_gemini_does_not_retry_daily_quota_429():
    llm = GeminiLLMClient(api_key="", model="test-model", rpm_limit=0, max_retries=3, base_backoff=0.01)
    attempts = 0

    def fake_call(system_prompt: str, user_prompt: str) -> tuple[str, int, int]:
        nonlocal attempts
        attempts += 1
        raise _FakeAPIError(
            429,
            "429 RESOURCE_EXHAUSTED. quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier. Please retry in 80591s.",
        )

    llm._call_sync = fake_call  # type: ignore[method-assign]
    with pytest.raises(_FakeAPIError):
        await llm.decide("sys", "user")

    assert attempts == 1
