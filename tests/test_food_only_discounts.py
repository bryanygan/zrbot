"""Verify VIP/promo/happy-hour discounts apply to food portion only (not delivery fee or tip)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import discord
from discord.ext import commands as dcommands

from commands import shop as shop_mod
from commands.nova_shop import Review
from commands.woolix_shop import Session
from utils import shop_db as sdb


class TestFoodOnlyDiscounts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.shop = shop_mod.Shop(self.bot, self.db)
        self.shop.woolix.client = AsyncMock()
        self.shop.woolix.client.configured = True
        self.shop.nova.client = AsyncMock()
        self.shop.nova.client.configured = True
        self.db.update_settings(lambda st: st["retention"].update(
            vip_enabled=True, vip_role_id="999", vip_discount_percent=10.0,
        ))
        self.shop.is_vip = lambda user, guild=None: True

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_woolix_discount_excludes_delivery_fee_and_tip(self):
        # Food subtotal $20.00 + delivery $4.00 + tip $3.00 = $27.00 total
        # Food share = 40% of $20.00 = $8.00 (800c); fees = $7.00 (700c); total_base = $15.00 (1500c)
        # 10% VIP discount MUST be 10% of $8.00 = $0.80 (80c), NOT 10% of $15.00 = $1.50 (150c)!
        sess = Session(
            "wingstop", user_id=42, cart_code="abcdef", quoted_code="abcdef",
            items=[{"name": "Wings", "quantity": 1}], subtotal_cents=2000,
            total_cents=2700, fee_cents=380,
            delivery={"street": "123 Main St", "city": "Philly", "state": "PA", "zip": "19104", "phone": "2155550123"},
            delivery_fee_cents=400, tip_cents=300,
        )
        _, off = self.shop.woolix._service("wingstop")
        bd = self.shop.woolix.price_breakdown_for(sess, off, user_id=42)
        self.assertEqual(bd.base_cents, 1500)
        self.assertEqual(bd.discount_cents, 80)
        self.assertEqual(bd.final_cents, 1420)

    async def test_nova_discount_excludes_delivery_fee_and_tip(self):
        # Total $24.00 with $4.00 delivery fee -> food = $20.00, 40% = $8.00 (800c), tip = $3.00 (300c)
        # Total base = $15.00 (1500c); 10% VIP MUST be 10% of $8.00 = $0.80 (80c) -> $14.20 (1420c)!
        rv = Review(
            "wingstop", 42, "TG443E", "n1", "Wingstop #1", [{"name": "Wings", "quantity": 1}],
            2400, 400, "Sam", 1500, address="123 Main St", delivery_fee=400, tip=300,
            expires=time.time() + 250,
        )
        _, off = self.shop.nova._service("wingstop")
        bd = self.shop.nova.apply_discounts(rv, off)
        self.assertEqual(bd.base_cents, 1500)
        self.assertEqual(bd.discount_cents, 80)
        self.assertEqual(bd.final_cents, 1420)


if __name__ == "__main__":
    unittest.main()
