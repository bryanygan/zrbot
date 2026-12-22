"""Tests for the Woolix free-food shop services."""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from commands.woolix_shop import STUCK_AFTER_SECONDS, Session, WoolixShop
from utils import card_pool as cp
from utils.card_pool import CardPool, make_key, parse_cards
from utils import shop_db as sdb
from utils.otp_client import OTPError
from utils.shop_db import ShopDB
from utils.woolix_client import (
    SERVICES, WoolixClient, WoolixError, build_order_body, normalize_extras, normalize_options, normalize_slots,
    normalize_stores, offer_key, receipt_fields,
)


class TestClientParsing(unittest.TestCase):
    def test_taco_and_simple_stores(self):
        taco = normalize_stores("taco", {"stores": [{"store_number": "041595", "miles": 0.28, "address": "8389 Mira Mesa"}]})
        self.assertEqual(taco, [{"id": "041595", "label": "8389 Mira Mesa", "detail": "0.28 mi"}])
        boj = normalize_stores("boj", {"stores": [{"id": "1528", "name": "Brooklyn", "address": "1 Main", "miles": 0.4}]})
        self.assertEqual(boj[0]["id"], "1528")
        self.assertIn("0.4 mi", boj[0]["detail"])

    def test_dbros_skips_drive_thru_only_stores(self):
        stores = normalize_stores("dbros", {"stores": [
            {"vendor_id": "1", "name": "A", "can_pickup": True},
            {"vendor_id": "2", "name": "B", "can_pickup": False, "requires_car": True},
        ]})
        self.assertEqual([s["id"] for s in stores], ["1"])

    def test_garbage_is_tolerated(self):
        self.assertEqual(normalize_stores("boj", {}), [])
        self.assertEqual(normalize_stores("boj", {"stores": ["x", {"name": "no id"}]}), [])
        self.assertEqual(normalize_options({"options": [{"id": 4, "name": "Choc"}, {"name": "x"}]}), [{"id": "4", "name": "Choc"}])
        self.assertEqual(normalize_slots({"slots": [{"at": "2026-10-01 17:00:00", "label": "5:00 PM"}, {}]}),
                         [{"at": "2026-10-01 17:00:00", "label": "5:00 PM"}])

    def test_order_bodies(self):
        sel = {"zip": "92126", "store": "041595", "item_id": "22167", "item_name": "Beefy",
               "product_id": "22167", "option_id": "", "slot_at": ""}
        taco = build_order_body("taco", sel, submit=True, owner_id="99")
        self.assertEqual(taco, {"zip": "92126", "store": "041595", "occasion": "pick up", "sku": "22167",
                                "submit": True, "owner_id": "99"})
        dbros = build_order_body("dbros", {"store": "227859", "item_id": "73517642", "product_id": "73517642",
                                           "item_name": "Chai", "option_id": "1,2"}, submit=False)
        self.assertEqual(dbros["vendor_id"], "227859")
        self.assertEqual(dbros["product_id"], 73517642)
        self.assertEqual(dbros["option_id"], "1,2")
        self.assertIs(dbros["submit"], False)
        self.assertNotIn("owner_id", dbros)
        simple = build_order_body("insomnia", {"zip": "10003", "store": "1238", "item_id": "4", "slot_at": "2026-10-01 17:00:00"},
                                  submit=True, first_name="A", last_name="B")
        self.assertEqual(simple["flavor"], "4")
        self.assertEqual(simple["pickup_time"], "2026-10-01 17:00:00")
        self.assertEqual((simple["first_name"], simple["last_name"]), ("A", "B"))

    def test_pickup_name_needs_both_parts(self):
        body = build_order_body("boj", {"zip": "1", "store": "2", "item_id": "3"}, submit=True, first_name="Only")
        self.assertNotIn("first_name", body)

    def test_receipt_fields_hide_billing_and_dedupe(self):
        fields = dict(receipt_fields({"pickup_number": "947279", "name": "James", "customer_name": "James",
                                      "items": ["1x Taco"], "credit_remaining": 18, "total": "$0.00", "extra_thing": "x"}))
        self.assertEqual(fields["Pickup number"], "947279")
        self.assertEqual(fields["Items"], "1x Taco")
        self.assertNotIn("Credit remaining", fields)
        self.assertNotIn("Customer name", fields)
        self.assertEqual(fields["Extra thing"], "x")
        self.assertEqual(receipt_fields(None), [])


class TestClientHttp(unittest.IsolatedAsyncioTestCase):
    async def test_no_key_raises(self):
        with self.assertRaises(WoolixError):
            await WoolixClient("")._request("GET", "/x")

    async def test_place_order_never_retries_and_reads_job_id(self):
        client = WoolixClient("k", owner_id="7")
        client._request = AsyncMock(return_value={"job_id": "abc", "status": "queued"})
        job = await client.place_order("taco", {"zip": "92126", "store": "1", "item_id": "22167"}, submit=True)
        self.assertEqual(job, "abc")
        kwargs = client._request.await_args.kwargs
        self.assertEqual(kwargs["retries"], 0)
        self.assertEqual(kwargs["body"]["owner_id"], "7")
        client._request = AsyncMock(return_value={})
        with self.assertRaises(WoolixError):
            await client.place_order("taco", {"zip": "92126", "store": "1", "item_id": "22167"}, submit=True)

    async def test_wait_returns_final_and_tolerates_transient_errors(self):
        client = WoolixClient("k")
        replies = [WoolixError(0, "network"), {"status": "running", "step": "cart"}, {"status": "confirmed", "receipt": {"a": 1}}]

        async def get_order(service, job):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        client.get_order = get_order
        steps = []

        async def on_step(step):
            steps.append(step)
        snap = await client.wait_for_order("taco", "j", timeout=30, interval=0, on_step=on_step)
        self.assertEqual(snap["status"], "confirmed")
        self.assertEqual(steps, ["cart"])

    async def test_wait_times_out_with_last_snapshot_and_raises_on_404(self):
        client = WoolixClient("k")
        client.get_order = AsyncMock(return_value={"status": "running"})
        snap = await client.wait_for_order("taco", "j", timeout=0.01, interval=0.5)
        self.assertEqual(snap["status"], "running")
        client.get_order = AsyncMock(side_effect=WoolixError(404, "no such order"))
        with self.assertRaises(WoolixError):
            await client.wait_for_order("taco", "j", timeout=5, interval=0)


class FakeUser:
    def __init__(self, uid):
        self.id = uid
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    def __str__(self):
        return f"user{self.id}"


class FakeWoolix:
    configured = True

    def __init__(self):
        self.placed = []
        self.cards_sent = []
        self.has_card = False
        self.place_error = None
        self.snap = {"status": "confirmed", "receipt": {"pickup_number": "947279", "ready_at": "10:56 AM", "total": "$0.00",
                                                       "credit_remaining": 18}}

    async def place_order(self, service, sel, *, submit, first_name="", last_name="", card=None):
        self.cards_sent.append(card)
        if self.place_error:
            raise self.place_error
        self.placed.append((service, sel, submit))
        return "job1"

    async def wait_for_order(self, service, job_id, *, timeout=0, interval=0, on_step=None):
        return self.snap

    async def get_order(self, service, job_id):
        return self.snap


class WoolixFlowCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from commands.shop import Shop
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.shop = Shop(MagicMock(), db=self.db)
        self.extra_dbs = []
        self.fake = FakeWoolix()
        self.shop.woolix = WoolixShop(self.shop, client=self.fake)
        self.shop.dm = AsyncMock(return_value=None)
        self.shop.alert_owner = AsyncMock()
        self.shop.log = AsyncMock()
        self.shop.refresh_dashboard_soon = AsyncMock()
        self.shop.otp = MagicMock()
        self.shop.otp.configured = True
        self.user = FakeUser(42)
        self.sess = Session("taco", user_id=42, zip="92126", store="041595", store_label="8389 Mira Mesa",
                            item_id="22167", item_name="Beefy 5-Layer Burrito")

        def enable(st):
            st["services"]["taco"]["enabled"] = True
        self.db.update_settings(enable)

    async def asyncTearDown(self):
        for db in [self.db, *self.extra_dbs]:
            db._conn.close()
        self.tmp.cleanup()

    async def place(self, **kw):
        return await self.shop.woolix.place(self.user, self.sess, **kw)


class TestPlaceOrder(WoolixFlowCase):
    async def test_success_charges_and_builds_receipt(self):
        self.db.adjust_balance(42, 500, "topup")
        out = await self.place(expected_price=100)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.db.get_balance(42), 400)
        order = out.order
        self.assertEqual((order["status"], order["delivered_qty"], order["track_ids"]), (sdb.ORDER_DELIVERED, 1, ["job1"]))
        self.assertEqual(self.fake.placed[0][0], "taco")
        self.assertTrue(self.fake.placed[0][2])   # a real order, not a dry run
        self.assertEqual(await self.shop.deliver(self.user, order), "dm")
        embeds = self.user.sent[0]["embeds"]
        self.assertEqual(len(embeds), 2)           # header + receipt
        names = {f.name: f.value for f in embeds[1].fields}
        self.assertEqual(names["Pickup number"], "947279")
        self.assertEqual(names["Store"], "8389 Mira Mesa")
        self.assertNotIn("Credit remaining", names)

    async def test_insufficient_funds_does_not_place(self):
        self.db.adjust_balance(42, 50, "topup")
        out = await self.place()
        self.assertFalse(out.ok)
        self.assertTrue(out.reconfirm)
        self.assertEqual(self.fake.placed, [])
        self.assertEqual(self.db.get_balance(42), 50)

    async def test_price_change_blocks(self):
        self.db.adjust_balance(42, 500, "topup")
        out = await self.place(expected_price=50)
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 500)
        self.assertEqual(self.fake.placed, [])

    async def test_out_of_credits_refunds_and_alerts_owner(self):
        self.db.adjust_balance(42, 500, "topup")
        self.fake.place_error = WoolixError(402, "Not enough credits")
        out = await self.place()
        self.assertFalse(out.ok)
        self.assertIn("staff", out.message)
        self.assertNotIn("credits", out.message.lower())      # supplier internals stay private
        self.assertEqual(self.db.get_balance(42), 500)
        self.assertEqual(out.order["status"], sdb.ORDER_FAILED)
        self.shop.alert_owner.assert_awaited()

    async def test_network_error_while_placing_holds_instead_of_refunding(self):
        self.db.adjust_balance(42, 500, "topup")
        self.fake.place_error = WoolixError(0, "network error: TimeoutError")
        out = await self.place()
        self.assertTrue(out.ok and out.pending)                        # told to wait, not told it failed
        self.assertEqual(self.db.get_balance(42), 400)                  # still charged: Woolix may have placed it
        order = self.db.get_order(out.order["id"])
        self.assertEqual(order["status"], sdb.ORDER_HELD)
        text = self.shop.alert_owner.await_args.args[1]
        self.assertIn(f"/refund order_id:{order['id']}", text)
        # /refund (staff) settles a held order
        refunded, balance = self.db.refund_order(order["id"], None, actor_id=1, note="n")
        self.assertEqual((refunded, balance), (100, 500))
        self.assertEqual(self.db.get_order(order["id"])["status"], sdb.ORDER_REFUNDED)

    async def test_failed_job_refunds_and_shows_supplier_reason(self):
        self.db.adjust_balance(42, 500, "topup")
        self.fake.snap = {"status": "failed", "error": "No store open for that handoff"}
        out = await self.place()
        self.assertFalse(out.ok)
        self.assertIn("No store open", out.message)
        self.assertEqual(self.db.get_balance(42), 500)
        self.assertEqual(self.db.get_order(out.order["id"])["refunded_cents"], 100)

    async def test_dry_run_snapshot_on_a_real_order_is_not_a_delivery(self):
        self.db.adjust_balance(42, 500, "topup")
        self.fake.snap = {"status": "dry_run", "receipt": {"total": "$0.00"}}
        out = await self.place()
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 500)

    async def test_slow_job_stays_charged_and_resumes_later(self):
        self.db.adjust_balance(42, 500, "topup")
        self.fake.snap = {"status": "running", "step": "placing"}
        out = await self.place()
        self.assertTrue(out.ok and out.pending)
        self.assertEqual(self.db.get_balance(42), 400)
        await asyncio.sleep(0)            # let the spawned resume task start
        order_id = out.order["id"]
        self.assertEqual(self.db.get_order(order_id)["status"], sdb.ORDER_PROCESSING)

        self.fake.snap = {"status": "confirmed", "receipt": {"pickup_number": "123"}}
        self.shop.fetch_user = AsyncMock(return_value=self.user)
        await self.shop.woolix.resume_order(order_id, "taco")
        done = self.db.get_order(order_id)
        self.assertEqual(done["status"], sdb.ORDER_DELIVERED)
        self.assertEqual(done["items"][0]["store"], "8389 Mira Mesa")       # context survived via kv
        self.assertEqual(self.user.sent[-1]["embeds"][1].fields[0].value, "123")
        self.assertEqual(self.db.get_balance(42), 400)

    async def test_finish_is_idempotent(self):
        self.db.adjust_balance(42, 500, "topup")
        out = await self.place()
        before = self.db.get_balance(42)
        again = await self.shop.woolix.finish(out.order["id"], {"status": "failed", "error": "late failure"})
        self.assertTrue(again.already)
        self.assertEqual(self.db.get_balance(42), before)       # never refunds a delivered order

    async def test_resume_does_not_double_notify(self):
        self.db.adjust_balance(42, 500, "topup")
        out = await self.place()
        self.shop.fetch_user = AsyncMock(return_value=self.user)
        sent = len(self.user.sent)
        await self.shop.woolix.resume_order(out.order["id"], "taco")
        self.assertEqual(len(self.user.sent), sent)

    async def test_concurrent_orders_for_one_user_are_blocked(self):
        self.db.adjust_balance(42, 500, "topup")
        gate = asyncio.Event()
        original = self.fake.wait_for_order

        async def slow(*a, **k):
            await gate.wait()
            return await original(*a, **k)
        self.fake.wait_for_order = slow
        first = asyncio.create_task(self.place())
        await asyncio.sleep(0.01)
        second = await self.place()
        self.assertFalse(second.ok)
        self.assertIn("in progress", second.message)
        gate.set()
        self.assertTrue((await first).ok)
        self.assertEqual(self.db.get_balance(42), 400)

    async def test_disabled_service_and_closed_shop(self):
        self.db.adjust_balance(42, 500, "topup")
        self.db.update_settings(lambda st: st["services"]["taco"].update(enabled=False))
        self.assertFalse((await self.place()).ok)
        self.db.update_settings(lambda st: st["services"]["taco"].update(enabled=True))
        self.db.update_settings(lambda st: st.update(shop_open=False))
        self.assertFalse((await self.place()).ok)
        self.assertEqual(self.db.get_balance(42), 500)

    async def test_cvs_purchase_path_refuses_woolix_services(self):
        self.db.adjust_balance(42, 500, "topup")
        out = await self.shop.purchase(self.user, "taco", "1", 1)
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 500)


class TestRecoveryAndVisibility(WoolixFlowCase):
    async def test_resume_pending_restarts_tracked_orders_and_refunds_lost_ones(self):
        self.db.adjust_balance(42, 500, "topup")
        tracked = self.db.create_order_and_charge(42, "taco", "1", 1, 100)
        self.db.set_order_tracking(tracked["id"], ["jobA"])
        lost = self.db.create_order_and_charge(42, "taco", "1", 1, 100)
        with self.db._tx() as c:
            c.execute("UPDATE orders SET created_at = created_at - ? WHERE id = ?", (STUCK_AFTER_SECONDS + 60, lost["id"]))
        fresh = self.db.create_order_and_charge(42, "taco", "1", 1, 100)     # too new to judge
        self.shop.fetch_user = AsyncMock(return_value=self.user)
        await self.shop.woolix.resume_pending()
        await asyncio.sleep(0.05)
        self.assertEqual(self.db.get_order(lost["id"])["status"], sdb.ORDER_HELD)      # unknown: staff decide
        self.assertEqual(self.db.get_order(fresh["id"])["status"], sdb.ORDER_PROCESSING)
        self.assertEqual(self.db.get_order(tracked["id"])["status"], sdb.ORDER_DELIVERED)  # fake confirms job
        self.assertEqual(self.db.get_balance(42), 500 - 3 * 100)             # nothing refunded automatically

    async def test_hidden_until_key_is_configured(self):
        self.assertIn("taco", [k for k, _ in self.shop.enabled_services(self.shop.settings())])
        self.fake.configured = False
        self.assertNotIn("taco", [k for k, _ in self.shop.enabled_services(self.shop.settings())])

    async def test_new_services_start_disabled(self):
        fresh_db = ShopDB(os.path.join(self.tmp.name, "fresh.db"))
        self.extra_dbs.append(fresh_db)
        fresh = fresh_db.get_settings()
        for key in SERVICES:
            self.assertFalse(fresh["services"][key]["enabled"], key)
            self.assertEqual(fresh["services"][key]["provider"], sdb.default_provider(key), key)
        self.assertTrue(fresh["services"]["cvs"]["enabled"])

    async def test_get_stock_skips_woolix(self):
        self.shop.otp.stock = AsyncMock()
        self.assertIsNone(await self.shop.get_stock("taco"))
        self.shop.otp.stock.assert_not_awaited()


class TestDryRun(WoolixFlowCase):
    async def test_dry_run_walks_the_flow_without_submitting(self):
        client = MagicMock()
        client.configured = True
        client.stores = AsyncMock(return_value=[{"id": "1528", "label": "Brooklyn", "detail": ""}])
        client.menu = AsyncMock(return_value={"options": [{"id": "9", "name": "Bo's Chicken Sandwich"}], "extras": []})
        client.slots = AsyncMock(return_value=[{"at": "2026-10-01 17:00:00", "label": "5:00 PM"}])
        client.place_order = AsyncMock(return_value="dj")
        client.wait_for_order = AsyncMock(return_value={"status": "dry_run", "receipt": {"total": "$0.00"}})
        flow = WoolixShop(self.shop, client=client)
        report = await flow.dry_run("boj", "11220")
        self.assertIn("dry_run", report)
        self.assertFalse(client.place_order.await_args.kwargs["submit"])
        self.assertEqual((await flow.dry_run("boj", "abc")), "❌ ZIP must be 5 digits.")


POOL_FILE = "\n".join([
    "5187123456789324,11/31,123,19104",
    "5443123456789560,11/31,123,19104",
    "5187123456789999,12/2031,4567,07026",
])
CARD = {"number": "4111111111111111", "month": "07", "year": "31", "cvv": "123", "zip": "92126"}


class TestCardServices(unittest.TestCase):
    def test_card_only_sent_on_real_orders_for_card_services(self):
        sel = {"zip": "07026", "store": "204203", "item_id": "e:1", "extra_id": "apps:2", "slot_at": "2026-10-17 11:15:00"}
        real = build_order_body("panda", sel, submit=True, card=CARD)
        self.assertEqual(real["card"], CARD)
        self.assertEqual((real["flavor"], real["extra"], real["pickup_time"]), ("e:1", "apps:2", "2026-10-17 11:15:00"))
        self.assertNotIn("card", build_order_body("panda", sel, submit=False, card=CARD))
        self.assertNotIn("card", build_order_body("boj", sel, submit=True, card=CARD))   # free services never get one

    def test_extras_are_capped_and_cheapest_first(self):
        data = {"extras": [{"id": "a", "name": "Big", "price": "$4.50"}, {"id": "b", "name": "Spring Roll", "price": "$2.10"},
                           {"id": "c", "name": "Cheap", "price": "$1.00"}, {"id": "d", "name": "No price"}]}
        self.assertEqual([e["id"] for e in normalize_extras(data)], ["c", "b"])
        self.assertEqual(normalize_extras(data)[1]["price_cents"], 210)

    def test_offer_tiers(self):
        self.assertEqual(offer_key("bk", "ss"), "ss")
        self.assertEqual(offer_key("bk", "wj"), "burger")
        self.assertEqual(offer_key("panda", "e:1"), "1")
        self.assertEqual(offer_key("taco", "22167"), "1")

    def test_card_is_validated_and_never_shown(self):
        self.assertFalse(WoolixClient("k", card={"number": "4111"}).has_card)
        client = WoolixClient("secret-key", card=CARD)
        self.assertTrue(client.has_card)
        self.assertNotIn("4111111111111111", repr(client))
        self.assertNotIn("secret-key", repr(client))

    def test_default_prices_follow_the_cvs_margin_curve(self):
        tmp = tempfile.mkdtemp()
        st = ShopDB(os.path.join(tmp, "x.db"))
        try:
            services = st.get_settings()["services"]
            burger, soft = services["bk"]["offers"]["burger"], services["bk"]["offers"]["ss"]
            self.assertEqual((burger["price_cents"], burger["cost_cents"]), (275, 143))
            self.assertEqual((soft["price_cents"], soft["cost_cents"]), (185, 95))
            self.assertEqual(services["panda"]["offers"]["1"]["cost_cents"], 340)
            self.assertFalse(services["panda"]["enabled"] or services["bk"]["enabled"])
        finally:
            st._conn.close()

    def test_non_numeric_offer_keys_do_not_crash_sorting(self):
        from commands.shop import sorted_offers
        self.assertEqual([k for k, _ in sorted_offers({"offers": {"burger": {}, "ss": {}}})], ["burger", "ss"])
        self.assertEqual([k for k, _ in sorted_offers({"offers": {"12": {}, "4": {}, "x": {}}})], ["4", "12", "x"])

    def test_slots_use_the_store_for_panda_and_bk_only(self):
        async def run():
            client = WoolixClient("k")
            client._request = AsyncMock(return_value={"slots": []})
            await client.slots("panda", "07026", "204203")
            self.assertEqual(client._request.await_args.kwargs["params"], {"store": "204203", "zip": "07026"})
            await client.slots("boj", "11220", "1528")
            self.assertEqual(client._request.await_args.kwargs["params"], {"zip": "11220"})
        asyncio.run(run())


class TestCardFlows(WoolixFlowCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = make_key()
        self.pool = CardPool(self.db, self.key)
        self.shop.woolix = WoolixShop(self.shop, client=self.fake, cards=self.pool)
        self.pool.add_many(parse_cards(POOL_FILE)[0])

        def enable(st):
            st["services"]["bk"]["enabled"] = True
            st["services"]["panda"]["enabled"] = True
        self.db.update_settings(enable)

    async def test_bk_tiers_charge_different_prices(self):
        self.db.adjust_balance(42, 1000, "topup")
        burger = Session("bk", user_id=42, zip="07601", store="524", store_label="Hackensack", item_id="wj", item_name="Whopper Jr.")
        out = await self.shop.woolix.place(self.user, burger)
        self.assertTrue(out.ok, out.message)
        self.assertEqual((out.order["offer"], out.order["total_cents"], out.order["cost_cents"]), ("burger", 275, 143))
        soft = Session("bk", user_id=42, zip="07601", store="524", store_label="Hackensack", item_id="ss", item_name="Soft Serve")
        out = await self.shop.woolix.place(self.user, soft)
        self.assertEqual((out.order["offer"], out.order["total_cents"]), ("ss", 185))
        self.assertEqual(self.db.get_balance(42), 1000 - 275 - 185)

    async def test_panda_passes_the_extra_and_shows_it_on_the_receipt(self):
        self.db.adjust_balance(42, 1000, "topup")
        sess = Session("panda", user_id=42, zip="07026", store="204203", store_label="Passaic St", item_id="e:1",
                       item_name="Mushroom Chicken", extra_id="apps:2", extra_name="Veggie Spring Roll", slot_at="t")
        self.fake.snap = {"status": "confirmed", "receipt": {"order_id": "A1", "email": "pool@x.com", "password": "pw",
                                                            "total": "$2.94", "credit_used": 2}}
        out = await self.shop.woolix.place(self.user, sess)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.fake.placed[0][1]["extra_id"], "apps:2")
        self.assertEqual(out.order["total_cents"], 599)
        await self.shop.deliver(self.user, out.order)
        fields = {f.name: f.value for f in self.user.sent[0]["embeds"][1].fields}
        self.assertEqual(fields["Pickup number"], "A1")
        self.assertEqual(fields["Account email"], "pool@x.com")
        self.assertEqual(out.order["items"][0]["extra"], "Veggie Spring Roll")

    async def test_hidden_and_blocked_without_a_card(self):
        self.pool.clear_available()
        keys = [k for k, _ in self.shop.enabled_services(self.shop.settings())]
        self.assertNotIn("bk", keys)
        self.assertNotIn("panda", keys)
        self.assertIn("taco", keys)
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, Session("bk", user_id=42, item_id="wj"))
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_disabled_tier_is_not_sellable(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.db.update_settings(lambda st: st["services"]["bk"]["offers"]["ss"].update(enabled=False))
        out = await self.shop.woolix.place(self.user, Session("bk", user_id=42, item_id="ss"))
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)
        items = self.shop.woolix._priced(Session("bk", user_id=42), [{"id": "wj", "name": "W"}, {"id": "ss", "name": "S"}])
        self.assertEqual([i["id"] for i in items], ["wj"])
        self.assertEqual(items[0]["desc"], "$2.75")

    async def test_panda_dry_run_picks_a_cheap_extra(self):
        client = MagicMock()
        client.configured = True
        client.stores = AsyncMock(return_value=[{"id": "204203", "label": "Passaic St", "detail": ""}])
        client.menu = AsyncMock(return_value={"options": [{"id": "e:1", "name": "Chicken"}],
                                              "extras": [{"id": "apps:2", "name": "Spring Roll", "price_cents": 210}]})
        client.slots = AsyncMock(return_value=[{"at": "t", "label": "11:15 AM"}])
        client.place_order = AsyncMock(return_value="dj")
        client.wait_for_order = AsyncMock(return_value={"status": "dry_run", "receipt": {"total": "$2.94"}})
        report = await WoolixShop(self.shop, client=client).dry_run("panda", "07026")
        self.assertIn("$2.94", report)
        self.assertEqual(client.place_order.await_args.args[1]["extra_id"], "apps:2")
        self.assertEqual(client.slots.await_args.args, ("panda", "07026", "204203"))
        self.assertFalse(client.place_order.await_args.kwargs["submit"])


class TestParseCards(unittest.TestCase):
    def test_the_documented_format(self):
        cards, errors = parse_cards("5187123456789324,11/31,123,19104\n5443123456789560,11/31,123,19104\n")
        self.assertEqual(errors, [])
        self.assertEqual(cards[0], {"number": "5187123456789324", "month": "11", "year": "31", "cvv": "123", "zip": "19104"})
        self.assertEqual(len(cards), 2)

    def test_formats_and_blank_lines_are_tolerated(self):
        cards, errors = parse_cards("\ufeff# my cards\n\n5187 1234 5678 9324 , 1/2031 , 4567 , 19104\r\n")
        self.assertEqual(errors, [])
        card = cards[0]
        self.assertEqual((card["number"], card["month"], card["year"], card["cvv"]), ("5187123456789324", "01", "31", "4567"))

    def test_bad_lines_are_reported_without_leaking_card_data(self):
        text = "\n".join(["5187123456789324,13/31,123,19104", "5187123456789324,11/31,12,19104", "5187123456789324,11/31,123,1910",
                          "51871234,11/31,123,19104", "5187123456789324,11/31,123", "5187123456789324,11/20,123,19104",
                          "5187123456789324,11/31,123,19104", "5187123456789324,11/31,123,19104"])
        cards, errors = parse_cards(text)
        self.assertEqual(len(cards), 1)
        self.assertEqual([n for n, _ in errors], [1, 2, 3, 4, 5, 6, 8])
        self.assertIn("duplicate", errors[-1][1])
        self.assertIn("expired", errors[5][1])
        self.assertFalse(any("5187" in why or "123" in why for _, why in errors))


class TestCardPool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = ShopDB(os.path.join(self.tmp, "shop.db"))
        self.pool = CardPool(self.db, make_key())
        self.pool.add_many(parse_cards(POOL_FILE)[0])

    def tearDown(self):
        self.db._conn.close()

    def test_upgrade_removes_legacy_credentials_and_retains_masked_history(self):
        self.db._conn.execute("UPDATE card_pool SET data = 'legacy-blob'")
        self.db._conn.execute("UPDATE card_pool SET status = 'used' WHERE id = 1")
        self.db._migrate()
        self.assertEqual(self.pool.available_count(), 0)
        self.assertEqual(self.pool.counts()[cp.USED], 1)
        self.assertEqual(self.pool.counts()[cp.BURNED], 2)
        self.assertTrue(all(r["data"] == "" for r in self.db._query("SELECT data FROM card_pool")))

    def test_encrypted_at_rest(self):
        raw = "\n".join(str(tuple(r)) for r in self.db._query("SELECT * FROM card_pool"))
        for secret in ("5187123456789324", "5443123456789560", "4567"):
            self.assertNotIn(secret, raw)
        with open(os.path.join(self.tmp, "shop.db"), "rb") as f:
            self.assertNotIn(b"5187123456789324", f.read())

    def test_one_card_per_reservation_in_upload_order(self):
        first, second = self.pool.reserve(1), self.pool.reserve(2)
        self.assertEqual((first["number"], second["number"]), ("5187123456789324", "5443123456789560"))
        self.assertEqual(self.pool.available_count(), 1)
        self.pool.reserve(3)
        self.assertIsNone(self.pool.reserve(4))

    def test_duplicates_across_uploads_are_skipped_even_when_used(self):
        card = self.pool.reserve(1)
        self.pool.mark(card["id"], cp.USED)
        self.assertEqual(self.pool.add_many(parse_cards(POOL_FILE)[0]), (0, 3))

    def test_no_stored_credentials_or_reuse_after_attempt(self):
        self.assertTrue(all(r["data"] == "" for r in self.db._query("SELECT data FROM card_pool")))
        card = self.pool.reserve(1)
        self.assertNotIn(card["id"], self.pool._pending)
        self.pool.mark(card["id"], cp.BURNED)
        self.assertEqual(self.pool.clear_available(), 2)
        self.assertFalse(self.pool._pending)

    def test_settle_stale_reservations(self):
        self.pool.reserve(10)
        self.pool.reserve(11)
        self.assertEqual(self.pool.settle_stale_reservations(lambda oid: oid == 10), 2)
        counts = self.pool.counts()
        self.assertEqual((counts[cp.USED], counts[cp.BURNED], counts[cp.RESERVED]), (1, 1, 0))

    def test_wrong_key_cannot_read_and_disabled_pool_refuses(self):
        other = CardPool(self.db, make_key())
        self.assertIsNone(other.reserve(1))                       # unreadable cards are parked, not served
        self.assertEqual(self.pool.counts()[cp.BURNED], 3)
        self.assertFalse(CardPool(self.db, "").enabled)
        self.assertFalse(CardPool(self.db, "not-a-key").enabled)
        with self.assertRaises(cp.CardPoolError):
            CardPool(self.db, "").add_many([{"number": "1"}])

    def test_clear_respects_reservations_and_retired_numbers(self):
        card = self.pool.reserve(10)
        with self.assertRaises(cp.CardPoolError):
            self.pool.clear_all()
        self.pool.mark(card["id"], cp.USED)
        self.assertEqual(self.pool.clear_all(), 3)
        self.assertFalse(self.pool.listing())
        self.assertFalse(self.pool._pending)
        self.assertEqual(self.pool.add_many(parse_cards(POOL_FILE)[0]), (2, 1))

    def test_listing_is_masked(self):
        text = repr(self.pool.listing()) + repr(self.pool)
        self.assertNotIn("5187123456789324", text)
        self.assertIn("9324", text)


class TestPooledOrders(TestCardFlows):
    def bk_sess(self, **kw):
        base = dict(service_key="bk", user_id=42, zip="07601", store="524", store_label="Hackensack",
                    item_id="wj", item_name="Whopper Jr.")
        return Session(**{**base, **kw})

    async def test_each_order_uses_the_next_card_and_marks_it_used(self):
        self.db.adjust_balance(42, 2000, "topup")
        await self.shop.woolix.place(self.user, self.bk_sess())
        await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertEqual([c["number"] for c in self.fake.cards_sent], ["5187123456789324", "5443123456789560"])
        counts = self.pool.counts()
        self.assertEqual((counts[cp.USED], counts[cp.AVAILABLE]), (2, 1))

    async def test_free_services_never_touch_the_pool(self):
        self.db.adjust_balance(42, 500, "topup")
        await self.place()
        self.assertEqual(self.fake.cards_sent, [None])
        self.assertEqual(self.pool.available_count(), 3)

    async def test_supplier_rejection_retires_the_card(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.place_error = WoolixError(429, "slow down")
        out = await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertFalse(out.ok)
        self.assertEqual(self.pool.counts()[cp.AVAILABLE], 2)
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_unclear_outcomes_burn_the_card(self):
        self.db.adjust_balance(42, 1000, "topup")
        for error in (WoolixError(0, "network error"), WoolixError(400, "bad card"), WoolixError(500, "boom")):
            self.fake.place_error = error
            await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertEqual(self.pool.counts()[cp.BURNED], 3)
        # network error and 500 are held (still charged); the plain 400 was refunded
        self.assertEqual(self.db.get_balance(42), 1000 - 2 * 275)

    async def test_failed_job_burns_the_card_but_success_keeps_it_used(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.snap = {"status": "failed", "error": "card declined"}
        await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertEqual(self.pool.counts()[cp.BURNED], 1)
        self.fake.snap = {"status": "confirmed", "receipt": {"order_id": "1"}}
        await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertEqual(self.pool.counts()[cp.USED], 1)

    async def test_empty_pool_never_reuses_a_fallback_card(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.pool.clear_available()
        out = await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.fake.has_card = True                       # a WOOLIX_CARD_* card is configured
        out = await self.shop.woolix.place(self.user, self.bk_sess())
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.cards_sent, [])
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_pool_thresholds_and_automatic_holds(self):
        flow = self.shop.woolix
        flow.enable_card_services()
        self.pool.add_many(parse_cards("\n".join(f"411111111111100{i},12/39,123,12345" for i in range(3)))[0])
        await flow.check_pool()
        self.shop.alert_owner.reset_mock()
        for n in range(6):
            card = self.pool.reserve(100 + n)
            self.pool.mark(card["id"], cp.USED)
            await flow.check_pool()
            await flow.check_pool()
        self.assertEqual([call.args[0] for call in self.shop.alert_owner.await_args_list],
                         ["woolix-pool-low", "woolix-pool-empty"])
        self.assertIn("5 ", self.shop.alert_owner.await_args_list[0].args[1])
        self.assertTrue(flow.service_ready("taco"))
        for key in ("habit", "cheesecake", "panda", "bk"):
            self.assertTrue(self.shop.settings()["services"][key]["enabled"])
            self.assertFalse(flow.service_ready(key))
        self.pool.add_many(parse_cards("4111111111111234,12/39,123,12345")[0])
        await flow.check_pool()
        self.assertTrue(flow.service_ready("habit"))

    async def test_low_pool_warns_the_owner(self):
        self.db.adjust_balance(42, 1000, "topup")
        await self.shop.woolix.place(self.user, self.bk_sess())
        keys = [c.args[0] for c in self.shop.alert_owner.await_args_list]
        self.assertIn("woolix-pool-low", keys)

    async def test_card_number_never_lands_in_orders_or_logs(self):
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.bk_sess())
        dump = repr(out.order) + repr(self.db.get_order(out.order["id"])) + repr(self.db.kv_get("woolix_meta:%d" % out.order["id"]))
        calls = self.shop.log.await_args_list + self.shop.alert_owner.await_args_list
        dump += " ".join(repr(c.args) + repr(c.kwargs) for c in calls)
        self.assertNotIn("5187123456789324", dump)


class TestHoldAndReconcile(WoolixFlowCase):
    async def test_server_errors_are_held_but_clear_rejections_are_refunded(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.place_error = WoolixError(503, "upstream down")
        held = await self.place()
        self.assertEqual(self.db.get_order(held.order["id"])["status"], sdb.ORDER_HELD)
        self.fake.place_error = WoolixError(400, "zip missing")
        rejected = await self.place()
        self.assertEqual(self.db.get_order(rejected.order["id"])["status"], sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), 900)

    async def test_a_response_without_a_job_id_is_held(self):
        self.db.adjust_balance(42, 500, "topup")
        real = WoolixClient("k")
        real._request = AsyncMock(return_value={"status": "queued"})
        self.shop.woolix.client = real
        out = await self.place()
        self.assertTrue(out.pending)
        self.assertEqual(self.db.get_order(out.order["id"])["status"], sdb.ORDER_HELD)
        self.assertEqual(self.db.get_balance(42), 400)

    async def test_unknown_job_right_after_creating_it_is_held(self):
        self.db.adjust_balance(42, 500, "topup")

        async def gone(*a, **k):
            raise WoolixError(404, "No such order")
        self.fake.wait_for_order = gone
        out = await self.place()
        self.assertEqual(self.db.get_order(out.order["id"])["status"], sdb.ORDER_HELD)
        self.assertEqual(self.db.get_balance(42), 400)

    def _order(self, *, job="job1", age=0):
        self.db.adjust_balance(42, 100, "topup")
        order = self.db.create_order_and_charge(42, "taco", "1", 1, 100)
        if job:
            self.db.set_order_tracking(order["id"], [job])
        if age:
            with self.db._tx() as c:
                c.execute("UPDATE orders SET created_at = created_at - ? WHERE id = ?", (age, order["id"]))
        self.shop.fetch_user = AsyncMock(return_value=self.user)
        return order["id"]

    def status(self, oid):
        return self.db.get_order(oid)["status"]

    async def test_reconcile_delivers_a_finished_job(self):
        oid = self._order()
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(oid), sdb.ORDER_DELIVERED)
        self.assertEqual(self.user.sent[-1]["embeds"][1].fields[0].value, "947279")

    async def test_reconcile_refunds_a_failed_job_and_tells_the_customer(self):
        oid = self._order()
        self.fake.snap = {"status": "failed", "error": "Store closed"}
        before = self.db.get_balance(42)
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(oid), sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), before + 100)
        self.shop.dm.assert_awaited()

    async def test_reconcile_leaves_a_young_running_job_alone_then_holds_an_old_one(self):
        from commands.woolix_shop import HOLD_AFTER_SECONDS
        young = self._order(age=60)
        old = self._order(age=HOLD_AFTER_SECONDS + 60)
        self.fake.snap = {"status": "running", "step": "placing"}
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(young), sdb.ORDER_PROCESSING)
        self.assertEqual(self.status(old), sdb.ORDER_HELD)
        text = self.shop.alert_owner.await_args.args[1]
        self.assertIn("placing", text)                                    # last known state reaches the owner
        self.assertIn(f"/refund order_id:{old}", text)

    async def test_reconcile_holds_jobs_with_no_id_only_after_the_grace_period(self):
        fresh = self._order(job=None, age=30)
        stale = self._order(job=None, age=STUCK_AFTER_SECONDS + 30)
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(fresh), sdb.ORDER_PROCESSING)       # revisited on a later tick
        self.assertEqual(self.status(stale), sdb.ORDER_HELD)
        self.fake.snap = {"status": "running"}
        with self.db._tx() as c:
            c.execute("UPDATE orders SET created_at = created_at - ? WHERE id = ?", (STUCK_AFTER_SECONDS + 30, fresh))
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(fresh), sdb.ORDER_HELD)             # the earlier one-off startup scan would have missed it

    async def test_reconcile_holds_an_unknown_job_and_survives_transient_errors(self):
        oid = self._order()

        async def unknown(service, job):
            raise WoolixError(404, "No such order")
        self.fake.get_order = unknown
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(oid), sdb.ORDER_HELD)
        flaky = self._order()

        async def down(service, job):
            raise WoolixError(0, "network")
        self.fake.get_order = down
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(flaky), sdb.ORDER_PROCESSING)        # try again next tick

    async def test_reconcile_skips_orders_someone_is_already_handling(self):
        oid = self._order()
        self.shop.woolix._active.add(oid)
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(oid), sdb.ORDER_PROCESSING)
        self.shop.woolix._active.discard(oid)
        await self.shop.woolix.reconcile()
        self.assertEqual(self.status(oid), sdb.ORDER_DELIVERED)

    async def test_held_orders_are_not_touched_again_and_alert_once(self):
        oid = self._order(job=None, age=STUCK_AFTER_SECONDS + 30)
        await self.shop.woolix.reconcile()
        await self.shop.woolix.reconcile()
        held_alerts = [c for c in self.shop.alert_owner.await_args_list if c.args[0] == f"woolix-held:{oid}"]
        self.assertEqual(len(held_alerts), 1)
        self.assertEqual(self.status(oid), sdb.ORDER_HELD)

    async def test_active_tracking_is_cleared_after_every_order(self):
        self.db.adjust_balance(42, 500, "topup")
        await self.place()
        self.fake.place_error = WoolixError(0, "network")
        await self.place()
        self.assertEqual(self.shop.woolix._active, set())

    async def test_the_payment_checker_runs_reconcile(self):
        self.shop._check_stripe = AsyncMock()
        self.shop._check_emails = AsyncMock()
        self.shop._check_timeouts = AsyncMock()
        self.shop.woolix.reconcile = AsyncMock()
        await self.shop.run_checks()
        self.shop.woolix.reconcile.assert_awaited_once()
        self.shop.woolix.reconcile = AsyncMock(side_effect=RuntimeError("boom"))
        await self.shop.run_checks()          # a reconcile bug must not stop payment checking


class TestHttpHardening(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        self.bodies = []
        self.reply = None

        async def order(request):
            self.bodies.append(("orders", await request.text()))
            if self.reply:
                return web.json_response(self.reply[1], status=self.reply[0])
            raise web.HTTPTemporaryRedirect("/elsewhere")

        async def elsewhere(request):
            self.bodies.append(("elsewhere", await request.text()))
            return web.json_response({"job_id": "stolen"}, status=202)

        async def snapshot(request):
            return web.json_response(self.snapshot)

        app = web.Application()
        app.router.add_post("/panda/api/v1/orders", order)
        app.router.add_post("/elsewhere", elsewhere)
        app.router.add_get("/panda/api/v1/orders/{id}", snapshot)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = WoolixClient("k", base_url=f"http://127.0.0.1:{self.server.port}", card=CARD)
        self.sel = {"zip": "07026", "store": "1", "item_id": "e:1"}

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_redirects_are_never_followed_so_the_card_goes_nowhere_else(self):
        with self.assertRaises(WoolixError) as ctx:
            await self.client.place_order("panda", self.sel, submit=True)
        self.assertEqual(ctx.exception.status, 307)
        self.assertEqual([where for where, _ in self.bodies], ["orders"])    # /elsewhere was never contacted
        self.assertIn("4111111111111111", self.bodies[0][1])                  # (the card only went to the configured origin)

    async def test_plain_http_to_a_real_host_disables_the_client(self):
        client = WoolixClient("k", base_url="http://woolix.net", card=CARD)
        self.assertFalse(client.configured)
        with self.assertRaises(WoolixError):
            await client.place_order("panda", self.sel, submit=True)
        self.assertTrue(WoolixClient("k", base_url="https://woolix.net").configured)

    async def test_an_echoed_card_never_reaches_error_text(self):
        self.reply = (400, {"error": "card 4111 1111 1111 1111 was declined, cvv: 123", "code": "bad_card"})
        with self.assertRaises(WoolixError) as ctx:
            await self.client.place_order("panda", self.sel, submit=True)
        text = ctx.exception.message + str(ctx.exception) + repr(ctx.exception.payload)
        self.assertNotIn("4111", text)
        self.assertNotIn("123", text.replace("[redacted]", ""))

    async def test_snapshots_are_filtered_to_safe_fields(self):
        self.snapshot = {"job_id": "j1", "status": "confirmed", "error": "x 4111111111111111",
                         "receipt": {"pickup_number": "42", "items": ["1x Chicken"], "card_number": "4111111111111111",
                                     "credit_remaining": 17, "note": "ok", "debug": "d" * 400, "nested": {"a": 1},
                                     "password": "pw", "total": "$2.94"}}
        snap = await self.client.get_order("panda", "j1")
        self.assertEqual(snap["receipt"], {"pickup_number": "42", "items": ["1x Chicken"], "note": "ok",
                                           "password": "pw", "total": "$2.94"})
        self.assertNotIn("4111", snap["error"])
        self.snapshot = {"status": "teleporting"}
        self.assertEqual((await self.client.get_order("panda", "j1"))["status"], "running")   # unknown status: keep polling


class TestScrub(unittest.TestCase):
    def test_scrub(self):
        from utils.woolix_client import scrub
        self.assertEqual(scrub("order 947279 ready"), "order 947279 ready")                 # normal numbers survive
        self.assertEqual(scrub("2026-10-01 17:00:00 ok"), "2026-10-01 17:00:00 ok")
        self.assertEqual(scrub("a 5187-1234-5678-9324 b"), "a [redacted] b")
        self.assertEqual(scrub("CVC=4567."), "CVC=[redacted].")
        self.assertEqual(len(scrub("x" * 1000)), 300)


class TestCvsReplay(WoolixFlowCase):
    """An oh-my-otp order interrupted by a restart is finished from its idempotency keys, never charged twice."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.memo = {}          # idempotency key -> response (what the real supplier remembers)
        self.charged = []       # chunks the supplier actually billed

        async def purchase(service, offer, qty, key):
            if key not in self.memo:
                self.charged.append(key)
                self.memo[key] = {"status": "success", "cost": 0.5 * qty, "balance": 40.0, "track_id": f"T{len(self.charged)}",
                                  "accounts": [{"deal": int(offer), "expiration": "2026-12-31", "barcode_url": "https://x/b.png",
                                                "extraCareNumber": "1"} for _ in range(qty)]}
            return self.memo[key]
        self.shop.otp.purchase = purchase
        self.shop.otp.balance = AsyncMock(return_value=50.0)
        self.shop.fetch_user = AsyncMock(return_value=self.user)
        self.db.adjust_balance(42, 5000, "topup")

    def interrupted(self, qty=25, age=0):
        order = self.db.create_order_and_charge(42, "cvs", "8", qty, 150)
        if age:
            with self.db._tx() as c:
                c.execute("UPDATE orders SET created_at = created_at - ? WHERE id = ?", (age, order["id"]))
        return order

    async def settle(self):
        await self.shop.resume_cvs_orders()
        for _ in range(5):
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)

    async def test_replay_completes_the_order_without_rebuying_earlier_chunks(self):
        order = self.interrupted(25)                               # 20 + 5
        await self.shop.otp.purchase("cvs", "8", 20, f"zr-{self.shop.install_id}-o{order['id']}-0")   # bought before the crash
        self.assertEqual(len(self.charged), 1)
        before = self.db.get_balance(42)
        await self.settle()
        done = self.db.get_order(order["id"])
        self.assertEqual((done["status"], done["delivered_qty"], len(done["items"])), (sdb.ORDER_DELIVERED, 25, 25))
        self.assertEqual(len(self.charged), 2)                     # only the missing chunk was bought
        self.assertEqual(self.db.get_balance(42), before)          # the customer is not charged again
        self.assertEqual(len(self.user.sent[0]["embeds"]), 10)     # coupons are DMed (header + first 9)
        self.assertTrue(any("interrupted" in str(c) for c in self.shop.dm.await_args_list))

    async def test_a_partial_replay_refunds_what_could_not_be_filled(self):
        order = self.interrupted(25)
        original = self.shop.otp.purchase

        async def short(service, offer, qty, key):
            if key.endswith("-1"):
                raise OTPError(409, "Not enough stock")
            return await original(service, offer, qty, key)
        self.shop.otp.purchase = short
        before = self.db.get_balance(42)
        await self.settle()
        done = self.db.get_order(order["id"])
        self.assertEqual((done["status"], done["delivered_qty"]), (sdb.ORDER_PARTIAL, 20))
        self.assertEqual(self.db.get_balance(42), before + 5 * 150)

    async def test_old_orders_are_held_not_replayed(self):
        from commands.shop import CVS_REPLAY_WINDOW_SECONDS
        order = self.interrupted(5, age=CVS_REPLAY_WINDOW_SECONDS + 60)
        await self.settle()
        self.assertEqual(self.db.get_order(order["id"])["status"], sdb.ORDER_HELD)
        self.assertEqual(self.charged, [])
        self.assertIn(f"/refund order_id:{order['id']}", self.shop.alert_owner.await_args.args[1])

    async def test_woolix_and_settled_orders_are_left_alone(self):
        woolix = self.db.create_order_and_charge(42, "taco", "1", 1, 100)
        done = self.interrupted(1)
        self.db.finish_order(done["id"], status=sdb.ORDER_DELIVERED, delivered_qty=1, items=[{}], track_ids=[],
                             cost_cents=0, refund_cents=0, error=None)
        await self.settle()
        self.assertEqual(self.db.get_order(woolix["id"])["status"], sdb.ORDER_PROCESSING)
        self.assertEqual(self.charged, [])

    async def test_nothing_happens_without_an_api_key(self):
        order = self.interrupted(5)
        self.shop.otp.configured = False
        await self.settle()
        self.assertEqual(self.db.get_order(order["id"])["status"], sdb.ORDER_PROCESSING)

    async def test_replaying_twice_is_harmless(self):
        order = self.interrupted(5)
        await self.settle()
        balance = self.db.get_balance(42)
        await self.settle()
        self.assertEqual(self.db.get_balance(42), balance)
        self.assertEqual(len(self.charged), 1)


class TestRegistration(unittest.TestCase):
    def test_commands_serialize(self):
        os.environ.setdefault("DATA_PATH", tempfile.mkdtemp())
        import bot
        names = set()
        for cmd in bot.bot.tree.get_commands():
            cmd.to_dict(bot.bot.tree)
            names.add(cmd.name)
        self.assertIn("woolixcheck", names)
        self.assertIn("cards", names)


class TestViews(WoolixFlowCase):
    async def test_confirm_and_pickers_render_within_discord_limits(self):
        embed, view = self.shop.woolix.confirm_screen(42, self.sess)
        self.assertEqual(len(view.children), 3)       # not enough funds: top up, name, back
        self.db.adjust_balance(42, 500, "topup")
        embed, view = self.shop.woolix.confirm_screen(42, self.sess)
        self.assertEqual(view.children[0].label, "Confirm order")
        view.to_components()
        from commands.woolix_shop import ItemPicker, SlotPicker, StorePicker
        self.sess.stores = [{"id": str(i), "label": f"Store {i}" * 20, "detail": "d" * 200} for i in range(40)]
        picker = StorePicker(self.sess)
        self.assertEqual(len(picker.options), 25)
        self.assertTrue(all(len(o.label) <= 100 and len(o.description or "") <= 100 for o in picker.options))
        items = ItemPicker(self.sess, [{"id": "5", "name": "A"}, {"id": "5", "name": "B", "option_id": "x"}])
        self.assertEqual(len({o.value for o in items.options}), 2)     # shared product ids stay distinct
        SlotPicker(self.sess, [{"at": "t1", "label": "5:00 PM"}])


if __name__ == "__main__":
    unittest.main()


class TestAdminServicesScreen(WoolixFlowCase):
    """/shopadmin → Services must fit Discord's 5-row limit with every service listed."""

    def interaction(self):
        inter = MagicMock()
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.edit_message = AsyncMock()
        return inter

    def rendered(self, inter):
        kwargs = inter.response.edit_message.call_args.kwargs
        kwargs["view"].to_components()   # what discord.py sends; raises on a bad layout
        return kwargs["embed"], kwargs["view"]

    async def test_services_screen_fits_with_all_services(self):
        from commands import shop_admin
        self.assertGreater(len(self.shop.settings()["services"]), 5)
        inter = self.interaction()
        await shop_admin.services_screen(self.shop, inter)
        embed, view = self.rendered(inter)
        listed = "\n".join(f.value for f in embed.fields)
        for svc in self.shop.settings()["services"].values():
            self.assertIn(svc["name"], listed)
        toggles = [c for c in view.children if isinstance(c, shop_admin.ServiceToggleSelect)]
        self.assertEqual({o.value for t in toggles for o in t.options if o.default}, {"cvs", "taco"})

    async def test_more_than_25_services_split_into_two_menus(self):
        from commands import shop_admin

        def add(st):
            for n in range(10):
                st["services"][f"extra{n}"] = {"name": f"Extra {n}", "enabled": False,
                                               "offers": {"1": {"label": "x", "price_cents": 100, "cost_cents": 0}}}
        self.db.update_settings(add)
        self.assertGreater(len(self.shop.settings()["services"]), 25)
        inter = self.interaction()
        await shop_admin.services_screen(self.shop, inter)
        _, view = self.rendered(inter)
        toggles = [c for c in view.children if isinstance(c, shop_admin.ServiceToggleSelect)]
        self.assertEqual(len(toggles), 2)
        self.assertTrue(all(len(t.options) <= 25 for t in toggles))

    async def test_suppliers_screen_switches_a_restaurant(self):
        from commands import shop_admin
        self.shop.nova = MagicMock(configured=True)
        inter = self.interaction()
        await shop_admin.services_screen(self.shop, inter)
        _, view = self.rendered(inter)
        self.assertTrue(any(isinstance(c, shop_admin.SuppliersButton) for c in view.children))
        inter = self.interaction()
        await shop_admin.suppliers_screen(self.shop, inter)
        embed, view = self.rendered(inter)
        sel = next(c for c in view.children if isinstance(c, shop_admin.SupplierSwitchSelect))
        self.assertEqual({o.value for o in sel.options}, set(sdb.SWITCHABLE))
        with patch.object(shop_admin.SupplierSwitchSelect, "values", new_callable=PropertyMock, return_value=["wingstop"]):
            await sel.callback(self.interaction())
        self.assertEqual(self.shop.settings()["services"]["wingstop"]["provider"], "woolix")
        self.shop.log.assert_awaited()
        self.shop.refresh_dashboard_soon.assert_awaited()
        with patch.object(shop_admin.SupplierSwitchSelect, "values", new_callable=PropertyMock, return_value=["wingstop"]):
            await sel.callback(self.interaction())
        self.assertEqual(self.shop.settings()["services"]["wingstop"]["provider"], "nova")

    async def test_supplier_switch_refused_without_that_suppliers_key(self):
        from commands import shop_admin
        self.shop.nova = MagicMock(configured=False)
        sel = shop_admin.SupplierSwitchSelect(self.shop, self.shop.settings())
        inter = self.interaction()
        with patch.object(shop_admin.SupplierSwitchSelect, "values", new_callable=PropertyMock, return_value=["fiveguys"]):
            await sel.callback(inter)
        self.assertEqual(self.shop.settings()["services"]["fiveguys"]["provider"], "woolix")
        embed, _ = self.rendered(inter)
        self.assertIn("API key isn't set", str(embed.to_dict()))

    async def test_toggle_select_sets_enabled_services(self):
        from commands import shop_admin
        services = list(self.shop.settings()["services"].items())
        sel = shop_admin.ServiceToggleSelect(self.shop, services)
        with patch.object(shop_admin.ServiceToggleSelect, "values", new_callable=PropertyMock,
                          return_value=["insomnia", "boj"]):
            await sel.callback(self.interaction())
        on = {k for k, v in self.shop.settings()["services"].items() if v["enabled"]}
        self.assertEqual(on, {"insomnia", "boj"})

    async def test_offer_screen_renders_and_toggles_service(self):
        from commands import shop_admin
        for key in self.shop.settings()["services"]:
            inter = self.interaction()
            await shop_admin.service_offers_screen(self.shop, inter, key)
            self.rendered(inter)
        btn = shop_admin.ServiceToggleButton(self.shop, "boj", self.shop.settings()["services"]["boj"])
        await btn.callback(self.interaction())
        self.assertTrue(self.shop.settings()["services"]["boj"]["enabled"])


class TestDashboardPickupSection(WoolixFlowCase):
    async def test_food_services_are_grouped_and_steps_mention_pickup(self):
        from commands.shop import PICKUP_HEADING
        self.shop.otp.configured = False
        self.shop.woolix.service_ready = lambda k: True

        def enable(st):
            for k in ("taco", "dbros", "boj"):
                st["services"][k]["enabled"] = True
        self.db.update_settings(enable)
        embed = await self.shop.dashboard_embed()
        fields = {f.name: f.value for f in embed.fields}
        self.assertIn(PICKUP_HEADING, fields)
        self.assertIn("**Dutch Bros** — **$1.10**", fields[PICKUP_HEADING])
        self.assertNotIn("ready for pickup", fields[PICKUP_HEADING])
        self.assertFalse(any("Taco Bell" in name for name in fields))   # no separate field per food service
        self.assertIn("pickup number", embed.description)

    async def test_coupons_only_keeps_original_steps(self):
        from commands.shop import PICKUP_HEADING
        self.shop.otp.configured = False
        self.db.update_settings(lambda st: st["services"]["taco"].__setitem__("enabled", False))
        embed = await self.shop.dashboard_embed()
        self.assertNotIn(PICKUP_HEADING, {f.name for f in embed.fields})
        self.assertIn("how many you want", embed.description)


class TestWoolixNamesFromCode(WoolixFlowCase):
    def test_saved_old_name_is_replaced(self):
        import json
        raw = self.db.get_settings()
        raw["services"]["taco"]["name"] = "Taco"
        self.db.kv_set("settings", json.loads(json.dumps(raw)))
        self.assertEqual(self.db.get_settings()["services"]["taco"]["name"], "Taco Bell")
        self.assertTrue(self.db.get_settings()["services"]["taco"]["enabled"])   # other saved fields kept
