"""Async client for ShipAway shipping label generation (https://shipaway.io/docs)."""

from __future__ import annotations

import base64
import logging
import time
from urllib.parse import urlparse

import aiohttp

from utils.logsafe import log_http

logger = logging.getLogger("zrbot.shipaway")

DEFAULT_BASE_URL = "https://shipaway.io"

CARRIERS: dict[str, dict] = {
    "usps": {"label": "USPS", "emoji": "\U0001f4ee", "prefix": "USPS ", "max_weight": 70, "country": False, "saturday": False},
    "ups": {"label": "UPS", "emoji": "\U0001f4e6", "prefix": "UPS ", "max_weight": 150, "country": True, "saturday": True},
    "fedex": {"label": "FedEx", "emoji": "\U0001f69a", "prefix": "FedEx ", "max_weight": 150, "country": True, "saturday": False},
    "canadapost": {"label": "Canada Post", "emoji": "\U0001f1e8\U0001f1e6", "prefix": "Canada Post ", "max_weight": 60, "country": False, "saturday": False},
}


class ShipAwayError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message

    @property
    def is_auth_error(self) -> bool:
        return self.status == 401

    @property
    def is_low_balance(self) -> bool:
        return "insufficient" in self.message.lower()


def format_service_speed(carrier: str, speed: str) -> str:
    prefix = CARRIERS[carrier]["prefix"]
    clean = speed.strip()
    return clean if clean.lower().startswith(prefix.lower()) else f"{prefix}{clean}"


def normalize_service_list(carrier: str, payload: dict) -> list[dict]:
    """Normalize /api/v1/{carrier}/list into [{carrier, country, name, service_speed, price_cents, max_weight}]."""
    raw = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return []
    out: list[dict] = []
    max_wt = CARRIERS[carrier]["max_weight"]
    # UPS (and potentially FedEx) nest by country code: {"US": {...}, "CA": {...}}
    if raw and all(k in ("US", "CA") and isinstance(v, dict) for k, v in raw.items()):
        for country, speeds in sorted(raw.items()):
            for name, price in speeds.items():
                if isinstance(price, (int, float)) and not isinstance(price, bool):
                    out.append({
                        "carrier": carrier,
                        "country": country,
                        "name": str(name),
                        "service_speed": format_service_speed(carrier, str(name)),
                        "price_cents": round(float(price) * 100),
                        "max_weight": max_wt,
                    })
    else:
        default_country = "CA" if carrier == "canadapost" else "US"
        for name, price in raw.items():
            if isinstance(price, (int, float)) and not isinstance(price, bool):
                out.append({
                    "carrier": carrier,
                    "country": default_country,
                    "name": str(name),
                    "service_speed": format_service_speed(carrier, str(name)),
                    "price_cents": round(float(price) * 100),
                    "max_weight": max_wt,
                })
    return out


def build_label_payload(
    carrier: str,
    api_key: str,
    service_speed: str,
    sender: dict,
    recipient: dict,
    package: dict,
    *,
    country: str = "US",
    saturday_delivery: bool = False,
) -> dict:
    if carrier not in CARRIERS:
        raise ValueError(f"Unsupported carrier: {carrier}")
    spec = CARRIERS[carrier]
    pkg = {
        "length": float(package["length"]),
        "width": float(package["width"]),
        "height": float(package["height"]),
        "weight": float(package["weight"]),
        "description": str(package.get("description") or "Merchandise")[:60],
        "references": [str(r)[:30] for r in (package.get("references") or []) if str(r).strip()][:3],
    }
    if spec["saturday"]:
        pkg["saturday_delivery"] = bool(saturday_delivery)
    body: dict = {
        "uuid": api_key,
        "service_speed": format_service_speed(carrier, service_speed),
        "sender": sender,
        "recipient": recipient,
        "package": pkg,
    }
    if spec["country"]:
        body["country"] = "CA" if str(country).upper() == "CA" else "US"
    return body


def decode_label_pdf(b64_pdf: str) -> bytes:
    if not b64_pdf or not isinstance(b64_pdf, str):
        raise ShipAwayError(0, "No label PDF was returned.")
    try:
        raw = base64.b64decode(b64_pdf, validate=False)
    except Exception as exc:
        raise ShipAwayError(0, "Label PDF could not be decoded.") from exc
    if not raw.startswith(b"%PDF") or len(raw) > 10_000_000:
        raise ShipAwayError(0, "Returned label data was not a valid PDF.")
    return raw


def _summarize_payload(payload):
    """Strip secrets, addresses, and huge base64 PDFs before logging."""
    if not isinstance(payload, dict):
        return payload
    out = {}
    for k, v in payload.items():
        if k in ("uuid", "label_pdf"):
            out[k] = "[REDACTED]"
        elif k == "data" and isinstance(v, dict):
            out[k] = {dk: ("[REDACTED_PDF]" if dk == "label_pdf" else dv) for dk, dv in v.items()}
        elif k in ("sender", "recipient"):
            out[k] = "[ADDRESS]"
        else:
            out[k] = v
    return out


class ShipAwayClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, timeout: float = 45.0):
        if base_url and urlparse(base_url).scheme != "https":
            raise ValueError("SHIPAWAY_API_BASE must be https://")
        self._key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    def __repr__(self) -> str:
        return f"ShipAwayClient(base={self.base_url!r}, configured={self.configured})"

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, *, body: dict | None = None) -> dict:
        if method == "POST" and not self._key:
            raise ShipAwayError(401, "SHIPAWAY_API_KEY is not configured.")
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        started = time.monotonic()
        try:
            session = await self._get_session()
            async with session.request(
                method, f"{self.base_url}{path}", json=body, headers=headers, allow_redirects=False
            ) as resp:
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = {"success": False, "message": (await resp.text())[:200]}
                log_http(
                    logger, "shipaway", method, path, resp.status, started,
                    body=_summarize_payload(body),
                    payload=_summarize_payload(payload),
                    orderish=path.endswith("/create"),
                )
                if resp.status >= 400 or (isinstance(payload, dict) and payload.get("success") is False):
                    msg = (payload or {}).get("message") if isinstance(payload, dict) else f"HTTP {resp.status}"
                    raise ShipAwayError(resp.status, str(msg or f"HTTP {resp.status}"))
                return payload if isinstance(payload, dict) else {}
        except ShipAwayError:
            raise
        except Exception as exc:
            log_http(logger, "shipaway", method, path, f"NETWORK {exc.__class__.__name__}", started)
            raise ShipAwayError(0, f"Network error: {exc.__class__.__name__}") from exc

    async def user_info(self) -> dict:
        data = await self._request("POST", "/api/v1/user/info", body={"uuid": self._key})
        info = data.get("data") or {}
        return {
            "username": str(info.get("username") or ""),
            "balance": float(info.get("balance") or 0.0),
            "total_orders": int(info.get("total_orders") or 0),
        }

    async def list_services(self, carrier: str) -> list[dict]:
        if carrier not in CARRIERS:
            raise ValueError(f"Unsupported carrier: {carrier}")
        # Never put the API key in a URL query string.
        data = await self._request("GET", f"/api/v1/{carrier}/list")
        return normalize_service_list(carrier, data)

    async def all_services(self) -> list[dict]:
        items: list[dict] = []
        for carrier in CARRIERS:
            try:
                items.extend(await self.list_services(carrier))
            except ShipAwayError as exc:
                logger.warning("Could not list %s services: %s", carrier, exc)
        return items

    async def create_label(
        self,
        carrier: str,
        service_speed: str,
        sender: dict,
        recipient: dict,
        package: dict,
        *,
        country: str = "US",
        saturday_delivery: bool = False,
    ) -> dict:
        body = build_label_payload(
            carrier, self._key, service_speed, sender, recipient, package,
            country=country, saturday_delivery=saturday_delivery,
        )
        data = await self._request("POST", f"/api/v1/{carrier}/create", body=body)
        res = data.get("data") or {}
        tracking = str(res.get("tracking") or "").strip()
        pdf_bytes = decode_label_pdf(res.get("label_pdf") or "")
        return {
            "order_id": str(data.get("order_id") or ""),
            "tracking": tracking,
            "pdf_bytes": pdf_bytes,
            "message": str(data.get("message") or "Label Generated"),
        }

    async def topup(self, amount: float) -> str:
        amt = float(amount)
        if amt < 15:
            raise ShipAwayError(400, "Minimum top-up is $15.00.")
        data = await self._request("POST", "/api/v1/user/topup", body={"uuid": self._key, "amount": amt})
        url = (data.get("data") or {}).get("payment_url") or ""
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ShipAwayError(0, "No valid payment URL returned.")
        return url
