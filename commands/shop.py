"""Shop: customer dashboard, wallet top-ups, payment verification and purchases.

Flow
----
1. A permanent dashboard message in SHOP_CHANNEL_ID lists services, prices and
   stock, with Shop / Top Up / Wallet buttons.
2. Top Up: pick an amount and a method. Cash App / Venmo / Zelle / PayPal get a
   unique code to put in the payment note; Card gets a Stripe Checkout link.
3. The customer presses "I've paid". Every 30 seconds the bot checks Gmail
   (or Stripe) for the payment. A matching code + exact amount credits the
   wallet automatically.
4. If nothing is found within the verify timeout, or the amount is wrong, the
   owner gets a DM with Approve / Credit different amount / Deny buttons.
5. After a top-up the customer is DMed their balance, plus a button to finish
   the order they were trying to place (if any).
6-7. Shop: pick a service, an offer and a quantity; the bot buys from
   oh-my-otp and DMs the coupons.
"""

from __future__ import annotations

import asyncio
import io
import math
import contextlib
import logging
import os
import re
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import (
    GMAIL_ADDRESS, GMAIL_APP_PASSWORD, GMAIL_FOLDER, OTP_API_BASE, OTP_API_KEY,
    OWNER_ID, PAYMENT_RECIPIENTS, SHOP_ADMIN_IDS, ZELLE_GMAIL_ADDRESS, ZELLE_GMAIL_APP_PASSWORD, SHOP_CHANNEL_ID, SHOP_LOG_CHANNEL_ID, STRIPE_SECRET_KEY,
    SUCCESS_CHANNEL_ID, SUCCESS_WEBHOOK_URL,
)
from utils import shop_db as sdb
from utils.logsafe import safe_json
from utils.order_helpers import (
    CATEGORY_META, CATEGORY_ORDER, fulfillment_badge, search_services,
    service_category, service_fulfillment, service_price_summary,
)
from utils.otp_client import MAX_QTY_PER_REQUEST, OTPClient, OTPError, parse_money_value
from utils.payment_verifier import GmailWatcher, PaymentEmail, evaluate_match, is_connection_limit
from utils.retention import apply_order_rewards, compute_price_breakdown, is_happy_hour_now, retention_settings, validate_promo
from utils.shop_db import PAYMENT_METHOD_ORDER, ShopDB
from utils.shop_utils import (
    DIRECT_METHOD_NOTES, PAYMENT_EMOJIS, card_charge_cents, fmt, method_instructions, method_with_emoji, parse_money,
    payment_link,
)
from utils.stripe_client import StripeClient, StripeError

logger = logging.getLogger("zrbot.shop")
UNMATCHED_TRACE_WINDOW = 2 * 3600   # seconds

DATA_DIR = Path(os.environ.get("DATA_PATH", Path(__file__).resolve().parent.parent / "data"))

COLOR_SHOP = 0xCC0000
COLOR_OK = 0x57F287
COLOR_WARN = 0xFEE75C
COLOR_ERR = 0xED4245
COLOR_INFO = 0x5865F2

CHECK_INTERVAL_SECONDS = 30
CLOSED_STRIPE_RECHECK_SECONDS = 15 * 60   # backoff for already-closed Stripe sessions in the 24h late-payment window
# Gmail's "too many simultaneous connections" clears by itself (stale connections, e.g. from the
# container a deploy just replaced, time out), so only alert if it lasts this long.
GMAIL_LIMIT_ALERT_AFTER_SECONDS = 15 * 60
DASHBOARD_REFRESH_SECONDS = 180
LATE_EMAIL_WINDOW_SECONDS = 3 * 86400
UNMATCHED_KEEP_SECONDS = 2 * 86400
VIEW_TIMEOUT = 900
# Interrupted oh-my-otp orders newer than this are replayed on startup (their idempotency keys are still fresh).
CVS_REPLAY_WINDOW_SECONDS = 3600

GENERIC_UNAVAILABLE = (
    "This item is temporarily unavailable. Please let staff know so we can fix it. "
    "You have **not** been charged."
)

_shop: "Shop | None" = None


def get_shop() -> "Shop":
    if _shop is None:
        raise RuntimeError("shop not initialised")
    return _shop


def is_admin(user_id: int) -> bool:
    return user_id in SHOP_ADMIN_IDS


def ts(t: float | None, style: str = "R") -> str:
    return f"<t:{int(t)}:{style}>" if t else "—"


def sorted_offers(svc: dict) -> list[tuple[str, dict]]:
    def order(kv):
        try:
            return (0, float(kv[0]))
        except ValueError:      # non-numeric keys (Woolix tiers) keep their declared order, after the numeric ones
            return (1, 0.0)
    return sorted(svc["offers"].items(), key=order)


PICKUP_HEADING = "\U0001f37d\ufe0f Food & drinks \u00b7 store pickup"


def is_pickup(svc: dict) -> bool:
    """Woolix and Nova services: one order picked up in store, no stock count."""
    return svc.get("provider") in ("woolix", "nova")


def build_success_embed(order: dict, svc: dict | None, num: int, *, include_date: bool = False) -> discord.Embed:
    """Anonymous public order-success embed (service name + savings only, zero PII or supplier names)."""
    svc = svc or {}
    raw_name = svc.get("name") or order.get("service", "Order").upper()
    pub_name = raw_name[:-2] if raw_name.endswith(" 2") else raw_name
    emoji = (svc.get("emoji") or "").strip()
    head = f"{emoji} **{pub_name}**" if emoji else f"**{pub_name}**"
    offer = str(order.get("offer") or "")
    qty = int(order.get("delivered_qty") or order.get("qty") or 1)
    paid = int(order.get("unit_price_cents") or 0) * qty
    off = (svc.get("offers") or {}).get(offer) or {}
    service_key = str(order.get("service") or "")

    if service_key == "cvs" and offer.isdigit():
        saved = max(0, int(offer) * 100 * qty - paid)
        detail = f"Saved **{fmt(saved)}** *(coupon value)*" if saved > 0 else "Order delivered"
    elif service_key == "cvs" and offer == "50%":
        detail = "50% off coupon delivered"
    elif service_key in ("ikea", "ikea_woolix") and offer == "20off":
        saved = max(0, 2000 * qty - paid)
        detail = f"Saved **{fmt(saved)}** *(coupon value)*" if saved > 0 else "Order delivered"
    elif off.get("percent") is not None:
        list_c = order.get("list_price_cents")
        if isinstance(list_c, int) and list_c > paid:
            saved = list_c - paid
        else:
            pct = float(off["percent"])
            saved = max(0, round(paid / (pct / 100.0)) - paid) if pct > 0 else 0
        detail = f"Saved **{fmt(saved)}**" if saved > 0 else "Order delivered"
    else:
        detail = "Order delivered"

    desc = f"{head} — {detail}"
    ts_val = order.get("created_at")
    if include_date and ts_val:
        desc += f"\n-# <t:{int(ts_val)}:d>"
    return discord.Embed(title=f"\u2705 Success #{num}", description=desc, color=COLOR_OK)


def is_otp(svc: dict | None) -> bool:
    """oh-my-otp services (no provider field): counted stock, bought in bulk, delivered instantly."""
    return bool(svc) and svc.get("provider") in (None, "otp")


def is_woolix_coupon(svc: dict | None) -> bool:
    """Synchronous Woolix coupon services (IKEA Family rewards): counted stock, instant DM delivery."""
    return bool(svc) and svc.get("provider") == "woolix_coupon"


def is_stock_coupon(svc: dict | None) -> bool:
    return is_otp(svc) or is_woolix_coupon(svc)


def pickup_text(services: list[dict]) -> str:
    """One compact block for every pickup service: name, price(s), then what you get."""
    lines = []
    for svc in services:
        offers = [off for _, off in sorted_offers(svc) if off.get("enabled")]
        if not offers:
            continue
        if any(off.get("percent") is not None for off in offers):   # Nova / Woolix Food Pickup: a share of the total
            from commands.nova_shop import price_text
            prices = price_text(svc)
        elif len(offers) == 1 and offers[0]["label"] in ("Order", "Free order"):
            prices = f"**{fmt(offers[0]['price_cents'])}**"
        elif len(offers) > 2:   # e.g. KFC's four tiers: too long to list on one line
            prices = f"from **{fmt(min(off['price_cents'] for off in offers))}**"
        else:
            prices = " \u00b7 ".join(f"{off['label']} **{fmt(off['price_cents'])}**" for off in offers)
        desc = re.sub(r",? ready for pickup\.?$", "", svc.get("description", "")).strip()
        head = f"{svc.get('emoji', '')} **{svc['name']}** \u2014 {prices}".strip()
        lines.append(head + (f"\n-# {desc}" if desc else ""))
    return "\n".join(lines)


# oh-my-otp services that deliver a login (not a barcode): service key -> how to use it + which fields to show.
ACCOUNT_SERVICES: dict[str, dict] = {
    "chevron": {
        "how": "Sign in to the Chevron Texaco Rewards app with the details below to use the welcome offer.",
        "fields": [("welcomeSubText", "Offer"), ("offerExpiry", "Offer expires"), ("phone", "Phone"),
                   ("email", "Email"), ("password", "Password")],
        "link": ("location_check", "Find a participating station"),
    },
    "bk_otp": {
        "how": "Sign in to the Burger King app with the details below to claim 1 available reward item (selection varies by store).",
        "fields": [("reward", "Reward"), ("email", "Email"), ("password", "Password"), ("phone", "Phone")],
        "link": (None, None),
    },
}


def account_embed(service_key: str, name: str, item: dict, i: int, n: int, order_id: int) -> discord.Embed:
    spec = ACCOUNT_SERVICES[service_key]
    e = discord.Embed(title=f"{name} account ({i}/{n})", color=COLOR_SHOP)
    shown = set()
    for key, label in spec["fields"]:
        value = item.get(key)
        if value not in (None, ""):
            shown.add(key)
            inline = key not in ("welcomeSubText",)
            e.add_field(name=label, value=f"`{str(value)[:1000]}`" if inline else str(value)[:1024], inline=inline)
    link_key, link_label = spec.get("link", (None, None))
    url = item.get(link_key) if link_key else None
    if isinstance(url, str) and url.startswith("https://"):
        shown.add(link_key)
        e.description = f"[{link_label}]({url})"
    for key, value in list(item.items()):
        if key not in shown and value not in (None, "") and len(e.fields) < 10:
            e.add_field(name=str(key)[:256], value=f"`{str(value)[:1000]}`", inline=False)
    e.set_footer(text=f"Order #{order_id}")
    return e


def _embed_fingerprint(embed: discord.Embed) -> str:
    d = embed.to_dict()
    d.pop("timestamp", None)
    return repr(d)


@dataclass
class PurchaseOutcome:
    ok: bool
    title: str
    message: str
    order: dict | None = None
    shortfall_cents: int = 0
    balance_cents: int | None = None

    @property
    def insufficient(self) -> bool:
        return self.shortfall_cents > 0


UPDATING_MESSAGE = ("\U0001f527 The bot is updating and will be back in about a minute. "
                    "Please try again shortly. You have **not** been charged.")


async def _safe_respond(interaction: discord.Interaction, content: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)
    except discord.HTTPException:
        pass


async def run_safely(interaction: discord.Interaction, coro) -> None:
    """Run an interaction handler, reporting unexpected errors to the user and owner."""
    try:
        await coro
    except Exception as exc:
        ref = error_ref()
        logger.exception("Shop interaction failed ref=%s %s", ref, interaction_context(interaction))
        if _shop is not None:
            _shop.trace("interaction_error", user_id=interaction.user.id, level=logging.ERROR, ref=ref,
                        error=repr(exc)[:500], context=interaction_context(interaction))
        await _safe_respond(interaction, "⚠️ Something went wrong. Please try again, or contact staff if it keeps "
                                         f"happening (reference `{ref}`).")
        if _shop is not None:
            await _shop.alert_owner(f"error:{type(exc).__name__}",
                                    f"⚠️ Shop error `{ref}` for {interaction.user} ({interaction.user.id}): `{exc!r}`. "
                                    f"Details: `/shoplog search text:{ref}`"[:1900],
                                    cooldown=300)


def error_ref() -> str:
    return "E-" + secrets.token_hex(3).upper()


def interaction_context(interaction: discord.Interaction) -> str:
    """Who did what where, for an error log line."""
    try:
        data = interaction.data or {}
        what = data.get("custom_id") or data.get("name") or "?"
        values = data.get("values")
        return (f"user={interaction.user.id} type={getattr(interaction.type, 'name', interaction.type)} what={what}"
                + (f" values={values}" if values else "")
                + f" guild={interaction.guild_id} channel={interaction.channel_id}")
    except Exception:
        return "?"


def is_public_message(interaction: discord.Interaction) -> bool:
    """True when the interaction's message is visible to the whole server (a channel post, not an ephemeral
    reply or a DM). Shop flows must never edit such a message: everyone would see the customer's screen."""
    msg = interaction.message
    return msg is not None and interaction.guild is not None and not msg.flags.ephemeral


async def defer_flow(interaction: discord.Interaction) -> None:
    """Defer a modal submit / click so the next screen goes to the customer only: edit the private message it
    came from, or, if it came from a public post (a service channel's Order button), start a new private reply."""
    if is_public_message(interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
    else:
        await interaction.response.defer()


class ShopView(discord.ui.View):
    """A customer's own shop screen. These only ever live in ephemeral replies or DMs."""

    def __init__(self, timeout: float | None = VIEW_TIMEOUT):
        super().__init__(timeout=timeout)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Belt and braces: if a customer's screen ever ends up on a public post, nobody can drive it from there.
        if is_public_message(interaction):
            await interaction.response.send_message(
                "This menu isn't yours. Press **Order** or **Buy** on the channel's message to start your own.",
                ephemeral=True)
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        ref = error_ref()
        logger.error("Shop view error ref=%s %s", ref, interaction_context(interaction), exc_info=error)
        if _shop is not None:
            _shop.trace("interaction_error", user_id=interaction.user.id, level=logging.ERROR, ref=ref,
                        error=repr(error)[:500], context=interaction_context(interaction))
        await _safe_respond(interaction, f"⚠️ Something went wrong. Please try again (reference `{ref}`).")


# ═══════════════════════════════════════════════════════════════════════════
# Core shop service
# ═══════════════════════════════════════════════════════════════════════════


class Shop:
    def __init__(self, bot: commands.Bot, db: ShopDB | None = None):
        self.bot = bot
        self.db = db or ShopDB(DATA_DIR / "shop.db")
        self.otp = OTPClient(OTP_API_KEY, OTP_API_BASE)
        from commands.woolix_shop import WoolixShop  # deferred: that module imports this one
        self.woolix = WoolixShop(self)
        from commands.nova_shop import NovaShop
        self.nova = NovaShop(self)
        from commands.service_channels import ServiceChannels
        self.channels = ServiceChannels(self)
        from commands.balance_board import BalanceBoard
        self.balances = BalanceBoard(self)
        self.db.on_order_finished = self.balances.poke
        self.stripe = StripeClient(STRIPE_SECRET_KEY)
        self.gmail = GmailWatcher(GMAIL_ADDRESS, GMAIL_APP_PASSWORD, GMAIL_FOLDER)
        zelle_addr = (ZELLE_GMAIL_ADDRESS or self._zelle_handle_email()).strip().lower()
        self.zelle_gmail = GmailWatcher(zelle_addr, ZELLE_GMAIL_APP_PASSWORD, GMAIL_FOLDER)
        # Addresses a payment email must be (DKIM-provably) sent to before it can auto-credit.
        self._traced_unmatched: set[str] = set()   # each unmatched payment email is traced once, not every poll
        self.recipients: set[str] = {a for a in {GMAIL_ADDRESS.strip().lower()} | PAYMENT_RECIPIENTS if a}
        if self.zelle_gmail.configured:
            self.recipients.add(zelle_addr)
        self.gmail_errors: dict[str, str] = {}           # inbox address -> last error
        self.gmail_failing_since_by: dict[str, float] = {}
        self.user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.check_lock = asyncio.Lock()
        self._stock: dict[str, tuple[float, dict[str, int]]] = {}
        self._stripe_checked_at: dict[int, float] = {}
        self.recent_unmatched: list[PaymentEmail] = []
        self._alert_times: dict[str, float] = {}
        self.stock_error: str | None = None
        self.last_check_at: float | None = None
        self._dashboard_fingerprint: str | None = None
        self._started = False
        self._tasks: set[asyncio.Task] = set()
        # Graceful shutdown: once draining, nothing new that moves money starts, and shutdown() waits for
        # the "critical" sections already running (charging a wallet, buying from a supplier, a payment check).
        self.draining = False
        self._critical = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self.install_id = self.db.kv_get("install_id")
        if not self.install_id:
            self.install_id = secrets.token_hex(4)
            self.db.kv_set("install_id", self.install_id)
        self.checker = tasks.loop(seconds=CHECK_INTERVAL_SECONDS)(self._checker_tick)
        self.dashboard_refresher = tasks.loop(seconds=DASHBOARD_REFRESH_SECONDS)(self._dashboard_tick)

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── graceful shutdown ───────────────────────────────────────────────

    def enter_critical(self):
        """Mark work that must not be cut off by a deploy. Returns an idempotent ``release()``."""
        self._critical += 1
        self._idle.clear()
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            self._critical -= 1
            if self._critical <= 0:
                self._critical = 0
                self._idle.set()
        return release

    @contextlib.asynccontextmanager
    async def critical(self):
        release = self.enter_critical()
        try:
            yield
        finally:
            release()

    @property
    def in_progress(self) -> int:
        return self._critical

    async def shutdown(self, grace_seconds: float) -> bool:
        """Stop starting new money-moving work, wait up to ``grace_seconds`` for running work, then stop the loops.

        Returns True if everything finished in time. Anything cut off anyway is recovered on the next start
        (orders are replayed or reconciled, payments rechecked).
        """
        self.draining = True
        logger.info("Shutdown: draining, %d operation(s) in progress", self._critical)
        clean = True
        try:
            await asyncio.wait_for(self._idle.wait(), timeout=grace_seconds)
        except asyncio.TimeoutError:
            clean = False
            logger.warning("Shutdown: %d operation(s) still running after %ss; startup recovery will finish them",
                           self._critical, grace_seconds)
        for loop in (self.checker, self.dashboard_refresher):
            if loop.is_running():
                loop.cancel()
        self.balances.stop()
        for client in (self.otp, self.stripe, self.woolix.client, self.nova.client):
            try:
                await client.close()
            except Exception:
                logger.debug("Closing %r failed", client, exc_info=True)
        for w in (self.gmail, self.zelle_gmail):
            try:
                await asyncio.wait_for(asyncio.to_thread(w.close), timeout=5)
            except Exception:
                logger.debug("Gmail logout failed", exc_info=True)
        logger.info("Shutdown: shop stopped%s", "" if clean else " (some work was cut off)")
        return clean

    # ── Gmail inboxes ───────────────────────────────────────────────────

    def _zelle_handle_email(self) -> str:
        try:
            handle = (self.db.get_settings().get("payment_methods", {}).get("zelle", {}) or {}).get("handle") or ""
        except Exception:
            return ""
        return handle if "@" in handle else ""

    @property
    def inboxes(self) -> list[GmailWatcher]:
        """Every configured inbox, the main one first (a Zelle inbox that's the same account is skipped)."""
        out = [self.gmail] if self.gmail.configured else []
        z = self.zelle_gmail
        if z.configured and all(z.address.lower() != w.address.lower() for w in out):
            out.append(z)
        return out

    @property
    def email_configured(self) -> bool:
        return bool(self.inboxes)

    @property
    def gmail_error(self) -> str | None:
        """All current inbox errors in one line (None when every inbox is fine)."""
        if not self.gmail_errors:
            return None
        if len(self.inboxes) <= 1:
            return next(iter(self.gmail_errors.values()))
        return "; ".join(f"{addr}: {err}" for addr, err in self.gmail_errors.items())

    def _gmail_ok(self, w: GmailWatcher) -> None:
        since = self.gmail_failing_since_by.pop(w.address, None)
        self.gmail_errors.pop(w.address, None)
        if since is not None:
            logger.info("Gmail %s reachable again after %.0fs", w.address, time.time() - since)

    def _gmail_failed(self, w: GmailWatcher, exc: BaseException) -> float:
        """Record a failure; returns how long this inbox has been failing."""
        now = time.time()
        self.gmail_errors[w.address] = str(exc)
        return now - self.gmail_failing_since_by.setdefault(w.address, now)

    async def check_inbox_logins(self) -> dict[str, str | None]:
        """Log in to each inbox; address -> None if OK, else the error."""
        results: dict[str, str | None] = {}
        for w in self.inboxes:
            try:
                await asyncio.to_thread(w.check_login)
                self._gmail_ok(w)
                results[w.address] = None
            except Exception as exc:
                self._gmail_failed(w, exc)
                results[w.address] = str(exc)
        return results

    # ── settings helpers ────────────────────────────────────────────────

    def settings(self) -> dict:
        settings = self.db.get_settings()
        # Only route before checkout. Provider-specific handlers reject stale reviews.
        readings = self.balances.readings if hasattr(self, "balances") else {}
        def unavailable(provider):
            r = readings.get(provider, {})
            return r.get("failures", 0) >= 2 or r.get("cents") == 0
        services = settings["services"]
        for key in sdb.SWITCHABLE:
            main, alt = services[key], services[key + sdb.ALT_SUFFIX]
            if not main.get("enabled") or not main.get("auto_route", not main.get("provider_choice")):
                continue
            provider = main["provider"]
            other = alt["provider"]
            low = readings.get(provider, {}).get("low") and readings.get(other, {}).get("low") is False
            if (unavailable(provider) or low or not getattr(self, provider).configured) and (
                    getattr(self, other).configured and not unavailable(other)):
                for svc, new in ((main, other), (alt, provider)):
                    svc.update(provider=new, description=sdb.provider_spec(key, new)["description"])
        for svc in services.values():
            if unavailable(svc.get("provider") or "otp"):
                svc["enabled"] = False
        return settings

    def enabled_services(self, s: dict) -> list[tuple[str, dict]]:
        # Woolix services stay hidden until WOOLIX_API_KEY (and, for Panda / Burger King, the card) is set;
        # Nova services until NOVA_API is set.
        keys = [k for k, v in s["services"].items() if v.get("enabled") and self.service_ready(k, v)]
        return [(k, s["services"][k]) for k in sdb.pair_order(keys)]    # "Wingstop 2" right after "Wingstop"

    def service_ready(self, key: str, svc: dict) -> bool:
        if svc.get("provider") == "woolix":
            return self.woolix.service_ready(key)
        if svc.get("provider") == "woolix_coupon":
            return self.woolix.configured
        if svc.get("provider") == "nova":
            return self.nova.service_ready(key)
        return True

    def is_vip(self, user: discord.abc.User | int, guild: discord.Guild | None = None) -> bool:
        """True when VIP pricing is enabled and the user holds the configured Discord role."""
        r = retention_settings(self.settings())
        role_id_str = str(r.get("vip_role_id") or "").strip()
        if not r.get("vip_enabled") or not role_id_str.isdigit():
            return False
        role_id = int(role_id_str)
        if any(getattr(role, "id", None) == role_id for role in getattr(user, "roles", None) or []):
            return True
        # DMs and supplier repricing only know the user id: ask the server that owns the role.
        uid = getattr(user, "id", user)
        for g in ([guild] if guild else []) + list(self.bot.guilds):
            if getattr(g, "get_role", None) and g.get_role(role_id):
                member = g.get_member(uid)
                return any(getattr(role, "id", None) == role_id for role in getattr(member, "roles", None) or [])
        return False

    async def post_order_success(self, order_id: int) -> None:
        """Send an anonymous success embed to #order-success using a persistent counter starting at #35."""
        if not SUCCESS_WEBHOOK_URL and not SUCCESS_CHANNEL_ID:
            return
        order = self.db.get_order(order_id)
        if not order or order.get("status") != sdb.ORDER_DELIVERED:
            return
        num = self.db.claim_success_number(order_id, start_at=35)
        if num is None:
            return
        svc = self.settings()["services"].get(order["service"])
        embed = build_success_embed(order, svc, num, include_date=False)
        if SUCCESS_WEBHOOK_URL:
            try:
                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        SUCCESS_WEBHOOK_URL,
                        json={"embeds": [embed.to_dict()]},
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp:
                        if resp.status < 300:
                            return
                        logger.warning("Success webhook returned HTTP %s for order #%s", resp.status, order_id)
            except Exception:
                logger.exception("Success webhook failed for order #%s", order_id)
        if str(SUCCESS_CHANNEL_ID).isdigit():
            try:
                ch = self.bot.get_channel(int(SUCCESS_CHANNEL_ID))
                if ch is None:
                    ch = await self.bot.fetch_channel(int(SUCCESS_CHANNEL_ID))
                await ch.send(embed=embed)
            except Exception:
                logger.exception("Fallback success channel send failed for order #%s", order_id)

    async def award_order_rewards(self, order_id: int) -> None:
        """Idempotently credit loyalty cashback & referral bonuses after delivery and DM the user(s)."""
        self.spawn(self.post_order_success(order_id))
        try:
            res = apply_order_rewards(self.db, order_id)
        except Exception:
            logger.exception("Applying rewards for order %s failed", order_id)
            return
        cb = int(res.get("cashback_cents") or 0)
        if cb > 0:
            await self.dm(
                self.db.get_order(order_id)["user_id"],
                content=f"\u2728 You earned **{fmt(cb)}** loyalty cashback from order #{order_id}!",
            )
        ref_id = res.get("referrer_id")
        rr_amt = int(res.get("referrer_reward") or 0)
        re_amt = int(res.get("referee_reward") or 0)
        if ref_id and rr_amt > 0:
            await self.dm(ref_id, content=f"\U0001f91d A friend completed their first order! You earned **{fmt(rr_amt)}** referral credit.")
        if re_amt > 0:
            await self.dm(
                self.db.get_order(order_id)["user_id"],
                content=f"\U0001f91d Welcome bonus! You earned **{fmt(re_amt)}** referral credit from order #{order_id}.",
            )

    def enabled_methods(self, s: dict) -> list[tuple[str, dict]]:
        out = []
        for key in PAYMENT_METHOD_ORDER:
            m = s["payment_methods"].get(key)
            if not m or not m.get("enabled"):
                continue
            if key == "card" and not self.stripe.configured:
                continue
            out.append((key, m))
        return out

    def method_label(self, method: str, s: dict | None = None) -> str:
        s = s or self.settings()
        return s["payment_methods"].get(method, {}).get("label", method)

    def offer_info(self, s: dict, service_key: str, offer: str) -> tuple[dict | None, dict | None]:
        svc = s["services"].get(service_key)
        off = svc["offers"].get(str(offer)) if svc else None
        if svc and service_key == "chevron" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(offer)):
            off = {**svc["offers"]["1"], "label": f"Expires {offer}"}
        return svc, off

    # ── messaging helpers ───────────────────────────────────────────────

    async def fetch_user(self, user_id: int) -> discord.User | None:
        user = self.bot.get_user(user_id)
        if user:
            return user
        try:
            return await self.bot.fetch_user(user_id)
        except discord.HTTPException:
            return None

    async def dm(self, user_id: int, **kwargs) -> discord.Message | None:
        user = await self.fetch_user(user_id)
        if not user:
            return None
        try:
            return await user.send(**kwargs)
        except discord.HTTPException as exc:
            logger.info("Could not DM %s: %s", user_id, exc)
            return None

    async def alert_owner(self, key: str, text: str, *, cooldown: float = 3600, embed: discord.Embed | None = None) -> None:
        now = time.time()
        if now - self._alert_times.get(key, 0) < cooldown:
            return
        self._alert_times[key] = now
        await self.dm(OWNER_ID, content=text[:2000], embed=embed)

    def trace(self, event: str, *, order_id: int | None = None, payment_id: int | None = None,
              user_id: int | None = None, source: str = "shop", level: int = logging.INFO, **detail) -> None:
        """One step of an order or payment: saved to its timeline (/shoplog) and written to the log file.
        Never raises. Sensitive keys and secrets are redacted on the way in."""
        try:
            self.db.add_event(event, order_id=order_id, payment_id=payment_id, user_id=user_id, source=source, **detail)
        except Exception:
            pass
        ids = " ".join(x for x in (f"order=#{order_id}" if order_id else "", f"payment=#{payment_id}" if payment_id else "",
                                   f"user={user_id}" if user_id else "") if x)
        logging.getLogger(f"zrbot.trace.{source}").log(level, "%s %s %s", event, ids, safe_json(detail, 2000))

    async def log(self, text: str) -> None:
        if not SHOP_LOG_CHANNEL_ID:
            return
        try:
            channel = self.bot.get_channel(int(SHOP_LOG_CHANNEL_ID)) or await self.bot.fetch_channel(int(SHOP_LOG_CHANNEL_ID))
            await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            logger.warning("Shop log failed: %s", exc)

    # ── stock ───────────────────────────────────────────────────────────

    async def get_stock(self, service_key: str, *, max_age: float = 60) -> dict[str, int] | None:
        s = self.settings()
        svc = s["services"].get(service_key)
        if not is_stock_coupon(svc):  # Woolix / Nova food items have no stock count
            return None
        cached = self._stock.get(service_key)
        if cached and time.time() - cached[0] < max_age:
            return cached[1]
        if is_woolix_coupon(svc):
            if not self.woolix.configured:
                return cached[1] if cached else None
            try:
                stock = await self.woolix.client.ikea_offers()
            except Exception as exc:
                logger.warning("Woolix coupon stock check failed for %s: %s", service_key, exc)
                return cached[1] if cached else None
            self._stock[service_key] = (time.time(), stock)
            return stock
        if not self.otp.configured:
            return cached[1] if cached else None
        try:
            stock = await self.otp.stock(svc["api_service"])
        except OTPError as exc:
            logger.warning("Stock check failed for %s: %s", service_key, exc)
            self.stock_error = exc.message
            return cached[1] if cached else None
        except Exception as exc:  # never let a surprise API shape break the dashboard or /shopadmin
            logger.exception("Stock check crashed for %s", service_key)
            self.stock_error = f"{type(exc).__name__}: {exc}"[:500]
            return cached[1] if cached else None
        self.stock_error = None
        self._stock[service_key] = (time.time(), stock)
        return stock

    # ── embeds ──────────────────────────────────────────────────────────

    @staticmethod
    def dated_catalog(svc, stock):
        if svc.get("api_service") == "chevron" and stock and "1" not in stock and "1" in svc["offers"]:
            return {**svc, "offers": {day: {**svc["offers"]["1"], "label": f"Expires {day}"}
                                      for day in sorted(stock) if stock[day] > 0}}
        return svc

    def catalog_text(self, svc: dict, stock: dict[str, int] | None, *, hide_sold_out: bool = False) -> str:
        lines = []
        for key, off in sorted_offers(Shop.dated_catalog(svc, stock)):
            if not off.get("enabled"):
                continue
            n = stock.get(key, 0) if stock is not None else None  # not in the list = not sold
            if hide_sold_out and n is not None and n <= 0:
                continue
            if n is None:
                avail = ""
            elif n <= 0:
                avail = " · *sold out*"
            else:
                avail = f" · {n} in stock"
            lines.append(f"`{off['label']:>7}` **{fmt(off['price_cents'])}** each{avail}")
        return "\n".join(lines) or ("*Sold out right now. Check back soon!*" if hide_sold_out else "*Nothing available right now.*")

    async def dashboard_embed(self) -> discord.Embed:
        s = self.settings()
        embed = discord.Embed(title="\U0001f6cd️ Munchies Shop", color=COLOR_SHOP, timestamp=datetime.now(timezone.utc))
        if not s["shop_open"]:
            embed.description = "\U0001f534 **The shop is temporarily closed.** Check back soon!"
        else:
            services = self.enabled_services(s)
            food = any(is_pickup(svc) for _, svc in services)
            coupons = any(not is_pickup(svc) for _, svc in services)
            if food and coupons:
                step2 = "Press **Shop** and pick an item, or a food order at a store near you"
                step3 = "Coupons and accounts arrive instantly in your DMs; food orders DM you a pickup number"
            elif food:
                step2 = "Press **Shop**, pick an item and a store near you"
                step3 = "Your pickup number arrives in your DMs"
            else:
                step2 = "Press **Shop**, pick a service and how many you want"
                step3 = "Your items arrive instantly in your DMs"
            embed.description = (
                "**How it works**\n"
                "**1.** Press **Top Up** to add funds to your wallet\n"
                f"**2.** {step2}\n"
                f"**3.** {step3}"
            )
        services = self.enabled_services(s)
        own = self.channels.mapping()
        with_channel = [(k, v) for k, v in services if k in own]
        services = [(k, v) for k, v in services if k not in own]
        for key, svc in services:
            if is_pickup(svc):
                continue
            stock = await self.get_stock(key, max_age=120)
            value = (svc.get("description", "") + "\n" + self.catalog_text(svc, stock, hide_sold_out=True)).strip()
            embed.add_field(name=f"{svc.get('emoji', '')} {svc['name']}".strip(), value=value[:1024], inline=False)
        food_text = pickup_text([svc for _, svc in services if is_pickup(svc)])
        if food_text:
            embed.add_field(name=PICKUP_HEADING, value=food_text[:1024], inline=False)
        if with_channel:
            embed.add_field(name="\U0001f4cc More in their own channels",
                            value=" · ".join(f"{v.get('emoji', '')} <#{own[k]['channel_id']}>".strip()
                                             for k, v in with_channel)[:1024], inline=False)
        methods = " · ".join(method_with_emoji(k, m["label"]) for k, m in self.enabled_methods(s))
        embed.add_field(name="\U0001f4b3 Payment methods", value=methods or "None available", inline=False)
        embed.set_footer(text="Keep your DMs open so the bot can deliver your items. Prices & stock update automatically.")
        return embed

    def services_embed(self, title: str = "\U0001f6d2 Choose a service") -> discord.Embed:
        s = self.settings()
        embed = discord.Embed(title=title, color=COLOR_SHOP)
        services = self.enabled_services(s)
        if not services:
            embed.description = "No services are available right now."
        for key, svc in services:
            if is_pickup(svc):
                continue
            cached = self._stock.get(key)
            embed.add_field(name=f"{svc.get('emoji', '')} {svc['name']}".strip(),
                            value=self.catalog_text(svc, cached[1] if cached else None)[:1024], inline=False)
        food_text = pickup_text([svc for _, svc in services if is_pickup(svc)])
        if food_text:
            embed.add_field(name=PICKUP_HEADING, value=food_text[:1024], inline=False)
        return embed

    def payment_embed(self, p: dict, *, note: str | None = None) -> discord.Embed:
        s = self.settings()
        label = self.method_label(p["method"], s)
        status = p["status"]
        card = p["method"] == "card"
        direct = p.get("kind") == sdb.KIND_DIRECT
        amount, charge, code = p["amount_cents"], p["charge_cents"], p["code"]

        if status == sdb.AWAITING:
            verb = "Pay" if direct else "Top up"
            embed = discord.Embed(title=f"\U0001f4b0 {verb} {fmt(amount)} with {method_with_emoji(p['method'], label)}",
                                  color=COLOR_INFO)
            handle = p.get("handle") or s["payment_methods"].get(p["method"], {}).get("handle", "")
            steps = method_instructions(p["method"], handle, charge, code)
            if direct and card:
                steps[-1] = "Your payment is confirmed automatically once Stripe confirms it."
            steps.append("Press **I've paid** after checkout." if card else "Press **I've paid** once you've sent it.")
            embed.description = "\n".join(f"**{i}.** {t}" for i, t in enumerate(steps, 1))
            if card:
                embed.add_field(name="Card total", value=f"{fmt(charge)} (includes {fmt(charge - amount)} processing fee)", inline=True)
            else:
                embed.add_field(name="Your code", value=f"```{code}```", inline=True)
                embed.add_field(name="Exact amount", value=f"```{fmt(charge)}```", inline=True)
            embed.add_field(name="Expires", value=ts(p["expires_at"]), inline=True)
            if direct and DIRECT_METHOD_NOTES.get(p["method"]):
                embed.add_field(name="\U0001f4dd Note", value=DIRECT_METHOD_NOTES[p["method"]], inline=False)
            if not card:
                embed.add_field(
                    name="⚠️ Important",
                    value="Use the **exact amount** and **only the code** as the note. "
                          "Anything else needs manual review and takes longer.",
                    inline=False,
                )
        elif status == sdb.CHECKING:
            verify = s["verify_timeout_minutes"]
            embed = discord.Embed(
                title="⏳ Checking for your payment",
                description=(
                    f"Looking for your **{label}** payment of **{fmt(charge)}** with code `{code}`.\n\n"
                    "I'll DM you as soon as it's confirmed. If I can't confirm it automatically within "
                    f"**{verify} minutes**, staff will check it by hand."
                ),
                color=COLOR_WARN,
            )
        elif status == sdb.REVIEW:
            embed = discord.Embed(
                title="\U0001f50e Your payment is being reviewed",
                description=f"Staff have been notified about `{code}` and will confirm it shortly. You'll get a DM.",
                color=COLOR_WARN,
            )
        elif status == sdb.COMPLETED:
            embed = discord.Embed(
                title="✅ Payment received" if direct else "✅ Top up complete",
                description=(f"**{fmt(p['credited_cents'])}** received. Thank you!" if direct
                             else f"**{fmt(p['credited_cents'])}** was added to your wallet."),
                color=COLOR_OK,
            )
        elif status == sdb.DENIED:
            embed = discord.Embed(
                title="❌ Payment not confirmed" if direct else "❌ Top up not approved",
                description=(p.get("resolution_note") or "Contact staff if you think this is a mistake."),
                color=COLOR_ERR,
            )
        elif status == sdb.EXPIRED:
            embed = discord.Embed(
                title="⌛ Payment code expired" if direct else "⌛ Top up request expired",
                description=("If you already paid, contact staff with your code and we'll sort it out."
                             + ("\nTo pay now, pick a payment method on the request again for a new code." if direct else "")),
                color=COLOR_ERR,
            )
        else:
            embed = discord.Embed(title="Top up cancelled", color=COLOR_ERR)
        if note:
            embed.description = f"{note}\n\n{embed.description or ''}".strip()
        embed.set_footer(text=f"Code {code} · Request #{p['id']}")
        return embed

    def payment_view(self, p: dict) -> discord.ui.View | None:
        status = p["status"]
        if status not in (sdb.AWAITING, sdb.CHECKING):
            return None
        s = self.settings()
        view = discord.ui.View(timeout=600)
        card = p["method"] == "card"
        if card:
            link = p.get("stripe_url")
        else:
            handle = p.get("handle") or s["payment_methods"].get(p["method"], {}).get("handle", "")
            link = payment_link(p["method"], handle, p["charge_cents"], p["code"])
        if link:
            view.add_item(discord.ui.Button(
                label="Pay by card" if card else f"Open {self.method_label(p['method'], s)}",
                url=link, style=discord.ButtonStyle.link, emoji=PAYMENT_EMOJIS.get(p["method"]),
            ))
        view.add_item(PaidButton(p["id"], again=status == sdb.CHECKING))
        if not card:
            view.add_item(CopyCodeButton(p["id"]))
            handle = p.get("handle") or s["payment_methods"].get(p["method"], {}).get("handle", "")
            if handle:
                is_email = p["method"] in ("paypal", "zelle") and "@" in handle
                view.add_item(CopyHandleButton(p["id"], label="Copy email" if is_email else "Copy username"))
        view.add_item(CancelPaymentButton(p["id"]))
        return view

    # ── dashboard message ───────────────────────────────────────────────

    async def ensure_dashboard(self, *, repost: bool = False) -> str:
        if not SHOP_CHANNEL_ID:
            return "SHOP_CHANNEL_ID is not set."
        try:
            channel = self.bot.get_channel(int(SHOP_CHANNEL_ID)) or await self.bot.fetch_channel(int(SHOP_CHANNEL_ID))
        except discord.HTTPException as exc:
            return f"Could not open the shop channel: {exc}"
        embed = await self.dashboard_embed()
        fingerprint = _embed_fingerprint(embed)
        mid = self.db.kv_get("dashboard_message_id")
        if mid:
            try:
                msg = await channel.fetch_message(int(mid))
                if repost:
                    await msg.delete()
                else:
                    if fingerprint != self._dashboard_fingerprint:
                        await msg.edit(embed=embed, view=DashboardView())
                        self._dashboard_fingerprint = fingerprint
                    return "Shop message updated."
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                return f"Could not update the shop message: {exc}"
        msg = await channel.send(embed=embed, view=DashboardView())
        self.db.kv_set("dashboard_message_id", msg.id)
        self._dashboard_fingerprint = fingerprint
        return "Shop message posted."

    async def refresh_dashboard_soon(self) -> None:
        self._dashboard_fingerprint = None
        try:
            await self.ensure_dashboard()
        except Exception:
            logger.exception("Dashboard refresh failed")
        try:
            await self.channels.refresh()
        except Exception:
            logger.exception("Service channel refresh failed")

    # ── lifecycle ───────────────────────────────────────────────────────

    async def on_ready(self) -> None:
        if self._started:
            return
        self._started = True
        self.woolix.enable_card_services()
        self.checker.start()
        self.dashboard_refresher.start()
        self.balances.start()
        if not self.otp.configured:
            logger.warning("OTP_API_KEY not set: purchases are disabled")
        if self.woolix.configured:
            try:
                await self.woolix.resume_pending()
            except Exception:
                logger.exception("Resuming Woolix orders failed")
        try:
            await self.resume_cvs_orders()
        except Exception:
            logger.exception("Resuming interrupted orders failed")
        if ZELLE_GMAIL_APP_PASSWORD and not self.zelle_gmail.configured:
            logger.warning("ZELLE_GMAIL_APP_PASSWORD is set but there's no Zelle inbox address "
                           "(set ZELLE_GMAIL_ADDRESS or an email Zelle handle in /shopadmin)")
        if self.email_configured:
            for addr, err in (await self.check_inbox_logins()).items():
                if err is None:
                    logger.info("Gmail login OK (%s)", addr)
                elif is_connection_limit(err):
                    # Usually the previous container's connection hasn't timed out yet; the checker keeps
                    # retrying and alerts only if it doesn't clear.
                    logger.warning("Gmail %s busy at startup (%s); will keep retrying", addr, err)
                else:
                    await self.alert_owner(f"gmail-login:{addr}", f"⚠️ **Shop:** Gmail login failed for `{addr}` "
                                           f"(`{err}`). Payments to it will go to manual review until this is fixed.")
        else:
            logger.warning("Gmail not configured: Cash App/Venmo/Zelle/PayPal payments need manual review")

    async def _dashboard_tick(self) -> None:
        try:
            await self.woolix.check_pool()
            if not self.balances.channel_id and time.monotonic() - getattr(self, "_health_at", 0) > 300:
                self._health_at = time.monotonic()
                await self.balances.read_all()
            await self.ensure_dashboard()
        except Exception:
            logger.exception("Dashboard tick failed")
        try:
            await self.channels.refresh()
        except Exception:
            logger.exception("Service channel refresh failed")

    async def _checker_tick(self) -> None:
        if self.draining:
            return
        try:
            async with self.critical():
                await self.run_checks()
        except Exception as exc:
            logger.exception("Payment check tick failed")
            await self.alert_owner("checker-crash", f"⚠️ **Shop:** payment checker error `{exc!r}`"[:1900], cooldown=3600)

    # ═══════════════════════════════════════════════════════════════════
    # Payment checking
    # ═══════════════════════════════════════════════════════════════════

    async def run_checks(self) -> None:
        async with self.check_lock:
            self.last_check_at = time.time()
            await self._check_stripe()
            await self._check_emails()
            await self._check_timeouts()
            try:
                await self.woolix.reconcile()
            except Exception:
                logger.exception("Woolix reconcile failed")
            try:
                await self.nova.reconcile()
            except Exception:
                logger.exception("Nova reconcile failed")

    async def _stripe_state(self, p: dict, *, close: bool = False) -> str:
        """Only a matching, explicitly expired and unpaid checkout is safe to retire."""
        sid = p.get("stripe_session_id")
        if not sid:
            return "unknown"

        def matches(session):
            return (isinstance(session, dict) and session.get("id") == sid
                    and session.get("client_reference_id") == p["code"]
                    and session.get("currency") == "usd"
                    and session.get("amount_total") == p["charge_cents"])

        try:
            session = await self.stripe.get_checkout(sid)
            if (close and matches(session) and session.get("status") == "open"
                    and session.get("payment_status") == "unpaid"):
                try:
                    session = await self.stripe.expire_checkout(sid)
                except StripeError:
                    # A concurrent payment or a lost response can both cause this.
                    session = await self.stripe.get_checkout(sid)
        except StripeError:
            logger.warning("Stripe state unavailable for payment %s", p["id"])
            return "unknown"

        if not matches(session):
            await self.alert_owner(f"stripe-mismatch-{p['id']}",
                                   f"⚠️ Stripe details do not match payment #{p['id']}. Check before crediting.",
                                   cooldown=3600)
            return "unknown"
        if session.get("payment_status") == "paid":
            await self.complete_payment(p, p["amount_cents"], resolved_by=None, note="Stripe card payment",
                                        email_summary=f"Stripe session {sid}")
            return "paid"
        if session.get("status") == "expired" and session.get("payment_status") == "unpaid":
            return "expired"
        return "unknown"

    async def can_retire_payment(self, p: dict) -> bool:
        if p["method"] != "card":
            return True
        return await self._stripe_state(p, close=True) == "expired"

    async def _check_stripe(self) -> None:
        if not self.stripe.configured:
            return
        now = time.time()
        # Never age out unresolved checkouts during a provider outage.
        active = self.db.payments_with_status(sdb.ACTIVE_PAYMENT_STATUSES)
        closed = self.db.payments_with_status([sdb.CANCELLED, sdb.EXPIRED, sdb.DENIED],
                                              since=now - LATE_EMAIL_WINDOW_SECONDS)
        candidates = active + closed
        live_ids = {p["id"] for p in candidates if p["method"] == "card" and p.get("stripe_session_id")}
        for pid in list(self._stripe_checked_at):
            if pid not in live_ids:
                self._stripe_checked_at.pop(pid, None)
        for p in candidates:
            if p["method"] != "card" or not p.get("stripe_session_id"):
                continue
            is_active = p["status"] in sdb.ACTIVE_PAYMENT_STATUSES
            if not is_active:
                if now - (p["resolved_at"] or p["expires_at"]) > 86400:
                    self._stripe_checked_at.pop(p["id"], None)
                    continue
                if now - self._stripe_checked_at.get(p["id"], 0.0) < CLOSED_STRIPE_RECHECK_SECONDS:
                    continue
            self._stripe_checked_at[p["id"]] = now
            if await self._stripe_state(p) == "expired" and p["status"] in (sdb.AWAITING, sdb.CHECKING):
                if self.db.transition_payment(p["id"], [sdb.AWAITING, sdb.CHECKING], sdb.EXPIRED, resolved_at=time.time()):
                    if p["status"] == sdb.CHECKING:
                        await self.dm(p["user_id"], embed=self.payment_embed(self.db.get_payment(p["id"])))

    async def _check_emails(self) -> None:
        if not self.email_configured:
            return
        now = time.time()
        candidates = [
            p for p in self.db.payments_with_status(
                [sdb.AWAITING, sdb.CHECKING, sdb.REVIEW, sdb.EXPIRED, sdb.CANCELLED, sdb.DENIED, sdb.COMPLETED],
                since=now - LATE_EMAIL_WINDOW_SECONDS,
            )
            if p["method"] != "card"
        ]
        # Only poll Gmail while there is something worth waiting for (an open
        # request, or one that closed within the last day and may get a late payment).
        if not any(p["status"] in sdb.ACTIVE_PAYMENT_STATUSES
                   or (p["status"] != sdb.COMPLETED and now - (p["resolved_at"] or p["expires_at"]) < 86400)
                   for p in candidates):
            return
        since = datetime.fromtimestamp(min(p["created_at"] for p in candidates), tz=timezone.utc)
        emails: list[PaymentEmail] = []
        for w in self.inboxes:   # one failing inbox doesn't stop the others being read
            try:
                emails += await asyncio.to_thread(w.fetch_new, since)
                self._gmail_ok(w)
            except Exception as exc:
                failing_for = self._gmail_failed(w, exc)
                logger.warning("Gmail fetch failed for %s: %s", w.address, exc)
                if is_connection_limit(exc) and failing_for < GMAIL_LIMIT_ALERT_AFTER_SECONDS:
                    continue
                hint = (" Too many apps are logged in to this Gmail over IMAP: sign out of other mail apps/bots "
                        "using it, or wait for old connections to time out." if is_connection_limit(exc) else "")
                await self.alert_owner(f"gmail-fetch:{w.address}", f"⚠️ **Shop:** can't read Gmail `{w.address}` "
                                       f"(`{exc}`). Payments to it will go to manual review until this is fixed.{hint}",
                                       cooldown=6 * 3600)

        self.recent_unmatched = [e for e in self.recent_unmatched
                                 if e.received_at and now - e.received_at.timestamp() < UNMATCHED_KEEP_SECONDS]
        by_code = {p["code"]: p for p in candidates}
        for em in emails:
            await self._handle_email(em, by_code)

    async def _handle_email(self, em: PaymentEmail, by_code: dict[str, dict]) -> None:
        if not em.method:
            return
        info = {"method": em.method, "from": em.from_addr, "from_name": em.from_name, "subject": em.subject,
                "amount_cents": em.amount_cents, "verified_amount_cents": em.verified_amount_cents,
                "amounts": em.amounts, "authentic": em.authentic, "dkim": em.dkim_verified, "incoming": em.incoming,
                "to_signed": em.to_signed, "note": em.note, "message_id": em.message_id,
                "received_at": str(em.received_at)}
        if not em.authentic:
            logger.warning("Ignoring unauthenticated email claiming to be %s: from=%s subject=%r",
                           em.method, em.from_addr, em.subject)
            self.trace("payment_email_rejected", source="payments", level=logging.WARNING,
                       reason="failed authentication (DKIM/sender)", **info)
            return
        if not em.incoming:
            return  # an outgoing receipt (e.g. a refund you sent), never a top up
        if self.db.email_processed(em.message_id):
            return
        code = em.find_code(list(by_code))
        if not code:
            # Most are unrelated payments to you. Trace each fresh one once (not old inbox mail after a restart).
            fresh = em.received_at is None or time.time() - em.received_at.timestamp() < UNMATCHED_TRACE_WINDOW
            if fresh and em.message_id not in self._traced_unmatched:
                self._traced_unmatched.add(em.message_id)
                self.trace("payment_email_unmatched", source="payments",
                           reason="no open payment code found in the email", **info)
            self.recent_unmatched.append(em)
            return
        p = self.db.get_payment(by_code[code]["id"])
        self.trace("payment_email_matched", payment_id=p["id"], user_id=p["user_id"], source="payments", code=code,
                   payment_status=p["status"], expected_cents=p["charge_cents"], code_in_note=em.code_in_note(code),
                   addressed_to_us=em.addressed_to(self.recipients), **info)
        status = p["status"]
        found = em.amount_cents
        if em.verified_amount_cents is not None and not em.code_in_note(code):
            # e.g. a PayPal email whose code is in the payer's name, not the note: a person decides.
            logger.warning("Payment %s: code found outside the %s note; sending to review", p["code"], em.method)
            em.verified_amount_cents = None

        if status == sdb.COMPLETED:
            if p.get("email_message_id") == em.message_id:
                return
            if self.db.mark_email(em.message_id, p["id"], "after_completed"):
                await self.alert_owner(
                    f"dup:{em.message_id}",
                    f"ℹ️ **Shop:** a {em.method} payment email with code `{p['code']}` ({fmt(found)}) arrived, "
                    f"but that request was already completed (credited {fmt(p['credited_cents'])} to <@{p['user_id']}>). "
                    "If this is a second payment, credit it with `/addbalance`.\n"
                    f"> {em.summary()}",
                    cooldown=0,
                )
            return

        if status in (sdb.EXPIRED, sdb.CANCELLED, sdb.DENIED):
            if self.db.mark_email(em.message_id, p["id"], "late"):
                await self.send_review(p, f"Payment email arrived after the request was **{status}**.", email=em)
            return

        # AWAITING / CHECKING / REVIEW
        if em.verified_amount_cents is not None and not em.addressed_to(self.recipients):
            # A genuine receipt sent to someone else's account (e.g. the customer paying
            # their own second account) and then forwarded/replayed to this inbox.
            logger.warning("Payment email for %s not provably addressed to us (to=%s, signed=%s)",
                           p["code"], em.to_addrs, em.to_signed)
            if self.db.mark_email(em.message_id, p["id"], "wrong_recipient"):
                await self.send_review(
                    p, "⚠️ A payment email with this code was **not addressed to your account** (or its recipient "
                       "isn't covered by the provider's signature). It may be a forwarded/replayed receipt for a "
                       "payment the customer sent to themselves. **Only approve if the money is in your account.**",
                    email=em,
                )
            return
        if em.verified_amount_cents is None:
            # Has the code, but isn't a recognised "money received" email (PayPal, a
            # payment request/invoice, a note containing another amount, a new format...).
            if self.db.mark_email(em.message_id, p["id"], "unverified"):
                await self.send_review(
                    p, "An email with this code arrived, but it couldn't be verified automatically "
                       "(an unrecognised format, a PayPal eCheck, a payment *request*/invoice, a fee, or a note "
                       "containing another $ amount). **Check your account before approving.**",
                    email=em,
                )
            return
        found = em.verified_amount_cents
        if evaluate_match(found, p["charge_cents"]) == "ok":
            if self.db.mark_email(em.message_id, p["id"], "credited"):
                await self.complete_payment(p, p["amount_cents"], resolved_by=None,
                                            note=f"auto-verified {em.method} email",
                                            email_message_id=em.message_id, email_summary=em.summary())
        else:
            if self.db.mark_email(em.message_id, p["id"], "mismatch"):
                await self.send_review(
                    p, f"Amount mismatch: requested **{fmt(p['charge_cents'])}**, email shows **{fmt(found)}**.",
                    email=em,
                )

    async def _check_timeouts(self) -> None:
        s = self.settings()
        now = time.time()
        verify_seconds = s["verify_timeout_minutes"] * 60
        for p in self.db.payments_with_status([sdb.AWAITING, sdb.CHECKING]):
            if p["method"] == "card":
                # Only an interrupted creation without a checkout link can expire locally.
                if not p.get("stripe_session_id") and now > p["expires_at"] + 300 and p["status"] == sdb.AWAITING:
                    self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.EXPIRED, resolved_at=now)
                continue
            if p["status"] == sdb.AWAITING and now > p["expires_at"]:
                if self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.EXPIRED, resolved_at=now):
                    await self.dm(p["user_id"], embed=self.payment_embed(self.db.get_payment(p["id"])))
            elif p["status"] == sdb.CHECKING and now > (p["claimed_at"] or p["created_at"]) + verify_seconds:
                reason = (f"No matching payment email found within {s['verify_timeout_minutes']} minutes of "
                          "the customer pressing **I've paid**.")
                if not self.email_configured:
                    reason = "Gmail is not configured, so this payment can't be verified automatically."
                elif self.gmail_error:
                    reason += f" (Gmail error: `{self.gmail_error[:200]}`)"
                await self.send_review(p, reason)

    # ── completing / reviewing ──────────────────────────────────────────

    async def complete_payment(self, p: dict, credited_cents: int, *, resolved_by: int | None,
                               note: str | None = None, email_message_id: str | None = None,
                               email_summary: str | None = None) -> bool:
        new_balance = self.db.complete_payment(
            p["id"], credited_cents, resolved_by=resolved_by, note=note,
            email_message_id=email_message_id, email_summary=email_summary,
        )
        if new_balance is None:
            return False
        p = self.db.get_payment(p["id"])
        who = f"<@{resolved_by}>" if resolved_by else "auto-verified"
        if p.get("kind") == sdb.KIND_DIRECT:
            await self.notify_direct_complete(p, resolved_by)
            await self.update_owner_message(p, f"✅ Marked paid: **{fmt(credited_cents)}** ({who})", COLOR_OK)
            await self.log(f"\U0001f4b5 Payment `{p['code']}` (request #{p.get('request_id')}): <@{p['user_id']}> paid "
                           f"{fmt(credited_cents)} via {self.method_label(p['method'])} ({who})")
            return True
        await self.notify_topup_complete(p, new_balance)
        await self.update_owner_message(p, f"✅ Credited **{fmt(credited_cents)}** ({who})", COLOR_OK)
        await self.log(f"\U0001f4b0 Top up `{p['code']}`: <@{p['user_id']}> +{fmt(credited_cents)} via "
                       f"{self.method_label(p['method'])} ({who}). Balance {fmt(new_balance)}")
        return True

    async def notify_direct_complete(self, p: dict, resolved_by: int | None) -> None:
        """A /prinpayments request was paid: tell the customer and owner, close the request."""
        req = self.db.get_request(p["request_id"]) if p.get("request_id") else None
        first = bool(req) and self.db.resolve_request(req["id"], sdb.REQ_PAID, p["id"])
        await self.dm(p["user_id"], embed=self.payment_embed(p))
        if req and not first:
            await self.alert_owner(
                f"extra-pay:{p['id']}",
                f"ℹ️ **Payments:** another payment `{p['code']}` ({fmt(p['credited_cents'])} via "
                f"{self.method_label(p['method'])}) came in for request #{req['id']}, which was already "
                f"**{req['status']}**. Refund or keep it as you see fit.", cooldown=0)
        elif not resolved_by:
            embed = discord.Embed(title="\U0001f4b5 Payment received", color=COLOR_OK,
                                  description=f"<@{p['user_id']}> paid **{fmt(p['credited_cents'])}** via "
                                              f"{method_with_emoji(p['method'], self.method_label(p['method']))}.")
            embed.add_field(name="Code", value=f"`{p['code']}`", inline=True)
            if req:
                embed.add_field(name="Request", value=f"#{req['id']}" + (f" · {req['note']}" if req.get("note") else ""),
                                inline=True)
            if p.get("email_summary"):
                embed.add_field(name="Evidence", value=p["email_summary"][:1024], inline=False)
            await self.dm(OWNER_ID, embed=embed)
        if req and first:
            await self.update_request_message(self.db.get_request(req["id"]), p)

    async def update_request_message(self, req: dict, p: dict | None = None) -> None:
        if not req.get("channel_id") or not req.get("message_id"):
            return
        try:
            from commands import prinpayments
            channel = self.bot.get_channel(req["channel_id"]) or await self.bot.fetch_channel(req["channel_id"])
            msg = await channel.fetch_message(req["message_id"])
            await msg.edit(embed=prinpayments.request_embed(req, p), view=None)
        except Exception as exc:
            logger.info("Could not update payment request message %s: %s", req.get("id"), exc)

    async def notify_topup_complete(self, p: dict, balance: int) -> None:
        embed = discord.Embed(
            title="✅ Top up complete!",
            description=f"**{fmt(p['credited_cents'])}** was added to your wallet.",
            color=COLOR_OK,
        )
        embed.add_field(name="\U0001f45b Wallet balance", value=f"**{fmt(balance)}**", inline=True)
        embed.add_field(name="Method", value=self.method_label(p["method"]), inline=True)
        embed.add_field(name="Code", value=f"`{p['code']}`", inline=True)
        if p["credited_cents"] != p["amount_cents"]:
            embed.add_field(
                name="Note",
                value=f"You requested {fmt(p['amount_cents'])}; staff credited {fmt(p['credited_cents'])}."
                      + (f"\nReason: {p['resolution_note']}" if p.get("resolution_note") else ""),
                inline=False,
            )
        embeds = [embed]
        view = discord.ui.View(timeout=None)
        intent = p.get("intent")
        s = self.settings()
        summary = None
        if intent and intent.get("session_id"):
            cs = self.db.get_checkout_session(int(intent["session_id"]))
            if cs and cs["status"] == "active" and time.time() < cs["expires_at"]:
                svc = s["services"].get(cs["service"])
                name = svc["name"] if svc else cs["service"]
                summary = f"**{name}** for about **{fmt(cs['expected_total_cents'])}**"
        elif intent:
            svc, off = self.offer_info(s, intent["service"], intent["offer"])
            if svc and off:
                total = off["price_cents"] * intent["qty"]
                summary = f"**{intent['qty']}× {svc['name']} {off['label']}** for **{fmt(total)}**"
        if summary:
            cont = discord.Embed(
                title="\U0001f6d2 Finish your order",
                description=(f"{summary}\n"
                             "Press **Continue Checkout** below to review availability & pricing and confirm."),
                color=COLOR_SHOP,
            )
            embeds.append(cont)
            view.add_item(ResumeOrderButton(p["id"]))
            view.add_item(discord.ui.Button(label="Wallet", emoji="\U0001f45b",
                                            style=discord.ButtonStyle.secondary, custom_id="shop:dash:wallet"))
        else:
            embeds.append(self.services_embed("\U0001f6cd️ What would you like?"))
            view = DashboardView()
        await self.dm(p["user_id"], embeds=embeds, view=view)

    async def send_review(self, p: dict, reason: str, email: PaymentEmail | None = None) -> None:
        p = self.db.get_payment(p["id"])
        if p["status"] == sdb.COMPLETED:
            return
        previous = p["status"]
        self.db.update_payment(p["id"], status=sdb.REVIEW, review_reason=reason)
        p = self.db.get_payment(p["id"])
        user = await self.fetch_user(p["user_id"])

        embed = discord.Embed(title=f"\U0001f50e Payment needs review — {p['code']}", color=COLOR_WARN)
        embed.add_field(name="Customer", value=f"<@{p['user_id']}>\n{user or 'unknown'}\n`{p['user_id']}`", inline=True)
        embed.add_field(name="Method", value=self.method_label(p["method"]), inline=True)
        embed.add_field(name="Requested", value=f"**{fmt(p['charge_cents'])}**", inline=True)
        embed.add_field(name="Payment code", value=f"`{p['code']}`", inline=True)
        embed.add_field(name="Requested at", value=ts(p["created_at"], "f"), inline=True)
        embed.add_field(name="\"I've paid\" pressed", value=ts(p["claimed_at"], "f") if p.get("claimed_at") else "No", inline=True)
        if p.get("kind") == sdb.KIND_DIRECT:
            embed.add_field(name="Type", value=f"/prinpayments request #{p.get('request_id')} (no wallet credit)", inline=False)
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
        if email is not None:
            embed.add_field(name="Matched email", value=f"{email.summary()}\n> {email.snippet(250)}"[:1024], inline=False)
        else:
            maybe = [e for e in self.recent_unmatched
                     if e.amount_cents == p["charge_cents"]
                     and e.received_at and e.received_at.timestamp() >= p["created_at"] - 600]
            if maybe:
                lines = [f"• {e.summary()}\n> {e.snippet(140)}" for e in maybe[-5:]]
                embed.add_field(name="Possible matches (same amount, no/incorrect code)", value="\n".join(lines)[:1024], inline=False)
            elif self.email_configured:
                embed.add_field(name="Emails", value="No payment email with this amount was found.", inline=False)
        if previous in (sdb.EXPIRED, sdb.CANCELLED, sdb.DENIED):
            embed.set_footer(text=f"Request was {previous} before this review.")
        msg = await self.dm(OWNER_ID, embed=embed, view=review_view(p["id"], p["amount_cents"], p.get("kind") == sdb.KIND_DIRECT))
        if msg:
            self.db.update_payment(p["id"], owner_message_id=msg.id, owner_channel_id=msg.channel.id)
        await self.dm(p["user_id"], embed=self.payment_embed(p))
        await self.log(f"\U0001f50e Review needed for `{p['code']}` (<@{p['user_id']}>, {fmt(p['charge_cents'])}): {reason}")

    async def update_owner_message(self, p: dict, resolution: str, color: int) -> None:
        if not p.get("owner_message_id") or not p.get("owner_channel_id"):
            return
        try:
            channel = self.bot.get_channel(p["owner_channel_id"]) or await self.bot.fetch_channel(p["owner_channel_id"])
            msg = await channel.fetch_message(p["owner_message_id"])
            embed = msg.embeds[0] if msg.embeds else discord.Embed(title=p["code"])
            embed.color = color
            embed.add_field(name="Resolution", value=resolution[:1024], inline=False)
            await msg.edit(embed=embed, view=None)
        except discord.HTTPException as exc:
            logger.info("Could not update owner review message: %s", exc)

    async def deny_payment(self, p: dict, actor_id: int, reason: str | None) -> bool:
        if not await self.can_retire_payment(p):
            return False
        note = reason or "Payment could not be verified."
        ok = self.db.transition_payment(
            p["id"], [sdb.AWAITING, sdb.CHECKING, sdb.REVIEW, sdb.EXPIRED, sdb.CANCELLED], sdb.DENIED,
            resolved_at=time.time(), resolved_by=actor_id, resolution_note=note,
        )
        if not ok:
            return False
        p = self.db.get_payment(p["id"])
        await self.dm(p["user_id"], embed=self.payment_embed(p))
        await self.update_owner_message(p, f"❌ Denied by <@{actor_id}>: {note}", COLOR_ERR)
        await self.log(f"❌ Top up `{p['code']}` for <@{p['user_id']}> denied by <@{actor_id}>: {note}")
        return True

    # ═══════════════════════════════════════════════════════════════════
    # Purchases
    # ═══════════════════════════════════════════════════════════════════

    async def purchase(self, user: discord.abc.User, service_key: str, offer: str, qty: int,
                       expected_unit_cents: int | None = None, *, promo_code: str | None = None,
                       guild: discord.Guild | None = None) -> PurchaseOutcome:
        self.trace("purchase_requested", user_id=user.id, source="otp", service=service_key, offer=str(offer), qty=qty,
                   expected_unit_cents=expected_unit_cents, promo_code=promo_code,
                   wallet_cents=self.db.get_balance(user.id))
        out = await self._purchase(user, service_key, offer, qty, expected_unit_cents,
                                   promo_code=promo_code, guild=guild)
        self.trace_outcome(out, user.id, "otp")
        return out

    def trace_outcome(self, out, user_id: int, source: str) -> None:
        """The result of a Confirm/Buy press, whatever it was: placed, refused before charging, failed, pending."""
        order = getattr(out, "order", None)
        self.trace("purchase_outcome", order_id=order["id"] if order else None, user_id=user_id, source=source,
                   level=logging.INFO if out.ok else logging.WARNING, ok=out.ok, title=out.title,
                   message=(out.message or "")[:400], pending=getattr(out, "pending", False),
                   order_status=order["status"] if order else None,
                   wallet_cents=getattr(out, "balance_cents", None))

    async def _purchase(self, user: discord.abc.User, service_key: str, offer: str, qty: int,
                        expected_unit_cents: int | None = None, *, promo_code: str | None = None,
                        guild: discord.Guild | None = None) -> PurchaseOutcome:
        s = self.settings()
        svc, off = self.offer_info(s, service_key, offer)
        if not s["shop_open"]:
            return PurchaseOutcome(False, "Shop closed", "The shop is temporarily closed. Please try again later.")
        if self.draining:
            return PurchaseOutcome(False, "Updating", UPDATING_MESSAGE)
        if not svc or not off or not svc.get("enabled") or not off.get("enabled") or not is_stock_coupon(svc):
            return PurchaseOutcome(False, "Unavailable", "That item isn't available right now.")
        if qty < 1:
            return PurchaseOutcome(False, "Invalid quantity", "Quantity must be at least 1.")
        if off["price_cents"] < off.get("cost_cents", 0) + off.get("margin_cents", 0):
            return PurchaseOutcome(False, "Price under review", "This item needs a pricing update.")

        base_total = off["price_cents"] * qty
        floor_total = (off.get("cost_cents", 0) + off.get("margin_cents", 0)) * qty
        promo = None
        if promo_code:
            promo, p_err = validate_promo(self.db, promo_code, user.id, service_key, base_total)
            if p_err:
                return PurchaseOutcome(False, "Promo code invalid", f"{p_err} You have **not** been charged.")
        bd = compute_price_breakdown(
            s, base_total, floor_total, service_key=service_key,
            is_vip=self.is_vip(user, guild), promo=promo,
        )
        effective_unit = math.ceil(bd.final_cents / qty) if qty > 0 else off["price_cents"]
        total = effective_unit * qty
        discount_applied = max(0, base_total - total)

        if expected_unit_cents is not None and effective_unit != expected_unit_cents:
            return PurchaseOutcome(False, "Price changed",
                                   f"The price just changed to **{fmt(effective_unit)}** each. "
                                   "Please review your order again. You have **not** been charged.")
        wc = is_woolix_coupon(svc)
        if wc and not self.woolix.configured:
            return PurchaseOutcome(False, "Temporarily unavailable", GENERIC_UNAVAILABLE)
        if not wc and not self.otp.configured:
            await self.alert_owner("otp-missing", "⚠️ **Shop:** a customer tried to buy but `OTP_API_KEY` is not set.")
            return PurchaseOutcome(False, "Temporarily unavailable", GENERIC_UNAVAILABLE)

        lock = self.user_locks[user.id]
        if lock.locked():
            return PurchaseOutcome(False, "Please wait", "You already have a purchase in progress.")
        async with lock:
            unit = effective_unit
            balance = self.db.get_balance(user.id)
            if balance < total:
                return PurchaseOutcome(False, "Not enough funds",
                                       f"This costs **{fmt(total)}** but your wallet has **{fmt(balance)}**.",
                                       shortfall_cents=total - balance, balance_cents=balance)

            if wc:
                try:
                    q = await self.woolix.client.ikea_quote(str(offer), qty)
                except Exception as exc:
                    logger.warning("Woolix IKEA quote failed: %s", exc)
                    return PurchaseOutcome(False, "Supplier unavailable",
                                           "Couldn't reach the supplier. Please try again in a minute. You have **not** been charged.")
                available = int(q.get("available") or 0)
                if available < qty:
                    msg = "That item is sold out." if available <= 0 else f"Only **{available}** left in stock."
                    return PurchaseOutcome(False, "Not enough stock", msg + " You have **not** been charged.")
                needed_cr = int(q.get("credits") or 0)
                bal_cr = int(q.get("credit_balance") or 0)
                if bal_cr < needed_cr:
                    await self.alert_owner(
                        "woolix-low-blocked",
                        f"\U0001f6a8 **Shop:** Woolix balance is **{bal_cr} cr**, but an order needs "
                        f"**{needed_cr} cr** ({qty}× {svc['name']} {off['label']} for {user} `{user.id}`).",
                        cooldown=900,
                    )
                    return PurchaseOutcome(False, "Temporarily unavailable", GENERIC_UNAVAILABLE)
            else:
                try:
                    stock = await self.otp.stock(svc["api_service"])
                    self._stock[service_key] = (time.time(), stock)
                except OTPError as exc:
                    logger.warning("Stock check failed: %s", exc)
                    return PurchaseOutcome(False, "Supplier unavailable",
                                           "Couldn't reach the supplier. Please try again in a minute. You have **not** been charged.")
                available = stock.get(str(offer), 0)
                if available < qty:
                    msg = "That item is sold out." if available <= 0 else f"Only **{available}** left in stock."
                    return PurchaseOutcome(False, "Not enough stock", msg + " You have **not** been charged.")

                estimated_cost = off.get("cost_cents", 0) * qty
                try:
                    provider_balance = round(await self.otp.balance() * 100)
                except OTPError as exc:
                    logger.warning("Provider balance check failed: %s", exc)
                    return PurchaseOutcome(False, "Supplier unavailable",
                                           "Couldn't reach the supplier. Please try again in a minute. You have **not** been charged.")
                if provider_balance < estimated_cost:
                    await self.alert_owner(
                        "provider-low-blocked",
                        f"\U0001f6a8 **Shop:** oh-my-otp balance is **{fmt(provider_balance)}**, but an order needs about "
                        f"**{fmt(estimated_cost)}** ({qty}× {svc['name']} {off['label']} for {user} `{user.id}`). "
                        "Top up your oh-my-otp account.",
                        cooldown=900,
                    )
                    return PurchaseOutcome(False, "Temporarily unavailable", GENERIC_UNAVAILABLE)

            async with self.critical():
                if self.draining:   # checked inside the critical section, so shutdown either waits or we stop
                    return PurchaseOutcome(False, "Updating", UPDATING_MESSAGE)
                list_price = base_total
                order = self.db.create_order_and_charge(
                    user.id, service_key, str(offer), qty, unit,
                    provider="woolix_coupon" if wc else None,
                    list_price_cents=list_price,
                    discount_cents=discount_applied,
                    promo_code=bd.promo_code if discount_applied > 0 else None,
                )
                if order is None:
                    balance = self.db.get_balance(user.id)
                    if bd.promo_code and balance >= total:
                        return PurchaseOutcome(False, "Promo code unavailable",
                                               "That promo code was just used up. You have **not** been charged.")
                    return PurchaseOutcome(False, "Not enough funds", f"Your wallet has **{fmt(balance)}**.",
                                           shortfall_cents=max(total - balance, 1), balance_cents=balance)

                order, balance, delivered, refund, status = await self._fulfil_and_settle(
                    order, svc, off, qty, unit, f"{user} `{user.id}`")

            if delivered == 0:
                return PurchaseOutcome(False, "Purchase failed",
                                       "The supplier couldn't fill this order. You were **not** charged "
                                       f"(refunded {fmt(refund)}). Please try again later or contact staff.",
                                       order=order, balance_cents=balance)
            msg = f"**{delivered}× {svc['name']} {off['label']}** for **{fmt(unit * delivered)}**."
            if refund:
                msg += f"\nOnly {delivered} of {qty} could be filled, so **{fmt(refund)}** was refunded to your wallet."
            return PurchaseOutcome(True, "✅ Purchase complete", msg, order=order, balance_cents=balance)

    async def _fulfil_and_settle(self, order: dict, svc: dict, off: dict, qty: int, unit: int,
                                 who: str) -> tuple[dict, int, int, int, str]:
        """Buy ``qty`` items from oh-my-otp (in chunks) and settle the order.

        Every chunk uses a deterministic idempotency key (``zr-<install>-o<order>-<chunk>``), so running this again for
        the same order, e.g. after a restart, returns chunks that were already bought instead of charging for them again.
        Returns (order, wallet balance, delivered, refunded cents, status).
        """
        s = self.settings()
        items: list[dict] = []
        track_ids: list[str] = []
        cost_cents = 0
        error: str | None = None
        last_provider_balance: float | None = None
        remaining, chunk = qty, 0
        wc = is_woolix_coupon(svc)
        while remaining > 0:
            n = min(MAX_QTY_PER_REQUEST, remaining)
            key = f"zr-{self.install_id}-o{order['id']}-{chunk}"
            if wc:
                from utils.woolix_client import CREDIT_COST_MILLICENTS
                self.trace("supplier_submit", order_id=order["id"], source="woolix_coupon", service=svc["api_service"],
                           offer=order["offer"], qty=n, chunk=chunk, idempotency_key=key)
                try:
                    resp = await self.woolix.client.ikea_order(order["offer"], n, key)
                except Exception as exc:
                    error = getattr(exc, "message", str(exc))
                    break
                coupons = resp.get("coupons") or []
                items.extend(coupons)
                if resp.get("order_id"):
                    track_ids.append(str(resp["order_id"]))
                charged_cr = int(resp.get("credits_charged") or 0)
                if charged_cr > 0:
                    cost_cents += -(-charged_cr * CREDIT_COST_MILLICENTS // 1000)
                remaining -= n
                chunk += 1
                continue
            self.trace("supplier_submit", order_id=order["id"], source="otp", service=svc["api_service"],
                       offer=order["offer"], qty=n, chunk=chunk, idempotency_key=key)
            try:
                resp = await self.otp.purchase(svc["api_service"], order["offer"], n, key)
            except OTPError as exc:
                self.trace("supplier_rejected", order_id=order["id"], source="otp", level=logging.WARNING,
                           status=exc.status, message=exc.message, chunk=chunk, low_balance=exc.is_low_balance,
                           payload=getattr(exc, "payload", None))
                error = exc.message
                if exc.is_low_balance:
                    await self.alert_owner("provider-402", f"\U0001f6a8 **Shop:** oh-my-otp says *not enough balance* "
                                           f"during order #{order['id']}. Top up your oh-my-otp account.", cooldown=900)
                break
            accounts = resp.get("accounts") or []
            self.trace("supplier_response", order_id=order["id"], source="otp", chunk=chunk, got=len(accounts),
                       asked=n, track_id=resp.get("track_id"), cost=resp.get("cost"), provider_balance=resp.get("balance"),
                       status=resp.get("status"))
            items.extend(accounts)
            if resp.get("track_id"):
                track_ids.append(resp["track_id"])
            try:
                cost_cents += round(parse_money_value(resp.get("cost") or 0, "cost") * 100)
            except (TypeError, ValueError):
                logger.warning("Unexpected cost in purchase response: %r", resp.get("cost"))
            try:
                if resp.get("balance") is not None:
                    last_provider_balance = parse_money_value(resp["balance"], "balance")
            except (TypeError, ValueError):
                logger.warning("Unexpected balance in purchase response: %r", resp.get("balance"))
            remaining -= n
            chunk += 1

        delivered = min(len(items), qty)
        items = items[:qty]
        refund = (qty - delivered) * unit
        status = sdb.ORDER_DELIVERED if delivered == qty else (sdb.ORDER_FAILED if delivered == 0 else sdb.ORDER_PARTIAL)
        self.db.finish_order(order["id"], status=status, delivered_qty=delivered, items=items,
                             track_ids=track_ids, cost_cents=cost_cents, refund_cents=refund, error=error)
        if status == sdb.ORDER_DELIVERED:   # here, so orders replayed after a restart earn rewards too
            self.spawn(self.award_order_rewards(order["id"]))
        order = self.db.get_order(order["id"])
        balance = self.db.get_balance(order["user_id"])

        if last_provider_balance is not None and last_provider_balance * 100 < s["provider_low_balance_cents"]:
            await self.alert_owner("provider-low", f"⚠️ **Shop:** oh-my-otp balance is down to "
                                   f"**${last_provider_balance:.2f}**. Top up soon.", cooldown=6 * 3600)
        if error:
            await self.alert_owner(f"order-fail:{order['id']}",
                                   f"⚠️ **Shop:** order #{order['id']} for {who} "
                                   f"delivered {delivered}/{qty}. Error: `{error}`. Refunded {fmt(refund)} to their wallet.",
                                   cooldown=0)
        await self.log(f"\U0001f6d2 Order #{order['id']}: <@{order['user_id']}> {delivered}/{qty}× {svc['name']} "
                       f"{off['label']} for {fmt(unit * delivered)} ({status}) · cost {fmt(cost_cents)} · profit "
                       f"{fmt(unit * delivered - cost_cents)}" + (f" · error: {error[:120]}" if error else ""))
        self.spawn(self.refresh_dashboard_soon())
        return order, balance, delivered, refund, status

    def coupon_embeds(self, order: dict) -> list[discord.Embed]:
        s = self.settings()
        svc, off = self.offer_info(s, order["service"], order["offer"])
        provider = self.db.order_provider(order)   # who placed it, even if the service has since moved
        if svc and provider == "woolix":
            return self.woolix.receipt_embeds(order)
        if svc and provider == "nova":
            return self.nova.receipt_embeds(order)
        name = svc["name"] if svc else order["service"].upper()
        label = off["label"] if off else f"${order['offer']} off"
        items = order["items"]
        if order["service"] in ACCOUNT_SERVICES:
            return [account_embed(order["service"], name, item, i, len(items), order["id"]) for i, item in enumerate(items, 1)]
        embeds = []
        for i, item in enumerate(items, 1):
            e = discord.Embed(title=f"{name} {label} coupon ({i}/{len(items)})", color=COLOR_SHOP)
            barcode = item.get("barcode_url")
            card_url = item.get("card_url")
            if item.get("expiration") or item.get("expiration_date"):
                e.add_field(name="Expires", value=str(item.get("expiration") or item.get("expiration_date")), inline=True)
            if item.get("voucher_code"):
                e.add_field(name="Voucher", value=f"`{item['voucher_code']}`", inline=True)
            if item.get("card_number"):
                e.add_field(name="IKEA Card #", value=f"`{item['card_number']}`", inline=True)
            if item.get("member_name"):
                e.add_field(name="Member", value=str(item["member_name"])[:100], inline=True)
            if item.get("extraCareNumber"):
                e.add_field(name="ExtraCare #", value=f"`{item['extraCareNumber']}`", inline=True)
            if item.get("min_spend") is not None:
                e.add_field(name="Minimum spend", value=f"${item['min_spend']}", inline=True)
            if item.get("offer_label"):
                e.add_field(name="Offer", value=str(item["offer_label"])[:100], inline=True)
            elif item.get("deal") is not None:
                e.add_field(name="Deal", value=f"${item['deal']} off", inline=True)
            shown = ("barcode_url", "card_url", "expiration", "expiration_date", "voucher_code", "card_number",
                     "member_name", "extraCareNumber", "deal", "min_spend", "offer_label", "offer", "label", "line", "text")
            extra = {k: v for k, v in item.items() if k not in shown and v}
            for k, v in list(extra.items())[:5]:
                e.add_field(name=str(k)[:256], value=f"`{str(v)[:1000]}`", inline=False)
            img = card_url or barcode
            if img and str(img).startswith("https://"):
                lbl = "Open IKEA Family card" if card_url else "Open barcode"
                e.description = f"[{lbl}]({img})"
                e.set_image(url=img)
            e.set_footer(text=f"Order #{order['id']}")
            embeds.append(e)
        return embeds

    def order_header_embed(self, order: dict) -> discord.Embed:
        s = self.settings()
        svc, off = self.offer_info(s, order["service"], order["offer"])
        provider = self.db.order_provider(order)
        if svc and provider == "woolix":
            return self.woolix.receipt_header(order)
        if svc and provider == "nova":
            return self.nova.receipt_header(order)
        name = svc["name"] if svc else order["service"].upper()
        label = off["label"] if off else f"${order['offer']} off"
        how = ACCOUNT_SERVICES.get(order["service"], {}).get(
            "how",
            "Show the IKEA Family QR card image at checkout." if order["service"] in ("ikea", "ikea_woolix")
            else "Show the barcode at checkout (or enter the ExtraCare number).")
        e = discord.Embed(
            title=f"\U0001f389 Your {name} order #{order['id']}",
            description=f"**{order['delivered_qty']}× {label}**\n{how} Save these somewhere safe.",
            color=COLOR_OK,
        )
        return e

    async def deliver(self, user: discord.abc.User, order: dict,
                      fallback: discord.Webhook | None = None) -> str:
        """Send the coupons by DM. Returns 'dm', 'fallback' or 'failed'."""
        try:
            where = await self._deliver(user, order, fallback)
        except Exception as exc:
            self.trace("delivery_error", order_id=order["id"], user_id=user.id, level=logging.ERROR,
                       error=repr(exc)[:300])
            raise
        self.trace("delivered" if where != "failed" else "delivery_failed", order_id=order["id"], user_id=user.id,
                   level=logging.INFO if where != "failed" else logging.WARNING, where=where, status=order["status"],
                   items=len(order.get("items") or []))
        return where

    async def _deliver(self, user: discord.abc.User, order: dict, fallback: discord.Webhook | None = None) -> str:
        embeds = self.coupon_embeds(order)
        header = self.order_header_embed(order)
        batches = [[header] + embeds[:9]] + [embeds[i:i + 10] for i in range(9, len(embeds), 10)]
        # Woolix extras: a pickup QR code image (CFA/7Brew), confirmation PNG (Food Pickup), and tracking buttons.
        qr, view = None, None
        img_name = "pickup-qr.png"
        provider = self.db.order_provider(order)
        if provider == "woolix":
            from utils.woolix_client import SERVICES as W_SERVICES
            if W_SERVICES.get(order["service"], {}).get("kind") == "food":
                img_name = "receipt.png"
            qr, view = await self.woolix.receipt_attachments(order)
            if qr and embeds:
                embeds[0].set_image(url=f"attachment://{img_name}")
        if provider in ("woolix", "nova") and order["status"] == sdb.ORDER_DELIVERED:
            from commands.my_orders import receipt_tracking_view
            from utils.order_helpers import order_meta_from_order
            db_meta = self.db.kv_get(f"{provider}_meta:{order['id']}") or {}
            om = order_meta_from_order(order, db_meta)
            view = receipt_tracking_view(
                order,
                store="" if om["is_delivery"] else om["store"],
                track_url=om["track_url"],
                include_checkin=(provider == "woolix" and order["service"] == "cfa"),
            )

        def extras(i: int) -> dict:
            if i != len(batches) - 1:
                return {}
            kw = {}
            if qr:
                kw["file"] = discord.File(io.BytesIO(qr), filename=img_name)
            if view is not None:
                kw["view"] = view
            return kw
        try:
            for i, batch in enumerate(batches):
                await user.send(embeds=batch, **extras(i))
            return "dm"
        except discord.HTTPException as exc:
            logger.info("DM delivery failed for order %s: %s", order["id"], exc)
            self.trace("dm_blocked", order_id=order["id"], user_id=user.id, level=logging.WARNING,
                       http_status=getattr(exc, "status", None), code=getattr(exc, "code", None), error=str(exc)[:200])
        if fallback is not None:
            try:
                for i, batch in enumerate(batches):
                    await fallback.send(embeds=batch, ephemeral=True, **extras(i))
                return "fallback"
            except discord.HTTPException as exc:
                logger.warning("Fallback delivery failed for order %s: %s", order["id"], exc)
        await self.alert_owner(f"deliver-fail:{order['id']}",
                               f"⚠️ **Shop:** couldn't deliver order #{order['id']} to {user} `{user.id}` "
                               "(DMs closed). They can resend it from **Wallet** once DMs are open.", cooldown=0)
        return "failed"

    async def resume_cvs_orders(self) -> None:
        """On startup: finish oh-my-otp orders a restart interrupted.

        A recent one is replayed with its original idempotency keys (already-bought chunks aren't charged twice). Older
        ones are held for staff rather than replayed, since the supplier may no longer remember their keys.
        """
        if not self.otp.configured:
            return
        keys = [k for k, v in self.settings()["services"].items() if is_stock_coupon(v)]
        now = time.time()
        for order in self.db.orders_with_status(sdb.ORDER_PROCESSING, keys):
            if now - order["created_at"] > CVS_REPLAY_WINDOW_SECONDS:
                if self.db.hold_order(order["id"], "interrupted by a restart and too old to replay safely"):
                    await self.alert_owner(
                        f"cvs-held:{order['id']}",
                        f"\U0001f6a8 **Shop:** order **#{order['id']}** for <@{order['user_id']}> was interrupted by a restart "
                        f"and is too old to replay. It is **held** (they were charged {fmt(order['total_cents'])}). "
                        f"Check oh-my-otp, then `/refund order_id:{order['id']}` or deliver by hand.", cooldown=0)
                continue
            self.spawn(self._replay_cvs_order(order["id"]))

    async def _replay_cvs_order(self, order_id: int) -> None:
        try:
            order = self.db.get_order(order_id)
            if not order or order["status"] != sdb.ORDER_PROCESSING:
                return
            svc, off = self.offer_info(self.settings(), order["service"], order["offer"])
            if not svc or not off:
                self.db.hold_order(order_id, "its service/offer no longer exists")
                return
            order, _balance, delivered, refund, status = await self._fulfil_and_settle(
                order, svc, off, order["qty"], order["unit_price_cents"], f"<@{order['user_id']}>")
            user = await self.fetch_user(order["user_id"])
            if user is not None and delivered:
                await self.deliver(user, order)
            if user is not None:
                note = (f"✅ Your order #{order_id} was interrupted by a restart and has now been completed. "
                        if delivered else f"❌ Your order #{order_id} couldn't be completed. ")
                if refund:
                    note += f"{fmt(refund)} was refunded to your wallet."
                await self.dm(order["user_id"], content=note)
            await self.alert_owner(f"cvs-replayed:{order_id}",
                                   f"ℹ️ **Shop:** order #{order_id} was interrupted by a restart and replayed: "
                                   f"{delivered}/{order['qty']} delivered ({status}).", cooldown=0)
        except Exception as exc:
            logger.exception("Replaying order %s failed", order_id)
            await self.alert_owner(f"cvs-replay:{order_id}", f"⚠️ **Shop:** couldn't replay order #{order_id}: `{exc!r}`"[:1900],
                                   cooldown=0)

    # ═══════════════════════════════════════════════════════════════════
    # Customer screens
    # ═══════════════════════════════════════════════════════════════════

    async def _show(self, interaction: discord.Interaction, *, edit: bool, embed: discord.Embed,
                    view: discord.ui.View | None) -> None:
        kwargs = {"embed": embed}
        if view is not None:
            kwargs["view"] = view
        if interaction.response.is_done():
            if edit:
                await interaction.edit_original_response(embed=embed, view=view)
            else:
                await interaction.followup.send(ephemeral=True, **kwargs)
        elif edit:
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            await interaction.response.send_message(ephemeral=True, **kwargs)

    async def open_shop(self, interaction: discord.Interaction, *, edit: bool = False) -> None:
        s = self.settings()
        if not s["shop_open"]:
            embed = discord.Embed(title="\U0001f534 Shop closed", description="The shop is temporarily closed. Check back soon!",
                                  color=COLOR_ERR)
            return await self._show(interaction, edit=edit, embed=embed, view=None)
        uid = interaction.user.id
        services = self.enabled_services(s)
        bal = self.db.get_balance(uid)
        stats = self.db.user_stats(uid)
        active_n = self.db.count_orders_for_user(uid, active_only=True)
        prefs = self.db.get_user_prefs(uid)

        embed = discord.Embed(title="\U0001f6cd\ufe0f Munchies Shop", color=COLOR_SHOP)
        header_lines = [f"\U0001f7e2 **Shop open** · \U0001f45b Balance: **{fmt(bal)}**"]
        if stats["savings_cents"] > 0:
            header_lines.append(f"\U0001f4b0 Lifetime savings: **{fmt(stats['savings_cents'])}**")
        if active_n:
            header_lines.append(f"\U0001f7e1 You have **{active_n}** active order(s) — press **My Orders** to track.")
        if is_happy_hour_now(s):
            hh_pct = float(retention_settings(s)["happy_hour_percent"])
            header_lines.append(f"\U0001f389 **Happy Hour is live!** {hh_pct:g}% off eligible services.")
        embed.description = "\n".join(header_lines) + "\n\nChoose a category below, or search for a store."

        # Group enabled services by category
        by_cat: dict[str, list[tuple[str, dict]]] = {c: [] for c in CATEGORY_ORDER}
        for key, svc in services:
            by_cat.setdefault(service_category(key, svc), []).append((key, svc))

        cat_lines = []
        for cat in CATEGORY_ORDER:
            items = by_cat.get(cat) or []
            if not items:
                continue
            meta = CATEGORY_META[cat]
            shown_n = len([k for k, _ in items if k not in sdb.ALT_OF])
            cat_lines.append(f"{meta['emoji']} **{meta['label']}** ({shown_n}) — {meta['description']}")
        if cat_lines:
            embed.add_field(name="Categories", value="\n".join(cat_lines)[:1024], inline=False)
        else:
            embed.add_field(name="Catalog", value="No services are available right now.", inline=False)

        svc_map = dict(services)
        favs = [svc_map[k]["name"] for k in prefs["favorites"] if k in svc_map]
        if favs:
            embed.add_field(name="\u2b50 Favorites", value=" · ".join(favs[:6]), inline=False)
        recent = [svc_map[k]["name"] for k in stats["recent_services"] if k in svc_map]
        if recent and not favs:
            embed.add_field(name="\U0001f552 Recently ordered", value=" · ".join(recent[:5]), inline=False)

        view = ShopView()
        for cat in CATEGORY_ORDER:
            items = by_cat.get(cat) or []
            if not items:
                continue
            meta = CATEGORY_META[cat]
            view.add_item(CategoryButton(cat, meta["label"], meta["emoji"]))
        view.add_item(SearchButton())
        if prefs["favorites"]:
            view.add_item(FavoritesButton())
        view.add_item(NavButton("My Orders", "myorders", emoji="\U0001f4e6"))
        view.add_item(NavButton("Top Up", "topup", emoji="\U0001f4b0", style=discord.ButtonStyle.success))
        view.add_item(NavButton("Wallet", "wallet", emoji="\U0001f45b"))
        view.add_item(NavButton("Rewards", "rewards", emoji="\U0001f381"))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def open_category(self, interaction: discord.Interaction, category: str, *, page: int = 0,
                            filter_mode: str = "all", edit: bool = True) -> None:
        s = self.settings()
        services = [
            (k, v) for k, v in self.enabled_services(s)
            if service_category(k, v) == category and k not in sdb.ALT_OF
        ]
        if filter_mode in ("pickup", "delivery"):
            services = [(k, v) for k, v in services if filter_mode in service_fulfillment(k, v)]
        services.sort(key=lambda kv: (kv[1].get("name") or kv[0]).lower())

        meta = CATEGORY_META.get(category, {"label": category.title(), "emoji": "\U0001f6cd\ufe0f"})
        prefs = self.db.get_user_prefs(interaction.user.id)
        fav_set = set(prefs["favorites"])
        per_page = 12
        pages = max(1, math.ceil(len(services) / per_page))
        page = max(0, min(page, pages - 1))
        shown = services[page * per_page:(page + 1) * per_page]

        embed = discord.Embed(title=f"{meta['emoji']} {meta['label']}", color=COLOR_SHOP)
        bal = self.db.get_balance(interaction.user.id)
        flt_label = f" · Filter: **{filter_mode.title()}**" if filter_mode != "all" else ""
        embed.description = f"\U0001f45b Balance: **{fmt(bal)}**{flt_label}"

        if not shown:
            embed.add_field(name="No services", value="Nothing matches this filter right now.", inline=False)
        else:
            lines = []
            for key, svc in shown:
                star = "\u2b50 " if key in fav_set else ""
                price = service_price_summary(svc)
                badge = fulfillment_badge(key, svc)
                lines.append(f"{star}{svc.get('emoji', '')} **{svc['name']}** — {price} · {badge}".strip())
            embed.add_field(name=f"Available ({page + 1}/{pages})", value="\n".join(lines)[:1024], inline=False)

        view = ShopView()
        if shown:
            view.add_item(ServicePicker(shown))
        if category == "restaurants":
            for mode, lbl in (("all", "All"), ("pickup", "Pickup"), ("delivery", "Delivery")):
                view.add_item(FilterButton(
                    category, mode, lbl,
                    style=discord.ButtonStyle.primary if filter_mode == mode else discord.ButtonStyle.secondary,
                ))
        if pages > 1:
            view.add_item(CategoryPageButton(category, page - 1, filter_mode, "Prev", disabled=page <= 0))
            view.add_item(CategoryPageButton(category, page + 1, filter_mode, "Next", disabled=page >= pages - 1))
        view.add_item(SearchButton())
        view.add_item(NavButton("Back", "shop", emoji="\u2b05\ufe0f"))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def open_search(self, interaction: discord.Interaction, query: str, *, edit: bool = False) -> None:
        s = self.settings()
        all_svcs = [(k, v) for k, v in self.enabled_services(s) if k not in sdb.ALT_OF]
        matches = search_services(all_svcs, query)
        embed = discord.Embed(title=f"\U0001f50d Search: {query[:60]}", color=COLOR_SHOP)
        if not matches:
            embed.description = "No matching services found. Try a shorter name or browse by category."
        else:
            lines = [
                f"{svc.get('emoji', '')} **{svc['name']}** — {service_price_summary(svc)} · {fulfillment_badge(k, svc)}".strip()
                for k, svc in matches[:15]
            ]
            embed.description = "\n".join(lines)[:4000]
        view = ShopView()
        if matches:
            view.add_item(ServicePicker(matches[:25]))
        view.add_item(SearchButton())
        view.add_item(NavButton("Back", "shop", emoji="\u2b05\ufe0f"))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def open_favorites(self, interaction: discord.Interaction, *, edit: bool = True) -> None:
        s = self.settings()
        svc_map = dict(self.enabled_services(s))
        prefs = self.db.get_user_prefs(interaction.user.id)
        favs = [(k, svc_map[k]) for k in prefs["favorites"] if k in svc_map]
        embed = discord.Embed(title="\u2b50 Your Favorites", color=COLOR_SHOP)
        if not favs:
            embed.description = "You haven't favorited any services yet.\nUse `/shop favorites` to add or remove favorites."
        else:
            lines = [
                f"{svc.get('emoji', '')} **{svc['name']}** — {service_price_summary(svc)} · {fulfillment_badge(k, svc)}".strip()
                for k, svc in favs[:25]
            ]
            embed.description = "\n".join(lines)[:4000]
        view = ShopView()
        if favs:
            view.add_item(ServicePicker(favs[:25]))
        view.add_item(NavButton("Back", "shop", emoji="\u2b05\ufe0f"))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def start_service(self, interaction: discord.Interaction, service_key: str, *, fresh: bool = False) -> None:
        """Open a service: Woolix / Nova ask for a ZIP or cart code in a modal, oh-my-otp shows its offers.

        ``fresh``: the click came from a public message (a service channel), so reply in a new private message
        instead of editing the one that was clicked.
        """
        svc = self.settings()["services"].get(service_key)
        if svc and svc.get("provider") == "woolix":
            return await self.woolix.start(interaction, service_key)
        if svc and svc.get("provider") == "nova":
            return await self.nova.start(interaction, service_key)
        if fresh:
            await interaction.response.defer(ephemeral=True, thinking=True)
        await self.show_offers(interaction, service_key)

    async def show_offers(self, interaction: discord.Interaction, service_key: str) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        s = self.settings()
        svc = s["services"].get(service_key)
        if not svc or not svc.get("enabled"):
            return await self.open_shop(interaction, edit=True)
        stock = await self.get_stock(service_key, max_age=30)
        svc = self.dated_catalog(svc, stock)
        balance = self.db.get_balance(interaction.user.id)
        embed = discord.Embed(
            title=f"{svc.get('emoji', '')} {svc['name']}".strip(),
            description=f"{svc.get('description', '')}\n\n{self.catalog_text(svc, stock)}\n\n\U0001f45b Wallet: **{fmt(balance)}**",
            color=COLOR_SHOP,
        )
        options = []
        for key, off in sorted_offers(svc):
            if not off.get("enabled"):
                continue
            n = stock.get(key, 0) if stock is not None else None  # not in the list = not sold
            if n is not None and n <= 0:
                continue
            options.append(discord.SelectOption(
                label=f"{off['label']} — {fmt(off['price_cents'])} each", value=key,
                description=f"{n} in stock" if n is not None else "Stock unknown",
            ))
        view = ShopView()
        if options:
            view.add_item(OfferPicker(service_key, options, stock))
        else:
            embed.add_field(name="Sold out", value="Everything is sold out right now. Check back soon!", inline=False)
        view.add_item(NavButton("Back", "shop", emoji="⬅️"))
        await interaction.edit_original_response(embed=embed, view=view)

    def confirm_screen(self, user_id: int, service_key: str, offer: str, qty: int,
                       note: str | None = None, *, promo_code: str | None = None,
                       is_vip: bool = False) -> tuple[discord.Embed, discord.ui.View]:
        s = self.settings()
        svc, off = self.offer_info(s, service_key, offer)
        base_unit = off["price_cents"]
        base_total = base_unit * qty
        floor_total = (off.get("cost_cents", 0) + off.get("margin_cents", 0)) * qty
        promo = None
        if promo_code:
            promo, p_err = validate_promo(self.db, promo_code, user_id, service_key, base_total)
            if p_err:
                note = f"\u26a0\ufe0f {p_err}" + (f"\n{note}" if note else "")
        bd = compute_price_breakdown(
            s, base_total, floor_total, service_key=service_key, is_vip=is_vip, promo=promo,
        )
        unit = math.ceil(bd.final_cents / qty) if qty > 0 else base_unit
        total = unit * qty
        discount = max(0, base_total - total)
        balance = self.db.get_balance(user_id)
        embed = discord.Embed(title="\U0001f9fe Review Your Order", color=COLOR_SHOP)
        if note:
            embed.description = note
        embed.add_field(name="Item", value=f"{svc['name']} {off['label']}", inline=True)
        embed.add_field(name="Quantity", value=str(qty), inline=True)
        embed.add_field(name="Price each", value=fmt(unit), inline=True)
        if discount > 0:
            embed.add_field(name="Subtotal", value=f"~~{fmt(base_total)}~~", inline=True)
            embed.add_field(name="Discounts", value=f"-{fmt(discount)}\n" + ", ".join(bd.labels), inline=True)
        embed.add_field(name="You pay", value=f"**{fmt(total)}**", inline=True)
        embed.add_field(name="Wallet", value=fmt(balance), inline=True)
        view = ShopView()
        if balance >= total:
            embed.add_field(name="Remaining balance", value=fmt(balance - total), inline=True)
            view.add_item(ConfirmPurchaseButton(service_key, offer, qty, unit, promo_code=bd.promo_code))
        else:
            shortfall = total - balance
            topup = max(shortfall, s["topup_min_cents"])
            embed.add_field(name="Amount needed", value=f"**{fmt(shortfall)}** more", inline=True)
            embed.description = (f"{note}\n\n" if note else "") + f"You're **{fmt(shortfall)}** away from completing this order."
            embed.color = COLOR_WARN
            cs = self.db.create_checkout_session(
                user_id, "otp", service_key,
                {"service": service_key, "offer": str(offer), "qty": qty, "promo_code": bd.promo_code},
                total,
            )
            intent = {"session_id": cs["id"], "service": service_key, "offer": str(offer), "qty": qty}
            if topup <= s["topup_max_cents"]:
                view.add_item(TopUpForOrderButton(topup, intent))
            view.add_item(OtherTopUpButton(intent, topup))
        if self.db.has_active_promos():
            view.add_item(ApplyPromoOtpButton(service_key, offer, qty))
        view.add_item(BackToOffersButton(service_key))
        return embed, view

    async def confirm_purchase(self, interaction: discord.Interaction, service_key: str, offer: str, qty: int,
                               unit_cents: int | None = None, *, promo_code: str | None = None) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(
            embed=discord.Embed(title="⏳ Processing your order…", color=COLOR_INFO), view=None)
        outcome = await self.purchase(interaction.user, service_key, offer, qty,
                                      expected_unit_cents=unit_cents, promo_code=promo_code,
                                      guild=interaction.guild)
        await self._show_outcome(interaction, outcome, service_key, offer, qty)

    async def _show_outcome(self, interaction: discord.Interaction, outcome: PurchaseOutcome,
                            service_key: str, offer: str, qty: int) -> None:
        if outcome.insufficient:
            embed, view = self.confirm_screen(interaction.user.id, service_key, offer, qty,
                                              note=f"⚠️ {outcome.message}")
            return await interaction.edit_original_response(embed=embed, view=view)
        view = ShopView()
        view.add_item(NavButton("Shop", "shop", emoji="\U0001f6d2"))
        view.add_item(NavButton("Wallet", "wallet", emoji="\U0001f45b"))
        if not outcome.ok:
            embed = discord.Embed(title=f"❌ {outcome.title}", description=outcome.message, color=COLOR_ERR)
            return await interaction.edit_original_response(embed=embed, view=view)
        where = await self.deliver(interaction.user, outcome.order, fallback=interaction.followup)
        embed = discord.Embed(title=outcome.title, description=outcome.message, color=COLOR_OK)
        if where == "dm":
            embed.add_field(name="Delivery", value="\U0001f4ec Sent to your DMs.", inline=False)
        elif where == "fallback":
            embed.add_field(name="Delivery", value="Your DMs are closed, so your items are shown below. "
                            "Save them now: this message disappears.", inline=False)
        else:
            embed.add_field(name="Delivery", value="Your DMs are closed. Open them, then use **Wallet → Resend** "
                            "to get your items.", inline=False)
        embed.add_field(name="\U0001f45b Wallet balance", value=fmt(outcome.balance_cents), inline=False)
        await interaction.edit_original_response(embed=embed, view=view)

    # ── top up screens ──────────────────────────────────────────────────

    async def open_topup(self, interaction: discord.Interaction, *, edit: bool = False,
                         intent: dict | None = None, suggested: int | None = None) -> None:
        active = self.db.active_payment_for_user(interaction.user.id)
        if active:
            embed = self.payment_embed(active, note="ℹ️ You already have a top up in progress:")
            return await self._show(interaction, edit=edit, embed=embed, view=self.payment_view(active))
        s = self.settings()
        methods = self.enabled_methods(s)
        if not methods:
            embed = discord.Embed(title="Top ups unavailable", description="No payment methods are available right now.",
                                  color=COLOR_ERR)
            return await self._show(interaction, edit=edit, embed=embed, view=None)
        embed = discord.Embed(
            title="\U0001f4b0 Top up your wallet",
            description=(f"\U0001f45b Current balance: **{fmt(self.db.get_balance(interaction.user.id))}**\n\n"
                         f"Choose an amount ({fmt(s['topup_min_cents'])} – {fmt(s['topup_max_cents'])})."),
            color=COLOR_INFO,
        )
        embed.add_field(name="Accepted", value=" · ".join(method_with_emoji(k, m["label"]) for k, m in methods), inline=False)
        view = ShopView()
        amounts = [a for a in s["topup_presets_cents"] if s["topup_min_cents"] <= a <= s["topup_max_cents"]]
        if suggested and suggested not in amounts and s["topup_min_cents"] <= suggested <= s["topup_max_cents"]:
            amounts = [suggested] + amounts
        for a in amounts[:4]:
            view.add_item(AmountButton(a, intent, highlight=(a == suggested)))
        view.add_item(CustomAmountButton(intent))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def show_methods(self, interaction: discord.Interaction, amount: int, intent: dict | None) -> None:
        s = self.settings()
        embed = discord.Embed(title=f"\U0001f4b3 How do you want to pay {fmt(amount)}?", color=COLOR_INFO)
        lines = []
        view = ShopView()
        card_min = int(s.get("card_min_cents") or 0)
        for key, m in self.enabled_methods(s):
            if key == "card" and amount < card_min:
                lines.append(f"{method_with_emoji(key, '~~' + m['label'] + '~~')} — card top ups start at {fmt(card_min)}")
                continue
            if key == "card":
                charge = card_charge_cents(amount, s["card_fee_percent"], s["card_fee_fixed_cents"])
                lines.append(f"{method_with_emoji(key, '**' + m['label'] + '**')} — {fmt(charge)} (includes {fmt(charge - amount)} card fee)")
            else:
                lines.append(f"{method_with_emoji(key, '**' + m['label'] + '**')} — {fmt(amount)}")
            view.add_item(MethodButton(key, m["label"], amount, intent))
        embed.description = "\n".join(lines)
        view.add_item(NavButton("Back", "topup", emoji="⬅️", intent=intent))
        await self._show(interaction, edit=True, embed=embed, view=view)

    async def create_topup(self, interaction: discord.Interaction, amount: int, method: str, intent: dict | None) -> None:
        if self.draining:
            return await _safe_respond(interaction, UPDATING_MESSAGE)
        s = self.settings()
        if not (s["topup_min_cents"] <= amount <= s["topup_max_cents"]):
            return await _safe_respond(interaction, f"Top ups must be between {fmt(s['topup_min_cents'])} and {fmt(s['topup_max_cents'])}.")
        if method not in dict(self.enabled_methods(s)):
            return await _safe_respond(interaction, "That payment method isn't available right now.")
        if method == "card" and amount < int(s.get("card_min_cents") or 0):
            return await _safe_respond(interaction, f"Card top ups start at {fmt(s['card_min_cents'])}.")
        if self.db.active_payment_for_user(interaction.user.id):
            return await self.open_topup(interaction, edit=True)
        now = time.time()
        limit = int(s.get("topup_requests_per_hour") or 0)
        if limit and not is_admin(interaction.user.id) and self.db.count_payments_since(interaction.user.id, now - 3600) >= limit:
            return await _safe_respond(interaction, "You've started too many top ups recently. Please wait a bit and try again.")
        await interaction.response.defer()
        # Defer yields to other button clicks and the shutdown handler.
        if self.draining:
            return await interaction.edit_original_response(content=UPDATING_MESSAGE, embed=None, view=None)
        if self.db.active_payment_for_user(interaction.user.id):
            return await self.open_topup(interaction, edit=True)
        async with self.critical():
            window = int(s["payment_window_minutes"]) * 60
            if method == "card":
                charge = card_charge_cents(amount, s["card_fee_percent"], s["card_fee_fixed_cents"])
                expires = now + max(window, 31 * 60)
                p = self.db.create_payment(interaction.user.id, "card", amount, charge, expires, intent)
                channel_part = f"{interaction.guild_id}/{SHOP_CHANNEL_ID}" if interaction.guild_id and SHOP_CHANNEL_ID else "@me"
                try:
                    session = await self.stripe.create_checkout(
                        amount_cents=charge, product_name=f"Wallet top up {fmt(amount)}", reference=p["code"],
                        metadata={"payment_id": p["id"], "code": p["code"], "discord_user_id": interaction.user.id},
                        success_url=f"https://discord.com/channels/{channel_part}", expires_at=int(expires),
                    )
                except StripeError as exc:
                    self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CANCELLED, resolved_at=time.time(),
                                               resolution_note="Stripe checkout failed")
                    await self.alert_owner("stripe-fail", f"⚠️ **Shop:** Stripe checkout failed: `{exc}`", cooldown=1800)
                    embed = discord.Embed(title="Card payments unavailable",
                                          description="Card payments aren't working right now. Please pick another method.",
                                          color=COLOR_ERR)
                    return await interaction.edit_original_response(embed=embed, view=None)
                self.db.update_payment(p["id"], stripe_session_id=session["id"], stripe_url=session["url"])
            else:
                p = self.db.create_payment(interaction.user.id, method, amount, amount, now + window, intent)
        p = self.db.get_payment(p["id"])
        await interaction.edit_original_response(embed=self.payment_embed(p), view=self.payment_view(p))
        await self.log(f"\U0001f9fe Top up requested `{p['code']}`: <@{p['user_id']}> {fmt(p['charge_cents'])} via {self.method_label(method, s)}")

    async def on_paid(self, interaction: discord.Interaction, payment_id: int) -> None:
        p = self.db.get_payment(payment_id)
        if not p or p["user_id"] != interaction.user.id:
            return await _safe_respond(interaction, "This isn't your payment.")
        if p["status"] == sdb.AWAITING:
            self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CHECKING, claimed_at=time.time())
            p = self.db.get_payment(p["id"])
            await self.log(f"⏳ <@{p['user_id']}> says they paid `{p['code']}` ({fmt(p['charge_cents'])})")
        if p["status"] == sdb.CHECKING:
            await interaction.response.edit_message(embed=self.payment_embed(p), view=self.payment_view(p))
            self.spawn(self._check_soon())
        else:
            await interaction.response.edit_message(embed=self.payment_embed(p), view=self.payment_view(p))

    async def _check_soon(self) -> None:
        try:
            await self.run_checks()
        except Exception:
            logger.exception("Immediate payment check failed")

    async def on_cancel(self, interaction: discord.Interaction, payment_id: int) -> None:
        p = self.db.get_payment(payment_id)
        if not p or p["user_id"] != interaction.user.id:
            return await _safe_respond(interaction, "This isn't your payment.")
        await interaction.response.defer()
        note = None
        if p["status"] in (sdb.AWAITING, sdb.CHECKING):
            if await self.can_retire_payment(p):
                self.db.transition_payment(p["id"], [sdb.AWAITING, sdb.CHECKING], sdb.CANCELLED, resolved_at=time.time())
            else:
                note = "Cancellation could not be confirmed. Do not pay again. Check your status or contact staff."
        p = self.db.get_payment(payment_id)
        if p["status"] == sdb.COMPLETED:
            note = None
        elif note:
            embed = discord.Embed(title="Payment status pending", description=note, color=COLOR_WARN)
            embed.set_footer(text=f"Code {p['code']}")
            return await interaction.edit_original_response(embed=embed, view=None)
        if p["status"] == sdb.CANCELLED:
            note = "If you already sent money, contact staff with your code."
        await interaction.edit_original_response(embed=self.payment_embed(p, note=note), view=self.payment_view(p))

    async def on_resume(self, interaction: discord.Interaction, payment_id: int) -> None:
        p = self.db.get_payment(payment_id)
        if not p or p["user_id"] != interaction.user.id:
            return await _safe_respond(interaction, "This isn't your order.")
        intent = p.get("intent")
        if not intent:
            return await _safe_respond(interaction, "This order was already placed or is no longer available. "
                                                    "Use the shop to buy again.")
        sid = intent.get("session_id")
        if sid:
            cs = self.db.get_checkout_session(int(sid))
            if not cs or cs["user_id"] != interaction.user.id or cs["status"] != "active":
                self.db.update_payment(p["id"], intent=None)
                return await _safe_respond(interaction, "This checkout session was already used or cancelled. You haven't been charged.")
            if time.time() > cs["expires_at"]:
                self.db.consume_checkout_session(cs["id"], status="expired")
                self.db.update_payment(p["id"], intent=None)
                return await _safe_respond(interaction, "Your saved checkout session expired. You haven't been charged — press **Shop** to start again.")
            self.db.consume_checkout_session(cs["id"], status="consumed")
            self.db.update_payment(p["id"], intent=None)
            provider = cs["provider"]
            payload = cs["payload"]
            if provider == "otp":
                await interaction.response.defer(ephemeral=True, thinking=True)
                embed, view = self.confirm_screen(
                    interaction.user.id, payload["service"], payload["offer"], int(payload["qty"]),
                    note="\u2705 Payment received! Review your order and press **Confirm** to complete it.",
                    promo_code=payload.get("promo_code"),
                    is_vip=self.is_vip(interaction.user, interaction.guild),
                )
                return await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            if provider == "woolix":
                await interaction.response.defer(ephemeral=True, thinking=True)
                return await self.woolix.resume_session(interaction, cs["service"], payload)
            if provider == "nova":
                await interaction.response.defer(ephemeral=True, thinking=True)
                return await self.nova.resume_session(interaction, cs["service"], payload)

        # Legacy intent fallback (no session_id): re-present confirm screen before charging.
        self.db.update_payment(p["id"], intent=None)
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed, view = self.confirm_screen(
            interaction.user.id, intent["service"], intent["offer"], int(intent["qty"]),
            note="\u2705 Payment received! Review your order and press **Confirm** to complete it.",
            is_vip=self.is_vip(interaction.user, interaction.guild),
        )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
        try:
            await interaction.message.edit(view=None)
        except (discord.HTTPException, AttributeError):
            pass

    async def show_wallet(self, interaction: discord.Interaction, *, edit: bool = False) -> None:
        uid = interaction.user.id
        balance = self.db.get_balance(uid)
        embed = discord.Embed(title="\U0001f45b Your wallet", description=f"Balance: **{fmt(balance)}**", color=COLOR_INFO)
        active = self.db.active_payment_for_user(uid)
        if active:
            embed.add_field(name="Top up in progress",
                            value=f"`{active['code']}` · {fmt(active['charge_cents'])} via "
                                  f"{self.method_label(active['method'])} · **{active['status']}**", inline=False)
        ledger = self.db.ledger_for(uid, 6)
        if ledger:
            kinds = {"topup": "Top up", "purchase": "Purchase", "refund": "Refund", "admin_set": "Adjustment",
                     "admin_adjust": "Adjustment"}
            lines = [f"`{'+' if r['delta_cents'] >= 0 else ''}{fmt(r['delta_cents'])}` {kinds.get(r['kind'], r['kind'])} "
                     f"· {ts(r['created_at'])}" for r in ledger]
            embed.add_field(name="Recent activity", value="\n".join(lines)[:1024], inline=False)
        orders = [o for o in self.db.orders_for_user(uid, 10) if o["delivered_qty"] > 0]
        stats = self.db.user_stats(uid)
        desc = f"Balance: **{fmt(balance)}**"
        if stats["savings_cents"] > 0:
            desc += f"\n\U0001f4b0 Lifetime savings: **{fmt(stats['savings_cents'])}**"
        embed.description = desc
        view = ShopView()
        view.add_item(NavButton("Top Up", "topup", emoji="\U0001f4b0", style=discord.ButtonStyle.success))
        view.add_item(NavButton("Shop", "shop", emoji="\U0001f6d2", style=discord.ButtonStyle.primary))
        view.add_item(NavButton("My Orders", "myorders", emoji="\U0001f4e6"))
        view.add_item(NavButton("Rewards", "rewards", emoji="\U0001f381"))
        if active:
            view.add_item(NavButton("View top up", "topup", emoji="\U0001f9fe"))
        if orders:
            s = self.settings()
            lines = []
            for o in orders[:5]:
                svc, off = self.offer_info(s, o["service"], o["offer"])
                lines.append(f"#{o['id']} · {o['delivered_qty']}× {(svc or {}).get('name', o['service'])} "
                             f"{(off or {}).get('label', o['offer'])} · {ts(o['created_at'])}")
            embed.add_field(name="Recent orders", value="\n".join(lines), inline=False)
            view.add_item(ResendOrderSelect(orders[:10], s, self))
        await self._show(interaction, edit=edit, embed=embed, view=view)

    async def resend_order(self, interaction: discord.Interaction, order_id: int) -> None:
        order = self.db.get_order(order_id)
        if not order or (order["user_id"] != interaction.user.id and not is_admin(interaction.user.id)):
            return await _safe_respond(interaction, "Order not found.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        where = await self.deliver(interaction.user, order, fallback=interaction.followup)
        if where == "dm":
            await interaction.followup.send(f"\U0001f4ec Order #{order_id} sent to your DMs.", ephemeral=True)
        elif where == "failed":
            await interaction.followup.send("Couldn't DM you. Please open your DMs and try again.", ephemeral=True)


# ═══════════════════════════════════════════════════════════════════════════
# Views & components
# ═══════════════════════════════════════════════════════════════════════════


class DashboardView(discord.ui.View):
    """Persistent buttons on the shop dashboard (and in DMs)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Shop", emoji="\U0001f6d2", style=discord.ButtonStyle.primary, custom_id="shop:dash:browse")
    async def browse(self, interaction: discord.Interaction, button: discord.ui.Button):
        await run_safely(interaction, get_shop().open_shop(interaction))

    @discord.ui.button(label="Top Up", emoji="\U0001f4b0", style=discord.ButtonStyle.success, custom_id="shop:dash:topup")
    async def topup(self, interaction: discord.Interaction, button: discord.ui.Button):
        await run_safely(interaction, get_shop().open_topup(interaction))

    @discord.ui.button(label="Wallet", emoji="\U0001f45b", style=discord.ButtonStyle.secondary, custom_id="shop:dash:wallet")
    async def wallet(self, interaction: discord.Interaction, button: discord.ui.Button):
        await run_safely(interaction, get_shop().show_wallet(interaction))

    @discord.ui.button(label="My Orders", emoji="\U0001f4e6", style=discord.ButtonStyle.secondary, custom_id="shop:dash:orders")
    async def orders(self, interaction: discord.Interaction, button: discord.ui.Button):
        from commands.my_orders import show_my_orders
        await run_safely(interaction, show_my_orders(get_shop(), interaction))

    @discord.ui.button(label="Rewards", emoji="\U0001f381", style=discord.ButtonStyle.secondary, custom_id="shop:dash:rewards")
    async def rewards(self, interaction: discord.Interaction, button: discord.ui.Button):
        from commands.rewards import show_rewards
        await run_safely(interaction, show_rewards(get_shop(), interaction))


class NavButton(discord.ui.Button):
    def __init__(self, label: str, target: str, *, emoji: str | None = None,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, intent: dict | None = None):
        super().__init__(label=label, emoji=emoji, style=style)
        self.target = target
        self.intent = intent

    async def callback(self, interaction: discord.Interaction):
        shop = get_shop()
        if self.target == "shop":
            coro = shop.open_shop(interaction, edit=True)
        elif self.target == "topup":
            coro = shop.open_topup(interaction, edit=True, intent=self.intent)
        elif self.target == "myorders":
            from commands.my_orders import show_my_orders
            coro = show_my_orders(shop, interaction, edit=True)
        elif self.target == "rewards":
            from commands.rewards import show_rewards
            coro = show_rewards(shop, interaction, edit=True)
        else:
            coro = shop.show_wallet(interaction, edit=True)
        await run_safely(interaction, coro)


class CategoryButton(discord.ui.Button):
    def __init__(self, category: str, label: str, emoji: str):
        super().__init__(label=label, emoji=emoji, style=discord.ButtonStyle.primary)
        self.category = category

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_category(interaction, self.category, edit=True))


class FilterButton(discord.ui.Button):
    def __init__(self, category: str, mode: str, label: str, *, style: discord.ButtonStyle):
        super().__init__(label=label, style=style)
        self.category, self.mode = category, mode

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_category(interaction, self.category, filter_mode=self.mode, edit=True))


class CategoryPageButton(discord.ui.Button):
    def __init__(self, category: str, target_page: int, filter_mode: str, label: str, *, disabled: bool = False):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.category, self.target_page, self.filter_mode = category, target_page, filter_mode

    async def callback(self, interaction: discord.Interaction):
        await run_safely(
            interaction,
            get_shop().open_category(interaction, self.category, page=max(0, self.target_page),
                                     filter_mode=self.filter_mode, edit=True),
        )


class SearchButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Search", emoji="\U0001f50d", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(SearchModal())


class SearchModal(discord.ui.Modal, title="Search the shop"):
    query = discord.ui.TextInput(label="Store or item name", placeholder="e.g. Five Guys, coffee, delivery, CVS", max_length=60)

    async def on_submit(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_search(interaction, self.query.value, edit=not is_public_message(interaction)))


class FavoritesButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Favorites", emoji="\u2b50", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_favorites(interaction, edit=True))


class ApplyPromoOtpButton(discord.ui.Button):
    def __init__(self, service_key: str, offer: str, qty: int):
        super().__init__(label="Apply Promo", emoji="\U0001f39f\ufe0f", style=discord.ButtonStyle.secondary)
        self.service_key, self.offer, self.qty = service_key, offer, qty

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ApplyPromoOtpModal(self.service_key, self.offer, self.qty))


class ApplyPromoOtpModal(discord.ui.Modal, title="Apply promo code"):
    code = discord.ui.TextInput(label="Promo code", placeholder="Enter code", max_length=32)

    def __init__(self, service_key: str, offer: str, qty: int):
        super().__init__()
        self.service_key, self.offer, self.qty = service_key, offer, qty

    async def on_submit(self, interaction: discord.Interaction):
        shop = get_shop()
        embed, view = shop.confirm_screen(
            interaction.user.id, self.service_key, self.offer, self.qty,
            promo_code=self.code.value.strip().upper(),
            is_vip=shop.is_vip(interaction.user, interaction.guild),
        )
        await run_safely(interaction, interaction.response.edit_message(embed=embed, view=view))


class ServicePicker(discord.ui.Select):
    def __init__(self, services: list[tuple[str, dict]]):
        options = [discord.SelectOption(label=svc["name"], value=key, emoji=svc.get("emoji") or None,
                                        description=(svc.get("description") or "")[:100] or None)
                   for key, svc in services[:25]]
        super().__init__(placeholder="Choose a service…", options=options)

    async def callback(self, interaction: discord.Interaction):
        shop = get_shop()
        await run_safely(interaction, shop.start_service(interaction, self.values[0]))


class OfferPicker(discord.ui.Select):
    def __init__(self, service_key: str, options: list[discord.SelectOption], stock: dict[str, int] | None):
        super().__init__(placeholder="Choose an amount…", options=options[:25])
        self.service_key = service_key
        self.stock = stock

    async def callback(self, interaction: discord.Interaction):
        offer = self.values[0]
        available = self.stock.get(offer, 0) if self.stock is not None else None
        await interaction.response.send_modal(QuantityModal(self.service_key, offer, available))


class QuantityModal(discord.ui.Modal):
    def __init__(self, service_key: str, offer: str, available: int | None):
        s = get_shop().settings()
        svc, off = get_shop().offer_info(s, service_key, offer)
        super().__init__(title=f"{svc['name']} {off['label']}"[:45])
        self.service_key, self.offer, self.available = service_key, offer, available
        label = f"How many? ({available} in stock)" if available is not None else "How many?"
        self.qty = discord.ui.TextInput(label=label[:45], default="1", min_length=1, max_length=4)
        self.add_item(self.qty)

    async def on_submit(self, interaction: discord.Interaction):
        shop = get_shop()
        raw = self.qty.value.strip()
        if not raw.isdigit() or int(raw) < 1:
            return await interaction.response.send_message("Please enter a whole number of at least 1.", ephemeral=True)
        qty = int(raw)
        if self.available is not None and qty > self.available:
            return await interaction.response.send_message(f"Only {self.available} in stock.", ephemeral=True)
        embed, view = shop.confirm_screen(interaction.user.id, self.service_key, self.offer, qty)
        await run_safely(interaction, interaction.response.edit_message(embed=embed, view=view))


class ConfirmPurchaseButton(discord.ui.Button):
    def __init__(self, service_key: str, offer: str, qty: int, unit_cents: int | None = None,
                 *, promo_code: str | None = None):
        super().__init__(label="Confirm purchase", emoji="✅", style=discord.ButtonStyle.success)
        self.service_key, self.offer, self.qty, self.unit_cents = service_key, offer, qty, unit_cents
        self.promo_code = promo_code
        self._clicked = False

    async def callback(self, interaction: discord.Interaction):
        if self._clicked:
            return await interaction.response.send_message("Order already submitted — please wait.", ephemeral=True)
        self._clicked = True
        self.disabled = True
        await run_safely(interaction, get_shop().confirm_purchase(
            interaction, self.service_key, self.offer, self.qty,
            self.unit_cents, promo_code=self.promo_code,
        ))


class BackToOffersButton(discord.ui.Button):
    def __init__(self, service_key: str):
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary)
        self.service_key = service_key

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().show_offers(interaction, self.service_key))


class TopUpForOrderButton(discord.ui.Button):
    def __init__(self, amount: int, intent: dict):
        super().__init__(label=f"Top up {fmt(amount)}", emoji="\U0001f4b0", style=discord.ButtonStyle.success)
        self.amount, self.intent = amount, intent

    async def callback(self, interaction: discord.Interaction):
        shop = get_shop()
        if shop.db.active_payment_for_user(interaction.user.id):
            return await run_safely(interaction, shop.open_topup(interaction, edit=True, intent=self.intent))
        await run_safely(interaction, shop.show_methods(interaction, self.amount, self.intent))


class OtherTopUpButton(discord.ui.Button):
    def __init__(self, intent: dict, suggested: int):
        super().__init__(label="Other amount", style=discord.ButtonStyle.secondary)
        self.intent, self.suggested = intent, suggested

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_topup(interaction, edit=True, intent=self.intent, suggested=self.suggested))


class AmountButton(discord.ui.Button):
    def __init__(self, amount: int, intent: dict | None, highlight: bool = False):
        super().__init__(label=fmt(amount),
                         style=discord.ButtonStyle.success if highlight else discord.ButtonStyle.primary)
        self.amount, self.intent = amount, intent

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().show_methods(interaction, self.amount, self.intent))


class CustomAmountButton(discord.ui.Button):
    def __init__(self, intent: dict | None):
        super().__init__(label="Custom amount", emoji="✏️", style=discord.ButtonStyle.secondary)
        self.intent = intent

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(CustomAmountModal(self.intent))


class CustomAmountModal(discord.ui.Modal, title="Custom top up amount"):
    def __init__(self, intent: dict | None):
        super().__init__()
        s = get_shop().settings()
        self.intent = intent
        self.amount = discord.ui.TextInput(
            label=f"Amount in USD ({fmt(s['topup_min_cents'])}–{fmt(s['topup_max_cents'])})"[:45],
            placeholder="e.g. 15", max_length=10)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        s = get_shop().settings()
        cents = parse_money(self.amount.value)
        if cents is None or not (s["topup_min_cents"] <= cents <= s["topup_max_cents"]):
            return await interaction.response.send_message(
                f"Enter an amount between {fmt(s['topup_min_cents'])} and {fmt(s['topup_max_cents'])}.", ephemeral=True)
        await run_safely(interaction, get_shop().show_methods(interaction, cents, self.intent))


class MethodButton(discord.ui.Button):
    def __init__(self, method: str, label: str, amount: int, intent: dict | None):
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary, emoji=PAYMENT_EMOJIS.get(method))
        self.method, self.amount, self.intent = method, amount, intent

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().create_topup(interaction, self.amount, self.method, self.intent))


class ResendOrderSelect(discord.ui.Select):
    def __init__(self, orders: list[dict], s: dict, shop: Shop):
        options = []
        for o in orders:
            svc, off = shop.offer_info(s, o["service"], o["offer"])
            options.append(discord.SelectOption(
                label=f"Resend order #{o['id']}",
                description=f"{o['delivered_qty']}× {(svc or {}).get('name', o['service'])} {(off or {}).get('label', o['offer'])}"[:100],
                value=str(o["id"]),
            ))
        super().__init__(placeholder="\U0001f4ec Resend an order to my DMs…", options=options)

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().resend_order(interaction, int(self.values[0])))


# ── dynamic (restart-proof) buttons ─────────────────────────────────────────


class PaidButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:paid:(?P<pid>\d+)"):
    def __init__(self, pid: int, again: bool = False):
        super().__init__(discord.ui.Button(
            label="Check again" if again else "I've paid", emoji="\U0001f504" if again else "✅",
            style=discord.ButtonStyle.success, custom_id=f"shop:paid:{pid}",
        ))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().on_paid(interaction, self.pid))


class CancelPaymentButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:cancelpay:(?P<pid>\d+)"):
    def __init__(self, pid: int):
        super().__init__(discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger,
                                           custom_id=f"shop:cancelpay:{pid}"))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().on_cancel(interaction, self.pid))


class CopyHandleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:copyhandle:(?P<pid>\d+)"):
    def __init__(self, pid: int, label: str = "Copy recipient"):
        super().__init__(discord.ui.Button(label=label, emoji="\U0001f4cb", style=discord.ButtonStyle.secondary,
                                           custom_id=f"shop:copyhandle:{pid}"))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        shop = get_shop()
        p = shop.db.get_payment(self.pid)
        if not p or p["user_id"] != interaction.user.id:
            return await _safe_respond(interaction, "This isn't your payment.")
        handle = p.get("handle") or shop.settings()["payment_methods"].get(p["method"], {}).get("handle", "")
        if not handle:
            return await _safe_respond(interaction, "No payment email or username is set for this method.")
        await interaction.response.send_message(handle, ephemeral=True)


class CopyCodeButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:copy:(?P<pid>\d+)"):
    def __init__(self, pid: int):
        super().__init__(discord.ui.Button(label="Copy code", emoji="\U0001f4cb", style=discord.ButtonStyle.secondary,
                                           custom_id=f"shop:copy:{pid}"))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        p = get_shop().db.get_payment(self.pid)
        if not p or p["user_id"] != interaction.user.id:
            return await _safe_respond(interaction, "This isn't your payment.")
        await interaction.response.send_message(p["code"], ephemeral=True)


class ResumeOrderButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:resume:(?P<pid>\d+)"):
    def __init__(self, pid: int):
        super().__init__(discord.ui.Button(label="Complete my order", emoji="\U0001f6d2", style=discord.ButtonStyle.success,
                                           custom_id=f"shop:resume:{pid}"))
        self.pid = pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        await run_safely(interaction, get_shop().on_resume(interaction, self.pid))


def review_view(pid: int, amount_cents: int, direct: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=600)
    view.add_item(ReviewButton("ok", pid, f"{'Mark paid' if direct else 'Approve'} {fmt(amount_cents)}"))
    view.add_item(ReviewButton("amt", pid, "Received a different amount" if direct else None))
    view.add_item(ReviewButton("no", pid))
    return view


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:rv:(?P<action>ok|amt|no):(?P<pid>\d+)"):
    LABELS = {
        "ok": ("Approve", "✅", discord.ButtonStyle.success),
        "amt": ("Credit different amount", "✏️", discord.ButtonStyle.primary),
        "no": ("Deny", "❌", discord.ButtonStyle.danger),
    }

    def __init__(self, action: str, pid: int, label: str | None = None):
        default_label, emoji, style = self.LABELS[action]
        super().__init__(discord.ui.Button(label=label or default_label, emoji=emoji, style=style,
                                           custom_id=f"shop:rv:{action}:{pid}"))
        self.action, self.pid = action, pid

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["pid"]))

    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction.user.id):
            return await _safe_respond(interaction, "Only staff can review payments.")
        shop = get_shop()
        p = shop.db.get_payment(self.pid)
        if not p:
            return await _safe_respond(interaction, "Payment not found.")
        if p["status"] == sdb.COMPLETED:
            return await _safe_respond(interaction, f"Already completed (credited {fmt(p['credited_cents'])}).")
        if self.action == "ok":
            await interaction.response.defer(ephemeral=True, thinking=True)
            ok = await shop.complete_payment(p, p["amount_cents"], resolved_by=interaction.user.id, note="approved by staff")
            done = (f"✅ Marked {fmt(p['amount_cents'])} from <@{p['user_id']}> as paid."
                    if p.get("kind") == sdb.KIND_DIRECT else f"✅ Credited {fmt(p['amount_cents'])} to <@{p['user_id']}>.")
            await interaction.followup.send(done if ok else "Already handled.", ephemeral=True)
        elif self.action == "amt":
            await interaction.response.send_modal(CreditModal(p))
        else:
            await interaction.response.send_modal(DenyModal(p))


class CreditModal(discord.ui.Modal, title="Credit a different amount"):
    def __init__(self, p: dict):
        direct = p.get("kind") == sdb.KIND_DIRECT
        super().__init__(title="Amount received" if direct else "Credit a different amount")
        self.pid = p["id"]
        self.amount = discord.ui.TextInput(label="Amount received (USD)" if direct else "Amount to credit (USD)", default=f"{p['amount_cents'] / 100:.2f}", max_length=10)
        self.note = discord.ui.TextInput(label="Note for the customer (optional)", required=False, max_length=200,
                                         placeholder="e.g. Payment was $5 short")
        self.add_item(self.amount)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction):
        shop = get_shop()
        cents = parse_money(self.amount.value)
        if cents is None or cents <= 0:
            return await interaction.response.send_message("Enter a positive amount, or use Deny.", ephemeral=True)
        p = shop.db.get_payment(self.pid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok = await shop.complete_payment(p, cents, resolved_by=interaction.user.id,
                                         note=self.note.value.strip() or "amount adjusted by staff")
        await interaction.followup.send(f"✅ Credited {fmt(cents)} to <@{p['user_id']}>." if ok else "Already handled.",
                                        ephemeral=True)


class DenyModal(discord.ui.Modal, title="Deny payment"):
    def __init__(self, p: dict):
        super().__init__()
        self.pid = p["id"]
        self.reason = discord.ui.TextInput(label="Reason (shown to the customer)", required=False, max_length=300,
                                           placeholder="e.g. No payment received")
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        shop = get_shop()
        p = shop.db.get_payment(self.pid)
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok = await shop.deny_payment(p, interaction.user.id, self.reason.value.strip() or None)
        await interaction.followup.send("❌ Denied." if ok else "No denial recorded. Check the payment status before retrying.", ephemeral=True)


# ═══════════════════════════════════════════════════════════════════════════
# Setup
# ═══════════════════════════════════════════════════════════════════════════


def setup(bot: commands.Bot) -> Shop:
    global _shop
    _shop = Shop(bot)
    bot.shop = _shop
    bot.add_view(DashboardView())
    from commands.balance_board import BalanceRefreshButton
    bot.add_dynamic_items(PaidButton, CancelPaymentButton, CopyCodeButton, CopyHandleButton, ResumeOrderButton, ReviewButton,
                          BalanceRefreshButton)
    bot.add_listener(_shop.on_ready, "on_ready")

    @bot.tree.command(name="wallet", description="Show your shop wallet balance and recent activity")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def wallet_cmd(interaction: discord.Interaction):
        await run_safely(interaction, get_shop().show_wallet(interaction))

    shop_group = app_commands.Group(
        name="shop",
        description="Browse the shop, search stores, or manage favorites",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
    )

    @shop_group.command(name="browse", description="Open the categorized shop menu")
    async def shop_browse_cmd(interaction: discord.Interaction):
        await run_safely(interaction, get_shop().open_shop(interaction))

    @shop_group.command(name="search", description="Search restaurants, drinks, and coupons")
    @app_commands.describe(query="Store or item name (e.g. Five Guys, coffee, delivery)")
    async def shop_search_cmd(interaction: discord.Interaction, query: str):
        await run_safely(interaction, get_shop().open_search(interaction, query))

    @shop_group.command(name="favorites", description="View your favorites or toggle a service")
    @app_commands.describe(toggle="Optional: service key to add/remove from favorites")
    async def shop_favorites_cmd(interaction: discord.Interaction, toggle: str | None = None):
        shop = get_shop()
        if toggle:
            key = toggle.strip().lower()
            s = shop.settings()
            if key not in s["services"]:
                return await interaction.response.send_message("Service not found.", ephemeral=True)
            now_fav = shop.db.toggle_favorite(interaction.user.id, key)
            name = s["services"][key]["name"]
            return await interaction.response.send_message(
                (f"\u2b50 Added **{name}** to your favorites!" if now_fav
                 else f"Removed **{name}** from your favorites."),
                ephemeral=True,
            )
        await run_safely(interaction, shop.open_favorites(interaction, edit=False))

    @shop_favorites_cmd.autocomplete("toggle")
    async def _fav_ac(interaction: discord.Interaction, current: str):
        q = current.lower()
        s = get_shop().settings()
        return [
            app_commands.Choice(name=svc["name"], value=k)
            for k, svc in s["services"].items()
            if k not in sdb.ALT_OF and (q in k or q in svc["name"].lower())
        ][:25]

    bot.tree.add_command(shop_group)

    from commands import my_orders, referrals, rewards, service_channels, shop_admin, shop_logs, woolix_shop
    shop_admin.setup(bot, _shop)
    from commands import card_admin
    card_admin.setup(bot, _shop)
    shop_logs.setup(bot, _shop)
    service_channels.setup(bot, _shop)
    woolix_shop.setup(bot, _shop)
    my_orders.setup(bot, _shop)
    rewards.setup(bot, _shop)
    referrals.setup(bot, _shop)
    logger.info("Shop registered (wallet + shop + myorders + rewards + referrals + admin commands)")
    return _shop
