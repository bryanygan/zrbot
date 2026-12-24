"""Nova Labs orders inside the shop: pickup restaurants and Black Rock Coffee, from a cart code.

Customer flow (ephemeral, edited in place)::

    press Order -> paste the cart code -> Nova prices it (nothing charged anywhere)
    -> review with our price -> Confirm -> wallet charged -> Nova confirms -> receipt DMed (or wallet refunded)

Safety rules
------------
* Nothing is charged until the customer presses Confirm on a review that shows the price.
* Our price is never below Nova's fee for that order, and Nova's balance is checked before the wallet is charged.
* The Nova order id is saved on our order in the same step as the charge, so the reconciler can finish an order
  that outlives the screen or the bot: a review we charged for is confirmed (idempotent on Nova's side), a
  failure is refunded, and an unclear placement (``placement_unknown``) is held for staff, never refunded blindly.
"""

from __future__ import annotations

import logging
import math
import secrets
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from config import NOVA_API_BASE, NOVA_API_KEY, NOVA_CART_SITE
from utils import shop_db as sdb
from utils.nova_client import (
    FINAL, SERVICES, UNCLEAR_CODES, WORKING, NovaClient, NovaError, normalize_cart_code,
)
from utils.retention import compute_price_breakdown, validate_promo
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.nova")

OFFER_KEY = "1"
PROVIDER = "nova"
REVIEW_SECONDS = 270            # Nova holds a review for 5 minutes; our buttons stop a little earlier
START_WAIT_SECONDS = 100        # how long the customer's screen waits for a review
CRITICAL_CONFIRM_WAIT = 25      # a deploy waits this long for a confirm before leaving it to the reconciler
LIVE_PLACE_SECONDS = 100        # how long the customer's screen waits for "placed"
HOLD_AFTER_SECONDS = 3600       # still not final after this long: staff decide
LOW_BALANCE_CENTS = 500

NOT_CHARGED = " You have **not** been charged."
BUSY_CODES = {"too_many_open_orders", "rate_limited"}


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def is_nova(svc: dict | None) -> bool:
    return bool(svc) and svc.get("provider") == "nova"


def price_for(off: dict, total_cents: int, fee_cents: int) -> int:
    """What the customer pays: a percent of the food total (pickup) or the flat price, never below Nova's fee."""
    if off.get("percent") is not None:
        price = max(int(off.get("price_cents") or 0), math.ceil(total_cents * float(off["percent"]) / 100))
    else:
        price = int(off["price_cents"])
    return max(price, fee_cents, 1)


def price_text(svc: dict) -> str:
    offers = svc.get("offers") or {}
    off = offers.get(OFFER_KEY) or next(iter(offers.values()), {})
    if off.get("percent") is not None:
        pct = f"{float(off['percent']):g}"
        return f"pay **{pct}%** of the menu price (min {fmt(off.get('price_cents') or 0)})"
    unit = "per Bundtlet" if off.get("label") == "Bundtlet" else "per drink" if off.get("label") == "Drink" else "each"
    return f"**{fmt(off.get('price_cents') or 0)}** {unit}"


@dataclass
class Review:
    service_key: str
    user_id: int
    cart_code: str
    nova_id: str
    store: str
    items: list
    total_cents: int
    fee_cents: int
    pickup_name: str
    price_cents: int
    address: str = ""
    delivery_fee: int = 0
    tip: int = 0
    expires: float = 0
    subtotal: int = 0
    created: float = field(default_factory=time.time)
    done: bool = False          # confirmed or cancelled: the timeout must not cancel it at Nova
    promo_code: str | None = None
    discount_cents: int = 0
    base_price_cents: int = 0


@dataclass
class NovaOutcome:
    ok: bool
    title: str
    message: str
    order: dict | None = None
    pending: bool = False
    reconfirm: bool = False


class NovaShop:
    def __init__(self, shop: "Shop", client: NovaClient | None = None):
        self.shop = shop
        self.client = client or NovaClient(NOVA_API_KEY, NOVA_API_BASE)
        self._active: set[int] = set()
        self._reviews: dict[str, float] = {}
        self._starting = 0

    def open_count(self):
        self._reviews = {key: expiry for key, expiry in self._reviews.items() if expiry > time.time()}
        return self._starting + len(self._reviews) + len(self._active)

    @property
    def configured(self) -> bool:
        return self.client.configured

    @property
    def service_keys(self) -> list[str]:
        return list(SERVICES)

    def service_ready(self, key: str) -> bool:
        return key in SERVICES and self.configured

    def _service(self, key: str) -> tuple[dict | None, dict | None]:
        svc = self.shop.settings()["services"].get(key)
        return svc, (svc or {}).get("offers", {}).get(OFFER_KEY)

    def provider_limit(self):
        value = getattr(self.client, "max_subtotal", None)
        return value if isinstance(value, int) and value > 0 else 20000

    def _available(self, key: str) -> str | None:
        s = self.shop.settings()
        svc, off = self._service(key)
        if not s["shop_open"]:
            return "The shop is temporarily closed. Please try again later."
        if self.shop.draining:
            return _shop_mod().UPDATING_MESSAGE
        if svc and svc.get("enabled") and svc.get("provider") == "woolix":   # moved in /shopadmin -> Suppliers
            return ("This restaurant just switched ordering systems. Press **Order** in its channel again to start over." + NOT_CHARGED)
        if not is_nova(svc) or not svc.get("enabled") or not off or not off.get("enabled"):
            return "That isn't available right now."
        if not self.service_ready(key):
            return "This is temporarily unavailable. Please let staff know." + NOT_CHARGED
        return None

    # ═══════════════════════════════════════════════════════════════════
    # Customer screens
    # ═══════════════════════════════════════════════════════════════════

    async def start(self, interaction: discord.Interaction, key: str) -> None:
        why = self._available(key)
        if why:
            if self.shop.settings()["services"].get(key, {}).get("enabled") and not self.configured:
                await self.shop.alert_owner("nova-missing", "⚠️ **Shop:** a customer tried a Nova service but `NOVA_API` is not set.")
            return await interaction.response.send_message(why, ephemeral=True)
        await interaction.response.send_modal(CartCodeModal(key))

    def how_to_text(self, key: str) -> str:
        spec = SERVICES[key]
        what = ("your drink (one drink per order)" if spec["kind"] == "drink"
                else "your Bundtlet (one per order)" if spec["kind"] == "item"
                else "your order")
        if sdb.ALT_OF.get(key, key) in ("fiveguys", "wingstop", "carlsjr", "hardees", "smoothieking", "redrobin"):
            what = "your pickup or delivery cart (include the delivery address on the site)"
        return (f"**1.** Build {what} at **{spec['name']}** on the [cart site]({NOVA_CART_SITE}) and copy the cart code\n"
                "**2.** Press **Order** here and paste the code\n"
                "**3.** Check the price and press **Confirm**. Your order number arrives in your DMs")

    def _base_and_floor(self, review: Review, off: dict) -> tuple[int, int]:
        base = price_for(off, review.total_cents - review.delivery_fee, 0) + review.delivery_fee + review.tip
        floor = review.fee_cents + off.get("margin_cents", 0)
        # Delivery fee and tip are passed through in full, so discounts only come out of the food share.
        return max(base, floor, 1), max(floor + review.delivery_fee + review.tip, 1)

    def apply_discounts(self, review: Review, off: dict, *, promo_code: str | None = None):
        fees = review.delivery_fee + review.tip
        total_base, total_floor = self._base_and_floor(review, off)
        food_base = max(1, total_base - fees)
        food_floor = max(1, total_floor - fees)
        promo = None
        if promo_code:
            promo, _ = validate_promo(self.shop.db, promo_code, review.user_id, review.service_key, food_base)
        bd = compute_price_breakdown(
            self.shop.settings(), food_base, food_floor, service_key=review.service_key,
            is_vip=self.shop.is_vip(review.user_id), promo=promo,
        )
        bd.base_cents = food_base + fees
        bd.final_cents = bd.final_cents + fees
        review.base_price_cents = bd.base_cents
        review.discount_cents = bd.discount_cents
        review.promo_code = bd.promo_code
        review.price_cents = bd.final_cents
        return bd

    async def resume_session(self, interaction: discord.Interaction, key: str, payload: dict) -> None:
        """Re-price a saved Nova cart code after a top-up so the customer gets a fresh review to confirm."""
        code = payload.get("cart_code") or ""
        tip = int(payload.get("tip") or 0)
        if not code:
            return await self._edit(interaction, self._error("Your saved cart code is missing. Paste it again to start over." + NOT_CHARGED))
        return await self._begin_after_defer(interaction, key, code, tip, promo_code=payload.get("promo_code"))

    async def begin(self, interaction: discord.Interaction, key: str, raw_code: str, tip: int = 0) -> None:
        code = normalize_cart_code(raw_code)
        if not code:
            return await interaction.response.send_message(
                "That doesn't look like a cart code. It's 6 letters and numbers, like `TG443E`.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._begin_after_defer(interaction, key, code, tip)

    async def _begin_after_defer(self, interaction: discord.Interaction, key: str, code: str, tip: int = 0, *,
                                 promo_code: str | None = None) -> None:
        shop_mod = _shop_mod()
        why = self._available(key)
        if why:
            return await self._edit(interaction, self._error(why))
        svc, off = self._service(key)
        await self._edit(interaction, discord.Embed(title=f"⏳ Checking your {svc['name']} cart…",
                                                    description="This usually takes a few seconds.",
                                                    color=shop_mod.COLOR_INFO))
        idem = f"zr-{self.shop.install_id}-{interaction.user.id}-{secrets.token_hex(6)}"
        self.shop.trace("cart_submitted", user_id=interaction.user.id, source="nova", service=key, cart_code=code,
                        idempotency_key=idem)
        if self.open_count() >= 3:
            return await self._edit(interaction, self._error("All three Nova slots are busy. Try again shortly." + NOT_CHARGED))
        self._starting += 1
        try:
            o = await self.client.start_order(key, code, idem, wait=60, **({"tip": tip} if tip else {}))
            o = await self.client.settle(key, o, START_WAIT_SECONDS - 60)
            self.shop.trace("cart_result", user_id=interaction.user.id, source="nova", service=key, cart_code=code,
                            nova_status=o.get("status"))
        except NovaError as exc:
            self.shop.trace("cart_failed", user_id=interaction.user.id, source="nova", level=logging.WARNING,
                            service=key, cart_code=code, status=exc.status, code=exc.code, message=exc.message)
            await self._api_problem(exc)
            return await self._edit(interaction, self._error(self._customer_message(exc.code, exc.message)))
        finally:
            self._starting -= 1
        if o["status"] != "review" or not o.get("review"):
            if o["status"] in WORKING:      # still preparing: let it go rather than hold a review nobody sees
                self.shop.spawn(self._cancel_quietly(key, o["id"]))
                return await self._edit(interaction, self._error("That took too long. Please try again." + NOT_CHARGED))
            err = o.get("error") or {}
            return await self._edit(interaction, self._error(self._customer_message(err.get("code"), err.get("message"))))
        rv = o["review"]
        total, fee = rv.get("total_cents"), rv.get("fee_cents")
        if total is None or fee is None or total < 0 or fee < 0 or not o.get("id"):
            if o.get("id"):
                self.shop.spawn(self._cancel_quietly(key, o["id"]))
            return await self._edit(interaction, self._error("Couldn't price that cart. Please try again." + NOT_CHARGED))
        delivery_fee, tip = rv.get("delivery_fee", 0), rv.get("tip", 0)
        subtotal = rv.get("subtotal") or total
        cap = min(self.shop.settings().get("food_cap", 10000), self.provider_limit())
        if (subtotal > cap or delivery_fee is None or tip is None or not 0 <= delivery_fee <= total or tip < 0
                or ((tip or delivery_fee) and not rv.get("delivery"))
                or (rv.get("delivery") and (not rv.get("address") or sdb.ALT_OF.get(key, key) not in
                    ("fiveguys", "wingstop", "carlsjr", "hardees", "smoothieking", "redrobin")))):
            self.shop.spawn(self._cancel_quietly(key, o["id"]))
            return await self._edit(interaction, self._error(f"Check your delivery details and the {fmt(cap)} subtotal limit." + NOT_CHARGED))
        try:
            expires = datetime.fromisoformat(rv["expires_at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            expires = time.time() + REVIEW_SECONDS
        review = Review(key, interaction.user.id, code, o["id"], rv["store"], rv["items"], total, fee,
                        rv["pickup_name"], max(price_for(off, total - delivery_fee, 0) + delivery_fee + tip,
                        fee + off.get("margin_cents", 0)), rv.get("address", ""), delivery_fee, tip, expires, subtotal)
        review.promo_code = promo_code
        self._reviews[review.nova_id] = expires
        await self._show_review(interaction, review)

    def review_screen(self, review: Review, note: str | None = None) -> tuple[discord.Embed, discord.ui.View]:
        shop_mod = _shop_mod()
        svc, off = self._service(review.service_key)
        bd = self.apply_discounts(review, off, promo_code=review.promo_code) if off else None
        balance = self.shop.db.get_balance(review.user_id)
        e = discord.Embed(title=f"\U0001f9fe Confirm your {svc['name']} order", color=shop_mod.COLOR_SHOP)
        e.description = note or ""
        e.add_field(name="Store", value=review.store or "—", inline=False)
        e.add_field(name="Items", value=items_text(review.items)[:1024] or "—", inline=False)
        if review.address:
            e.add_field(name="Deliver to", value=review.address, inline=False)
            e.add_field(name="Delivery fee", value=fmt(review.delivery_fee))
            e.add_field(name="Tip", value=fmt(review.tip))
        e.add_field(name="Recipient" if review.address else "Name for pickup", value=review.pickup_name or "—", inline=True)
        if svc.get("offers", {}).get(OFFER_KEY, {}).get("percent") is not None:
            e.add_field(name="Menu price", value=f"~~{fmt(review.total_cents)}~~", inline=True)
            if review.total_cents > review.price_cents:
                e.add_field(name="You save", value=f"**{fmt(review.total_cents - review.price_cents)}**", inline=True)
        if bd and bd.discount_cents > 0:
            e.add_field(name="Discounts", value=f"-{fmt(bd.discount_cents)} ({', '.join(bd.labels)})", inline=True)
        e.add_field(name="You pay", value=f"**{fmt(review.price_cents)}**", inline=True)
        e.add_field(name="Wallet", value=fmt(balance), inline=True)
        view = NovaReviewView(review)
        if balance >= review.price_cents:
            e.add_field(name="After purchase", value=fmt(balance - review.price_cents), inline=True)
            view.add_item(ConfirmButton(review))
        else:
            s = self.shop.settings()
            shortfall = review.price_cents - balance
            topup = max(shortfall, s["topup_min_cents"])
            e.color = shop_mod.COLOR_WARN
            e.add_field(name="You need", value=f"**{fmt(shortfall)}** more", inline=True)
            cs = self.shop.db.create_checkout_session(
                review.user_id, "nova", review.service_key,
                {"cart_code": review.cart_code, "tip": review.tip, "service_key": review.service_key,
                 "promo_code": review.promo_code},
                review.price_cents,
            )
            intent = {"session_id": cs["id"], "service": review.service_key, "offer": OFFER_KEY, "qty": 1}
            if topup <= s["topup_max_cents"]:
                view.add_item(shop_mod.TopUpForOrderButton(topup, intent))
            else:
                view.add_item(shop_mod.NavButton("Top up", "topup", emoji="➕",
                                                 style=discord.ButtonStyle.primary, intent=intent))
            e.set_footer(text="Your cart code is saved! After topping up, press Continue Checkout in your DM.")
        if self.shop.db.has_active_promos():
            view.add_item(ApplyPromoNovaButton(review))
        if review.expires:
            e.add_field(name="Review expires", value=f"<t:{int(review.expires)}:R>")
        view.add_item(CancelButton(review))
        if not e.footer.text:
            e.set_footer(text="Nothing is charged until you press Confirm. Confirm before the review expires.")
        return e, view

    async def _show_review(self, interaction: discord.Interaction, review: Review, note: str | None = None) -> None:
        embed, view = self.review_screen(review, note)
        await interaction.edit_original_response(embed=embed, view=view)

    async def _edit(self, interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View | None = None):
        await interaction.edit_original_response(embed=embed, view=view)

    def _error(self, text: str) -> discord.Embed:
        return discord.Embed(title="❌ Couldn't continue", description=text, color=_shop_mod().COLOR_ERR)

    def _customer_message(self, code: str | None, message: str | None) -> str:
        if code in BUSY_CODES:
            return "We're busy placing other orders. Please try again in a minute." + NOT_CHARGED
        if code in ("invalid_cart", "not_found"):
            return "That cart code wasn't found or has expired (codes last 48 hours). Build the cart again." + NOT_CHARGED
        if code in ("unauthorized", "forbidden", "plan_required", "plan_no_api", "plan_limit", "balance_required",
                    "network", "internal_error") or (code or "").startswith("http_"):
            return "This is temporarily unavailable. Please try again later." + NOT_CHARGED
        text = (message or "That order couldn't be placed.").strip()
        return text if "charged" in text.lower() else text + NOT_CHARGED

    async def _api_problem(self, exc: NovaError) -> None:
        if exc.is_auth:
            await self.shop.alert_owner("nova-auth", f"\U0001f6a8 **Shop:** Nova Labs refused the API key (`{exc.code}`: "
                                        f"{exc.message}). Check `NOVA_API` and your Nova plan.", cooldown=3600)
        elif exc.code in ("balance_required", "plan_limit"):
            await self.shop.alert_owner(f"nova-{exc.code}", f"\U0001f6a8 **Shop:** Nova Labs: {exc.message}", cooldown=900)

    async def _cancel_quietly(self, key: str, nova_id: str) -> None:
        try:
            await self.client.cancel(key, nova_id)
            self._reviews.pop(nova_id, None)
        except NovaError as exc:
            logger.info("Nova cancel %s failed: %s", nova_id, exc)

    async def cancel_review(self, interaction: discord.Interaction, review: Review) -> None:
        review.done = True
        await interaction.response.edit_message(
            embed=discord.Embed(title="Cancelled", description="Nothing was ordered or charged.", color=_shop_mod().COLOR_INFO),
            view=None)
        await self._cancel_quietly(review.service_key, review.nova_id)

    async def confirm_review(self, interaction: discord.Interaction, review: Review) -> None:
        shop_mod = _shop_mod()
        await interaction.response.defer()
        await self._edit(interaction, discord.Embed(title="⏳ Placing your order…", color=shop_mod.COLOR_INFO))
        outcome = await self.place(interaction.user, review)
        if outcome.reconfirm:
            review.done = False
            return await self._show_review(interaction, review, note=f"⚠️ {outcome.message}")
        color = shop_mod.COLOR_OK if outcome.ok else shop_mod.COLOR_ERR
        e = discord.Embed(title=outcome.title, description=outcome.message, color=color)
        view = shop_mod.ShopView()
        view.add_item(shop_mod.NavButton("Wallet", "wallet", emoji="\U0001f45b"))
        await self._edit(interaction, e, view)
        if outcome.ok and outcome.order and outcome.order["status"] == sdb.ORDER_DELIVERED:
            where = await self.shop.deliver(interaction.user, outcome.order, fallback=interaction.followup)
            if where == "failed":
                await interaction.followup.send("Your DMs are closed, so press **Wallet** to see your receipt.",
                                                ephemeral=True)

    # ═══════════════════════════════════════════════════════════════════
    # Placing the order
    # ═══════════════════════════════════════════════════════════════════

    async def place(self, user, review: Review) -> NovaOutcome:
        self.shop.trace("purchase_requested", user_id=user.id, source="nova", service=review.service_key,
                        cart_code=review.cart_code, nova_id=review.nova_id, store=review.store, items=review.items,
                        total_cents=review.total_cents, fee_cents=review.fee_cents, price_cents=review.price_cents,
                        pickup_name=review.pickup_name, wallet_cents=self.shop.db.get_balance(user.id))
        out = await self._place(user, review)
        self.shop.trace_outcome(out, user.id, "nova")
        return out

    async def _place(self, user, review: Review) -> NovaOutcome:
        why = self._available(review.service_key)
        if why:
            return NovaOutcome(False, "Unavailable", why if "charged" in why else why + NOT_CHARGED)
        if (review.expires and time.time() >= review.expires) or time.time() - review.created > REVIEW_SECONDS + 20:
            return NovaOutcome(False, "Review expired", "This review expired. Paste the cart code again." + NOT_CHARGED)
        svc, off = self._service(review.service_key)
        expected = review.price_cents
        bd = self.apply_discounts(review, off, promo_code=review.promo_code)
        price = bd.final_cents
        if price != expected:
            review.price_cents = price
            return NovaOutcome(False, "Price changed", f"The price just changed to **{fmt(price)}**. Please check it again.",
                               reconfirm=True)
        lock = self.shop.user_locks[user.id]
        if lock.locked():
            return NovaOutcome(False, "Please wait", "You already have a purchase in progress.")
        async with lock:
            if self.shop.db.get_balance(user.id) < price:
                return NovaOutcome(False, "Not enough funds", f"This costs **{fmt(price)}**. Top up and try again.",
                                   reconfirm=True)
            try:
                nova_balance = await self.client.balance_cents()
            except NovaError as exc:
                await self._api_problem(exc)
                return NovaOutcome(False, "Temporarily unavailable", "Please try again in a minute." + NOT_CHARGED)
            self.shop.trace("nova_balance", user_id=user.id, source="nova", balance_cents=nova_balance,
                            needed_cents=review.fee_cents)
            if review.subtotal > min(self.shop.settings().get("food_cap", 10000), self.provider_limit()):
                return NovaOutcome(False, "Over subtotal limit", "Please reduce the cart." + NOT_CHARGED)
            if nova_balance < review.fee_cents:
                await self.shop.alert_owner("nova-low-blocked", f"\U0001f6a8 **Shop:** Nova Labs balance is "
                                            f"**{fmt(nova_balance)}** but an order needs **{fmt(review.fee_cents)}** "
                                            f"({svc['name']} for {user} `{user.id}`). Top up your Nova balance.", cooldown=900)
                return NovaOutcome(False, "Temporarily unavailable",
                                   "This is temporarily unavailable. Please let staff know." + NOT_CHARGED)
            release = self.shop.enter_critical()
            try:
                if self.shop.draining:
                    return NovaOutcome(False, "Updating", _shop_mod().UPDATING_MESSAGE)
                order = self.shop.db.create_order_and_charge(
                    user.id, review.service_key, OFFER_KEY, 1, price, provider="nova",
                    list_price_cents=review.total_cents if review.total_cents > 0 else bd.base_cents,
                    discount_cents=bd.discount_cents,
                    promo_code=bd.promo_code,
                )
                if order is None:
                    return NovaOutcome(False, "Not enough funds", "Your wallet or promo code changed. Please check again.", reconfirm=True)
                self.shop.db.set_order_tracking(order["id"], [review.nova_id])
                self._remember_meta(order["id"], {"cart_code": review.cart_code, "nova_id": review.nova_id,
                                                  "store": review.store, "items": review.items,
                                                  "delivery": bool(review.address), "pickup_name": review.pickup_name, "fee_cents": review.fee_cents})
                review.done = True
                self._reviews.pop(review.nova_id, None)
                self._active.add(order["id"])
                try:
                    self.shop.trace("supplier_submit", order_id=order["id"], user_id=user.id, source="nova",
                                    action="confirm", nova_id=review.nova_id)
                    try:
                        o = await self.client.confirm(review.service_key, review.nova_id, wait=CRITICAL_CONFIRM_WAIT)
                        self.shop.trace("supplier_response", order_id=order["id"], source="nova", nova_order=o)
                    except NovaError as exc:
                        self.shop.trace("supplier_rejected", order_id=order["id"], source="nova", level=logging.WARNING,
                                        status=exc.status, code=exc.code, message=exc.message, refused=exc.refused)
                        # Only a refusal of the confirm itself proves nothing was placed (balance_required,
                        # review_expired, plan_limit...). A 404 or anything else is unclear: the reconciler decides.
                        if exc.refused and exc.status != 404:
                            await self._api_problem(exc)
                            return await self._settle(order["id"], {"status": "failed", "error": {
                                "code": exc.code, "message": self._customer_message(exc.code, exc.message)
                                .replace(NOT_CHARGED, "")}})
                        logger.warning("Nova confirm for order %s inconclusive: %s", order["id"], exc)
                        o = {"status": "placing"}
                    finally:
                        release()   # from here the reconciler can always finish it
                    if o["status"] in WORKING and "id" in o:
                        try:
                            o = await self.client.settle(review.service_key, o, LIVE_PLACE_SECONDS)
                            self.shop.trace("supplier_result", order_id=order["id"], source="nova", nova_order=o)
                        except NovaError as exc:     # the confirm went through: never refund on a polling error
                            self.shop.trace("supplier_poll_error", order_id=order["id"], source="nova",
                                            level=logging.WARNING, status=exc.status, code=exc.code, message=exc.message)
                            logger.warning("Polling Nova order %s failed: %s", order["id"], exc)
                            o = {"status": "placing"}
                finally:
                    self._active.discard(order["id"])
                if o["status"] not in FINAL:
                    await self.shop.log(f"⏳ Nova order #{order['id']}: <@{user.id}> {svc['name']} still placing; the "
                                        "reconciler will finish it")
                    return NovaOutcome(True, "⏳ Still placing",
                                       "The store is taking a little longer. **Nothing more to do:** you'll get a DM "
                                       "with your order number, or your wallet will be refunded if it doesn't go through.",
                                       order=self.shop.db.get_order(order["id"]), pending=True)
                return await self._settle(order["id"], o)
            finally:
                release()

    def _remember_meta(self, order_id: int, meta: dict) -> None:
        self.shop.db.kv_set(f"nova_meta:{order_id}", meta)

    def _load_meta(self, order_id: int) -> dict:
        return self.shop.db.kv_get(f"nova_meta:{order_id}") or {}

    async def _settle(self, order_id: int, o: dict) -> NovaOutcome:
        """Settle our order from Nova's final state. Safe to call twice: only the first call acts."""
        order = self.shop.db.get_order(order_id)
        if order is None or order["status"] != sdb.ORDER_PROCESSING:
            return NovaOutcome(False, "Already settled", "This order was already settled.", order=order)
        svc, _off = self._service(order["service"])
        name = svc["name"] if svc else order["service"]
        meta = self._load_meta(order_id)
        uid = order["user_id"]
        self.shop.trace("settling", order_id=order_id, user_id=uid, source="nova", nova_order=o, meta=meta)
        if o["status"] == "placed":
            placed = dict(o.get("order") or {})
            if meta.get("delivery"):
                placed["delivery"] = True
            if not placed.get("pickup_name"):      # restaurant orders don't echo it back; it came with the review
                placed["pickup_name"] = meta.get("pickup_name", "")
            if not placed.get("store"):
                placed["store"] = meta.get("store", "")
            fee = placed.get("fee_cents")
            item = {"receipt": placed, "cart_code": meta.get("cart_code", ""), "nova_id": meta.get("nova_id", "")}
            self.shop.db.finish_order(order_id, status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[item],
                                      track_ids=order["track_ids"],
                                      cost_cents=fee if fee is not None else int(meta.get("fee_cents") or 0),
                                      refund_cents=0, error=None)
            self.shop.spawn(self.shop.award_order_rewards(order_id))
            cost = fee if fee is not None else int(meta.get("fee_cents") or 0)
            await self.shop.log(f"\U0001f354 Nova order #{order_id}: <@{uid}> {name} for {fmt(order['total_cents'])} (placed)"
                                f" · cost {fmt(cost)} · profit {fmt(order['total_cents'] - cost)} · "
                                f"{(meta.get('store') or '?')[:60]} · nova `{meta.get('nova_id', '?')}`")
            self.shop.spawn(self._check_low_balance())
            return NovaOutcome(True, "✅ Order placed", f"Your **{name}** order is in. Your receipt is in your DMs.",
                               order=self.shop.db.get_order(order_id))
        err = o.get("error") or {}
        code, message = err.get("code") or o["status"], err.get("message") or ""
        if code in UNCLEAR_CODES:
            self.shop.db.hold_order(order_id, f"Nova: {code}: {message}")
            await self.shop.alert_owner(f"nova-held:{order_id}",
                                        f"\U0001f6a8 **Shop:** Nova order **#{order_id}** ({name}) for <@{uid}> may have been "
                                        f"placed (`{code}`). It is **held** (charged {fmt(order['total_cents'])}). Check "
                                        f"`GET /placed` or the Nova bot, then `/refund order_id:{order_id}` if it didn't go "
                                        "through.", cooldown=0)
            return NovaOutcome(False, "⏳ Checking with the store",
                               "The store didn't confirm whether this went through. Staff have been told and will either "
                               "send your order details or refund you.", order=self.shop.db.get_order(order_id))
        text = message or ("This review expired." if o["status"] == "expired" else "The store didn't accept this order.")
        self.shop.db.finish_order(order_id, status=sdb.ORDER_FAILED, delivered_qty=0, items=[],
                                  track_ids=order["track_ids"], cost_cents=0, refund_cents=order["total_cents"],
                                  error=f"{code}: {text}"[:300])
        await self.shop.log(f"❌ Nova order #{order_id}: <@{uid}> {name} failed ({code}); refunded {fmt(order['total_cents'])}")
        return NovaOutcome(False, "Order not placed", f"{text}\nYou were **not** charged (refunded {fmt(order['total_cents'])}).",
                           order=self.shop.db.get_order(order_id))

    async def _check_low_balance(self) -> None:
        try:
            cents = await self.client.balance_cents()
        except NovaError:
            return
        if cents < LOW_BALANCE_CENTS:
            await self.shop.alert_owner("nova-low", f"⚠️ **Shop:** Nova Labs balance is down to **{fmt(cents)}**. Top up soon.",
                                        cooldown=6 * 3600)

    # ═══════════════════════════════════════════════════════════════════
    # Recovery
    # ═══════════════════════════════════════════════════════════════════

    async def reconcile(self) -> None:
        """Revisit every Nova order still ``processing`` (every 30 s with the payment checker)."""
        if not self.configured:
            return
        now = time.time()
        for order in self.shop.db.orders_with_status(sdb.ORDER_PROCESSING, self.service_keys, provider=PROVIDER):
            oid = order["id"]
            if oid in self._active:
                continue
            age = now - order["created_at"]
            if not order["track_ids"]:
                await self._hold(order, "the bot stopped before the Nova order id was saved")
                continue
            self._active.add(oid)
            try:
                await self._reconcile_one(order, age)
            except Exception:
                logger.exception("Reconciling Nova order %s failed", oid)
            finally:
                self._active.discard(oid)

    async def _reconcile_one(self, order: dict, age: float) -> None:
        key, nova_id = order["service"], order["track_ids"][0]
        try:
            o = await self.client.get_order(key, nova_id)
            self.shop.trace("reconcile_poll", order_id=order["id"], source="nova", level=logging.DEBUG,
                            age_s=int(age), status=o.get("status"))
            if o["status"] == "review":      # charged but the confirm never arrived: the customer already said yes
                try:
                    o = await self.client.confirm(key, nova_id, wait=0)
                except NovaError as exc:
                    if not exc.refused or exc.status == 404:   # unclear: held below, never refunded
                        raise
                    await self._api_problem(exc)
                    o = {"status": "failed", "error": {"code": exc.code, "message": exc.message}}
        except NovaError as exc:
            if exc.status == 404:
                return await self._hold(order, "Nova no longer has this order (finished over an hour ago, or lost)")
            if age > HOLD_AFTER_SECONDS:
                await self._hold(order, f"Nova kept failing to answer ({exc.code})")
            return
        if o["status"] in FINAL:
            outcome = await self._settle(order["id"], o)
            await self._notify(order, outcome)
        elif age > HOLD_AFTER_SECONDS:
            await self._hold(order, f"still `{o['status']}` after {int(age // 60)} min")

    async def _notify(self, order: dict, outcome: NovaOutcome) -> None:
        if outcome.order is None or outcome.title == "Already settled":
            return
        user = await self.shop.fetch_user(order["user_id"])
        if user is None:
            return
        if outcome.ok:
            await self.shop.deliver(user, outcome.order)
        elif outcome.order["status"] == sdb.ORDER_FAILED:
            await self.shop.dm(user.id, content=f"❌ Your order #{order['id']} wasn't placed. "
                                                f"{fmt(order['total_cents'])} was refunded to your wallet.")

    async def _hold(self, order: dict, reason: str) -> None:
        if self.shop.db.hold_order(order["id"], reason):
            await self.shop.alert_owner(f"nova-held:{order['id']}",
                                        f"\U0001f6a8 **Shop:** Nova order **#{order['id']}** for <@{order['user_id']}> is "
                                        f"**held**: {reason}. They were charged {fmt(order['total_cents'])}. Check the "
                                        f"Nova bot's placed orders, then `/refund order_id:{order['id']}` or send the "
                                        "details yourself.", cooldown=0)

    # ═══════════════════════════════════════════════════════════════════
    # Receipts
    # ═══════════════════════════════════════════════════════════════════

    def receipt_header(self, order: dict) -> discord.Embed:
        svc, _ = self._service(order["service"])
        name = svc["name"] if svc else order["service"]
        return discord.Embed(title=f"\U0001f389 Your {name} order #{order['id']}",
                             description="Your order has been placed. Give the pickup name below at the counter, "
                                         "and save this message.",
                             color=_shop_mod().COLOR_OK)

    def receipt_embeds(self, order: dict) -> list[discord.Embed]:
        svc, _ = self._service(order["service"])
        name = svc["name"] if svc else order["service"]
        embeds = []
        for item in order["items"]:
            r = item.get("receipt") or {}
            e = discord.Embed(title=f"{(svc or {}).get('emoji', '')} {name} receipt".strip(), color=_shop_mod().COLOR_OK)
            for label, value, inline in (("Store", r.get("store"), False), ("Recipient" if r.get("delivery") else "Name for pickup", r.get("pickup_name"), True),
                                         ("Ready", r.get("ready"), True), ("Order number", r.get("reference"), True),
                                         ("Items", items_text(r.get("items") or []), False)):
                if value:
                    e.add_field(name=label, value=str(value)[:1024], inline=inline)
            if r.get("progress"):
                e.add_field(name="Live status", value=str(r["progress"])[:100], inline=True)
            links = []
            if r.get("track_url"):
                links.append(f"[Track your order]({r['track_url']})")
            if r.get("map_url") and r.get("map_url") != r.get("track_url"):
                links.append(f"[Live courier map]({r['map_url']})")
            if r.get("manage_url") and r.get("manage_url") not in (r.get("track_url"), r.get("map_url")):
                links.append(f"[Manage delivery]({r['manage_url']})")
            if links:
                e.description = " · ".join(links)
            e.set_footer(text=f"Order #{order['id']}")
            embeds.append(e)
        return embeds


def items_text(items: list) -> str:
    lines = []
    for i in items:
        opts = f" ({', '.join(i['options'])})" if i.get("options") else ""
        lines.append(f"{i.get('quantity', 1)}× {i.get('name', 'Item')}{opts}")
    return "\n".join(lines)


def _flow() -> NovaShop:
    return _shop_mod().get_shop().nova


class CartCodeModal(discord.ui.Modal):
    def __init__(self, key: str):
        super().__init__(title=f"{SERVICES[key]['name']} order"[:45])
        self.key = key
        self.code = discord.ui.TextInput(label="Cart code", placeholder="e.g. TG443E", min_length=4, max_length=80)
        self.add_item(self.code)
        self.tip = None
        if sdb.ALT_OF.get(key, key) in ("fiveguys", "wingstop", "carlsjr", "hardees", "smoothieking", "redrobin"):
            self.tip = discord.ui.TextInput(label="Delivery tip in dollars (0-5, pickup blank)", required=False, max_length=4)
            self.add_item(self.tip)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.tip.value.strip() if self.tip else ""
        if raw and not re.fullmatch(r"(?:[0-4](?:[.][0-9]{1,2})?|5(?:[.]00?)?)", raw):
            return await interaction.response.send_message("Enter a tip between $0 and $5.", ephemeral=True)
        await _shop_mod().run_safely(interaction, _flow().begin(interaction, self.key, self.code.value, round(float(raw or 0)*100)))


class NovaReviewView(discord.ui.View):
    def __init__(self, review: Review):
        super().__init__(timeout=max(1, min(REVIEW_SECONDS, review.expires - time.time())) if review.expires else REVIEW_SECONDS)
        self.review = review

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.review.user_id

    async def on_timeout(self) -> None:
        if not self.review.done:       # frees Nova's hold right away instead of after 5 minutes
            await _flow()._cancel_quietly(self.review.service_key, self.review.nova_id)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        logger.exception("Nova review view error", exc_info=error)
        await _shop_mod()._safe_respond(interaction, "⚠️ Something went wrong. Please try again.")


class ApplyPromoNovaButton(discord.ui.Button):
    def __init__(self, review: Review):
        super().__init__(label="Apply Promo", emoji="\U0001f39f\ufe0f", style=discord.ButtonStyle.secondary)
        self.review = review

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ApplyPromoNovaModal(self.review))


class ApplyPromoNovaModal(discord.ui.Modal, title="Apply promo code"):
    code = discord.ui.TextInput(label="Promo code", placeholder="Enter code", max_length=32)

    def __init__(self, review: Review):
        super().__init__()
        self.review = review

    async def on_submit(self, interaction: discord.Interaction):
        norm = self.code.value.strip().upper()
        _, off = _flow()._service(self.review.service_key)
        base, _ = _flow()._base_and_floor(self.review, off)
        promo, err = validate_promo(_flow().shop.db, norm, interaction.user.id, self.review.service_key, base)
        if err or not promo:
            return await interaction.response.send_message(f"\u274c {err or 'Invalid code.'}", ephemeral=True)
        self.review.promo_code = promo["code"]
        embed, view = _flow().review_screen(self.review, note=f"\u2705 Applied promo `{promo['code']}`.")
        await _shop_mod().run_safely(interaction, interaction.response.edit_message(embed=embed, view=view))


class ConfirmButton(discord.ui.Button):
    def __init__(self, review: Review):
        super().__init__(label=f"Confirm · {fmt(review.price_cents)}", emoji="✅", style=discord.ButtonStyle.success)
        self.review = review

    async def callback(self, interaction: discord.Interaction):
        if self.review.done:
            return await interaction.response.send_message("This order was already confirmed or cancelled.", ephemeral=True)
        self.review.done = True
        self.disabled = True
        await _shop_mod().run_safely(interaction, _flow().confirm_review(interaction, self.review))


class CancelButton(discord.ui.Button):
    def __init__(self, review: Review):
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)
        self.review = review

    async def callback(self, interaction: discord.Interaction):
        if self.review.done:
            return await interaction.response.send_message("This order was already confirmed or cancelled.", ephemeral=True)
        await _shop_mod().run_safely(interaction, _flow().cancel_review(interaction, self.review))
