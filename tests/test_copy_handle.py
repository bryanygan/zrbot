"""Tests for CopyHandleButton on top-up payment views."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from commands import shop as shop_mod
from utils import shop_db as sdb


class TestCopyHandleButton(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(os.path.join(self.tmp.name, "s.db"))
        self.shop = SimpleNamespace(
            db=self.db,
            settings=lambda: self.db.get_settings(),
            method_label=lambda m, s=None: m.title(),
        )
        self._prev_shop = getattr(shop_mod, "_shop", None)
        shop_mod._shop = self.shop

    async def asyncTearDown(self):
        shop_mod._shop = self._prev_shop
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_labels_and_callback(self):
        cases = [
            ("paypal", "pay@example.com", "Copy email"),
            ("zelle", "zelle@example.com", "Copy email"),
            ("venmo", "@BGHype", "Copy username"),
            ("cashapp", "$bygan", "Copy username"),
        ]
        for method, handle, want_label in cases:
            p = {"id": 1, "user_id": 42, "method": method, "status": sdb.AWAITING,
                 "handle": handle, "charge_cents": 500, "code": "ZR-ABC123"}
            view = shop_mod.Shop.payment_view(self.shop, p)
            labels = [getattr(getattr(c, "item", c), "label", None) for c in view.children]
            self.assertIn("Copy code", labels)
            self.assertIn(want_label, labels)
            self.assertLessEqual(len(view.children), 5)

        # Card payments omit both Copy code and Copy email/username
        card_p = {"id": 2, "user_id": 42, "method": "card", "status": sdb.AWAITING,
                  "stripe_url": "https://checkout.stripe.com/test", "charge_cents": 500, "code": "ZR-CARD12"}
        card_view = shop_mod.Shop.payment_view(self.shop, card_p)
        card_labels = [getattr(getattr(c, "item", c), "label", None) for c in card_view.children]
        self.assertNotIn("Copy code", card_labels)
        self.assertNotIn("Copy email", card_labels)
        self.assertNotIn("Copy username", card_labels)

        # Callback sends raw handle ephemerally to owner only
        pay = self.db.create_payment(42, "venmo", 500, 500, time.time() + 1800, handle="@BGHype")
        btn = shop_mod.CopyHandleButton(pay["id"], label="Copy username")
        it = SimpleNamespace(
            user=SimpleNamespace(id=42),
            response=SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False),
        )
        await btn.callback(it)
        it.response.send_message.assert_awaited_once_with("@BGHype", ephemeral=True)

        # Wrong user rejected
        bad = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(send_message=AsyncMock(), is_done=lambda: False),
        )
        await btn.callback(bad)
        self.assertNotIn("@BGHype", str(bad.response.send_message.await_args))


if __name__ == "__main__":
    unittest.main()
