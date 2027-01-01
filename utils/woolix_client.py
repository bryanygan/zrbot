"""Client for the Woolix Order API (https://woolixdoc.com, served from https://woolix.net).

Wrapped here: the free "welcome reward" services (Taco Bell, Dutch Bros, Insomnia Cookies,
Bojangles, Ellianos, Whataburger, 7 Brew, Pizza Hut, Nothing Bundt Cakes), the KFC and Chick-fil-A
catalogs, the card-backed birthday gifts (Panda Express, Burger King), and Food Pickup (Five Guys,
Carl's Jr., Hardee's, Smoothie King, Red Robin, Cold Stone: a cart code from a Woolix storefront link,
priced at 80% off). Each one has the same lifecycle:

    find stores -> pick an item (and a pickup time) -> POST order (202 + job_id)
    -> poll the job until it is ``confirmed`` / ``dry_run`` / ``failed``

Food Pickup skips the store/item steps: the customer builds the cart on a storefront link, the
bot prices it with ``/food/api/v1/preview`` (free), then places it with the cart code.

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

from utils.logsafe import log_http

logger = logging.getLogger("zrbot.woolix")

DEFAULT_BASE_URL = "https://woolix.net"

FINAL_STATUSES = ("confirmed", "dry_run", "failed")

# kind -> how the service's endpoints differ.
#   taco   : zip -> store -> one of three fixed items, no pickup time
#   dbros  : zip -> store -> drink category -> drink, no pickup time
#   simple : zip -> store -> /options?store -> /slots?zip pickup time
#   kfc    : zip -> store -> /rewards?store_number (items priced in 4 credit tiers), carry-out, no pickup time
#   wb     : zip -> store -> sandwich (Whataburger / Whatachick'n), take-out
#   7brew  : zip -> stand -> category -> drink -> size/style, drive-thru / walk-up
#   phut   : zip -> store -> topping (Personal Pan Pizza), carry-out
#   nbc    : zip -> bakery -> flavor (Bundtlet), next pickup window
#   cfa    : zip -> store -> daily catalog item (priced in 2 credit tiers), carry-out
#   food   : cart code from a storefront link -> preview -> order (priced as a share of the total)
SERVICES: dict[str, dict] = {
    "habit": {"prefix": "/hab/api/v1", "kind": "habit", "name": "Habit Burger", "emoji": "\U0001f354",
              "card": True, "description": "Choose an item for in-store pickup.",
              "offers": {"1": {"label": "Item", "price_cents": 200, "cost_cents": 0, "percent": 40}}},
    "cheesecake": {"prefix": "/ccf/api/v1", "kind": "cheesecake", "name": "Cheesecake Factory", "emoji": "\U0001f370",
                   "card": True, "description": "Birthday slice with a qualifying extra for pickup.",
                   "offers": {"1": {"label": "Slice and extra", "price_cents": 500, "cost_cents": 48}}},
    "taco": {"prefix": "/taco/api/v1", "kind": "taco", "name": "Taco Bell", "emoji": "\U0001f32e",
             "description": "A discounted taco, ready for pickup."},
    "dbros": {"prefix": "/dbros/api/v1", "kind": "dbros", "name": "Dutch Bros", "emoji": "☕",
              "description": "A discounted Medium drink, ready for pickup.",
              "price_cents": 110},  # failed real attempts cost 1 credit here (0 elsewhere)
    "insomnia": {"prefix": "/insomnia/api/v1", "kind": "simple", "name": "Insomnia Cookies", "emoji": "\U0001f36a",
                 "description": "A discounted Classic Cookie, ready for pickup."},
    "boj": {"prefix": "/boj/api/v1", "kind": "simple", "name": "Bojangles", "emoji": "\U0001f357",
            "description": "A discounted Bo's Chicken Sandwich, ready for pickup."},
    "ellianos": {"prefix": "/ellianos/api/v1", "kind": "simple", "name": "Ellianos", "emoji": "\U0001f964",
                 "description": "A discounted drink (up to $8 menu value), ready for pickup."},
    # Birthday gifts: the supplier needs a real card on every order, so these stay unavailable
    # until a tokenized supplier flow is available.
    # Offers carry their own price tiers (cost = credits x $0.23750, plus Panda's paid extra).
    "panda": {"prefix": "/panda/api/v1", "kind": "simple", "name": "Panda Express", "emoji": "\U0001f961",
              "description": "An entree, appetizer or base plus a small extra, ready for pickup.",
              "store_slots": True, "extras": True, "card": True,
              "offers": {"1": {"label": "Item + extra", "price_cents": 599, "cost_cents": 340}}},
    # KFC rewards catalog: 18 items in four credit tiers (2 / 4 / 8 / 12 credits), one price tier each.
    # Offer keys are the credit cost, so they sort cheapest first. Starts disabled like the rest.
    "kfc": {"prefix": "/kfc/api/v1", "kind": "kfc", "name": "KFC", "emoji": "\U0001f414",
            "description": "A discounted KFC item, from a side or drink up to a Big Box meal, for carry-out.",
            "offers": {"2": {"label": "Small item", "price_cents": 100, "cost_cents": 48},
                       "4": {"label": "Regular item", "price_cents": 185, "cost_cents": 95},
                       "8": {"label": "Combo", "price_cents": 350, "cost_cents": 190},
                       "12": {"label": "Big combo", "price_cents": 525, "cost_cents": 285}}},
    # Flat-price items added Dec 2026: no card, flat credits (Whataburger / 7 Brew 2, Pizza Hut / Bundtlet 4).
    "wb": {"prefix": "/wb/api/v1", "kind": "wb", "name": "Whataburger", "emoji": "\U0001f354",
           "description": "A discounted Whataburger\u00ae or Whatachick'n\u00ae sandwich, ready for pickup."},
    "sevenbrew": {"prefix": "/7brew/api/v1", "kind": "7brew", "name": "7 Brew", "emoji": "\U0001f9cb",
                  "description": "A discounted Large 7 Brew drink, any flavor, for drive-thru or walk-up pickup."},
    "phut": {"prefix": "/phut/api/v1", "kind": "phut", "name": "Pizza Hut", "emoji": "\U0001f355",
             "description": "A discounted 1-topping Personal Pan Pizza, ready for carry-out.",
             "offers": {"1": {"label": "Personal Pan Pizza", "price_cents": 185, "cost_cents": 95}}},
    "nbc": {"prefix": "/nbc/api/v1", "kind": "nbc", "name": "Nothing Bundt Cakes", "emoji": "\U0001f9c1",
            "description": "A discounted Bundtlet in a classic flavor, ready for pickup.",
            "offers": {"1": {"label": "Bundtlet", "price_cents": 185, "cost_cents": 95}}},
    # Chick-fil-A's daily catalog costs round(retail x 0.80) credits per item: up to 4 credits is an "Item",
    # 5-8 a "Meal". Anything pricier is hidden. Offer keys are the tier's credit cap.
    "cfa": {"prefix": "/cfa/api/v1", "kind": "cfa", "name": "Chick-fil-A", "emoji": "\U0001f95a",
            "description": "A discounted Chick-fil-A item from today's catalog, for carry-out.",
            "offers": {"4": {"label": "Item", "price_cents": 185, "cost_cents": 95},
                       "8": {"label": "Meal", "price_cents": 350, "cost_cents": 190}}},
    "bk": {"prefix": "/bk/api/v1", "kind": "simple", "name": "Burger King", "emoji": "\U0001f354",
           "description": "A discounted sandwich, burger or soft serve, ready for pickup.",
           "store_slots": True, "card": True,
           "offers": {"burger": {"label": "Burger / sandwich", "price_cents": 275, "cost_cents": 143},
                      "ss": {"label": "Soft serve", "price_cents": 185, "cost_cents": 95}}},
}

# Food Pickup (cart code). The customer pays a share of the store's total (incl. tax) with a minimum; Woolix bills
# max(2, round(subtotal x 0.80)) credits (19% of the subtotal at $0.2375 a credit). Cap applies before tax.
# "delivery": the chain can also be delivered (Woolix: send delivery_address + phone with a pickup cart code; the
# quote then includes the store's delivery fee and the tip). Cold Stone is pickup-only.
FOOD_BRANDS: dict[str, dict] = {
    "fiveguys": {"brand": "fg", "name": "Five Guys", "emoji": "\U0001f354",
                 "description": "Burgers, fries and shakes for pickup.", "delivery": False,
                 "max_subtotal_cents": 9000},
    "carlsjr": {"brand": "cj", "name": "Carl's Jr.", "emoji": "\u2b50",
                "description": "Burgers, combos and sides for pickup or delivery.", "delivery": True,
                "offline": True},
    "hardees": {"brand": "hardees", "name": "Hardee's", "emoji": "\U0001f953",
                "description": "Burgers, chicken and breakfast for pickup or delivery.", "delivery": True,
                "offline": True},
    "wingstop": {"brand": "ws", "name": "Wingstop", "emoji": "\U0001f357",
                 "description": "Wings, tenders and sides for pickup or delivery.", "delivery": True,
                 "offline": True},
    "smoothieking": {"brand": "sk", "name": "Smoothie King", "emoji": "\U0001f964",
                     "description": "Smoothies and bowls for pickup or delivery.", "delivery": True,
                     "offline": True},
    "redrobin": {"brand": "rr", "name": "Red Robin", "emoji": "\U0001f35f",
                 "description": "Burgers and sides for pickup or delivery.", "delivery": True},
    "tropicalsmoothie": {"brand": "tsc", "name": "Tropical Smoothie Cafe", "emoji": "\U0001f964",
                         "description": "Smoothies, wraps and bowls for pickup or delivery.", "delivery": True},
    "peets": {"brand": "peets", "name": "Peet's Coffee", "emoji": "\u2615",
              "description": "Coffee, tea, drinks and pastries for pickup or delivery.", "delivery": True,
              "max_subtotal_cents": 20000},
    "sevennow": {"brand": "7now", "name": "7NOW (7-Eleven)", "emoji": "\U0001f3ea",
                 "description": "Snacks, drinks and essentials from 7-Eleven for pickup or delivery.",
                 "delivery": True, "min_subtotal_cents": 500, "max_subtotal_cents": 2500, "max_total_cents": 2500,
                 "offline": True},
    "chilis": {"brand": "chilis", "name": "Chili's", "emoji": "\U0001f336\ufe0f",
               "description": "Burgers, fajitas, ribs and sides for pickup.", "max_subtotal_cents": 10000,
               "offline": True},
    "pfchangs": {"brand": "pfchangs", "name": "P.F. Chang's", "emoji": "\U0001f962",
                 "description": "Asian bowls, noodles and entrees for pickup.", "max_subtotal_cents": 10000,
                 "offline": True},
    "mellowmushroom": {"brand": "mellowmushroom", "name": "Mellow Mushroom", "emoji": "\U0001f355",
                       "description": "Stone-baked pizza, calzones and salads for pickup.", "max_subtotal_cents": 10000,
                       "offline": True},
    "cpk": {"brand": "cpk", "name": "California Pizza Kitchen", "emoji": "\U0001f355",
            "description": "Artisan pizzas, pastas and salads for pickup.", "max_subtotal_cents": 10000,
            "offline": True},
    "tgifridays": {"brand": "tgifridays", "name": "TGI Fridays", "emoji": "\U0001f354",
                   "description": "Burgers, wings, ribs and appetizers for pickup.", "max_subtotal_cents": 10000,
                   "offline": True},
    "dennys": {"brand": "dennys", "name": "Denny's", "emoji": "\U0001f95e",
               "description": "Breakfast, burgers, melts and comfort food for pickup.",
               "min_subtotal_cents": 500, "max_subtotal_cents": 10000, "offline": True},
    "mendocino": {"brand": "mendocino", "name": "Mendocino Farms", "emoji": "\U0001f957",
                  "description": "Chef-crafted sandwiches and salads for pickup.", "max_subtotal_cents": 10000},
    "bahia": {"brand": "bahia", "name": "Bahia Bowls", "emoji": "\U0001f963",
              "description": "Acai bowls, smoothies and bites for pickup.", "max_subtotal_cents": 10000},
    "applebees": {"brand": "applebees", "name": "Applebee's", "emoji": "\U0001f34e",
                  "description": "Burgers, ribs, pastas and appetizers for pickup.", "max_subtotal_cents": 10000,
                  "offline": True},
    "outback": {"brand": "outback", "name": "Outback Steakhouse", "emoji": "\U0001f969",
                "description": "Steaks, sides and appetizers for pickup.", "max_subtotal_cents": 10000,
                "offline": True},
    "carrabbas": {"brand": "carrabbas", "name": "Carrabba's Italian Grill", "emoji": "\U0001f35d",
                  "description": "Italian pastas, grilled dishes and sides for pickup.", "max_subtotal_cents": 10000,
                  "offline": True},
    "bonefishgrill": {"brand": "bonefishgrill", "name": "Bonefish Grill", "emoji": "\U0001f41f",
                      "description": "Seafood, grilled dishes and sides for pickup.", "max_subtotal_cents": 10000,
                      "offline": True},
    "daveandbusters": {"brand": "daveandbusters", "name": "Dave & Buster's", "emoji": "\U0001f3ae",
                       "description": "Burgers, wings, bites and entrees for pickup.", "max_subtotal_cents": 10000,
                       "offline": True},
    "coopershawk": {"brand": "coopershawk", "name": "Cooper's Hawk", "emoji": "\U0001f377",
                    "description": "Upscale entrees, flatbreads and sides for pickup.",
                    "min_subtotal_cents": 100, "max_subtotal_cents": 10000, "offline": True},
    "flemings": {"brand": "flemings", "name": "Fleming's Prime Steakhouse", "emoji": "\U0001f969",
                 "description": "Steaks, seafood and steakhouse sides for pickup.", "max_subtotal_cents": 10000,
                 "offline": True},
    "pilot": {"brand": "pilot", "name": "Pilot Flying J", "emoji": "\u26fd",
              "description": "Snacks, drinks, hot food and essentials for pickup.", "max_subtotal_cents": 20000,
              "offline": True},
    "coldstone": {"brand": "cs", "name": "Cold Stone", "emoji": "\U0001f366",
                  "description": "Ice cream creations, shakes and cakes for pickup.", "offline": True},
}
FOOD_PERCENT = 40
FOOD_MAX_TOTAL_CENTS = 10000  # default subtotal cap
for _key, _b in FOOD_BRANDS.items():
    SERVICES[_key] = {"prefix": "/food/api/v1", "kind": "food", "brand": _b["brand"], "name": _b["name"],
                      "emoji": _b["emoji"], "description": _b["description"], "delivery": bool(_b.get("delivery")),
                      "min_subtotal_cents": _b.get("min_subtotal_cents"),
                      "max_subtotal_cents": _b.get("max_subtotal_cents"),
                      "max_total_cents": _b.get("max_total_cents"),
                      "offline": bool(_b.get("offline")),
                      "offers": {"1": {"label": "Order", "price_cents": 200, "cost_cents": 0, "percent": FOOD_PERCENT}}}

CART_CODE_RE = re.compile(r"^[0-9a-f]{6}$")


def normalize_food_code(raw: str) -> str | None:
    """A Woolix cart code: 6 hex characters (case-insensitive, spaces ignored)."""
    code = re.sub(r"\s+", "", raw or "").lower()
    return code if CART_CODE_RE.match(code) else None


def food_credits(subtotal_cents: int) -> int:
    """What Woolix bills for a Food Pickup order of this subtotal."""
    return max(2, round(subtotal_cents * 0.80 / 100))


def food_cost_cents(subtotal_cents: int) -> int:
    return -(-food_credits(subtotal_cents) * CREDIT_COST_MILLICENTS // 1000)


# Woolix wants a pickup time in the store's own local time ("5:30 PM", "17:30", "tomorrow 12:30 PM") and
# rejects a time zone, so customers' "9 pm central" / "5:30pm EST" lose the zone word.
_TZ_WORDS = re.compile(
    r"\b(?:(?:us\s+)?(?:eastern|central|mountain|pacific|alaska|hawaii)(?:\s+(?:standard|daylight))?(?:\s+time)?"
    r"|[ecmp][sd]?t|akst|akdt|hst|local(?:\s+time)?|store\s+time|time\s+zone)\b\.?", re.I)


def clean_pickup_time(raw: str) -> str:
    """The customer's pickup time without a time-zone word, "pm"/"p.m." tidied: "9 pm central" -> "9 PM"."""
    text = _TZ_WORDS.sub(" ", raw or "")
    text = re.sub(r"(?<![a-z])([ap])\.?\s*m\.?(?![a-z])", lambda m: m.group(1).upper() + "M", text, flags=re.I)
    text = re.sub(r"(\d)([AP]M)\b", r"\1 \2", text)
    text = re.sub(r"(?<![:\d])(\d{1,2}) ([AP]M)\b", r"\1:00 \2", text)
    return re.sub(r"\s+", " ", text).strip(" ,-")


FOOD_TIP_CHOICES_CENTS = (0, 200, 300, 500)   # driver tips offered on delivery orders
PHONE_RE = re.compile(r"^[2-9]\d{2}[2-9]\d{6}$")


def normalize_phone(raw: str) -> str | None:
    """A 10-digit US phone number (punctuation and a leading +1/1 ignored), or None."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if PHONE_RE.match(digits) else None


def food_delivery_fields(delivery: dict | None) -> dict:
    """The delivery part of a Food Pickup preview/order body. Empty for pickup.

    ``delivery``: {"street", "building", "city", "state", "zip", "phone", "tip_cents"}. Sending
    ``delivery_address`` turns a pickup cart code into a delivery order; Woolix needs the phone to submit it.
    """
    if not delivery or not delivery.get("street"):
        return {}
    addr = {k: str(delivery[k]) for k in ("street", "city", "state", "zip")}
    if delivery.get("building"):
        addr["building"] = str(delivery["building"])
    if delivery.get("dropoff_option") in ("leave_at_door", "hand_to_customer"):
        addr["dropoff_option"] = delivery["dropoff_option"]
    if delivery.get("instructions"):
        addr["instructions"] = str(delivery["instructions"])
    out = {"delivery_address": addr, "phone": str(delivery["phone"])}
    tip = int(delivery.get("tip_cents") or 0)
    if tip > 0:
        out["delivery_tip"] = round(tip / 100, 2)
    return out


def credits_cost_cents(credits: int) -> int:
    return -(-int(credits) * CREDIT_COST_MILLICENTS // 1000)


# Panda / Cheesecake paid extras above these caps are hidden (charged to the owner's card).
MAX_EXTRA_CENTS = 250
MAX_CCF_EXTRA_CENTS = 250
MAX_HABIT_RETAIL_CENTS = 2500


# KFC reward key (1-18, fixed by the API docs) -> credit tier, used when /rewards doesn't say.
KFC_TIER_BY_KEY = {**{str(k): "12" for k in range(1, 5)}, **{str(k): "8" for k in range(5, 9)},
                   **{str(k): "4" for k in range(9, 15)}, **{str(k): "2" for k in range(15, 19)}}
KFC_TIERS = ("2", "4", "8", "12")


def offer_key(service: str, item_id: str, tier: str = "") -> str:
    """Which price tier an item belongs to: Burger King (soft serve 4 credits, burgers 6), KFC and Chick-fil-A
    (credit tiers; Chick-fil-A's comes with the item since its catalog changes daily)."""
    if service == "bk":
        return "ss" if item_id == "ss" else "burger"
    if service == "kfc":
        return KFC_TIER_BY_KEY.get(str(item_id), "12")   # unknown key: charge the top tier, never undercharge
    if service == "cfa":
        return tier if tier in CFA_TIERS else "8"
    return "1"

# $190 / 800 credits = $0.23750 per credit, so a 2-credit order costs 48 cents.
CREDIT_COST_CENTS_PER_ORDER = 48
CREDIT_COST_MILLICENTS = 23750
CFA_TIERS = ("4", "8")


def cfa_tier(credits) -> str | None:
    if not isinstance(credits, int) or isinstance(credits, bool) or credits < 1:
        return None
    return "4" if credits <= 4 else "8" if credits <= 8 else None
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
        if kind in ("habit", "cheesecake"):
            if row.get("pickup_available") is False:
                continue
            sid = row.get("id")
            label = row.get("name") or str(sid)
            detail = str(row.get("addr") or row.get("address") or "")
        elif kind == "taco":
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
        elif kind in ("wb", "7brew", "phut", "nbc", "cfa"):
            if row.get("is_open_now") is False and kind != "nbc":     # bakeries take orders for their next window
                continue
            if row.get("can_pickup") is False or row.get("pickup_available") is False \
                    or row.get("accepting_online_orders") is False or row.get("carryout_enabled") is False \
                    or row.get("mobile_ordering_enabled") is False:
                continue
            sid = row.get("location_code") if kind == "nbc" else (row.get("store_id") or row.get("id"))
            name = row.get("name") or f"Store {sid}"
            if kind == "wb" and row.get("nick_name"):
                name = f"{name} ({row['nick_name']})"
            if kind == "7brew":
                name = f"7 Brew {', '.join(str(x) for x in (row.get('city'), row.get('state')) if x)}".strip()
            label = name
            dist = row.get("distance")
            where = ", ".join(str(x) for x in (row.get("addr"), row.get("city")) if x)
            extra = (f"next pickup {row.get('next_pickup_date', '')} {row.get('next_pickup_time', '')}".strip()
                     if kind == "nbc" else row.get("hours_summary") or "")
            detail = " · ".join(x for x in ((f"{dist:g} mi" if isinstance(dist, (int, float)) else ""), where, extra) if x)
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


def normalize_wb_menu(data: dict) -> list[dict]:
    """Whataburger: the free sandwiches on offer at this store."""
    out = []
    for r in _as_list(data, "items"):
        if isinstance(r, dict) and r.get("product_id") not in (None, ""):
            out.append({"id": str(r["product_id"]), "name": str(r.get("name") or r["product_id"])[:100]})
    return out


def wb_pickup_method(data: dict) -> str:
    """Take-out at the counter if the store offers it, else the first method it supports."""
    keys = [str(m.get("key")) for m in _as_list(data, "pickup_methods") if isinstance(m, dict) and m.get("key")]
    return "takeout" if "takeout" in keys or not keys else keys[0]


def normalize_7brew_menu(data: dict) -> list[dict]:
    """7 Brew: [{"id": category key, "name", "drinks": [{"id", "name", "variants": [{"id", "label"}]}]}].
    Only Large sizes are offered (any size is free; Large is the best value), falling back to all sizes."""
    cats = []
    for c in _as_list(data, "categories"):
        if not isinstance(c, dict):
            continue
        drinks = []
        for d in c.get("drinks") or []:
            if not isinstance(d, dict):
                continue
            variants = [{"id": str(v["product_id"]), "label": str(v.get("label") or v.get("name") or "")[:80]}
                        for v in d.get("variants") or [] if isinstance(v, dict) and v.get("product_id")]
            large = [v for v in variants if v["label"].lower().startswith("large")]
            if variants:
                drinks.append({"id": str(d.get("key") or d.get("name")), "name": str(d.get("name") or "Drink")[:90],
                               "variants": (large or variants)[:25]})
        if drinks:
            cats.append({"id": str(c.get("key") or c.get("name")), "name": str(c.get("name") or "Drinks")[:90],
                         "drinks": drinks})
    return cats


def normalize_phut_combos(data: dict) -> list[dict]:
    return [{"id": str(r["key"]), "name": str(r.get("short_name") or r.get("title") or r["key"])[:100]}
            for r in _as_list(data, "combos") if isinstance(r, dict) and r.get("key")]


def normalize_nbc_menu(data: dict) -> list[dict]:
    """Nothing Bundt Cakes: classic flavors that are free and in stock."""
    if isinstance(data, dict) and data.get("in_stock") is False:
        return []
    return [{"id": str(r["product_id"]), "name": str(r.get("name") or r["product_id"])[:100]}
            for r in _as_list(data, "flavors")
            if isinstance(r, dict) and r.get("product_id") and r.get("is_free_eligible") is not False
            and r.get("in_stock") is not False and not r.get("upcharge")]


def normalize_cfa_rewards(data: dict) -> list[dict]:
    """Chick-fil-A daily catalog -> [{"id": formatted reward, "name", "tier", "daypart"}], cheapest first.
    An item without a credit cost, or above the top tier, is hidden rather than sold at the wrong price."""
    out = []
    for r in _as_list(data, "details"):
        if not isinstance(r, dict) or not r.get("formatted"):
            continue
        tier = cfa_tier(r.get("credits"))
        if tier is None:
            continue
        daypart = str(r.get("daypart") or "")
        out.append({"id": str(r["formatted"])[:100], "name": str(r.get("reward") or r["formatted"])[:90],
                    "tier": tier, "credits": r["credits"],
                    "desc": {"breakfast": "Breakfast hours only", "lunch": "Lunch & dinner"}.get(daypart)})
    return sorted(out, key=lambda i: (i["credits"], i["name"]))


def normalize_food_preview(data: dict) -> dict:
    """Food Pickup quote -> cents and the store's own wording."""
    def cents(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return round(float(v) * 100)
        return _price_cents(v)
    return {"store": scrub(data.get("store_name") or "", 120), "ready": scrub(data.get("ready_time") or "", 40),
            "subtotal_cents": cents(data.get("subtotal")), "tax_cents": cents(data.get("tax")),
            "total_cents": cents(data.get("total")), "open": data.get("pickup_open_now") is not False,
            "delivery": str(data.get("delivery_mode") or "").lower() == "dispatch",
            "delivery_fee_cents": cents(data.get("delivery_fee")) or 0,
            "service_fee_cents": cents(data.get("service_fees")) or 0,
            "tip_cents": cents(data.get("tip")) or 0,
            "minimum_cents": cents(data.get("minimum_order"))}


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
    elif kind == "habit":
        body = {"zip": sel["zip"], "store_id": sel["store"], "item_id": sel["item_id"], "order_type": "in_store"}
    elif kind == "cheesecake":
        body = {"zip": sel["zip"], "store_id": sel["store"], "slice_id": sel["item_id"], "extra_id": sel["extra_id"]}
    elif kind == "wb":
        body = {"store_id": str(sel["store"]), "product_id": str(sel["item_id"]), "zip": sel["zip"]}
        if sel.get("pickup_method"):
            body["pickup_method"] = sel["pickup_method"]
    elif kind == "7brew":
        body = {"store_id": str(sel["store"]), "product_id": str(sel["option_id"] or sel["item_id"]),
                "drink_name": sel["item_name"], "zip": sel["zip"]}
        if sel.get("variant_label"):
            body["variant_label"] = sel["variant_label"]
    elif kind == "phut":
        body = {"store_number": str(sel["store"]), "combo_key": str(sel["item_id"])}
    elif kind == "nbc":
        body = {"store_id": str(sel["store"]), "flavor_id": str(sel["item_id"]), "zip": sel["zip"]}
    elif kind == "cfa":
        body = {"location_number": str(sel["store"]), "reward_name": str(sel["item_id"]), "fulfillment_method": 1}
    elif kind == "food":
        # No dry-run flag on this endpoint, and nothing but the cart (plus name / time) is needed.
        body = {"cart_code": str(sel["cart_code"])}
        if sel.get("slot_at"):
            body["pickup_time"] = sel["slot_at"]
        if first_name and last_name:
            body["pickup_name"] = f"{first_name} {last_name}"
        body.update(food_delivery_fields(sel.get("delivery")))
        if owner_id:
            body["owner_id"] = str(owner_id)
        return body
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
        if kind == "habit":
            body["vcc"] = f"{card['number']},{card['month']}/{str(card['year'])[-2:]},{card['cvv']},{card['zip']}"
        else:
            body["card"] = {k: card[k] for k in ("number", "month", "year", "cvv", "zip")}
    return body


class WoolixClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_BASE_URL, owner_id: str = "", timeout: float = 30.0,
                 card: dict | None = None):
        self.api_key = api_key
        self._balance_offer: int | None = None   # the CVS offer credit_balance() last worked with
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
                       body: dict | None = None, retries: int = 0, idempotency_key: str | None = None) -> dict:
        if not self.configured:
            raise WoolixError(0, "Woolix is not configured (WOOLIX_API_KEY missing, or the base URL is not https)")
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        url = f"{self.base_url}{path}"
        sensitive = bool(body and ("card" in body or "vcc" in body))
        attempt = 0
        while True:
            started = time.monotonic()
            try:
                session = await self._get_session()
                # Never follow redirects: a 307/308 would resend the request body (the card) to wherever it points.
                async with session.request(method, url, params=params, json=body, headers=headers,
                                           allow_redirects=False) as resp:
                    if 300 <= resp.status < 400:
                        log_http(logger, "woolix", method, path, resp.status, started, params=params, attempt=attempt)
                        raise WoolixError(resp.status, "unexpected redirect from the Woolix API")
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = {"error": (await resp.text())[:300]}
                    log_http(logger, "woolix", method, path, resp.status, started, params=params,
                             body=None if sensitive else body, payload=None if sensitive else payload, attempt=attempt)
                    if resp.status >= 400:
                        if sensitive:
                            raise WoolixError(resp.status, "Woolix rejected the card-backed order")
                        err = payload if isinstance(payload, dict) else {}
                        raise WoolixError(resp.status, str(err.get("error") or err.get("message") or payload)[:300],
                                          err.get("code"), err)
                    return payload if isinstance(payload, dict) else {"data": payload}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log_http(logger, "woolix", method, path, f"NETWORK {exc.__class__.__name__}", started, params=params,
                         body=None if sensitive else body, attempt=attempt)
                if attempt >= retries:
                    raise WoolixError(0, f"network error: {exc.__class__.__name__}") from exc
                attempt += 1
                await asyncio.sleep(1.5 * attempt)

    # ── lookups (safe to retry) ─────────────────────────────────────────

    async def stores(self, service: str, zip_code: str) -> list[dict]:
        spec = service_spec(service)
        data = await self._request("GET", f"{spec['prefix']}/stores", params={"zip": zip_code}, retries=1)
        return normalize_stores(service, data)

    async def pickup_items(self, service, store, zipcode, *,
                           max_ccf_extra_cents: int = MAX_CCF_EXTRA_CENTS,
                           max_habit_retail_cents: int = MAX_HABIT_RETAIL_CENTS):
        params = {"store_id": store}
        if service == "habit":
            params["zip"] = zipcode
        data = await self._request("GET", SERVICES[service]["prefix"] + "/menu", params=params, retries=1)
        items = []
        if service == "habit":
            for row in _as_list(data, "items"):
                retail = row.get("retail_cents") or row.get("price_cents")
                credits = row.get("credits")
                if (row.get("item_id") and isinstance(retail, int) and 0 < retail <= max_habit_retail_cents
                        and isinstance(credits, int) and credits > 0):
                    items.append({"id": str(row["item_id"]), "name": row["name"], "retail": retail,
                                  "cost": credits_cost_cents(credits), "desc": f"Menu price ${retail/100:.2f}"})
        else:
            extras = [
                r for r in _as_list(data, "extras")
                if r.get("product_id") and isinstance(r.get("cost"), (int, float))
                and 0 <= round(r["cost"] * 100) <= max_ccf_extra_cents
            ]
            if extras:
                extra = min(extras, key=lambda r: r["cost"])
                for row in _as_list(data, "slices"):
                    if row.get("product_id"):
                        items.append({"id": str(row["product_id"]), "name": row["name"] + " + " + extra["name"],
                                      "extra_id": str(extra["product_id"]), "extra_cost": round(extra["cost"] * 100),
                                      "cost": 48 + round(extra["cost"] * 100)})
        return items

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

    async def wb_menu(self, store: str) -> tuple[list[dict], str]:
        data = await self._request("GET", f"{SERVICES['wb']['prefix']}/menu", params={"store_id": store}, retries=1)
        return normalize_wb_menu(data), wb_pickup_method(data)

    async def sevenbrew_menu(self, store: str) -> list[dict]:
        data = await self._request("GET", f"{SERVICES['sevenbrew']['prefix']}/menu", params={"store_id": store}, retries=1)
        return normalize_7brew_menu(data)

    async def phut_combos(self) -> list[dict]:
        return normalize_phut_combos(await self._request("GET", f"{SERVICES['phut']['prefix']}/combos", retries=1))

    async def nbc_menu(self, store: str) -> list[dict]:
        data = await self._request("GET", f"{SERVICES['nbc']['prefix']}/menu", params={"store_id": store}, retries=1)
        return normalize_nbc_menu(data)

    async def cfa_rewards(self) -> list[dict]:
        return normalize_cfa_rewards(await self._request("GET", f"{SERVICES['cfa']['prefix']}/rewards", retries=1))

    async def cfa_checkin(self, job_id: str) -> dict:
        """Chick-fil-A "I'm here": the kitchen starts the order. Safe to repeat."""
        return await self._request("POST", f"{SERVICES['cfa']['prefix']}/orders/{job_id}/checkin", retries=1)

    async def qr_png(self, service: str, job_id: str) -> bytes | None:
        """The pickup QR code (Chick-fil-A, 7 Brew) as PNG bytes, or None."""
        spec = service_spec(service)
        if not self.configured:
            return None
        try:
            session = await self._get_session()
            async with session.get(f"{self.base_url}{spec['prefix']}/orders/{job_id}/qrcode.png",
                                   headers={"Authorization": f"Bearer {self.api_key}"}, allow_redirects=False) as resp:
                if resp.status != 200 or resp.content_type != "image/png":
                    return None
                data = await resp.read()
                return data if 0 < len(data) <= 2_000_000 else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    async def live_food_status(self, job_id: str) -> dict:
        """GET /food/api/v1/orders/{id}/live — real-time pickup/delivery status and courier tracking links."""
        data = await self._request("GET", f"/food/api/v1/orders/{job_id}/live", retries=1)
        def _https(val):
            return val if isinstance(val, str) and val.startswith("https://") else None
        return {
            "status": scrub(data.get("status") or "", 40),
            "delivery_mode": scrub(data.get("delivery_mode") or "", 30),
            "arrival_status": scrub(data.get("arrival_status") or "", 60),
            "pos_reference": scrub(data.get("pos_reference") or "", 60),
            "ready_time": scrub(data.get("ready_time") or "", 40),
            "delivery_tracking_url": _https(data.get("delivery_tracking_url")),
            "delivery_tracking_map_url": _https(data.get("delivery_tracking_map_url")),
            "total": scrub(str(data.get("total")) if data.get("total") is not None else "", 20),
        }

    async def food_receipt_png(self, job_id: str) -> bytes | None:
        """GET /food/api/v1/orders/{id}/receipt.png — branded confirmation PNG for Food Pickup orders."""
        if not self.configured:
            return None
        try:
            session = await self._get_session()
            async with session.get(f"{self.base_url}/food/api/v1/orders/{job_id}/receipt.png",
                                   headers={"Authorization": f"Bearer {self.api_key}"}, allow_redirects=False) as resp:
                if resp.status != 200 or resp.content_type != "image/png":
                    return None
                data = await resp.read()
                return data if 0 < len(data) <= 2_000_000 else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    # ── Food Pickup (cart codes) ────────────────────────────────────────

    async def storefront_link(self, service: str) -> dict:
        """A new 1-hour storefront link (up to 10 cart codes; Woolix allows 10 links an hour per key)."""
        spec = service_spec(service)
        data = await self._request("POST", "/cart/api/v1/links", body={"shop": spec["brand"]}, retries=0)
        url = data.get("url")
        if not isinstance(url, str) or urlparse(url).scheme != "https":
            raise WoolixError(0, "no storefront url in the response")
        return {"url": url[:300], "expires_in": int(data.get("expires_in_seconds") or 3600),
                "max_codes": int(data.get("max_codes") or 10)}

    async def food_cart(self, service: str, code: str) -> dict:
        """What's in a cart code. Raises 400 if it belongs to another restaurant, 404 if unknown/expired."""
        spec = service_spec(service)
        data = await self._request("GET", "/food/api/v1/cart-code", params={"code": code, "brand": spec["brand"]},
                                   retries=1)
        items = []
        for it in _as_list(data, "items"):
            if isinstance(it, dict):
                qty = it.get("quantity") if isinstance(it.get("quantity"), int) else 1
                items.append({"name": scrub(it.get("name") or "Item", 100), "quantity": qty})
        return {"items": items[:25], "store_id": scrub(data.get("store_id") or "", 40),
                "address": data.get("delivery_address") if isinstance(data.get("delivery_address"), dict) else {},
                "fulfillment": "delivery" if str(data.get("fulfillment_type") or "").lower() == "delivery" else "pickup"}

    async def ikea_offers(self) -> dict[str, int]:
        """GET /ikea/api/v1/offers -> {offer_code: available_count}."""
        data = await self._request("GET", "/ikea/api/v1/offers", retries=1)
        out: dict[str, int] = {}
        for row in _as_list(data, "offers"):
            if isinstance(row, dict) and row.get("offer"):
                out[str(row["offer"])] = max(0, int(row.get("available") or 0))
        return out

    async def ikea_quote(self, offer: str, qty: int) -> dict:
        """POST /ikea/api/v1/orders with submit=false (quote only, no credits charged)."""
        return await self._request("POST", "/ikea/api/v1/orders",
                                   body={"offer": str(offer), "qty": int(qty), "submit": False}, retries=1)

    async def ikea_order(self, offer: str, qty: int, idempotency_key: str) -> dict:
        """POST /ikea/api/v1/orders (synchronous; returns coupons[], credits_charged, credit_balance)."""
        return await self._request("POST", "/ikea/api/v1/orders",
                                   body={"offer": str(offer), "qty": int(qty), "submit": True},
                                   retries=2, idempotency_key=idempotency_key)

    async def credit_balance(self) -> int:
        """The account's Woolix credits. There's no balance endpoint; a CVS quote (``submit: false``) is free,
        reserves nothing and reports ``credit_balance``. Tries a few offers in case one is retired."""
        last: WoolixError | None = None
        for offer in (self._balance_offer, 3, 5, 4, 7, 10):
            if offer is None:
                continue
            try:
                data = await self._request("POST", "/cvs/api/v1/orders", body={"offer": offer, "qty": 1, "submit": False},
                                           retries=1)
            except WoolixError as exc:
                if exc.status != 400:
                    raise
                last = exc
                continue
            bal = data.get("credit_balance")
            if isinstance(bal, bool) or not isinstance(bal, (int, float)):
                raise WoolixError(0, "the CVS quote had no credit_balance")
            self._balance_offer = offer
            return int(bal)
        raise last or WoolixError(0, "no CVS offer to read the balance with")

    async def food_preview(self, code: str, pickup_time: str = "", delivery: dict | None = None) -> dict:
        """A free quote. With ``delivery`` it's priced for delivery to that address (fee and tip included)."""
        body = {"cart_code": code}
        if pickup_time:
            body["pickup_time"] = pickup_time
        body.update(food_delivery_fields(delivery))
        return normalize_food_preview(await self._request("POST", "/food/api/v1/preview", body=body, retries=1))

    async def food_stores(self, service: str, zip_code: str) -> int:
        spec = service_spec(service)
        data = await self._request("GET", f"/{spec['brand']}/api/v1/stores", params={"zip": zip_code}, retries=1)
        return len(_as_list(data, "stores"))

    async def menu(self, service: str, store: str, *, max_extra_cents: int = MAX_EXTRA_CENTS) -> dict:
        """-> {"options": [{id, name}], "extras": [{id, name, price_cents}]} (extras only for Panda)."""
        spec = service_spec(service)
        if spec["kind"] != "simple":
            raise WoolixError(0, f"{service} has no /options endpoint")
        data = await self._request("GET", f"{spec['prefix']}/options", params={"store": store}, retries=1)
        return {"options": normalize_options(data), "extras": normalize_extras(data, max_cents=max_extra_cents)}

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
    "store_address", "receipt_url", "phone", "loyalty_id", "order_ref", "pos_reference", "delivery_address",
}
_DROPPED_RECEIPT_KEYS = {"credit_used", "credit_remaining", "vendor_id", "occasion", "olo_id",   # internals
                         "qr_code", "order_uuid", "arrival_status", "time_placed", "subtotal", "discount", "tax"}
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
    used = snap.get("credit_used")
    if used is None and isinstance(snap.get("receipt"), dict):
        used = snap["receipt"].get("credit_used")
    if isinstance(used, int) and not isinstance(used, bool) and 0 <= used <= 1000:
        clean["credit_used"] = used
    return clean



_RECEIPT_LABELS = [
    ("pickup_number", "Pickup number"), ("order_id", "Pickup number"), ("order_code", "Order code"),
    ("name", "Name"), ("customer_name", "Name"),
    ("ready_at", "Ready"), ("ready_time", "Ready"), ("store_number", "Store"), ("vendor_name", "Store"),
    ("store_name", "Store"), ("email", "Account email"), ("password", "Account password"),
    ("address", "Address"), ("store_address", "Address"), ("items", "Items"), ("total", "Total"),
    ("reward_label", "Reward"), ("phone", "Account phone"), ("receipt_url", "Confirmation page"),
    ("pos_reference", "Order number"), ("delivery_address", "Deliver to"),
]
# Internal billing fields that customers don't need to see.
_RECEIPT_HIDDEN = {"credit_remaining", "credit_used", "vendor_id", "occasion", "loyalty_id", "order_ref",
                   "delivery_mode", "delivery_fee", "service_fees", "tip"}   # fees: not what the customer paid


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
