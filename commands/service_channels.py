"""One channel per service, each with its own embed and buttons.

``/shopchannels setup category_id:<id>`` creates a read-only text channel under that category for every enabled
oh-my-otp, Nova and pickup-restaurant service (optionally the free Woolix items and disabled services too) and posts a service message with
**Buy / Order**, **Top Up** and **Wallet** buttons. Running it again adds channels for newly enabled services and
reuses the ones that already exist. The messages refresh with the main shop message (prices, stock, open/closed).

Channel -> message ids live in the shop DB (kv ``service_channels``), and the buttons survive restarts:
Buy is a dynamic item keyed by the service, Top Up / Wallet reuse the dashboard's persistent custom ids.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils import shop_db as sdb
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.channels")

KV_KEY = "service_channels"
PROVIDER_LABELS = {"otp": "oh-my-otp", "nova": "Nova", "woolix": "Woolix"}


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def provider_of(svc: dict) -> str:
    return svc.get("provider") or "otp"


def channel_name(svc: dict) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", svc["name"].lower().replace("'", "")).strip("-") or "service"
    emoji = svc.get("emoji") or ""
    return f"{emoji}・{slug}" if emoji else slug


class ServiceChannels:
    def __init__(self, shop: "Shop"):
        self.shop = shop
        self._fingerprints: dict[str, str] = {}

    # ── stored mapping ─────────────────────────────────────────────────

    def mapping(self) -> dict[str, dict]:
        data = self.shop.db.kv_get(KV_KEY) or {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        self.shop.db.kv_set(KV_KEY, data)

    def channel_for(self, key: str) -> int | None:
        entry = self.mapping().get(key)
        return int(entry["channel_id"]) if entry and entry.get("channel_id") else None

    # ── content ───────────────────────────────────────────────────────

    def available(self, key: str, svc: dict) -> bool:
        s = self.shop.settings()
        return bool(s["shop_open"] and svc.get("enabled") and self.shop.service_ready(key, svc)
                    and any(o.get("enabled") for o in svc.get("offers", {}).values()))

    async def embed_for(self, key: str) -> discord.Embed:
        shop_mod = _shop_mod()
        s = self.shop.settings()
        svc = s["services"][key]
        e = discord.Embed(title=f"{svc.get('emoji', '')} {svc['name']}".strip(), color=shop_mod.COLOR_SHOP)
        desc = svc.get("description", "")
        if not s["shop_open"]:
            e.description = f"{desc}\n\n\U0001f534 **The shop is temporarily closed.** Check back soon!"
            e.color = shop_mod.COLOR_ERR
            return e
        if not self.available(key, svc):
            e.description = f"{desc}\n\n\U0001f6ab **Not available right now.** Check back soon!"
            e.color = shop_mod.COLOR_WARN
            return e
        provider = provider_of(svc)
        if provider == "nova":
            from commands.nova_shop import price_text
            e.description = desc
            e.add_field(name="\U0001f4b2 Price", value=price_text(svc)[:1024], inline=False)
            e.add_field(name="How it works", value=self.shop.nova.how_to_text(key), inline=False)
            e.add_field(name="\U0001f6d2 Cart site", value=f"[Build your cart here]({_nova_cart_site()})", inline=False)
        elif key == "habit":
            from commands.nova_shop import price_text
            e.description = desc
            e.add_field(name="\U0001f4b2 Price", value=price_text(svc), inline=False)
            e.add_field(name="How it works", value="**1.** Press **Order** and enter your ZIP code\n"
                                                   "**2.** Choose your store and menu item\n"
                                                   "**3.** Confirm the price — your pickup details arrive in your DMs", inline=False)
        elif key == "cheesecake":
            e.description = desc
            prices = sorted(o["price_cents"] for o in svc["offers"].values() if o.get("enabled"))
            e.add_field(name="\U0001f4b2 Price", value=f"**{fmt(prices[0])}** (slice + qualifying extra)" if prices else "—", inline=False)
            e.add_field(name="How it works", value="**1.** Press **Order** and enter your ZIP code\n"
                                                   "**2.** Pick a bakery/restaurant and slice + qualifying extra\n"
                                                   "**3.** We verify the live offer price before charging — pickup details arrive in your DMs", inline=False)
        elif provider == "woolix" and any(o.get("percent") is not None for o in svc["offers"].values()):
            from commands.nova_shop import price_text   # Woolix Food Pickup: a cart code, priced as a share
            e.description = desc
            e.add_field(name="\U0001f4b2 Price", value=price_text(svc), inline=False)
            e.add_field(name="How it works", value="**1.** Press **Order** to get the order page link\n"
                                                   "**2.** Pick your store and items there, then copy the cart code\n"
                                                   "**3.** Paste it, check the price and confirm. Your order number "
                                                   "arrives in your DMs", inline=False)
        elif provider == "woolix":
            e.description = desc
            prices = sorted(o["price_cents"] for o in svc["offers"].values() if o.get("enabled"))
            e.add_field(name="\U0001f4b2 Price", value=f"**{fmt(prices[0])}**" if len(set(prices)) == 1
                        else f"from **{fmt(prices[0])}**", inline=False)
            e.add_field(name="How it works", value="**1.** Press **Order** and enter your ZIP code\n"
                                                   "**2.** Pick a store and confirm\n"
                                                   "**3.** Your pickup number arrives in your DMs", inline=False)
        else:
            stock = await self.shop.get_stock(key, max_age=120)
            e.description = desc
            e.add_field(name="\U0001f4b2 Prices", value=self.shop.catalog_text(svc, stock, hide_sold_out=True)[:1024],
                        inline=False)
            e.add_field(name="How it works", value="**1.** Press **Top Up** to add funds to your wallet\n"
                                                   "**2.** Press **Buy** and pick what you want\n"
                                                   "**3.** It arrives instantly in your DMs", inline=False)
        partner = sdb.partner_key(key)
        partner_channel = self.channel_for(partner) if partner else None
        partner_svc = s["services"].get(partner) if partner else None
        if partner_channel and partner_svc and self.available(partner, partner_svc):
            e.add_field(name="\U0001f501 Second option",
                        value=f"{svc['name']} is also in <#{partner_channel}> through a different ordering system. "
                              "If an order doesn't go through here, try it there.", inline=False)
        methods = " · ".join(shop_mod.method_with_emoji(k, m["label"]) for k, m in self.shop.enabled_methods(s))
        e.add_field(name="\U0001f4b3 Top up with", value=methods or "None available", inline=False)
        e.set_footer(text="Keep your DMs open so the bot can deliver your order. This message updates automatically.")
        return e

    def view_for(self, key: str) -> discord.ui.View:
        svc = self.shop.settings()["services"].get(key) or {}
        return ServiceChannelView(key, label="Buy" if provider_of(svc) == "otp" else "Order",
                                  disabled=not self.available(key, svc))

    # ── setup / refresh / remove ──────────────────────────────────────

    def candidates(self, *, include_food: bool, include_disabled: bool) -> list[str]:
        """oh-my-otp, Nova and the pickup restaurants (cart-code services) by default; the free Woolix items too
        with ``include_food``."""
        s = self.shop.settings()

        def wanted(v: dict) -> bool:
            p = provider_of(v)
            if p in ("otp", "nova"):
                return True
            return p == "woolix" and (include_food or any(o.get("percent") is not None for o in v["offers"].values()))
        return sdb.pair_order([k for k, v in s["services"].items()
                               if wanted(v) and (include_disabled or v.get("enabled"))])

    async def setup(self, category: discord.CategoryChannel, keys: list[str]) -> list[str]:
        """Create (or reuse) a channel per service and post its message. Returns a line per service."""
        guild = category.guild
        data = self.mapping()
        report = []
        overwrites = dict(category.overwrites)
        everyone = overwrites.get(guild.default_role, discord.PermissionOverwrite())
        everyone.update(send_messages=False, create_public_threads=False, create_private_threads=False,
                        add_reactions=False)
        overwrites[guild.default_role] = everyone
        overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                                           read_message_history=True)
        for key in keys:
            svc = self.shop.settings()["services"][key]
            channel = None
            entry = data.get(key) or {}
            if entry.get("channel_id"):
                channel = guild.get_channel(int(entry["channel_id"]))
            created = False
            if channel is None:
                channel = await guild.create_text_channel(
                    channel_name(svc), category=category, overwrites=overwrites,
                    topic=f"{svc['name']}: {svc.get('description', '')}"[:1024],
                    reason="Shop: service channel")
                created = True
                entry = {"channel_id": channel.id}
                await self._place_after_partner(guild, key, channel, data)
            msg = await self._post_or_edit(channel, key, entry.get("message_id"))
            data[key] = {"channel_id": channel.id, "message_id": msg.id}
            self._save(data)
            report.append(f"{'➕ created' if created else '♻️ updated'} {channel.mention} ({svc['name']})")
        return report

    async def _place_after_partner(self, guild: discord.Guild, key: str, channel: discord.TextChannel,
                                   data: dict) -> None:
        """Put a new "2" channel right under its main one (and a new main one right above its 2)."""
        partner = sdb.partner_key(key)
        entry = data.get(partner) if partner else None
        other = guild.get_channel(int(entry["channel_id"])) if entry and entry.get("channel_id") else None
        if other is None or not hasattr(other, "move") or getattr(other, "category", None) != channel.category:
            return
        try:
            if key in sdb.ALT_OF:
                await channel.move(after=other, reason="Shop: keep a restaurant's two channels together")
            else:
                await channel.move(before=other, reason="Shop: keep a restaurant's two channels together")
        except discord.HTTPException as exc:
            logger.warning("Couldn't move the %s channel next to %s: %s", key, partner, exc)

    async def _post_or_edit(self, channel: discord.TextChannel, key: str, message_id) -> discord.Message:
        embed = await self.embed_for(key)
        view = self.view_for(key)
        if message_id:
            try:
                msg = await channel.fetch_message(int(message_id))
                await msg.edit(embed=embed, view=view)
                self._fingerprints[key] = _fingerprint(embed, view)
                return msg
            except discord.NotFound:
                pass
        msg = await channel.send(embed=embed, view=view)
        self._fingerprints[key] = _fingerprint(embed, view)
        return msg

    async def refresh(self, *, force: bool = False) -> None:
        """Bring every service message up to date (called with the dashboard refresh). Edits only on change."""
        data = self.mapping()
        services = self.shop.settings()["services"]
        changed = False
        for key, entry in list(data.items()):
            if key not in services:
                continue
            try:
                channel = self.shop.bot.get_channel(int(entry["channel_id"]))
                if channel is None:
                    channel = await self.shop.bot.fetch_channel(int(entry["channel_id"]))
            except discord.NotFound:
                logger.info("Service channel for %s was deleted; forgetting it", key)
                data.pop(key)
                changed = True
                continue
            except discord.HTTPException as exc:
                logger.warning("Service channel %s unavailable: %s", key, exc)
                continue
            if key in sdb.ALT_OF and getattr(channel, "guild", None):
                target = channel.guild.get_channel(1584785078347767849)
                if isinstance(target, discord.CategoryChannel) and channel.category_id != target.id:
                    try:
                        await channel.edit(category=target, sync_permissions=False, reason="Separate alternate suppliers")
                    except discord.HTTPException as exc:
                        logger.warning("Cannot move alternate %s: %s", key, exc)
            embed = await self.embed_for(key)
            view = self.view_for(key)
            fp = _fingerprint(embed, view)
            if not force and fp == self._fingerprints.get(key):
                continue
            try:
                if not entry.get("message_id"):
                    raise LookupError("no message yet")
                await channel.get_partial_message(int(entry["message_id"])).edit(embed=embed, view=view)
            except (discord.NotFound, LookupError):
                msg = await channel.send(embed=embed, view=view)
                entry["message_id"] = msg.id
                changed = True
            except discord.HTTPException as exc:
                logger.warning("Updating the %s service message failed: %s", key, exc)
                continue
            self._fingerprints[key] = fp
        if changed:
            self._save(data)
        await self._sync_category_order(data)

    async def _sync_category_order(self, data: dict[str, dict]) -> None:
        """Keep disabled service channels at the bottom of their category and restore enabled ones to home order."""
        # Read raw DB settings so transient provider outages don't shuffle channels.
        raw_services = self.shop.db.get_settings()["services"]
        by_cat: dict[int, list[tuple[str, discord.TextChannel]]] = {}
        dirty = False

        for key, entry in list(data.items()):
            if key not in raw_services or not entry.get("channel_id"):
                continue
            ch = self.shop.bot.get_channel(int(entry["channel_id"]))
            if ch is None or not getattr(ch, "guild", None) or getattr(ch, "category_id", None) is None:
                continue
            pos = getattr(ch, "position", None)
            if not isinstance(pos, int):
                continue
            if "home_pos" not in entry or not isinstance(entry["home_pos"], int):
                entry["home_pos"] = pos
                dirty = True
            by_cat.setdefault(int(ch.category_id), []).append((key, ch))

        if dirty:
            self._save(data)

        for cat_id, items in by_cat.items():
            if len(items) < 2:
                continue
            items_sorted = sorted(items, key=lambda kc: kc[1].position)
            current_ids = [kc[0] for kc in items_sorted]
            enabled = [
                kc for kc in items_sorted
                if raw_services.get(kc[0], {}).get("enabled")
            ]
            disabled = [
                kc for kc in items_sorted
                if not raw_services.get(kc[0], {}).get("enabled")
            ]
            enabled.sort(key=lambda kc: (data[kc[0]].get("home_pos", kc[1].position), kc[1].position))
            disabled.sort(key=lambda kc: (data[kc[0]].get("home_pos", kc[1].position), kc[1].position))
            desired = enabled + disabled
            desired_ids = [kc[0] for kc in desired]
            if desired_ids == current_ids:
                continue
            # Keep non-service channels (e.g. goodies at the top of backup services) in their existing slots.
            slots = sorted(kc[1].position for kc in items_sorted)
            payload = [{"id": str(kc[1].id), "position": slots[i]} for i, kc in enumerate(desired)]
            guild = items_sorted[0][1].guild
            http = getattr(getattr(guild, "_state", None), "http", None)
            if http is None or not hasattr(http, "bulk_channel_update"):
                continue
            try:
                await http.bulk_channel_update(guild.id, payload, reason="Shop: move disabled channels to bottom")
                logger.info("Reordered %d service channel(s) in category %s", len(desired), cat_id)
            except discord.HTTPException as exc:
                logger.warning("Could not reorder service channels in category %s: %s", cat_id, exc)

    async def remove(self, keys: list[str] | None = None) -> list[str]:
        data = self.mapping()
        report = []
        for key in list(keys if keys is not None else data):
            entry = data.pop(key, None)
            if not entry:
                continue
            try:
                channel = self.shop.bot.get_channel(int(entry["channel_id"])) or \
                    await self.shop.bot.fetch_channel(int(entry["channel_id"]))
                await channel.delete(reason="Shop: service channel removed")
                report.append(f"\U0001f5d1️ deleted #{channel.name}")
            except discord.NotFound:
                report.append(f"(channel for {key} was already gone)")
            except discord.HTTPException as exc:
                data[key] = entry
                report.append(f"❌ couldn't delete the {key} channel: {exc}")
            self._fingerprints.pop(key, None)
        self._save(data)
        return report


def _fingerprint(embed: discord.Embed, view: discord.ui.View) -> str:
    d = embed.to_dict()
    d.pop("timestamp", None)
    d["_view"] = [(getattr(i, "label", None), getattr(i, "disabled", False))
                  for i in (getattr(c, "item", c) for c in view.children)]
    return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()


def _nova_cart_site() -> str:
    from config import NOVA_CART_SITE
    return NOVA_CART_SITE


# ── buttons ─────────────────────────────────────────────────────────────


class ServiceBuyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:svc:buy:(?P<key>[a-z0-9_]{1,40})"):
    def __init__(self, key: str, label: str = "Buy", disabled: bool = False):
        super().__init__(discord.ui.Button(label=label, emoji="\U0001f6d2", style=discord.ButtonStyle.primary,
                                           custom_id=f"shop:svc:buy:{key}", disabled=disabled))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(match["key"])

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        shop = shop_mod.get_shop()
        svc = shop.settings()["services"].get(self.key)
        if not svc or not svc.get("enabled") or not shop.service_ready(self.key, svc):
            return await interaction.response.send_message("That isn't available right now.", ephemeral=True)
        await shop_mod.run_safely(interaction, shop.start_service(interaction, self.key, fresh=True))


class ServiceChannelView(discord.ui.View):
    """The buttons on a service channel's message. Top Up / Wallet share the dashboard's persistent ids."""

    def __init__(self, key: str, *, label: str = "Buy", disabled: bool = False):
        super().__init__(timeout=None)
        self.add_item(ServiceBuyButton(key, label, disabled))
        topup = discord.ui.Button(label="Top Up", emoji="\U0001f4b0", style=discord.ButtonStyle.success,
                                  custom_id="shop:dash:topup")
        wallet = discord.ui.Button(label="Wallet", emoji="\U0001f45b", style=discord.ButtonStyle.secondary,
                                   custom_id="shop:dash:wallet")
        topup.callback = self._topup
        wallet.callback = self._wallet
        self.add_item(topup)
        self.add_item(wallet)

    async def _topup(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, shop_mod.get_shop().open_topup(interaction))

    async def _wallet(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        await shop_mod.run_safely(interaction, shop_mod.get_shop().show_wallet(interaction))


# ── /shopchannels ───────────────────────────────────────────────────────


def setup(bot: commands.Bot, shop: "Shop") -> None:
    bot.add_dynamic_items(ServiceBuyButton)
    from commands.shop_admin import _deny

    group = app_commands.Group(name="shopchannels", description="Give shop services their own channels",
                               default_permissions=discord.Permissions(administrator=True),
                               allowed_contexts=app_commands.AppCommandContext(guild=True))

    @group.command(name="setup", description="Create a channel (with its own buy buttons) for each service")
    @app_commands.describe(category_id="ID of the category to put the channels under",
                           include_food="Also give the flat-price Woolix items (Taco Bell, KFC, Chick-fil-A…) channels",
                           include_disabled="Also make channels for services that are turned off (default: no)")
    async def setup_cmd(interaction: discord.Interaction, category_id: str, include_food: bool = False,
                        include_disabled: bool = False):
        if await _deny(interaction):
            return
        if interaction.guild is None:
            return await interaction.response.send_message("Run this in your server.", ephemeral=True)
        try:
            category = interaction.guild.get_channel(int(category_id.strip()))
        except ValueError:
            category = None
        if not isinstance(category, discord.CategoryChannel):
            return await interaction.response.send_message(
                "That isn't a category in this server. Right-click the category → **Copy Category ID** "
                "(turn on Developer Mode in Discord settings if you don't see it).", ephemeral=True)
        perms = category.permissions_for(interaction.guild.me)
        if not perms.manage_channels or not perms.manage_roles:
            return await interaction.response.send_message(
                "I need **Manage Channels** and **Manage Permissions** in that category to create read-only channels.",
                ephemeral=True)
        keys = shop.channels.candidates(include_food=include_food, include_disabled=include_disabled)
        if not keys:
            return await interaction.response.send_message(
                "No services to make channels for. Turn some on in `/shopadmin` → Services, or pass "
                "`include_disabled:True`.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            report = await shop.channels.setup(category, keys)
        except discord.Forbidden:
            return await interaction.followup.send("Discord refused: I'm missing a permission in that category.",
                                                   ephemeral=True)
        await shop.refresh_dashboard_soon()
        await interaction.followup.send("**Service channels**\n" + "\n".join(report)[:1900], ephemeral=True)
        await shop.log(f"\U0001f6e0️ {interaction.user.mention} set up {len(report)} service channel(s) in **{category.name}**")

    @group.command(name="refresh", description="Re-post or update every service channel's message now")
    async def refresh_cmd(interaction: discord.Interaction):
        if await _deny(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await shop.channels.refresh(force=True)
        lines = [f"<#{e['channel_id']}> · {k}" for k, e in shop.channels.mapping().items()]
        await interaction.followup.send("Refreshed:\n" + ("\n".join(lines) or "no service channels yet"), ephemeral=True)

    @group.command(name="remove", description="Delete the service channels this bot created")
    @app_commands.describe(service="Only this service's channel (default: all of them)")
    async def remove_cmd(interaction: discord.Interaction, service: str | None = None):
        if await _deny(interaction):
            return
        mapping = shop.channels.mapping()
        if service and service not in mapping:
            return await interaction.response.send_message(f"No channel for `{service}`. Have: "
                                                           f"{', '.join(mapping) or 'none'}", ephemeral=True)
        keys = [service] if service else list(mapping)
        if not keys:
            return await interaction.response.send_message("There are no service channels.", ephemeral=True)
        view = ConfirmRemoveView(shop, keys, interaction.user.id)
        await interaction.response.send_message(
            f"Delete {len(keys)} channel(s): " + ", ".join(f"<#{mapping[k]['channel_id']}>" for k in keys) + "?",
            view=view, ephemeral=True)

    @remove_cmd.autocomplete("service")
    async def _service_ac(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=k, value=k) for k in shop.channels.mapping() if current.lower() in k][:25]

    bot.tree.add_command(group)


class ConfirmRemoveView(discord.ui.View):
    def __init__(self, shop: "Shop", keys: list[str], user_id: int):
        super().__init__(timeout=60)
        self.shop, self.keys, self.user_id = shop, keys, user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Delete channels", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Deleting…", view=None)
        report = await self.shop.channels.remove(self.keys)
        await self.shop.refresh_dashboard_soon()
        await interaction.edit_original_response(content="\n".join(report)[:1900] or "Nothing to delete.")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled.", view=None)
