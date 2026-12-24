"""Nova Labs pickup / Black Rock orders, and per-service channels."""

import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from utils import shop_db as sdb
from utils.nova_client import NovaClient, NovaError, normalize_cart_code, sanitize_order
from utils.shop_db import ShopDB


class FakeUser:
    def __init__(self, uid):
        self.id = uid
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    def __str__(self):
        return f"user{self.id}"


def review_json(total=18.47, fee=3.69, oid="fgo_1"):
    return {"id": oid, "status": "review", "product": "wingstop", "step": None,
            "review": {"store": "Five Guys Northridge",
                       "items": [{"name": "Bacon Cheeseburger", "quantity": 1, "totalcost": 11.49,
                                  "options": [{"name": "Grilled Onions"}]}],
                       "subtotal": 16.99, "tax": 1.48, "total": total, "nova_fee": fee, "percent_off": 80,
                       "customer": {"first_name": "Sam", "last_name": "Nguyen", "email": "s***@gmail.com"},
                       "fulfillment": "pickup"},
            "order": None, "error": None}


def placed_json(oid="fgo_1", fee=3.69):
    return {"id": oid, "status": "placed", "order": {
        "store": "Five Guys Northridge", "items": [{"name": "Bacon Cheeseburger", "quantity": 1}],
        "order_id": "b0bb", "reference": "fAsXQ", "ready_time_text": "5:15 PM, Wed Dec 16",
        "total": 18.47, "nova_fee": fee, "track_url": "https://pickup-cart-production.up.railway.app/track/TG443E"},
        "error": None}


def failed_json(code, message="nope", oid="fgo_1"):
    return {"id": oid, "status": "failed", "order": None, "error": {"code": code, "message": message}}


class TestClientHelpers(unittest.TestCase):
    def test_cart_codes(self):
        self.assertEqual(normalize_cart_code(" tg443e "), "TG443E")
        self.assertEqual(normalize_cart_code("https://pickup-cart-production.up.railway.app/track/TG443E"), "TG443E")
        self.assertIsNone(normalize_cart_code("not a code!"))
        self.assertIsNone(normalize_cart_code(""))

    def test_sanitize_review_drops_customer_email(self):
        o = sanitize_order(review_json())
        self.assertEqual(o["status"], "review")
        self.assertEqual(o["review"]["total_cents"], 1847)
        self.assertEqual(o["review"]["fee_cents"], 369)
        self.assertEqual(o["review"]["pickup_name"], "Sam Nguyen")
        self.assertEqual(o["review"]["items"][0]["options"], ["Grilled Onions"])
        self.assertNotIn("gmail", repr(o))

    def test_sanitize_placed_and_unknown_status(self):
        o = sanitize_order(placed_json())
        self.assertEqual(o["order"]["reference"], "fAsXQ")
        self.assertEqual(o["order"]["fee_cents"], 369)
        self.assertTrue(o["order"]["track_url"].startswith("https://"))
        bad = sanitize_order({"id": "x", "status": "weird"})
        self.assertEqual(bad["status"], "unknown")
        self.assertIn("error", bad)
        self.assertEqual(sanitize_order({**placed_json(), "order": {**placed_json()["order"],
                                                                     "track_url": "javascript:alert(1)"}})
                         ["order"]["track_url"], "")

    def test_refused(self):
        self.assertTrue(NovaError(402, "balance_required", "x").refused)
        self.assertTrue(NovaError(410, "review_expired", "x").refused)
        self.assertFalse(NovaError(429, "rate_limited", "x").refused)
        self.assertFalse(NovaError(0, "network", "x").refused)
        self.assertFalse(NovaError(502, "order_failed", "x").refused)

    def test_client_never_shows_key_and_requires_https(self):
        c = NovaClient("secret-key-123")
        self.assertNotIn("secret", repr(c))
        with self.assertRaises(ValueError):
            NovaClient("k", "http://api.novalabs.solutions/v1")


class TestPricing(unittest.TestCase):
    def test_percent_min_and_fee_floor(self):
        from commands.nova_shop import price_for
        off = {"price_cents": 200, "percent": 40}
        self.assertEqual(price_for(off, 1847, 369), 739)      # 40% of 18.47, rounded up
        self.assertEqual(price_for(off, 300, 60), 200)        # minimum charge
        self.assertEqual(price_for({"price_cents": 100, "percent": 20}, 2000, 500), 500)   # never below Nova's fee
        self.assertEqual(price_for({"price_cents": 300}, 735, 150), 300)                    # Black Rock: flat


class NovaCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from commands.shop import Shop
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.shop = Shop(MagicMock(), db=self.db)
        self.client = MagicMock()
        self.client.configured = True
        self.client.balance_cents = AsyncMock(return_value=10_000)
        self.client.cancel = AsyncMock()
        self.client.close = AsyncMock()
        self.client.confirm = AsyncMock(return_value=sanitize_order(placed_json()))
        self.client.get_order = AsyncMock(return_value=sanitize_order(placed_json()))

        async def settle(service, order, timeout):
            return order
        self.client.settle = settle
        self.shop.nova.client = self.client
        self.shop.dm = AsyncMock(return_value=None)
        self.shop.alert_owner = AsyncMock()
        self.shop.log = AsyncMock()
        self.shop.refresh_dashboard_soon = AsyncMock()
        self.user = FakeUser(42)
        self.shop.fetch_user = AsyncMock(return_value=self.user)

        def m(st):
            st["services"]["wingstop"]["enabled"] = True
            st["services"]["blackrock"]["enabled"] = True
        self.db.update_settings(m)

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def review(self, **kw):
        from commands.nova_shop import Review, price_for
        total, fee = kw.pop("total", 1847), kw.pop("fee", 369)
        off = self.shop.settings()["services"]["wingstop"]["offers"]["1"]
        return Review("wingstop", 42, "TG443E", kw.pop("nova_id", "fgo_1"), "Five Guys Northridge",
                      [{"name": "Burger", "quantity": 1, "options": []}], total, fee, "Sam Nguyen",
                      kw.pop("price", price_for(off, total, fee)))

    def fund(self, cents=2000):
        self.db.adjust_balance(42, cents, "admin_adjust")


class TestPlace(NovaCase):
    async def test_placed_charges_and_records_real_fee(self):
        self.fund()
        out = await self.shop.nova.place(self.user, self.review())
        self.assertTrue(out.ok, out.message)
        order = out.order
        self.assertEqual(order["status"], sdb.ORDER_DELIVERED)
        self.assertEqual(order["total_cents"], 739)
        self.assertEqual(order["cost_cents"], 369)
        self.assertEqual(order["track_ids"], ["fgo_1"])
        self.assertEqual(self.db.get_balance(42), 2000 - 739)
        receipt = order["items"][0]["receipt"]
        self.assertEqual(receipt["pickup_name"], "Sam Nguyen")     # restaurants don't echo it: from the review
        self.client.confirm.assert_awaited_once()
        embeds = self.shop.coupon_embeds(order)
        self.assertIn("fAsXQ", str(embeds[0].to_dict()))
        self.assertIn("Wingstop", self.shop.order_header_embed(order).title)

    async def test_store_failure_refunds(self):
        self.fund()
        self.client.confirm = AsyncMock(return_value=sanitize_order(failed_json("order_failed", "Five Guys said no")))
        out = await self.shop.nova.place(self.user, self.review())
        self.assertFalse(out.ok)
        self.assertEqual(out.order["status"], sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), 2000)
        self.assertIn("Five Guys said no", out.message)

    async def test_unclear_placement_is_held_not_refunded(self):
        self.fund()
        self.client.confirm = AsyncMock(return_value=sanitize_order(failed_json("placement_unknown")))
        out = await self.shop.nova.place(self.user, self.review())
        self.assertEqual(out.order["status"], sdb.ORDER_HELD)
        self.assertEqual(self.db.get_balance(42), 2000 - 739)
        self.shop.alert_owner.assert_awaited()

    async def test_confirm_refused_refunds(self):
        self.fund()
        self.client.confirm = AsyncMock(side_effect=NovaError(402, "balance_required", "Add balance"))
        out = await self.shop.nova.place(self.user, self.review())
        self.assertEqual(out.order["status"], sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), 2000)

    async def test_confirm_network_error_leaves_it_to_reconciler(self):
        self.fund()
        self.client.confirm = AsyncMock(side_effect=NovaError(0, "network", "timeout"))
        out = await self.shop.nova.place(self.user, self.review())
        self.assertTrue(out.pending)
        self.assertEqual(out.order["status"], sdb.ORDER_PROCESSING)
        self.assertEqual(self.shop._critical, 0)     # a deploy wouldn't wait on it
        self.client.get_order = AsyncMock(return_value=sanitize_order(placed_json()))
        await self.shop.nova.reconcile()
        order = self.db.get_order(out.order["id"])
        self.assertEqual(order["status"], sdb.ORDER_DELIVERED)
        self.assertTrue(self.user.sent)              # receipt DMed

    async def test_polling_error_after_confirm_never_refunds(self):
        self.fund()
        self.client.confirm = AsyncMock(return_value={"id": "fgo_1", "status": "placing"})

        async def settle(service, order, timeout):
            raise NovaError(404, "not_found", "gone")
        self.client.settle = settle
        out = await self.shop.nova.place(self.user, self.review())
        self.assertTrue(out.pending)
        self.assertEqual(out.order["status"], sdb.ORDER_PROCESSING)
        self.assertEqual(self.db.get_balance(42), 2000 - 739)

    async def test_confirm_404_is_not_a_refusal(self):
        self.fund()
        self.client.confirm = AsyncMock(side_effect=NovaError(404, "not_found", "gone"))
        out = await self.shop.nova.place(self.user, self.review())
        self.assertEqual(out.order["status"], sdb.ORDER_PROCESSING)
        self.client.get_order = AsyncMock(side_effect=NovaError(404, "not_found", "gone"))
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(out.order["id"])["status"], sdb.ORDER_HELD)   # staff decide

    async def test_low_nova_balance_blocks_before_charging(self):
        self.fund()
        self.client.balance_cents = AsyncMock(return_value=100)
        out = await self.shop.nova.place(self.user, self.review())
        self.assertFalse(out.ok)
        self.assertIsNone(out.order)
        self.assertEqual(self.db.get_balance(42), 2000)
        self.client.confirm.assert_not_awaited()
        self.shop.alert_owner.assert_awaited()

    async def test_insufficient_wallet(self):
        self.fund(100)
        out = await self.shop.nova.place(self.user, self.review())
        self.assertTrue(out.reconfirm)
        self.assertEqual(self.db.get_balance(42), 100)
        self.client.confirm.assert_not_awaited()

    async def test_price_change_needs_reconfirm(self):
        self.fund()
        rv = self.review(price=500)
        out = await self.shop.nova.place(self.user, rv)
        self.assertTrue(out.reconfirm)
        self.assertEqual(rv.price_cents, 739)
        self.assertEqual(self.db.get_balance(42), 2000)

    async def test_expired_review_and_draining_and_disabled(self):
        self.fund()
        rv = self.review()
        rv.created = time.time() - 1000
        self.assertFalse((await self.shop.nova.place(self.user, rv)).ok)
        self.shop.draining = True
        self.assertFalse((await self.shop.nova.place(self.user, self.review())).ok)
        self.shop.draining = False
        self.db.update_settings(lambda st: st["services"]["wingstop"].update(enabled=False))
        self.assertFalse((await self.shop.nova.place(self.user, self.review())).ok)
        self.assertEqual(self.db.get_balance(42), 2000)
        self.client.confirm.assert_not_awaited()


class TestReconcile(NovaCase):
    def charged(self, age=0):
        self.fund()
        order = self.db.create_order_and_charge(42, "wingstop", "1", 1, 739)
        self.db.set_order_tracking(order["id"], ["fgo_1"])
        if age:
            self.db._conn.execute("UPDATE orders SET created_at = created_at - ? WHERE id = ?", (age, order["id"]))
            self.db._conn.commit()
        return order["id"]

    async def test_review_gets_confirmed(self):
        oid = self.charged()
        self.client.get_order = AsyncMock(return_value=sanitize_order(review_json()))
        await self.shop.nova.reconcile()
        self.client.confirm.assert_awaited_once()
        self.assertEqual(self.db.get_order(oid)["status"], sdb.ORDER_DELIVERED)

    async def test_failed_refunds_and_dms(self):
        oid = self.charged()
        self.client.get_order = AsyncMock(return_value=sanitize_order(failed_json("order_failed")))
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(oid)["status"], sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), 2000)
        self.shop.dm.assert_awaited()

    async def test_gone_is_held(self):
        oid = self.charged()
        self.client.get_order = AsyncMock(side_effect=NovaError(404, "not_found", "gone"))
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(oid)["status"], sdb.ORDER_HELD)

    async def test_still_placing_waits_then_holds(self):
        oid = self.charged()
        self.client.get_order = AsyncMock(return_value={"id": "fgo_1", "status": "placing"})
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(oid)["status"], sdb.ORDER_PROCESSING)
        oid2 = self.charged(age=4000)
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(oid2)["status"], sdb.ORDER_HELD)

    async def test_missing_nova_id_is_held(self):
        self.fund()
        order = self.db.create_order_and_charge(42, "wingstop", "1", 1, 739)
        await self.shop.nova.reconcile()
        self.assertEqual(self.db.get_order(order["id"])["status"], sdb.ORDER_HELD)

    async def test_cvs_restart_recovery_ignores_nova_orders(self):
        oid = self.charged(age=100_000)
        self.shop.otp = MagicMock(configured=True)
        await self.shop.resume_cvs_orders()
        self.assertEqual(self.db.get_order(oid)["status"], sdb.ORDER_PROCESSING)


class FakeInteraction:
    def __init__(self, uid=42):
        self.user = FakeUser(uid)
        self.response = MagicMock()
        self.response.defer = AsyncMock()
        self.response.send_message = AsyncMock()
        self.response.send_modal = AsyncMock()
        self.response.is_done = MagicMock(return_value=False)
        self.edits = []

        async def edit(**kw):
            self.edits.append(kw)
        self.edit_original_response = edit
        self.followup = MagicMock()
        self.followup.send = AsyncMock()


class TestCustomerFlow(NovaCase):
    async def test_begin_shows_review_with_price(self):
        self.fund()
        self.client.start_order = AsyncMock(return_value=sanitize_order(review_json()))
        it = FakeInteraction()
        await self.shop.nova.begin(it, "wingstop", "tg443e")
        _, kwargs = self.client.start_order.call_args
        args = self.client.start_order.call_args.args
        self.assertEqual(args[:2], ("wingstop", "TG443E"))
        self.assertTrue(args[2].startswith("zr-"))               # idempotency key
        last = it.edits[-1]
        self.assertIn("$7.39", str(last["embed"].to_dict()))
        labels = [getattr(getattr(c, "item", c), "label", "") for c in last["view"].children]
        self.assertTrue(any("Confirm" in (lbl or "") for lbl in labels))

    async def test_delivery_review_and_fee_passthrough(self):
        self.fund()
        self.db.update_settings(lambda st: st["services"]["fiveguys_2"].update(enabled=True))
        raw = review_json(total=23.47, fee=5.29)
        raw["review"].update(fulfillment="delivery", delivery_address={"street":"12 Test Way", "unit":"B"},
                             delivery_fee=5, tip=3)
        self.client.start_order = AsyncMock(return_value=sanitize_order(raw))
        it = FakeInteraction()
        await self.shop.nova.begin(it, "fiveguys_2", "tg443e", 300)
        text = str(it.edits[-1]["embed"].to_dict())
        self.assertIn("12 Test Way", text)
        self.assertIn("$15.39", text)
        self.assertNotIn("Name for pickup", text)

    async def test_route_recovery_and_manual_override(self):
        self.shop.woolix.client = MagicMock(configured=True)
        self.shop.woolix.client.close = AsyncMock()
        self.shop.balances.readings["nova"] = {"failures": 2}
        self.assertEqual(self.shop.settings()["services"]["wingstop"]["provider"], "woolix")
        self.db.update_settings(lambda st: st["services"]["wingstop"].update(provider_choice="nova"))
        self.assertFalse(self.shop.settings()["services"]["wingstop"]["enabled"])
        self.shop.balances.readings.clear()
        self.assertTrue(self.shop.settings()["services"]["wingstop"]["enabled"])

    async def test_begin_bad_code_and_errors(self):
        it = FakeInteraction()
        await self.shop.nova.begin(it, "wingstop", "??")
        it.response.send_message.assert_awaited()
        self.client.start_order = AsyncMock(side_effect=NovaError(404, "invalid_cart", "Cart code unknown"))
        it = FakeInteraction()
        await self.shop.nova.begin(it, "wingstop", "TG443E")
        self.assertIn("not", str(it.edits[-1]["embed"].to_dict()).lower())

    async def test_start_opens_modal_and_hidden_without_key(self):
        it = FakeInteraction()
        await self.shop.start_service(it, "blackrock", fresh=True)
        it.response.send_modal.assert_awaited()
        keys = [k for k, _ in self.shop.enabled_services(self.shop.settings())]
        self.assertIn("wingstop", keys)
        self.client.configured = False
        keys = [k for k, _ in self.shop.enabled_services(self.shop.settings())]
        self.assertNotIn("wingstop", keys)

    async def test_no_stock_lookup_for_nova(self):
        self.assertIsNone(await self.shop.get_stock("wingstop"))


# ── service channels ────────────────────────────────────────────────────


class FakeMessage:
    _next = 1000

    def __init__(self, channel, embed, view):
        FakeMessage._next += 1
        self.id = FakeMessage._next
        self.channel, self.embed, self.view = channel, embed, view

    async def edit(self, embed=None, view=None):
        self.embed, self.view = embed, view


class FakeChannel:
    _next = 500

    def __init__(self, name, category=None, overwrites=None, topic=None):
        FakeChannel._next += 1
        self.id = FakeChannel._next
        self.name, self.category, self.overwrites, self.topic = name, category, overwrites, topic
        self.messages = {}
        self.deleted = False

    @property
    def mention(self):
        return f"<#{self.id}>"

    async def send(self, embed=None, view=None):
        m = FakeMessage(self, embed, view)
        self.messages[m.id] = m
        return m

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[mid]

    async def move(self, *, before=None, after=None, reason=None):
        self.moved = ("before", before.id) if before else ("after", after.id)

    def get_partial_message(self, mid):
        return self.messages.get(mid) or MagicMock(edit=AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x")))

    async def delete(self, reason=None):
        self.deleted = True


class FakeGuild:
    def __init__(self):
        self.default_role = "everyone"
        self.me = "bot"
        self.channels = {}

    def get_channel(self, cid):
        return self.channels.get(cid)

    async def create_text_channel(self, name, category=None, overwrites=None, topic=None, reason=None):
        ch = FakeChannel(name, category, overwrites, topic)
        self.channels[ch.id] = ch
        return ch


class FakeCategory:
    def __init__(self, guild):
        self.guild = guild
        self.overwrites = {}
        self.name = "Shop"


class TestServiceChannels(NovaCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.guild = FakeGuild()
        self.shop.bot.get_channel = lambda cid: self.guild.channels.get(cid)
        self.shop.otp = MagicMock(configured=True)

        async def stock(service):
            return {"4": 10, "5": 0, "7": 3, "8": 1, "11": 0, "12": 0}
        self.shop.otp.stock = stock

    def test_candidates(self):
        keys = self.shop.channels.candidates(include_food=False, include_disabled=False)
        self.assertEqual(set(keys), {"cvs", "wingstop", "blackrock"})
        everything = self.shop.channels.candidates(include_food=True, include_disabled=True)
        self.assertIn("chevron", everything)
        self.assertIn("taco", everything)
        self.assertIn("canes", everything)

    async def test_second_channels_pair_up(self):
        # redrobin is on Nova in this test setup, so redrobin_2 is the Woolix one; each gets its own channel, side by side.
        self.shop.woolix.service_ready = lambda k: True
        self.db.update_settings(lambda st: (
            st["services"]["redrobin"].update(enabled=True),
            st["services"]["redrobin_2"].update(enabled=True),
        ))
        svc = self.shop.settings()["services"]
        self.assertEqual((svc["redrobin"]["provider"], svc["redrobin_2"]["provider"]), ("nova", "woolix"))
        keys = self.shop.channels.candidates(include_food=False, include_disabled=False)
        self.assertEqual(keys[keys.index("redrobin") + 1], "redrobin_2")
        cat = FakeCategory(self.guild)
        await self.shop.channels.setup(cat, ["redrobin", "redrobin_2"])
        main = self.guild.channels[self.shop.channels.channel_for("redrobin")]
        alt = self.guild.channels[self.shop.channels.channel_for("redrobin_2")]
        self.assertTrue(alt.name.endswith("red-robin-2"), alt.name)
        self.assertNotIn("2", main.name)
        self.assertEqual(alt.moved, ("after", main.id))
        await self.shop.channels.refresh(force=True)
        main_text = str(next(iter(main.messages.values())).embed.to_dict())
        alt_text = str(next(iter(alt.messages.values())).embed.to_dict())
        self.assertIn(alt.mention, main_text)                   # each points at the other
        self.assertIn(main.mention, alt_text)
        self.assertIn("Red Robin 2", alt_text)
        self.assertIn("cart code", alt_text)                    # the Woolix steps

    async def test_setup_creates_read_only_channels_and_is_idempotent(self):
        cat = FakeCategory(self.guild)
        keys = self.shop.channels.candidates(include_food=False, include_disabled=False)
        report = await self.shop.channels.setup(cat, keys)
        self.assertEqual(len(report), 3)
        self.assertEqual(len(self.guild.channels), 3)
        ch = self.guild.channels[self.shop.channels.channel_for("wingstop")]
        self.assertIn("wingstop", ch.name)
        self.assertFalse(ch.overwrites["everyone"].send_messages)
        msg = next(iter(ch.messages.values()))
        labels = [getattr(c, "item", c).label for c in msg.view.children]
        self.assertEqual(labels, ["Order", "Top Up", "Wallet"])
        self.assertIn("cart site", str(msg.embed.to_dict()).lower())
        cvs = self.guild.channels[self.shop.channels.channel_for("cvs")]
        cvs_msg = next(iter(cvs.messages.values()))
        self.assertEqual(cvs_msg.view.children[0].item.label, "Buy")
        self.assertNotIn("$5 off", str(cvs_msg.embed.to_dict()))     # sold out: hidden
        again = await self.shop.channels.setup(cat, keys)
        self.assertEqual(len(self.guild.channels), 3)
        self.assertTrue(all("updated" in line for line in again))

    async def test_refresh_disables_turned_off_service_and_forgets_deleted(self):
        cat = FakeCategory(self.guild)
        await self.shop.channels.setup(cat, ["wingstop", "blackrock"])
        self.db.update_settings(lambda st: st["services"]["wingstop"].update(enabled=False))
        await self.shop.channels.refresh()
        ch = self.guild.channels[self.shop.channels.channel_for("wingstop")]
        msg = next(iter(ch.messages.values()))
        self.assertTrue(msg.view.children[0].item.disabled)
        self.assertIn("Not available", msg.embed.description)
        br = self.shop.channels.channel_for("blackrock")
        del self.guild.channels[br]
        self.shop.bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
        await self.shop.channels.refresh(force=True)
        self.assertNotIn("blackrock", self.shop.channels.mapping())

    async def test_dashboard_points_to_service_channels(self):
        cat = FakeCategory(self.guild)
        await self.shop.channels.setup(cat, ["cvs"])
        embed = await self.shop.dashboard_embed()
        names = [f.name for f in embed.fields]
        self.assertFalse(any("CVS" in n for n in names))
        pointer = next(f for f in embed.fields if "own channels" in f.name)
        self.assertIn(f"<#{self.shop.channels.channel_for('cvs')}>", pointer.value)

    async def test_remove(self):
        cat = FakeCategory(self.guild)
        await self.shop.channels.setup(cat, ["cvs", "wingstop"])
        cvs = self.guild.channels[self.shop.channels.channel_for("cvs")]
        await self.shop.channels.remove(["cvs"])
        self.assertTrue(cvs.deleted)
        self.assertEqual(list(self.shop.channels.mapping()), ["wingstop"])

    async def test_buy_button_custom_id_round_trip(self):
        from commands.service_channels import ServiceBuyButton, ServiceChannelView
        view = ServiceChannelView("wingstop", label="Order")
        self.assertEqual(view.children[0].custom_id, "shop:svc:buy:wingstop")
        self.assertEqual({c.custom_id for c in view.children[1:]}, {"shop:dash:topup", "shop:dash:wallet"})
        m = ServiceBuyButton.__discord_ui_compiled_template__.fullmatch("shop:svc:buy:wingstop")
        self.assertEqual(m["key"], "wingstop")


class TestAdminPricing(unittest.TestCase):
    def test_chunked_fields_and_percent_rows(self):
        from commands.shop_admin import add_chunked_field
        e = discord.Embed()
        add_chunked_field(e, "Offers", "\n".join("x" * 90 for _ in range(30)))
        self.assertGreater(len(e.fields), 1)
        self.assertTrue(all(len(f.value) <= 1024 for f in e.fields))
        self.assertEqual(e.fields[0].name, "Offers")

    def test_defaults(self):
        from utils.shop_db import DEFAULT_SETTINGS
        fg = DEFAULT_SETTINGS["services"]["wingstop"]
        self.assertFalse(fg["enabled"])
        self.assertEqual(fg["provider"], "nova")
        self.assertEqual(fg["offers"]["1"]["percent"], 40)
        br = DEFAULT_SETTINGS["services"]["blackrock"]["offers"]["1"]
        self.assertNotIn("percent", br)
        self.assertEqual((br["price_cents"], br["cost_cents"]), (300, 150))


if __name__ == "__main__":
    unittest.main()
