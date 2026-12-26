from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from collections import deque
from datetime import date as Date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")
Slot = Literal["morning", "afternoon", "evening"]
DEFAULT_BASE_URL = "https://em6eedf3kv.ap-south-1.awsapprunner.com"


class TMSError(Exception):
    def __init__(self, message: str, status_code: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def make_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{awb}:{action}:{canonical}".encode("utf-8")).hexdigest()[:24]
    return f"{awb}-{action}-{digest}"


def valid_reattempt_dates(now_utc: datetime | None = None) -> list[Date]:
    """Return allowed IST dates: today through today + 3 days, excluding Sunday."""
    current = now_utc.astimezone(IST).date() if now_utc else datetime.now(IST).date()
    return [
        d for offset in range(4)
        if (d := current + timedelta(days=offset)).weekday() != 6
    ]


def validate_reattempt_date(target_date: str | Date, now_utc: datetime | None = None) -> str:
    parsed = Date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
    allowed = valid_reattempt_dates(now_utc)
    if parsed not in allowed:
        allowed_str = ", ".join(d.isoformat() for d in allowed)
        raise ValueError(
            f"Invalid re-attempt date {parsed.isoformat()}. Allowed IST dates (non-Sunday): {allowed_str}"
        )
    return parsed.isoformat()


class _PerKeyRateLimiter:
    """Sliding-window limiter keeping outbound traffic below the 30 req/min server cap."""

    def __init__(self, max_requests: int = 28, window_seconds: float = 60.0):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def acquire(self, key: str) -> None:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hits = self._hits.setdefault(key, deque())
            while True:
                now = time.monotonic()
                while hits and (now - hits[0]) >= self.window_seconds:
                    hits.popleft()
                if len(hits) < self.max_requests:
                    hits.append(now)
                    return
                wait_for = self.window_seconds - (now - hits[0]) + 0.05
                await asyncio.sleep(max(wait_for, 0.05))


class DelliveryTMSClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 12.0,
        max_retries: int = 4,
        base_backoff: float = 0.6,
        max_requests_per_min: int = 28,
        cb_failure_threshold: int = 4,
        cb_recovery_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.cb_failure_threshold = max(cb_failure_threshold, 1)
        self.cb_recovery_seconds = max(cb_recovery_seconds, 1.0)
        self._write_failures = 0
        self._circuit_open_until = 0.0
        self._limiter = _PerKeyRateLimiter(max_requests=max_requests_per_min, window_seconds=60.0)
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> DelliveryTMSClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _parse_retry_after(self, header_value: str | None, attempt: int) -> float:
        if header_value:
            try:
                return min(max(float(header_value.strip()), 0.05), 65.0)
            except ValueError:
                pass
        return self._backoff_delay(attempt)

    def circuit_status(self) -> dict[str, Any]:
        remaining = max(self._circuit_open_until - time.monotonic(), 0.0)
        return {
            "open": remaining > 0.0,
            "consecutive_failures": self._write_failures,
            "threshold": self.cb_failure_threshold,
            "retry_in_seconds": round(remaining, 1),
        }

    def reset_circuit_breaker(self) -> None:
        self._write_failures = 0
        self._circuit_open_until = 0.0

    def _record_write_success(self) -> None:
        self._write_failures = 0
        self._circuit_open_until = 0.0

    def _record_write_outage(self) -> None:
        self._write_failures += 1
        if self._write_failures >= self.cb_failure_threshold:
            self._circuit_open_until = time.monotonic() + self.cb_recovery_seconds

    def _backoff_delay(self, attempt: int) -> float:
        return min(self.base_backoff * (2 ** attempt) + random.uniform(0.01, 0.08), 20.0)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        api_key: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        is_shipment_write = method.upper() == "POST" and path.startswith("/v1/shipments/")
        if is_shipment_write:
            remaining = self._circuit_open_until - time.monotonic()
            if remaining > 0.0:
                raise TMSError(
                    f"TMS write circuit breaker open (retry in {remaining:.0f}s)",
                    status_code=503,
                    body="circuit_open",
                )

        rate_key = api_key or "__anonymous__"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._limiter.acquire(rate_key)
            try:
                resp = await self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt == self.max_retries:
                    if is_shipment_write:
                        self._record_write_outage()
                    raise TMSError(
                        f"TMS transport error after {self.max_retries + 1} attempts: {exc}"
                    ) from exc
                await asyncio.sleep(self._backoff_delay(attempt))
                continue

            if resp.status_code == 429:
                if attempt == self.max_retries:
                    raise TMSError("TMS rate limit exceeded (429)", 429, resp.text)
                await asyncio.sleep(self._parse_retry_after(resp.headers.get("Retry-After"), attempt))
                continue

            if 500 <= resp.status_code < 600:
                if attempt == self.max_retries:
                    if is_shipment_write:
                        self._record_write_outage()
                    raise TMSError(f"TMS server error ({resp.status_code})", resp.status_code, resp.text)
                await asyncio.sleep(self._backoff_delay(attempt))
                continue

            if resp.status_code >= 400:
                raise TMSError(f"TMS client error ({resp.status_code})", resp.status_code, resp.text)

            if is_shipment_write:
                self._record_write_success()
            if not resp.content:
                return {}
            return resp.json()

        raise TMSError(f"TMS request failed unexpectedly: {last_exc}")

    # --- Sandbox / Admin ---

    async def create_tenant(self, name: str) -> dict[str, Any]:
        return await self._request("POST", "/v1/sandbox/tenants", json_body={"name": name})

    async def create_sandbox_ndr(
        self,
        api_key: str,
        reason_code: str,
        language: str,
        customer_name: str,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/sandbox/ndr",
            api_key=api_key,
            json_body={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name,
            },
        )

    # --- Reads ---

    async def list_ndr_events(
        self,
        api_key: str,
        status: Literal["open", "closed"] = "open",
        per_page: int = 50,
        max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        """Walk pages until `next_page` is null/None (or `max_pages` is reached)."""
        all_items: list[dict[str, Any]] = []
        page: int | str | None = 1
        seen_pages: set[int | str] = set()

        while page is not None and page not in seen_pages:
            if max_pages is not None and len(seen_pages) >= max_pages:
                break
            seen_pages.add(page)
            data = await self._request(
                "GET",
                "/v1/ndr",
                api_key=api_key,
                params={"status": status, "page": page, "per_page": per_page},
            )
            page_items = None
            for key in ("items", "data", "ndrs", "results", "events"):
                if isinstance(data.get(key), list):
                    page_items = data[key]
                    break
            if page_items is None:
                raise TMSError(f"Unexpected /v1/ndr response shape: keys={list(data.keys())}")
            all_items.extend(page_items)
            page = data.get("next_page")

        return all_items

    async def get_ndr_by_awb(self, api_key: str, awb: str) -> dict[str, Any]:
        return await self._request("GET", "/v1/ndr", api_key=api_key, params={"awb": awb})

    async def get_shipment(self, api_key: str, awb: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/shipments/{awb}", api_key=api_key)

    async def check_pincode(self, api_key: str, pincode: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/pincodes/{pincode}", api_key=api_key)

    # --- Idempotent Writes ---

    async def schedule_reattempt(
        self,
        api_key: str,
        awb: str,
        target_date: str | Date,
        slot: Slot,
        note: str = "",
        idempotency_key: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        if slot not in ("morning", "afternoon", "evening"):
            raise ValueError(f"Invalid slot: {slot}. Must be morning|afternoon|evening.")
        iso_date = validate_reattempt_date(target_date, now_utc=now_utc)
        body = {"date": iso_date, "slot": slot, "note": note}
        # Hash only date+slot by default so minor note wording changes don't double-book.
        key = idempotency_key or make_idempotency_key(
            awb, "reattempt", {"date": iso_date, "slot": slot}
        )
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/reattempt",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )

    async def update_address(
        self,
        api_key: str,
        awb: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        key = idempotency_key or make_idempotency_key(awb, "address", body)
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/address",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )

    async def switch_to_prepaid(
        self,
        api_key: str,
        awb: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = {"mode": "prepaid"}
        key = idempotency_key or make_idempotency_key(awb, "payment-mode", body)
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/payment-mode",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )

    async def confirm_rto(
        self,
        api_key: str,
        awb: str,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = {"reason": reason}
        key = idempotency_key or make_idempotency_key(awb, "rto", body)
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/rto",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )

    async def opt_out(
        self,
        api_key: str,
        awb: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        key = idempotency_key or make_idempotency_key(awb, "opt-out", body)
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/opt-out",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )

    async def register_webhook(
        self,
        api_key: str,
        url: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = {"url": url}
        key = idempotency_key or make_idempotency_key("tenant", "webhook", body)
        return await self._request(
            "POST",
            "/v1/webhooks",
            api_key=api_key,
            json_body=body,
            idempotency_key=key,
        )
