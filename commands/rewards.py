"""Phase 10: Customer /rewards command and owner /rewardsadmin configuration commands.

All financial rewards and discounts default to OFF until explicitly enabled by the owner.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils.retention import is_happy_hour_now, retention_settings, validate_promo
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.rewards")


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def rewards_embed(shop: "Shop", user: discord.abc.User, *, is_vip: bool = False) -> discord.Embed:
    shop_mod = _shop_mod()
    s = shop.settings()
    r = retention_settings(s)
    stats = shop.db.user_stats(user.id)
    ref_stats = shop.db.referral_stats(user.id)
    bal = shop.db.get_balance(user.id)

    e = discord.Embed(title="\U0001f381 Rewards & Savings", color=shop_mod.COLOR_SHOP)
    e.add_field(name="\U0001f45b Wallet balance", value=f"**{fmt(bal)}**", inline=True)
    e.add_field(name="\U0001f4b0 Lifetime savings", value=f"**{fmt(stats['savings_cents'])}**", inline=True)
    e.add_field(name="\U0001f4e6 Delivered orders", value=str(stats["delivered_orders"]), inline=True)

    lines = []
    if r["loyalty_enabled"] and float(r["cashback_percent"]) > 0:
        lines.append(f"\u2728 **Cashback:** Earn **{float(r['cashback_percent']):g}%** back on delivered orders "
                     f"(earned so far: **{fmt(stats['cashback_cents'])}**)")
    else:
        lines.append("\u2728 **Cashback:** Not active right now.")

    if is_happy_hour_now(s):
        lines.append(f"\U0001f389 **Happy Hour is live!** **{float(r['happy_hour_percent']):g}% off** eligible items.")
    elif r["happy_hour_enabled"] and float(r["happy_hour_percent"]) > 0:
        lines.append(f"\U0001f552 **Happy Hour:** {float(r['happy_hour_percent']):g}% off "
                     f"({int(r['happy_hour_start_hour']):02d}:00–{int(r['happy_hour_end_hour']):02d}:00 ET).")

    if r["vip_enabled"] and is_vip and float(r["vip_discount_percent"]) > 0:
        lines.append(f"\U0001f451 **VIP Member:** **{float(r['vip_discount_percent']):g}% off** eligible orders.")

    e.add_field(name="Perks", value="\n".join(lines), inline=False)

    if r["referral_enabled"] and (r["referral_referrer_cents"] > 0 or r["referral_referee_cents"] > 0):
        my_code = shop.db.get_or_create_referral_code(user.id)
        saved_inv = shop.db.get_referral_invite(user.id)
        link_line = (
            f"Your invite link: https://discord.gg/{saved_inv['invite_code']}\n"
            if saved_inv
            else "Press **Get My Invite Link** below to generate your personal invite link!\n"
        )
        e.add_field(
            name="\U0001f91d Referrals",
            value=(
                f"{link_line}"
                f"Backup code: `{my_code}` *(if a friend was already in the server)*\n"
                f"You get **{fmt(r['referral_referrer_cents'])}** and friends get "
                f"**{fmt(r['referral_referee_cents'])}** after their first order "
                f"(min {fmt(r['referral_min_order_cents'])}).\n"
                f"Referred: {ref_stats['rewarded']}/{ref_stats['total']} rewarded · "
                f"Earned: **{fmt(ref_stats['earnings_cents'])}**"
            ),
            inline=False,
        )
    else:
        e.add_field(name="\U0001f91d Referrals", value="Referral rewards aren't active yet.", inline=False)

    return e


async def show_rewards(shop: "Shop", interaction: discord.Interaction, *, edit: bool = False) -> None:
    shop_mod = _shop_mod()
    is_vip = shop.is_vip(interaction.user, interaction.guild)
    embed = rewards_embed(shop, interaction.user, is_vip=is_vip)
    view = shop_mod.ShopView()
    r = retention_settings(shop.settings())
    if r["referral_enabled"] and (r["referral_referrer_cents"] > 0 or r["referral_referee_cents"] > 0):
        view.add_item(GetInviteLinkButton())
    if r["referral_enabled"] and not shop.db.get_referral_for_referee(interaction.user.id) and shop.db.count_orders_for_user(interaction.user.id) == 0:
        view.add_item(ReferralCodeButton())
    view.add_item(RedeemPromoButton())
    view.add_item(shop_mod.NavButton("Shop", "shop", emoji="\U0001f6d2"))
    view.add_item(shop_mod.NavButton("Wallet", "wallet", emoji="\U0001f45b"))
    await shop._show(interaction, edit=edit, embed=embed, view=view)


class GetInviteLinkButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Get My Invite Link", emoji="\U0001f517", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        shop = _shop_mod().get_shop()
        r = retention_settings(shop.settings())
        if not r["referral_enabled"]:
            return await interaction.response.send_message("Referrals aren't active right now.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        url, err = await shop.referrals.get_or_create_invite(interaction.user.id, interaction.guild)
        if err or not url:
            return await interaction.followup.send(f"\u274c {err or 'Could not create invite link.'}", ephemeral=True)
        await interaction.followup.send(
            f"\U0001f517 **Your personal referral invite link:**\n{url}\n\n"
            f"Share this link with friends! Anyone who joins with it is automatically linked to you — "
            f"you get **{fmt(r['referral_referrer_cents'])}** and they get **{fmt(r['referral_referee_cents'])}** "
            f"after their first delivered order (**{fmt(r['referral_min_order_cents'])}+**).",
            ephemeral=True,
        )


class ReferralCodeButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Enter Referral Code", emoji="\U0001f91d", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReferralCodeModal())


class ReferralCodeModal(discord.ui.Modal, title="Apply a referral code"):
    code = discord.ui.TextInput(label="Friend's referral code", placeholder="e.g. REF-AB12CD", max_length=20)

    async def on_submit(self, interaction: discord.Interaction):
        shop = _shop_mod().get_shop()
        r = retention_settings(shop.settings())
        if not r["referral_enabled"]:
            return await interaction.response.send_message("Referrals aren't active right now.", ephemeral=True)
        ok, msg = shop.db.link_referral(interaction.user.id, self.code.value)
        await interaction.response.send_message(("\u2705 " if ok else "\u274c ") + msg, ephemeral=True)


class RedeemPromoButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Redeem Wallet Code", emoji="\U0001f39f\ufe0f", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RedeemPromoModal())


class RedeemPromoModal(discord.ui.Modal, title="Redeem a wallet credit code"):
    code = discord.ui.TextInput(label="Promo code", placeholder="e.g. WELCOME5", max_length=32)

    async def on_submit(self, interaction: discord.Interaction):
        shop = _shop_mod().get_shop()
        promo, err = validate_promo(shop.db, self.code.value, interaction.user.id, None, 0, allow_wallet_credit=True)
        if err or not promo:
            return await interaction.response.send_message(f"\u274c {err or 'Invalid code.'}", ephemeral=True)
        res = shop.db.redeem_wallet_promo(promo["code"], interaction.user.id)
        if not res:
            return await interaction.response.send_message("\u274c That code couldn't be redeemed.", ephemeral=True)
        credited, new_bal = res
        await interaction.response.send_message(
            f"\u2705 Redeemed `{promo['code']}`! Added **{fmt(credited)}** to your wallet. New balance: **{fmt(new_bal)}**.",
            ephemeral=True,
        )
        await shop.log(f"\U0001f39f\ufe0f Promo `{promo['code']}` redeemed by <@{interaction.user.id}> (+{fmt(credited)})")


def setup(bot: commands.Bot, shop: "Shop") -> None:
    from commands.shop_admin import _deny

    @bot.tree.command(name="rewards", description="View your lifetime savings, loyalty perks, referrals, and redeem codes")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def rewards_cmd(interaction: discord.Interaction):
        await _shop_mod().run_safely(interaction, show_rewards(shop, interaction))

    group = app_commands.Group(
        name="rewardsadmin",
        description="Configure loyalty cashback, referrals, happy hour, VIP pricing, and promo codes",
        default_permissions=discord.Permissions(administrator=True),
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
    )

    @group.command(name="status", description="Show current rewards and promo settings")
    async def status_cmd(interaction: discord.Interaction):
        if await _deny(interaction):
            return
        r = retention_settings(shop.settings())
        e = discord.Embed(title="\U0001f381 Rewards & Retention Settings", color=0x2B2D31)
        e.add_field(
            name="Loyalty cashback",
            value=(f"{'\u2705 ON' if r['loyalty_enabled'] else '\U0001f6ab OFF'} · "
                   f"{float(r['cashback_percent']):g}% · min profit {fmt(r['cashback_min_profit_cents'])}"),
            inline=False,
        )
        e.add_field(
            name="Referrals",
            value=(f"{'\u2705 ON' if r['referral_enabled'] else '\U0001f6ab OFF'} · "
                   f"referrer {fmt(r['referral_referrer_cents'])} · friend {fmt(r['referral_referee_cents'])} · "
                   f"min order {fmt(r['referral_min_order_cents'])}"),
            inline=False,
        )
        e.add_field(
            name="Happy Hour",
            value=(f"{'\u2705 ON' if r['happy_hour_enabled'] else '\U0001f6ab OFF'} · "
                   f"{float(r['happy_hour_percent']):g}% · {int(r['happy_hour_start_hour']):02d}:00–"
                   f"{int(r['happy_hour_end_hour']):02d}:00 ET · "
                   f"services: {', '.join(r['happy_hour_services']) or 'all'}"),
            inline=False,
        )
        e.add_field(
            name="VIP pricing",
            value=(f"{'\u2705 ON' if r['vip_enabled'] else '\U0001f6ab OFF'} · "
                   f"role: {('<@&' + r['vip_role_id'] + '>') if r['vip_role_id'] else 'not set'} · "
                   f"{float(r['vip_discount_percent']):g}% off"),
            inline=False,
        )
        e.add_field(name="Max combined discount cap", value=f"{float(r['max_total_discount_percent']):g}%", inline=True)
        promos = shop.db.list_promos()
        e.add_field(name="Promo codes", value=f"{sum(1 for p in promos if p['active'])} active / {len(promos)} total", inline=True)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @group.command(name="loyalty", description="Configure loyalty wallet cashback")
    async def loyalty_cmd(
        interaction: discord.Interaction,
        enabled: bool,
        percent: app_commands.Range[float, 0.0, 25.0] = 0.0,
        min_profit_cents: app_commands.Range[int, 0, 5000] = 25,
    ):
        if await _deny(interaction):
            return
        def mutate(st):
            st.setdefault("retention", {}).update(
                loyalty_enabled=enabled, cashback_percent=float(percent), cashback_min_profit_cents=int(min_profit_cents)
            )
        shop.db.update_settings(mutate)
        await interaction.response.send_message(
            f"\u2705 Loyalty cashback {'enabled' if enabled else 'disabled'}: **{percent:g}%** (min profit {fmt(min_profit_cents)}).",
            ephemeral=True,
        )

    @group.command(name="referral", description="Configure referral rewards")
    async def referral_cmd(
        interaction: discord.Interaction,
        enabled: bool,
        referrer_cents: app_commands.Range[int, 0, 2000] = 0,
        referee_cents: app_commands.Range[int, 0, 2000] = 0,
        min_order_cents: app_commands.Range[int, 0, 10000] = 300,
    ):
        if await _deny(interaction):
            return
        def mutate(st):
            st.setdefault("retention", {}).update(
                referral_enabled=enabled,
                referral_referrer_cents=int(referrer_cents),
                referral_referee_cents=int(referee_cents),
                referral_min_order_cents=int(min_order_cents),
            )
        shop.db.update_settings(mutate)
        await interaction.response.send_message(
            f"\u2705 Referrals {'enabled' if enabled else 'disabled'}: referrer {fmt(referrer_cents)}, "
            f"friend {fmt(referee_cents)}, min order {fmt(min_order_cents)}.",
            ephemeral=True,
        )

    @group.command(name="happyhour", description="Configure scheduled happy hour discount (Eastern time)")
    async def happyhour_cmd(
        interaction: discord.Interaction,
        enabled: bool,
        percent: app_commands.Range[float, 0.0, 25.0] = 0.0,
        start_hour: app_commands.Range[int, 0, 23] = 14,
        end_hour: app_commands.Range[int, 0, 23] = 17,
        services: Optional[str] = None,
    ):
        if await _deny(interaction):
            return
        svc_list = [s.strip() for s in (services or "").split(",") if s.strip()]
        def mutate(st):
            st.setdefault("retention", {}).update(
                happy_hour_enabled=enabled,
                happy_hour_percent=float(percent),
                happy_hour_start_hour=int(start_hour),
                happy_hour_end_hour=int(end_hour),
                happy_hour_services=svc_list,
            )
        shop.db.update_settings(mutate)
        await interaction.response.send_message(
            f"\u2705 Happy Hour {'enabled' if enabled else 'disabled'}: **{percent:g}%** off "
            f"{start_hour:02d}:00–{end_hour:02d}:00 ET ({', '.join(svc_list) or 'all services'}).",
            ephemeral=True,
        )

    @group.command(name="vip", description="Configure role-based VIP discount")
    async def vip_cmd(
        interaction: discord.Interaction,
        enabled: bool,
        role: Optional[discord.Role] = None,
        percent: app_commands.Range[float, 0.0, 25.0] = 0.0,
    ):
        if await _deny(interaction):
            return
        def mutate(st):
            st.setdefault("retention", {}).update(
                vip_enabled=enabled,
                vip_role_id=str(role.id) if role else st.get("retention", {}).get("vip_role_id", ""),
                vip_discount_percent=float(percent),
            )
        shop.db.update_settings(mutate)
        await interaction.response.send_message(
            f"\u2705 VIP pricing {'enabled' if enabled else 'disabled'}: **{percent:g}%** off"
            + (f" for {role.mention}" if role else ""),
            ephemeral=True,
        )

    @group.command(name="promo_add", description="Create or update a promo code")
    async def promo_add_cmd(
        interaction: discord.Interaction,
        code: str,
        kind: Literal["percent", "fixed_cents", "wallet_credit"],
        value: app_commands.Range[int, 1, 5000],
        min_order_cents: app_commands.Range[int, 0, 50000] = 0,
        max_discount_cents: app_commands.Range[int, 0, 10000] = 0,
        max_uses: app_commands.Range[int, 0, 100000] = 0,
        per_user: app_commands.Range[int, 0, 100] = 1,
        expires_days: app_commands.Range[int, 0, 365] = 0,
        services: Optional[str] = None,
    ):
        if await _deny(interaction):
            return
        if kind == "percent" and value > 50:
            return await interaction.response.send_message("Percent discounts are capped at 50%.", ephemeral=True)
        norm = code.strip().upper()
        if not norm.replace("-", "").replace("_", "").isalnum() or len(norm) > 32:
            return await interaction.response.send_message("Use letters, numbers, `-` or `_` (max 32 chars).", ephemeral=True)
        expires_at = (time.time() + expires_days * 86400) if expires_days > 0 else None
        svc_list = [s.strip() for s in (services or "").split(",") if s.strip()]
        p = shop.db.upsert_promo(
            norm, kind, value, min_order_cents=min_order_cents, max_discount_cents=max_discount_cents,
            max_uses=max_uses, per_user_limit=per_user, services=svc_list, expires_at=expires_at,
            active=True, created_by=interaction.user.id,
        )
        desc = f"{p['value']}% off" if kind == "percent" else f"{fmt(p['value'])} {'credit' if kind == 'wallet_credit' else 'off'}"
        await interaction.response.send_message(f"\u2705 Promo `{p['code']}` saved: **{desc}**.", ephemeral=True)

    @group.command(name="promo_remove", description="Delete a promo code")
    async def promo_remove_cmd(interaction: discord.Interaction, code: str):
        if await _deny(interaction):
            return
        ok = shop.db.delete_promo(code)
        await interaction.response.send_message(
            f"\u2705 Deleted promo `{code.strip().upper()}`." if ok else "Promo code not found.",
            ephemeral=True,
        )

    @group.command(name="promo_list", description="List all promo codes")
    async def promo_list_cmd(interaction: discord.Interaction):
        if await _deny(interaction):
            return
        promos = shop.db.list_promos()
        if not promos:
            return await interaction.response.send_message("No promo codes yet.", ephemeral=True)
        lines = []
        for p in promos[:25]:
            val = f"{p['value']}%" if p["kind"] == "percent" else fmt(p["value"])
            lim = f"{p['uses']}/{p['max_uses']}" if p["max_uses"] else str(p["uses"])
            state = "\u2705" if p["active"] else "\U0001f6ab"
            lines.append(f"{state} `{p['code']}` · {p['kind']} {val} · uses {lim}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    bot.tree.add_command(group)
