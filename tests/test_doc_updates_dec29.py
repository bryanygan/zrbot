"""Tests for Dec 29, 2026 updates: offline Woolix brands, new Woolix/Nova chains, Stripe backoff, stdout logging."""

from __future__ import annotations

import io
import logging
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from commands import shop
from utils import logsafe, nova_client, shop_db as sdb, woolix_client
from utils.order_helpers import service_category, service_fulfillment


class TestDocUpdatesDec29(unittest.IsolatedAsyncioTestCase):
    def test_smoothieking_and_sevennow_offline_on_woolix_only(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                db.update_settings(lambda st: (
                    st["services"]["smoothieking"].update(enabled=True),
                    st["services"]["smoothieking_2"].update(enabled=True),
                    st["services"]["sevennow"].update(enabled=True),
                ))
                svcs = db.get_settings()["services"]
                self.assertTrue(woolix_client.SERVICES["smoothieking"]["offline"])
                self.assertTrue(woolix_client.SERVICES["sevennow"]["offline"])
                self.assertFalse(svcs["smoothieking"]["enabled"])
                self.assertFalse(svcs["sevennow"]["enabled"])
                # Nova alt channel stays unaffected
                self.assertEqual(svcs["smoothieking_2"]["provider"], "nova")
                self.assertTrue(svcs["smoothieking_2"]["enabled"])
            finally:
                db._conn.close()

    def test_new_woolix_and_nova_chains_registered_disabled(self):
        expected_woolix = {
            "chilis": ("chilis", 10000, False),
            "pfchangs": ("pfchangs", 10000, True),
            "mellowmushroom": ("mellowmushroom", 10000, False),
            "cpk": ("cpk", 10000, True),
            "tgifridays": ("tgifridays", 10000, True),
            "dennys": ("dennys", 10000, False),
            "mendocino": ("mendocino", 10000, False),
            "bahia": ("bahia", 10000, False),
            "applebees": ("applebees", 10000, True),
            "outback": ("outback", 10000, True),
            "carrabbas": ("carrabbas", 10000, True),
            "bonefishgrill": ("bonefishgrill", 10000, True),
            "daveandbusters": ("daveandbusters", 10000, True),
            "coopershawk": ("coopershawk", 10000, True),
            "flemings": ("flemings", 10000, True),
            "pilot": ("pilot", 20000, True),
            "peets": ("peets", 20000, False),
        }
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(os.path.join(d, "s.db"))
            try:
                svcs = db.get_settings()["services"]
                for key, (brand, max_sub, offline) in expected_woolix.items():
                    spec = woolix_client.SERVICES[key]
                    svc = svcs[key]
                    self.assertEqual(spec["brand"], brand)
                    self.assertEqual(spec["max_subtotal_cents"], max_sub)
                    self.assertEqual(bool(spec.get("offline")), offline, key)
                    self.assertFalse(svc["enabled"])
                    self.assertEqual(svc["provider"], "woolix")
                    self.assertIsNone(re.search(r"\b(woolix|nova|oh-my-otp)\b", svc["name"] + " " + svc["description"], re.I))

                self.assertEqual(woolix_client.SERVICES["dennys"]["min_subtotal_cents"], 500)
                self.assertEqual(woolix_client.SERVICES["coopershawk"]["min_subtotal_cents"], 100)
                self.assertTrue(woolix_client.SERVICES["coldstone"]["offline"])

                self.assertIn("pilot", sdb.SWITCHABLE)
                self.assertEqual(svcs["pilot_2"]["provider"], "nova")
                self.assertEqual(nova_client.SERVICES["pilot"]["prefix"], "/pfj")
                self.assertFalse(svcs["pilot_2"]["enabled"])

                self.assertIn("peets", sdb.SWITCHABLE)
                self.assertEqual(svcs["peets_2"]["provider"], "nova")
                self.assertEqual(nova_client.SERVICES["peets"]["prefix"], "/pc")
                self.assertEqual(svcs["peets"]["provider"], "woolix")
                self.assertFalse(svcs["peets"]["enabled"])
                self.assertFalse(svcs["peets_2"]["enabled"])
                self.assertEqual(service_category("peets", svcs["peets"]), "drinks")
                self.assertEqual(service_fulfillment("peets", svcs["peets"]), {"pickup", "delivery"})
                self.assertEqual(service_fulfillment("peets_2", svcs["peets_2"]), {"pickup"})
                self.assertIsNone(re.search(r"\b(woolix|nova|oh-my-otp)\b", svcs["peets"]["name"] + " " + svcs["peets"]["description"], re.I))
            finally:
                db._conn.close()

    async def test_closed_stripe_session_polling_backs_off(self):
        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(Path(d) / "shop.db")
            try:
                s = shop.Shop(MagicMock(), db=db)
                s.dm = AsyncMock()
                s.log = AsyncMock()
                s.alert_owner = AsyncMock()
                s.stripe = MagicMock(configured=True)
                now = time.time()
                p = db.create_payment(42, "card", 1000, 1060, now + 600)
                db.update_payment(p["id"], status=sdb.CANCELLED, resolved_at=now, stripe_session_id="cs_closed")
                s.stripe.get_checkout = AsyncMock(return_value={
                    "id": "cs_closed", "amount_total": 1060, "currency": "usd",
                    "client_reference_id": p["code"], "status": "expired", "payment_status": "unpaid",
                })
                await s._check_stripe()
                self.assertEqual(s.stripe.get_checkout.await_count, 1)
                await s._check_stripe()
                self.assertEqual(s.stripe.get_checkout.await_count, 1)   # skipped within backoff window
                s._stripe_checked_at[p["id"]] -= shop.CLOSED_STRIPE_RECHECK_SECONDS + 1
                await s._check_stripe()
                self.assertEqual(s.stripe.get_checkout.await_count, 2)   # polled again after backoff
            finally:
                db._conn.close()

    def test_setup_logging_routes_info_to_stdout_and_warn_to_stderr(self):
        root = logging.getLogger()
        old_handlers = list(root.handlers)
        old_level = root.level
        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            with patch("sys.stdout", out_buf), patch("sys.stderr", err_buf), patch.object(logsafe, "log_dir") as mock_dir:
                with tempfile.TemporaryDirectory() as d:
                    mock_dir.return_value = Path(d)
                    logsafe.setup_logging()
                    test_log = logging.getLogger("zrbot.test.streams")
                    test_log.info("hello info")
                    test_log.warning("hello warn")
                    for h in list(root.handlers):
                        h.close()
        finally:
            root.handlers = old_handlers
            root.setLevel(old_level)
        self.assertIn("hello info", out_buf.getvalue())
        self.assertNotIn("hello warn", out_buf.getvalue())
        self.assertIn("hello warn", err_buf.getvalue())
        self.assertNotIn("hello info", err_buf.getvalue())

    async def test_services_screen_paginates_past_50_and_woolixcheck_autocompletes(self):
        from commands import shop_admin, woolix_shop
        import discord
        from discord.ext import commands

        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(Path(d) / "shop.db")
            try:
                s = shop.Shop(MagicMock(), db=db)
                inter = MagicMock()
                inter.response.is_done.return_value = False
                inter.response.edit_message = AsyncMock()
                await shop_admin.services_screen(s, inter, page=1)
                kw = inter.response.edit_message.call_args.kwargs
                kw["view"].to_components()
                toggles = [c for c in kw["view"].children if isinstance(c, shop_admin.ServiceToggleSelect)]
                self.assertIn("coldstone_2", {o.value for t in toggles for o in t.options})
                self.assertIn("page 2/2", kw["embed"].footer.text)

                bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
                woolix_shop.setup(bot, s)
                cmd = bot.tree.get_command("woolixcheck")
                self.assertIsNotNone(cmd)
                self.assertTrue(cmd.get_parameter("service").autocomplete)
                ac = cmd._params["service"].autocomplete
                res = await ac(MagicMock(), "pilot")
                self.assertTrue(any(c.value == "pilot" for c in res))
                all_res = await ac(MagicMock(), "")
                self.assertEqual(len(all_res), 25)
            finally:
                db._conn.close()

    async def test_shopadmin_home_and_pricing_stay_under_6000_chars(self):
        from commands import shop_admin

        with tempfile.TemporaryDirectory() as d:
            db = sdb.ShopDB(Path(d) / "shop.db")
            try:
                # Stress test: every single service enabled at once
                db.update_settings(lambda st: [v.update(enabled=True) for v in st["services"].values()])
                s = shop.Shop(MagicMock(), db=db)
                s.get_stock = AsyncMock(return_value=None)
                s.otp.balance = AsyncMock(return_value=10.0)
                home = await shop_admin.build_home_embed(s)
                self.assertLessEqual(len(home), 6000)

                for page in (0, 1):
                    inter = MagicMock()
                    inter.response.is_done.return_value = False
                    inter.response.edit_message = AsyncMock()
                    await shop_admin.pricing_screen(s, inter, page=page)
                    kw = inter.response.edit_message.call_args.kwargs
                    self.assertLessEqual(len(kw["embed"]), 6000)
                    kw["view"].to_components()
            finally:
                db._conn.close()


if __name__ == "__main__":
    unittest.main()
