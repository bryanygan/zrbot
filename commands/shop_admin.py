"""Shop admin: /shopadmin dashboard plus wallet, order and stock commands."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import shop_db as sdb
from utils.otp_client import OTPError
from utils.shop_db import PAYMENT_METHOD_ORDER
from utils.shop_utils import fmt, parse_money, round_to

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.admin")

COLOR_ADMIN = 0x2B2D31
COLOR_OK = 0x57F287
COLOR_ERR = 0xED4245
ON = "\u2705"
OFF = "\U0001f6ab"


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def is_admin(user_id: int) -> bool:
    return _shop_mod().is_admin(user_id)


async def _deny(interaction: discord.Interaction) -> bool:
    if is_admin(interaction.user.id):
        return False
    await interaction.response.send_message("Not authorized.", ephemeral=True)
    return True


def _margin(price: int, cost: int) -> str:
    diff = price - cost
    pct = f"{diff / cost * 100:.0f}%" if cost else "—"
    return f"{'+' if diff >= 0 else ''}{fmt(diff)} ({pct})"


def add_chunked_field(embed: discord.Embed, name: str, text: str, *, max_total: int = 5800) -> None:
    """Add ``text`` as one or more fields of at most 1024 characters, splitting between lines,
    and stop before Discord's 6000-character total embed limit."""
    reserve = 60  # headroom for a truncation note and any trailing small fields
    remaining = max(0, max_total - len(embed) - reserve)
    chunk, first, truncated = "", True, False
    for line in text.split("\n"):
        if chunk and len(chunk) + len(line) + 1 > 1024:
            if len(chunk) > remaining or len(embed.fields) >= 24:
                truncated = True
                break
            embed.add_field(name=name if first else "\u200b", value=chunk, inline=False)
            remaining -= len(chunk) + len(name if first else "\u200b")
            chunk, first = "", False
        candidate = f"{chunk}\n{line}" if chunk else line[:1024]
        if len(candidate) > remaining:
            truncated = True
            break
        chunk = candidate
    if chunk and len(embed.fields) < 25:
        embed.add_field(name=name if first else "\u200b", value=chunk, inline=False)
    if truncated and len(embed.fields) < 25:
        embed.add_field(name="\u200b", value="… *(more in **Services** / **Pricing**)*", inline=False)


def _offer_line(okey: str, off: dict, stock: dict | None) -> str:
    n = stock.get(okey) if stock else None
    status = "✅" if off.get("enabled") else "\U0001f6ab"
    if off.get("percent") is not None:
        return (f"{status} `{off['label']:>7}` **{float(off['percent']):g}%** of menu "
                f"(min {fmt(off['price_cents'])}) · ~20% fee")
    return (f"{status} `{off['label']:>7}` sell **{fmt(off['price_cents'])}** · cost {fmt(off['cost_cents'])} "
            f"· {_margin(off['price_cents'], off['cost_cents'])}"
            + (f" · stock {n}" if n is not None else ""))


def offers_table(shop: "Shop", stock_by_service: dict[str, dict | None], *, enabled_only: bool = False) -> str:
    s = shop.settings()
    lines = []
    hidden = 0
    for key, svc in s["services"].items():
        if enabled_only and not svc.get("enabled"):
            hidden += 1
            continue
        lines.append(f"**{svc['name']}** {'' if svc.get('enabled') else '(disabled)'}")
        stock = stock_by_service.get(key)
        for okey, off in _shop_mod().sorted_offers(svc):
            lines.append(_offer_line(okey, off, stock))
    if enabled_only and hidden:
        lines.append(f"*(+{hidden} disabled — see **Services** / **Pricing**)*")
    return "\n".join(lines) or "*No enabled services.*"


def payment_detail_embed(shop: "Shop", p: dict) -> discord.Embed:
    color = {sdb.COMPLETED: COLOR_OK, sdb.DENIED: COLOR_ERR}.get(p["status"], 0xFEE75C)
    e = discord.Embed(title=f"Payment {p['code']} — {p['status']}", color=color)
    e.add_field(name="Customer", value=f"<@{p['user_id']}> `{p['user_id']}`", inline=True)
    e.add_field(name="Method", value=shop.method_label(p["method"]), inline=True)
    e.add_field(name="Requested", value=fmt(p["charge_cents"]), inline=True)
    if p.get("kind") == sdb.KIND_DIRECT:
        e.add_field(name="Type", value=f"/prinpayments request #{p.get('request_id')}", inline=True)
    else:
        e.add_field(name="Wallet credit", value=fmt(p["amount_cents"]), inline=True)
    e.add_field(name="Created", value=f"<t:{int(p['created_at'])}:f>", inline=True)
    e.add_field(name="\"I've paid\"", value=f"<t:{int(p['claimed_at'])}:f>" if p.get("claimed_at") else "No", inline=True)
    if p.get("credited_cents") is not None:
        e.add_field(name="Credited", value=fmt(p["credited_cents"]), inline=True)
    if p.get("review_reason"):
        e.add_field(name="Review reason", value=p["review_reason"][:1024], inline=False)
    if p.get("resolution_note"):
        e.add_field(name="Resolution note", value=p["resolution_note"][:1024], inline=False)
    if p.get("email_summary"):
        e.add_field(name="Evidence", value=p["email_summary"][:1024], inline=False)
    if p.get("intent"):
        it = p["intent"]
        e.add_field(name="Pending order", value=f"{it['qty']}× {it['service']} ${it['offer']} off", inline=False)
    return e


# ═══════════════════════════════════════════════════════════════════════════
# Admin dashboard
# ═══════════════════════════════════════════════════════════════════════════


class AdminView(discord.ui.View):
    def __init__(self, shop: "Shop"):
        super().__init__(timeout=900)
        self.shop = shop

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_admin(interaction.user.id):
            return True
        await interaction.response.send_message("Not authorized.", ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        logger.exception("Admin view error", exc_info=error)
        try:
            msg = f"⚠️ Error: `{error!r}`"[:1900]
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass


class BackButton(discord.ui.Button):
    def __init__(self, shop: "Shop"):
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=4)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await admin_home(self.shop, interaction, edit=True)


async def _render(interaction: discord.Interaction, embed: discord.Embed, view: discord.ui.View, *, edit: bool) -> None:
    if interaction.response.is_done():
        if edit:
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    elif edit:
        await interaction.response.edit_message(embed=embed, view=view)
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def build_home_embed(shop: "Shop") -> discord.Embed:
    s = shop.settings()
    e = discord.Embed(title="\U0001f6e0️ Shop admin", color=COLOR_ADMIN)
    e.add_field(name="Shop", value="\U0001f7e2 Open" if s["shop_open"] else "\U0001f534 Closed", inline=True)
    try:
        bal = await shop.otp.balance() if shop.otp.configured else None
        e.add_field(name="oh-my-otp balance", value=f"${bal:.2f}" if bal is not None else "❌ OTP_API_KEY not set", inline=True)
    except OTPError as exc:
        e.add_field(name="oh-my-otp balance", value=f"⚠️ {exc.message[:100]}", inline=True)
    except Exception as exc:
        logger.exception("Balance check crashed")
        e.add_field(name="oh-my-otp balance", value=f"⚠️ {type(exc).__name__}: {str(exc)[:100]}", inline=True)
    if not shop.email_configured:
        gmail = "❌ not configured"
    else:
        lines = []
        for w in shop.inboxes:
            err = shop.gmail_errors.get(w.address)
            label = "Zelle inbox" if w is shop.zelle_gmail else "Inbox"
            lines.append(f"{label}: " + (f"⚠️ {err[:80]}" if err else "✅ OK"))
        gmail = lines[0].split(": ", 1)[1] if len(lines) == 1 else "\n".join(lines)
    if shop.last_check_at:
        gmail += f"\nlast check <t:{int(shop.last_check_at)}:R>"
    e.add_field(name="Gmail", value=gmail, inline=True)
    e.add_field(name="Stripe", value="✅ configured" if shop.stripe.configured else "❌ STRIPE_SECRET_KEY not set", inline=True)
    counts = {st: len(shop.db.payments_with_status([st])) for st in (sdb.AWAITING, sdb.CHECKING, sdb.REVIEW)}
    e.add_field(name="Pending top ups",
                value=f"{counts[sdb.AWAITING]} awaiting · {counts[sdb.CHECKING]} checking · **{counts[sdb.REVIEW]} review**",
                inline=True)
    e.add_field(name="Customer wallets (owed)", value=fmt(shop.db.total_wallet_liability()), inline=True)
    st = shop.db.stats_since(time.time() - 86400)
    topup_total = sum(v["credited"] for v in st["topups"].values())
    topup_n = sum(v["count"] for v in st["topups"].values())
    o = st["orders"]
    e.add_field(
        name="Last 24h",
        value=(f"Top ups: {fmt(topup_total)} ({topup_n})\nOrders: {o['n']} ({o['items']} items)\n"
               f"Revenue: {fmt(o['revenue'])} · Profit: {fmt(o['revenue'] - o['cost'])}"),
        inline=False,
    )
    stocks = {key: await shop.get_stock(key, max_age=30) for key, svc in s["services"].items() if svc.get("enabled")}
    # Reserve space for the trailing stock-error, payment methods, and limits fields (~500 chars).
    add_chunked_field(e, "Enabled offers", offers_table(shop, stocks, enabled_only=True), max_total=5200)
    if shop.stock_error:
        e.add_field(name="\u26a0\ufe0f Stock check failed", value=shop.stock_error[:1024], inline=False)
    methods = []
    for key in PAYMENT_METHOD_ORDER:
        m = s["payment_methods"][key]
        note = " (needs STRIPE_SECRET_KEY)" if key == "card" and not shop.stripe.configured else ""
        methods.append(f"{ON if m['enabled'] else OFF} {m['label']} · `{m['handle']}`{note}")
    e.add_field(name="Payment methods", value="\n".join(methods)[:1024], inline=False)
    e.add_field(
        name="Limits & timing",
        value=(f"Top up {fmt(s['topup_min_cents'])}–{fmt(s['topup_max_cents'])} · presets "
               f"{', '.join(fmt(a) for a in s['topup_presets_cents'])} · card min {fmt(s['card_min_cents'])}\n"
               f"Card fee {s['card_fee_percent']}% + {fmt(s['card_fee_fixed_cents'])} · pay window "
               f"{s['payment_window_minutes']}m · verify timeout {s['verify_timeout_minutes']}m · "
               f"low-balance alert {fmt(s['provider_low_balance_cents'])}"),
        inline=False,
    )
    return e


async def admin_home(shop: "Shop", interaction: discord.Interaction, *, edit: bool) -> None:
    if not interaction.response.is_done():
        if edit:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
    embed = await build_home_embed(shop)
    view = AdminHomeView(shop)
    if edit:
        await interaction.edit_original_response(embed=embed, view=view)
    else:
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


class AdminHomeView(AdminView):
    def __init__(self, shop: "Shop"):
        super().__init__(shop)
        if shop.settings()["shop_open"]:
            self.toggle_open.label, self.toggle_open.style, self.toggle_open.emoji = "Close shop", discord.ButtonStyle.danger, "\U0001f534"
        else:
            self.toggle_open.label, self.toggle_open.style, self.toggle_open.emoji = "Open shop", discord.ButtonStyle.success, "\U0001f7e2"

    @discord.ui.button(label="Pricing", emoji="\U0001f4b2", style=discord.ButtonStyle.primary, row=0)
    async def pricing(self, interaction: discord.Interaction, button: discord.ui.Button):
        await pricing_screen(self.shop, interaction)

    @discord.ui.button(label="Services", emoji="\U0001f9e9", style=discord.ButtonStyle.primary, row=0)
    async def services(self, interaction: discord.Interaction, button: discord.ui.Button):
        await services_screen(self.shop, interaction)

    @discord.ui.button(label="Payment methods", emoji="\U0001f4b3", style=discord.ButtonStyle.primary, row=0)
    async def methods(self, interaction: discord.Interaction, button: discord.ui.Button):
        await methods_screen(self.shop, interaction)

    @discord.ui.button(label="Top-up limits", emoji="⚖️", style=discord.ButtonStyle.secondary, row=1)
    async def limits(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(LimitsModal(self.shop))

    @discord.ui.button(label="Fees & timing", emoji="⏱️", style=discord.ButtonStyle.secondary, row=1)
    async def fees(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(FeesModal(self.shop))

    @discord.ui.button(label="Pending payments", emoji="\U0001f4cb", style=discord.ButtonStyle.secondary, row=1)
    async def pending(self, interaction: discord.Interaction, button: discord.ui.Button):
        await pending_screen(self.shop, interaction)

    @discord.ui.button(label="Stats", emoji="\U0001f4ca", style=discord.ButtonStyle.secondary, row=2)
    async def stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        await stats_screen(self.shop, interaction)

    @discord.ui.button(label="Refresh", emoji="\U0001f504", style=discord.ButtonStyle.secondary, row=2)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await admin_home(self.shop, interaction, edit=True)

    @discord.ui.button(label="Close shop", row=2)
    async def toggle_open(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.shop.db.update_settings(lambda st: st.__setitem__("shop_open", not st["shop_open"]))
        await admin_home(self.shop, interaction, edit=True)
        await self.shop.refresh_dashboard_soon()

    @discord.ui.button(label="Repost shop message", emoji="\U0001f4cc", style=discord.ButtonStyle.secondary, row=3)
    async def repost(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.shop.ensure_dashboard(repost=True)
        await interaction.followup.send(result, ephemeral=True)

    @discord.ui.button(label="Test Gmail", emoji="\U0001f4e7", style=discord.ButtonStyle.secondary, row=3)
    async def test_gmail(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.shop.email_configured:
            return await interaction.response.send_message("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD first.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        results = await self.shop.check_inbox_logins()
        lines = [f"✅ `{addr}` login works." if err is None else f"❌ `{addr}` login failed: `{err[:300]}`"
                 for addr, err in results.items()]
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="Check payments now", emoji="\U0001f50d", style=discord.ButtonStyle.secondary, row=3)
    async def check_now(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.shop.run_checks()
        await interaction.followup.send("✅ Checked Gmail/Stripe for pending payments.", ephemeral=True)


# ── pricing ─────────────────────────────────────────────────────────────────


PRICING_PAGE_SIZE = 50


async def pricing_screen(shop: "Shop", interaction: discord.Interaction, page: int = 0) -> None:
    s = shop.settings()
    cached = {k: (shop._stock.get(k) or (0, None))[1] for k in s["services"]}
    entries: list[tuple[str, str, dict, dict, dict | None]] = []
    for key, svc in s["services"].items():
        for okey, off in _shop_mod().sorted_offers(svc):
            entries.append((key, okey, svc, off, cached.get(key)))
    pages = max(1, (len(entries) + PRICING_PAGE_SIZE - 1) // PRICING_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    page_entries = entries[page * PRICING_PAGE_SIZE:(page + 1) * PRICING_PAGE_SIZE]

    embed = discord.Embed(title="\U0001f4b2 Pricing", color=COLOR_ADMIN,
                          description=("Sell price vs. what the supplier charges you. Update the cost here if your rates change; "
                                       "profit stats always use the real cost of each order."))
    lines, last_key = [], None
    for key, okey, svc, off, stock in page_entries:
        if key != last_key:
            lines.append(f"**{svc['name']}** {'' if svc.get('enabled') else '(disabled)'}")
            last_key = key
        lines.append(_offer_line(okey, off, stock))
    add_chunked_field(embed, "Offers", "\n".join(lines) or "*No offers.*")
    if pages > 1:
        embed.set_footer(text=f"Page {page + 1}/{pages} ({len(entries)} offers)")

    view = AdminView(shop)
    options = []
    for key, okey, svc, off, _ in page_entries:
        desc = (f"{float(off['percent']):g}% of total · min {fmt(off['price_cents'])}" if off.get("percent") is not None
                else f"sell {fmt(off['price_cents'])} · cost {fmt(off['cost_cents'])}")
        options.append(discord.SelectOption(label=f"{svc['name']} {off['label']}"[:100], description=desc[:100],
                                            value=f"{key}|{okey}"))
    offset = page * 2
    for start in range(0, len(options), 25):
        part = offset + start // 25 + 1 if pages > 1 or len(options) > 25 else 0
        view.add_item(PriceSelect(shop, options[start:start + 25], part=part))
    if pages > 1:
        view.add_item(PricingPageButton(shop, page - 1, label="Prev", disabled=page == 0))
        view.add_item(PricingPageButton(shop, page + 1, label="Next", disabled=page + 1 >= pages))
    view.add_item(MarkupButton(shop))
    view.add_item(BackButton(shop))
    await _render(interaction, embed, view, edit=True)


class PricingPageButton(discord.ui.Button):
    def __init__(self, shop: "Shop", target_page: int, *, label: str, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled, row=4)
        self.shop = shop
        self.target_page = target_page

    async def callback(self, interaction: discord.Interaction):
        await pricing_screen(self.shop, interaction, page=self.target_page)


class PriceSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", options, part: int = 0):
        super().__init__(placeholder="Edit an offer's price / cost…" + (f" ({part})" if part else ""), options=options)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        service, offer = self.values[0].split("|")
        await interaction.response.send_modal(PriceModal(self.shop, service, offer))


class PriceModal(discord.ui.Modal):
    def __init__(self, shop: "Shop", service: str, offer: str):
        s = shop.settings()
        svc = s["services"][service]
        off = svc["offers"][offer]
        super().__init__(title=f"{svc['name']} {off['label']}"[:45])
        self.shop, self.service, self.offer = shop, service, offer
        self.percent_based = off.get("percent") is not None
        if self.percent_based:   # Nova pickup: the price is a share of the store's food total
            self.percent = discord.ui.TextInput(label="Customer pays (% of the menu total)", default=f"{float(off['percent']):g}",
                                                max_length=5)
            self.price = discord.ui.TextInput(label="Minimum charge (USD)", default=f"{off['price_cents'] / 100:.2f}", max_length=8)
            self.add_item(self.percent)
            self.add_item(self.price)
        else:
            self.price = discord.ui.TextInput(label="Sell price (USD)", default=f"{off['price_cents'] / 100:.2f}", max_length=8)
            self.cost = discord.ui.TextInput(label="Your cost (USD)", default=f"{off['cost_cents'] / 100:.2f}", max_length=8)
            self.add_item(self.price)
            self.add_item(self.cost)

    async def on_submit(self, interaction: discord.Interaction):
        price = parse_money(self.price.value)
        if self.percent_based:
            try:
                percent = float(self.percent.value.strip().rstrip("%"))
            except ValueError:
                percent = -1
            # The supplier takes about 20% of the total (Nova 20% incl. tax, Woolix 19% of the subtotal); the bot
            # never charges below the real fee of an order anyway.
            if price is None or price <= 0 or not 20 <= percent <= 100:
                return await interaction.response.send_message(
                    "Enter a percent from 20 to 100 (the supplier takes about 20%) and a minimum above $0.", ephemeral=True)

            def mutate(st):
                st["services"][self.service]["offers"][self.offer]["price_cents"] = price
                st["services"][self.service]["offers"][self.offer]["percent"] = percent
            self.shop.db.update_settings(mutate)
            await pricing_screen(self.shop, interaction)
            return await self.shop.refresh_dashboard_soon()
        cost = parse_money(self.cost.value)
        if price is None or cost is None or price <= 0:
            return await interaction.response.send_message("Enter valid dollar amounts (price must be above $0).", ephemeral=True)

        def mutate(st):
            st["services"][self.service]["offers"][self.offer]["price_cents"] = price
            st["services"][self.service]["offers"][self.offer]["cost_cents"] = cost
        self.shop.db.update_settings(mutate)
        await pricing_screen(self.shop, interaction)
        await self.shop.refresh_dashboard_soon()


class MarkupButton(discord.ui.Button):
    def __init__(self, shop: "Shop"):
        super().__init__(label="Apply markup to all", emoji="✖️", style=discord.ButtonStyle.primary)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(MarkupModal(self.shop))


class MarkupModal(discord.ui.Modal, title="Set all prices from cost"):
    def __init__(self, shop: "Shop"):
        super().__init__()
        self.shop = shop
        self.mult = discord.ui.TextInput(label="Multiplier (price = cost × this)", default="3", max_length=6)
        self.step = discord.ui.TextInput(label="Round up to nearest (USD)", default="0.25", max_length=6)
        self.add_item(self.mult)
        self.add_item(self.step)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            mult = float(self.mult.value)
        except ValueError:
            mult = 0
        step = parse_money(self.step.value)
        if mult <= 0 or step is None:
            return await interaction.response.send_message("Enter a positive multiplier and a rounding step.", ephemeral=True)

        def mutate(st):
            for svc in st["services"].values():
                for off in svc["offers"].values():
                    if off.get("cost_cents") and off.get("percent") is None:
                        off["price_cents"] = max(round_to(off["cost_cents"] * mult, step), 1)
        self.shop.db.update_settings(mutate)
        await pricing_screen(self.shop, interaction)
        await self.shop.refresh_dashboard_soon()


# ── services ────────────────────────────────────────────────────────────────


def _service_status(shop: "Shop", key: str, svc: dict) -> str:
    """On/off, plus why an enabled Woolix service still isn't showing in the shop."""
    if not svc.get("enabled"):
        return OFF
    if not shop.service_ready(key, svc):
        return "\u26a0\ufe0f"
    return ON


SERVICES_PAGE_SIZE = 50


async def services_screen(shop: "Shop", interaction: discord.Interaction, page: int = 0) -> None:
    # Discord allows 5 rows per message and 25 options per select, so show up to 50 services
    # per page (two on/off menus, two offer menus, pagination + nav buttons on row 4).
    s = shop.settings()
    all_services = list(s["services"].items())
    pages = max(1, (len(all_services) + SERVICES_PAGE_SIZE - 1) // SERVICES_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    page_services = all_services[page * SERVICES_PAGE_SIZE:(page + 1) * SERVICES_PAGE_SIZE]
    embed = discord.Embed(title="\U0001f9e9 Services", color=COLOR_ADMIN,
                          description="Pick which services are on with the **Services that are on** menu. "
                                      "Use **Edit offers** to turn individual offers on or off.")
    not_ready = False
    lines = []
    for key, svc in all_services:
        status = _service_status(shop, key, svc)
        not_ready |= status not in (ON, OFF)
        enabled_offers = [off["label"] for _, off in _shop_mod().sorted_offers(svc) if off.get("enabled")]
        via = (f" · via {PROVIDER_LABELS[svc['provider']]}"
               if key in sdb.SWITCHABLE or key in sdb.ALT_OF else "")
        lines.append(f"{status} {svc.get('emoji', '')} **{svc['name']}** · ".replace("  ", " ")
                     + (", ".join(enabled_offers) or "no offers on") + via)
    add_chunked_field(embed, "Services", "\n".join(lines))
    footer_parts = []
    if pages > 1:
        footer_parts.append(f"Menus: page {page + 1}/{pages} ({len(all_services)} services)")
    if not_ready:
        footer_parts.append("\u26a0\ufe0f = on, but hidden from customers until its key/card is set up.")
    if footer_parts:
        embed.set_footer(text=" · ".join(footer_parts))
    view = AdminView(shop)
    chunks = [page_services[i:i + 25] for i in range(0, len(page_services), 25)]
    offset = page * 2
    for n, chunk in enumerate(chunks):
        part = offset + n + 1 if pages > 1 or len(chunks) > 1 else 0
        view.add_item(ServiceToggleSelect(shop, chunk, row=n, part=part, page=page))
    for n, chunk in enumerate(chunks):
        part = offset + n + 1 if pages > 1 or len(chunks) > 1 else 0
        view.add_item(ServiceOffersPicker(shop, chunk, row=len(chunks) + n, part=part))
    if pages > 1:
        view.add_item(ServicesPageButton(shop, page - 1, label="Prev", disabled=page == 0))
        view.add_item(ServicesPageButton(shop, page + 1, label="Next", disabled=page + 1 >= pages))
    view.add_item(SuppliersButton(shop))
    view.add_item(BackButton(shop))
    await _render(interaction, embed, view, edit=True)


class ServicesPageButton(discord.ui.Button):
    def __init__(self, shop: "Shop", target_page: int, *, label: str, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled, row=4)
        self.shop = shop
        self.target_page = target_page

    async def callback(self, interaction: discord.Interaction):
        await services_screen(self.shop, interaction, page=self.target_page)


# ── suppliers (restaurants both Woolix and Nova sell) ───────────────────────

PROVIDER_LABELS = {"woolix": "Woolix", "nova": "Nova"}


def _other(provider: str) -> str:
    return "nova" if provider == "woolix" else "woolix"


def _provider_configured(shop: "Shop", provider: str) -> bool:
    return bool((shop.woolix if provider == "woolix" else shop.nova).configured)


class SuppliersButton(discord.ui.Button):
    def __init__(self, shop: "Shop"):
        super().__init__(label="Suppliers", emoji="🔀", style=discord.ButtonStyle.primary, row=4)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await suppliers_screen(self.shop, interaction)


async def suppliers_screen(shop: "Shop", interaction: discord.Interaction, note: str = "") -> None:
    s = shop.settings()
    embed = discord.Embed(
        title="🔀 Suppliers", color=COLOR_ADMIN,
        description="These restaurants are sold by both **Woolix** and **Nova**. Pick one below to move it to the "
                    "other supplier. Customers get that supplier's order steps right away; orders already placed "
                    "stay with the supplier that has them. The service's on/off switch and price carry over.\n"
                    "Each one also has a **2** channel (e.g. Wingstop 2) that always uses the *other* supplier, "
                    "so moving one swaps its 2 as well. The 2s have their own on/off switch and prices in Services.")
    lines = []
    for key in sdb.SWITCHABLE:
        svc = s["services"].get(key)
        if svc:
            alt = s["services"].get(sdb.alt_key(key)) or {}
            lines.append(f"{svc.get('emoji', '')} **{svc['name']}**: {PROVIDER_LABELS[svc['provider']]}"
                         + ("" if svc.get("enabled") else " (off)")
                         + (f" · **2**: {PROVIDER_LABELS[alt['provider']]}" + ("" if alt.get("enabled") else " (off)")
                            if alt else ""))
    add_chunked_field(embed, "Now", "\n".join(lines) or "None")
    if note:
        embed.add_field(name="\u200b", value=note[:1024], inline=False)
    embed.set_footer(text="Use /providers for limits, margins and automatic routing. Wingstop delivery requires Woolix.")
    view = AdminView(shop)
    view.add_item(SupplierSwitchSelect(shop, s))
    view.add_item(ServicesBackButton(shop))
    await _render(interaction, embed, view, edit=True)


class SupplierSwitchSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", settings: dict):
        options = []
        for key in sdb.SWITCHABLE:
            svc = settings["services"].get(key)
            if not svc:
                continue
            to = _other(svc["provider"])
            options.append(discord.SelectOption(
                label=f"{svc['name']}: move to {PROVIDER_LABELS[to]}"[:100], value=key,
                emoji=svc.get("emoji") or None, description=f"Now on {PROVIDER_LABELS[svc['provider']]}"))
        super().__init__(placeholder="Move a restaurant to the other supplier…", options=options[:25], row=0)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        svc = self.shop.settings()["services"].get(key)
        if not svc or key not in sdb.SWITCHABLE:
            return await suppliers_screen(self.shop, interaction)
        old = svc["provider"]
        new = _other(old)
        if not _provider_configured(self.shop, new):
            return await suppliers_screen(
                self.shop, interaction,
                f"\u26a0\ufe0f {svc['name']} stays on {PROVIDER_LABELS[old]}: the {PROVIDER_LABELS[new]} API key isn't set.")

        def mutate(st):
            st["services"][key]["provider_choice"] = new
            st["services"][key]["auto_route"] = False
        self.shop.db.update_settings(mutate)
        logger.info("Supplier for %s: %s -> %s (by %s)", key, old, new, interaction.user.id)
        await suppliers_screen(self.shop, interaction,
                               f"{ON} **{svc['name']}** now goes through **{PROVIDER_LABELS[new]}**.")
        await self.shop.log(f"\U0001f500 {interaction.user.mention} moved **{svc['name']}** from "
                            f"{PROVIDER_LABELS[old]} to {PROVIDER_LABELS[new]} (its 2 channel now uses "
                            f"{PROVIDER_LABELS[old]})")
        await self.shop.refresh_dashboard_soon()


class ServiceToggleSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", services: list[tuple[str, dict]], row: int = 0, part: int = 0, page: int = 0):
        options = [discord.SelectOption(label=svc["name"][:100], value=key, emoji=svc.get("emoji") or None,
                                        default=bool(svc.get("enabled")))
                   for key, svc in services]
        super().__init__(placeholder="Services that are on…" + (f" ({part})" if part else ""), options=options,
                         min_values=0, max_values=len(options), row=row)
        self.shop = shop
        self.keys = [key for key, _ in services]
        self.page = page

    async def callback(self, interaction: discord.Interaction):
        chosen = set(self.values)

        def mutate(st):
            for key in self.keys:  # only the services this menu showed
                if key in st["services"]:
                    st["services"][key]["enabled"] = key in chosen
        self.shop.db.update_settings(mutate)
        await services_screen(self.shop, interaction, page=self.page)
        await self.shop.refresh_dashboard_soon()


class ServiceOffersPicker(discord.ui.Select):
    def __init__(self, shop: "Shop", services: list[tuple[str, dict]], row: int = 1, part: int = 0):
        options = [discord.SelectOption(label=f"{svc['name']} offers"[:100], value=key, emoji=svc.get("emoji") or None)
                   for key, svc in services]
        super().__init__(placeholder="Edit offers for a service…" + (f" ({part})" if part else ""), options=options,
                         row=row)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await service_offers_screen(self.shop, interaction, self.values[0])


async def service_offers_screen(shop: "Shop", interaction: discord.Interaction, key: str) -> None:
    s = shop.settings()
    svc = s["services"].get(key)
    if svc is None:
        return await services_screen(shop, interaction)
    embed = discord.Embed(title=f"\U0001f9e9 {svc['name']}", color=COLOR_ADMIN,
                          description=f"Service: {_service_status(shop, key, svc)} "
                                      f"{'on' if svc.get('enabled') else 'off'}")
    for _, off in _shop_mod().sorted_offers(svc):
        embed.add_field(name=f"{ON if off.get('enabled') else OFF} {off['label']}",
                        value=fmt(off["price_cents"]), inline=True)
    view = AdminView(shop)
    view.add_item(ServiceToggleButton(shop, key, svc))
    view.add_item(OfferToggleSelect(shop, key, svc))
    view.add_item(ServicesBackButton(shop))
    await _render(interaction, embed, view, edit=True)


class ServicesBackButton(discord.ui.Button):
    def __init__(self, shop: "Shop"):
        super().__init__(label="Back to services", emoji="\u2b05\ufe0f", style=discord.ButtonStyle.secondary, row=4)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await services_screen(self.shop, interaction)


class ServiceToggleButton(discord.ui.Button):
    def __init__(self, shop: "Shop", key: str, svc: dict):
        on = svc.get("enabled")
        super().__init__(label=f"{'Disable' if on else 'Enable'} {svc['name']}"[:80],
                         style=discord.ButtonStyle.danger if on else discord.ButtonStyle.success, row=0)
        self.shop, self.key = shop, key

    async def callback(self, interaction: discord.Interaction):
        def mutate(st):
            svc = st["services"].get(self.key)
            if svc is not None:
                svc["enabled"] = not svc.get("enabled")
        self.shop.db.update_settings(mutate)
        await service_offers_screen(self.shop, interaction, self.key)
        await self.shop.refresh_dashboard_soon()


class OfferToggleSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", key: str, svc: dict):
        offers = _shop_mod().sorted_offers(svc)[:25]
        options = [discord.SelectOption(label=f"{svc['name']} {off['label']}"[:100], value=okey,
                                        default=bool(off.get("enabled")))
                   for okey, off in offers]
        super().__init__(placeholder=f"{svc['name']} offers that are on…"[:150], options=options,
                         min_values=0, max_values=len(options), row=1)
        self.shop, self.key = shop, key

    async def callback(self, interaction: discord.Interaction):
        chosen = set(self.values)

        def mutate(st):
            for okey, off in st["services"].get(self.key, {}).get("offers", {}).items():
                off["enabled"] = okey in chosen
        self.shop.db.update_settings(mutate)
        await service_offers_screen(self.shop, interaction, self.key)
        await self.shop.refresh_dashboard_soon()


# ── payment methods ─────────────────────────────────────────────────────────


async def methods_screen(shop: "Shop", interaction: discord.Interaction) -> None:
    s = shop.settings()
    embed = discord.Embed(title="\U0001f4b3 Payment methods", color=COLOR_ADMIN,
                          description="Pick a method to change its label, handle, or turn it on/off.")
    for key in PAYMENT_METHOD_ORDER:
        m = s["payment_methods"][key]
        extra = " — needs STRIPE_SECRET_KEY" if key == "card" and not shop.stripe.configured else ""
        embed.add_field(name=f"{ON if m['enabled'] else OFF} {m['label']}", value=f"`{m['handle']}`{extra}", inline=False)
    view = AdminView(shop)
    view.add_item(MethodSelect(shop, s))
    view.add_item(BackButton(shop))
    await _render(interaction, embed, view, edit=True)


class MethodSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", s: dict):
        options = [discord.SelectOption(label=s["payment_methods"][k]["label"], value=k,
                                        description=s["payment_methods"][k]["handle"][:100] or None)
                   for k in PAYMENT_METHOD_ORDER]
        super().__init__(placeholder="Edit a payment method…", options=options)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(MethodModal(self.shop, self.values[0]))


class MethodModal(discord.ui.Modal):
    def __init__(self, shop: "Shop", key: str):
        m = shop.settings()["payment_methods"][key]
        super().__init__(title=f"Edit {m['label']}"[:45])
        self.shop, self.key = shop, key
        self.label_in = discord.ui.TextInput(label="Label shown to customers", default=m["label"], max_length=40)
        self.handle_in = discord.ui.TextInput(label="Handle / account", default=m["handle"], max_length=100,
                                              required=key != "card")
        self.enabled_in = discord.ui.TextInput(label="Enabled? (yes / no)", default="yes" if m["enabled"] else "no", max_length=3)
        self.add_item(self.label_in)
        self.add_item(self.handle_in)
        self.add_item(self.enabled_in)

    async def on_submit(self, interaction: discord.Interaction):
        enabled = self.enabled_in.value.strip().lower() in ("y", "yes", "true", "1", "on")

        def mutate(st):
            m = st["payment_methods"][self.key]
            m["label"] = self.label_in.value.strip() or m["label"]
            m["handle"] = self.handle_in.value.strip()
            m["enabled"] = enabled
        self.shop.db.update_settings(mutate)
        await methods_screen(self.shop, interaction)
        await self.shop.refresh_dashboard_soon()


# ── limits & fees ───────────────────────────────────────────────────────────


class LimitsModal(discord.ui.Modal, title="Top-up limits"):
    def __init__(self, shop: "Shop"):
        super().__init__()
        s = shop.settings()
        self.shop = shop
        self.min_in = discord.ui.TextInput(label="Minimum top up (USD)", default=f"{s['topup_min_cents'] / 100:.2f}", max_length=8)
        self.max_in = discord.ui.TextInput(label="Maximum top up (USD)", default=f"{s['topup_max_cents'] / 100:.2f}", max_length=8)
        self.presets_in = discord.ui.TextInput(label="Preset buttons (comma-separated, max 4)",
                                               default=", ".join(f"{a / 100:g}" for a in s["topup_presets_cents"]), max_length=60)
        self.card_min_in = discord.ui.TextInput(label="Minimum card top up (USD)",
                                                default=f"{s['card_min_cents'] / 100:.2f}", max_length=8)
        for item in (self.min_in, self.max_in, self.presets_in, self.card_min_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        lo, hi = parse_money(self.min_in.value), parse_money(self.max_in.value)
        presets = [parse_money(x) for x in self.presets_in.value.split(",") if x.strip()]
        card_min = parse_money(self.card_min_in.value)
        if lo is None or hi is None or lo < 50 or hi < lo or any(p is None for p in presets) or card_min is None:
            return await interaction.response.send_message("Invalid values (minimum must be at least $0.50 and below the maximum).", ephemeral=True)

        def mutate(st):
            st["topup_min_cents"], st["topup_max_cents"] = lo, hi
            st["topup_presets_cents"] = sorted(set(presets))[:4]
            st["card_min_cents"] = card_min
        self.shop.db.update_settings(mutate)
        await admin_home(self.shop, interaction, edit=True)


class FeesModal(discord.ui.Modal, title="Fees & timing"):
    def __init__(self, shop: "Shop"):
        super().__init__()
        s = shop.settings()
        self.shop = shop
        self.pct = discord.ui.TextInput(label="Card fee % added on top", default=str(s["card_fee_percent"]), max_length=6)
        self.fixed = discord.ui.TextInput(label="Card fixed fee (USD)", default=f"{s['card_fee_fixed_cents'] / 100:.2f}", max_length=6)
        self.window = discord.ui.TextInput(label="Minutes to pay before request expires", default=str(s["payment_window_minutes"]), max_length=4)
        self.verify = discord.ui.TextInput(label="Minutes to auto-verify before review", default=str(s["verify_timeout_minutes"]), max_length=4)
        self.low = discord.ui.TextInput(label="Alert when oh-my-otp balance below (USD)",
                                        default=f"{s['provider_low_balance_cents'] / 100:.2f}", max_length=8)
        for item in (self.pct, self.fixed, self.window, self.verify, self.low):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            pct = float(self.pct.value)
            window, verify = int(self.window.value), int(self.verify.value)
        except ValueError:
            return await interaction.response.send_message("Fee % must be a number and minutes must be whole numbers.", ephemeral=True)
        fixed, low = parse_money(self.fixed.value), parse_money(self.low.value)
        if fixed is None or low is None or not (0 <= pct < 50) or window < 5 or verify < 1:
            return await interaction.response.send_message("Invalid values (pay window must be at least 5 minutes).", ephemeral=True)

        def mutate(st):
            st["card_fee_percent"], st["card_fee_fixed_cents"] = pct, fixed
            st["payment_window_minutes"], st["verify_timeout_minutes"] = window, verify
            st["provider_low_balance_cents"] = low
        self.shop.db.update_settings(mutate)
        await admin_home(self.shop, interaction, edit=True)


# ── pending payments ────────────────────────────────────────────────────────


async def pending_screen(shop: "Shop", interaction: discord.Interaction) -> None:
    pending = shop.db.payments_with_status([sdb.REVIEW, sdb.CHECKING, sdb.AWAITING])
    pending.sort(key=lambda p: ({sdb.REVIEW: 0, sdb.CHECKING: 1, sdb.AWAITING: 2}[p["status"]], p["id"]))
    embed = discord.Embed(title="\U0001f4cb Pending payments", color=COLOR_ADMIN)
    if not pending:
        embed.description = "Nothing pending. \U0001f389"
    else:
        lines = [f"**{p['status']}** `{p['code']}` <@{p['user_id']}> {fmt(p['charge_cents'])} "
                 f"{shop.method_label(p['method'])} · <t:{int(p['created_at'])}:R>" for p in pending[:25]]
        embed.description = "\n".join(lines)[:4000]
    view = AdminView(shop)
    if pending:
        view.add_item(PendingSelect(shop, pending[:25]))
    view.add_item(BackButton(shop))
    await _render(interaction, embed, view, edit=True)


class PendingSelect(discord.ui.Select):
    def __init__(self, shop: "Shop", pending: list[dict]):
        options = [discord.SelectOption(label=f"{p['code']} · {fmt(p['charge_cents'])} · {p['status']}",
                                        description=f"{shop.method_label(p['method'])} · user {p['user_id']}", value=str(p["id"]))
                   for p in pending]
        super().__init__(placeholder="Open a payment to approve / deny…", options=options)
        self.shop = shop

    async def callback(self, interaction: discord.Interaction):
        p = self.shop.db.get_payment(int(self.values[0]))
        await interaction.response.send_message(embed=payment_detail_embed(self.shop, p),
                                                view=_shop_mod().review_view(p["id"], p["amount_cents"], p.get("kind") == sdb.KIND_DIRECT), ephemeral=True)


# ── stats ───────────────────────────────────────────────────────────────────


async def stats_screen(shop: "Shop", interaction: discord.Interaction) -> None:
    embed = discord.Embed(title="\U0001f4ca Stats", color=COLOR_ADMIN)
    now = time.time()
    for label, since in (("Last 24 hours", now - 86400), ("Last 7 days", now - 7 * 86400),
                         ("Last 30 days", now - 30 * 86400), ("All time", 0)):
        st = shop.db.stats_since(since)
        o = st["orders"]
        topups = " · ".join(f"{shop.method_label(m)} {fmt(v['credited'])} ({v['count']})" for m, v in st["topups"].items()) or "none"
        embed.add_field(
            name=label,
            value=(f"Top ups: {topups}\nOrders: {o['n']} ({o['items']} items) · revenue {fmt(o['revenue'])} "
                   f"· cost {fmt(o['cost'])} · **profit {fmt(o['revenue'] - o['cost'])}**\n"
                   f"/prinpayments: {fmt(st['direct']['received'])} ({st['direct']['n']})")[:1024],
            inline=False,
        )
    embed.add_field(name="Customer wallets (owed)", value=fmt(shop.db.total_wallet_liability()), inline=False)
    view = AdminView(shop)
    view.add_item(BackButton(shop))
    await _render(interaction, embed, view, edit=True)


# ═══════════════════════════════════════════════════════════════════════════
# Slash commands
# ═══════════════════════════════════════════════════════════════════════════


class AdminResendButton(discord.ui.Button):
    def __init__(self, shop: "Shop", order_id: int):
        super().__init__(label="Resend to customer", emoji="\U0001f4ec", style=discord.ButtonStyle.primary)
        self.shop, self.order_id = shop, order_id

    async def callback(self, interaction: discord.Interaction):
        if await _deny(interaction):
            return
        order = self.shop.db.get_order(self.order_id)
        user = await self.shop.fetch_user(order["user_id"])
        await interaction.response.defer(ephemeral=True, thinking=True)
        where = await self.shop.deliver(user, order) if user else "failed"
        await interaction.followup.send("\U0001f4ec Sent." if where == "dm" else "❌ Couldn't DM the customer.", ephemeral=True)


def setup(bot: commands.Bot, shop: "Shop") -> None:
    def admin_command(name: str, description: str):
        def wrap(func):
            func = app_commands.default_permissions(administrator=True)(func)
            func = app_commands.allowed_installs(guilds=True, users=True)(func)
            func = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(func)
            return bot.tree.command(name=name, description=description)(func)
        return wrap

    @admin_command("providers", "Check balances and routing or set subtotal cap and minimum profit")
    async def providers_cmd(interaction: discord.Interaction, subtotal_dollars: app_commands.Range[int, 1, 200] = None,
                            service: str = None, margin_cents: app_commands.Range[int, 0, 10000] = None,
                            automatic: bool = None):
        if await _deny(interaction):
            return
        services = shop.settings()["services"]
        if (service and service not in services) or (margin_cents is not None and not service) or (
                automatic is not None and service not in sdb.SWITCHABLE):
            return await interaction.response.send_message("Use a service key for a margin or a primary restaurant key for routing.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        def change(st):
            if subtotal_dollars is not None:
                st["food_cap"] = subtotal_dollars * 100
            if margin_cents is not None:
                for offer in st["services"][service]["offers"].values():
                    offer["margin_cents"] = margin_cents
            if automatic is not None:
                st["services"][service]["auto_route"] = automatic
        if any(v is not None for v in (subtotal_dollars, margin_cents, automatic)):
            shop.db.update_settings(change)
        await shop.balances.read_all()
        settings = shop.settings()
        e = shop.balances.embed()
        e.title = "Provider dashboard"
        e.add_field(name="Food subtotal cap", value=fmt(settings.get("food_cap", 10000)))
        e.add_field(name="Woolix credit", value="$0.2375")
        if shop.nova.configured:
            e.add_field(name="Nova slots in use (local)", value=f"{shop.nova.open_count()}/3")
            if getattr(shop.nova.client, "max_subtotal", None):
                e.add_field(name="Nova account cap", value=fmt(shop.nova.provider_limit()))
        for provider in ("nova", "woolix", "otp"):
            rows = []
            for key, svc in settings["services"].items():
                if (svc.get("provider") or "otp") != provider or (service and key != service):
                    continue
                routing = "auto" if key in sdb.SWITCHABLE and svc.get("auto_route", not svc.get("provider_choice")) else "fixed"
                margin = max((o.get("margin_cents", 0) for o in svc["offers"].values()), default=0)
                rows.append(f"{key} / {routing} / {fmt(margin)}" + ("" if svc["enabled"] else " / off"))
            if rows:
                e.add_field(name=f"{provider} / routing / minimum profit", value="\n".join(rows)[:1024], inline=False)
        await interaction.followup.send(embed=e, ephemeral=True)

    @admin_command("shopadmin", "Shop admin dashboard: pricing, services, payment methods, pending payments, stats")
    async def shopadmin_cmd(interaction: discord.Interaction):
        if await _deny(interaction):
            return
        await admin_home(shop, interaction, edit=False)

    @admin_command("balance", "Show a customer's wallet balance and recent activity")
    @app_commands.describe(user="Customer")
    async def balance_cmd(interaction: discord.Interaction, user: discord.User):
        if await _deny(interaction):
            return
        bal = shop.db.get_balance(user.id)
        e = discord.Embed(title=f"\U0001f45b {user}", description=f"Balance: **{fmt(bal)}**", color=COLOR_ADMIN)
        ledger = shop.db.ledger_for(user.id, 15)
        if ledger:
            lines = [f"`{'+' if r['delta_cents'] >= 0 else ''}{fmt(r['delta_cents'])}` → {fmt(r['balance_after_cents'])} "
                     f"{r['kind']} {r['note'] or ''} <t:{int(r['created_at'])}:R>" for r in ledger]
            e.add_field(name="Ledger", value="\n".join(lines)[:1024], inline=False)
        payments = shop.db.payments_for_user(user.id, 5)
        if payments:
            e.add_field(name="Recent top ups", value="\n".join(
                f"`{p['code']}` {fmt(p['charge_cents'])} {shop.method_label(p['method'])} **{p['status']}**" for p in payments), inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    async def _notify_adjust(user: discord.User, delta: int, new: int, note: str | None) -> None:
        e = discord.Embed(title="\U0001f45b Wallet updated",
                          description=f"Staff adjusted your wallet by **{'+' if delta >= 0 else ''}{fmt(delta)}**.",
                          color=COLOR_OK if delta >= 0 else COLOR_ERR)
        e.add_field(name="New balance", value=fmt(new))
        if note:
            e.add_field(name="Note", value=note[:1024], inline=False)
        await shop.dm(user.id, embed=e)

    @admin_command("setbalance", "Set a customer's wallet balance")
    @app_commands.describe(user="Customer", amount="New balance in USD, e.g. 10 or 7.50", note="Reason (shown to the customer)",
                           notify="DM the customer about the change (default: yes)")
    async def setbalance_cmd(interaction: discord.Interaction, user: discord.User, amount: str,
                             note: Optional[str] = None, notify: bool = True):
        if await _deny(interaction):
            return
        cents = parse_money(amount)
        if cents is None:
            return await interaction.response.send_message("Invalid amount.", ephemeral=True)
        old = shop.db.get_balance(user.id)
        shop.db.set_balance(user.id, cents, actor_id=interaction.user.id, note=note)
        await interaction.response.send_message(f"Set {user.mention}'s balance: {fmt(old)} → **{fmt(cents)}**.", ephemeral=True)
        if notify and cents != old:
            await _notify_adjust(user, cents - old, cents, note)
        await shop.log(f"\U0001f6e0️ {interaction.user.mention} set <@{user.id}> balance {fmt(old)} → {fmt(cents)} ({note or 'no note'})")

    @admin_command("addbalance", "Add to (or subtract from) a customer's wallet")
    @app_commands.describe(user="Customer", amount="USD to add; prefix with - to subtract, e.g. -2.50",
                           note="Reason (shown to the customer)", notify="DM the customer about the change (default: yes)")
    async def addbalance_cmd(interaction: discord.Interaction, user: discord.User, amount: str,
                             note: Optional[str] = None, notify: bool = True):
        if await _deny(interaction):
            return
        raw = amount.strip()
        negative = raw.startswith("-")
        cents = parse_money(raw.removeprefix("-"))
        if not cents:
            return await interaction.response.send_message("Invalid amount.", ephemeral=True)
        delta = -cents if negative else cents
        new = shop.db.adjust_balance(user.id, delta, "admin_adjust", note=note, actor_id=interaction.user.id)
        if new is None:
            return await interaction.response.send_message(
                f"{user.mention} only has {fmt(shop.db.get_balance(user.id))}; use /setbalance to zero it.", ephemeral=True)
        await interaction.response.send_message(f"{'Added' if delta > 0 else 'Removed'} {fmt(abs(delta))}. "
                                                f"{user.mention} now has **{fmt(new)}**.", ephemeral=True)
        if notify:
            await _notify_adjust(user, delta, new, note)
        await shop.log(f"\U0001f6e0️ {interaction.user.mention} adjusted <@{user.id}> by {fmt(delta)} → {fmt(new)} ({note or 'no note'})")

    @admin_command("refund", "Refund an order back to the customer's wallet")
    @app_commands.describe(order_id="Order number (from /orders)", amount="USD to refund (default: everything not yet refunded)",
                           note="Reason (shown to the customer)")
    async def refund_cmd(interaction: discord.Interaction, order_id: int, amount: Optional[str] = None, note: Optional[str] = None):
        if await _deny(interaction):
            return
        cents = None
        if amount:
            cents = parse_money(amount)
            if not cents:
                return await interaction.response.send_message("Invalid amount.", ephemeral=True)
        result = shop.db.refund_order(order_id, cents, actor_id=interaction.user.id, note=note or "refund by staff")
        if result is None:
            return await interaction.response.send_message("Order not found.", ephemeral=True)
        refunded, new = result
        if refunded == 0:
            return await interaction.response.send_message("That order has already been fully refunded.", ephemeral=True)
        order = shop.db.get_order(order_id)
        await interaction.response.send_message(f"Refunded **{fmt(refunded)}** for order #{order_id} to <@{order['user_id']}> "
                                                f"(balance now {fmt(new)}).", ephemeral=True)
        e = discord.Embed(title="\U0001f4b8 Refund issued", color=COLOR_OK,
                          description=f"**{fmt(refunded)}** for order #{order_id} was refunded to your wallet.")
        e.add_field(name="New balance", value=fmt(new))
        if note:
            e.add_field(name="Note", value=note[:1024], inline=False)
        await shop.dm(order["user_id"], embed=e)
        await shop.log(f"\U0001f4b8 {interaction.user.mention} refunded {fmt(refunded)} for order #{order_id} (<@{order['user_id']}>)")

    @admin_command("orders", "List a customer's orders, or show one order's details")
    @app_commands.describe(user="Customer", order_id="Optional: show this order's coupons")
    async def orders_cmd(interaction: discord.Interaction, user: discord.User, order_id: Optional[int] = None):
        if await _deny(interaction):
            return
        s = shop.settings()
        if order_id is not None:
            order = shop.db.get_order(order_id)
            if not order or order["user_id"] != user.id:
                return await interaction.response.send_message("Order not found for that user.", ephemeral=True)
            e = discord.Embed(title=f"Order #{order['id']} — {order['status']}", color=COLOR_ADMIN)
            svc, _off = shop.offer_info(s, order["service"], order["offer"])
            placed_by = shop.db.order_provider(order)
            woolix = bool(svc and placed_by == "woolix")
            nova = bool(svc and placed_by == "nova")
            e.add_field(name="Item", value=(f"{order['qty']}× {svc['name']}" if woolix or nova
                                            else f"{order['qty']}× {order['service']} ${order['offer']} off"))
            e.add_field(name="Delivered", value=f"{order['delivered_qty']}/{order['qty']}")
            e.add_field(name="Paid", value=f"{fmt(order['total_cents'])} (refunded {fmt(order['refunded_cents'])})")
            e.add_field(name="Your cost", value=fmt(order["cost_cents"]))
            e.add_field(name="Created", value=f"<t:{int(order['created_at'])}:f>")
            if order.get("track_ids"):
                e.add_field(name="Woolix job IDs" if woolix else "Nova order IDs" if nova else "oh-my-otp track IDs", value="\n".join(f"`{t}`" for t in order["track_ids"])[:1024], inline=False)
            if order.get("error"):
                e.add_field(name="Error", value=order["error"][:1024], inline=False)
            if woolix:
                items = []
                for i, it in enumerate(order["items"], 1):
                    rc = it.get("receipt") or {}
                    ref = rc.get("pickup_number") or rc.get("order_id") or "?"
                    items.append(f"{i}. {it.get('store', '?')} - {it.get('item', '?')} - pickup `{ref}`")
            else:
                items = [f"{i}. exp {it.get('expiration', '?')} · ExtraCare `{it.get('extraCareNumber', '?')}` · "
                         f"[barcode]({it.get('barcode_url')})" for i, it in enumerate(order["items"], 1)]
            if items:
                e.add_field(name="Receipts" if woolix else "Coupons", value="\n".join(items)[:1024], inline=False)
            view = AdminView(shop)
            if order["delivered_qty"]:
                view.add_item(AdminResendButton(shop, order["id"]))
            return await interaction.response.send_message(embed=e, view=view, ephemeral=True)
        orders = shop.db.orders_for_user(user.id, 15)
        e = discord.Embed(title=f"\U0001f6d2 Orders for {user}", color=COLOR_ADMIN)
        if not orders:
            e.description = "No orders yet."
        else:
            lines = []
            for o in orders:
                svc, off = shop.offer_info(s, o["service"], o["offer"])
                lines.append(f"**#{o['id']}** {o['delivered_qty']}/{o['qty']}× {(svc or {}).get('name', o['service'])} "
                             f"{(off or {}).get('label', o['offer'])} · {fmt(o['total_cents'] - o['refunded_cents'])} "
                             f"· {o['status']} · <t:{int(o['created_at'])}:R>")
            e.description = "\n".join(lines)
            e.set_footer(text="Use /orders user order_id:<n> for coupon details")
        await interaction.response.send_message(embed=e, ephemeral=True)

    @admin_command("stock", "Live oh-my-otp stock, prices and margins")
    async def stock_cmd(interaction: discord.Interaction):
        if await _deny(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        s = shop.settings()
        stocks = {key: await shop.get_stock(key, max_age=0) for key in s["services"]}
        e = discord.Embed(title="\U0001f4e6 Stock", color=COLOR_ADMIN, description=offers_table(shop, stocks)[:4000])
        if shop.stock_error:
            e.add_field(name="\u26a0\ufe0f Stock check failed", value=shop.stock_error[:1024], inline=False)
        try:
            bal = await shop.otp.balance()
            e.add_field(name="oh-my-otp balance", value=f"${bal:.2f}")
        except Exception as exc:
            msg = exc.message if isinstance(exc, OTPError) else f"{type(exc).__name__}: {exc}"
            e.add_field(name="oh-my-otp balance", value=f"⚠️ {msg[:200]}")
        await interaction.followup.send(embed=e, ephemeral=True)

    @admin_command("payment", "Look up a top up by its code and approve / deny it")
    @app_commands.describe(code="Payment code, e.g. ZR-K7Q3PM")
    async def payment_cmd(interaction: discord.Interaction, code: str):
        if await _deny(interaction):
            return
        code = code.strip().upper()
        if not code.startswith("ZR-") and code.startswith("ZR"):
            code = "ZR-" + code[2:]
        p = shop.db.get_payment_by_code(code)
        if not p:
            return await interaction.response.send_message("No payment with that code.", ephemeral=True)
        view = _shop_mod().review_view(p["id"], p["amount_cents"], p.get("kind") == sdb.KIND_DIRECT) if p["status"] != sdb.COMPLETED else discord.utils.MISSING
        await interaction.response.send_message(embed=payment_detail_embed(shop, p), view=view, ephemeral=True)
