"""Tests for Phases 4, 5, 6, and 10: categories/search, checkout resume, /myorders, and retention/rewards."""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands as dcommands

from commands import my_orders, rewards, shop as shop_mod
from commands.nova_shop import Review
from commands.woolix_shop import Session
from utils import shop_db as sdb
from utils.order_helpers import (
    format_error_message,
    fulfillment_badge,
    maps_urls,
    order_meta_from_order,
    order_stages,
    search_services,
    service_category,
    service_fulfillment,
    service_price_summary,
)
from utils.retention import (
    apply_order_rewards,
    calculate_cashback_cents,
    compute_price_breakdown,
    is_happy_hour_now,
    retention_settings,
    validate_promo,
)


def _fake_bot():
    bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
    return bot


class TestOrderHelpers(unittest.TestCase):
    def test_categories_and_fulfillment(self):
        self.assertEqual(service_category("cvs", {"provider": None}), "coupons")
        self.assertEqual(service_category("blackrock", {"provider": "nova"}), "drinks")
        self.assertEqual(service_category("tropicalsmoothie", {"provider": "nova"}), "drinks")
        self.assertEqual(service_category("dbros_nova", {"provider": "nova"}), "drinks")
        self.assertEqual(service_category("nbc_nova", {"provider": "nova"}), "restaurants")
        self.assertEqual(service_category("fiveguys", {"provider": "woolix"}), "restaurants")
        self.assertEqual(service_category("fiveguys_2", {"provider": "nova"}), "restaurants")
        self.assertEqual(service_category("custom", {"provider": "other"}), "other")
        self.assertEqual(service_fulfillment("fiveguys", {"provider": "woolix"}), {"pickup"})
        self.assertEqual(service_fulfillment("smoothieking", {"provider": "woolix"}), {"pickup", "delivery"})
        self.assertEqual(service_fulfillment("redrobin", {"provider": "woolix"}), {"pickup", "delivery"})
        self.assertEqual(service_fulfillment("wingstop", {"provider": "woolix"}), {"pickup"})
        self.assertEqual(service_fulfillment("wingstop", {"provider": "nova"}), {"pickup", "delivery"})
        self.assertEqual(fulfillment_badge("fiveguys", {"provider": "nova"}), "Pickup & Delivery")
        self.assertEqual(fulfillment_badge("fiveguys", {"provider": "woolix"}), "Pickup")
        self.assertEqual(fulfillment_badge("cvs", {"provider": None}), "Instant DM")

    def test_price_summary_and_maps(self):
        self.assertIn("60% off", service_price_summary({"offers": {"1": {"enabled": True, "percent": 40, "price_cents": 200}}}))
        self.assertEqual(service_price_summary({"offers": {"1": {"enabled": True, "price_cents": 185}}}), "$1.85")
        self.assertEqual(service_price_summary({"offers": {"1": {"enabled": True, "price_cents": 100}, "2": {"enabled": True, "price_cents": 200}}}), "from $1.00")
        g, a = maps_urls("123 Main St, Philadelphia, PA 19104")
        self.assertIn("google.com/maps", g)
        self.assertIn("maps.apple.com", a)
        self.assertEqual(maps_urls("—"), (None, None))
        self.assertEqual(maps_urls(""), (None, None))

    def test_error_format_and_stages(self):
        msg = format_error_message("Cart expired.", charged=False, next_step="Build a new cart.", ref="E-123456")
        self.assertIn("not", msg)
        self.assertIn("Build a new cart.", msg)
        self.assertIn("E-123456", msg)
        stages = order_stages({"status": "delivered", "delivered_qty": 1, "qty": 1, "track_ids": ["j1"]}, "woolix")
        self.assertEqual(len(stages), 3)
        held = order_stages({"status": "held", "delivered_qty": 0, "qty": 1, "track_ids": ["j1"]}, "nova")
        self.assertTrue(any("do not reorder" in s[1].lower() for s in held))

    def test_search_services(self):
        svcs = [
            ("fiveguys", {"name": "Five Guys", "description": "Burgers and fries", "provider": "nova"}),
            ("blackrock", {"name": "Black Rock Coffee", "description": "Espresso drinks", "provider": "nova"}),
            ("cvs", {"name": "CVS", "description": "ExtraCare coupons", "provider": None}),
        ]
        self.assertEqual([k for k, _ in search_services(svcs, "coffee")], ["blackrock"])
        self.assertEqual([k for k, _ in search_services(svcs, "delivery")], ["fiveguys"])
        self.assertEqual([k for k, _ in search_services(svcs, "cvs")], ["cvs"])
        self.assertEqual(search_services(svcs, "nonexistent"), [])


class TestRetentionEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")

    def tearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def test_defaults_are_all_off(self):
        r = retention_settings(self.db.get_settings())
        self.assertFalse(r["loyalty_enabled"])
        self.assertFalse(r["referral_enabled"])
        self.assertFalse(r["happy_hour_enabled"])
        self.assertFalse(r["vip_enabled"])
        self.assertEqual(r["cashback_percent"], 0.0)
        self.assertEqual(r["referral_referrer_cents"], 0)
        self.assertEqual(r["referral_referee_cents"], 0)

    def test_happy_hour_window_and_overnight_wrap(self):
        # 19:00 UTC in winter (EST = UTC-5) -> 14:00 ET
        dt_14et = datetime(2026, 1, 15, 19, 0, tzinfo=timezone.utc).timestamp()
        dt_20et = datetime(2026, 1, 16, 1, 0, tzinfo=timezone.utc).timestamp()
        s = self.db.get_settings()
        s["retention"].update(happy_hour_enabled=True, happy_hour_percent=10.0, happy_hour_start_hour=14, happy_hour_end_hour=17)
        self.assertTrue(is_happy_hour_now(s, "fiveguys", now=dt_14et))
        self.assertFalse(is_happy_hour_now(s, "fiveguys", now=dt_20et))
        # Service restriction
        s["retention"]["happy_hour_services"] = ["wingstop"]
        self.assertFalse(is_happy_hour_now(s, "fiveguys", now=dt_14et))
        self.assertTrue(is_happy_hour_now(s, "wingstop", now=dt_14et))
        # Overnight window 22 -> 02 ET
        s["retention"].update(happy_hour_start_hour=22, happy_hour_end_hour=2, happy_hour_services=[])
        dt_23et = datetime(2026, 1, 16, 4, 0, tzinfo=timezone.utc).timestamp()
        self.assertTrue(is_happy_hour_now(s, "fiveguys", now=dt_23et))
        self.assertFalse(is_happy_hour_now(s, "fiveguys", now=dt_14et))

    def test_discount_margin_floor_and_combined_cap(self):
        s = self.db.get_settings()
        s["retention"].update(
            vip_enabled=True, vip_discount_percent=20.0,
            happy_hour_enabled=True, happy_hour_percent=20.0,
            happy_hour_start_hour=0, happy_hour_end_hour=0,
            max_total_discount_percent=25.0,
        )
        promo = {"code": "SAVE50", "kind": "percent", "value": 50, "max_discount_cents": 0}
        # Combined raw discount would be 90%, capped to 25% of 1000 = 250 -> 750
        bd = compute_price_breakdown(s, 1000, 400, service_key="fiveguys", is_vip=True, promo=promo)
        self.assertEqual(bd.final_cents, 750)
        self.assertEqual(bd.discount_cents, 250)
        # Floor enforced: even if cap allows 750, floor 900 wins
        bd2 = compute_price_breakdown(s, 1000, 900, service_key="fiveguys", is_vip=True, promo=promo)
        self.assertEqual(bd2.final_cents, 900)
        self.assertEqual(bd2.discount_cents, 100)

    def test_cashback_margin_guard_and_idempotency(self):
        self.db.update_settings(lambda st: st["retention"].update(
            loyalty_enabled=True, cashback_percent=10.0, cashback_min_profit_cents=50,
        ))
        # Profit = 1000 - 400 = 600 -> max_cb = 550 -> 10% of 1000 = 100
        self.assertEqual(calculate_cashback_cents(self.db.get_settings(), 1000, 400, "delivered"), 100)
        # Profit = 1000 - 930 = 70 -> max_cb = 20 -> clamps 100 down to 20
        self.assertEqual(calculate_cashback_cents(self.db.get_settings(), 1000, 930, "delivered"), 20)
        # Not delivered -> 0
        self.assertEqual(calculate_cashback_cents(self.db.get_settings(), 1000, 400, "failed"), 0)

        self.db.adjust_balance(1, 2000, "topup")
        o = self.db.create_order_and_charge(1, "cvs", "5", 1, 1000, list_price_cents=1500)
        self.db.finish_order(o["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}],
                             track_ids=[], cost_cents=400, refund_cents=0, error=None)
        res1 = apply_order_rewards(self.db, o["id"])
        res2 = apply_order_rewards(self.db, o["id"])
        self.assertEqual(res1["cashback_cents"], 100)
        self.assertEqual(res2["cashback_cents"], 0)  # idempotent!
        self.assertEqual(self.db.get_balance(1), 1100)

    def test_referrals_and_wallet_promo(self):
        self.db.update_settings(lambda st: st["retention"].update(
            referral_enabled=True, referral_referrer_cents=200, referral_referee_cents=100,
            referral_min_order_cents=300,
        ))
        code = self.db.get_or_create_referral_code(10)
        self.assertFalse(self.db.link_referral(10, code)[0])  # cannot self-refer
        self.assertTrue(self.db.link_referral(20, code)[0])
        self.assertFalse(self.db.link_referral(20, code)[0])  # duplicate

        self.db.adjust_balance(20, 1000, "topup")
        o = self.db.create_order_and_charge(20, "fiveguys", "1", 1, 500, provider="woolix", list_price_cents=1250)
        self.db.finish_order(o["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}],
                             track_ids=["j1"], cost_cents=200, refund_cents=0, error=None)
        res = apply_order_rewards(self.db, o["id"])
        self.assertEqual(res["referrer_id"], 10)
        self.assertEqual(res["referrer_reward"], 200)
        self.assertEqual(res["referee_reward"], 100)
        self.assertEqual(self.db.get_balance(10), 200)
        self.assertEqual(self.db.get_balance(20), 600)
        # Lifetime savings = 1250 - 500 = 750
        self.assertEqual(self.db.user_stats(20)["savings_cents"], 750)

        # Wallet credit promo
        self.db.upsert_promo("GIFT2", "wallet_credit", 250, max_uses=1, per_user_limit=1)
        p, err = validate_promo(self.db, "GIFT2", 30, None, 0, allow_wallet_credit=True)
        self.assertIsNone(err)
        self.assertEqual(self.db.redeem_wallet_promo("GIFT2", 30), (250, 250))
        self.assertIsNone(self.db.redeem_wallet_promo("GIFT2", 30))
        self.assertIsNone(self.db.redeem_wallet_promo("GIFT2", 40))  # max_uses=1


class TestCheckoutContinuityAndMyOrders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bot = _fake_bot()
        self.shop = shop_mod.Shop(self.bot, self.db)
        self.shop.woolix.client = AsyncMock()
        self.shop.woolix.client.configured = True
        self.shop.nova.client = AsyncMock()
        self.shop.nova.client.configured = True
        shop_mod._shop = self.shop

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_woolix_insufficient_funds_saves_persistent_session(self):
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(enabled=True))
        sess = Session("fiveguys", user_id=42, cart_code="3f9a2c", quoted_code="3f9a2c",
                       items=[{"name": "Burger", "quantity": 1}], total_cents=1500, subtotal_cents=1400,
                       fee_cents=266, store_label="Five Guys Main")
        self.db.adjust_balance(42, 200, "topup")
        embed, view = self.shop.woolix.confirm_screen(42, sess)
        self.assertIn("You need", [f.name for f in embed.fields])
        btn = view.children[0]
        self.assertIsInstance(btn, shop_mod.TopUpForOrderButton)
        self.assertEqual(btn.intent["service"], "fiveguys")
        cs = self.db.get_checkout_session(btn.intent["session_id"])
        self.assertIsNotNone(cs)
        self.assertEqual(cs["payload"]["cart_code"], "3f9a2c")

    async def test_nova_insufficient_funds_saves_persistent_session(self):
        self.db.update_settings(lambda st: st["services"]["wingstop"].update(enabled=True))
        rv = Review("wingstop", 42, "TG443E", "n1", "Wingstop #1", [{"name": "Wings", "quantity": 1}],
                    2000, 400, "Sam", 800, expires=time.time() + 250)
        self.db.adjust_balance(42, 300, "topup")
        embed, view = self.shop.nova.review_screen(rv)
        btn = view.children[0]
        self.assertIsInstance(btn, shop_mod.TopUpForOrderButton)
        self.assertEqual(btn.amount, 500)
        cs = self.db.get_checkout_session(btn.intent["session_id"])
        self.assertEqual(cs["payload"]["cart_code"], "TG443E")

    async def test_myorders_pagination_and_detail(self):
        self.db.adjust_balance(42, 10000, "topup")
        for i in range(12):
            o = self.db.create_order_and_charge(42, "cvs", "5", 1, 60)
            if i == 11:
                pass  # leave one active processing order
            else:
                self.db.finish_order(o["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1,
                                     items=[{"expiration": "2026-12-30"}], track_ids=[], cost_cents=25, refund_cents=0, error=None)
        e, page0, pages = my_orders.order_list_embed(self.shop, 42, page=0)
        self.assertEqual(pages, 2)
        self.assertEqual(len(page0), 8)
        self.assertIn("Active orders", [f.name for f in e.fields])
        detail_e, meta = my_orders.order_detail_embed(self.shop, page0[0])
        self.assertIn("Payment confirmed", detail_e.description)
        v = my_orders.receipt_tracking_view(page0[0], store="123 Main St, Philadelphia, PA")
        cids = [getattr(c, "custom_id", None) or getattr(getattr(c, "item", None), "custom_id", None) for c in v.children]
        self.assertTrue(any(c and c.startswith("shop:order:refresh:") for c in cids))
        self.assertTrue(any(getattr(c, "label", "") == "Directions" for c in v.children))

    async def test_get_help_ticket_summary_and_link(self):
        self.db.adjust_balance(42, 5000, "topup")
        o = self.db.create_order_and_charge(42, "wingstop", "1", 1, 1000, provider="woolix")
        self.db.finish_order(
            o["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1,
            items=[{"store": "Wingstop Main St", "pickup_name": "Sam Lee", "item": "10 pc Wings",
                    "receipt": {"pickup_number": "1847"}}],
            track_ids=["j1"], cost_cents=400, refund_cents=0, error=None,
        )
        o = self.db.get_order(o["id"])
        summary = my_orders.build_ticket_summary(self.shop, o)
        self.assertIn(f"Order: #{o['id']}", summary)
        self.assertIn("Wingstop Main St", summary)
        self.assertIn("1847", summary)
        self.assertIn("Paid: $10.00", summary)
        self.assertIn("Issue:", summary)

        embed, view = my_orders.ticket_help_embed_and_view(self.shop, o)
        self.assertIn("Open Support Ticket", embed.description)
        link_btn = view.children[0]
        self.assertEqual(link_btn.url, "https://discord.com/channels/1350935336435449967/1583714481912029215/1583717049073541121")
        copy_btn = view.children[1]
        self.assertTrue(copy_btn.custom_id.startswith(f"shop:order:copyinfo:{o['id']}"))

    async def test_favorites_and_command_registration(self):
        self.assertTrue(self.db.toggle_favorite(42, "fiveguys"))
        self.assertIn("fiveguys", self.db.get_user_prefs(42)["favorites"])
        self.assertFalse(self.db.toggle_favorite(42, "fiveguys"))
        self.assertNotIn("fiveguys", self.db.get_user_prefs(42)["favorites"])

        # Verify all new commands serialize cleanly
        bot = _fake_bot()
        with patch.object(shop_mod, "Shop", return_value=self.shop):
            shop_mod.setup(bot)
        names = set()
        for cmd in bot.tree.get_commands():
            cmd.to_dict(bot.tree)
            names.add(cmd.name)
        for expected in ("shop", "myorders", "rewards", "rewardsadmin"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
