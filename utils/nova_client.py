"""Client for the Nova Labs API (https://novalabs.solutions/docs, served from api.novalabs.solutions/v1).

Wrapped here: the pickup restaurants (one path prefix each) and Black Rock Coffee. Every order works the same way:

    POST {prefix}/orders {cart_code}  -> preparing -> review (priced, nothing charged)
    POST {prefix}/orders/{id}/confirm -> placing   -> placed | failed

Starting carries an ``Idempotency-Key`` and confirming is idempotent on Nova's side, so both are safe to retry
after a network error: a retry never places an order twice.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlparse

import aiohttp

from utils.woolix_client import scrub

from utils.logsafe import log_http

logger = logging.getLogger("zrbot.nova")

DEFAULT_BASE_URL = "https://api.novalabs.solutions/v1"
MAX_WAIT = 110                       # longest ?wait= the API accepts
WORKING = ("preparing", "placing")
FINAL = ("placed", "failed", "cancelled", "expired")
STATUSES = ("preparing", "review", "placing") + FINAL
# Failures where the store may have taken the order anyway: never refund these blindly.
UNCLEAR_CODES = {"placement_unknown", "placement_unconfirmed"}

# Shop service key -> Nova path prefix and display details. "kind" is "pickup" (priced as a % of the food total)
# or "drink" (Black Rock: one drink, flat fee, so a flat price). The restaurants Woolix also sells (see
# utils.shop_db.SWITCHABLE) can be moved between the two suppliers in /shopadmin -> Services -> Suppliers.
SERVICES: dict[str, dict] = {
    "fiveguys": {"prefix": "/fg", "name": "Five Guys", "emoji": "\U0001f354", "kind": "pickup",
                 "description": "Burgers, fries and shakes for pickup or delivery."},
    "carlsjr": {"prefix": "/cj", "name": "Carl's Jr.", "emoji": "\u2b50", "kind": "pickup",
                "description": "Burgers, combos and sides for pickup or delivery."},
    "hardees": {"prefix": "/hd", "name": "Hardee's", "emoji": "\U0001f953", "kind": "pickup",
                "description": "Burgers, chicken and breakfast for pickup or delivery."},
    "smoothieking": {"prefix": "/sk", "name": "Smoothie King", "emoji": "\U0001f964", "kind": "pickup",
                     "description": "Smoothies and bowls for pickup or delivery."},
    "redrobin": {"prefix": "/rr", "name": "Red Robin", "emoji": "\U0001f35f", "kind": "pickup",
                 "description": "Burgers and sides for pickup or delivery."},
    "coldstone": {"prefix": "/cs", "name": "Cold Stone", "emoji": "\U0001f366", "kind": "pickup",
                  "description": "Ice cream creations, shakes and cakes for pickup."},
    "wingstop": {"prefix": "/ws", "name": "Wingstop", "emoji": "\U0001f357", "kind": "pickup",
                 "description": "Wings, tenders and sides for pickup or delivery."},
    "canes": {"prefix": "/cn", "name": "Raising Cane's", "emoji": "\U0001f414", "kind": "pickup",
              "description": "Chicken fingers, Box Combos and sides for pickup."},
    "blackrock": {"prefix": "/br", "name": "Black Rock Coffee", "emoji": "\u2615", "kind": "drink",
                  "description": "One Black Rock Coffee Bar drink, any size and options, for pickup."},
    "tropicalsmoothie": {"prefix": "/ts", "name": "Tropical Smoothie Cafe", "emoji": "\U0001f964", "kind": "pickup",
                         "description": "Smoothies, wraps and bowls for pickup."},
    "dbros_nova": {"prefix": "/db", "name": "Dutch Bros 2", "emoji": "\u2615", "kind": "drink",
                   "description": "One Dutch Bros drink, any size and options, for pickup.",
                   "price_cents": 110, "cost_cents": 50},
    "nbc_nova": {"prefix": "/nbc", "name": "Nothing Bundt Cakes 2", "emoji": "\U0001f9c1", "kind": "item",
                 "description": "One Individual Bundtlet for pickup.",
                 "label": "Bundtlet", "price_cents": 185, "cost_cents": 100},
    "pilot": {"prefix": "/pfj", "name": "Pilot Flying J", "emoji": "\u26fd", "kind": "pickup",
              "description": "Snacks, drinks, hot food and essentials for pickup."},
    "peets": {"prefix": "/pc", "name": "Peet's Coffee", "emoji": "\u2615", "kind": "pickup",
              "description": "Coffee, tea, drinks and pastries for pickup or delivery."},
    "mendocino": {"prefix": "/mf", "name": "Mendocino Farms", "emoji": "\U0001f957", "kind": "pickup",
                  "description": "Chef-crafted sandwiches and salads for pickup."},
    "chilis": {"prefix": "/ch", "name": "Chili's", "emoji": "\U0001f336\ufe0f", "kind": "pickup",
               "description": "Burgers, fajitas, ribs and sides for pickup."},
    "dennys": {"prefix": "/dn", "name": "Denny's", "emoji": "\U0001f95e", "kind": "pickup",
               "description": "Breakfast, burgers, melts and comfort food for pickup."},
}

CART_CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")


class NovaError(Exception):
    """A request Nova refused straight away (HTTP error) or a network failure (status 0)."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = scrub(code or "error", 60)
        self.message = scrub(message or "Nova Labs returned an error.", 300)
        super().__init__(f"HTTP {status} {self.code}: {self.message}")

    @property
    def is_network(self) -> bool:
        return self.status == 0 or self.status >= 500

    @property
    def refused(self) -> bool:
        """Nova turned the request down outright (nothing was placed), as opposed to a hiccup worth retrying."""
        return 400 <= self.status < 500 and self.code not in ("rate_limited", "invalid_state", "too_many_open_orders")

    @property
    def is_auth(self) -> bool:
        return self.status in (401, 403) or self.code in ("plan_required", "plan_no_api")


def service_spec(key: str) -> dict:
    try:
        return SERVICES[key]
    except KeyError:
        raise NovaError(0, "unknown_service", f"unknown Nova service {key!r}") from None


def normalize_cart_code(raw: str) -> str | None:
    code = re.sub(r"\s+", "", raw or "").upper()
    m = re.search(r"/track/([A-Za-z0-9]+)/?$", raw or "")   # someone pasted a track link
    if m:
        code = m.group(1).upper()
    return code if CART_CODE_RE.match(code) else None


def to_cents(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return round(float(value) * 100)
    except (TypeError, ValueError):
        return None


def _https(url) -> str | None:
    return url if isinstance(url, str) and urlparse(url).scheme == "https" and len(url) < 500 else None


def _items(rows) -> list[dict]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        opts = [scrub(o.get("name", ""), 60) for o in r.get("options") or [] if isinstance(o, dict) and o.get("name")]
        out.append({"name": scrub(r.get("name") or "Item", 100),
                    "quantity": int(r["quantity"]) if isinstance(r.get("quantity"), int) else 1,
                    "options": opts[:8]})
    return out[:25]


def _loggable(payload):
    """What of a Nova response goes in a log line: orders only as sanitize_order sees them (no customer details),
    errors and balances as they are. Anything else is reduced to its keys."""
    if not isinstance(payload, dict):
        return payload
    if "status" in payload and ("id" in payload or "review" in payload or "order" in payload):
        return sanitize_order(payload)
    if "error" in payload or set(payload) <= {"balance", "balance_cents", "currency", "ok"}:
        return payload
    if isinstance(payload.get("orders"), list):
        return {"orders": [sanitize_order(o) for o in payload["orders"][:20]]}
    return {"keys": sorted(payload)[:30]}


def sanitize_order(o: dict) -> dict:
    """Only the fields the bot uses, scrubbed. Customer email, cards and accounts never come through."""
    if not isinstance(o, dict):
        return {"status": "unknown", "error": {"code": "bad_response", "message": "Unexpected response from Nova Labs."}}
    status = o.get("status") if o.get("status") in STATUSES else "unknown"
    clean: dict = {"id": scrub(o.get("id", ""), 80), "status": status, "step": scrub(o.get("step") or "", 40)}
    rv = o.get("review")
    if isinstance(rv, dict):
        cust = rv.get("customer") if isinstance(rv.get("customer"), dict) else {}
        store = rv.get("store")
        addr = rv.get("delivery_address") or {}
        if isinstance(addr, dict):
            addr = ", ".join(str(addr[k]) for k in ("street", "unit", "city", "state", "zip", "postal_code") if addr.get(k))
        clean["review"] = {
            "delivery": str(rv.get("fulfillment", "")).lower() == "delivery" or bool(addr),
            "address": scrub(str(addr), 300),
            "delivery_fee": to_cents(rv.get("delivery_fee", 0)),
            "tip": to_cents(rv.get("tip", 0)),
            "subtotal": to_cents(rv.get("subtotal")),
            "expires_at": o.get("expires_at"),
            "store": scrub(store.get("name") if isinstance(store, dict) else store or "", 120),
            "items": _items(rv.get("items")),
            "total_cents": to_cents(rv.get("total")),
            "fee_cents": to_cents(rv.get("nova_fee")),
            "pickup_name": scrub(" ".join(x for x in (cust.get("first_name"), cust.get("last_name")) if x), 80),
        }
    od = o.get("order")
    if isinstance(od, dict):
        dlv = od.get("delivery") if isinstance(od.get("delivery"), dict) else {}
        clean["order"] = {
            "delivery": str(od.get("fulfillment", "")).lower() == "delivery" or bool(dlv),
            "store": scrub(od.get("store") or "", 120),
            "items": _items(od.get("items")),
            "reference": scrub(od.get("reference") or "", 60),
            "ready": scrub(od.get("ready_time_text") or (f"in about {od['ready_in_minutes']} min"
                                                         if isinstance(od.get("ready_in_minutes"), int) else ""), 60),
            "pickup_name": scrub(od.get("pickup_name") or "", 80),
            "total_cents": to_cents(od.get("total")),
            "fee_cents": to_cents(od.get("nova_fee")),
            "track_url": _https(od.get("track_url") or dlv.get("map_url") or dlv.get("manage_url")) or "",
            "map_url": _https(dlv.get("map_url")) or "",
            "manage_url": _https(dlv.get("manage_url")) or "",
            "progress": scrub(str(od.get("progress") or ""), 60),
        }
    err = o.get("error")
    if isinstance(err, dict):
        clean["error"] = {"code": scrub(err.get("code") or "error", 60), "message": scrub(err.get("message") or "", 300)}
    elif status in ("failed", "unknown"):
        clean["error"] = {"code": "failed", "message": "Nova Labs couldn't place this order."}
    return clean


class NovaClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL):
        if base_url and urlparse(base_url).scheme != "https":
            raise ValueError("NOVA_API_BASE must be https://")
        self._key = api_key
        self.base_url = base_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

    def __repr__(self) -> str:   # never leak the key
        return f"NovaClient(base={self.base_url!r}, configured={self.configured})"

    @property
    def configured(self) -> bool:
        return bool(self._key)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, *, body: dict | None = None, params: dict | None = None,
                       idempotency_key: str | None = None, retries: int = 0, wait: int = 0) -> dict:
        if not self._key:
            raise NovaError(401, "unauthorized", "NOVA_API is not configured")
        headers = {"X-API-Key": self._key, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        params = dict(params or {})
        if wait:
            params["wait"] = str(min(int(wait), MAX_WAIT))
        timeout = aiohttp.ClientTimeout(total=min(int(wait), MAX_WAIT) + 25)
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                session = await self._get_session()
                async with session.request(method, self.base_url + path, json=body, params=params or None,
                                           headers=headers, timeout=timeout, allow_redirects=False) as resp:
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = None
                    log_http(logger, "nova", method, path, resp.status, started, params=params or None, body=body,
                             payload=_loggable(payload), attempt=attempt)
                    if resp.status == 429 and attempt < retries:
                        attempt += 1
                        await asyncio.sleep(min(float(resp.headers.get("Retry-After") or 2), 10))
                        continue
                    if resp.status >= 400 or not isinstance(payload, dict):
                        err = (payload or {}).get("error") if isinstance(payload, dict) else None
                        err = err if isinstance(err, dict) else {}
                        raise NovaError(resp.status, err.get("code") or f"http_{resp.status}",
                                        err.get("message") or f"Nova Labs returned HTTP {resp.status}.")
                    return payload
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log_http(logger, "nova", method, path, f"NETWORK {exc.__class__.__name__}", started,
                         params=params or None, body=body, attempt=attempt)
                if attempt >= retries:
                    raise NovaError(0, "network", f"network error: {exc.__class__.__name__}") from exc
                attempt += 1
                await asyncio.sleep(1.5 * attempt)

    # ── orders (start and confirm are idempotent, so they're retried on network errors) ──

    async def start_order(self, service: str, cart_code: str, idempotency_key: str, wait: int = 60, tip: int = 0) -> dict:
        spec = service_spec(service)
        data = await self._request("POST", f"{spec['prefix']}/orders", body={"cart_code": cart_code, **({"tip": tip / 100} if tip else {})},
                                   idempotency_key=idempotency_key, retries=2, wait=wait)
        return sanitize_order(data)

    async def get_order(self, service: str, order_id: str, wait: int = 0) -> dict:
        spec = service_spec(service)
        return sanitize_order(await self._request("GET", f"{spec['prefix']}/orders/{order_id}", retries=2, wait=wait))

    async def confirm(self, service: str, order_id: str, wait: int = 25) -> dict:
        spec = service_spec(service)
        return sanitize_order(await self._request("POST", f"{spec['prefix']}/orders/{order_id}/confirm",
                                                  retries=2, wait=wait))

    async def cancel(self, service: str, order_id: str) -> None:
        spec = service_spec(service)
        await self._request("DELETE", f"{spec['prefix']}/orders/{order_id}", retries=1)

    async def settle(self, service: str, order: dict, timeout: float) -> dict:
        """Keep waiting while the order is preparing/placing, up to ``timeout`` seconds."""
        deadline = time.monotonic() + timeout
        while order.get("status") in WORKING:
            left = int(deadline - time.monotonic())
            if left < 5:
                break
            try:
                order = await self.get_order(service, order["id"], wait=min(left, 100))
            except NovaError as exc:
                if exc.status == 404:
                    raise
                logger.warning("Nova poll failed for %s/%s: %s", service, order.get("id"), exc)
                await asyncio.sleep(3)
        return order

    async def balance_cents(self) -> int:
        data = await self._request("GET", "/balance", params={"limit": "0"}, retries=1)
        self.max_subtotal = to_cents((data.get("food") or {}).get("max_subtotal"))
        cents = to_cents(data.get("available", data.get("balance")))
        if cents is None:
            raise NovaError(0, "bad_response", "unexpected /balance response")
        return cents
