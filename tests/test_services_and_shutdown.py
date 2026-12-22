"""Chevron (oh-my-otp), KFC (Woolix), graceful shutdown, and the lifecycle runner."""

import asyncio
import os
import signal
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from utils import shop_db as sdb
from utils.otp_client import OTPClient, parse_stock
from utils.shop_db import ShopDB
from utils.woolix_client import (
    KFC_TIER_BY_KEY, SERVICES, build_order_body, normalize_kfc_rewards, normalize_stores, offer_key,
    sanitize_receipt,
)


class FakeUser:
    def __init__(self, uid):
        self.id = uid
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    def __str__(self):
        return f"user{self.id}"


CHEVRON_ACCOUNT = {"phone": "5551234567", "email": "user@example.com", "password": "pw123",
                   "welcomeSubText": "10c off per gallon", "offerExpiry": "2027-01-31",
                   "location_check": "https://www.chevrontexacorewards.com/en_us/home/loyalty-station-locator.html"}


class ShopCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from commands.shop import Shop
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.shop = Shop(MagicMock(), db=self.db)
        self.shop.otp = MagicMock()
        self.shop.otp.configured = True
        self.shop.otp.balance = AsyncMock(return_value=50.0)
        self.shop.otp.close = AsyncMock()
        self.shop.stripe.close = AsyncMock()
        self.calls = []
        self.purchase_gate: asyncio.Event | None = None

        async def stock(service):
            return {"1": 25939} if service == "chevron" else {"4": 86, "5": 49, "7": 0, "8": 31, "11": 0, "12": 0}

        async def purchase(service, offer, qty, key):
            self.calls.append((service, offer, qty, key))
            if self.purchase_gate is not None:
                await self.purchase_gate.wait()
            accounts = ([dict(CHEVRON_ACCOUNT) for _ in range(qty)] if service == "chevron" else
                        [{"deal": int(offer), "expiration": "2026-12-31", "barcode_url": "https://x/b.png",
                          "extraCareNumber": "123"} for _ in range(qty)])
            return {"status": "success", "cost": 1.5 * qty, "balance": 40.0, "track_id": "T1", "accounts": accounts}
        self.shop.otp.stock = stock
        self.shop.otp.purchase = purchase
        self.shop.dm = AsyncMock(return_value=None)
        self.shop.alert_owner = AsyncMock()
        self.shop.log = AsyncMock()
        self.shop.refresh_dashboard_soon = AsyncMock()
        self.user = FakeUser(42)

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def enable(self, *keys):
        def m(st):
            for k in keys:
                st["services"][k]["enabled"] = True
        self.db.update_settings(m)


# ── Chevron ─────────────────────────────────────────────────────────────


class TestChevronParsing(unittest.IsolatedAsyncioTestCase):
    def test_single_product_stock(self):
        data = {"status": "success", "stock": {"chevron": 25939}, "service": "chevron"}
        self.assertEqual(parse_stock(data, "chevron"), {"1": 25939})

    def test_cvs_stock_unchanged(self):
        data = {"status": "success", "stock": {"cvs": {"4": 77, "5": 78, "11": 0}}, "service": "cvs"}
        self.assertEqual(parse_stock(data, "cvs"), {"4": 77, "5": 78, "11": 0})

    async def test_purchase_body_has_offer_only_for_cvs(self):
        client = OTPClient("k")
        client._post = AsyncMock(return_value={"status": "success"})
        await client.purchase("chevron", "1", 2, "key-1")
        self.assertEqual(client._post.call_args.args[1], {"service": "chevron", "qty": 2})
        await client.purchase("cvs", "4", 3, "key-2")
        self.assertEqual(client._post.call_args.args[1], {"service": "cvs", "qty": 3, "offer": 4})
        self.assertEqual(client._post.call_args.args[2], {"Idempotency-Key": "key-2"})


class TestChevronShop(ShopCase):
    def test_starts_disabled_with_one_offer(self):
        svc = self.shop.settings()["services"]["chevron"]
        self.assertFalse(svc["enabled"])
        self.assertEqual(list(svc["offers"]), ["1"])

    async def test_disabled_cannot_be_bought(self):
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.purchase(self.user, "chevron", "1", 1)
        self.assertFalse(out.ok)
        self.assertEqual(self.calls, [])

    async def test_purchase_delivers_account_embeds(self):
        self.enable("chevron")
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.purchase(self.user, "chevron", "1", 2)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.db.get_balance(42), 400)
        self.assertEqual(out.order["cost_cents"], 300)
        self.assertEqual(self.calls[0][:3], ("chevron", "1", 2))
        self.assertEqual(await self.shop.deliver(self.user, out.order), "dm")
        header, first, _second = self.user.sent[0]["embeds"]
        self.assertIn("Chevron", header.title)
        self.assertIn("Chevron Texaco Rewards app", header.description)
        fields = {f.name: f.value for f in first.fields}
        self.assertEqual(fields["Password"], "`pw123`")
        self.assertEqual(fields["Offer"], "10c off per gallon")
        self.assertIn("Find a participating station", first.description)
        self.assertNotIn("location_check", fields)

    async def test_dashboard_lists_chevron_with_stock(self):
        self.enable("chevron")
        self.shop.woolix.service_ready = lambda k: False
        embed = await self.shop.dashboard_embed()
        chevron = next(f for f in embed.fields if "Chevron" in f.name)
        self.assertIn("25939 in stock", chevron.value)
        self.assertIn("how many you want", embed.description)   # no food on sale: the original steps


# ── KFC ─────────────────────────────────────────────────────────────────


class TestKfcClient(unittest.TestCase):
    def test_tiers_follow_the_docs(self):
        self.assertEqual({k: KFC_TIER_BY_KEY[k] for k in ("1", "4", "5", "8", "9", "14", "15", "18")},
                         {"1": "12", "4": "12", "5": "8", "8": "8", "9": "4", "14": "4", "15": "2", "18": "2"})
        self.assertEqual(offer_key("kfc", "6"), "8")
        self.assertEqual(offer_key("kfc", "99"), "12")        # unknown: never undercharge

    def test_rewards_are_tiered_sorted_and_mismatches_dropped(self):
        data = {"rewards": [
            {"key": "6", "credits": 8, "title": "3pc Tenders Combo ($9.99)"},
            {"key": "16", "credits": 2, "title": "Individual Side"},
            {"key": "2", "credits": 2, "title": "Mispriced Big Box"},     # docs say 12: skip it
            {"key": "40", "credits": 2, "title": "Unknown"},              # not a documented key
            {"title": "no key"},
        ]}
        items = normalize_kfc_rewards(data)
        self.assertEqual([(i["id"], i["tier"]) for i in items], [("16", "2"), ("6", "8")])

    def test_stores_skip_closed_and_drive_thru_only(self):
        data = {"stores": [
            {"id": "A1", "name": "KFC - Culver", "addr": "1 Main St", "city": "Irvine", "state": "CA", "distance": 1.8,
             "accepting_online_orders": True, "occasions": ["CARRYOUT", "DRIVE_THRU"]},
            {"id": "B2", "name": "Closed", "accepting_online_orders": False},
            {"id": "C3", "name": "Drive only", "occasions": ["DRIVE_THRU"]},
        ]}
        stores = normalize_stores("kfc", data)
        self.assertEqual([s["id"] for s in stores], ["A1"])
        self.assertEqual(stores[0]["detail"], "1.8 mi · 1 Main St, Irvine, CA")

    def test_order_body(self):
        body = build_order_body("kfc", {"store": "A1", "item_id": "6"}, submit=True, first_name="A", last_name="B")
        self.assertEqual(body, {"store_number": "A1", "reward_key": "6", "occasion": "CARRYOUT", "submit": True,
                                "first_name": "A", "last_name": "B"})
        self.assertNotIn("card", build_order_body("kfc", {"store": "A1", "item_id": "6"}, submit=True,
                                                  card={"number": "4111"}))

    def test_receipt_drops_internal_ids(self):
        clean = sanitize_receipt({"order_id": "123", "olo_id": "x9", "vendor_id": "Y1", "credit_used": 8})
        self.assertEqual(clean, {"order_id": "123"})

    def test_no_card_needed(self):
        self.assertFalse(SERVICES["kfc"].get("card"))


class FakeWoolix:
    configured = True
    has_card = False

    def __init__(self):
        self.placed = []
        self.gate: asyncio.Event | None = None

    async def kfc_rewards(self, store):
        return [{"id": "16", "name": "Individual Side", "tier": "2"}, {"id": "6", "name": "3pc Tenders Combo", "tier": "8"}]

    async def place_order(self, service, sel, *, submit, first_name="", last_name="", card=None):
        self.placed.append((service, dict(sel), submit))
        return "job1"

    async def wait_for_order(self, service, job_id, *, timeout=0, interval=0, on_step=None):
        if self.gate is not None:
            await self.gate.wait()
        return {"status": "confirmed", "receipt": {"order_id": "4411", "vendor_name": "KFC - Culver",
                                                   "items": ["3pc Tenders Combo"], "total": "$0.00",
                                                   "email": "kfc@example.com", "password": "pw"}}

    async def get_order(self, service, job_id):
        return await self.wait_for_order(service, job_id)

    async def close(self):
        pass


class WoolixCase(ShopCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from commands.woolix_shop import WoolixShop
        self.fake = FakeWoolix()
        self.shop.woolix = WoolixShop(self.shop, client=self.fake)


class TestKfcShop(WoolixCase):
    def sess(self, item_id="6", name="3pc Tenders Combo"):
        from commands.woolix_shop import Session
        return Session("kfc", user_id=42, zip="92618", store="A1", store_label="KFC - Culver",
                       item_id=item_id, item_name=name)

    def test_defaults_disabled_with_four_tiers(self):
        svc = self.shop.settings()["services"]["kfc"]
        self.assertFalse(svc["enabled"])
        self.assertEqual(svc["name"], "KFC")
        self.assertEqual(svc["provider"], "woolix")
        self.assertEqual({k: o["cost_cents"] for k, o in svc["offers"].items()}, {"2": 48, "4": 95, "8": 190, "12": 285})

    async def test_order_charges_the_items_tier(self):
        self.enable("kfc")
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess())
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.db.get_balance(42), 1000 - 350)
        self.assertEqual(out.order["offer"], "8")
        service, sel, submit = self.fake.placed[0]
        self.assertEqual((service, submit), ("kfc", True))
        self.assertEqual(build_order_body("kfc", sel, submit=True)["reward_key"], "6")

    async def test_disabled_tier_is_not_sold(self):
        self.enable("kfc")
        self.db.update_settings(lambda st: st["services"]["kfc"]["offers"]["2"].__setitem__("enabled", False))
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess("16", "Individual Side"))
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.placed, [])
        priced = self.shop.woolix._priced(self.sess(), await self.fake.kfc_rewards("A1"))
        self.assertEqual([i["id"] for i in priced], ["6"])
        self.assertEqual(priced[0]["desc"], "$3.50")

    async def test_dashboard_shows_from_price(self):
        self.enable("kfc")
        self.shop.woolix.service_ready = lambda k: k == "kfc"
        self.shop.otp.configured = False
        embed = await self.shop.dashboard_embed()
        from commands.shop import PICKUP_HEADING
        food = next(f.value for f in embed.fields if f.name == PICKUP_HEADING)
        self.assertIn("**KFC** — from **$1.00**", food)


# ── graceful shutdown ───────────────────────────────────────────────────


class TestGracefulShutdown(WoolixCase):
    async def test_shutdown_waits_for_a_running_purchase(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.purchase_gate = asyncio.Event()
        buying = asyncio.create_task(self.shop.purchase(self.user, "cvs", "8", 1))
        while not self.calls:
            await asyncio.sleep(0)
        self.assertEqual(self.shop.in_progress, 1)
        stopping = asyncio.create_task(self.shop.shutdown(5))
        await asyncio.sleep(0.05)
        self.assertFalse(stopping.done())                  # still waiting on the purchase
        self.purchase_gate.set()
        out = await buying
        self.assertTrue(out.ok)
        self.assertTrue(await stopping)                    # finished cleanly
        self.assertEqual(self.shop.in_progress, 0)

    async def test_shutdown_gives_up_after_grace(self):
        release = self.shop.enter_critical()
        self.assertFalse(await self.shop.shutdown(0.05))
        release()
        release()                                          # idempotent
        self.assertEqual(self.shop.in_progress, 0)

    async def test_draining_refuses_new_purchases_without_charging(self):
        self.db.adjust_balance(42, 1000, "topup")
        await self.shop.shutdown(0)
        out = await self.shop.purchase(self.user, "cvs", "8", 1)
        self.assertFalse(out.ok)
        self.assertIn("updating", out.message)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.assertEqual(self.calls, [])

    async def test_draining_refuses_food_orders_and_topups(self):
        from commands.woolix_shop import Session
        self.enable("taco")
        self.db.adjust_balance(42, 1000, "topup")
        await self.shop.shutdown(0)
        out = await self.shop.woolix.place(self.user, Session("taco", user_id=42, zip="1", store="s", item_id="22167"))
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.placed, [])
        self.assertEqual(self.db.get_balance(42), 1000)
        inter = MagicMock()
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.send_message = AsyncMock()
        await self.shop.create_topup(inter, 1000, "venmo", None)
        self.assertIn("updating", inter.response.send_message.call_args.args[0])
        self.assertEqual(self.db.count_payments_since(42, 0), 0)

    async def test_food_order_is_released_once_the_job_id_is_saved(self):
        """A deploy must not wait out the long live poll: after the job id is saved, reconcile() can finish it."""
        from commands.woolix_shop import Session
        self.enable("taco")
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.gate = asyncio.Event()
        placing = asyncio.create_task(self.shop.woolix.place(
            self.user, Session("taco", user_id=42, zip="1", store="s", item_id="22167", item_name="Taco")))
        while not self.fake.placed:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.shop.in_progress, 0)
        order = self.db.orders_with_status(sdb.ORDER_PROCESSING)[0]
        self.assertEqual(order["track_ids"], ["job1"])
        self.assertEqual(self.shop.woolix._load_meta(order["id"])["job_id"], "job1")   # saved for a resume
        self.assertTrue(await self.shop.shutdown(1))
        self.fake.gate.set()
        self.assertTrue((await placing).ok)

    async def test_checker_skips_while_draining(self):
        self.shop.run_checks = AsyncMock()
        self.shop.draining = True
        await self.shop._checker_tick()
        self.shop.run_checks.assert_not_called()


class FakeBot:
    def __init__(self, crash: Exception | None = None):
        self.crash = crash
        self.closed = False
        self.started = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def start(self, token):
        self.started.set()
        if self.crash:
            raise self.crash
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


@unittest.skipUnless(hasattr(signal, "SIGUSR1"), "requires POSIX signals")
class TestServe(unittest.IsolatedAsyncioTestCase):
    async def test_sigterm_drains_then_closes(self):
        from utils.lifecycle import serve
        bot = FakeBot()
        order = []

        async def drain():
            order.append("drain")
            self.assertFalse(bot.closed)
        task = asyncio.create_task(serve(bot, "t", drain, signals=(signal.SIGUSR1,)))
        await bot.started.wait()
        os.kill(os.getpid(), signal.SIGUSR1)
        await asyncio.wait_for(task, 2)
        self.assertEqual(order, ["drain"])
        self.assertTrue(bot.closed)

    async def test_crash_is_raised_without_draining(self):
        from utils.lifecycle import serve
        drain = AsyncMock()
        with self.assertRaises(RuntimeError):
            await serve(FakeBot(crash=RuntimeError("boom")), "t", drain, signals=(signal.SIGUSR1,))
        drain.assert_not_called()


if __name__ == "__main__":
    unittest.main()
