"""Minimal Stripe Checkout client (REST over aiohttp, polled — no webhook needed)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger("zrbot.stripe")

API_BASE = "https://api.stripe.com/v1"


class StripeError(Exception):
    pass


class StripeClient:
    def __init__(self, secret_key: str, timeout: float = 30.0):
        self.secret_key = secret_key
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    @property
    def configured(self) -> bool:
        return bool(self.secret_key)

    async def _session_get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, data: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.secret_key}"}
        session = await self._session_get()
        try:
            async with session.request(method, f"{API_BASE}{path}", data=data, headers=headers) as resp:
                payload = await resp.json(content_type=None)
                if resp.status >= 400:
                    msg = (payload.get("error") or {}).get("message", str(payload)) if isinstance(payload, dict) else str(payload)
                    raise StripeError(f"Stripe HTTP {resp.status}: {msg}")
                return payload
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise StripeError(f"Stripe network error: {exc.__class__.__name__}") from exc

    async def create_checkout(self, *, amount_cents: int, product_name: str, reference: str,
                              metadata: dict[str, str], success_url: str, expires_at: int) -> dict:
        data = {
            "mode": "payment",
            "payment_method_types[0]": "card",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": str(amount_cents),
            "line_items[0][price_data][product_data][name]": product_name,
            "client_reference_id": reference,
            "success_url": success_url,
            "expires_at": str(expires_at),
        }
        for key, value in metadata.items():
            data[f"metadata[{key}]"] = str(value)
            data[f"payment_intent_data[metadata][{key}]"] = str(value)
        return await self._request("POST", "/checkout/sessions", data)

    async def get_checkout(self, session_id: str) -> dict:
        return await self._request("GET", f"/checkout/sessions/{session_id}")

    async def expire_checkout(self, session_id: str) -> None:
        try:
            await self._request("POST", f"/checkout/sessions/{session_id}/expire")
        except StripeError as exc:  # already completed/expired
            logger.info("Could not expire checkout %s: %s", session_id, exc)
