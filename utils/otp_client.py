"""Client for the oh-my-otp public API (https://dev.oh-my-otp.com)."""

from __future__ import annotations

import asyncio
import time
import logging
import re

import aiohttp

from utils.logsafe import log_http

logger = logging.getLogger("zrbot.otp")


def _summarize_otp(payload):
    """Purchase responses carry the coupon codes themselves: log how many and their track id, not the codes."""
    if isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
        out = {k: v for k, v in payload.items() if k != "accounts"}
        out["accounts"] = f"{len(payload['accounts'])} item(s)"
        return out
    return payload

DEFAULT_BASE_URL = "https://dev.oh-my-otp.com"
MAX_QTY_PER_REQUEST = 20
# Services sold per offer (CVS: $4 off, $5 off, ...). Everything else (e.g. Chevron) is one product, which the
# shop lists as offer "1" and buys without an ``offer`` field.
OFFER_SERVICES = {"cvs", "ikea"}
SINGLE_OFFER_KEY = "1"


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


# Field names that may hold an offer's available count when the API returns an
# object per offer (e.g. {"price": 0.2, "stock": 86, "bulk": null}).
_COUNT_KEYS = ("stock", "in_stock", "instock", "available", "count", "qty", "quantity", "amount", "total", "remaining")
_OFFER_KEYS = ("offer", "deal", "id", "name", "key", "product", "value")


def _norm_keys(d: dict) -> dict:
    return {re.sub(r"[\s-]+", "_", str(k).strip().lower()): v for k, v in d.items()}


def parse_count(value) -> int:
    """Turn whatever the API uses for a stock count into an int."""
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return max(int(value), 0)
    if isinstance(value, str):
        return max(int(float(value.strip() or 0)), 0)
    if isinstance(value, dict):
        lowered = _norm_keys(value)
        for key in _COUNT_KEYS:
            if key in lowered:
                return parse_count(lowered[key])
        numbers = [v for v in value.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(numbers) == 1:
            return max(int(numbers[0]), 0)
    if isinstance(value, list):
        return len(value)
    raise ValueError(f"unrecognised stock count: {value!r}"[:200])


def _offer_key(key) -> str:
    """'4', 4, 'cvs4', '$4', '$4 off' -> '4'; '50%', '50pct', 'cvs50pct' -> '50%'; IKEA string offers preserved."""
    raw = str(key).strip().lower()
    if raw in ("50%", "50pct", "cvs50pct", "50%off", "50_percent", "50 percent"):
        return "50%"
    if raw in ("20off", "ikea_20off"):
        return "20off"
    if raw in ("entree", "ikea_entree"):
        return "entree"
    m = re.search(r"\d+", raw)
    if not m:
        raise ValueError(f"unrecognised offer key: {key!r}")
    return m.group(0)


def parse_stock(data: dict, service: str) -> dict[str, int]:
    stock = data.get("stock", data.get("data"))
    if stock is None and isinstance(data.get(service), (dict, list)):
        stock = data[service]  # {"cvs": {...}} with no "stock" wrapper
    if isinstance(stock, dict) and isinstance(stock.get(service), (dict, list)):
        stock = stock[service]  # response nested under the service name
        if service == "chevron" and isinstance(stock, dict):
            return {day: parse_count(count) for day, count in sorted(stock.items())
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)}
    elif isinstance(stock, dict) and service in stock and service not in OFFER_SERVICES:
        return {SINGLE_OFFER_KEY: parse_count(stock[service])}   # {"chevron": 25939}: one product
    elif isinstance(stock, (int, float, str)) and not isinstance(stock, bool):
        return {SINGLE_OFFER_KEY: parse_count(stock)}
    if isinstance(stock, list):  # [{"offer": 4, "stock": 86}, ...]
        out: dict[str, int] = {}
        for row in stock:
            if not isinstance(row, dict):
                raise ValueError(f"unrecognised stock row: {row!r}"[:200])
            lowered = _norm_keys(row)
            key = next((lowered[k] for k in _OFFER_KEYS if k in lowered), None)
            out[_offer_key(key)] = parse_count(row)
        return out
    if not isinstance(stock, dict):
        raise ValueError("no stock object in response")
    return {_offer_key(k): parse_count(v) for k, v in stock.items()
            if str(k).lower() not in ("status", "service", "message")}


def parse_money_value(value, field: str) -> float:
    if isinstance(value, dict):
        lowered = _norm_keys(value)
        for key in (field, "balance", "amount", "value", "usd"):
            if key in lowered:
                return parse_money_value(lowered[key], field)
        raise ValueError(f"unrecognised {field}: {value!r}"[:200])
    if value is None or isinstance(value, bool):
        raise ValueError(f"missing {field}")
    return float(str(value).replace("$", "").replace(",", "").strip())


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
            started = time.monotonic()
            try:
                session = await self._get_session()
                async with session.post(url, json=body, headers=headers) as resp:
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = {"detail": (await resp.text())[:300]}
                    # Everything at oh-my-otp is a POST; only purchases matter in detail (stock/balance poll a lot).
                    log_http(logger, "otp", "POST", path, resp.status, started, body=body,
                             payload=_summarize_otp(payload), attempt=attempt, orderish=path.startswith("/purchase"))
                    if resp.status >= 400 or (isinstance(payload, dict) and payload.get("status") == "error"):
                        raise OTPError(resp.status, _error_message(payload), payload if isinstance(payload, dict) else None)
                    return payload if isinstance(payload, dict) else {"data": payload}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log_http(logger, "otp", "POST", path, f"NETWORK {exc.__class__.__name__}", started, body=body,
                         attempt=attempt)
                if attempt >= retries:
                    raise OTPError(0, f"network error: {exc.__class__.__name__}") from exc
                attempt += 1
                await asyncio.sleep(1.5 * attempt)

    async def balance(self) -> float:
        data = await self._post("/balance", retries=1)
        try:
            return parse_money_value(data.get("balance"), "balance")
        except (TypeError, ValueError) as exc:
            logger.error("Unexpected /balance response: %r", data)
            raise OTPError(0, f"unexpected balance format ({exc}): {str(data)[:300]}", data) from exc

    async def stock(self, service: str = "cvs") -> dict[str, int]:
        data = await self._post("/stock", {"service": service}, retries=1)
        try:
            return parse_stock(data, service)
        except (TypeError, ValueError) as exc:
            logger.error("Unexpected /stock response: %r", data)
            raise OTPError(0, f"unexpected stock format ({exc}): {str(data)[:300]}", data) from exc

    async def purchase(self, service: str, offer: str | int, qty: int, idempotency_key: str) -> dict:
        """Buy ``qty`` items. Retries network failures safely thanks to the idempotency key."""
        body = {"service": service, "qty": int(qty)}
        if service == "chevron" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(offer)):
            body["date"] = offer
        if service in OFFER_SERVICES:
            body["offer"] = str(offer) if str(offer) in ("50%", "20off", "entree") else int(offer)
        return await self._post("/purchase", body, {"Idempotency-Key": idempotency_key}, retries=2)
