"""Client for the oh-my-otp public API (https://dev.oh-my-otp.com)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger("zrbot.otp")

DEFAULT_BASE_URL = "https://dev.oh-my-otp.com"
MAX_QTY_PER_REQUEST = 20


class OTPError(Exception):
    """An error response (or network failure) from the oh-my-otp API."""

    def __init__(self, status: int, message: str, payload: dict | None = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.payload = payload or {}

    @property
    def is_low_balance(self) -> bool:
        return self.status == 402

    @property
    def is_out_of_stock(self) -> bool:
        return self.status == 409


def _error_message(payload) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail") or payload.get("message") or payload.get("reason")
        if isinstance(detail, list):
            return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
        if detail:
            return str(detail)
    return str(payload)[:300]


class OTPClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, timeout: float = 45.0):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _post(self, path: str, body: dict | None = None, extra_headers: dict | None = None,
                    retries: int = 0) -> dict:
        if not self.api_key:
            raise OTPError(0, "OTP_API_KEY is not configured")
        headers = {"x-api-key": self.api_key}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            try:
                session = await self._get_session()
                async with session.post(url, json=body, headers=headers) as resp:
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = {"detail": (await resp.text())[:300]}
                    if resp.status >= 400 or (isinstance(payload, dict) and payload.get("status") == "error"):
                        raise OTPError(resp.status, _error_message(payload), payload if isinstance(payload, dict) else None)
                    return payload if isinstance(payload, dict) else {"data": payload}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= retries:
                    raise OTPError(0, f"network error: {exc.__class__.__name__}") from exc
                attempt += 1
                await asyncio.sleep(1.5 * attempt)

    async def balance(self) -> float:
        data = await self._post("/balance", retries=1)
        return float(data.get("balance", 0))

    async def stock(self, service: str = "cvs") -> dict[str, int]:
        data = await self._post("/stock", {"service": service}, retries=1)
        stock = data.get("stock") or {}
        return {str(k): int(v or 0) for k, v in stock.items()}

    async def purchase(self, service: str, offer: str | int, qty: int, idempotency_key: str) -> dict:
        """Buy ``qty`` items. Retries network failures safely thanks to the idempotency key."""
        body = {"service": service, "offer": int(offer), "qty": int(qty)}
        return await self._post("/purchase", body, {"Idempotency-Key": idempotency_key}, retries=2)
