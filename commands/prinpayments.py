"""/prinpayments — payment method buttons (carried over from the other bot's views.py).

Separate from /payments, which is left unchanged.
"""

import asyncio
import logging
import time
from collections import defaultdict
from typing import Optional

import discord
from discord import ButtonStyle, app_commands
from discord.ext import commands

from utils import shop_db as sdb
from utils.shop_utils import PAYMENT_EMOJIS, card_charge_cents, fmt, method_with_emoji, parse_money
from utils.stripe_client import StripeError

logger = logging.getLogger("zrbot.prinpayments")

# Order = button order. Button emojis come from PAYMENT_EMOJIS (this bot's
# application emojis); "emoji" below is the fallback.
PRIN_METHODS: dict[str, dict] = {
    "zelle": {
        "label": "Zelle", "style": ButtonStyle.danger, "emoji": "\U0001f3e6",
        "title": "\U0001f4b3 Zelle Payment", "color": 0x6534D1,
        "field": "Email:", "value": "ganbryanbts@gmail.com",
        "note": "Name is **Bryan Gan**",
        "copy": "ganbryanbts@gmail.com",
    },
    "venmo": {
        "label": "Venmo", "style": ButtonStyle.primary, "emoji": "\U0001f499",
        "title": "\U0001f499 Venmo Payment", "color": 0x008CFF,
        "field": "Username:", "value": "@BGHype",
        "note": "Friends & Family, single emoji note only\nLast 4 digits: **0054** (if required)",
        "copy": "@BGHype",
    },
    "paypal": {
        "label": "PayPal", "style": ButtonStyle.success, "emoji": "\U0001f49a",
        "title": "\U0001f49a PayPal Payment", "color": 0x00CF31,
        "field": "Email:", "value": "ganbryanbts@gmail.com",
        "note": "Friends & Family, no notes",
        "copy": "ganbryanbts@gmail.com",
    },
    "cashapp": {
        "label": "CashApp", "style": ButtonStyle.success, "emoji": "\U0001f4b5",
        "title": "\U0001f4b5 CashApp Payment", "color": 0x00D632,
        "field": "CashTag:", "value": "$bygan",
        "note": "Must be from balance, single emoji note only",
        "copy": "$bygan",
    },
    "crypto": {
        "label": "Crypto", "style": ButtonStyle.secondary, "emoji": "\U0001fa99",
        "title": "\U0001fa99 Crypto Payment", "color": 0xFFA500,
        "field": "Available:", "value": "ETH, LTC, SOL, BTC, USDT, USDC",
        "note": "Message me for more details and wallet addresses",
        "copy": "**Crypto Payment Info:**\nAvailable: ETH, LTC, SOL, BTC, USDT, USDC\nNote: Message me for wallet addresses",
        "code_block": False,
    },
}


# Methods offered on an amount request, in button order. "card" is added when
# Stripe is configured. Crypto has no automatic check: it just shows the info.
REQUEST_METHODS = ["zelle", "venmo", "paypal", "cashapp", "card", "crypto"]
TRACKED_METHODS = {"zelle", "venmo", "paypal", "cashapp", "card"}
# Where the money goes for each tracked method (what the customer is told).
REQUEST_HANDLES = {
    "zelle": "ganbryanbts@gmail.com",
    "venmo": "@BGHype",
    "paypal": "ganbryanbts@gmail.com",
    "cashapp": "$bygan",
    "card": "Stripe",
}
MAX_PAYMENTS_PER_REQUEST = 10
REQUEST_MIN_CENTS = 100
COLOR_REQUEST = 0x9932CC

_request_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def _shop():
    from commands import shop as shop_mod
    return shop_mod


def method_embed(key: str) -> discord.Embed:
    m = PRIN_METHODS[key]
    embed = discord.Embed(title=m["title"], color=m["color"])
    value = f"```{m['value']}```" if m.get("code_block", True) else m["value"]
    embed.add_field(name=m["field"], value=value, inline=False)
    embed.add_field(name="\U0001f4dd Note:", value=m["note"], inline=False)
    return embed


class PrinMethodButton(discord.ui.Button):
    def __init__(self, key: str):
        m = PRIN_METHODS[key]
        super().__init__(label=m["label"], style=m["style"], emoji=PAYMENT_EMOJIS.get(key, m["emoji"]),
                         custom_id=f"prinpay:{key}")
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=method_embed(self.key), view=CopyableView(self.key), ephemeral=True)


class PrinPaymentsView(discord.ui.View):
    """Persistent: buttons keep working after the bot restarts."""

    def __init__(self):
        super().__init__(timeout=None)
        for key in PRIN_METHODS:
            self.add_item(PrinMethodButton(key))


class CopyableView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=300)
        self.key = key

    @discord.ui.button(label="Get Copyable Info", style=ButtonStyle.secondary, emoji="\U0001f4f1")
    async def get_copyable_info(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(PRIN_METHODS[self.key]["copy"], ephemeral=True)


# ═══════════════════════════════════════════════════════════════════════════
# Amount requests: /prinpayments amount:25 customer:@user
# ═══════════════════════════════════════════════════════════════════════════


def request_embed(req: dict, paid: dict | None = None) -> discord.Embed:
    amount = fmt(req["amount_cents"])
    if req["status"] == sdb.REQ_PAID:
        shop = _shop().get_shop()
        p = paid or (shop.db.get_payment(req["paid_payment_id"]) if req.get("paid_payment_id") else None)
        how = ""
        if p:
            how = f" via {method_with_emoji(p['method'], shop.method_label(p['method']))} (`{p['code']}`)"
        embed = discord.Embed(title="✅ Paid", color=0x57F287,
                              description=f"<@{req['customer_id']}> paid **{amount}**{how}. Thank you!")
    elif req["status"] == sdb.REQ_CANCELLED:
        embed = discord.Embed(title="Payment request cancelled", color=0xED4245,
                              description=f"Request for **{amount}** from <@{req['customer_id']}> was cancelled.")
    else:
        embed = discord.Embed(
            title=f"\U0001f4b3 Payment request: {amount}", color=COLOR_REQUEST,
            description=(f"<@{req['customer_id']}>, please pay **{amount}**.\n\n"
                         "Pick a payment method below. You'll get a short code to put in the payment note, "
                         "and the bot confirms your payment automatically."),
        )
    if req.get("note"):
        embed.add_field(name="For", value=req["note"][:1024], inline=False)
    embed.set_footer(text=f"Request #{req['id']}")
    return embed


def request_view(req: dict) -> discord.ui.View:
    shop = _shop().get_shop()
    view = discord.ui.View(timeout=None)
    for key in REQUEST_METHODS:
        if key == "card" and not shop.stripe.configured:
            continue
        view.add_item(RequestButton(req["id"], key))
    view.add_item(RequestButton(req["id"], "cancel"))
    return view


class RequestButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=r"prinreq:(?P<rid>\d+):(?P<action>zelle|venmo|paypal|cashapp|card|crypto|cancel)"):
    def __init__(self, rid: int, action: str):
        if action == "cancel":
            button = discord.ui.Button(label="Cancel request", style=ButtonStyle.secondary, custom_id=f"prinreq:{rid}:cancel")
        elif action == "card":
            button = discord.ui.Button(label="Card", style=ButtonStyle.primary, emoji=PAYMENT_EMOJIS.get("card"),
                                       custom_id=f"prinreq:{rid}:card")
        else:
            m = PRIN_METHODS[action]
            button = discord.ui.Button(label=m["label"], style=m["style"], emoji=PAYMENT_EMOJIS.get(action, m["emoji"]),
                                       custom_id=f"prinreq:{rid}:{action}")
        super().__init__(button)
        self.rid, self.action = rid, action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["rid"]), match["action"])

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop()
        req = shop_mod.get_shop().db.get_request(self.rid)
        if req and req["status"] != sdb.REQ_OPEN:
            # In DMs/group DMs the bot can't edit this message on its own when the request
            # closes, so bring it up to date now that someone has clicked it.
            return await shop_mod.run_safely(interaction, _show_closed(interaction, req))
        coro = cancel_request(interaction, self.rid) if self.action == "cancel" else start_payment(interaction, self.rid, self.action)
        await shop_mod.run_safely(interaction, coro)


async def _show_closed(interaction: discord.Interaction, req: dict) -> None:
    await interaction.response.edit_message(embed=request_embed(req), view=None)
    await interaction.followup.send(f"This request is already **{req['status']}**.", ephemeral=True)


async def cancel_request(interaction: discord.Interaction, rid: int) -> None:
    shop_mod = _shop()
    if not shop_mod.is_admin(interaction.user.id):
        return await shop_mod._safe_respond(interaction, "Only staff can cancel a payment request.")
    shop = shop_mod.get_shop()
    await interaction.response.defer(ephemeral=True, thinking=True)
    async with _request_locks[rid], shop.critical():
        if shop.draining:
            return await interaction.followup.send(shop_mod.UPDATING_MESSAGE, ephemeral=True)
        req = shop.db.get_request(rid)
        if not req or req["status"] != sdb.REQ_OPEN:
            return await interaction.followup.send("That request is already closed.", ephemeral=True)
        for p in shop.db.payments_for_request(rid):
            if p["status"] in sdb.ACTIVE_PAYMENT_STATUSES and not await shop.can_retire_payment(p):
                return await interaction.followup.send(
                    "Request not cancelled. Check the card payment status before retrying.", ephemeral=True)
        if not shop.db.resolve_request(rid, sdb.REQ_CANCELLED):
            return await interaction.followup.send("That request is already closed.", ephemeral=True)
        for p in shop.db.payments_for_request(rid):
            shop.db.transition_payment(p["id"], [sdb.AWAITING, sdb.CHECKING], sdb.CANCELLED, resolved_at=time.time(),
                                       resolution_note="request cancelled by staff")
    await shop.update_request_message(shop.db.get_request(rid))
    await interaction.followup.send(f"Request #{rid} cancelled.", ephemeral=True)
    await shop.log(f"\U0001f6ab {interaction.user.mention} cancelled payment request #{rid}")


async def start_payment(interaction: discord.Interaction, rid: int, method: str) -> None:
    shop_mod = _shop()
    shop = shop_mod.get_shop()
    req = shop.db.get_request(rid)
    if not req:
        return await shop_mod._safe_respond(interaction, "Request not found.")
    if req["status"] != sdb.REQ_OPEN:
        return await shop_mod._safe_respond(interaction, f"This request is already **{req['status']}**.")
    if interaction.user.id != req["customer_id"]:
        return await shop_mod._safe_respond(interaction, f"Only <@{req['customer_id']}> can pay this request.")
    if shop.draining and method != "crypto":
        return await shop_mod._safe_respond(interaction, shop_mod.UPDATING_MESSAGE)
    if method == "crypto":
        embed = method_embed("crypto")
        embed.description = f"Amount: **{fmt(req['amount_cents'])}**. Message staff for a wallet address; they'll confirm by hand."
        return await interaction.response.send_message(embed=embed, ephemeral=True)

    s = shop.settings()
    if method == "card":
        card_min = int(s.get("card_min_cents") or 0)
        if not shop.stripe.configured:
            return await shop_mod._safe_respond(interaction, "Card payments aren't available right now.")
        if req["amount_cents"] < card_min:
            return await shop_mod._safe_respond(interaction, f"Card payments start at {fmt(card_min)}. Please pick another method.")

    await interaction.response.defer(ephemeral=True, thinking=True)
    async with _request_locks[rid], shop.critical():
        if shop.draining:
            return await interaction.followup.send(shop_mod.UPDATING_MESSAGE, ephemeral=True)
        req = shop.db.get_request(rid)
        if req["status"] != sdb.REQ_OPEN:
            return await interaction.followup.send(f"This request is already **{req['status']}**.", ephemeral=True)
        existing = [p for p in shop.db.payments_for_request(rid) if p["status"] in sdb.ACTIVE_PAYMENT_STATUSES]
        for p in existing:
            # Already said they paid (or under review): show that instead of a new code.
            if p["status"] != sdb.AWAITING or p["method"] == method:
                return await interaction.followup.send(embed=shop.payment_embed(p, note="ℹ️ You already have a payment in progress:"),
                                                       view=shop.payment_view(p), ephemeral=True)
        if len(shop.db.payments_for_request(rid)) >= MAX_PAYMENTS_PER_REQUEST:
            return await interaction.followup.send("Too many payment attempts on this request. Please contact staff.", ephemeral=True)
        for p in existing:  # switching method: retire the unused code
            if not await shop.can_retire_payment(p):
                return await interaction.followup.send(
                    "Method unchanged. Check your card payment status before paying again.", ephemeral=True)
            if shop.db.get_request(rid)["status"] != sdb.REQ_OPEN:
                return await interaction.followup.send("This request is already closed.", ephemeral=True)
            if not shop.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CANCELLED, resolved_at=time.time(),
                                              resolution_note="customer switched payment method"):
                return await interaction.followup.send("Payment changed. Please check its status.", ephemeral=True)

        now = time.time()
        window = int(s["payment_window_minutes"]) * 60
        amount = req["amount_cents"]
        handle = REQUEST_HANDLES[method]
        if method == "card":
            charge = card_charge_cents(amount, s["card_fee_percent"], s["card_fee_fixed_cents"])
            expires = now + max(window, 31 * 60)
            p = shop.db.create_payment(req["customer_id"], "card", amount, charge, expires,
                                       kind=sdb.KIND_DIRECT, handle=handle, request_id=rid)
            where = f"{interaction.guild_id}/{interaction.channel_id}" if interaction.guild_id else "@me"
            try:
                session = await shop.stripe.create_checkout(
                    amount_cents=charge, product_name=f"Payment {fmt(amount)}" + (f" - {req['note']}" if req.get("note") else ""),
                    reference=p["code"],
                    metadata={"payment_id": p["id"], "code": p["code"], "discord_user_id": req["customer_id"],
                              "request_id": rid, "kind": sdb.KIND_DIRECT},
                    success_url=f"https://discord.com/channels/{where}", expires_at=int(expires),
                )
            except StripeError as exc:
                shop.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CANCELLED, resolved_at=time.time(),
                                           resolution_note="Stripe checkout failed")
                await shop.alert_owner("stripe-fail", f"⚠️ **Payments:** Stripe checkout failed: `{exc}`", cooldown=1800)
                return await interaction.followup.send("Card payments aren't working right now. Please pick another method.",
                                                       ephemeral=True)
            shop.db.update_payment(p["id"], stripe_session_id=session["id"], stripe_url=session["url"])
        else:
            p = shop.db.create_payment(req["customer_id"], method, amount, amount, now + window,
                                       kind=sdb.KIND_DIRECT, handle=handle, request_id=rid)
    p = shop.db.get_payment(p["id"])
    await interaction.followup.send(embed=shop.payment_embed(p), view=shop.payment_view(p), ephemeral=True)
    await shop.log(f"\U0001f9fe Payment code `{p['code']}` for request #{rid}: <@{p['user_id']}> "
                   f"{fmt(p['charge_cents'])} via {shop.method_label(method, s)}")


def setup(bot: commands.Bot) -> None:
    bot.add_view(PrinPaymentsView())
    bot.add_dynamic_items(RequestButton)

    @bot.tree.command(name="prinpayments", description="Display Prin's payment methods, or request a specific amount")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        amount="Optional (staff): amount to request in USD, e.g. 25. The payment is then checked automatically",
        customer="Who is paying (required with amount)",
        note="Optional: what the payment is for (shown to the customer)",
    )
    async def prinpayments(interaction: discord.Interaction, amount: Optional[str] = None,
                           customer: Optional[discord.User] = None, note: Optional[str] = None):
        if amount is None:
            if customer is not None or note is not None:
                return await interaction.response.send_message("`customer` and `note` only work together with `amount`.",
                                                               ephemeral=True)
            embed = discord.Embed(
                title="Prin's Payments",
                description="Select which payment method you would like to use!",
                color=0x9932CC,
            )
            return await interaction.response.send_message(embed=embed, view=PrinPaymentsView())

        shop_mod = _shop()
        if not shop_mod.is_admin(interaction.user.id):
            return await interaction.response.send_message("Only staff can request a specific amount.", ephemeral=True)
        cents = parse_money(amount)
        if cents is None or cents < REQUEST_MIN_CENTS:
            return await interaction.response.send_message(
                f"Enter an amount of at least {fmt(REQUEST_MIN_CENTS)}, e.g. `25` or `12.50`.", ephemeral=True)
        if customer is None:
            return await interaction.response.send_message("Pick the `customer` who is paying.", ephemeral=True)
        if customer.bot:
            return await interaction.response.send_message("The customer can't be a bot.", ephemeral=True)
        shop = shop_mod.get_shop()
        req = shop.db.create_request(customer.id, cents, interaction.user.id, (note or "").strip()[:200] or None)
        await interaction.response.send_message(
            content=customer.mention, embed=request_embed(req), view=request_view(req),
            allowed_mentions=discord.AllowedMentions(users=[customer], roles=False, everyone=False),
        )
        msg = await interaction.original_response()
        shop.db.set_request_message(req["id"], msg.channel.id, msg.id)
        await shop.log(f"\U0001f4b3 {interaction.user.mention} requested {fmt(cents)} from <@{customer.id}> "
                       f"(request #{req['id']}){': ' + note if note else ''}")

    logger.info("Registered /prinpayments")
