"""Tests for Discord invite-based referral tracking."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands as dcommands

from commands import referrals, rewards, shop as shop_mod
from utils import shop_db as sdb
from utils.retention import apply_order_rewards


def _inv(code: str, uses: int = 0):
    return SimpleNamespace(code=code, uses=uses)


class TestInviteReferrals(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.shop = shop_mod.Shop(self.bot, self.db)
        self.shop.dm = AsyncMock()
        self.shop.log = AsyncMock()
        self.tracker = referrals.InviteReferralTracker(self.shop)
        self.shop.referrals = self.tracker
        self.db.update_settings(lambda st: st["retention"].update(
            referral_enabled=True,
            referral_referrer_cents=150,
            referral_referee_cents=100,
            referral_min_order_cents=800,
        ))

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_get_or_create_invite_reuses_and_recreates_if_deleted(self):
        created_invs = [_inv("CODE1", 0), _inv("CODE2", 0)]
        channel = SimpleNamespace(
            id=1583711023334952961,
            create_invite=AsyncMock(side_effect=created_invs),
        )
        guild_invs = []

        async def get_invites():
            return list(guild_invs)

        guild = SimpleNamespace(
            id=1350935336435449967,
            invites=AsyncMock(side_effect=get_invites),
            get_channel=lambda cid: channel if cid == channel.id else None,
        )

        # First call creates CODE1
        url1, err1 = await self.tracker.get_or_create_invite(100, guild)
        self.assertIsNone(err1)
        self.assertEqual(url1, "https://discord.gg/CODE1")
        self.assertEqual(self.db.get_referrer_by_invite("CODE1"), 100)

        # Second call reuses CODE1 if it still exists on Discord
        guild_invs.append(_inv("CODE1", 3))
        url2, err2 = await self.tracker.get_or_create_invite(100, guild)
        self.assertIsNone(err2)
        self.assertEqual(url2, "https://discord.gg/CODE1")
        self.assertEqual(channel.create_invite.await_count, 1)

        # If deleted on Discord, creates CODE2 and updates DB mapping
        guild_invs.clear()
        url3, err3 = await self.tracker.get_or_create_invite(100, guild)
        self.assertIsNone(err3)
        self.assertEqual(url3, "https://discord.gg/CODE2")
        self.assertIsNone(self.db.get_referrer_by_invite("CODE1"))
        self.assertEqual(self.db.get_referrer_by_invite("CODE2"), 100)

    async def test_member_join_tracks_single_increment_and_pays_on_qualifying_order(self):
        self.db.set_referral_invite(100, "REF100", 1583711023334952961)
        self.tracker._save_cache({"REF100": 2, "OTHER": 5})

        guild = SimpleNamespace(
            id=1350935336435449967,
            invites=AsyncMock(return_value=[_inv("REF100", 3), _inv("OTHER", 5)]),
        )
        member = SimpleNamespace(id=200, bot=False, guild=guild)
        await self.tracker.on_member_join(member)

        ref = self.db.get_referral_for_referee(200)
        self.assertIsNotNone(ref)
        self.assertEqual(ref["referrer_id"], 100)
        self.assertEqual(ref["status"], "pending")
        self.shop.dm.assert_awaited()

        # Under $8 order does NOT trigger payout
        self.db.adjust_balance(200, 3000, "topup")
        o_small = self.db.create_order_and_charge(200, "cvs", "5", 1, 500)
        self.db.finish_order(o_small["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}],
                             track_ids=[], cost_cents=100, refund_cents=0, error=None)
        r_small = apply_order_rewards(self.db, o_small["id"])
        self.assertEqual(r_small["referrer_reward"], 0)

        # Qualifying $8+ order DOES trigger payout once
        o_big = self.db.create_order_and_charge(200, "wingstop", "1", 1, 1000, provider="woolix")
        self.db.finish_order(o_big["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}],
                             track_ids=["j1"], cost_cents=400, refund_cents=0, error=None)
        r_big = apply_order_rewards(self.db, o_big["id"])
        self.assertEqual(r_big["referrer_reward"], 150)
        self.assertEqual(r_big["referee_reward"], 100)
        self.assertEqual(self.db.get_balance(100), 150)

    async def test_ambiguous_double_increment_and_bot_and_self_referral(self):
        self.db.set_referral_invite(100, "REF100", 1583711023334952961)
        self.db.set_referral_invite(101, "REF101", 1583711023334952961)
        self.tracker._save_cache({"REF100": 0, "REF101": 0})

        # Bot join ignored
        guild_bot = SimpleNamespace(id=1, invites=AsyncMock(return_value=[_inv("REF100", 1), _inv("REF101", 0)]))
        await self.tracker.on_member_join(SimpleNamespace(id=999, bot=True, guild=guild_bot))
        guild_bot.invites.assert_not_awaited()

        # Ambiguous (both incremented) -> do not misattribute
        guild_amb = SimpleNamespace(id=1, invites=AsyncMock(return_value=[_inv("REF100", 1), _inv("REF101", 1)]))
        await self.tracker.on_member_join(SimpleNamespace(id=300, bot=False, guild=guild_amb))
        self.assertIsNone(self.db.get_referral_for_referee(300))

        # Rewards embed shows saved invite link
        embed = rewards.rewards_embed(self.shop, SimpleNamespace(id=100))
        ref_field = next(f for f in embed.fields if "Referrals" in f.name)
        self.assertIn("https://discord.gg/REF100", ref_field.value)

    def test_bot_enables_members_intent(self):
        bot_src = Path("bot.py").read_text(encoding="utf-8")
        self.assertIn("intents.members = True", bot_src)

    def test_target_guild_resolves_via_landing_channel(self):
        munchies = SimpleNamespace(id=1350935336435449967)
        other = SimpleNamespace(id=376095652020617226)
        self.shop.bot = SimpleNamespace(
            guilds=[other, munchies],
            get_guild=lambda gid: None,
            get_channel=lambda cid: SimpleNamespace(id=cid, guild=munchies) if cid == 1583711023334952961 else None,
        )
        tracker = referrals.InviteReferralTracker(self.shop)
        self.assertIs(tracker._target_guild(), munchies)


if __name__ == "__main__":
    unittest.main()
