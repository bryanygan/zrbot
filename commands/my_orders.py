"""Customer order history & live tracking dashboard (/myorders).

Shows active and recent orders with pagination, honest status stages (only what the
bot/supplier actually recorded), receipts, Google/Apple Maps directions, reorder,
lightweight problem reporting, and restart-proof refresh buttons.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from config import SUPPORT_TICKET_URL
from utils import shop_db as sdb
from utils.order_helpers import maps_urls, order_meta_from_order, order_stages
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.myorders")

ORDERS_PER_PAGE = 8

STATUS_BADGES = {
    sdb.ORDER_PROCESSING: "\U0001f7e1 Processing",
    sdb.ORDER_DELIVERED: "\u2705 Delivered",
    sdb.ORDER_PARTIAL: "\U0001f7e0 Partial",
    sdb.ORDER_FAILED: "\u274c Failed",
    sdb.ORDER_REFUNDED: "\u21a9\ufe0f Refunded",
    sdb.ORDER_HELD: "\u23f8\ufe0f Checking",
}


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def _load_db_meta(shop: "Shop", order: dict) -> dict:
    provider = shop.db.order_provider(order)
    if provider == "woolix":
        return shop.db.kv_get(f"woolix_meta:{order['id']}") or {}
    if provider == "nova":
        return shop.db.kv_get(f"nova_meta:{order['id']}") or {}
    return {}


def order_list_embed(shop: "Shop", user_id: int, page: int = 0) -> tuple[discord.Embed, list[dict], int]:
    """Build the paginated /myorders embed. Returns (embed, page_orders, total_pages)."""
    shop_mod = _shop_mod()
    s = shop.settings()
    total = shop.db.count_orders_for_user(user_id)
    pages = max(1, math.ceil(total / ORDERS_PER_PAGE))
    page = max(0, min(page, pages - 1))

    active = shop.db.orders_for_user(user_id, limit=5, active_only=True) if page == 0 else []
    orders = shop.db.orders_for_user(user_id, limit=ORDERS_PER_PAGE, offset=page * ORDERS_PER_PAGE)

    e = discord.Embed(title="\U0001f4e6 My Orders", color=shop_mod.COLOR_INFO)
    if total == 0:
        e.description = "You haven't placed any orders yet.\nPress **Shop** to browse available items!"
        return e, [], pages

    if active:
        a_lines = []
        for o in active:
            svc, off = shop.offer_info(s, o["service"], o["offer"])
            name = (svc or {}).get("name", o["service"])
            emoji = (svc or {}).get("emoji", "")
            badge = STATUS_BADGES.get(o["status"], o["status"])
            a_lines.append(f"{emoji} **{name}** · `#{o['id']}` · {badge} · {fmt(o['total_cents'])}".strip())
        e.add_field(name="Active orders", value="\n".join(a_lines)[:1024], inline=False)

    lines = []
    for o in orders:
        svc, off = shop.offer_info(s, o["service"], o["offer"])
        name = (svc or {}).get("name", o["service"])
        emoji = (svc or {}).get("emoji", "")
        badge = STATUS_BADGES.get(o["status"], o["status"])
        net = o["total_cents"] - o["refunded_cents"]
        lines.append(
            f"{badge} · {emoji} **{name}** `#{o['id']}` · {fmt(net)} · {shop_mod.ts(o['created_at'])}".replace("  ", " ")
        )
    e.add_field(name=f"Orders (page {page + 1}/{pages})", value="\n".join(lines)[:1024], inline=False)
    e.set_footer(text=f"{total} total order(s) · Select an order below for status, receipt, and directions.")
    return e, orders, pages


def order_detail_embed(shop: "Shop", order: dict) -> tuple[discord.Embed, dict]:
    """Build a detailed live-tracking embed for one order. Returns (embed, meta)."""
    shop_mod = _shop_mod()
    s = shop.settings()
    svc, off = shop.offer_info(s, order["service"], order["offer"])
    provider = shop.db.order_provider(order)
    name = (svc or {}).get("name", order["service"])
    emoji = (svc or {}).get("emoji", "")
    badge = STATUS_BADGES.get(order["status"], order["status"])
    meta = order_meta_from_order(order, _load_db_meta(shop, order))

    color = {
        sdb.ORDER_DELIVERED: shop_mod.COLOR_OK,
        sdb.ORDER_FAILED: shop_mod.COLOR_ERR,
        sdb.ORDER_REFUNDED: shop_mod.COLOR_INFO,
        sdb.ORDER_PROCESSING: shop_mod.COLOR_WARN,
        sdb.ORDER_HELD: shop_mod.COLOR_WARN,
    }.get(order["status"], shop_mod.COLOR_INFO)

    e = discord.Embed(title=f"{emoji} {name} — Order #{order['id']}".strip(), color=color)
    stages = order_stages(order, provider)
    e.description = "\n".join(f"{icon} {label}" for icon, label in stages)

    if meta["item_summary"]:
        e.add_field(name="Items", value=meta["item_summary"][:1024], inline=False)
    elif off:
        e.add_field(name="Item", value=f"{order['qty']}× {off.get('label', order['offer'])}", inline=True)

    if meta["store"]:
        e.add_field(name="Location", value=meta["store"][:1024], inline=False)
    if meta["deliver_to"]:
        e.add_field(name="\U0001f697 Deliver to", value=meta["deliver_to"][:1024], inline=False)
    if meta["reference"]:
        e.add_field(name="Pickup / Order #", value=f"`{meta['reference']}`", inline=True)
    if meta["pickup_name"]:
        e.add_field(name="Name on order", value=meta["pickup_name"], inline=True)
    if meta["ready"]:
        e.add_field(name="Ready", value=meta["ready"], inline=True)

    net = order["total_cents"] - order["refunded_cents"]
    pay_text = fmt(net)
    if order["refunded_cents"] > 0:
        pay_text += f" (refunded {fmt(order['refunded_cents'])})"
    e.add_field(name="Amount paid", value=pay_text, inline=True)
    if int(order.get("discount_cents") or 0) > 0:
        e.add_field(name="Discount", value=f"-{fmt(order['discount_cents'])}", inline=True)
    if int(order.get("cashback_cents") or 0) > 0:
        e.add_field(name="Cashback earned", value=f"+{fmt(order['cashback_cents'])}", inline=True)
    e.add_field(name="Status", value=badge, inline=True)
    e.add_field(name="Placed", value=shop_mod.ts(order["created_at"], "f"), inline=True)
    e.add_field(name="Last updated", value=shop_mod.ts(order["updated_at"], "R"), inline=True)
    if order["status"] == sdb.ORDER_HELD:
        e.add_field(name="Important", value="Staff are checking this order. Please don't reorder yet.", inline=False)
    elif order["status"] == sdb.ORDER_FAILED and order.get("error"):
        e.add_field(name="Note", value=str(order["error"])[:300], inline=False)
    return e, meta


def order_detail_view(shop: "Shop", order: dict, meta: dict, *, from_dm: bool = False) -> discord.ui.View:
    shop_mod = _shop_mod()
    view = shop_mod.ShopView(timeout=None if from_dm else shop_mod.VIEW_TIMEOUT)
    view.add_item(OrderRefreshButton(order["id"]))
    if order["delivered_qty"] > 0:
        view.add_item(OrderResendButton(order["id"]))
    if meta.get("track_url"):
        view.add_item(discord.ui.Button(label="Track Order", url=meta["track_url"], emoji="\U0001f4cd"))
    g_url, a_url = maps_urls(meta.get("store"))
    if g_url and not meta.get("is_delivery"):
        view.add_item(discord.ui.Button(label="Google Maps", url=g_url, emoji="\U0001f5fa\ufe0f"))
        if a_url:
            view.add_item(discord.ui.Button(label="Apple Maps", url=a_url))
    if not from_dm:
        s = shop.settings()
        svc = s["services"].get(order["service"])
        if svc and svc.get("enabled") and shop.service_ready(order["service"], svc):
            view.add_item(ReorderButton(order["service"]))
        view.add_item(ReportProblemButton(order["id"]))
        view.add_item(OrdersBackButton())
    else:
        view.add_item(ReportProblemButton(order["id"]))
    return view


def receipt_tracking_view(order: dict, store: str = "", track_url: str | None = None,
                          *, include_checkin: bool = False) -> discord.ui.View:
    """Persistent buttons attached to delivered order DMs (survive restarts)."""
    view = discord.ui.View(timeout=None)
    if include_checkin and order["service"] == "cfa":
        from commands.woolix_shop import CheckInButton
        view.add_item(CheckInButton(order["id"]))
    view.add_item(OrderRefreshButton(order["id"]))
    if track_url and track_url.startswith("https://"):
        view.add_item(discord.ui.Button(label="Track Order", url=track_url, emoji="\U0001f4cd"))
    g_url, a_url = maps_urls(store)
    if g_url:
        view.add_item(discord.ui.Button(label="Directions", url=g_url, emoji="\U0001f5fa\ufe0f"))
        if a_url:
            view.add_item(discord.ui.Button(label="Apple Maps", url=a_url))
    view.add_item(ReportProblemButton(order["id"]))
    return view


async def show_my_orders(shop: "Shop", interaction: discord.Interaction, *, edit: bool = False, page: int = 0) -> None:
    shop_mod = _shop_mod()
    embed, orders, pages = order_list_embed(shop, interaction.user.id, page=page)
    view = shop_mod.ShopView()
    if orders:
        view.add_item(OrderPicker(orders, shop))
    if pages > 1:
        view.add_item(OrdersPageButton(page - 1, "Previous", disabled=page <= 0))
        view.add_item(OrdersPageButton(page + 1, "Next", disabled=page >= pages - 1))
    view.add_item(OrdersPageButton(page, "Refresh", emoji="\U0001f504"))
    view.add_item(shop_mod.NavButton("Shop", "shop", emoji="\U0001f6d2"))
    view.add_item(shop_mod.NavButton("Wallet", "wallet", emoji="\U0001f45b"))
    await shop._show(interaction, edit=edit, embed=embed, view=view)


async def show_order_detail(shop: "Shop", interaction: discord.Interaction, order_id: int,
                            *, edit: bool = False) -> None:
    order = shop.db.get_order(order_id)
    shop_mod = _shop_mod()
    if not order or (order["user_id"] != interaction.user.id and not shop_mod.is_admin(interaction.user.id)):
        return await shop_mod._safe_respond(interaction, "Order not found.")
    embed, meta = order_detail_embed(shop, order)
    view = order_detail_view(shop, order, meta, from_dm=False)
    await shop._show(interaction, edit=edit, embed=embed, view=view)


# ── Views & dynamic (restart-proof) items ───────────────────────────────────


class OrderPicker(discord.ui.Select):
    def __init__(self, orders: list[dict], shop: "Shop"):
        s = shop.settings()
        options = []
        for o in orders[:25]:
            svc, off = shop.offer_info(s, o["service"], o["offer"])
            name = (svc or {}).get("name", o["service"])
            net = o["total_cents"] - o["refunded_cents"]
            options.append(discord.SelectOption(
                label=f"#{o['id']} · {name}"[:100],
                value=str(o["id"]),
                description=f"{o['status']} · {fmt(net)}"[:100],
                emoji=(svc or {}).get("emoji") or None,
            ))
        super().__init__(placeholder="Select an order to view / track…", options=options)

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(
            interaction, show_order_detail(shop_mod.get_shop(), interaction, int(self.values[0]), edit=True)
        )


class OrdersPageButton(discord.ui.Button):
    def __init__(self, target_page: int, label: str, *, emoji: str | None = None, disabled: bool = False):
        super().__init__(label=label, emoji=emoji, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.target_page = target_page

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(
            interaction, show_my_orders(shop_mod.get_shop(), interaction, edit=True, page=max(0, self.target_page))
        )


class OrdersBackButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="My Orders", emoji="\U0001f4e6", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, show_my_orders(shop_mod.get_shop(), interaction, edit=True))


class ReorderButton(discord.ui.Button):
    def __init__(self, service_key: str):
        super().__init__(label="Reorder", emoji="\U0001f501", style=discord.ButtonStyle.primary)
        self.service_key = service_key

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, shop_mod.get_shop().start_service(interaction, self.service_key))


class OrderRefreshButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r"shop:order:refresh:(?P<oid>\d{1,12})"):
    def __init__(self, order_id: int):
        super().__init__(discord.ui.Button(
            label="Refresh Status", emoji="\U0001f504", style=discord.ButtonStyle.secondary,
            custom_id=f"shop:order:refresh:{order_id}",
        ))
        self.order_id = order_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        shop = shop_mod.get_shop()
        order = shop.db.get_order(self.order_id)
        if not order or (order["user_id"] != interaction.user.id and not shop_mod.is_admin(interaction.user.id)):
            return await shop_mod._safe_respond(interaction, "Order not found.")
        from_dm = interaction.guild is None
        if from_dm:
            await interaction.response.defer(ephemeral=True, thinking=True)
        else:
            await interaction.response.defer()
        embed, meta = order_detail_embed(shop, order)
        # Live polling for delivered Woolix Food Pickup/Delivery orders when supported
        live = None
        provider = shop.db.order_provider(order)
        if provider == "woolix" and order["status"] == sdb.ORDER_DELIVERED and order.get("track_ids"):
            from utils.woolix_client import SERVICES as W_SERVICES
            if W_SERVICES.get(order["service"], {}).get("kind") == "food":
                try:
                    live = await shop.woolix.client.live_food_status(order["track_ids"][0])
                except Exception:
                    live = None
        if isinstance(live, dict) and any(live.values()):
            parts = []
            if live.get("status"):
                parts.append(f"Status: **{live['status']}**")
            if live.get("arrival_status"):
                parts.append(f"Arrival: {live['arrival_status']}")
            if live.get("ready_time"):
                parts.append(f"Ready: **{live['ready_time']}**")
            if live.get("pos_reference"):
                parts.append(f"Order #: `{live['pos_reference']}`")
            if parts:
                embed.add_field(name="\U0001f4e1 Live update", value="\n".join(parts)[:1024], inline=False)
            if live.get("delivery_tracking_url"):
                meta["track_url"] = live["delivery_tracking_url"]
        view = order_detail_view(shop, order, meta, from_dm=from_dm)
        if isinstance(live, dict) and live.get("delivery_tracking_map_url"):
            view.add_item(discord.ui.Button(
                label="Live Map", url=live["delivery_tracking_map_url"], emoji="\U0001f697"
            ))
        if from_dm:
            await shop_mod.run_safely(interaction, interaction.followup.send(embed=embed, view=view, ephemeral=True))
        else:
            await shop_mod.run_safely(interaction, interaction.edit_original_response(embed=embed, view=view))


class OrderResendButton(discord.ui.DynamicItem[discord.ui.Button],
                        template=r"shop:order:resend:(?P<oid>\d{1,12})"):
    def __init__(self, order_id: int):
        super().__init__(discord.ui.Button(
            label="Resend Receipt", emoji="\U0001f4ec", style=discord.ButtonStyle.primary,
            custom_id=f"shop:order:resend:{order_id}",
        ))
        self.order_id = order_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, shop_mod.get_shop().resend_order(interaction, self.order_id))


def build_ticket_summary(shop: "Shop", order: dict) -> str:
    """Build a non-sensitive copy-paste summary for a customer to paste into a support ticket."""
    s = shop.settings()
    svc, off = shop.offer_info(s, order["service"], order["offer"])
    provider = shop.db.order_provider(order) or "otp"
    name = (svc or {}).get("name", order["service"])
    meta = order_meta_from_order(order, _load_db_meta(shop, order))
    placed = datetime.fromtimestamp(order["created_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    net = order["total_cents"] - order["refunded_cents"]

    lines = [
        f"Order: #{order['id']}",
        f"Service: {name} ({provider})",
        f"Status: {order['status']}",
    ]
    if meta["item_summary"]:
        lines.append(f"Items: {meta['item_summary']}")
    elif off:
        lines.append(f"Items: {order['qty']}x {off.get('label', order['offer'])}")
    if meta["store"]:
        lines.append(f"Store: {meta['store']}")
    if meta["is_delivery"]:
        lines.append(f"Fulfillment: Delivery" + (f" ({meta['deliver_to']})" if meta["deliver_to"] else ""))
    if meta["reference"]:
        lines.append(f"Pickup / Order #: {meta['reference']}")
    if meta["pickup_name"]:
        lines.append(f"Name on order: {meta['pickup_name']}")
    if meta["ready"]:
        lines.append(f"Ready: {meta['ready']}")
    paid_line = f"Paid: {fmt(net)}"
    if order["refunded_cents"] > 0:
        paid_line += f" (Refunded: {fmt(order['refunded_cents'])})"
    lines.append(paid_line)
    lines.append(f"Placed: {placed}")
    if order.get("error") and order["status"] in (sdb.ORDER_FAILED, sdb.ORDER_HELD):
        lines.append(f"Bot note: {str(order['error'])[:180]}")
    lines.append("Issue: ")
    return "\n".join(lines)


def ticket_help_embed_and_view(shop: "Shop", order: dict) -> tuple[discord.Embed, discord.ui.View]:
    shop_mod = _shop_mod()
    summary = build_ticket_summary(shop, order)
    e = discord.Embed(
        title=f"\U0001f3ab Need help with Order #{order['id']}?",
        description=(
            f"**1.** Press **Open Support Ticket** below to go to the ticket bot and create a ticket.\n"
            f"**2.** Copy & paste the order info below into your ticket *(or tap **Copy Order Info** for easy mobile copying)*.\n"
            f"**3.** Add a short note explaining what went wrong so we can help you right away!"
        ),
        color=shop_mod.COLOR_INFO,
    )
    e.add_field(name="Paste this into your ticket", value=f"```text\n{summary[:990]}\n```", inline=False)
    e.set_footer(text="Staff will review your ticket shortly. Please don't place a duplicate order while we check.")

    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(
        label="Open Support Ticket",
        emoji="\U0001f3ab",
        style=discord.ButtonStyle.link,
        url=SUPPORT_TICKET_URL,
    ))
    view.add_item(CopyOrderInfoButton(order["id"]))
    return e, view


class CopyOrderInfoButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r"shop:order:copyinfo:(?P<oid>\d{1,12})"):
    def __init__(self, order_id: int):
        super().__init__(discord.ui.Button(
            label="Copy Order Info", emoji="\U0001f4cb", style=discord.ButtonStyle.secondary,
            custom_id=f"shop:order:copyinfo:{order_id}",
        ))
        self.order_id = order_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        shop = shop_mod.get_shop()
        order = shop.db.get_order(self.order_id)
        if not order or (order["user_id"] != interaction.user.id and not shop_mod.is_admin(interaction.user.id)):
            return await shop_mod._safe_respond(interaction, "Order not found.")
        summary = build_ticket_summary(shop, order)
        await interaction.response.send_message(summary[:1990], ephemeral=True)


class ReportProblemButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r"shop:order:report:(?P<oid>\d{1,12})"):
    def __init__(self, order_id: int):
        super().__init__(discord.ui.Button(
            label="Get Help", emoji="\U0001f198", style=discord.ButtonStyle.danger,
            custom_id=f"shop:order:report:{order_id}",
        ))
        self.order_id = order_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["oid"]))

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        shop = shop_mod.get_shop()
        order = shop.db.get_order(self.order_id)
        if not order or (order["user_id"] != interaction.user.id and not shop_mod.is_admin(interaction.user.id)):
            return await shop_mod._safe_respond(interaction, "Order not found.")
        shop.trace("support_help_opened", order_id=self.order_id, user_id=interaction.user.id, source="support")
        embed, view = ticket_help_embed_and_view(shop, order)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


def setup(bot: commands.Bot, shop: "Shop") -> None:
    bot.add_dynamic_items(OrderRefreshButton, OrderResendButton, ReportProblemButton, CopyOrderInfoButton)

    @bot.tree.command(name="myorders", description="View your active and recent orders, receipts, and tracking")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def myorders_cmd(interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, show_my_orders(shop, interaction))
