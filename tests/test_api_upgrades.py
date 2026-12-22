"""Tests for Cheesecake Factory live dry-run, Woolix live tracking/receipt PNG, Nova Wingstop delivery, and bk_otp."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import discord
from discord.ext import commands as dcommands

from commands import nova_shop, shop as shop_mod
from commands.woolix_shop import Session
from utils import card_pool as cp, shop_db as sdb
from utils.nova_client import sanitize_order
from utils.order_helpers import service_fulfillment
from utils.woolix_client import WoolixClient


class TestApiUpgrades(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.shop = shop_mod.Shop(self.bot, self.db)
        self.shop.alert_owner = AsyncMock()
        self.shop.refresh_dashboard_soon = AsyncMock()
        self.pool = cp.CardPool(self.db, cp.make_key())
        self.shop.woolix.cards = self.pool
        self.pool.add_many([
            {"number": "4111111111111111", "month": "12", "year": "30", "cvv": "123", "zip": "19104"},
        ])
        self.shop.woolix.client = AsyncMock()
        self.shop.woolix.client.configured = True
        self.shop.nova.client = AsyncMock()
        self.shop.nova.client.configured = True

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_cheesecake_dry_run_blocks_when_over_cap(self):
        self.db.update_settings(lambda st: st["services"]["cheesecake"].update(enabled=True))
        self.db.adjust_balance(42, 2000, "topup")
        sess = Session("cheesecake", user_id=42, zip="19104", store="st1",
                       item_id="s1", item_name="Slice + Bread", extra_id="e1", fee_cents=248)
        self.shop.woolix.client.pickup_items = AsyncMock(return_value=[
            {"id": "s1", "extra_id": "e1", "cost": 248, "retail": 0}
        ])
        self.shop.woolix.client.place_order = AsyncMock(return_value="dry-1")
        self.shop.woolix.client.wait_for_order = AsyncMock(return_value={
            "status": "dry_run", "receipt": {"total": "$5.50"}
        })
        user = discord.Object(id=42)
        out = await self.shop.woolix.place(user, sess, expected_price=500)
        self.assertFalse(out.ok)
        self.assertIn("above limit", out.title.lower())
        self.assertEqual(self.db.get_balance(42), 2000)  # never charged!
        self.assertEqual(self.pool.available_count(), 1)  # card untouched!

    async def test_woolix_live_food_status_sanitizes(self):
        client = WoolixClient("testkey")
        client._request = AsyncMock(return_value={
            "status": "preparing",
            "delivery_mode": "dispatch",
            "arrival_status": "Driver nearby",
            "pos_reference": "WS-1234",
            "ready_time": "5:30 PM",
            "delivery_tracking_url": "https://track.example/abc",
            "delivery_tracking_map_url": "http://insecure.example/map",  # must be stripped!
            "total": 24.50,
        })
        live = await client.live_food_status("job-1")
        self.assertEqual(live["status"], "preparing")
        self.assertEqual(live["pos_reference"], "WS-1234")
        self.assertEqual(live["delivery_tracking_url"], "https://track.example/abc")
        self.assertIsNone(live["delivery_tracking_map_url"])

    def test_nova_wingstop_delivery_and_map_urls(self):
        self.assertEqual(service_fulfillment("wingstop", {"provider": "nova"}), {"pickup", "delivery"})
        raw = {
            "id": "wso_1",
            "status": "placed",
            "order": {
                "fulfillment": "delivery",
                "store": "Wingstop #1",
                "reference": "9981",
                "progress": "Out for delivery",
                "track_url": "https://track.example/order",
                "delivery": {
                    "map_url": "https://maps.example/courier",
                    "manage_url": "https://manage.example/order",
                },
            },
        }
        clean = sanitize_order(raw)
        self.assertTrue(clean["order"]["delivery"])
        self.assertEqual(clean["order"]["map_url"], "https://maps.example/courier")
        self.assertEqual(clean["order"]["manage_url"], "https://manage.example/order")
        self.assertEqual(clean["order"]["progress"], "Out for delivery")

        order = {
            "id": 99, "service": "wingstop", "offer": "1",
            "items": [{"receipt": clean["order"]}],
        }
        embeds = self.shop.nova.receipt_embeds(order)
        self.assertIn("Live courier map", embeds[0].description)
        self.assertIn("Manage delivery", embeds[0].description)
        self.assertTrue(any(f.name == "Live status" for f in embeds[0].fields))

    def test_bk_otp_registered_disabled_by_default(self):
        s = self.db.get_settings()
        self.assertIn("bk_otp", s["services"])
        self.assertFalse(s["services"]["bk_otp"]["enabled"])
        self.assertEqual(s["services"]["bk_otp"]["api_service"], "burgerking")
        self.assertIn("bk_otp", shop_mod.ACCOUNT_SERVICES)


if __name__ == "__main__":
    unittest.main()
