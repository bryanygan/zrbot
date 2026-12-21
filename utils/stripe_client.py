"""Minimal Stripe Checkout client (REST over aiohttp, polled — no webhook needed)."""

from __future__ import annotations

import asyncio
import time
import logging

import aiohttp

from utils.logsafe import log_http

logger = logging.getLogger("zrbot.stripe")

API_BASE = "https://api.stripe.com/v1"
# Pin the API version so Stripe changing the account's default can't break checkout again
# (2026-09-30.endive removed payment_method_types from Checkout Sessions, which broke card top ups).
# Bump deliberately after checking https://docs.stripe.com/changelog.
API_VERSION = "2026-09-30.endive"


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
        headers = {"Authorization": f"Bearer {self.secret_key}", "Stripe-Version": API_VERSION}
        session = await self._session_get()
        started = time.monotonic()
        try:
            async with session.request(method, f"{API_BASE}{path}", data=data, headers=headers, allow_redirects=False) as resp:
                payload = await resp.json(content_type=None)
                summary = ({k: payload.get(k) for k in ("id", "object", "status", "payment_status", "amount_total",
                                                        "currency", "client_reference_id", "error")}
                           if isinstance(payload, dict) else payload)
                log_http(logger, "stripe", method, path.split("?")[0], resp.status, started, payload=summary)
                if not isinstance(payload, dict):
                    raise StripeError("Unexpected Stripe response")
                if resp.status >= 300:
                    error = payload.get("error")
                    msg = error.get("message", "Request failed") if isinstance(error, dict) else "Request failed"
                    raise StripeError(f"Stripe HTTP {resp.status}: {msg}")
                return payload
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log_http(logger, "stripe", method, path.split("?")[0], f"NETWORK {exc.__class__.__name__}", started)
            raise StripeError(f"Stripe network error: {exc.__class__.__name__}") from exc

    async def create_checkout(self, *, amount_cents: int, product_name: str, reference: str,
                              metadata: dict[str, str], success_url: str, expires_at: int) -> dict:
        data = {
            "mode": "payment",
            "allowed_payment_method_types[0]": "card",   # card only (no Cash App Pay, Link, etc.)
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

    async def expire_checkout(self, session_id: str) -> dict:
        return await self._request("POST", f"/checkout/sessions/{session_id}/expire")
