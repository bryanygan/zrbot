"""Woolix food services inside the shop.

Free items (Taco Bell, Dutch Bros, Insomnia, Bojangles, Ellianos, KFC, Panda, BK, Whataburger, 7 Brew, Pizza Hut,
Nothing Bundt Cakes, Chick-fil-A)::

    pick the service -> ZIP code -> store -> item -> pickup time -> confirm
    -> wallet is charged -> order placed -> receipt DMed (or wallet refunded)

Food Pickup (Five Guys, Carl's Jr., Hardee's, Smoothie King, Red Robin, Cold Stone)::

    Order -> storefront link (Woolix's cart site) -> paste the cart code + pickup name
    -> free price quote -> confirm (price = a share of the total) -> same charge / place / receipt path

    Delivery (every Food Pickup chain but Cold Stone): on the confirm screen, "Deliver it instead" asks for the
    address and phone, re-quotes with them (the store's delivery fee and the tip join the total, so the price
    follows) and sends them with the order. The cart itself is always built in Pickup mode on the storefront.

Safety rules
------------
* The wallet is charged *before* the order is placed and refunded on any failure.
* A real order is never retried: the Woolix API has no idempotency key, so a
  retry after an ambiguous network error could place (and bill) it twice.
* The Woolix job id is saved on the order the moment it exists, so an order
  that outlives the bot (restart, slow job) is resumed and still delivered.
* ``finish`` only acts on orders that are still ``processing``, so the
  interactive path and the resume path can never refund or deliver twice.
"""

from __future__ import annotations

import logging
import os
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from config import WOOLIX_API_BASE, WOOLIX_API_KEY, WOOLIX_OWNER_ID
from utils import card_pool as cp
from utils import shop_db as sdb
from utils.card_pool import CardPool
from utils.order_helpers import format_error_message
from utils.retention import compute_price_breakdown, validate_promo
from utils.shop_utils import fmt
from utils.woolix_client import (
    FINAL_STATUSES, FOOD_MAX_TOTAL_CENTS, SERVICES, clean_pickup_time, TACO_ITEMS, ZIP_RE, WoolixClient, WoolixError,
    FOOD_TIP_CHOICES_CENTS, credits_cost_cents, food_cost_cents, normalize_food_code, normalize_phone, offer_key,
    receipt_fields,
)
from utils.address_parser import STATE_ABBREVS, STATE_MAP

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.woolix")

OFFER_KEY = "1"                 # the default (and, except for Burger King, only) offer of a Woolix service
LIVE_WAIT_SECONDS = 240         # how long the customer's screen waits before "we'll DM you"
RESUME_WAIT_SECONDS = 1200      # how long the background resume keeps polling
STUCK_AFTER_SECONDS = 300       # a processing order with no job id this old is considered lost
HOLD_AFTER_SECONDS = 3600        # a job still unfinished after this long is handed to staff
LOW_POOL = 5                    # warn the owner when this few cards remain

PROVIDER = "woolix"
QR_SERVICES = ("cfa", "sevenbrew")   # receipts that come with a scannable pickup QR code
LINK_MIN_LEFT_SECONDS = 900     # hand out a storefront link only while it has 15+ minutes left
LINK_SPARE_CODES = 2            # ...and before its 10 cart codes are (probably) used up
CHECKIN_COOLDOWN = 60

NOT_CHARGED = " You have **not** been charged."
GENERIC_UNAVAILABLE = ("This item is temporarily unavailable. Please let staff know so we can fix it." + NOT_CHARGED)


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def is_woolix(svc: dict | None) -> bool:
    return bool(svc) and svc.get("provider") == "woolix"


def _opt(label: str, value: str, description: str | None = None) -> discord.SelectOption:
    return discord.SelectOption(label=(label or "?")[:100], value=str(value)[:100],
                                description=(description or None) and description[:100])


@dataclass
class Session:
    """What the customer has picked so far. Lives in the views, not the database."""
    service_key: str
    user_id: int = 0
    zip: str = ""
    store: str = ""
    store_label: str = ""
    category_id: str = ""
    item_id: str = ""
    item_name: str = ""
    option_id: str = ""
    extra_id: str = ""
    extra_name: str = ""
    slot_at: str = ""
    slot_label: str = ""
    first_name: str = ""
    last_name: str = ""
    tier: str = ""                  # Chick-fil-A: the item's credit tier
    variant_label: str = ""         # 7 Brew: size / style
    pickup_method: str = ""         # Whataburger: take-out etc.
    cart_code: str = ""             # Food Pickup
    quoted_code: str = ""           # the cart code the current quote is for (set only once pricing succeeded)
    items: list = field(default_factory=list)       # Food Pickup: what's in the cart
    subtotal_cents: int = 0
    total_cents: int = 0
    fee_cents: int = 0              # Food Pickup: what Woolix will bill (credits x rate)
    # Food Pickup delivery: {street, building, city, state, zip, phone, tip_cents}; empty = pickup. Set only once
    # a delivery quote succeeded, like the cart code.
    delivery: dict = field(default_factory=dict)
    delivery_fee_cents: int = 0     # the store's delivery + service fees in the quote (part of total_cents)
    tip_cents: int = 0              # the driver tip in the quote (part of total_cents)
    ready: str = ""
    stores: list = field(default_factory=list)
    extras: list = field(default_factory=list)
    cats: list = field(default_factory=list)        # 7 Brew menu
    drinks: list = field(default_factory=list)      # 7 Brew: drinks in the chosen category
    variants: list = field(default_factory=list)
    listing: list = field(default_factory=list)     # the items on screen, for paging
    page: int = 0
    promo_code: str | None = None

    def selection(self) -> dict:
        return {"zip": self.zip, "store": self.store, "item_id": self.item_id, "item_name": self.item_name,
                "product_id": self.item_id, "option_id": self.option_id, "slot_at": self.slot_at,
                "extra_id": self.extra_id, "variant_label": self.variant_label, "pickup_method": self.pickup_method,
                "cart_code": self.cart_code, "delivery": dict(self.delivery)}

    @property
    def offer(self) -> str:
        """The price tier this order falls under (Burger King's soft serve is cheaper than its burgers)."""
        return offer_key(self.service_key, self.item_id, self.tier)

    def summary(self) -> dict:
        """The session for a log line / timeline entry."""
        d = {"service": self.service_key, "zip": self.zip, "store": self.store, "store_label": self.store_label,
             "item_id": self.item_id, "item": self.item_name, "option_id": self.option_id,
             "variant": self.variant_label, "tier": self.tier, "extra": self.extra_name, "slot": self.slot_label,
             "pickup_name": self.pickup_name, "offer": self.offer}
        if self.is_food:
            d.update(cart_code=self.cart_code, quoted_code=self.quoted_code, items=self.items,
                     subtotal_cents=self.subtotal_cents, total_cents=self.total_cents, fee_cents=self.fee_cents,
                     ready=self.ready)
            if self.is_delivery:     # the address for support; never the phone number
                d.update(deliver_to=self.delivery_address, delivery_fee_cents=self.delivery_fee_cents,
                         tip_cents=self.tip_cents)
        return {k: v for k, v in d.items() if v not in ("", None, [])}

    def to_payload(self) -> dict:
        """Serializable subset of this session for persistent checkout resume (never stores cards)."""
        return {
            "service_key": self.service_key,
            "zip": self.zip,
            "store": self.store,
            "store_label": self.store_label,
            "item_id": self.item_id,
            "item_name": self.item_name,
            "option_id": self.option_id,
            "extra_id": self.extra_id,
            "extra_name": self.extra_name,
            "slot_at": self.slot_at,
            "slot_label": self.slot_label,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "tier": self.tier,
            "variant_label": self.variant_label,
            "pickup_method": self.pickup_method,
            "cart_code": self.cart_code,
            "quoted_code": self.quoted_code,
            "items": list(self.items),
            "subtotal_cents": self.subtotal_cents,
            "total_cents": self.total_cents,
            "fee_cents": self.fee_cents,
            "delivery": dict(self.delivery),
            "delivery_fee_cents": self.delivery_fee_cents,
            "tip_cents": self.tip_cents,
            "ready": self.ready,
            "promo_code": self.promo_code,
        }

    @classmethod
    def from_payload(cls, user_id: int, data: dict) -> "Session":
        return cls(
            service_key=data["service_key"],
            user_id=user_id,
            zip=data.get("zip", ""),
            store=data.get("store", ""),
            store_label=data.get("store_label", ""),
            item_id=data.get("item_id", ""),
            item_name=data.get("item_name", ""),
            option_id=data.get("option_id", ""),
            extra_id=data.get("extra_id", ""),
            extra_name=data.get("extra_name", ""),
            slot_at=data.get("slot_at", ""),
            slot_label=data.get("slot_label", ""),
            first_name=data.get("first_name", ""),
            last_name=data.get("last_name", ""),
            tier=data.get("tier", ""),
            variant_label=data.get("variant_label", ""),
            pickup_method=data.get("pickup_method", ""),
            cart_code=data.get("cart_code", ""),
            quoted_code=data.get("quoted_code", ""),
            items=list(data.get("items") or []),
            subtotal_cents=int(data.get("subtotal_cents") or 0),
            total_cents=int(data.get("total_cents") or 0),
            fee_cents=int(data.get("fee_cents") or 0),
            delivery=dict(data.get("delivery") or {}),
            delivery_fee_cents=int(data.get("delivery_fee_cents") or 0),
            tip_cents=int(data.get("tip_cents") or 0),
            ready=data.get("ready", ""),
            promo_code=data.get("promo_code"),
        )

    @property
    def is_food(self) -> bool:
        return SERVICES[self.service_key]["kind"] == "food"

    @property
    def pickup_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def can_deliver(self) -> bool:
        return bool(SERVICES[self.service_key].get("delivery"))

    @property
    def is_delivery(self) -> bool:
        return bool(self.delivery.get("street"))

    @property
    def delivery_address(self) -> str:
        return format_delivery(self.delivery)


def format_delivery(d: dict) -> str:
    if not d or not d.get("street"):
        return ""
    street = d["street"] + (f", {d['building']}" if d.get("building") else "")
    return f"{street}, {d.get('city', '')}, {d.get('state', '')} {d.get('zip', '')}".strip()


class WoolixShop:
    def __init__(self, shop: "Shop", client: WoolixClient | None = None, cards: CardPool | None = None):
        self.shop = shop
        self._links: dict[str, dict] = {}          # Food Pickup storefront links, one per restaurant, reused
        self._checkins: dict[int, float] = {}
        self.cards = cards or CardPool(shop.db, os.getenv("CARD_POOL_KEY", "").strip())
        self._pool_level = None
        self._active: set[int] = set()   # order ids being handled right now (so reconcile never doubles up)
        self.client = client or WoolixClient(WOOLIX_API_KEY, WOOLIX_API_BASE, WOOLIX_OWNER_ID)

    @property
    def configured(self) -> bool:
        return self.client.configured

    @property
    def service_keys(self) -> list[str]:
        return list(SERVICES)

    def card_guardrails(self) -> dict:
        defaults = {
            "max_ccf_extra_cents": 250,
            "max_panda_extra_cents": 250,
            "max_habit_retail_cents": 2500,
            "daily_spend_cap_cents": 2500,
            "daily_max_orders": 15,
            "max_consecutive_failures": 2,
        }
        return {**defaults, **(self.shop.settings().get("card_guardrails") or {})}

    def card_breaker_paused(self) -> bool:
        return bool(self.shop.db.kv_get("card_breaker_paused"))

    def card_consecutive_failures(self) -> int:
        return int(self.shop.db.kv_get("card_consecutive_failures") or 0)

    def reset_card_breaker(self) -> None:
        self.shop.db.kv_set("card_breaker_paused", False)
        self.shop.db.kv_set("card_consecutive_failures", 0)
        self.shop.spawn(self.shop.refresh_dashboard_soon())

    def card_daily_usage(self) -> tuple[int, int]:
        """Return (order_count, est_card_spend_cents) for card-backed orders placed today (UTC)."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        start_ts = datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp()
        card_keys = [k for k, v in SERVICES.items() if v.get("card") and k not in sdb.ALT_OF]
        placeholders = ", ".join("?" for _ in card_keys)
        rows = self.shop.db._query(
            f"SELECT id, service, status FROM orders WHERE created_at >= ? AND service IN ({placeholders}) "
            "AND status IN (?, ?, ?)",
            (start_ts, *card_keys, sdb.ORDER_PROCESSING, sdb.ORDER_DELIVERED, sdb.ORDER_HELD),
        )
        g = self.card_guardrails()
        count = len(rows)
        spend = 0
        for r in rows:
            meta = self._load_meta(r["id"])
            if "extra_cost" in meta:
                spend += max(0, int(meta["extra_cost"] or 0))
            elif r["service"] == "panda":
                spend += int(g["max_panda_extra_cents"])
            elif r["service"] == "cheesecake":
                spend += int(g["max_ccf_extra_cents"])
        return count, spend

    def _card_limit_reason(self, service_key: str) -> str | None:
        if not SERVICES.get(service_key, {}).get("card"):
            return None
        if self.card_breaker_paused():
            return "Card-backed services are temporarily paused after repeated failures."
        g = self.card_guardrails()
        count, spend = self.card_daily_usage()
        max_orders = int(g["daily_max_orders"])
        spend_cap = int(g["daily_spend_cap_cents"])
        if max_orders > 0 and count >= max_orders:
            return f"Daily card order limit ({max_orders}) reached."
        if spend_cap > 0 and spend >= spend_cap:
            return f"Daily estimated card spend limit ({fmt(spend_cap)}) reached."
        return None

    async def _record_card_outcome(self, service_key: str, order_id: int, succeeded: bool, reason: str = "") -> None:
        if not SERVICES.get(service_key, {}).get("card"):
            return
        if succeeded:
            if self.card_consecutive_failures():
                self.shop.db.kv_set("card_consecutive_failures", 0)
            return
        streak = self.card_consecutive_failures() + 1
        self.shop.db.kv_set("card_consecutive_failures", streak)
        limit = max(1, int(self.card_guardrails()["max_consecutive_failures"]))
        if streak >= limit and not self.card_breaker_paused():
            self.shop.db.kv_set("card_breaker_paused", True)
            self.shop.spawn(self.shop.refresh_dashboard_soon())
            await self.shop.alert_owner(
                "woolix-card-breaker",
                f"\U0001f6a8 **Card services auto-paused!** {streak} consecutive card-backed order failures "
                f"(latest: order #{order_id} `{service_key}` — {reason[:160]}).\n"
                "Check your cards & Woolix, then run `/cards reset_breaker` when ready to resume.",
                cooldown=0,
            )

    def service_ready(self, service_key: str) -> bool:
        """Key set, and a payment card too (single-use pool) for the services that need one."""
        spec = SERVICES.get(service_key)
        if not spec or not self.configured:
            return False
        if not spec.get("card"):
            return True
        if self.cards.available_count() <= 0 or self.card_breaker_paused():
            return False
        return self._card_limit_reason(service_key) is None

    # ═══════════════════════════════════════════════════════════════════
    # Customer screens
    # ═══════════════════════════════════════════════════════════════════

    def _service(self, service_key: str, offer: str = OFFER_KEY) -> tuple[dict | None, dict | None]:
        s = self.shop.settings()
        svc = s["services"].get(service_key)
        off = svc["offers"].get(offer) if svc else None
        return svc, off

    def _available(self, service_key: str, offer: str = OFFER_KEY) -> tuple[bool, str]:
        s = self.shop.settings()
        svc, off = self._service(service_key, offer)
        if not s["shop_open"]:
            return False, "The shop is temporarily closed. Please try again later."
        if svc and svc.get("enabled") and svc.get("provider") == "nova":   # moved in /shopadmin -> Suppliers
            return False, ("This restaurant just switched ordering systems. Press **Order** in its channel again to start over.")
        if SERVICES.get(service_key, {}).get("offline"):
            return False, "This restaurant is temporarily unavailable on Woolix. Please try again later."
        if not is_woolix(svc) or not svc.get("enabled") or not off or not off.get("enabled"):
            return False, "That item isn't available right now."
        if not self.service_ready(service_key):
            return False, GENERIC_UNAVAILABLE
        return True, ""

    async def start(self, interaction: discord.Interaction, service_key: str) -> None:
        """Called from the service picker: ask for a ZIP code."""
        spec = SERVICES[service_key]
        svc = self.shop.settings()["services"].get(service_key) or {}
        offer = next(iter(svc.get("offers") or {OFFER_KEY: {}}))
        ok, why = self._available(service_key, offer)
        if not ok:
            if not self.service_ready(service_key):
                what = "`WOOLIX_API_KEY` is not set" if not self.configured else "supplier card payments are disabled"
                await self.shop.alert_owner(f"woolix-missing:{service_key}",
                                            f"⚠️ **Shop:** a customer tried {spec['name']} but {what}.")
            return await interaction.response.send_message(why, ephemeral=True)
        self.shop.trace("flow_start", user_id=interaction.user.id, source="woolix", service=service_key)
        if spec["kind"] == "food":
            await interaction.response.defer(ephemeral=True, thinking=True)
            return await self.food_intro(interaction, Session(service_key, user_id=interaction.user.id))
        await interaction.response.send_modal(ZipModal(Session(service_key, user_id=interaction.user.id)))

    # ── Food Pickup: storefront link -> cart code -> quote ──────────────

    async def storefront_url(self, service_key: str) -> str:
        """A storefront link for this restaurant. Links last an hour, hold 10 cart codes and Woolix allows only
        10 new ones an hour per key, so one link per restaurant is shared until it's nearly used up or expiring."""
        now = time.time()
        link = self._links.get(service_key)
        if link and link["expires_at"] - now > LINK_MIN_LEFT_SECONDS and link["handed"] < link["max_codes"] - LINK_SPARE_CODES:
            link["handed"] += 1
            return link["url"]
        try:
            fresh = await self.client.storefront_link(service_key)
        except WoolixError as exc:
            if link and link["expires_at"] - now > 120:     # rate-limited or a hiccup: the old one still works
                link["handed"] += 1
                return link["url"]
            raise exc
        self._links[service_key] = {"url": fresh["url"], "expires_at": now + fresh["expires_in"],
                                    "max_codes": fresh["max_codes"], "handed": 1}
        return fresh["url"]

    async def food_intro(self, interaction: discord.Interaction, sess: Session) -> None:
        svc, off = self._service(sess.service_key)
        try:
            url = await self.storefront_url(sess.service_key)
            self.shop.trace("storefront_link", user_id=sess.user_id, source="woolix", service=sess.service_key,
                            url=url, link_state=self._links.get(sess.service_key))
        except WoolixError as exc:
            self.shop.trace("storefront_link_failed", user_id=sess.user_id, source="woolix", level=logging.WARNING,
                            service=sess.service_key, status=exc.status, message=exc.message)
            logger.warning("Woolix storefront link failed (%s): %s", sess.service_key, exc)
            await self._api_problem(exc)
            if exc.is_rate_limited:
                await self.shop.alert_owner("woolix-links", "⚠️ **Shop:** Woolix's storefront-link limit (10 an hour) "
                                            "was reached, so Food Pickup customers are being turned away for now.",
                                            cooldown=3600)
            return await self._edit(interaction, *self._error_screen(
                "We can't open the order page right now. Please try again in a few minutes." + NOT_CHARGED, None))
        from commands.nova_shop import price_text
        e = self._header(sess)
        how_mode = "choose pickup or delivery," if sess.can_deliver else "choose pickup,"
        e.description = (f"**1.** Open the **[{svc['name']} order page]({url})**, {how_mode} pick your store "
                         "and items, then press **Get Cart Code** and copy it\n"
                         "**2.** Press **Enter cart code** below and paste it with the name for the order\n"
                         "**3.** Check the price and confirm. Your order number arrives in your DMs")
        if sess.can_deliver:
            e.description += ("\n\n\U0001f697 **Want it delivered?** Enter the address on the cart site or press "
                              "**Deliver it instead** on a pickup quote. Confirm the address and add your phone here.")
        e.add_field(name="Price", value=price_text(svc), inline=True)
        min_sub = self.food_min_subtotal(sess.service_key)
        max_tot = self.food_max_total(sess.service_key)
        limit_text = (f"{fmt(min_sub)} min – {fmt(max_tot)} max total" if min_sub and max_tot
                      else f"{fmt(max_tot)} max total" if max_tot
                      else f"{fmt(self.food_cap(sess.service_key))} subtotal before tax")
        e.add_field(name="Limit", value=limit_text, inline=True)
        e.set_footer(text="The order page link works for about an hour. Nothing is charged until you confirm.")
        view = _shop_mod().ShopView()
        view.add_item(discord.ui.Button(label="Open order page", url=url, emoji="\U0001f517"))
        view.add_item(FoodCodeButton(sess))
        view.add_item(_shop_mod().NavButton("Back", "shop", emoji="⬅️"))
        await self._edit(interaction, e, view)

    async def food_review(self, interaction: discord.Interaction, sess: Session, *, code: str | None = None,
                          first: str = "", last: str = "", slot: str | None = None,
                          delivery: dict | None = None) -> None:
        """Price a cart code (free) and show the confirm screen. The session takes the new code, name, time and
        delivery address only after the quote succeeds; until then any earlier quote is voided.

        ``delivery``: None keeps the session's choice, {} means pickup, a dict means deliver there."""
        code = code if code is not None else sess.cart_code
        slot = slot if slot is not None else sess.slot_at
        delivery = dict(sess.delivery) if delivery is None else dict(delivery)
        if not sess.can_deliver:
            delivery = {}
        pending = {"code": code, "first": first, "last": last, "slot": slot}
        sess.quoted_code = ""          # whatever happens below, the old quote no longer stands
        ok, why = self._available(sess.service_key)
        if not ok:
            return await self._edit(interaction, *self._error_screen(why, None))
        svc, off = self._service(sess.service_key)
        wants_delivery = bool(delivery.get("street") and delivery.get("phone"))
        if not wants_delivery:
            delivery = {}
        try:
            cart = await self.client.food_cart(sess.service_key, code)
            if cart.get("fulfillment") == "delivery" and not wants_delivery and sess.can_deliver:
                address = cart.get("address") or {}
                if all(address.get(k) for k in ("street", "city", "state", "zip")):
                    sess.delivery = {k: str(address[k]) for k in ("street", "city", "state", "zip", "building", "instructions", "dropoff_option") if address.get(k)}
                    return await self._edit(interaction, *self._delivery_error_screen(
                        "We found your delivery address. Confirm it and add a driver phone number below.", sess, pending, offer_pickup=False))
                # Built in the storefront's Delivery mode: we still need the address and phone from the customer.
                return await self._edit(interaction, *self._delivery_error_screen(
                    "That cart was built for **delivery**. Press **Enter delivery address** to add your address "
                    "and phone number, or build it again as Pickup." + NOT_CHARGED, sess, pending, offer_pickup=False))
            quote = await self.client.food_preview(code, slot, delivery=delivery or None)
        except WoolixError as exc:
            self.shop.trace("food_quote_failed", user_id=sess.user_id, source="woolix", level=logging.WARNING,
                            service=sess.service_key, cart_code=code, status=exc.status, message=exc.message,
                            delivery=wants_delivery)
            logger.info("Woolix food quote failed (%s): %s", sess.service_key, exc)
            await self._api_problem(exc)
            if exc.status == 404:
                text = "That cart code wasn't found or has expired. Build the cart again and copy the new code."
            elif exc.status == 400 and ("brand" in exc.message.lower() or "different" in exc.message.lower()):
                text = f"That cart code is for a different restaurant. Build it on the **{svc['name']}** order page."
            elif exc.status == 400:
                text = exc.message or "The store couldn't price that cart."
            else:
                text = "Couldn't price that cart right now. Please try again in a minute."
            if wants_delivery and exc.status == 400:
                return await self._edit(interaction, *self._delivery_error_screen(text + NOT_CHARGED, sess, pending))
            return await self._edit(interaction, *self._error_screen(text + NOT_CHARGED, None))
        if quote["total_cents"] is None or quote["subtotal_cents"] is None:
            return await self._edit(interaction, *self._error_screen("Couldn't price that cart." + NOT_CHARGED, None))
        if bool(quote.get("delivery")) != wants_delivery:
            return await self._edit(interaction, *self._delivery_error_screen(
                "The store didn't accept delivery for this cart. Try another address or pick it up instead."
                + NOT_CHARGED, sess, pending))
        if wants_delivery and quote.get("minimum_cents") and quote["subtotal_cents"] < quote["minimum_cents"]:
            return await self._edit(interaction, *self._delivery_error_screen(
                f"This store delivers orders of **{fmt(quote['minimum_cents'])}** or more (before tax); your cart is "
                f"{fmt(quote['subtotal_cents'])}. Add something and copy the new code, or pick it up instead."
                + NOT_CHARGED, sess, pending))
        min_sub = self.food_min_subtotal(sess.service_key)
        if min_sub and (quote.get("subtotal_cents") or 0) < min_sub:
            return await self._edit(interaction, *self._error_screen(
                f"That subtotal is **{fmt(quote['subtotal_cents'])}**, below the {fmt(min_sub)} minimum. "
                "Add something and copy the new code." + NOT_CHARGED, None))
        max_tot = self.food_max_total(sess.service_key)
        if max_tot and (quote.get("total_cents") or 0) > max_tot:
            return await self._edit(interaction, *self._error_screen(
                f"That order total is **{fmt(quote['total_cents'])}** (incl. tax/fees), over the {fmt(max_tot)} limit. "
                "Remove something and copy the new code." + NOT_CHARGED, None))
        cap = self.food_cap(sess.service_key)
        if (quote.get("subtotal_cents") or 0) > cap:
            extra = " before tax"
            return await self._edit(interaction, *self._error_screen(
                f"That subtotal is **{fmt(quote['subtotal_cents'])}**{extra}, over the {fmt(cap)} limit. "
                "Remove something and copy the new code." + NOT_CHARGED, None))
        if not quote["open"] and not slot:
            what = "delivery" if wants_delivery else "pickup"
            return await self._edit(interaction, *self._error_screen(
                f"That store isn't taking {what} orders right now. Try a time later today." + NOT_CHARGED, None))
        sess.cart_code, sess.slot_at, sess.slot_label = code, slot, slot
        sess.delivery = delivery
        sess.delivery_fee_cents = (quote.get("delivery_fee_cents") or 0) + (quote.get("service_fee_cents") or 0) \
            if wants_delivery else 0
        sess.tip_cents = (quote.get("tip_cents") or 0) if wants_delivery else 0
        if first:
            sess.first_name, sess.last_name = first, last
        sess.items = cart["items"]
        sess.store_label = quote["store"] or "—"
        sess.subtotal_cents, sess.total_cents = quote["subtotal_cents"], quote["total_cents"]
        sess.fee_cents = food_cost_cents(sess.subtotal_cents)
        sess.ready = quote["ready"]
        sess.item_name = ", ".join(f"{i['quantity']}× {i['name']}" for i in sess.items)[:300] or "Your cart"
        sess.quoted_code = code
        self.shop.trace("food_quoted", user_id=sess.user_id, source="woolix", cart={k: v for k, v in cart.items() if k != "address"}, quote=quote,
                        price_cents=self.price_for(sess, off), **sess.summary())
        await self.show_confirm(interaction, sess)

    async def requote_food(self, sess: Session) -> str | None:
        """Right before charging: the cart must still be the one that was priced. Returns why not, or None.
        (A storefront cart could in principle be edited after its code was quoted.)"""
        if not sess.cart_code or sess.cart_code != sess.quoted_code or sess.total_cents is None:
            return "Please enter your cart code again so we can price it."
        try:
            quote = await self.client.food_preview(sess.cart_code, sess.slot_at, delivery=sess.delivery or None)
        except WoolixError as exc:
            logger.info("Woolix food re-quote failed (%s): %s", sess.service_key, exc)
            if sess.is_delivery and exc.status == 400:
                sess.quoted_code = ""
                return (exc.message or "The store can't deliver this order right now.") + \
                    " Enter the code again to re-check, or pick it up instead."
            return ("That cart code has expired. Build the cart again and enter the new code." if exc.status == 404
                    else "Couldn't re-check that cart right now. Please try again in a minute.")
        min_sub = self.food_min_subtotal(sess.service_key)
        max_tot = self.food_max_total(sess.service_key)
        cap = self.food_cap(sess.service_key)
        if quote["total_cents"] is None or (quote.get("subtotal_cents") or 0) > cap:
            return f"That cart is now over the {fmt(cap)} limit."
        if min_sub and (quote.get("subtotal_cents") or 0) < min_sub:
            return f"That cart is now below the {fmt(min_sub)} minimum."
        if max_tot and (quote.get("total_cents") or 0) > max_tot:
            return f"That order total is now over the {fmt(max_tot)} limit."
        if sess.is_delivery and (sess.delivery_fee_cents != (quote.get("delivery_fee_cents") or 0) + (quote.get("service_fee_cents") or 0)
                                 or sess.tip_cents != (quote.get("tip_cents") or 0)):
            sess.quoted_code = ""
            return "Delivery charges changed. Please review the cart again."
        if sess.is_delivery != bool(quote.get("delivery")):
            sess.quoted_code = ""
            return "The store is no longer accepting delivery for this cart. Enter the code again to re-check."
        self.shop.trace("food_requote", user_id=sess.user_id, source="woolix", cart_code=sess.cart_code, quote=quote,
                        quoted_total_cents=sess.total_cents, quoted_subtotal_cents=sess.subtotal_cents)
        if quote["total_cents"] != sess.total_cents or quote["subtotal_cents"] != sess.subtotal_cents:
            sess.quoted_code = ""
            return (f"That cart's total changed from {fmt(sess.total_cents)} to {fmt(quote['total_cents'])}. "
                    "Please enter the code again to see the new price.")
        return None

    async def _edit(self, interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View | None) -> None:
        await interaction.edit_original_response(embed=embed, view=view)

    def _header(self, sess: Session, title_suffix: str = "") -> discord.Embed:
        svc, _off = self._service(sess.service_key, sess.offer)
        e = discord.Embed(title=f"{svc.get('emoji', '')} {svc['name']}{title_suffix}".strip(), color=_shop_mod().COLOR_SHOP)
        bal = self.shop.db.get_balance(sess.user_id)
        pct = next((o for o in svc['offers'].values() if o.get('enabled') and o.get('percent') is not None), None)
        prices = sorted({o['price_cents'] for o in svc['offers'].values() if o.get('enabled')})
        price = (f"{float(pct['percent']):g}% of the total" if pct else fmt(prices[0]) if len(prices) == 1
                 else f"{fmt(prices[0])} – {fmt(prices[-1])}" if prices else '—')
        e.set_footer(text=f"Price {price} · Wallet {fmt(bal)}")
        return e

    def food_cap(self, service_key: str | None = None):
        cap = min(20000, int(self.shop.settings().get("food_cap", FOOD_MAX_TOTAL_CENTS)))
        brand_cap = SERVICES.get(service_key, {}).get("max_subtotal_cents") if service_key else None
        return min(cap, int(brand_cap)) if isinstance(brand_cap, int) and brand_cap > 0 else cap

    def food_min_subtotal(self, service_key: str | None = None) -> int | None:
        val = SERVICES.get(service_key, {}).get("min_subtotal_cents") if service_key else None
        return int(val) if isinstance(val, int) and val > 0 else None

    def food_max_total(self, service_key: str | None = None) -> int | None:
        val = SERVICES.get(service_key, {}).get("max_total_cents") if service_key else None
        return int(val) if isinstance(val, int) and val > 0 else None

    def price_for(self, sess: Session, off: dict) -> int:
        """What the customer pays: the offer's price, or for Food Pickup a share of the total (never below cost)."""
        if off.get("percent") is not None:
            fees = sess.delivery_fee_cents + sess.tip_cents
            price = max(int(off.get("price_cents") or 0), math.ceil((sess.total_cents - fees) * float(off["percent"]) / 100))
            return max(price + fees, sess.fee_cents + off.get("margin_cents", 0), 1)
        return max(off["price_cents"], max(sess.fee_cents, off.get("cost_cents", 0)) + off.get("margin_cents", 0))

    def _error_screen(self, text: str, sess: Session | None, *, retry_zip: bool = False) -> tuple[discord.Embed, discord.ui.View]:
        e = discord.Embed(title="❌ Couldn't continue", description=text, color=_shop_mod().COLOR_ERR)
        view = _shop_mod().ShopView()
        if retry_zip and sess is not None:
            view.add_item(ChangeZipButton(sess))
        if sess is not None:
            partner = sdb.partner_key(sess.service_key)
            p_svc = self.shop.settings()["services"].get(partner) if partner else None
            if partner and p_svc and p_svc.get("enabled") and self.shop.service_ready(partner, p_svc):
                view.add_item(TryPartnerButton(partner, p_svc["name"]))
        view.add_item(_shop_mod().NavButton("Shop", "shop", emoji="\U0001f6d2"))
        return e, view

    def _delivery_error_screen(self, text: str, sess: Session, pending: dict, *,
                               offer_pickup: bool = True) -> tuple[discord.Embed, discord.ui.View]:
        """A delivery quote failed: try another address, or fall back to pickup with the same cart."""
        e = discord.Embed(title="\U0001f697 Couldn't set up delivery", description=text, color=_shop_mod().COLOR_ERR)
        view = _shop_mod().ShopView()
        saved = sess.delivery.get("street") and not sess.delivery.get("phone")
        if saved:
            e.title = "Confirm your delivery address"
            e.color = _shop_mod().COLOR_INFO
            e.add_field(name="From your cart", value=sess.delivery_address[:1024])
        view.add_item(DeliveryButton(sess, pending, label="Confirm address and add phone" if saved else "Enter delivery address"))
        if offer_pickup:
            view.add_item(PickupInsteadButton(sess, pending))
        view.add_item(_shop_mod().NavButton("Shop", "shop", emoji="\U0001f6d2"))
        return e, view

    async def show_stores(self, interaction: discord.Interaction, sess: Session) -> None:
        try:
            stores = await self.client.stores(sess.service_key, sess.zip)
        except WoolixError as exc:
            self.shop.trace("stores_failed", user_id=sess.user_id, source="woolix", level=logging.WARNING,
                            service=sess.service_key, zip=sess.zip, status=exc.status, message=exc.message)
            logger.warning("Woolix stores failed (%s): %s", sess.service_key, exc)
            if exc.status == 400:
                text = f"**{sess.zip}** isn't a ZIP code we can search, or no store there is open for pickup."
                return await self._edit(interaction, *self._error_screen(text, sess, retry_zip=True))
            await self._api_problem(exc)
            return await self._edit(interaction, *self._error_screen(
                "Couldn't look up stores right now. Please try again in a minute.", sess, retry_zip=True))
        sess.stores = stores
        self.shop.trace("stores_listed", user_id=sess.user_id, source="woolix", service=sess.service_key, zip=sess.zip,
                        count=len(stores), stores=[f"{st['id']} {st['label']}" for st in stores[:10]])
        if not stores:
            return await self._edit(interaction, *self._error_screen(
                f"No open stores found near **{sess.zip}** right now.", sess, retry_zip=True))
        e = self._header(sess)
        e.description = f"Nearest open stores to **{sess.zip}**. Pick where you'll pick it up."
        for st in stores[:10]:
            e.add_field(name=st["label"][:256], value=st["detail"] or "​", inline=False)
        view = _shop_mod().ShopView()
        view.add_item(StorePicker(sess))
        view.add_item(ChangeZipButton(sess))
        view.add_item(_shop_mod().NavButton("Back", "shop", emoji="⬅️"))
        await self._edit(interaction, e, view)

    async def after_store(self, interaction: discord.Interaction, sess: Session) -> None:
        kind = SERVICES[sess.service_key]["kind"]
        try:
            if kind in ("habit", "cheesecake"):
                g = self.card_guardrails()
                items = await self.client.pickup_items(
                    sess.service_key, sess.store, sess.zip,
                    max_ccf_extra_cents=int(g["max_ccf_extra_cents"]),
                    max_habit_retail_cents=int(g["max_habit_retail_cents"]),
                )
                if not items:
                    return await self._edit(interaction, *self._error_screen(
                        "No eligible items within our price guardrails here. Try another store.", sess, retry_zip=True))
                return await self._show_items(interaction, sess, items, "Choose an item for in-store pickup.")
            if kind == "taco":
                items = [dict(i) for i in TACO_ITEMS]
                return await self._show_items(interaction, sess, items, "Pick your item. Not every store carries every item.")
            if kind == "kfc":
                items = self._priced(sess, await self.client.kfc_rewards(sess.store))
                if not items:
                    return await self._edit(interaction, *self._error_screen(
                        "That store has nothing available right now. Try another store.", sess, retry_zip=True))
                return await self._show_items(interaction, sess, items, "Pick your item. It's for carry-out.")
            if kind == "wb":
                items, sess.pickup_method = await self.client.wb_menu(sess.store)
                if not items:
                    return await self._edit(interaction, *self._error_screen(
                        "That restaurant isn't offering this right now. Try another one.", sess, retry_zip=True))
                return await self._show_items(interaction, sess, items, "Pick your sandwich.")
            if kind == "phut":
                items = await self.client.phut_combos()
                return await self._show_items(interaction, sess, items, "Pick your topping (Personal Pan Pizza).")
            if kind == "nbc":
                items = await self.client.nbc_menu(sess.store)
                if not items:
                    return await self._edit(interaction, *self._error_screen(
                        "That bakery has no eligible flavors in stock right now. Try another one.", sess, retry_zip=True))
                return await self._show_items(interaction, sess, items, "Pick your Bundtlet flavor. It's ready at the "
                                              "bakery's next pickup time.")
            if kind == "cfa":
                items = self._priced(sess, await self.client.cfa_rewards())
                if not items:
                    return await self._edit(interaction, *self._error_screen(
                        "Nothing is available from Chick-fil-A right now. Please try again later.", sess, retry_zip=True))
                return await self._show_items(interaction, sess, items, "Pick your item from today's catalog. "
                                              "It's for carry-out.")
            if kind == "7brew":
                sess.cats = await self.client.sevenbrew_menu(sess.store)
                if not sess.cats:
                    return await self._edit(interaction, *self._error_screen(
                        "That stand has no drinks available right now. Try another one.", sess, retry_zip=True))
                cats = [{"id": c["id"], "name": c["name"], "count": len(c["drinks"])} for c in sess.cats]
                return await self._show_categories(interaction, sess, cats)
            if kind == "dbros":
                cats = await self.client.categories(sess.store)
                if not cats:
                    return await self._edit(interaction, *self._error_screen(
                        "That store has no reward-eligible drinks right now. Try another store.", sess, retry_zip=True))
                return await self._show_categories(interaction, sess, cats)
            g = self.card_guardrails()
            menu = await self.client.menu(sess.service_key, sess.store, max_extra_cents=int(g["max_panda_extra_cents"]))
            items = self._priced(sess, menu["options"])
            if not items:
                return await self._edit(interaction, *self._error_screen(
                    "That store has nothing available right now. Try another store.", sess, retry_zip=True))
            if SERVICES[sess.service_key].get("extras"):
                if not menu["extras"]:
                    return await self._edit(interaction, *self._error_screen(
                        "That store isn't offering this right now. Try another store.", sess, retry_zip=True))
                sess.extras = menu["extras"]
            await self._show_items(interaction, sess, items, "Pick your item.")
        except WoolixError as exc:
            logger.warning("Woolix menu failed (%s): %s", sess.service_key, exc)
            await self._api_problem(exc)
            await self._edit(interaction, *self._error_screen("Couldn't load that store's menu. Please try again.", sess,
                                                              retry_zip=True))

    async def _show_categories(self, interaction: discord.Interaction, sess: Session, cats: list[dict]) -> None:
        e = self._header(sess)
        e.description = f"**{sess.store_label}**\nPick a drink category."
        view = _shop_mod().ShopView()
        view.add_item(CategoryPicker(sess, cats))
        view.add_item(BackToStoresButton(sess))
        await self._edit(interaction, e, view)

    async def show_products(self, interaction: discord.Interaction, sess: Session) -> None:
        if SERVICES[sess.service_key]["kind"] == "7brew":
            cat = next((c for c in sess.cats if c["id"] == sess.category_id), None)
            sess.drinks = cat["drinks"] if cat else []
            if not sess.drinks:
                return await self._edit(interaction, *self._error_screen("No drinks in that category.", sess, retry_zip=True))
            items = [{"id": d["id"], "name": d["name"]} for d in sess.drinks]
            return await self._show_items(interaction, sess, items, "Pick your drink.")
        try:
            products = await self.client.products(sess.store, sess.category_id)
        except WoolixError as exc:
            logger.warning("Woolix products failed: %s", exc)
            await self._api_problem(exc)
            return await self._edit(interaction, *self._error_screen("Couldn't load drinks. Please try again.", sess, retry_zip=True))
        if not products:
            return await self._edit(interaction, *self._error_screen("No reward-size drinks in that category.", sess,
                                                                     retry_zip=True))
        await self._show_items(interaction, sess, products, "Pick your drink (Medium).")

    async def _show_items(self, interaction: discord.Interaction, sess: Session, items: list[dict], blurb: str,
                          page: int = 0) -> None:
        """Up to 25 items per page (a Discord select's limit), with Prev / Next for long menus like 7 Brew's."""
        pages = max(1, math.ceil(len(items) / 25))
        page = max(0, min(page, pages - 1))
        sess.listing, sess.page = items, page
        shown = items[page * 25:(page + 1) * 25]
        e = self._header(sess)
        e.description = f"**{sess.store_label}**\n{blurb}"
        if pages > 1:
            e.description += f"\n*Page {page + 1} of {pages} ({len(items)} in all).*"
        view = _shop_mod().ShopView()
        view.add_item(ItemPicker(sess, shown))
        if pages > 1:
            view.add_item(PageButton(sess, blurb, -1, disabled=page == 0))
            view.add_item(PageButton(sess, blurb, +1, disabled=page >= pages - 1))
        view.add_item(BackToStoresButton(sess))
        await self._edit(interaction, e, view)

    async def show_variants(self, interaction: discord.Interaction, sess: Session) -> None:
        drink = next((d for d in sess.drinks if d["id"] == sess.item_id), None)
        sess.variants = drink["variants"] if drink else []
        if len(sess.variants) == 1:
            sess.option_id, sess.variant_label = sess.variants[0]["id"], sess.variants[0]["label"]
            return await self.show_confirm(interaction, sess)
        if not sess.variants:
            return await self._edit(interaction, *self._error_screen("That drink isn't available.", sess, retry_zip=True))
        e = self._header(sess)
        e.description = f"**{sess.store_label}**\n{sess.item_name}\nHow do you want it?"
        view = _shop_mod().ShopView()
        view.add_item(VariantPicker(sess))
        view.add_item(BackToStoresButton(sess))
        await self._edit(interaction, e, view)

    def _priced(self, sess: Session, items: list[dict]) -> list[dict]:
        """Drop items whose price tier is switched off; with several tiers, show each item's price."""
        svc, _ = self._service(sess.service_key)
        multi = len(svc["offers"]) > 1
        out = []
        for item in items:
            off = svc["offers"].get(offer_key(sess.service_key, item["id"], item.get("tier", "")))
            if not off or not off.get("enabled"):
                continue
            desc = " · ".join(x for x in ((fmt(off["price_cents"]) if multi else None), item.get("desc")) if x)
            out.append({**item, "desc": desc or None})
        return out

    async def show_extras(self, interaction: discord.Interaction, sess: Session) -> None:
        e = self._header(sess)
        e.description = f"**{sess.store_label}**\n{sess.item_name}\nPick your side. It's included in the price."
        view = _shop_mod().ShopView()
        view.add_item(ExtraPicker(sess, sess.extras[:25]))
        view.add_item(BackToStoresButton(sess))
        await self._edit(interaction, e, view)

    async def after_item(self, interaction: discord.Interaction, sess: Session) -> None:
        if SERVICES[sess.service_key]["kind"] == "7brew" and not sess.variant_label:
            return await self.show_variants(interaction, sess)
        if SERVICES[sess.service_key]["kind"] != "simple":
            return await self.show_confirm(interaction, sess)
        if SERVICES[sess.service_key].get("extras") and not sess.extra_id:
            return await self.show_extras(interaction, sess)
        try:
            slots = await self.client.slots(sess.service_key, sess.zip, sess.store)
        except WoolixError as exc:
            logger.warning("Woolix slots failed: %s", exc)
            await self._api_problem(exc)
            return await self._edit(interaction, *self._error_screen("Couldn't load pickup times. Please try again.", sess,
                                                                     retry_zip=True))
        if not slots:
            return await self._edit(interaction, *self._error_screen(
                "No pickup times are available right now. Please try again later.", sess))
        e = self._header(sess)
        e.description = f"**{sess.store_label}**\n{sess.item_name}\nWhen do you want to pick it up?"
        view = _shop_mod().ShopView()
        view.add_item(SlotPicker(sess, slots[:25]))
        view.add_item(BackToStoresButton(sess))
        await self._edit(interaction, e, view)

    def price_breakdown_for(self, sess: Session, off: dict, user_id: int | None = None,
                            guild: discord.Guild | None = None):
        """Base price + retention discounts on the food portion only (delivery fee & tip pass through untouched)."""
        fees = sess.delivery_fee_cents + sess.tip_cents
        total_base = self.price_for(sess, off)
        food_base = max(1, total_base - fees)
        food_floor = max(sess.fee_cents, off.get("cost_cents", 0)) + off.get("margin_cents", 0)
        uid = user_id if user_id is not None else sess.user_id
        promo = None
        if sess.promo_code:
            promo, _ = validate_promo(self.shop.db, sess.promo_code, uid, sess.service_key, food_base)
        is_vip = self.shop.is_vip(uid, guild) if uid else False
        bd = compute_price_breakdown(
            self.shop.settings(), food_base, food_floor, service_key=sess.service_key, is_vip=is_vip, promo=promo,
        )
        bd.base_cents = food_base + fees
        bd.final_cents = bd.final_cents + fees
        return bd

    def confirm_screen(self, user_id: int, sess: Session, note: str | None = None) -> tuple[discord.Embed, discord.ui.View]:
        shop_mod = _shop_mod()
        svc, off = self._service(sess.service_key, sess.offer)
        bd = self.price_breakdown_for(sess, off, user_id=user_id)
        price = bd.final_cents
        balance = self.shop.db.get_balance(user_id)
        e = discord.Embed(title="\U0001f9fe Confirm your order", color=shop_mod.COLOR_SHOP)
        if note:
            e.description = note
        e.add_field(name="Service", value=f"{svc.get('emoji', '')} {svc['name']}".strip(), inline=True)
        if sess.is_food:
            e.add_field(name="Items", value="\n".join(f"{i['quantity']}× {i['name']}" for i in sess.items)[:1024] or "—",
                        inline=False)
        else:
            item = sess.item_name + (f" ({sess.variant_label})" if sess.variant_label else "")
            e.add_field(name="Item", value=item or "—", inline=True)
        if sess.extra_name:
            e.add_field(name="Side", value=sess.extra_name, inline=True)
        e.add_field(name="Store", value=sess.store_label or "—", inline=False)
        if sess.is_food and sess.is_delivery:
            phone = sess.delivery.get("phone", "")
            e.add_field(name="\U0001f697 Deliver to", value=f"{sess.delivery_address}\n\U0001f4de ···{phone[-4:]}"[:1024],
                        inline=False)
            e.add_field(name="Delivery fee", value=fmt(sess.delivery_fee_cents), inline=True)
            e.add_field(name="Driver tip", value=fmt(sess.tip_cents), inline=True)
        elif sess.is_food and sess.can_deliver:
            e.add_field(name="Fulfillment", value="\U0001f3ea Pickup (or press **Deliver it instead**)", inline=False)
        if sess.slot_label:
            label = "Delivery time" if sess.is_delivery else "Pickup time"
            e.add_field(name=label, value=sess.slot_label, inline=True)
        elif sess.ready:
            e.add_field(name="Ready", value=sess.ready, inline=True)
        e.add_field(name="Name on order", value=sess.pickup_name or "Random", inline=True)
        if sess.is_food:
            e.add_field(name="Menu price" + (" (with fees & tip)" if sess.is_delivery else ""),
                        value=f"~~{fmt(sess.total_cents)}~~", inline=True)
            if sess.total_cents > price:
                e.add_field(name="You save", value=f"**{fmt(sess.total_cents - price)}**", inline=True)
        if bd.discount_cents > 0:
            e.add_field(name="Discounts", value=f"-{fmt(bd.discount_cents)} ({', '.join(bd.labels)})", inline=True)
        e.add_field(name="Price", value=f"**{fmt(price)}**", inline=True)
        e.add_field(name="Wallet", value=fmt(balance), inline=True)
        view = shop_mod.ShopView()
        if balance >= price:
            e.add_field(name="After purchase", value=fmt(balance - price), inline=True)
            view.add_item(ConfirmOrderButton(sess, price))
        else:
            s = self.shop.settings()
            shortfall = price - balance
            topup = max(shortfall, s["topup_min_cents"])
            e.color = shop_mod.COLOR_WARN
            e.add_field(name="You need", value=f"**{fmt(shortfall)}** more", inline=True)
            cs = self.shop.db.create_checkout_session(
                user_id, "woolix", sess.service_key, sess.to_payload(), price,
            )
            intent = {"session_id": cs["id"], "service": sess.service_key, "offer": sess.offer, "qty": 1}
            if topup <= s["topup_max_cents"]:
                view.add_item(shop_mod.TopUpForOrderButton(topup, intent))
            else:
                view.add_item(shop_mod.NavButton("Top up", "topup", emoji="➕",
                                                 style=discord.ButtonStyle.primary, intent=intent))
            e.set_footer(text="Your order is saved! After topping up, press Continue Checkout in your DM.")
        if not sess.is_food:     # Food Pickup already asked for the name with the cart code
            view.add_item(PickupNameButton(sess))
        elif sess.can_deliver and sess.is_delivery:
            view.add_item(DeliveryButton(sess, label="Change address"))
            view.add_item(PickupInsteadButton(sess))
            view.add_item(TipPicker(sess))
            view.add_item(DropoffPicker(sess))
        elif sess.can_deliver:
            view.add_item(DeliveryButton(sess))
        if self.shop.db.has_active_promos():
            view.add_item(ApplyPromoWoolixButton(sess))
        view.add_item(BackToStoresButton(sess))
        return e, view

    async def resume_session(self, interaction: discord.Interaction, service_key: str, payload: dict) -> None:
        """Restore a saved Woolix checkout after a top-up, re-verify availability/price, and ask to confirm."""
        sess = Session.from_payload(interaction.user.id, payload)
        if sess.is_food and sess.cart_code:
            await interaction.edit_original_response(
                embed=discord.Embed(title="⏳ Re-checking your cart…", color=_shop_mod().COLOR_INFO), view=None)
            return await self.food_review(interaction, sess, code=sess.cart_code, first=sess.first_name,
                                          last=sess.last_name, slot=sess.slot_at, delivery=sess.delivery or {})
        ok, why = self._available(sess.service_key, sess.offer)
        if not ok:
            embed, view = self._error_screen(format_error_message(why, charged=False, next_step="Browse the shop for alternatives."), sess)
            return await interaction.edit_original_response(embed=embed, view=view)
        embed, view = self.confirm_screen(interaction.user.id, sess,
                                          note="\u2705 Payment received! Review your order and press **Confirm order**.")
        await interaction.edit_original_response(embed=embed, view=view)

    async def show_confirm(self, interaction: discord.Interaction, sess: Session, note: str | None = None) -> None:
        self.shop.trace("confirm_shown", user_id=sess.user_id, source="woolix", note=note, **sess.summary())
        embed, view = self.confirm_screen(interaction.user.id, sess, note)
        await self._edit(interaction, embed, view)

    # ═══════════════════════════════════════════════════════════════════
    # Placing the order
    # ═══════════════════════════════════════════════════════════════════

    async def _api_problem(self, exc: WoolixError) -> None:
        """Tell the owner about problems only they can fix (bad key, no credits)."""
        if exc.is_auth:
            await self.shop.alert_owner("woolix-auth", f"\U0001f6a8 **Shop:** Woolix rejected the API key (`{exc.message}`). "
                                        "Check `WOOLIX_API_KEY`.", cooldown=3600)
        elif exc.is_low_credits:
            await self.shop.alert_owner("woolix-credits", "\U0001f6a8 **Shop:** Woolix says you are out of credits. "
                                        "Top up your Woolix account; orders are being refunded.", cooldown=900)

    async def confirm_order(self, interaction: discord.Interaction, sess: Session, expected_price: int) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Placing your order…", color=_shop_mod().COLOR_INFO), view=None)

        async def progress(step: str) -> None:
            await interaction.edit_original_response(
                embed=discord.Embed(title="⏳ Placing your order…", description=step[:200], color=_shop_mod().COLOR_INFO))

        outcome = await self.place(interaction.user, sess, expected_price, on_step=progress)
        await self._show_outcome(interaction, sess, outcome)

    async def place(self, user, sess: Session, expected_price: int | None = None, *, on_step=None) -> "WoolixOutcome":
        self.shop.trace("purchase_requested", user_id=user.id, source="woolix", expected_price_cents=expected_price,
                        wallet_cents=self.shop.db.get_balance(user.id), **sess.summary())
        out = await self._place(user, sess, expected_price, on_step=on_step)
        self.shop.trace_outcome(out, user.id, "woolix")
        return out

    async def _place(self, user, sess: Session, expected_price: int | None = None, *, on_step=None) -> "WoolixOutcome":
        shop_mod = _shop_mod()
        Outcome = WoolixOutcome
        offer = sess.offer
        ok, why = self._available(sess.service_key, offer)
        if not ok:
            return Outcome(False, "Unavailable", why if "charged" in why else why + NOT_CHARGED)
        if self.shop.draining:
            return Outcome(False, "Updating", shop_mod.UPDATING_MESSAGE)
        svc, off = self._service(sess.service_key, offer)
        if SERVICES.get(sess.service_key, {}).get("card"):
            limit_why = self._card_limit_reason(sess.service_key)
            if limit_why:
                return Outcome(False, "Temporarily paused", GENERIC_UNAVAILABLE)
        if sess.service_key in ("habit", "cheesecake"):
            try:
                g = self.card_guardrails()
                menu = await self.client.pickup_items(
                    sess.service_key, sess.store, sess.zip,
                    max_ccf_extra_cents=int(g["max_ccf_extra_cents"]),
                    max_habit_retail_cents=int(g["max_habit_retail_cents"]),
                )
            except WoolixError:
                return Outcome(False, "Menu unavailable", "Please check your item again." + NOT_CHARGED)
            if not any(row["id"] == sess.item_id and row.get("extra_id", "") == sess.extra_id
                       and row["cost"] == sess.fee_cents and row.get("retail", 0) == sess.total_cents for row in menu):
                return Outcome(False, "Menu changed", "Please choose your item again." + NOT_CHARGED)
            if sess.service_key == "cheesecake":
                # Free dry-run validates live Birthday Slice discount & exact card total before charging anything.
                try:
                    dry_job = await self.client.place_order(
                        "cheesecake", sess.selection(), submit=False,
                        first_name=sess.first_name, last_name=sess.last_name,
                    )
                    dry_snap = await self.client.wait_for_order("cheesecake", dry_job, timeout=60, interval=3)
                except WoolixError:
                    return Outcome(False, "Quote unavailable", "Couldn't verify live Cheesecake Factory pricing right now." + NOT_CHARGED)
                if dry_snap.get("status") not in ("dry_run", "confirmed"):
                    err = dry_snap.get("error") or "This store couldn't validate the Birthday Slice offer right now."
                    return Outcome(False, "Unavailable", f"{err}{NOT_CHARGED}")
                from utils.woolix_client import _price_cents
                raw_total = (dry_snap.get("receipt") or {}).get("total")
                live_extra_cents = _price_cents(raw_total) if raw_total not in (None, "") else None
                if live_extra_cents is not None:
                    cap = int(g["max_ccf_extra_cents"])
                    if live_extra_cents > cap:
                        return Outcome(
                            False, "Price above limit",
                            f"This store's live total ({fmt(live_extra_cents)}) exceeds our safety limit ({fmt(cap)}). Try another location." + NOT_CHARGED,
                        )
                    sess.fee_cents = 48 + live_extra_cents
                    self.shop.trace("ccf_dry_run_ok", user_id=user.id, source="woolix",
                                    live_total_cents=live_extra_cents, cap_cents=cap)
        if sess.is_food:
            problem = await self.requote_food(sess)
            if problem:
                return Outcome(False, "Cart changed", problem + NOT_CHARGED)
        bd = self.price_breakdown_for(sess, off, user_id=user.id)
        price = bd.final_cents
        if expected_price is not None and price != expected_price:
            return Outcome(False, "Price changed", f"The price just changed to **{fmt(price)}**. Please review your order again."
                           + NOT_CHARGED, reconfirm=True)
        lock = self.shop.user_locks[user.id]
        if lock.locked():
            return Outcome(False, "Please wait", "You already have a purchase in progress.")
        async with lock:
            balance = self.shop.db.get_balance(user.id)
            if balance < price:
                return Outcome(False, "Not enough funds", f"This costs **{fmt(price)}** but your wallet has **{fmt(balance)}**.",
                               reconfirm=True)
            # Critical from the charge until the job id is saved: after that, reconcile() finishes it even
            # across a restart, so a deploy doesn't have to wait out the (up to 4 min) live poll.
            release = self.shop.enter_critical()
            try:
                if self.shop.draining:
                    return Outcome(False, "Updating", shop_mod.UPDATING_MESSAGE)
                list_price = sess.total_cents if sess.is_food and sess.total_cents > 0 else bd.base_cents
                order = self.shop.db.create_order_and_charge(
                    user.id, sess.service_key, offer, 1, price, provider="woolix",
                    list_price_cents=list_price,
                    discount_cents=bd.discount_cents,
                    promo_code=bd.promo_code,
                )
                if order is None:
                    return Outcome(False, "Not enough funds", "Your wallet or promo code changed. Please review your order again.",
                                   reconfirm=True)
                self._active.add(order["id"])
                try:
                    return await self._place_order(order, user, sess, svc, offer, on_step, release=release)
                finally:
                    self._active.discard(order["id"])
            finally:
                release()


    async def _place_order(self, order: dict, user, sess: Session, svc: dict, offer: str, on_step,
                           release=lambda: None) -> "WoolixOutcome":
        Outcome = WoolixOutcome
        card = None
        if SERVICES[sess.service_key].get("card"):
            try:
                card = self.cards.reserve(order["id"])
            except OSError:
                # No supplier call has happened. Pause instead of risking a second submission.
                self.cards.locked = True
                card = None
            try:
                await self.check_pool()
            except Exception:
                logger.exception("Card inventory notification failed")
            if card is None:
                return await self._fail_order(order, user, svc, WoolixError(403, "no payment card available"))
        self.shop.trace("supplier_submit", order_id=order["id"], user_id=user.id, source="woolix",
                        service=sess.service_key, selection=sess.selection(), pickup_name=sess.pickup_name,
                        card=(f"pool card #{card['id']} ending {str(card.get('number', ''))[-4:]}" if card and card.get("id")
                              else None))
        try:
            job_id = await self.client.place_order(sess.service_key, sess.selection(), submit=True,
                                                   first_name=sess.first_name, last_name=sess.last_name, card=card)
        except WoolixError as exc:
            self.shop.trace("supplier_rejected", order_id=order["id"], user_id=user.id, source="woolix",
                            level=logging.WARNING, status=exc.status, code=exc.code, message=exc.message,
                            ambiguous=exc.is_ambiguous, payload=getattr(exc, "payload", None))
            if card is not None:
                # Never reuse credentials after a submission attempt.
                self.cards.mark(card["id"], cp.BURNED)
            await self._api_problem(exc)
            return await self._fail_order(order, user, svc, exc)
        except BaseException:
            if card is not None:
                self.cards.mark(card["id"], cp.BURNED)
            raise
        finally:
            card = card and {"id": card["id"]}   # drop the card number from memory as soon as it's been sent
        if card is not None:
            self.cards.mark(card["id"], cp.USED)
        self.shop.db.set_order_tracking(order["id"], [job_id])
        self.shop.trace("supplier_accepted", order_id=order["id"], source="woolix", job_id=job_id)
        meta = {"store": sess.store_label, "item": sess.item_name + (f" ({sess.variant_label})" if sess.variant_label else ""),
                "slot": sess.slot_label or sess.ready, "extra": sess.extra_name, "zip": sess.zip, "job_id": job_id,
                "pickup_name": sess.pickup_name}
        if sess.service_key in ("habit", "cheesecake"):
            meta.update(fee_cents=sess.fee_cents)
            if sess.service_key == "cheesecake":
                meta["extra_cost"] = max(0, sess.fee_cents - 48)
        if sess.service_key == "panda" and sess.extra_id:
            extra_row = next((x for x in sess.extras if str(x.get("id")) == str(sess.extra_id)), None)
            if extra_row and extra_row.get("price_cents") is not None:
                meta["extra_cost"] = int(extra_row["price_cents"])
        if sess.is_food:
            meta.update(cart_code=sess.cart_code, fee_cents=sess.fee_cents, items=sess.items)
            if sess.is_delivery:
                meta.update(deliver_to=sess.delivery_address)
        self._remember_meta(order["id"], meta)   # so a restart mid-poll can still build the receipt
        release()                                # recoverable from here on: a deploy no longer has to wait
        steps = []

        async def step(text):
            steps.append(text)
            self.shop.trace("supplier_progress", order_id=order["id"], source="woolix", level=logging.DEBUG, step=text)
            if on_step:
                await on_step(text)
        try:
            snap = await self.client.wait_for_order(sess.service_key, job_id, timeout=LIVE_WAIT_SECONDS, on_step=step)
        except WoolixError as exc:   # 404 for a job id we were just given is unexplained: staff decide
            self.shop.trace("supplier_poll_error", order_id=order["id"], source="woolix", level=logging.WARNING,
                            status=exc.status, message=exc.message, steps=steps)
            return await self._fail_order(order, user, svc, exc, hold=True)
        self.shop.trace("supplier_result", order_id=order["id"], source="woolix", status=snap.get("status"),
                        steps=steps, snapshot=snap)
        if snap.get("status") not in FINAL_STATUSES:
            self.shop.spawn(self.resume_order(order["id"], sess.service_key))
            await self.shop.log(f"⏳ Woolix order #{order['id']}: <@{user.id}> {svc['name']} still running, will resume in the background")
            return Outcome(True, "⏳ Still working on it",
                           "Your order is taking longer than usual. **Nothing more to do:** you'll get a DM with your "
                           "receipt as soon as it's confirmed, or your wallet will be refunded if it fails.",
                           order=self.shop.db.get_order(order["id"]), pending=True,
                           balance_cents=self.shop.db.get_balance(user.id))
        return await self.finish(order["id"], snap, meta=meta, user=user)

    # Context for the receipt (store, item, slot), kept so a resumed order can still build it.
    def _remember_meta(self, order_id: int, meta: dict) -> None:
        self.shop.db.kv_set(f"woolix_meta:{order_id}", meta)

    def _load_meta(self, order_id: int) -> dict:
        return self.shop.db.kv_get(f"woolix_meta:{order_id}") or {}

    async def _fail_order(self, order: dict, user, svc: dict, exc: WoolixError, *, hold: bool = False) -> "WoolixOutcome":
        """Settle an order that didn't go through.

        A clear rejection (bad request, auth, credits, rate limit) is refunded at once. An *unclear* outcome
        (network error, 5xx, missing job id, unknown job) may still have been placed and billed by Woolix, so it
        is held with the customer's wallet still charged: staff check Woolix, then ``/refund`` or hand-deliver.
        """
        self.shop.trace("order_failed" if not (hold or exc.is_ambiguous) else "order_unclear", order_id=order["id"],
                        user_id=user.id, source="woolix", level=logging.WARNING, status=exc.status, code=exc.code,
                        message=exc.message, will_hold=bool(hold or exc.is_ambiguous))
        if hold or exc.is_ambiguous:
            await self._hold(order, f"unclear outcome: {exc.status} {exc.message}", user=user)
            return WoolixOutcome(
                True, "⏳ Checking on your order",
                "We couldn't confirm your order with the supplier. **Nothing more to do:** staff are checking it and you'll "
                "get a DM, or a refund to your wallet if it didn't go through.",
                order=self.shop.db.get_order(order["id"]), pending=True, balance_cents=self.shop.db.get_balance(user.id))
        if exc.is_rate_limited:
            msg = "The supplier is busy right now. Please try again in a minute."
        elif exc.is_low_credits or exc.is_auth:
            msg = "This item is temporarily unavailable. Please let staff know so we can fix it."
        else:
            msg = exc.message or "The supplier couldn't place this order."
        self._finish_failed(order["id"], f"{exc.status}: {exc.message}"[:300])
        await self._record_card_outcome(order["service"], order["id"], False, f"{exc.status}: {exc.message}")
        balance = self.shop.db.get_balance(user.id)
        await self.shop.log(f"❌ Woolix order #{order['id']}: <@{user.id}> {svc['name']} failed ({exc.status} {exc.message[:100]}), refunded")
        self.shop.spawn(self.shop.refresh_dashboard_soon())
        return WoolixOutcome(False, "Order failed", f"{msg}\nYou were **not** charged (refunded {fmt(order['total_cents'])}).",
                             order=self.shop.db.get_order(order["id"]), balance_cents=balance)

    async def _hold(self, order: dict, reason: str, *, user=None) -> bool:
        """Park an order for staff. The customer stays charged; the owner gets everything needed to decide."""
        if not self.shop.db.hold_order(order["id"], reason):
            return False
        svc = self.shop.settings()["services"].get(order["service"]) or {}
        who = f"{user} `{user.id}`" if user is not None else f"<@{order['user_id']}>"
        job = f" Job `{order['track_ids'][0]}`." if order.get("track_ids") else " No job id was saved."
        await self.shop.alert_owner(
            f"woolix-held:{order['id']}",
            f"\U0001f6a8 **Shop:** Woolix order **#{order['id']}** ({svc.get('name', order['service'])}) for {who} is **held**: "
            f"{reason}.{job} They were charged {fmt(order['total_cents'])}.\n"
            f"Check your Woolix dashboard. If it did **not** go through: `/refund order_id:{order['id']}`. "
            "If it did, send them the details yourself (and don't refund).", cooldown=0)
        await self.shop.log(f"⏸️ Woolix order #{order['id']} held: {reason[:150]}")
        return True

    def _finish_failed(self, order_id: int, error: str) -> bool:
        order = self.shop.db.get_order(order_id)
        if not order or order["status"] != sdb.ORDER_PROCESSING:
            return False
        self.shop.db.finish_order(order_id, status=sdb.ORDER_FAILED, delivered_qty=0, items=[],
                                  track_ids=order["track_ids"], cost_cents=0, refund_cents=order["total_cents"], error=error)
        return True

    async def finish(self, order_id: int, snap: dict, *, meta: dict | None = None, user=None) -> "WoolixOutcome":
        """Settle an order from its final job snapshot. Safe to call twice: only the first call acts."""
        order = self.shop.db.get_order(order_id)
        if order is None or order["status"] != sdb.ORDER_PROCESSING:
            return WoolixOutcome(False, "Already settled", "This order was already settled.", order=order, already=True)
        meta = meta or self._load_meta(order_id)
        s = self.shop.settings()
        svc, off = self.shop.offer_info(s, order["service"], order["offer"])
        user_id = order["user_id"]
        self.shop.trace("settling", order_id=order_id, user_id=user_id, source="woolix", status=snap.get("status"),
                        credit_used=snap.get("credit_used"), error=snap.get("error"), meta=meta)
        if snap.get("status") == "confirmed":   # a real order that comes back as dry_run was NOT placed
            item = {"receipt": snap.get("receipt") or {}, **meta}
            # The real cost: what Woolix says it billed, else the Food Pickup estimate, else the offer's cost.
            if isinstance(snap.get("credit_used"), int):
                cost = credits_cost_cents(snap["credit_used"]) + meta.get("extra_cost", 0)
                if meta.get("fee_cents") and cost > int(meta["fee_cents"]) + 50:
                    await self.shop.alert_owner(
                        f"woolix-overrun-{order['id']}",
                        f"⚠️ **Shop:** Woolix billed {snap['credit_used']} credits ({fmt(cost)}) for Food Pickup "
                        f"order #{order['id']}, more than the {fmt(int(meta['fee_cents']))} quoted. Check the cart.")
            elif meta.get("fee_cents"):
                cost = int(meta["fee_cents"])
            else:
                cost = (off or {}).get("cost_cents", 0)
            self.shop.db.finish_order(order_id, status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[item],
                                      track_ids=order["track_ids"], cost_cents=cost, refund_cents=0, error=None)
            order = self.shop.db.get_order(order_id)
            await self._record_card_outcome(order["service"], order_id, True)
            self.shop.spawn(self.shop.award_order_rewards(order_id))
            await self.shop.log(f"\U0001f32e Woolix order #{order_id}: <@{user_id}> {svc['name'] if svc else order['service']} "
                                f"for {fmt(order['total_cents'])} (confirmed) · cost {fmt(cost)} · profit "
                                f"{fmt(order['total_cents'] - cost)} · {meta.get('store') or '?'} · "
                                f"{'🚗 delivery · ' if meta.get('deliver_to') else ''}"
                                f"{(meta.get('item') or '')[:80]} · job `{(order['track_ids'] or ['?'])[0]}`")
            self.shop.spawn(self.shop.refresh_dashboard_soon())
            return WoolixOutcome(True, "✅ Order placed", f"Your **{svc['name'] if svc else order['service']}** order is in.",
                                 order=order, balance_cents=self.shop.db.get_balance(user_id))
        error = str(snap.get("error") or ("The supplier didn't place this order." if snap.get("status") == "dry_run"
                                          else "The supplier couldn't place this order."))[:300]
        self._finish_failed(order_id, error)
        self.cards.burn_for_order(order_id)   # the card may have been declined: don't reuse it blindly
        await self._record_card_outcome(order["service"], order_id, False, error)
        await self.shop.alert_owner(f"woolix-fail:{order_id}",
                                    f"⚠️ **Shop:** Woolix order #{order_id} ({svc['name'] if svc else order['service']}) for "
                                    f"<@{user_id}> failed: `{error}`. Refunded {fmt(order['total_cents'])}.", cooldown=0)
        self.shop.spawn(self.shop.refresh_dashboard_soon())
        return WoolixOutcome(False, "Order failed", f"{error}\nYou were **not** charged (refunded {fmt(order['total_cents'])}).",
                             order=self.shop.db.get_order(order_id), balance_cents=self.shop.db.get_balance(user_id))

    async def _show_outcome(self, interaction: discord.Interaction, sess: Session, outcome: "WoolixOutcome") -> None:
        shop_mod = _shop_mod()
        if outcome.reconfirm:
            embed, view = self.confirm_screen(interaction.user.id, sess, note=f"⚠️ {outcome.message}")
            return await interaction.edit_original_response(embed=embed, view=view)
        view = shop_mod.ShopView()
        view.add_item(shop_mod.NavButton("Shop", "shop", emoji="\U0001f6d2"))
        view.add_item(shop_mod.NavButton("Wallet", "wallet", emoji="\U0001f45b"))
        if not outcome.ok:
            embed = discord.Embed(title=f"❌ {outcome.title}", description=outcome.message, color=shop_mod.COLOR_ERR)
            return await interaction.edit_original_response(embed=embed, view=view)
        if outcome.pending:
            embed = discord.Embed(title=outcome.title, description=outcome.message, color=shop_mod.COLOR_WARN)
            return await interaction.edit_original_response(embed=embed, view=view)
        where = await self.shop.deliver(interaction.user, outcome.order, fallback=interaction.followup)
        embed = discord.Embed(title=outcome.title, description=outcome.message, color=shop_mod.COLOR_OK)
        if where == "dm":
            embed.add_field(name="Receipt", value="\U0001f4ec Sent to your DMs.", inline=False)
        elif where == "fallback":
            embed.add_field(name="Receipt", value="Your DMs are closed, so your receipt is shown below. Save it now: "
                            "this message disappears.", inline=False)
        else:
            embed.add_field(name="Receipt", value="Your DMs are closed. Open them, then use **Wallet → Resend**.", inline=False)
        embed.add_field(name="\U0001f45b Wallet balance", value=fmt(outcome.balance_cents), inline=False)
        await interaction.edit_original_response(embed=embed, view=view)

    # ═══════════════════════════════════════════════════════════════════
    # Receipts
    # ═══════════════════════════════════════════════════════════════════

    def receipt_embeds(self, order: dict) -> list[discord.Embed]:
        s = self.shop.settings()
        svc, _ = self.shop.offer_info(s, order["service"], order["offer"])
        name = svc["name"] if svc else order["service"]
        embeds = []
        for item in order["items"]:
            e = discord.Embed(title=f"{(svc or {}).get('emoji', '')} {name} receipt".strip(),
                              color=_shop_mod().COLOR_OK)
            fields = receipt_fields(item.get("receipt") or {})
            have = {label for label, _ in fields}
            if item.get("store") and "Store" not in have and "Address" not in have:
                fields.append(("Store", item["store"]))
            if item.get("item") and "Items" not in have:
                fields.append(("Item", item["item"] + (f" + {item['extra']}" if item.get("extra") else "")))
            if item.get("deliver_to") and "Deliver to" not in have:
                fields.append(("Deliver to", item["deliver_to"]))
            if item.get("slot") and "Ready" not in have:
                fields.append(("Delivery time" if item.get("deliver_to") else "Pickup time", item["slot"]))
            if item.get("pickup_name") and "Name" not in have:
                fields.append(("Name", item["pickup_name"]))
            for label, value in fields[:20]:
                e.add_field(name=label[:256], value=value[:1024],
                            inline=label not in ("Address", "Items", "Store", "Deliver to"))
            if not fields:
                e.description = "Your order was placed. Check your email or the app for details."
            if order["service"] == "cfa":
                e.description = ("When you get there, press **I'm here** below so the kitchen starts your order, "
                                 "then give your name or scan the QR code.")
            elif order["service"] in QR_SERVICES:
                e.description = "Show the QR code or give your name at the stand."
            e.set_footer(text=f"Order #{order['id']}")
            embeds.append(e)
        return embeds

    async def receipt_attachments(self, order: dict) -> tuple[bytes | None, discord.ui.View | None]:
        """Extras for the receipt DM: pickup QR (Chick-fil-A, 7 Brew), confirmation PNG (Food Pickup), and CFA check-in."""
        if order["status"] != sdb.ORDER_DELIVERED or not order.get("track_ids"):
            return None, None
        qr = None
        if order["service"] in QR_SERVICES:
            try:
                qr = await self.client.qr_png(order["service"], order["track_ids"][0])
            except Exception:
                logger.debug("QR fetch failed for order %s", order["id"], exc_info=True)
        elif SERVICES.get(order["service"], {}).get("kind") == "food":
            try:
                qr = await self.client.food_receipt_png(order["track_ids"][0])
            except Exception:
                logger.debug("Receipt PNG fetch failed for order %s", order["id"], exc_info=True)
        view = None
        if order["service"] == "cfa":
            view = discord.ui.View(timeout=None)
            view.add_item(CheckInButton(order["id"]))
        return qr, view

    async def check_in(self, interaction: discord.Interaction, order_id: int) -> None:
        order = self.shop.db.get_order(order_id)
        if not order or order["user_id"] != interaction.user.id or order["service"] != "cfa" \
                or order["status"] != sdb.ORDER_DELIVERED or not order.get("track_ids"):
            return await interaction.response.send_message("That order can't be checked in.", ephemeral=True)
        last = self._checkins.get(order_id, 0)
        if time.time() - last < CHECKIN_COOLDOWN:
            return await interaction.response.send_message("Already checked in. The restaurant has your order.",
                                                           ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            resp = await self.client.cfa_checkin(order["track_ids"][0])
            self.shop.trace("cfa_checkin", order_id=order_id, user_id=interaction.user.id, source="woolix", response=resp)
        except WoolixError as exc:
            self.shop.trace("cfa_checkin_failed", order_id=order_id, user_id=interaction.user.id, source="woolix",
                            level=logging.WARNING, status=exc.status, message=exc.message)
            logger.warning("Chick-fil-A check-in for order %s failed: %s", order_id, exc)
            return await interaction.followup.send("Couldn't check in right now. Give your name or show the QR code at "
                                                   "the counter instead.", ephemeral=True)
        self._checkins[order_id] = time.time()
        await interaction.followup.send("✅ Checked in. The restaurant is starting your order.", ephemeral=True)

    def receipt_header(self, order: dict) -> discord.Embed:
        s = self.shop.settings()
        svc, _ = self.shop.offer_info(s, order["service"], order["offer"])
        name = svc["name"] if svc else order["service"]
        delivered = any(isinstance(i, dict) and i.get("deliver_to") for i in order.get("items") or [])
        text = ("Your order has been placed and will be **delivered** to the address below. Keep your phone nearby "
                "for the driver, and save this message." if delivered else
                "Your order has been placed. Bring the pickup number or name below when you collect it, "
                "and save this message.")
        return discord.Embed(title=f"\U0001f389 Your {name} order #{order['id']}", description=text,
                             color=_shop_mod().COLOR_OK)

    # ═══════════════════════════════════════════════════════════════════
    # Recovery
    # ═══════════════════════════════════════════════════════════════════

    def enable_card_services(self):
        if not self.cards.enabled or self.shop.db.kv_get("card_services_initialized"):
            return
        def enable(settings):
            for key, spec in SERVICES.items():
                if spec.get("card"):
                    settings["services"][key]["enabled"] = True
        self.shop.db.update_settings(enable)
        self.shop.db.kv_set("card_services_initialized", True)

    async def check_pool(self):
        if self.cards.locked or (not self.cards.enabled and self.cards.persisted_count()):
            await self.shop.alert_owner("woolix-pool-locked",
                "Saved cards could not be restored. Check CARD_POOL_KEY and the volume. Card services paused.")
            return
        if not self.cards.enabled:
            return
        left = self.cards.available_count()
        previous = self._pool_level
        self._pool_level = left
        if previous == left:
            return
        if bool(previous) != bool(left):
            self.shop.spawn(self.shop.refresh_dashboard_soon())
        if not left:
            await self.shop.alert_owner("woolix-pool-empty",
                "No cards left. Habit Burger, Cheesecake Factory, Panda Express and Burger King are on hold. "
                "Use /cards prepare to restock. Memory-only cards clear on worker restart.", cooldown=0)
        elif left <= LOW_POOL and (previous is None or previous > LOW_POOL or not previous):
            await self.shop.alert_owner("woolix-pool-low",
                f"Only {left} single-use card(s) left. Use /cards prepare to restock.", cooldown=0)

    async def resume_pending(self) -> None:
        """On startup: settle card reservations left by a crash, then reconcile every open order once."""
        def has_job(order_id):
            order = self.shop.db.get_order(order_id) if order_id else None
            return bool(order and order["track_ids"])
        if self.cards.settle_stale_reservations(has_job):
            logger.warning("Settled card reservations left over from a restart")
        await self.reconcile()

    async def reconcile(self) -> None:
        """Revisit every Woolix order still ``processing`` (runs every 30 s with the payment checker).

        * with a job id: poll it once; a final status settles the order (delivery or refund); one that is still
          unfinished after ``HOLD_AFTER_SECONDS`` is held for staff with its last known state
        * without a job id: Woolix may or may not have received it, so after ``STUCK_AFTER_SECONDS`` it is held
          (never refunded blindly)

        Orders being handled by a live customer screen or a background poll (``_active``) are left alone.
        """
        if not self.configured:
            return
        now = time.time()
        for order in self.shop.db.orders_with_status(sdb.ORDER_PROCESSING, self.service_keys, provider=PROVIDER):
            oid = order["id"]
            if oid in self._active:
                continue
            age = now - order["created_at"]
            if not order["track_ids"]:
                if age > STUCK_AFTER_SECONDS:
                    await self._hold(order, "the bot stopped or lost the connection before a supplier job id was saved")
                continue
            self._active.add(oid)
            try:
                await self._reconcile_job(order, age)
            except Exception:
                logger.exception("Reconciling Woolix order %s failed", oid)
            finally:
                self._active.discard(oid)

    async def _reconcile_job(self, order: dict, age: float) -> None:
        job_id = order["track_ids"][0]
        try:
            snap = await self.client.get_order(order["service"], job_id)
        except WoolixError as exc:
            if exc.status == 404:
                await self._hold(order, "Woolix has no record of this job id")
            elif age > HOLD_AFTER_SECONDS:
                await self._hold(order, f"Woolix kept failing to answer ({exc.status})")
            return
        if snap.get("status") in FINAL_STATUSES:
            return await self._settle_and_notify(order["id"], snap)
        if age > HOLD_AFTER_SECONDS:
            last = snap.get("step") or snap.get("status")
            await self._hold(order, f"still `{snap.get('status')}` after {int(age // 60)} min (last step: {last})")

    async def _settle_and_notify(self, order_id: int, snap: dict) -> None:
        outcome = await self.finish(order_id, snap)
        if outcome.order is None or outcome.already:
            return
        user = await self.shop.fetch_user(outcome.order["user_id"])
        if user is None:
            return
        if outcome.ok and outcome.order["status"] == sdb.ORDER_DELIVERED:
            await self.shop.deliver(user, outcome.order)
        elif not outcome.ok and outcome.order["status"] == sdb.ORDER_FAILED:
            await self.shop.dm(user.id, content=f"❌ Your order #{order_id} couldn't be completed "
                                                f"({outcome.message.splitlines()[0]}). "
                                                f"{fmt(outcome.order['total_cents'])} was refunded to your wallet.")

    async def resume_order(self, order_id: int, service_key: str) -> None:
        """Poll a slow job in the background for a quick hand-off to the customer; ``reconcile`` is the safety net."""
        self._active.add(order_id)
        try:
            order = self.shop.db.get_order(order_id)
            if not order or order["status"] != sdb.ORDER_PROCESSING or not order["track_ids"]:
                return
            try:
                snap = await self.client.wait_for_order(service_key, order["track_ids"][0], timeout=RESUME_WAIT_SECONDS,
                                                        interval=10)
            except WoolixError as exc:
                if exc.status == 404:
                    await self._hold(order, "Woolix has no record of this job id")
                return
            if snap.get("status") in FINAL_STATUSES:
                await self._settle_and_notify(order_id, snap)
        except Exception as exc:
            logger.exception("Resuming Woolix order %s failed", order_id)
            await self.shop.alert_owner(f"woolix-resume:{order_id}", f"⚠️ **Shop:** couldn't resume Woolix order #{order_id}: "
                                        f"`{exc!r}`"[:1900], cooldown=0)
        finally:
            self._active.discard(order_id)

    # ═══════════════════════════════════════════════════════════════════
    # Free dry-run check (admin)
    # ═══════════════════════════════════════════════════════════════════

    async def dry_run(self, service_key: str, zip_code: str) -> str:
        """Walk the whole flow with ``submit: false``: no food, no credits. Returns a human-readable report."""
        lines: list[str] = []
        if not self.configured:
            return "❌ `WOOLIX_API_KEY` is not set."
        if not ZIP_RE.match(zip_code):
            return "❌ ZIP must be 5 digits."
        spec = SERVICES[service_key]
        sel = {"zip": zip_code}
        if spec["kind"] == "food":   # no dry-run flag on Food Pickup: check stores and that a link can be made
            n = await self.client.food_stores(service_key, zip_code)
            lines.append(f"stores near {zip_code}: {n}")
            lines.append("Food Pickup has no free dry run. Place one small real order to test the whole flow.")
            return "\n".join(lines)
        stores = await self.client.stores(service_key, zip_code)
        lines.append(f"stores: {len(stores)} found")
        if not stores:
            return "\n".join(lines) + "\n❌ no stores, can't continue"
        sel["store"] = stores[0]["id"]
        lines.append(f"store: {stores[0]['label']} (`{stores[0]['id']}`)")
        if spec["kind"] == "taco":
            sel["item_id"], sel["item_name"] = TACO_ITEMS[0]["id"], TACO_ITEMS[0]["name"]
        elif spec["kind"] == "kfc":
            rewards = await self.client.kfc_rewards(sel["store"])
            lines.append(f"rewards: {len(rewards)} available")
            if not rewards:
                return "\n".join(lines) + "\n❌ no rewards at this store"
            sel["item_id"], sel["item_name"] = rewards[0]["id"], rewards[0]["name"]
        elif spec["kind"] == "wb":
            items, sel["pickup_method"] = await self.client.wb_menu(sel["store"])
            if not items:
                return "\n".join(lines) + "\n❌ no free sandwiches at this store"
            sel["item_id"], sel["item_name"] = items[0]["id"], items[0]["name"]
        elif spec["kind"] == "phut":
            items = await self.client.phut_combos()
            lines.append(f"toppings: {len(items)}")
            sel["item_id"], sel["item_name"] = items[0]["id"], items[0]["name"]
        elif spec["kind"] == "nbc":
            items = await self.client.nbc_menu(sel["store"])
            lines.append(f"flavors: {len(items)}")
            if not items:
                return "\n".join(lines) + "\n❌ no free flavors in stock"
            sel["item_id"], sel["item_name"] = items[0]["id"], items[0]["name"]
        elif spec["kind"] == "cfa":
            items = await self.client.cfa_rewards()
            lines.append("catalog: " + (", ".join(f"{i['name']} ({i['credits']} cr)" for i in items) or "empty"))
            if not items:
                return "\n".join(lines) + "\n❌ nothing in today's catalog"
            sel["item_id"], sel["item_name"] = items[0]["id"], items[0]["name"]
        elif spec["kind"] == "7brew":
            cats = await self.client.sevenbrew_menu(sel["store"])
            lines.append(f"categories: {len(cats)}, drinks: {sum(len(c['drinks']) for c in cats)}")
            if not cats:
                return "\n".join(lines) + "\n❌ no drinks at this stand"
            d = cats[0]["drinks"][0]
            sel.update(item_id=d["id"], item_name=d["name"], option_id=d["variants"][0]["id"],
                       variant_label=d["variants"][0]["label"])
        elif spec["kind"] == "dbros":
            cats = await self.client.categories(sel["store"])
            lines.append(f"categories: {len(cats)}")
            products = []
            for cat in cats:
                products = await self.client.products(sel["store"], cat["id"])
                if products:
                    break
            if not products:
                return "\n".join(lines) + "\n❌ no reward drinks at this store"
            p = products[0]
            sel.update(item_id=p["id"], item_name=p["name"], option_id=p["option_id"])
        else:
            menu = await self.client.menu(service_key, sel["store"])
            options = menu["options"]
            lines.append(f"options: {len(options)}" + (f", extras: {len(menu['extras'])}" if spec.get("extras") else ""))
            if not options:
                return "\n".join(lines) + "\n❌ no options at this store"
            sel["item_id"], sel["item_name"] = options[0]["id"], options[0]["name"]
            if spec.get("extras"):
                if not menu["extras"]:
                    return "\n".join(lines) + "\n❌ no affordable extras at this store"
                sel["extra_id"] = menu["extras"][0]["id"]
                lines.append(f"extra: {menu['extras'][0]['name']} ({fmt(menu['extras'][0]['price_cents'])})")
            slots = await self.client.slots(service_key, zip_code, sel["store"])
            lines.append(f"slots: {len(slots)}")
            if not slots:
                return "\n".join(lines) + "\n❌ no pickup slots"
            sel["slot_at"] = slots[0]["at"]
        lines.append(f"item: {sel['item_name']}")
        job_id = await self.client.place_order(service_key, sel, submit=False)
        lines.append(f"dry-run job: `{job_id}`")
        snap = await self.client.wait_for_order(service_key, job_id, timeout=90)
        lines.append(f"status: **{snap.get('status')}**" + (f" — {snap['error']}" if snap.get("error") else ""))
        for label, value in receipt_fields(snap.get("receipt") or {}):
            lines.append(f"{label}: {value[:100]}")
        return "\n".join(lines)


@dataclass
class WoolixOutcome:
    ok: bool
    title: str
    message: str
    order: dict | None = None
    balance_cents: int | None = None
    pending: bool = False       # placed, but not confirmed yet: the receipt will arrive by DM
    reconfirm: bool = False     # go back to the confirm screen (price/balance changed)
    already: bool = False       # someone else already settled this order


# ═══════════════════════════════════════════════════════════════════════════
# Views & components
# ═══════════════════════════════════════════════════════════════════════════


def _flow() -> WoolixShop:
    return _shop_mod().get_shop().woolix


async def _run(interaction: discord.Interaction, coro) -> None:
    await _shop_mod().run_safely(interaction, coro)


class ZipModal(discord.ui.Modal, title="Where do you want to pick it up?"):
    def __init__(self, sess: Session):
        super().__init__()
        self.sess = sess
        self.zip_code = discord.ui.TextInput(label="US ZIP code", placeholder="e.g. 92126", default=sess.zip or None,
                                             min_length=5, max_length=5)
        self.add_item(self.zip_code)

    async def on_submit(self, interaction: discord.Interaction):
        zip_code = self.zip_code.value.strip()
        if not ZIP_RE.match(zip_code):
            return await interaction.response.send_message("Please enter a 5-digit US ZIP code.", ephemeral=True)
        self.sess.zip = zip_code
        # Opened straight from a service channel's public Order button: reply privately, never edit that post.
        await _shop_mod().defer_flow(interaction)
        await _run(interaction, _flow().show_stores(interaction, self.sess))


class ChangeZipButton(discord.ui.Button):
    def __init__(self, sess: Session):
        super().__init__(label="Change ZIP", emoji="\U0001f4cd", style=discord.ButtonStyle.secondary)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ZipModal(self.sess))


class BackToStoresButton(discord.ui.Button):
    def __init__(self, sess: Session):
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if self.sess.stores:
            self.sess.store = self.sess.item_id = self.sess.slot_at = self.sess.slot_label = ""
            self.sess.extra_id = self.sess.extra_name = ""
            await _run(interaction, _flow().show_stores(interaction, self.sess))
        else:
            await _run(interaction, _shop_mod().get_shop().open_shop(interaction, edit=True))


class StorePicker(discord.ui.Select):
    def __init__(self, sess: Session):
        options = [_opt(st["label"], st["id"], st["detail"]) for st in sess.stores[:25]]
        super().__init__(placeholder="Choose a store…", options=options)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        chosen = next((s for s in self.sess.stores if s["id"] == self.values[0]), None)
        if chosen is None:
            return await interaction.response.send_message("That store is no longer listed. Please try again.", ephemeral=True)
        self.sess.store, self.sess.store_label = chosen["id"], chosen["label"]
        await interaction.response.defer()
        await _run(interaction, _flow().after_store(interaction, self.sess))


class CategoryPicker(discord.ui.Select):
    def __init__(self, sess: Session, cats: list[dict]):
        options = [_opt(c["name"], c["id"], f"{c['count']} drinks" if c.get("count") else None) for c in cats[:25]]
        super().__init__(placeholder="Choose a category…", options=options)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        self.sess.category_id = self.values[0]
        await interaction.response.defer()
        await _run(interaction, _flow().show_products(interaction, self.sess))


class ItemPicker(discord.ui.Select):
    def __init__(self, sess: Session, items: list[dict]):
        # Indexed (not by id): Dutch Bros secret-menu drinks can share a product id.
        self.items = {str(n): i for n, i in enumerate(items)}
        super().__init__(placeholder="Choose your item…",
                         options=[_opt(i["name"], str(n), i.get("desc")) for n, i in enumerate(items)])
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        item = self.items.get(self.values[0])
        if item is None:
            return await interaction.response.send_message("That item is no longer listed. Please try again.", ephemeral=True)
        self.sess.item_id, self.sess.item_name = item["id"], item["name"]
        if self.sess.service_key in ("habit", "cheesecake"):
            self.sess.extra_id = item.get("extra_id", "")
            self.sess.total_cents = item.get("retail", 0)
            self.sess.fee_cents = item["cost"]
        self.sess.option_id = item.get("option_id", "")
        self.sess.tier = item.get("tier", "")
        self.sess.variant_label = ""
        await interaction.response.defer()
        await _run(interaction, _flow().after_item(interaction, self.sess))


class PageButton(discord.ui.Button):
    def __init__(self, sess: Session, blurb: str, delta: int, disabled: bool = False):
        super().__init__(label="Next" if delta > 0 else "Prev", emoji="➡️" if delta > 0 else "⬅️",
                         style=discord.ButtonStyle.secondary, disabled=disabled)
        self.sess, self.blurb, self.delta = sess, blurb, delta

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await _run(interaction, _flow()._show_items(interaction, self.sess, self.sess.listing, self.blurb,
                                                    self.sess.page + self.delta))


class VariantPicker(discord.ui.Select):
    def __init__(self, sess: Session):
        self.variants = {v["id"]: v for v in sess.variants[:25]}
        super().__init__(placeholder="Choose size / style…", options=[_opt(v["label"], v["id"]) for v in sess.variants[:25]])
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        v = self.variants.get(self.values[0])
        if v is None:
            return await interaction.response.send_message("That option is no longer listed.", ephemeral=True)
        self.sess.option_id, self.sess.variant_label = v["id"], v["label"]
        await interaction.response.defer()
        await _run(interaction, _flow().show_confirm(interaction, self.sess))


class FoodCodeModal(discord.ui.Modal):
    def __init__(self, sess: Session):
        super().__init__(title=f"{SERVICES[sess.service_key]['name']} order"[:45])
        self.sess = sess
        self.code = discord.ui.TextInput(label="Cart code", placeholder="6 characters, e.g. 3f9a2c", min_length=6,
                                         max_length=12, default=sess.cart_code or None)
        self.name = discord.ui.TextInput(label="Name for the order (first and last)", placeholder="e.g. Sam Lee",
                                         min_length=3, max_length=50, default=sess.pickup_name or None)
        self.when = discord.ui.TextInput(label="Time (blank = as soon as possible)", required=False,
                                         placeholder="e.g. 5:30 PM", max_length=30, default=sess.slot_at or None)
        self.add_item(self.code)
        self.add_item(self.name)
        self.add_item(self.when)

    async def on_submit(self, interaction: discord.Interaction):
        code = normalize_food_code(self.code.value)
        if not code:
            return await interaction.response.send_message(
                "That doesn't look like a cart code. It's 6 letters and numbers from the order page, like `3f9a2c`.",
                ephemeral=True)
        parts = re.sub(r"[^\w .'-]", "", self.name.value).split()
        if len(parts) < 2:
            return await interaction.response.send_message("Enter a first and last name for the order.", ephemeral=True)
        when = self.when.value.strip()
        if when and not re.fullmatch(r"[\w :/-]{1,30}", when):
            return await interaction.response.send_message("Enter a pickup time like `5:30 PM`, or leave it blank.",
                                                           ephemeral=True)
        # The session only changes once the new code has been priced (food_review), so an old quote can
        # never sit next to a new, unpriced cart code.
        first, last = parts[0][:30], " ".join(parts[1:])[:30]
        when = clean_pickup_time(when)
        slot = "" if when.upper() in ("", "ASAP") else when
        await _shop_mod().defer_flow(interaction)
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Pricing your cart…", color=_shop_mod().COLOR_INFO), view=None)
        await _run(interaction, _flow().food_review(interaction, self.sess, code=code, first=first, last=last,
                                                    slot=slot))


class FoodCodeButton(discord.ui.Button):
    def __init__(self, sess: Session):
        super().__init__(label="Enter cart code", emoji="\U0001f9fe", style=discord.ButtonStyle.primary)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(FoodCodeModal(self.sess))


class CheckInButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:cfa:here:(?P<oid>\d{1,12})"):
    """On a Chick-fil-A receipt DM: tells the restaurant the customer has arrived. Survives restarts."""

    def __init__(self, order_id: int):
        super().__init__(discord.ui.Button(label="I'm here", emoji="\U0001f4cd", style=discord.ButtonStyle.success,
                                           custom_id=f"shop:cfa:here:{order_id}"))
        self.order_id = order_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction):
        await _run(interaction, _flow().check_in(interaction, self.order_id))


class ExtraPicker(discord.ui.Select):
    def __init__(self, sess: Session, extras: list[dict]):
        self.extras = {str(n): x for n, x in enumerate(extras)}
        super().__init__(placeholder="Choose your side…", options=[_opt(x["name"], str(n)) for n, x in enumerate(extras)])
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        extra = self.extras.get(self.values[0])
        if extra is None:
            return await interaction.response.send_message("That side is no longer listed. Please try again.", ephemeral=True)
        self.sess.extra_id, self.sess.extra_name = extra["id"], extra["name"]
        await interaction.response.defer()
        await _run(interaction, _flow().after_item(interaction, self.sess))


STATE_ZIP_RE = re.compile(r"^([A-Za-z][A-Za-z .]*?)\s*,?\s*(\d{5})(?:-\d{4})?$")


def parse_state_zip(raw: str) -> tuple[str, str] | None:
    """'CA 94043', 'ca, 94043' or 'California 94043' -> ('CA', '94043')."""
    m = STATE_ZIP_RE.match((raw or "").strip())
    if not m:
        return None
    state = m.group(1).strip().rstrip(".").lower()
    abbr = state.upper() if state.upper() in STATE_ABBREVS else STATE_MAP.get(state)
    return (abbr, m.group(2)) if abbr else None


def _clean(text: str, limit: int) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w .,#'/-]", "", text or "")).strip()[:limit]


class DeliveryModal(discord.ui.Modal):
    """Address and phone for a Food Pickup delivery. ``pending`` carries a cart code that hasn't been priced yet."""

    def __init__(self, sess: Session, pending: dict | None = None):
        super().__init__(title="Delivery address")
        self.sess, self.pending = sess, pending or {}
        d = sess.delivery
        self.street = discord.ui.TextInput(label="Street address", placeholder="e.g. 123 Main St", min_length=5,
                                           max_length=100, default=d.get("street") or None)
        self.building = discord.ui.TextInput(label="Apt / suite / floor (optional)", required=False, max_length=40,
                                             placeholder="e.g. Apt 4B", default=d.get("building") or None)
        self.city = discord.ui.TextInput(label="City", min_length=2, max_length=50, default=d.get("city") or None)
        self.state_zip = discord.ui.TextInput(label="State and ZIP", placeholder="e.g. CA 94043", min_length=7,
                                              max_length=30,
                                              default=(f"{d['state']} {d['zip']}" if d.get("state") else None))
        self.phone = discord.ui.TextInput(label="Phone for the driver (US, 10 digits)", placeholder="e.g. 4155550123",
                                          min_length=10, max_length=16, default=d.get("phone") or None)
        for item in (self.street, self.building, self.city, self.state_zip, self.phone):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        street, city = _clean(self.street.value, 100), _clean(self.city.value, 50)
        if not re.search(r"\d", street) or not re.search(r"[A-Za-z]", street):
            return await interaction.response.send_message("Enter the street address with its number, like "
                                                           "`123 Main St`.", ephemeral=True)
        if not re.search(r"[A-Za-z]", city):
            return await interaction.response.send_message("Enter the city.", ephemeral=True)
        sz = parse_state_zip(self.state_zip.value)
        if not sz:
            return await interaction.response.send_message("Enter the state and ZIP like `CA 94043`.", ephemeral=True)
        phone = normalize_phone(self.phone.value)
        if not phone:
            return await interaction.response.send_message("Enter a 10-digit US phone number, like `4155550123`. "
                                                           "The driver uses it if they can't find you.", ephemeral=True)
        delivery = {**{k: self.sess.delivery[k] for k in ("instructions", "dropoff_option") if k in self.sess.delivery}, "street": street, "building": _clean(self.building.value, 40), "city": city,
                    "state": sz[0], "zip": sz[1], "phone": phone,
                    "tip_cents": int(self.sess.delivery.get("tip_cents") or 0)}
        await _shop_mod().defer_flow(interaction)
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Pricing delivery…", color=_shop_mod().COLOR_INFO), view=None)
        p = self.pending
        await _run(interaction, _flow().food_review(interaction, self.sess, code=p.get("code"), first=p.get("first", ""),
                                                    last=p.get("last", ""), slot=p.get("slot"), delivery=delivery))


class DeliveryButton(discord.ui.Button):
    def __init__(self, sess: Session, pending: dict | None = None, *, label: str = "Deliver it instead"):
        super().__init__(label=label, emoji="\U0001f697", style=discord.ButtonStyle.primary)
        self.sess, self.pending = sess, pending

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(DeliveryModal(self.sess, self.pending))


class PickupInsteadButton(discord.ui.Button):
    def __init__(self, sess: Session, pending: dict | None = None):
        super().__init__(label="Pick it up instead", emoji="\U0001f3ea", style=discord.ButtonStyle.secondary)
        self.sess, self.pending = sess, pending or {}

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Pricing your cart…", color=_shop_mod().COLOR_INFO), view=None)
        p = self.pending
        await _run(interaction, _flow().food_review(interaction, self.sess, code=p.get("code"), first=p.get("first", ""),
                                                    last=p.get("last", ""), slot=p.get("slot"), delivery={}))


class DropoffPicker(discord.ui.Select):
    def __init__(self, sess: Session):
        self.sess = sess
        current = sess.delivery.get("dropoff_option", "leave_at_door")
        super().__init__(placeholder="Drop-off preference", options=[
            discord.SelectOption(label=label, value=key, default=current == key)
            for key, label in (("leave_at_door", "Leave at door"), ("hand_to_customer", "Hand to me"))])

    async def callback(self, interaction):
        await interaction.response.defer()
        await _run(interaction, _flow().food_review(interaction, self.sess,
                   delivery={**self.sess.delivery, "dropoff_option": self.values[0]}))


class TipPicker(discord.ui.Select):
    def __init__(self, sess: Session):
        current = sess.tip_cents
        options = [discord.SelectOption(label="No tip" if c == 0 else f"{fmt(c)} driver tip", value=str(c),
                                        default=(c == current)) for c in FOOD_TIP_CHOICES_CENTS]
        super().__init__(placeholder="Driver tip…", options=options)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        tip = int(self.values[0])
        if tip not in FOOD_TIP_CHOICES_CENTS or not self.sess.is_delivery:
            return await interaction.response.send_message("Please choose one of the listed tips.", ephemeral=True)
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Updating the price…", color=_shop_mod().COLOR_INFO), view=None)
        await _run(interaction, _flow().food_review(interaction, self.sess,
                                                    delivery={**self.sess.delivery, "tip_cents": tip}))


class SlotPicker(discord.ui.Select):
    def __init__(self, sess: Session, slots: list[dict]):
        self.slots = {s["at"]: s for s in slots}
        super().__init__(placeholder="Choose a pickup time…", options=[_opt(s["label"], s["at"]) for s in slots])
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        slot = self.slots.get(self.values[0])
        if slot is None:
            return await interaction.response.send_message("That time is no longer listed. Please try again.", ephemeral=True)
        self.sess.slot_at, self.sess.slot_label = slot["at"], slot["label"]
        await interaction.response.defer()
        await _run(interaction, _flow().show_confirm(interaction, self.sess))


class PickupNameModal(discord.ui.Modal, title="Name on the order"):
    def __init__(self, sess: Session):
        super().__init__()
        self.sess = sess
        self.first = discord.ui.TextInput(label="First name (blank = random)", required=False, max_length=30,
                                          default=sess.first_name or None)
        self.last = discord.ui.TextInput(label="Last name", required=False, max_length=30, default=sess.last_name or None)
        self.add_item(self.first)
        self.add_item(self.last)

    async def on_submit(self, interaction: discord.Interaction):
        first, last = self.first.value.strip(), self.last.value.strip()
        if bool(first) != bool(last):
            return await interaction.response.send_message("Enter both a first and last name, or leave both blank.",
                                                           ephemeral=True)
        self.sess.first_name, self.sess.last_name = first, last
        await _shop_mod().defer_flow(interaction)
        await _run(interaction, _flow().show_confirm(interaction, self.sess))


class PickupNameButton(discord.ui.Button):
    def __init__(self, sess: Session):
        super().__init__(label="Set name", emoji="✏️", style=discord.ButtonStyle.secondary)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(PickupNameModal(self.sess))


class TryPartnerButton(discord.ui.Button):
    def __init__(self, partner_key: str, partner_name: str):
        super().__init__(label=f"Try {partner_name}", emoji="\U0001f501", style=discord.ButtonStyle.primary)
        self.partner_key = partner_key

    async def callback(self, interaction: discord.Interaction):
        await _run(interaction, _shop_mod().get_shop().start_service(interaction, self.partner_key))


class ApplyPromoWoolixButton(discord.ui.Button):
    def __init__(self, sess: Session):
        super().__init__(label="Apply Promo", emoji="\U0001f39f\ufe0f", style=discord.ButtonStyle.secondary)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ApplyPromoWoolixModal(self.sess))


class ApplyPromoWoolixModal(discord.ui.Modal, title="Apply promo code"):
    code = discord.ui.TextInput(label="Promo code", placeholder="Enter code", max_length=32)

    def __init__(self, sess: Session):
        super().__init__()
        self.sess = sess

    async def on_submit(self, interaction: discord.Interaction):
        norm = self.code.value.strip().upper()
        svc, off = _flow()._service(self.sess.service_key, self.sess.offer)
        base = _flow().price_for(self.sess, off)
        promo, err = validate_promo(_flow().shop.db, norm, interaction.user.id, self.sess.service_key, base)
        if err or not promo:
            return await interaction.response.send_message(f"\u274c {err or 'Invalid code.'}", ephemeral=True)
        self.sess.promo_code = promo["code"]
        embed, view = _flow().confirm_screen(interaction.user.id, self.sess, note=f"\u2705 Applied promo `{promo['code']}`.")
        await _run(interaction, interaction.response.edit_message(embed=embed, view=view))


class ConfirmOrderButton(discord.ui.Button):
    def __init__(self, sess: Session, price_cents: int):
        super().__init__(label="Confirm order", emoji="✅", style=discord.ButtonStyle.success)
        self.sess, self.price_cents = sess, price_cents
        self._clicked = False

    async def callback(self, interaction: discord.Interaction):
        if self._clicked:
            return await interaction.response.send_message("Order already submitted — please wait.", ephemeral=True)
        self._clicked = True
        self.disabled = True
        await _run(interaction, _flow().confirm_order(interaction, self.sess, self.price_cents))


# ═══════════════════════════════════════════════════════════════════════════
# Admin: free dry-run check
# ═══════════════════════════════════════════════════════════════════════════


def setup(bot, shop: "Shop") -> None:
    bot.add_dynamic_items(CheckInButton)
    primary_services = [(key, spec["name"]) for key, spec in SERVICES.items() if key not in sdb.ALT_OF]

    async def service_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        needle = (current or "").strip().lower()
        matches = [app_commands.Choice(name=name[:100], value=key) for key, name in primary_services
                   if not needle or needle in key.lower() or needle in name.lower()]
        return matches[:25]

    @bot.tree.command(name="woolixcheck", description="Dry-run a Woolix service end to end (free: no food, no credits)")
    @app_commands.describe(service="Which service", zip="A US ZIP code to search around")
    @app_commands.autocomplete(service=service_autocomplete)
    @app_commands.default_permissions(administrator=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def woolixcheck(interaction: discord.Interaction, service: str, zip: str):
        if not _shop_mod().is_admin(interaction.user.id):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        key = service.strip().lower()
        if key not in SERVICES or key in sdb.ALT_OF:
            return await interaction.response.send_message(
                f"Unknown Woolix service `{service}`. Pick one from the autocomplete list.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            report = await shop.woolix.dry_run(key, zip.strip())
        except WoolixError as exc:
            report = f"❌ {exc}"
        except Exception as exc:
            logger.exception("woolixcheck failed")
            report = f"❌ {type(exc).__name__}: {exc}"
        await interaction.followup.send(f"**{SERVICES[key]['name']} dry run ({zip})**\n{report}"[:1900], ephemeral=True)
