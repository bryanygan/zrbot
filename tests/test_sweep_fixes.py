"""Regressions for pricing, promo, referral and input-handling bugs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands as dcommands

from commands import referrals, shop as shop_mod
from commands.nova_shop import Review
from commands.woolix_shop import Session
from utils import shop_db as sdb

USER, OTHER = 111, 222


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.shop = shop_mod.Shop(self.bot, self.db)
        self.shop.dm = AsyncMock()
        self.shop.log = AsyncMock()

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def fund(self, user_id, cents=10_000):
        self.db.adjust_balance(user_id, cents, "topup")

    def happy_hour(self, percent=25.0):
        self.db.update_settings(lambda st: st.setdefault("retention", {}).update(
            happy_hour_enabled=True, happy_hour_percent=percent,
            happy_hour_start_hour=0, happy_hour_end_hour=0))


class TestVipWithoutGuildId(Base):
    async def test_vip_found_by_role_when_only_a_user_id_is_known(self):
        self.db.update_settings(lambda st: st.setdefault("retention", {}).update(
            vip_enabled=True, vip_role_id="555", vip_discount_percent=10.0))
        role = SimpleNamespace(id=555)
        member = SimpleNamespace(id=USER, roles=[role])
        other = SimpleNamespace(get_role=lambda rid: None, get_member=lambda uid: None)
        home = SimpleNamespace(get_role=lambda rid: role if rid == 555 else None,
                               get_member=lambda uid: member if uid == USER else None)
        self.shop.bot = SimpleNamespace(guilds=[other, home], get_guild=lambda gid: None)
        self.assertTrue(self.shop.is_vip(USER))
        self.assertFalse(self.shop.is_vip(OTHER))


class TestPromoLimits(Base):
    def buy(self, user_id):
        return self.db.create_order_and_charge(user_id, "cvs", "1", 1, 100, promo_code="ONCE", discount_cents=10)

    async def test_global_limit_holds_for_two_buyers_who_both_passed_validation(self):
        self.db.upsert_promo("ONCE", "fixed_cents", 10, max_uses=1)
        self.fund(USER)
        self.fund(OTHER)
        self.assertIsNotNone(self.buy(USER))
        self.assertIsNone(self.buy(OTHER))
        self.assertEqual(self.db.get_balance(OTHER), 10_000)
        self.assertEqual(self.db.get_promo("ONCE")["uses"], 1)

    async def test_failed_order_returns_the_promo(self):
        self.db.upsert_promo("ONCE", "fixed_cents", 10, max_uses=1)
        self.fund(USER)
        order = self.buy(USER)
        self.db.finish_order(order["id"], status=sdb.ORDER_FAILED, delivered_qty=0, items=[], track_ids=[],
                             cost_cents=0, refund_cents=100, error="x")
        self.assertEqual(self.db.get_promo("ONCE")["uses"], 0)
        self.assertEqual(self.db.count_promo_uses_by_user("ONCE", USER), 0)

    async def test_delivered_order_keeps_the_promo_used(self):
        self.db.upsert_promo("ONCE", "fixed_cents", 10, max_uses=1)
        self.fund(USER)
        order = self.buy(USER)
        self.db.finish_order(order["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}], track_ids=[],
                             cost_cents=0, refund_cents=0, error=None)
        self.assertEqual(self.db.get_promo("ONCE")["uses"], 1)


class TestDiscountsSpareDeliveryCharges(Base):
    async def test_woolix_discount_never_cuts_into_delivery_fee_or_tip(self):
        self.happy_hour()
        sess = Session(service_key="fiveguys", user_id=USER, total_cents=2000, fee_cents=300,
                       delivery_fee_cents=500, tip_cents=300)
        off = {"percent": 40, "price_cents": 200}
        bd = self.shop.woolix.price_breakdown_for(sess, off, user_id=USER)
        self.assertGreaterEqual(bd.final_cents, 300 + 500 + 300)

    async def test_nova_discount_never_cuts_into_delivery_fee_or_tip(self):
        self.happy_hour()
        review = Review("fiveguys", USER, "ABC123", "n1", "Store", [], total_cents=2000, fee_cents=300,
                        pickup_name="A", price_cents=0, address="1 Main St", delivery_fee=500, tip=300)
        bd = self.shop.nova.apply_discounts(review, {"percent": 40, "price_cents": 200})
        self.assertGreaterEqual(bd.final_cents, 300 + 500 + 300)


class TestSavedCheckouts(Base):
    async def test_old_checkouts_holding_addresses_are_purged_on_start(self):
        old = self.db.create_checkout_session(USER, "woolix", "fiveguys", {"delivery": {"phone": "1"}}, 100,
                                              ttl_seconds=-2 * 86400)
        live = self.db.create_checkout_session(USER, "otp", "cvs", {}, 100)
        self.db._conn.close()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.assertIsNone(self.db.get_checkout_session(old["id"]))
        self.assertIsNotNone(self.db.get_checkout_session(live["id"]))


class TestInviteStaysInHomeServer(Base):
    async def test_pressing_the_button_in_another_server_keeps_the_existing_link(self):
        link = SimpleNamespace(code="HOME", uses=0)
        home = SimpleNamespace(id=1, invites=AsyncMock(return_value=[link]))
        channel = SimpleNamespace(id=999, guild=home,
                                  create_invite=AsyncMock(return_value=SimpleNamespace(code="NEW", uses=0)))
        elsewhere = SimpleNamespace(id=2, invites=AsyncMock(return_value=[]), get_channel=lambda cid: None)
        home.get_channel = lambda cid: channel
        self.shop.bot = SimpleNamespace(get_channel=lambda cid: channel, get_guild=lambda gid: None, guilds=[])
        self.db.set_referral_invite(USER, "HOME", 999)
        url, err = await referrals.InviteReferralTracker(self.shop).get_or_create_invite(USER, elsewhere)
        self.assertIsNone(err)
        self.assertTrue(url.endswith("/HOME"), url)
        channel.create_invite.assert_not_called()


class TestRecoveredOrdersEarnRewards(Base):
    async def test_order_completed_after_a_restart_gets_cashback(self):
        self.db.update_settings(lambda st: st.setdefault("retention", {}).update(
            loyalty_enabled=True, cashback_percent=10.0, cashback_min_profit_cents=0))
        self.fund(USER)
        order = self.db.create_order_and_charge(USER, "cvs", "1", 1, 500)
        self.shop.otp = SimpleNamespace(purchase=AsyncMock(return_value={"accounts": [{"code": "x"}], "cost": 1}))
        svc, off = self.shop.offer_info(self.shop.settings(), "cvs", "1")
        await self.shop._fulfil_and_settle(order, svc, off or {}, 1, 500, "t")
        for task in list(self.shop._tasks):
            await task
        self.assertEqual(self.db.get_order(order["id"])["cashback_cents"], 50)
