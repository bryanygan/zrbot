"""Tests for Woolix 7NOW (7-Eleven) card-free $5-$25 limits."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from unittest.mock import patch

from tests.test_woolix_food import FoodCase
from utils import shop_db as sdb, woolix_client
from utils.order_helpers import service_category, service_fulfillment


class TestSevenNow(FoodCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db.update_settings(lambda st: st["services"]["sevennow"].update(enabled=True))
        self.sess.service_key = "sevennow"

    def test_registration_and_zero_supplier_names(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                svc = db.get_settings()["services"]["sevennow"]
                self.assertFalse(svc["enabled"])
                self.assertEqual(svc["provider"], "woolix")
                self.assertEqual(woolix_client.SERVICES["sevennow"]["brand"], "7now")
                self.assertTrue(woolix_client.SERVICES["sevennow"]["offline"])
                self.assertTrue(woolix_client.SERVICES["sevennow"]["delivery"])
                self.assertEqual(woolix_client.SERVICES["sevennow"]["min_subtotal_cents"], 500)
                self.assertEqual(woolix_client.SERVICES["sevennow"]["max_total_cents"], 2500)
                self.assertEqual(service_category("sevennow", svc), "restaurants")
                self.assertEqual(service_fulfillment("sevennow", svc), {"pickup", "delivery"})
                self.assertIsNone(re.search(r"\b(woolix|nova|oh-my-otp)\b", svc["name"] + " " + svc["description"], re.I))
            finally:
                db._conn.close()

    async def test_min_subtotal_and_max_total_enforced(self):
        it = self.interaction()
        with patch.dict(woolix_client.SERVICES["sevennow"], {"offline": False}):
            # Below $5 minimum
            self.food.quote.update(subtotal_cents=499, total_cents=540)
            await self.shop.woolix.food_review(it, self.sess)
            self.assertIn("$5.00 minimum", str(it.edits[-1]["embed"].to_dict()))
            self.assertEqual(self.sess.quoted_code, "")

            # Total over $25 (even though subtotal is under $25!) — keeps it 100% card-free
            self.food.quote.update(subtotal_cents=2200, total_cents=2501)
            await self.shop.woolix.food_review(it, self.sess)
            self.assertIn("over the $25.00 limit", str(it.edits[-1]["embed"].to_dict()))
            self.assertEqual(self.sess.quoted_code, "")

            # Exact $25.00 total allowed
            self.food.quote.update(subtotal_cents=2200, total_cents=2500)
            await self.shop.woolix.food_review(it, self.sess)
            self.assertEqual(self.sess.quoted_code, "3f9a2c")

            # Re-quote catches total pushed over $25.00
            self.food.quote.update(subtotal_cents=2200, total_cents=2550)
            err = await self.shop.woolix.requote_food(self.sess)
            self.assertIn("over the $25.00 limit", err)

    async def test_offline_guard_blocks_review(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.assertIn("temporarily unavailable", str(it.edits[-1]["embed"].to_dict()))
        self.assertEqual(self.sess.quoted_code, "")

    async def test_intro_shows_5_to_25_limit(self):
        it = self.interaction()
        with patch.dict(woolix_client.SERVICES["sevennow"], {"offline": False}):
            await self.shop.woolix.food_intro(it, self.sess)
        self.assertIn("$5.00 min – $25.00 max total", str(it.edits[-1]["embed"].to_dict()))


if __name__ == "__main__":
    unittest.main()
