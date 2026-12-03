"""Client for the Woolix Order API (https://woolixdoc.com, served from https://woolix.net).

Wrapped here: the free "welcome reward" services (Taco Bell, Dutch Bros, Insomnia Cookies,
Bojangles, Ellianos), KFC's rewards catalog, and the card-backed birthday gifts (Panda Express,
Burger King). Each one has the same lifecycle:

    find stores -> pick an item (and a pickup time) -> POST order (202 + job_id)
    -> poll the job until it is ``confirmed`` / ``dry_run`` / ``failed``

``submit: false`` is a free dry run; ``submit: true`` places a real order and
spends Woolix credits. A real order is **never** retried automatically, because
the API has no idempotency key and a retry could place (and bill) it twice.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlparse
from typing import Awaitable, Callable

import aiohttp

logger = logging.getLogger("zrbot.woolix")

DEFAULT_BASE_URL = "https://woolix.net"

FINAL_STATUSES = ("confirmed", "dry_run", "failed")

# kind -> how the service's endpoints differ.
#   taco   : zip -> store -> one of three fixed items, no pickup time
#   dbros  : zip -> store -> drink category -> drink, no pickup time
#   simple : zip -> store -> /options?store -> /slots?zip pickup time
#   kfc    : zip -> store -> /rewards?store_number (items priced in 4 credit tiers), carry-out, no pickup time
SERVICES: dict[str, dict] = {
    "taco": {"prefix": "/taco/api/v1", "kind": "taco", "name": "Taco Bell", "emoji": "\U0001f32e",
             "description": "A free welcome-reward taco, ready for pickup."},
    "dbros": {"prefix": "/dbros/api/v1", "kind": "dbros", "name": "Dutch Bros", "emoji": "☕",
              "description": "A free welcome Medium drink, ready for pickup.",
              "price_cents": 110},  # failed real attempts cost 1 credit here (0 elsewhere)
    "insomnia": {"prefix": "/insomnia/api/v1", "kind": "simple", "name": "Insomnia Cookies", "emoji": "\U0001f36a",
                 "description": "A free Classic Cookie, ready for pickup."},
    "boj": {"prefix": "/boj/api/v1", "kind": "simple", "name": "Bojangles", "emoji": "\U0001f357",
            "description": "A free Bo's Chicken Sandwich, ready for pickup."},
    "ellianos": {"prefix": "/ellianos/api/v1", "kind": "simple", "name": "Ellianos", "emoji": "\U0001f964",
                 "description": "A free welcome drink (up to $8), ready for pickup."},
    # Birthday gifts: the supplier needs a real card on every order, so these stay unavailable
    # until WOOLIX_CARD_* is configured. The card is the owner's (customers never enter one).
    # Offers carry their own price tiers (cost = credits x $0.23125, plus Panda's paid extra).
    "panda": {"prefix": "/panda/api/v1", "kind": "simple", "name": "Panda Express", "emoji": "\U0001f961",
              "description": "A free entree, appetizer or base plus a small extra, ready for pickup.",
              "store_slots": True, "extras": True, "card": True,
              "offers": {"1": {"label": "Gift + extra", "price_cents": 599, "cost_cents": 340}}},
    # KFC rewards catalog: 18 items in four credit tiers (2 / 4 / 8 / 12 credits), one price tier each.
    # Offer keys are the credit cost, so they sort cheapest first. Starts disabled like the rest.
    "kfc": {"prefix": "/kfc/api/v1", "kind": "kfc", "name": "KFC", "emoji": "\U0001f414",
            "description": "A free KFC rewards item, from a side or drink up to a Big Box meal, for carry-out.",
            "offers": {"2": {"label": "Small item", "price_cents": 100, "cost_cents": 46},
                       "4": {"label": "Regular item", "price_cents": 185, "cost_cents": 93},
                       "8": {"label": "Combo", "price_cents": 350, "cost_cents": 185},
                       "12": {"label": "Big combo", "price_cents": 525, "cost_cents": 278}}},
    "bk": {"prefix": "/bk/api/v1", "kind": "simple", "name": "Burger King", "emoji": "\U0001f354",
           "description": "A free sandwich, burger or soft serve, ready for pickup.",
           "store_slots": True, "card": True,
           "offers": {"burger": {"label": "Burger / sandwich", "price_cents": 275, "cost_cents": 139},
                      "ss": {"label": "Soft serve", "price_cents": 185, "cost_cents": 93}}},
}

# Panda: paid extras above this price are hidden (the extra is charged to the owner's card).
MAX_EXTRA_CENTS = 250


# KFC reward key (1-18, fixed by the API docs) -> credit tier, used when /rewards doesn't say.
KFC_TIER_BY_KEY = {**{str(k): "12" for k in range(1, 5)}, **{str(k): "8" for k in range(5, 9)},
                   **{str(k): "4" for k in range(9, 15)}, **{str(k): "2" for k in range(15, 19)}}
KFC_TIERS = ("2", "4", "8", "12")


def offer_key(service: str, item_id: str) -> str:
    """Which price tier an item belongs to: Burger King (soft serve 4 credits, burgers 6) and KFC (credit tiers)."""
    if service == "bk":
        return "ss" if item_id == "ss" else "burger"
    if service == "kfc":
        return KFC_TIER_BY_KEY.get(str(item_id), "12")   # unknown key: charge the top tier, never undercharge
    return "1"

# $185 / 800 credits = $0.23125 per credit, so a 2-credit order costs 46 cents.
CREDIT_COST_CENTS_PER_ORDER = 46
DEFAULT_PRICE_CENTS = 100

# Taco Bell welcome-reward items (fixed by the API docs; not every store carries all of them).
TACO_ITEMS = [
    {"id": "22167", "name": "Beefy 5-Layer Burrito"},
    {"id": "22110", "name": "Seasoned Beef Soft Taco"},
    {"id": "23471", "name": "Cantina Chicken Crispy Taco"},
]

ZIP_RE = re.compile(r"^\d{5}$")

# Supplier text (errors, receipts) is untrusted and ends up in logs, SQLite and Discord messages. A card number
# must never travel that path even if a supplier echoes the request back, so anything card-shaped is redacted.
_CARD_RUN = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_CVV = re.compile(r"(?i)\b(cvv2?|cvc2?|security code)\b(\s*[:=]?\s*)\d{3,4}")
_SENSITIVE_KEY = re.compile(r"card|cvv|cvc|pan\b|secret|token|auth|api_?key", re.I)


def scrub(text, limit: int = 300) -> str:
    """Redact card-like digit runs and CVVs, then truncate."""
    t = _CARD_RUN.sub("[redacted]", str(text))
    t = _CVV.sub(r"\1\2[redacted]", t)
    return t[:limit]


class WoolixError(Exception):
    """An error response (or network failure) from the Woolix API."""

    def __init__(self, status: int, message: str, code: str | None = None, payload: dict | None = None):
        message = scrub(message)
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.code = scrub(code, 60) if code else None
        self.payload = {}   # the raw response body is deliberately not kept: it could echo request fields

    @property
    def is_ambiguous(self) -> bool:
        """The request may have been processed: a network failure, or a server-side error."""
        return self.status == 0 or self.status >= 500

    @property
    def is_network(self) -> bool:
        return self.status == 0

    @property
    def is_auth(self) -> bool:
        return self.status in (401, 403)

    @property
    def is_low_credits(self) -> bool:
        return self.status == 402

    @property
    def is_rate_limited(self) -> bool:
        return self.status == 429


def service_spec(service: str) -> dict:
    try:
        return SERVICES[service]
    except KeyError:
        raise WoolixError(0, f"unknown Woolix service {service!r}") from None


def _as_list(data: dict, key: str) -> list:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, list) else []


def _miles(row: dict) -> str:
    miles = row.get("miles")
    return f"{miles:g} mi" if isinstance(miles, (int, float)) else ""


def normalize_stores(service: str, data: dict) -> list[dict]:
    """-> [{"id", "label", "detail", "vendor_id"?}] nearest first."""
    kind = service_spec(service)["kind"]
    out = []
    for row in _as_list(data, "stores"):
        if not isinstance(row, dict):
            continue
        if kind == "taco":
            sid = row.get("store_number")
            label = row.get("address") or f"Store {sid}"
            detail = _miles(row)
        elif kind == "dbros":
            if row.get("can_pickup") is False:   # drive-thru-only stores need vehicle fields
                continue
            sid = row.get("vendor_id")
            label = row.get("name") or f"Store {sid}"
            detail = " · ".join(x for x in (_miles(row), ", ".join(x for x in (row.get("city"), row.get("state")) if x)) if x)
        elif kind == "kfc":
            if row.get("accepting_online_orders") is False:
                continue
            occasions = row.get("occasions")
            if isinstance(occasions, list) and occasions and "CARRYOUT" not in occasions:
                continue
            sid = row.get("id")
            label = row.get("name") or f"Store {sid}"
            dist = row.get("distance")
            where = ", ".join(str(x) for x in (row.get("addr"), row.get("city"), row.get("state")) if x)
            detail = " · ".join(x for x in ((f"{dist:g} mi" if isinstance(dist, (int, float)) else ""), where) if x)
        else:
            sid = row.get("id")
            label = row.get("name") or f"Store {sid}"
            detail = " · ".join(x for x in (_miles(row), row.get("address") or "") if x)
        if sid in (None, ""):
            continue
        entry = {"id": str(sid), "label": str(label), "detail": detail}
        out.append(entry)
    return out


def normalize_options(data: dict) -> list[dict]:
    return [{"id": str(r["id"]), "name": str(r.get("name") or r["id"])}
            for r in _as_list(data, "options") if isinstance(r, dict) and r.get("id") not in (None, "")]


def _price_cents(value) -> int | None:
    m = re.search(r"(\d+(?:\.\d+)?)", str(value or ""))
    return round(float(m.group(1)) * 100) if m else None


def normalize_extras(data: dict, max_cents: int = MAX_EXTRA_CENTS) -> list[dict]:
    """Panda paid extras, cheapest first, dropping anything pricier than ``max_cents``."""
    out = []
    for r in _as_list(data, "extras"):
        if not isinstance(r, dict) or r.get("id") in (None, ""):
            continue
        cents = _price_cents(r.get("price"))
        if cents is None or cents > max_cents:
            continue
        out.append({"id": str(r["id"]), "name": str(r.get("name") or r["id"]), "price_cents": cents})
    return sorted(out, key=lambda e: e["price_cents"])


def normalize_kfc_rewards(data: dict) -> list[dict]:
    """KFC catalog -> [{"id": reward key, "name", "tier"}]. The tier comes from the documented key ranges, and an
    item whose reported credit cost disagrees is dropped rather than sold at the wrong price."""
    out = []
    for r in _as_list(data, "rewards"):
        if not isinstance(r, dict) or r.get("key") in (None, ""):
            continue
        key = str(r["key"])
        tier = KFC_TIER_BY_KEY.get(key)
        if tier is None:
            continue
        credits = r.get("credits")
        if isinstance(credits, int) and not isinstance(credits, bool) and str(credits) != tier:
            logger.warning("KFC reward %s reports %s credits, expected %s: skipped", key, credits, tier)
            continue
        out.append({"id": key, "name": str(r.get("title") or f"Reward {key}")[:100], "tier": tier})
    return sorted(out, key=lambda i: (int(i["tier"]), int(i["id"])))


def normalize_slots(data: dict) -> list[dict]:
    return [{"at": str(r["at"]), "label": str(r.get("label") or r["at"])}
            for r in _as_list(data, "slots") if isinstance(r, dict) and r.get("at")]


def build_order_body(service: str, sel: dict, *, submit: bool, owner_id: str = "",
                     first_name: str = "", last_name: str = "", card: dict | None = None) -> dict:
    """Request body for POST {prefix}/orders from a customer's selections."""
    kind = service_spec(service)["kind"]
    if kind == "taco":
        body = {"zip": sel["zip"], "store": sel["store"], "occasion": "pick up", "sku": sel["item_id"]}
    elif kind == "kfc":
        body = {"store_number": str(sel["store"]), "reward_key": str(sel["item_id"]), "occasion": "CARRYOUT"}
    elif kind == "dbros":
        body = {"vendor_id": str(sel["store"]), "product_id": int(sel["product_id"]), "name": sel["item_name"]}
        if sel.get("option_id"):
            body["option_id"] = sel["option_id"]
    else:
        body = {"zip": sel["zip"], "store": sel["store"], "flavor": sel["item_id"]}
        if sel.get("slot_at"):
            body["pickup_time"] = sel["slot_at"]
        if sel.get("extra_id"):
            body["extra"] = sel["extra_id"]
    body["submit"] = bool(submit)
    if first_name and last_name:  # the API wants both or neither
        body["first_name"] = first_name
        body["last_name"] = last_name
    if owner_id:
        body["owner_id"] = str(owner_id)
    if card and submit and SERVICES[service].get("card"):
        body["card"] = dict(card)
    return body


class WoolixClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, owner_id: str = "", timeout: float = 30.0,
                 card: dict | None = None):
        self.api_key = api_key
        # Payment card for Panda / Burger King. Only ever sent in the body of a real order; never logged or stored.
        self._card = dict(card) if card and all(card.get(k) for k in ("number", "month", "year", "cvv", "zip")) else None
        self.base_url = base_url.rstrip("/")
        url = urlparse(self.base_url)
        # Card data is sent in request bodies: only ever over HTTPS (plain HTTP just for a local test server).
        self._insecure = not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")))
        if self._insecure:
            logger.error("WOOLIX_API_BASE must be an https:// URL; the Woolix integration is disabled")
        self.owner_id = str(owner_id or "")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key) and not self._insecure

    @property
    def has_card(self) -> bool:
        return self._card is not None

    def __repr__(self) -> str:   # never leak the key or card into logs
        return (f"<WoolixClient base={self.base_url} key={'set' if self.api_key else 'missing'} "
                f"card={'set' if self._card else 'missing'}>")

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       body: dict | None = None, retries: int = 0) -> dict:
        if not self.configured:
            raise WoolixError(0, "Woolix is not configured (WOOLIX_API_KEY missing, or the base URL is not https)")
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            try:
                session = await self._get_session()
                # Never follow redirects: a 307/308 would resend the request body (the card) to wherever it points.
                async with session.request(method, url, params=params, json=body, headers=headers,
                                           allow_redirects=False) as resp:
                    if 300 <= resp.status < 400:
                        raise WoolixError(resp.status, "unexpected redirect from the Woolix API")
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = {"error": (await resp.text())[:300]}
                    if resp.status >= 400:
                        err = payload if isinstance(payload, dict) else {}
                        raise WoolixError(resp.status, str(err.get("error") or err.get("message") or payload)[:300],
                                          err.get("code"), err)
                    return payload if isinstance(payload, dict) else {"data": payload}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= retries:
                    raise WoolixError(0, f"network error: {exc.__class__.__name__}") from exc
                attempt += 1
                await asyncio.sleep(1.5 * attempt)

    # ── lookups (safe to retry) ─────────────────────────────────────────

    async def stores(self, service: str, zip_code: str) -> list[dict]:
        spec = service_spec(service)
        data = await self._request("GET", f"{spec['prefix']}/stores", params={"zip": zip_code}, retries=1)
        return normalize_stores(service, data)

    async def categories(self, vendor_id: str) -> list[dict]:
        """Dutch Bros only: reward-eligible drink categories for a store."""
        data = await self._request("GET", f"{SERVICES['dbros']['prefix']}/categories",
                                   params={"vendor_id": vendor_id}, retries=1)
        return [{"id": str(r["id"]), "name": str(r.get("name") or r["id"]), "count": int(r.get("count") or 0)}
                for r in _as_list(data, "categories") if isinstance(r, dict) and r.get("id") not in (None, "")]

    async def products(self, vendor_id: str, category_id: str) -> list[dict]:
        """Dutch Bros only: reward-size drinks in a category."""
        data = await self._request("GET", f"{SERVICES['dbros']['prefix']}/products",
                                   params={"vendor_id": vendor_id, "category_id": category_id}, retries=1)
        return [{"id": str(r["id"]), "name": str(r.get("name") or r["id"]), "option_id": r.get("option_id") or ""}
                for r in _as_list(data, "products") if isinstance(r, dict) and r.get("id") not in (None, "")]

    async def kfc_rewards(self, store: str) -> list[dict]:
        """KFC items available at this store right now."""
        data = await self._request("GET", f"{SERVICES['kfc']['prefix']}/rewards",
                                   params={"store_number": store}, retries=1)
        return normalize_kfc_rewards(data)

    async def menu(self, service: str, store: str) -> dict:
        """-> {"options": [{id, name}], "extras": [{id, name, price_cents}]} (extras only for Panda)."""
        spec = service_spec(service)
        if spec["kind"] != "simple":
            raise WoolixError(0, f"{service} has no /options endpoint")
        data = await self._request("GET", f"{spec['prefix']}/options", params={"store": store}, retries=1)
        return {"options": normalize_options(data), "extras": normalize_extras(data)}

    async def options(self, service: str, store: str) -> list[dict]:
        return (await self.menu(service, store))["options"]

    async def slots(self, service: str, zip_code: str, store: str = "") -> list[dict]:
        spec = service_spec(service)
        if spec["kind"] != "simple":
            raise WoolixError(0, f"{service} has no /slots endpoint")
        params = {"store": store, "zip": zip_code} if spec.get("store_slots") else {"zip": zip_code}
        data = await self._request("GET", f"{spec['prefix']}/slots", params=params, retries=1)
        return normalize_slots(data)

    # ── orders ──────────────────────────────────────────────────────────

    async def place_order(self, service: str, sel: dict, *, submit: bool, first_name: str = "",
                          last_name: str = "", card: dict | None = None) -> str:
        """Queue an order and return its job_id. Never retried (see module docstring).

        ``card`` (a single-use card from the pool) wins over the fallback card the client was built with.
        """
        spec = service_spec(service)
        card = card or self._card
        if submit and spec.get("card") and not card:
            raise WoolixError(400, "no payment card available for this service")
        body = build_order_body(service, sel, submit=submit, owner_id=self.owner_id,
                                first_name=first_name, last_name=last_name, card=card)
        data = await self._request("POST", f"{spec['prefix']}/orders", body=body, retries=0)
        job_id = data.get("job_id")
        if not job_id:
            raise WoolixError(0, "no job_id in the order response")
        return str(job_id)

    async def get_order(self, service: str, job_id: str) -> dict:
        spec = service_spec(service)
        return sanitize_snapshot(await self._request("GET", f"{spec['prefix']}/orders/{job_id}", retries=2))

    async def wait_for_order(self, service: str, job_id: str, *, timeout: float = 240.0, interval: float = 4.0,
                             on_step: Callable[[str], Awaitable[None]] | None = None) -> dict:
        """Poll until the job is final or ``timeout`` passes. Transient errors are tolerated.

        Returns the last snapshot; check ``snap["status"] in FINAL_STATUSES``. If the job
        id is unknown (404) the error is raised: the order doesn't exist.
        """
        deadline = time.monotonic() + timeout
        snap: dict = {"job_id": job_id, "status": "queued"}
        last_step = None
        while True:
            try:
                snap = await self.get_order(service, job_id)
            except WoolixError as exc:
                if exc.status == 404:
                    raise
                logger.warning("Woolix poll failed for %s/%s: %s", service, job_id, exc)
            if snap.get("status") in FINAL_STATUSES:
                return snap
            step = snap.get("step")
            if on_step and step and step != last_step:
                last_step = step
                try:
                    await on_step(str(step))
                except Exception:
                    logger.debug("on_step callback failed", exc_info=True)
            if time.monotonic() + interval > deadline:
                return snap
            await asyncio.sleep(interval)


# ── receipts ────────────────────────────────────────────────────────────

_KNOWN_RECEIPT_KEYS = {
    "pickup_number", "order_id", "order_code", "name", "customer_name", "ready_at", "ready_time", "store_number",
    "store_name", "vendor_name", "address", "items", "total", "reward_label", "email", "password",
}
_DROPPED_RECEIPT_KEYS = {"credit_used", "credit_remaining", "vendor_id", "occasion", "olo_id"}   # internals
_STATUSES = {"queued", "running", "confirmed", "dry_run", "failed"}


def sanitize_receipt(receipt) -> dict:
    """Keep only plain, short, scrubbed values. Known keys always pass; unknown keys pass only if harmless."""
    if not isinstance(receipt, dict):
        return {}
    out: dict = {}
    for key, value in receipt.items():
        key = str(key)
        if key in _DROPPED_RECEIPT_KEYS or _SENSITIVE_KEY.search(key):
            continue
        known = key in _KNOWN_RECEIPT_KEYS
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, str):
            if known or len(value) <= 120:
                out[key] = scrub(value, 300)
        elif isinstance(value, list) and known:
            out[key] = [scrub(v, 200) for v in value[:20] if isinstance(v, (str, int, float))]
    return out


def sanitize_snapshot(snap: dict) -> dict:
    """The order snapshot as the rest of the bot sees it: known fields only, nothing card-shaped."""
    status = snap.get("status")
    clean = {"job_id": scrub(snap.get("job_id", ""), 80), "status": status if status in _STATUSES else "running"}
    if snap.get("step"):
        clean["step"] = scrub(snap["step"], 120)
    if snap.get("error"):
        clean["error"] = scrub(snap["error"], 300)
    if snap.get("receipt"):
        clean["receipt"] = sanitize_receipt(snap["receipt"])
    return clean



_RECEIPT_LABELS = [
    ("pickup_number", "Pickup number"), ("order_id", "Pickup number"), ("order_code", "Order code"),
    ("name", "Name"), ("customer_name", "Name"),
    ("ready_at", "Ready"), ("ready_time", "Ready"), ("store_number", "Store"), ("vendor_name", "Store"),
    ("store_name", "Store"), ("email", "Account email"), ("password", "Account password"),
    ("address", "Address"), ("items", "Items"), ("total", "Total"), ("reward_label", "Reward"),
]
# Internal billing fields that customers don't need to see.
_RECEIPT_HIDDEN = {"credit_remaining", "credit_used", "vendor_id", "occasion"}


def receipt_fields(receipt: dict) -> list[tuple[str, str]]:
    """Friendly (label, value) pairs for a receipt, tolerant of unknown shapes (some services don't document theirs)."""
    if not isinstance(receipt, dict):
        return []
    fields: list[tuple[str, str]] = []
    seen_labels: set[str] = set()
    used: set[str] = set()

    def add(label: str, value) -> None:
        if value in (None, "", [], {}):
            return
        if isinstance(value, (list, tuple)):
            value = "\n".join(str(v) for v in value)
        elif isinstance(value, dict):
            value = ", ".join(f"{k}: {v}" for k, v in value.items())
        fields.append((label, str(value)))

    for key, label in _RECEIPT_LABELS:
        if key not in receipt:
            continue
        used.add(key)
        if label not in seen_labels:
            seen_labels.add(label)
            add(label, receipt[key])
    for key, value in receipt.items():
        if key in used or key in _RECEIPT_HIDDEN:
            continue
        add(key.replace("_", " ").capitalize(), value)
    return fields
