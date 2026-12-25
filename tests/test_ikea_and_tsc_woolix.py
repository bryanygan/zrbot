"""Tests for IKEA Family coupons (oh-my-otp + Woolix) and Woolix Tropical Smoothie Cafe."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from commands import shop as shop_mod
from utils import otp_client, shop_db as sdb, woolix_client
from utils.order_helpers import service_category, service_fulfillment


class TestIkeaAndWoolixTsc(unittest.IsolatedAsyncioTestCase):
    def test_woolix_tsc_is_switchable_backup_with_delivery(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                self.assertIn("tropicalsmoothie", sdb.SWITCHABLE)
                svcs = db.get_settings()["services"]
                self.assertEqual(svcs["tropicalsmoothie"]["provider"], "nova")
                self.assertEqual(svcs["tropicalsmoothie_2"]["provider"], "woolix")
                self.assertEqual(woolix_client.SERVICES["tropicalsmoothie"]["brand"], "tsc")
                self.assertTrue(woolix_client.SERVICES["tropicalsmoothie"]["delivery"])
                self.assertEqual(service_fulfillment("tropicalsmoothie", {"provider": "nova"}), {"pickup"})
                self.assertEqual(service_fulfillment("tropicalsmoothie_2", {"provider": "woolix"}), {"pickup", "delivery"})
                self.assertEqual(service_category("tropicalsmoothie_2", {"provider": "woolix"}), "drinks")
            finally:
                db._conn.close()

    async def test_otp_ikea_stock_and_purchase(self):
        raw = {"status": "success", "stock": {"ikea": {"20off": 29, "entree": 10}}}
        self.assertEqual(otp_client.parse_stock(raw, "ikea"), {"20off": 29, "entree": 10})
        self.assertEqual(otp_client._offer_key("ikea_20off"), "20off")
        self.assertEqual(otp_client._offer_key("ikea_entree"), "entree")
        client = otp_client.OTPClient("k")
        client._post = AsyncMock(return_value={"accounts": []})
        await client.purchase("ikea", "entree", 2, "idem-ikea")
        self.assertEqual(client._post.await_args.args[1], {"service": "ikea", "qty": 2, "offer": "entree"})

    async def test_woolix_ikea_client_methods(self):
        client = woolix_client.WoolixClient("k", "https://woolix.net")
        client._request = AsyncMock(return_value={"offers": [
            {"offer": "entree", "available": 10},
            {"offer": "20off", "available": 29},
        ]})
        self.assertEqual(await client.ikea_offers(), {"entree": 10, "20off": 29})
        await client.ikea_quote("20off", 1)
        self.assertEqual(client._request.await_args.kwargs["body"], {"offer": "20off", "qty": 1, "submit": False})
        await client.ikea_order("entree", 1, "idem-w1")
        self.assertEqual(client._request.await_args.kwargs["body"], {"offer": "entree", "qty": 1, "submit": True})
        self.assertEqual(client._request.await_args.kwargs["idempotency_key"], "idem-w1")

    def test_ikea_defaults_categories_and_embeds(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                svcs = db.get_settings()["services"]
                for key, c20, cent in (("ikea", 400, 275), ("ikea_woolix", 380, 261)):
                    svc = svcs[key]
                    self.assertFalse(svc["enabled"])
                    self.assertEqual(svc["offers"]["20off"]["price_cents"], 750)
                    self.assertEqual(svc["offers"]["20off"]["cost_cents"], c20)
                    self.assertEqual(svc["offers"]["entree"]["price_cents"], 500)
                    self.assertEqual(svc["offers"]["entree"]["cost_cents"], cent)
                    self.assertEqual(service_category(key, svc), "coupons")
                    self.assertEqual(service_fulfillment(key, svc), {"instant"})
                self.assertTrue(shop_mod.is_otp(svcs["ikea"]))
                self.assertTrue(shop_mod.is_woolix_coupon(svcs["ikea_woolix"]))
                self.assertTrue(shop_mod.is_stock_coupon(svcs["ikea_woolix"]))

                fake_shop = SimpleNamespace(
                    settings=lambda: db.get_settings(),
                    db=db,
                    offer_info=lambda s, sk, ok: (s["services"][sk], s["services"][sk]["offers"][ok]),
                )
                order = {
                    "id": 99,
                    "service": "ikea_woolix",
                    "offer": "entree",
                    "provider": "woolix_coupon",
                    "delivered_qty": 1,
                    "items": [{
                        "offer": "entree",
                        "label": "Restaurant Entrée for One",
                        "voucher_code": "AB12CD34",
                        "card_number": "6275980000000000001",
                        "member_name": "Jane Doe",
                        "expiration_date": "2027-01-24",
                        "card_url": "https://cards.example.com/ikea/abc123.png",
                    }],
                }
                embeds = shop_mod.Shop.coupon_embeds(fake_shop, order)
                d_emb = embeds[0].to_dict()
                self.assertEqual(d_emb["image"]["url"], "https://cards.example.com/ikea/abc123.png")
                self.assertIn("AB12CD34", str(d_emb))
                self.assertIn("2027-01-24", str(d_emb))
                hdr = shop_mod.Shop.order_header_embed(fake_shop, order).to_dict()
                self.assertIn("IKEA Family QR card image", hdr["description"])
            finally:
                db._conn.close()


if __name__ == "__main__":
    unittest.main()
