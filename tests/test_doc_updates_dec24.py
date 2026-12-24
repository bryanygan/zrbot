"""Tests for Dec 24, 2026 doc updates: Woolix offline/Five Guys cap, Nova TS/DB/NBC, CVS 50% offer."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import AsyncMock

from commands.nova_shop import price_text
from utils import nova_client, otp_client, shop_db as sdb, woolix_client


class TestDocUpdatesDec24(unittest.IsolatedAsyncioTestCase):
    def test_woolix_offline_brands_and_fiveguys_cap(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                db.update_settings(lambda st: (
                    st["services"]["carlsjr"].update(enabled=True),
                    st["services"]["hardees"].update(enabled=True),
                    st["services"]["wingstop_2"].update(enabled=True),
                    st["services"]["fiveguys"].update(enabled=True),
                ))
                svcs = db.get_settings()["services"]
                self.assertFalse(svcs["carlsjr"]["enabled"])
                self.assertFalse(svcs["hardees"]["enabled"])
                self.assertFalse(svcs["wingstop_2"]["enabled"])
                self.assertTrue(svcs["fiveguys"]["enabled"])
                self.assertFalse(woolix_client.SERVICES["fiveguys"]["delivery"])
                self.assertEqual(woolix_client.SERVICES["fiveguys"]["max_subtotal_cents"], 9000)
                self.assertTrue(woolix_client.SERVICES["carlsjr"]["offline"])
                self.assertTrue(woolix_client.SERVICES["hardees"]["offline"])
                self.assertTrue(woolix_client.SERVICES["wingstop"]["offline"])
            finally:
                db._conn.close()

    def test_new_nova_services_registered_disabled_with_pricing(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                svcs = db.get_settings()["services"]
                ts = svcs["tropicalsmoothie"]
                self.assertEqual((ts["provider"], ts["enabled"]), ("nova", False))
                self.assertEqual(ts["offers"]["1"]["percent"], 40)
                self.assertEqual(nova_client.SERVICES["tropicalsmoothie"]["prefix"], "/ts")

                db_n = svcs["dbros_nova"]
                self.assertEqual((db_n["provider"], db_n["enabled"]), ("nova", False))
                self.assertEqual((db_n["offers"]["1"]["price_cents"], db_n["offers"]["1"]["cost_cents"]), (110, 50))
                self.assertEqual(price_text(db_n), "**$1.10** per drink")

                nbc_n = svcs["nbc_nova"]
                self.assertEqual((nbc_n["provider"], nbc_n["enabled"]), ("nova", False))
                self.assertEqual((nbc_n["offers"]["1"]["price_cents"], nbc_n["offers"]["1"]["cost_cents"]), (185, 100))
                self.assertEqual(price_text(nbc_n), "**$1.85** per Bundtlet")
            finally:
                db._conn.close()

    async def test_cvs_50_percent_stock_and_purchase(self):
        self.assertEqual(otp_client.parse_stock({"stock": {"4": 12, "50%": 8}}, "cvs"), {"4": 12, "50%": 8})
        self.assertEqual(otp_client._offer_key("50pct"), "50%")
        self.assertEqual(otp_client._offer_key("cvs50pct"), "50%")
        client = otp_client.OTPClient("k")
        client._post = AsyncMock(return_value={"accounts": []})
        await client.purchase("cvs", "50%", 1, "idem-1")
        args = client._post.await_args
        self.assertEqual(args.args[1], {"service": "cvs", "qty": 1, "offer": "50%"})
        cvs_50 = sdb.DEFAULT_SETTINGS["services"]["cvs"]["offers"]["50%"]
        self.assertEqual((cvs_50["price_cents"], cvs_50["cost_cents"]), (10, 1))


if __name__ == "__main__":
    unittest.main()
