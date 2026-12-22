"""Tests for card-backed service spend caps, retail caps, daily limits, and consecutive-failure circuit breaker."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import discord
from discord.ext import commands as dcommands

from commands import card_admin, shop as shop_mod
from utils import card_pool as cp, shop_db as sdb
from utils.woolix_client import WoolixClient


class TestCardGuardrails(unittest.IsolatedAsyncioTestCase):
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
            {"number": "5500000000000004", "month": "12", "year": "30", "cvv": "456", "zip": "19104"},
        ])
        self.shop.woolix.client = AsyncMock()
        self.shop.woolix.client.configured = True

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_cheesecake_and_habit_menu_caps(self):
        client = WoolixClient("key")
        # Cheesecake: extras over $2.50 are excluded
        client._request = AsyncMock(return_value={
            "extras": [
                {"product_id": "e_high", "name": "Expensive Pasta", "cost": 6.00},
                {"product_id": "e_ok", "name": "Bread", "cost": 2.25},
            ],
            "slices": [{"product_id": "s1", "name": "Original Cheesecake"}],
        })
        items = await client.pickup_items("cheesecake", "st1", "19104", max_ccf_extra_cents=250)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["extra_id"], "e_ok")
        self.assertEqual(items[0]["extra_cost"], 225)
        self.assertEqual(items[0]["cost"], 48 + 225)

        # Cheesecake: when only expensive extras exist -> returns empty list
        client._request = AsyncMock(return_value={
            "extras": [{"product_id": "e_high", "name": "Steak", "cost": 9.00}],
            "slices": [{"product_id": "s1", "name": "Original"}],
        })
        self.assertEqual(await client.pickup_items("cheesecake", "st1", "19104", max_ccf_extra_cents=250), [])

        # Habit: items over $25.00 retail are excluded
        client._request = AsyncMock(return_value={
            "items": [
                {"item_id": "h_ok", "name": "Charburger", "retail_cents": 1200, "credits": 4},
                {"item_id": "h_big", "name": "Family Box", "retail_cents": 4500, "credits": 12},
            ]
        })
        h_items = await client.pickup_items("habit", "st1", "19104", max_habit_retail_cents=2500)
        self.assertEqual([i["id"] for i in h_items], ["h_ok"])

    async def test_consecutive_failure_breaker_and_reset(self):
        self.assertTrue(self.shop.woolix.service_ready("panda"))
        self.db.adjust_balance(42, 5000, "topup")
        o1 = self.db.create_order_and_charge(42, "panda", "1", 1, 599, provider="woolix")
        await self.shop.woolix._record_card_outcome("panda", o1["id"], False, "declined 1")
        self.assertFalse(self.shop.woolix.card_breaker_paused())
        self.assertTrue(self.shop.woolix.service_ready("panda"))

        o2 = self.db.create_order_and_charge(42, "panda", "1", 1, 599, provider="woolix")
        await self.shop.woolix._record_card_outcome("panda", o2["id"], False, "declined 2")
        self.assertTrue(self.shop.woolix.card_breaker_paused())
        self.assertFalse(self.shop.woolix.service_ready("panda"))
        self.assertFalse(self.shop.woolix.service_ready("bk"))
        self.assertFalse(self.shop.woolix.service_ready("cheesecake"))
        self.assertFalse(self.shop.woolix.service_ready("habit"))
        self.shop.alert_owner.assert_awaited()

        self.shop.woolix.reset_card_breaker()
        self.assertFalse(self.shop.woolix.card_breaker_paused())
        self.assertEqual(self.shop.woolix.card_consecutive_failures(), 0)
        self.assertTrue(self.shop.woolix.service_ready("panda"))

    async def test_daily_spend_and_order_caps(self):
        self.db.update_settings(lambda st: st["card_guardrails"].update(
            daily_spend_cap_cents=500, daily_max_orders=2,
        ))
        self.db.adjust_balance(42, 5000, "topup")
        o1 = self.db.create_order_and_charge(42, "cheesecake", "1", 1, 500, provider="woolix")
        self.shop.woolix._remember_meta(o1["id"], {"extra_cost": 250})
        self.assertTrue(self.shop.woolix.service_ready("cheesecake"))

        o2 = self.db.create_order_and_charge(42, "panda", "1", 1, 599, provider="woolix")
        self.shop.woolix._remember_meta(o2["id"], {"extra_cost": 250})
        count, spend = self.shop.woolix.card_daily_usage()
        self.assertEqual((count, spend), (2, 500))
        self.assertFalse(self.shop.woolix.service_ready("panda"))
        self.assertIn("limit", self.shop.woolix._card_limit_reason("bk").lower())

    async def test_cards_commands_serialize(self):
        bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
        card_admin.setup(bot, self.shop)
        cards_cmd = bot.tree.get_command("cards")
        self.assertIsNotNone(cards_cmd)
        cards_cmd.to_dict(bot.tree)
        sub_names = {c.name for c in cards_cmd.commands}
        self.assertTrue({"prepare", "add", "status", "guardrails", "reset_breaker", "clear"}.issubset(sub_names))


if __name__ == "__main__":
    unittest.main()
