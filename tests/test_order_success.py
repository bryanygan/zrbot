"""Tests for persistent anonymous order-success counter & embeds."""

from __future__ import annotations

import os
import re
import tempfile
import unittest

from commands.shop import build_success_embed
from utils import shop_db as sdb


class TestOrderSuccess(unittest.TestCase):
    def test_persistent_counter_starts_at_35_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.db")
            db = sdb.ShopDB(path)
            self.assertEqual(db.claim_success_number(101, start_at=35), 35)
            self.assertIsNone(db.claim_success_number(101, start_at=35))
            self.assertEqual(db.claim_success_number(102, start_at=35), 36)
            db._conn.close()

            # Survives restart/reopen
            db2 = sdb.ShopDB(path)
            try:
                self.assertIsNone(db2.claim_success_number(101, start_at=35))
                self.assertEqual(db2.claim_success_number(103, start_at=35), 37)
                self.assertEqual(db2.kv_get("success_counter"), 37)
            finally:
                db2._conn.close()

    def test_embed_formats_and_privacy(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                svcs = db.get_settings()["services"]
                cases = [
                    ({"id": 1, "service": "cvs", "offer": "11", "delivered_qty": 1, "unit_price_cents": 150, "created_at": 1797638400},
                     "Saved **$9.50**", True),
                    ({"id": 2, "service": "cvs", "offer": "50%", "delivered_qty": 1, "unit_price_cents": 10, "created_at": 1797638400},
                     "50% off coupon delivered", False),
                    ({"id": 3, "service": "wingstop", "offer": "1", "delivered_qty": 1, "unit_price_cents": 819, "list_price_cents": 2275, "created_at": 1797638400},
                     "Saved **$14.56**", False),
                    ({"id": 4, "service": "fiveguys_2", "offer": "1", "delivered_qty": 1, "unit_price_cents": 1086, "list_price_cents": None, "created_at": 1797638400},
                     "Saved **$16.29**", False),
                    ({"id": 5, "service": "sevenbrew", "offer": "1", "delivered_qty": 1, "unit_price_cents": 100, "list_price_cents": 100, "created_at": 1797638400},
                     "Order delivered", False),
                    ({"id": 6, "service": "ikea_woolix", "offer": "20off", "delivered_qty": 1, "unit_price_cents": 750, "created_at": 1797638400},
                     "Saved **$12.50**", False),
                ]
                banned = re.compile(r"\b(woolix|nova|oh-my-otp|ohmyotp|free)\b", re.I)
                for i, (order, want, inc_date) in enumerate(cases, 35):
                    emb = build_success_embed(order, svcs[order["service"]], i, include_date=inc_date).to_dict()
                    blob = str(emb)
                    self.assertEqual(emb["title"], f"✅ Success #{i}")
                    self.assertIn(want, emb["description"])
                    self.assertNotIn(" 2", emb["description"])
                    self.assertIsNone(banned.search(blob), blob)
                    if inc_date:
                        self.assertIn("<t:1797638400:d>", emb["description"])
                    else:
                        self.assertNotIn("<t:", emb["description"])
            finally:
                db._conn.close()


if __name__ == "__main__":
    unittest.main()
