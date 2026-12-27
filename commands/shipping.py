"""Shipping labels panel & customer wallet checkout (channel stays private until opened)."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from dataclasses import dataclass, field

import discord
from discord import app_commands
from discord.ext import commands

from config import SHIPAWAY_API_BASE, SHIPAWAY_API_KEY, SHOP_ADMIN_IDS
from utils import shop_db as sdb
from utils.address_parser import parse_address
from utils.shipaway_client import CARRIERS, ShipAwayClient, ShipAwayError
from utils.shop_utils import fmt

logger = logging.getLogger("zrbot.shipping")

KV_PANEL = "shipping_panel"
KV_HISTORY = "shipping_history"
KV_PRICING = "shipping_pricing"
DEFAULT_PRIORITY_MARKUP_CENTS = 400
DEFAULT_OTHER_MARKUP_CENTS = 300

_PHONE_RE = re.compile(r"(\d[\d\-\.\s\(\)]{8,}\d)")
_CA_LAST_LINE_RE = re.compile(r"^(.+?)[,\s]+([A-Za-z]{2})\s+([A-Za-z]\d[A-Za-z]\s?\d[A-Za-z]\d)$")

_client: ShipAwayClient | None = None
_bot: commands.Bot | None = None
_user_locks: dict[int, asyncio.Lock] = {}


def _is_admin(user_id: int) -> bool:
    return user_id in SHOP_ADMIN_IDS


def _digits(s: str) -> str:
    return re.sub(r"\D+", "", s or "")[:15]


def customer_price_cents(service_speed: str, cost_cents: int, *, pricing: dict | None = None) -> int:
    """Customer price = provider cost + $4 markup for Priority, $3 markup for everything else."""
    cfg = pricing or {}
    pri = int(cfg.get("priority_markup_cents", DEFAULT_PRIORITY_MARKUP_CENTS))
    other = int(cfg.get("default_markup_cents", DEFAULT_OTHER_MARKUP_CENTS))
    markup = pri if "priority" in (service_speed or "").lower() else other
    return max(int(cost_cents) + markup, 1)


def parse_shipping_address(raw: str, *, country: str = "US") -> dict:
    """Parse a multi-line address for shipping labels ({name, company, address1, address2, city, state, postal_code, phone})."""
    text = (raw or "").strip()
    if not text:
        return {"error": "Address is empty."}
    phone = ""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if lines:
        pm = _PHONE_RE.fullmatch(lines[-1])
        if pm:
            phone = _digits(pm.group(1))
            lines.pop()
    body = "\n".join(lines)

    if str(country).upper() == "CA":
        if len(lines) < 3:
            return {"error": "Use: Name / Street / City, PR A1A 1A1 (optional phone on last line)."}
        m = _CA_LAST_LINE_RE.match(lines[-1])
        if not m:
            return {"error": "Couldn't read Canadian city/province/postal code (example: Toronto, ON M5V 2T6)."}
        return {
            "name": lines[0],
            "company": "",
            "address1": lines[1],
            "address2": lines[2] if len(lines) >= 4 else "",
            "city": m.group(1).strip(" ,"),
            "state": m.group(2).upper(),
            "postal_code": re.sub(r"\s+", " ", m.group(3).upper()).strip(),
            "phone": phone or "4165550100",
        }

    if not phone and lines:
        m = re.search(r"[, ]\s*(\(?\d{3}\)?[\-\.\s]\d{3}[\-\.\s]\d{4})\s*$", lines[-1])
        if m:
            phone = _digits(m.group(1))
    parsed = parse_address(body)
    if parsed.get("error"):
        return {"error": parsed["error"]}
    if not parsed.get("name"):
        return {"error": "Include the sender/recipient name on the first line."}
    if not parsed.get("street") or not parsed.get("city") or not parsed.get("state") or not parsed.get("zip"):
        return {"error": "Include street, city, state, and ZIP code."}
    return {
        "name": parsed["name"],
        "company": "",
        "address1": parsed["street"],
        "address2": parsed.get("street2") or "",
        "city": parsed["city"],
        "state": parsed["state"],
        "postal_code": parsed["zip"],
        "phone": phone or "3125550100",
    }


def _fmt_addr(a: dict) -> str:
    line2 = f"\n{a['address2']}" if a.get("address2") else ""
    ph = f"\n📞 {a['phone']}" if a.get("phone") else ""
    return f"{a['name']}\n{a['address1']}{line2}\n{a['city']}, {a['state']} {a['postal_code']}{ph}"


@dataclass
class LabelDraft:
    user_id: int
    service: dict
    price_cents: int
    sender: dict = field(default_factory=dict)
    recipient: dict = field(default_factory=dict)
    package: dict = field(default_factory=dict)


def _get_shop():
    from commands import shop as shop_mod
    return shop_mod._shop


def _get_db():
    shop = _get_shop()
    return shop.db if shop is not None else None


def _get_pricing() -> dict:
    db = _get_db()
    if db is not None:
        cfg = db.kv_get(KV_PRICING)
        if isinstance(cfg, dict):
            return cfg
    return {
        "priority_markup_cents": DEFAULT_PRIORITY_MARKUP_CENTS,
        "default_markup_cents": DEFAULT_OTHER_MARKUP_CENTS,
    }


def _get_client() -> ShipAwayClient:
    global _client
    if _client is None:
        _client = ShipAwayClient(SHIPAWAY_API_KEY, SHIPAWAY_API_BASE)
    return _client


def _panel_embed() -> discord.Embed:
    e = discord.Embed(
        title="\U0001f4e6 Shipping Labels",
        description="Create discounted shipping labels directly with your shop wallet.",
        color=0x3498DB,
    )
    e.add_field(
        name="How it works",
        value=(
            "**1.** Press **Top Up** to load your shop wallet\n"
            "**2.** Press **Create Label**, pick a carrier/service, and enter addresses + dims/weight\n"
            "**3.** Review your exact price and press **Confirm** — your tracking # & PDF arrive instantly"
        ),
        inline=False,
    )
    e.set_footer(text="Nothing is charged until you press Confirm. Failed labels auto-refund to your wallet.")
    return e


def _panel_view() -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(PanelCreateButton())
    v.add_item(PanelPricesButton())
    v.add_item(discord.ui.Button(label="Top Up", emoji="\u2795", style=discord.ButtonStyle.secondary,
                                 custom_id="shop:dash:topup"))
    v.add_item(discord.ui.Button(label="Wallet", emoji="\U0001f45b", style=discord.ButtonStyle.secondary,
                                 custom_id="shop:dash:wallet"))
    v.add_item(PanelBalanceButton())
    return v


def _priced_services(services: list[dict]) -> list[dict]:
    pricing = _get_pricing()
    return [
        {**s, "customer_price_cents": customer_price_cents(s["service_speed"], s["price_cents"], pricing=pricing)}
        for s in services
    ]


class PanelCreateButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ship:panel:create"):
    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Create Label", emoji="\U0001f4e6", style=discord.ButtonStyle.success,
            custom_id="ship:panel:create",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        shop = _get_shop()
        if shop is not None and not shop.settings().get("shop_open", True):
            return await interaction.response.send_message("The shop is temporarily closed. Please try again later.", ephemeral=True)
        client = _get_client()
        if not client.configured:
            return await interaction.response.send_message("Shipping labels are temporarily unavailable.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        services = _priced_services(await client.all_services())
        if not services:
            return await interaction.edit_original_response(content="No shipping services are available right now.")
        e = discord.Embed(
            title="\U0001f4e6 Choose a shipping service",
            description="Select the carrier & speed for your label:",
            color=0x3498DB,
        )
        view = discord.ui.View(timeout=300)
        view.add_item(ServiceSelect(interaction.user.id, services))
        await interaction.edit_original_response(embed=e, view=view)


class PanelPricesButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ship:panel:prices"):
    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Prices", emoji="\U0001f4b2", style=discord.ButtonStyle.secondary,
            custom_id="ship:panel:prices",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        services = _priced_services(await _get_client().all_services())
        if not services:
            return await interaction.edit_original_response(content="No shipping services are available right now.")
        lines = [
            f"{CARRIERS[s['carrier']]['emoji']} **{s['service_speed']}** ({s['country']}) — "
            f"**{fmt(s['customer_price_cents'])}** · max {s['max_weight']} lbs"
            for s in services
        ]
        e = discord.Embed(title="\U0001f4b2 Shipping Label Prices", description="\n".join(lines), color=0x3498DB)
        await interaction.edit_original_response(embed=e)


class PanelBalanceButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ship:panel:balance"):
    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Admin Balance", emoji="\U0001f512", style=discord.ButtonStyle.secondary,
            custom_id="ship:panel:balance",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        if not _is_admin(interaction.user.id):
            return await interaction.response.send_message("Admin only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            info = await _get_client().user_info()
        except ShipAwayError as exc:
            return await interaction.edit_original_response(content=f"\u274c {exc.message}")
        e = discord.Embed(title="\U0001f512 Provider Label Balance", color=0x57F287)
        e.add_field(name="Account", value=f"`{info['username']}`", inline=True)
        e.add_field(name="Balance", value=f"**${info['balance']:.2f}**", inline=True)
        e.add_field(name="Total labels", value=str(info["total_orders"]), inline=True)
        await interaction.edit_original_response(embed=e)


class ServiceSelect(discord.ui.Select):
    def __init__(self, user_id: int, services: list[dict]):
        self.user_id = user_id
        self.services = services[:25]
        opts = [
            discord.SelectOption(
                label=f"{s['service_speed']} ({s['country']})"[:100],
                value=str(i),
                description=f"{fmt(s['customer_price_cents'])} · max {s['max_weight']} lbs",
                emoji=CARRIERS[s["carrier"]]["emoji"],
            )
            for i, s in enumerate(self.services)
        ]
        super().__init__(placeholder="Pick a carrier & speed…", options=opts, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("Not your session.", ephemeral=True)
        svc = self.services[int(self.values[0])]
        draft = LabelDraft(user_id=interaction.user.id, service=svc, price_cents=svc["customer_price_cents"])
        await interaction.response.send_modal(AddressModal(draft))


class AddressModal(discord.ui.Modal, title="Sender & Recipient Addresses"):
    sender_box = discord.ui.TextInput(
        label="Sender (Name, Street, City ST ZIP, Phone)",
        style=discord.TextStyle.paragraph,
        placeholder="Jane Doe\n2814 Starview Ave\nChicago, IL 60601\n3125550123",
        max_length=400,
    )
    recipient_box = discord.ui.TextInput(
        label="Recipient (Name, Street, City ST ZIP, Phone)",
        style=discord.TextStyle.paragraph,
        placeholder="John Smith\n6381 Hollywood Blvd STE 601\nLos Angeles, CA 90028\n2135550123",
        max_length=400,
    )
    dims_box = discord.ui.TextInput(
        label="Length x Width x Height (in), Weight (lbs)",
        placeholder="12x10x6, 3",
        max_length=60,
    )
    desc_box = discord.ui.TextInput(
        label="Description (optional)",
        placeholder="Clothing",
        required=False,
        max_length=60,
    )
    ref_box = discord.ui.TextInput(
        label="Reference (optional)",
        placeholder="ORDER-1234",
        required=False,
        max_length=30,
    )

    def __init__(self, draft: LabelDraft):
        super().__init__()
        self.draft = draft

    async def on_submit(self, interaction: discord.Interaction):
        country = self.draft.service["country"]
        sender = parse_shipping_address(self.sender_box.value, country=country)
        if sender.get("error"):
            return await interaction.response.send_message(f"\u274c **Sender:** {sender['error']}", ephemeral=True)
        recipient = parse_shipping_address(self.recipient_box.value, country=country)
        if recipient.get("error"):
            return await interaction.response.send_message(f"\u274c **Recipient:** {recipient['error']}", ephemeral=True)
        m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*[xX×,]\s*(\d+(?:\.\d+)?)\s*[xX×,]\s*(\d+(?:\.\d+)?)\s*[, ]\s*(\d+(?:\.\d+)?)\s*$",
                     self.dims_box.value)
        if not m:
            return await interaction.response.send_message(
                "\u274c Enter dimensions and weight like `12x10x6, 3` (in, lbs).", ephemeral=True
            )
        length, width, height, weight = (float(x) for x in m.groups())
        max_wt = self.draft.service["max_weight"]
        if weight <= 0 or weight > max_wt:
            return await interaction.response.send_message(
                f"\u274c Weight must be between 0 and {max_wt} lbs for {self.draft.service['service_speed']}.",
                ephemeral=True,
            )
        self.draft.sender = sender
        self.draft.recipient = recipient
        self.draft.package = {
            "length": length,
            "width": width,
            "height": height,
            "weight": weight,
            "description": self.desc_box.value.strip() or "Merchandise",
            "references": [self.ref_box.value.strip()] if self.ref_box.value.strip() else [],
        }

        db = _get_db()
        balance = db.get_balance(interaction.user.id) if db is not None else 0
        price = self.draft.price_cents

        e = discord.Embed(title="\U0001f9fe Review Shipping Label", color=0xFEE75C if balance >= price else 0xED4245)
        e.add_field(
            name="Service",
            value=f"{CARRIERS[self.draft.service['carrier']]['emoji']} **{self.draft.service['service_speed']}** ({country})",
            inline=False,
        )
        e.add_field(name="From", value=_fmt_addr(sender), inline=True)
        e.add_field(name="To", value=_fmt_addr(recipient), inline=True)
        e.add_field(
            name="Package",
            value=f"{length:g}×{width:g}×{height:g} in · **{weight:g} lbs**\n{self.draft.package['description']}"
                  + (f"\nRef: `{self.draft.package['references'][0]}`" if self.draft.package["references"] else ""),
            inline=False,
        )
        e.add_field(name="Your price", value=f"**{fmt(price)}**", inline=True)
        e.add_field(name="Wallet", value=fmt(balance), inline=True)
        if balance >= price:
            e.add_field(name="After purchase", value=fmt(balance - price), inline=True)
        else:
            e.add_field(name="You need", value=f"**{fmt(price - balance)}** more", inline=True)
        if self.draft.service["carrier"] == "fedex":
            e.add_field(
                name="\u26a0\ufe0f Notice",
                value="FedEx labels must be used the **same day** and cannot be cancelled or refunded.",
                inline=False,
            )
        e.set_footer(text="Nothing is charged until you press Confirm. Failed labels auto-refund to your wallet.")
        await interaction.response.send_message(
            embed=e, view=ConfirmLabelView(self.draft, can_afford=balance >= price, shortfall=max(price - balance, 0)),
            ephemeral=True,
        )


class ConfirmLabelView(discord.ui.View):
    def __init__(self, draft: LabelDraft, *, can_afford: bool = True, shortfall: int = 0):
        super().__init__(timeout=300)
        self.draft = draft
        self._busy = False
        if can_afford:
            btn = discord.ui.Button(
                label=f"Confirm & Pay {fmt(draft.price_cents)}",
                style=discord.ButtonStyle.success,
                emoji="\u2705",
            )
            btn.callback = self._confirm
            self.add_item(btn)
        else:
            shop = _get_shop()
            if shop is not None:
                from commands import shop as shop_mod
                s = shop.settings()
                topup = max(shortfall, s.get("topup_min_cents", 100))
                if topup <= s.get("topup_max_cents", 50000):
                    self.add_item(shop_mod.TopUpForOrderButton(topup, {}))
                else:
                    self.add_item(discord.ui.Button(label="Top Up", emoji="\u2795",
                                                    style=discord.ButtonStyle.primary,
                                                    custom_id="shop:dash:topup"))
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def _confirm(self, interaction: discord.Interaction):
        if interaction.user.id != self.draft.user_id or self._busy:
            return await interaction.response.send_message("Already processing.", ephemeral=True)
        shop = _get_shop()
        if shop is None:
            return await interaction.response.send_message("Shop is unavailable. You have **not** been charged.", ephemeral=True)
        lock = _user_locks.setdefault(interaction.user.id, asyncio.Lock())
        if lock.locked():
            return await interaction.response.send_message("You already have a label in progress.", ephemeral=True)

        self._busy = True
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(content="\u23f3 Checking availability & generating label…", view=self)

        svc = self.draft.service
        cost_cents = int(svc["price_cents"])
        price_cents = int(self.draft.price_cents)

        async with lock:
            # Verify provider balance before debiting the customer's wallet.
            try:
                info = await _get_client().user_info()
            except ShipAwayError:
                self._busy = False
                return await interaction.edit_original_response(
                    content="\u274c Shipping labels are temporarily unavailable. You have **not** been charged.",
                    view=None,
                )
            if round(info["balance"] * 100) < cost_cents:
                await shop.alert_owner(
                    "shipping-low",
                    f"\U0001f6a8 **Shipping Labels:** provider balance is **${info['balance']:.2f}**, "
                    f"but a customer tried to buy **{svc['service_speed']}** (cost {fmt(cost_cents)}). Top up soon.",
                    cooldown=900,
                )
                return await interaction.edit_original_response(
                    content="\u274c Shipping labels are temporarily unavailable. You have **not** been charged.",
                    view=None,
                )

            # Atomically debit customer wallet before calling create_label.
            order = shop.db.create_order_and_charge(
                interaction.user.id, "shipping", svc["service_speed"], 1, price_cents,
                provider="shipping",
            )
            if order is None:
                bal = shop.db.get_balance(interaction.user.id)
                return await interaction.edit_original_response(
                    content=f"\u274c Not enough funds (your wallet has **{fmt(bal)}**, this costs **{fmt(price_cents)}**). "
                            "You have **not** been charged.",
                    view=None,
                )

            try:
                res = await _get_client().create_label(
                    svc["carrier"], svc["service_speed"],
                    self.draft.sender, self.draft.recipient, self.draft.package,
                    country=svc["country"],
                )
            except ShipAwayError as exc:
                shop.db.finish_order(
                    order["id"], status=sdb.ORDER_FAILED, delivered_qty=0, items=[],
                    track_ids=[], cost_cents=0, refund_cents=price_cents, error=exc.message,
                )
                await shop.alert_owner(
                    f"shipping-fail:{order['id']}",
                    f"\u26a0\ufe0f **Shipping Label order #{order['id']} failed** ({svc['service_speed']}): "
                    f"`{exc.message}`. Refunded {fmt(price_cents)} to <@{interaction.user.id}>.",
                    cooldown=0,
                )
                return await interaction.edit_original_response(
                    content="\u274c Couldn't generate that label. Check your addresses and try again.\n"
                            f"You were **not** charged (refunded **{fmt(price_cents)}** to your wallet).",
                    view=None,
                )

            tracking = res["tracking"] or "label"
            fname = f"label-{re.sub(r'[^A-Za-z0-9_-]', '', tracking)[:40]}.pdf"
            item = {"tracking": tracking, "service_speed": svc["service_speed"], "carrier": svc["carrier"]}
            shop.db.finish_order(
                order["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[item],
                track_ids=[tracking], cost_cents=cost_cents,
            )
            shop.spawn(shop.award_order_rewards(order["id"]))

            hist = shop.db.kv_get(KV_HISTORY) or []
            hist.append({
                "ts": time.time(),
                "user_id": interaction.user.id,
                "order_id": order["id"],
                "carrier": svc["carrier"],
                "service_speed": svc["service_speed"],
                "price_cents": price_cents,
                "cost_cents": cost_cents,
                "tracking": tracking,
                "provider_order_id": res["order_id"],
            })
            shop.db.kv_set(KV_HISTORY, hist[-500:])
            await shop.log(
                f"\U0001f4e6 Order #{order['id']}: <@{interaction.user.id}> 1× {svc['service_speed']} "
                f"for {fmt(price_cents)} (delivered) · cost {fmt(cost_cents)} · profit {fmt(price_cents - cost_cents)}"
            )

            bal_after = shop.db.get_balance(interaction.user.id)
            done_embed = discord.Embed(title=f"\u2705 Shipping Label Ready — Order #{order['id']}", color=0x57F287)
            done_embed.add_field(name="Service", value=svc["service_speed"], inline=True)
            done_embed.add_field(name="Paid", value=fmt(price_cents), inline=True)
            done_embed.add_field(name="Wallet", value=fmt(bal_after), inline=True)
            done_embed.add_field(name="Tracking #", value=f"`{tracking}`", inline=False)
            pdf_file = discord.File(io.BytesIO(res["pdf_bytes"]), filename=fname)
            await interaction.edit_original_response(content=None, embed=done_embed, view=None)
            await interaction.followup.send(file=pdf_file, ephemeral=True)
            try:
                dm_file = discord.File(io.BytesIO(res["pdf_bytes"]), filename=fname)
                await interaction.user.send(embed=done_embed, file=dm_file)
            except discord.HTTPException:
                pass

    async def _cancel(self, interaction: discord.Interaction):
        if interaction.user.id != self.draft.user_id:
            return
        await interaction.response.edit_message(content="Cancelled — nothing was charged.", embed=None, view=None)


def setup(bot: commands.Bot) -> None:
    global _bot
    _bot = bot
    bot.add_dynamic_items(PanelCreateButton, PanelPricesButton, PanelBalanceButton)

    group = app_commands.Group(
        name="labels",
        description="Shipping label tools (admin only)",
        default_permissions=discord.Permissions(administrator=True),
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True),
    )

    @group.command(name="setup", description="Create a private #shipping-labels channel")
    async def setup_cmd(interaction: discord.Interaction):
        if not _is_admin(interaction.user.id):
            return await interaction.response.send_message("Admin only.", ephemeral=True)
        if not interaction.guild:
            return await interaction.response.send_message("Run this in your server.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        overwrites = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, embed_links=True, attach_files=True, manage_channels=True
            ),
        }
        for uid in SHOP_ADMIN_IDS:
            member = interaction.guild.get_member(uid)
            if member:
                overwrites[member] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True
                )
        ch = await interaction.guild.create_text_channel(
            name="\U0001f4e6・shipping-labels",
            overwrites=overwrites,
            reason="Private shipping labels channel",
        )
        msg = await ch.send(embed=_panel_embed(), view=_panel_view())
        db = _get_db()
        if db is not None:
            db.kv_set(KV_PANEL, {"channel_id": ch.id, "message_id": msg.id, "public": False})
        await interaction.edit_original_response(content=f"\u2705 Created private channel {ch.mention}")

    @group.command(name="balance", description="Check provider label balance")
    async def balance_cmd(interaction: discord.Interaction):
        if not _is_admin(interaction.user.id):
            return await interaction.response.send_message("Admin only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            info = await _get_client().user_info()
        except ShipAwayError as exc:
            return await interaction.edit_original_response(content=f"\u274c {exc.message}")
        await interaction.edit_original_response(
            content=f"**Account:** `{info['username']}` · **Balance:** **${info['balance']:.2f}** · **Total labels:** {info['total_orders']}"
        )

    @group.command(name="topup", description="Create a crypto top-up invoice for shipping labels (min $15)")
    @app_commands.describe(amount="Dollar amount to top up (minimum $15)")
    async def topup_cmd(interaction: discord.Interaction, amount: float):
        if not _is_admin(interaction.user.id):
            return await interaction.response.send_message("Admin only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            url = await _get_client().topup(amount)
        except ShipAwayError as exc:
            return await interaction.edit_original_response(content=f"\u274c {exc.message}")
        await interaction.edit_original_response(content=f"**Crypto invoice (${amount:.2f}):** {url}")

    bot.tree.add_command(group)
    logger.info("Registered /labels (shipping labels)")
