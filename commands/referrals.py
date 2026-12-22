"""Invite-link based referral tracking.

Generates one permanent personal Discord invite link per user (pointing to
REFERRAL_INVITE_CHANNEL_ID) and tracks invite use counts across joins so new
members are automatically linked to their referrer without entering a code.
Manual referral codes remain supported as a fallback.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from config import GUILD_ID, REFERRAL_INVITE_CHANNEL_ID
from utils.retention import retention_settings
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.referrals")


def invite_url(code: str) -> str:
    return f"https://discord.gg/{code}"


class InviteReferralTracker:
    def __init__(self, shop: "Shop"):
        self.shop = shop
        self._cache: dict[str, int] = {}

    def _target_guild(self, guild: discord.Guild | None = None) -> discord.Guild | None:
        # The landing channel's server wins: the button can be pressed in other servers (or DMs), and looking
        # up invites there would replace the user's existing link.
        cid = str(REFERRAL_INVITE_CHANNEL_ID or "").strip()
        if cid.isdigit():
            ch = self.shop.bot.get_channel(int(cid))
            ch_guild = getattr(ch, "guild", None)
            if ch_guild is not None:
                return ch_guild
        if GUILD_ID:
            g = self.shop.bot.get_guild(int(GUILD_ID))
            if g is not None:
                return g
        if guild is not None:
            return guild
        guilds = getattr(self.shop.bot, "guilds", None) or []
        return guilds[0] if guilds else None

    def _target_channel(self, guild: discord.Guild | None = None) -> discord.abc.GuildChannel | None:
        cid = str(REFERRAL_INVITE_CHANNEL_ID or "").strip()
        if not cid.isdigit():
            return None
        ch_id = int(cid)
        g = self._target_guild(guild)
        if g and hasattr(g, "get_channel"):
            ch = g.get_channel(ch_id)
            if ch is not None:
                return ch
        return self.shop.bot.get_channel(ch_id)

    def _save_cache(self, mapping: dict[str, int]) -> None:
        self._cache = dict(mapping)
        try:
            self.shop.db.save_invite_cache(self._cache)
        except Exception:
            logger.exception("Failed to persist invite cache")

    async def sync_invites(self, guild: discord.Guild | None = None) -> dict[str, int] | None:
        """Seed or refresh the cached invite use counts for ``guild``."""
        g = self._target_guild(guild)
        if g is None:
            return None
        try:
            invites = await g.invites()
        except discord.HTTPException as exc:
            logger.warning("Could not fetch guild invites: %s", exc)
            return None
        current = {inv.code: int(inv.uses or 0) for inv in invites}
        self._save_cache(current)
        return current

    async def get_or_create_invite(self, user_id: int, guild: discord.Guild | None = None) -> tuple[str | None, str | None]:
        """Return (invite_url, error_message) for a user's personal referral invite link."""
        g = self._target_guild(guild)
        if g is None:
            return None, "Couldn't find the server right now. Try again in a moment."

        saved = self.shop.db.get_referral_invite(user_id)
        if saved:
            code = saved["invite_code"]
            try:
                invites = await g.invites()
                existing = next((inv for inv in invites if inv.code == code), None)
                if existing is not None:
                    self._cache[code] = int(existing.uses or 0)
                    return invite_url(code), None
            except discord.HTTPException as exc:
                logger.warning("Could not verify existing invite %s: %s", code, exc)
                # Return saved URL conservatively if API had a transient hiccup
                return invite_url(code), None

        channel = self._target_channel(g)
        if channel is None:
            cid = str(REFERRAL_INVITE_CHANNEL_ID or "").strip()
            if cid.isdigit():
                try:
                    channel = await self.shop.bot.fetch_channel(int(cid))
                except discord.HTTPException:
                    channel = None
        if channel is None or not hasattr(channel, "create_invite"):
            return None, "The referral landing channel isn't available right now. Please let staff know."

        try:
            inv = await channel.create_invite(
                max_age=0,
                max_uses=0,
                unique=True,
                reason=f"Personal referral invite for user {user_id}",
            )
        except discord.Forbidden:
            return None, "I'm missing permission to create invites in the guide channel. Please let staff know."
        except discord.HTTPException as exc:
            logger.warning("Failed to create referral invite for %s: %s", user_id, exc)
            return None, "Couldn't create your invite link right now. Please try again in a minute."

        self.shop.db.set_referral_invite(user_id, inv.code, channel.id)
        self._cache[inv.code] = int(inv.uses or 0)
        try:
            self.shop.db.save_invite_cache(self._cache)
        except Exception:
            logger.exception("Failed to save invite cache after creation")
        self.shop.trace("referral_invite_created", user_id=user_id, source="referrals",
                        invite_code=inv.code, channel_id=channel.id)
        return invite_url(inv.code), None

    async def on_ready(self) -> None:
        self._cache = self.shop.db.get_invite_cache()
        await self.sync_invites()

    async def on_invite_create(self, invite: discord.Invite) -> None:
        g = self._target_guild()
        if g and getattr(invite, "guild", None) and invite.guild.id != g.id:
            return
        self._cache[invite.code] = int(invite.uses or 0)
        try:
            self.shop.db.save_invite_cache(self._cache)
        except Exception:
            logger.exception("Failed to persist invite cache on create")

    async def on_invite_delete(self, invite: discord.Invite) -> None:
        g = self._target_guild()
        if g and getattr(invite, "guild", None) and invite.guild.id != g.id:
            return
        self._cache.pop(invite.code, None)
        try:
            self.shop.db.save_invite_cache(self._cache)
        except Exception:
            logger.exception("Failed to persist invite cache on delete")

    async def on_member_join(self, member: discord.Member) -> None:
        if getattr(member, "bot", False):
            return
        g = self._target_guild()
        if g and getattr(member, "guild", None) and member.guild.id != g.id:
            return
        guild = member.guild
        old_cache = dict(self._cache) if self._cache else self.shop.db.get_invite_cache()
        try:
            invites = await guild.invites()
        except discord.HTTPException as exc:
            logger.warning("Could not fetch invites on member join (%s): %s", member.id, exc)
            return

        new_cache = {inv.code: int(inv.uses or 0) for inv in invites}
        self._save_cache(new_cache)

        r = retention_settings(self.shop.settings())
        if not r.get("referral_enabled"):
            return

        if not old_cache:
            # First time seeing invites — don't guess retroactively.
            return

        incremented = [
            inv.code for inv in invites
            if int(inv.uses or 0) > old_cache.get(inv.code, 0)
        ]
        if len(incremented) != 1:
            if len(incremented) > 1:
                self.shop.trace("referral_invite_ambiguous", user_id=member.id, source="referrals",
                                codes=incremented)
            return

        code = incremented[0]
        referrer_id = self.shop.db.get_referrer_by_invite(code)
        if not referrer_id:
            return

        ok, msg = self.shop.db.link_referral_by_user(member.id, referrer_id, f"invite:{code}")
        self.shop.trace("referral_invite_join", user_id=member.id, source="referrals",
                        referrer_id=referrer_id, invite_code=code, linked=ok, reason=msg)
        if not ok:
            return

        min_ord = fmt(int(r.get("referral_min_order_cents") or 0))
        ref_bonus = fmt(int(r.get("referral_referee_cents") or 0))
        rr_bonus = fmt(int(r.get("referral_referrer_cents") or 0))
        await self.shop.log(
            f"\U0001f91d Referral linked via invite `{code}`: <@{member.id}> was invited by <@{referrer_id}>"
        )
        if int(r.get("referral_referee_cents") or 0) > 0:
            await self.shop.dm(
                member.id,
                content=(
                    f"\U0001f44b Welcome! You joined via a friend's referral link.\n"
                    f"After your first delivered order (**{min_ord}+**), you'll get **{ref_bonus}** "
                    f"and your friend gets **{rr_bonus}** in wallet credit!"
                ),
            )


def setup(bot, shop: "Shop") -> InviteReferralTracker:
    tracker = InviteReferralTracker(shop)
    shop.referrals = tracker
    bot.add_listener(tracker.on_ready, "on_ready")
    bot.add_listener(tracker.on_invite_create, "on_invite_create")
    bot.add_listener(tracker.on_invite_delete, "on_invite_delete")
    bot.add_listener(tracker.on_member_join, "on_member_join")
    logger.info("Invite referral tracker registered (landing channel %s)", REFERRAL_INVITE_CHANNEL_ID)
    return tracker
