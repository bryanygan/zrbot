"""Woolix Food Pickup (cart codes) and the free items added in Dec 2026: Whataburger, 7 Brew, Pizza Hut,
Nothing Bundt Cakes, Chick-fil-A."""

import time
import unittest
from unittest.mock import AsyncMock


from commands.woolix_shop import (
    CheckInButton, DeliveryButton, PickupInsteadButton, Session, TipPicker, parse_state_zip,
)
from utils import shop_db as sdb
from utils.woolix_client import (
    SERVICES, WoolixError, build_order_body, food_cost_cents, food_credits, food_delivery_fields,
    normalize_7brew_menu, normalize_phone,
    normalize_cfa_rewards, normalize_food_code, normalize_food_preview, normalize_nbc_menu, normalize_stores,
    normalize_wb_menu, offer_key, sanitize_snapshot, wb_pickup_method,
)
from tests.test_woolix import FakeUser, WoolixFlowCase

MOVED = ("fiveguys", "carlsjr", "hardees", "smoothieking", "redrobin", "coldstone")


class TestParsing(unittest.TestCase):
    def test_new_pickup_bodies(self):
        sel = {"zip": "91210", "store": "123", "item_id": "slice", "extra_id": "side"}
        body = build_order_body("cheesecake", sel, submit=False)
        self.assertEqual((body["slice_id"], body["extra_id"]), ("slice", "side"))
        body = build_order_body("habit", sel, submit=False)
        self.assertEqual((body["item_id"], body["order_type"]), ("slice", "in_store"))

    def test_food_codes_and_credits(self):
        self.assertEqual(normalize_food_code(" 3F9A2C "), "3f9a2c")
        self.assertIsNone(normalize_food_code("TG443E"))          # a Nova code (not hex) is rejected
        self.assertIsNone(normalize_food_code("abc12"))
        self.assertEqual(food_credits(1000), 8)
        self.assertEqual(food_credits(150), 2)                   # minimum 2 credits
        self.assertEqual(food_cost_cents(2000), 380)             # 16 credits x $0.2375
        q = normalize_food_preview({"store_name": "Five Guys X", "ready_time": "8:30 PM", "subtotal": 13.99,
                                    "tax": 1.08, "total": 15.07, "pickup_open_now": True})
        self.assertEqual((q["subtotal_cents"], q["total_cents"], q["open"]), (1399, 1507, True))
        self.assertEqual(normalize_food_preview({"total": "$5.38", "subtotal": "$4.99"})["total_cents"], 538)

    def test_menus(self):
        self.assertEqual(normalize_wb_menu({"items": [{"product_id": "33", "name": "Whataburger®"}]})[0]["id"], "33")
        self.assertEqual(wb_pickup_method({"pickup_methods": [{"key": "dinein"}, {"key": "takeout"}]}), "takeout")
        self.assertEqual(wb_pickup_method({"pickup_methods": [{"key": "drivethru"}]}), "drivethru")
        cats = normalize_7brew_menu({"categories": [{"key": "c", "name": "Classics", "drinks": [
            {"key": "latte", "name": "Latte", "variants": [{"product_id": "1", "label": "Small Iced"},
                                                          {"product_id": "2", "label": "Large Iced"},
                                                          {"product_id": "3", "label": "Large Hot"}]},
            {"key": "kid", "name": "Kids Only", "variants": [{"product_id": "9", "label": "Kids"}]}]}]})
        self.assertEqual([v["label"] for v in cats[0]["drinks"][0]["variants"]], ["Large Iced", "Large Hot"])
        self.assertEqual(cats[0]["drinks"][1]["variants"][0]["id"], "9")       # no Large: falls back to what exists
        flavors = normalize_nbc_menu({"flavors": [
            {"product_id": "1", "name": "Red Velvet", "is_free_eligible": True, "in_stock": True, "upcharge": 0},
            {"product_id": "2", "name": "Seasonal", "is_free_eligible": False},
            {"product_id": "3", "name": "Gone", "in_stock": False},
            {"product_id": "4", "name": "Fancy", "upcharge": 1.5}]})
        self.assertEqual([f["id"] for f in flavors], ["1"])
        self.assertEqual(normalize_nbc_menu({"in_stock": False, "flavors": [{"product_id": "1"}]}), [])

    def test_cfa_tiers_hide_unpriced_and_expensive(self):
        items = normalize_cfa_rewards({"details": [
            {"formatted": "Sandwich:2026-12-19", "reward": "Sandwich", "credits": 4, "daypart": "lunch"},
            {"formatted": "Strips:2026-12-18", "reward": "Strips", "credits": 3},
            {"formatted": "Meal:2026-12-18", "reward": "Meal", "credits": 7, "daypart": "breakfast"},
            {"formatted": "Tray:2026-12-18", "reward": "Tray", "credits": 20},
            {"formatted": "Mystery:2026-12-18", "reward": "Mystery"}]})
        self.assertEqual([(i["name"], i["tier"]) for i in items], [("Strips", "4"), ("Sandwich", "4"), ("Meal", "8")])
        self.assertEqual(items[2]["desc"], "Breakfast hours only")
        self.assertEqual(offer_key("cfa", "x", "4"), "4")
        self.assertEqual(offer_key("cfa", "x", ""), "8")          # unknown tier: never undercharge

    def test_stores_skip_closed_and_use_the_right_id(self):
        nbc = normalize_stores("nbc", {"stores": [{"id": "6", "location_code": "0189", "name": "NBC", "is_open_now": False,
                                                   "pickup_available": True, "next_pickup_date": "12/19/2026"}]})
        self.assertEqual(nbc[0]["id"], "0189")                    # bakeries take orders for their next window
        wb = normalize_stores("wb", {"stores": [{"id": 393, "name": "Whataburger #367", "nick_name": "West",
                                                 "is_open_now": True}, {"id": 5, "is_open_now": False}]})
        self.assertEqual([(s["id"], s["label"]) for s in wb], [("393", "Whataburger #367 (West)")])
        ph = normalize_stores("phut", {"stores": [{"id": "1", "carryout_enabled": False}, {"id": "2", "name": "P"}]})
        self.assertEqual([s["id"] for s in ph], ["2"])

    def test_order_bodies(self):
        sel = {"zip": "78201", "store": "393", "item_id": "33", "item_name": "Whataburger", "option_id": "",
               "pickup_method": "takeout", "variant_label": "", "cart_code": "", "slot_at": "", "extra_id": ""}
        self.assertEqual(build_order_body("wb", sel, submit=False)["pickup_method"], "takeout")
        b = build_order_body("sevenbrew", {**sel, "store": "s1", "item_id": "latte", "option_id": "100031",
                                           "variant_label": "Large Iced"}, submit=True)
        self.assertEqual((b["product_id"], b["variant_label"], b["submit"]), ("100031", "Large Iced", True))
        self.assertEqual(build_order_body("phut", {**sel, "item_id": "pepperoni"}, submit=True)["combo_key"], "pepperoni")
        self.assertEqual(build_order_body("cfa", {**sel, "item_id": "Strips:2026-12-18"}, submit=True)
                         ["reward_name"], "Strips:2026-12-18")
        food = build_order_body("fiveguys", {**sel, "cart_code": "3f9a2c", "slot_at": "5:30 PM"}, submit=True,
                                first_name="Sam", last_name="Lee")
        self.assertEqual(food, {"cart_code": "3f9a2c", "pickup_time": "5:30 PM", "pickup_name": "Sam Lee"})

    def test_snapshot_keeps_credit_used(self):
        self.assertEqual(sanitize_snapshot({"status": "confirmed", "credit_used": 16})["credit_used"], 16)
        self.assertEqual(sanitize_snapshot({"status": "confirmed", "receipt": {"credit_used": 2}})["credit_used"], 2)
        self.assertNotIn("credit_used", sanitize_snapshot({"status": "confirmed", "credit_used": "lots"}))


class TestSettings(unittest.TestCase):
    def test_moved_restaurants_are_woolix_and_nova_keeps_three(self):
        from utils.shop_db import DEFAULT_SETTINGS, SWITCHABLE
        self.assertEqual(set(SWITCHABLE), set(MOVED) | {"wingstop", "tropicalsmoothie", "pilot", "peets", "chilis", "dennys", "mendocino"})
        for key in MOVED:
            svc = DEFAULT_SETTINGS["services"][key]
            self.assertEqual((svc["provider"], svc["enabled"], svc["offers"]["1"]["percent"]), ("woolix", False, 40))
        for key in ("wingstop", "canes", "blackrock"):
            self.assertEqual(DEFAULT_SETTINGS["services"][key]["provider"], "nova")
        for key in ("wb", "sevenbrew", "phut", "nbc", "cfa"):
            self.assertFalse(DEFAULT_SETTINGS["services"][key]["enabled"])
            self.assertEqual(DEFAULT_SETTINGS["services"][key]["provider"], "woolix")

    def test_admin_choice_moves_a_switchable_service_only(self):
        import os
        import tempfile
        from utils.shop_db import ShopDB
        with tempfile.TemporaryDirectory() as d:
            db = ShopDB(os.path.join(d, "s.db"))
            db.update_settings(lambda st: st["services"]["wingstop"].update(provider_choice="woolix", enabled=True))
            db.update_settings(lambda st: st["services"]["fiveguys"].update(provider_choice="nova"))
            db.update_settings(lambda st: st["services"]["canes"].update(provider_choice="woolix"))   # Nova-only
            db.update_settings(lambda st: st["services"]["redrobin"].update(provider_choice="bogus"))
            s = db.get_settings()["services"]
            self.assertEqual(s["wingstop"]["provider"], "woolix")
            self.assertFalse(s["wingstop"]["enabled"])   # offline on Woolix per Dec 2026 spec
            self.assertEqual(s["fiveguys"]["provider"], "nova")
            self.assertEqual(s["fiveguys"]["description"], "Burgers, fries and shakes for pickup or delivery.")
            self.assertEqual(s["canes"]["provider"], "nova")
            self.assertEqual(s["redrobin"]["provider"], "woolix")
            db._conn.close()

    def test_orders_remember_their_supplier(self):
        import os
        import tempfile
        from utils.shop_db import ShopDB
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.db")
            db = ShopDB(path)
            a = db.create_order_and_charge(1, "wingstop", "1", 1, 0, provider="woolix")
            b = db.create_order_and_charge(1, "wingstop", "1", 1, 0, provider="nova")
            legacy = db.create_order_and_charge(1, "wingstop", "1", 1, 0)        # an order from before the column
            self.assertEqual(db.order_provider(db.get_order(a["id"])), "woolix")
            self.assertEqual(db.order_provider(db.get_order(legacy["id"])), "nova")   # wingstop's current supplier
            nova_ids = [o["id"] for o in db.orders_with_status("processing", ["wingstop"], provider="nova")]
            woolix_ids = [o["id"] for o in db.orders_with_status("processing", ["wingstop"], provider="woolix")]
            self.assertEqual((nova_ids, woolix_ids), ([b["id"], legacy["id"]], [a["id"]]))
            # Older rows are filled in from what each supplier saves on the order.
            db._conn.execute("UPDATE orders SET provider = NULL, items = ? WHERE id = ?",
                             ('[{"job_id": "j1", "receipt": {}}]', legacy["id"]))
            db._conn.close()
            db = ShopDB(path)
            self.assertEqual(db.get_order(legacy["id"])["provider"], "woolix")
            db._conn.close()

    def test_second_services_use_the_other_supplier(self):
        import os
        import tempfile
        from utils.shop_db import ALT_OF, DEFAULT_SETTINGS, ShopDB, partner_key
        self.assertEqual(set(ALT_OF), {f"{k}_2" for k in set(MOVED) | {"wingstop", "tropicalsmoothie", "pilot", "peets", "chilis", "dennys", "mendocino"}})
        self.assertEqual((partner_key("wingstop"), partner_key("wingstop_2"), partner_key("canes")),
                         ("wingstop_2", "wingstop", None))
        self.assertFalse(any(DEFAULT_SETTINGS["services"][k]["enabled"] for k in ALT_OF))
        self.assertIs(SERVICES["fiveguys_2"], SERVICES["fiveguys"])           # same Woolix brand
        with tempfile.TemporaryDirectory() as d:
            db = ShopDB(os.path.join(d, "s.db"))
            s = db.get_settings()["services"]
            self.assertEqual((s["fiveguys"]["provider"], s["fiveguys_2"]["provider"]), ("woolix", "nova"))
            self.assertEqual((s["wingstop"]["provider"], s["wingstop_2"]["provider"]), ("nova", "woolix"))
            self.assertEqual(s["fiveguys_2"]["name"], "Five Guys 2")
            self.assertEqual(s["fiveguys_2"]["description"], "Burgers, fries and shakes for pickup or delivery.")   # Nova's
            # Moving the main one swaps its 2; the 2 keeps its own switch and price.
            db.update_settings(lambda st: st["services"]["fiveguys_2"].update(enabled=True))
            db.update_settings(lambda st: st["services"]["fiveguys_2"]["offers"]["1"].update(price_cents=300))
            db.update_settings(lambda st: st["services"]["fiveguys"].update(provider_choice="nova"))
            db.update_settings(lambda st: st["services"]["fiveguys_2"].update(provider_choice="nova"))   # ignored
            s = db.get_settings()["services"]
            self.assertEqual((s["fiveguys"]["provider"], s["fiveguys_2"]["provider"]), ("nova", "woolix"))
            self.assertTrue(s["fiveguys_2"]["enabled"])
            self.assertFalse(s["fiveguys"]["enabled"])
            self.assertEqual(s["fiveguys_2"]["offers"]["1"]["price_cents"], 300)
            db._conn.close()

    def test_saved_provider_follows_code(self):
        import os
        import tempfile
        from utils.shop_db import ShopDB
        with tempfile.TemporaryDirectory() as d:
            db = ShopDB(os.path.join(d, "s.db"))
            db.update_settings(lambda st: st["services"]["fiveguys"].update(provider="nova", enabled=True))
            self.assertEqual(db.get_settings()["services"]["fiveguys"]["provider"], "woolix")
            self.assertTrue(db.get_settings()["services"]["fiveguys"]["enabled"])
            db._conn.close()


class FoodFake:
    """Food Pickup half of the Woolix client."""

    def __init__(self, fake):
        self.fake = fake
        self.links = 0
        self.link_error = None
        self.quote = {"store": "Five Guys Rancho", "ready": "8:30 PM", "subtotal_cents": 1399, "tax_cents": 108,
                      "total_cents": 1507, "open": True}
        self.cart_error = None
        self.fulfillment = "pickup"
        self.previews = []
        self.delivery_error = None
        self.minimum = 1000

    async def storefront_link(self, service):
        if self.link_error:
            raise self.link_error
        self.links += 1
        return {"url": f"https://grabfoodcart.com/fg/link{self.links}", "expires_in": 3600, "max_codes": 10}

    async def food_cart(self, service, code):
        if self.cart_error:
            raise self.cart_error
        return {"items": [{"name": "Little Fries", "quantity": 1}, {"name": "Cheeseburger", "quantity": 1}],
                "store_id": "2315", "fulfillment": self.fulfillment}

    async def food_preview(self, code, pickup_time="", delivery=None):
        self.previews.append(delivery)
        if delivery:
            if self.delivery_error:
                raise self.delivery_error
            tip = int(delivery.get("tip_cents") or 0)
            q = dict(self.quote, delivery=True, delivery_fee_cents=850, service_fee_cents=0, tip_cents=tip,
                     minimum_cents=self.minimum)
            q["total_cents"] = self.quote["total_cents"] + 850 + tip
            return q
        return dict(self.quote)


class FoodCase(WoolixFlowCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.food = FoodFake(self.fake)
        for name in ("storefront_link", "food_cart", "food_preview"):
            setattr(self.fake, name, getattr(self.food, name))
        self.fake.snap = {"status": "confirmed", "credit_used": 11,
                          "receipt": {"order_id": "FG-1", "vendor_name": "Five Guys Rancho", "ready_time": "8:30 PM",
                                      "receipt_url": "https://grabfoodcart.com/r/x"}}
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(enabled=True))
        self.sess = Session("fiveguys", user_id=42, cart_code="3f9a2c", first_name="Sam", last_name="Lee")

    def interaction(self):
        it = AsyncMock()
        it.user = self.user
        it.edits = []

        async def edit(**kw):
            it.edits.append(kw)
        it.edit_original_response = edit
        return it


class TestFoodFlow(FoodCase):
    async def test_review_prices_as_share_of_total_and_places_with_cart_code(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.assertEqual(self.sess.total_cents, 1507)
        self.assertEqual(self.sess.fee_cents, food_cost_cents(1399))
        price = self.shop.woolix.price_for(self.sess, self.shop.settings()["services"]["fiveguys"]["offers"]["1"])
        self.assertEqual(price, 603)                              # 40% of $15.07, rounded up
        self.assertIn("$6.03", str(it.edits[-1]["embed"].to_dict()))
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertTrue(out.ok, out.message)
        service, sel, submit = self.fake.placed[0]
        self.assertEqual((service, sel["cart_code"]), ("fiveguys", "3f9a2c"))
        self.assertEqual(out.order["total_cents"], 603)
        self.assertEqual(out.order["cost_cents"], 262)            # 11 credits actually billed
        self.assertEqual(self.db.get_balance(42), 1000 - 603)
        receipt = self.shop.coupon_embeds(out.order)[0].to_dict()
        self.assertIn("FG-1", str(receipt))
        self.assertIn("Sam Lee", str(receipt))

    async def test_cart_changed_after_quote_is_refused_without_charge(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.db.adjust_balance(42, 1000, "topup")
        self.food.quote["subtotal_cents"], self.food.quote["total_cents"] = 5400, 5800   # cart grew after the quote
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertFalse(out.ok)
        self.assertIn("changed", out.message)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.assertEqual(self.fake.placed, [])
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)   # the old quote is void now
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.placed, [])

    async def test_new_code_failing_to_price_voids_the_old_quote(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.food.cart_error = WoolixError(404, "Cart code not found or expired.")
        await self.shop.woolix.food_review(it, self.sess, code="bbbbbb", first="Sam", last="Lee", slot="")
        self.assertEqual(self.sess.cart_code, "3f9a2c")          # the unpriced code never entered the session
        self.food.cart_error = None
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.placed, [])

    async def test_never_quoted_session_cannot_order(self):
        self.db.adjust_balance(42, 1000, "topup")
        self.sess.total_cents = self.sess.subtotal_cents = 100   # forged numbers without a review
        out = await self.shop.woolix.place(self.user, self.sess)
        self.assertFalse(out.ok)
        self.assertEqual(self.fake.placed, [])

    async def test_billing_more_than_quoted_alerts_owner(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.snap["credit_used"] = 48
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertTrue(out.ok)
        self.assertTrue(any("more than" in str(c) for c in self.shop.alert_owner.call_args_list))

    async def test_over_limit_wrong_restaurant_and_expired(self):
        it = self.interaction()
        self.food.quote.update(subtotal_cents=10100, total_cents=10500)
        await self.shop.woolix.food_review(it, self.sess)
        self.assertIn("over the $90.00 limit", str(it.edits[-1]["embed"].to_dict()))
        self.food.cart_error = WoolixError(400, "cart code belongs to brand wingstop")
        await self.shop.woolix.food_review(it, self.sess)
        self.assertIn("different restaurant", str(it.edits[-1]["embed"].to_dict()))
        self.food.cart_error = WoolixError(404, "Cart code not found or expired.")
        await self.shop.woolix.food_review(it, self.sess)
        self.assertIn("expired", str(it.edits[-1]["embed"].to_dict()))

    async def test_place_failure_refunds_and_unclear_holds(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.place_error = WoolixError(400, "store closed")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertEqual(out.order["status"], sdb.ORDER_FAILED)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.fake.place_error = WoolixError(0, "network error: TimeoutError")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertEqual(out.order["status"], sdb.ORDER_HELD)     # no idempotency key: never retried or refunded blind
        self.assertEqual(self.db.get_balance(42), 1000 - 603)

    async def test_storefront_link_is_shared_then_renewed(self):
        ws = self.shop.woolix
        urls = [await ws.storefront_url("fiveguys") for _ in range(8)]
        self.assertEqual(len(set(urls)), 1)
        self.assertEqual(self.food.links, 1)
        self.assertNotEqual(await ws.storefront_url("fiveguys"), urls[0])   # 8 handed out: a fresh link
        self.food.link_error = WoolixError(429, "rate limited")
        self.assertTrue(await ws.storefront_url("fiveguys"))               # limited: keeps using the current one
        ws._links["fiveguys"]["expires_at"] = time.time() + 30
        with self.assertRaises(WoolixError):
            await ws.storefront_url("fiveguys")

    async def test_intro_shows_link_and_code_button(self):
        it = self.interaction()
        await self.shop.woolix.food_intro(it, self.sess)
        view = it.edits[-1]["view"]
        self.assertTrue(any(getattr(c, "url", None) == "https://grabfoodcart.com/fg/link1" for c in view.children))
        self.assertTrue(any(getattr(c, "label", "") == "Enter cart code" for c in view.children))
        self.assertIn("**40%** of", it.edits[-1]["embed"].fields[0].value)


class TestFreeItems(WoolixFlowCase):
    async def test_cfa_price_tier_and_checkin(self):
        self.db.update_settings(lambda st: st["services"]["cfa"].update(enabled=True))
        sess = Session("cfa", user_id=42, zip="92618", store="01961", store_label="Woodbury",
                       item_id="Strips:2026-12-18", item_name="Strips", tier="4")
        self.db.adjust_balance(42, 1000, "topup")
        self.fake.snap = {"status": "confirmed", "credit_used": 3, "receipt": {"order_id": "CFA-1", "customer_name": "A B"}}
        out = await self.shop.woolix.place(self.user, sess, expected_price=185)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(out.order["offer"], "4")
        self.assertEqual(out.order["cost_cents"], 72)             # 3 credits
        self.fake.qr_png = AsyncMock(return_value=b"\x89PNGfake")
        self.fake.cfa_checkin = AsyncMock(return_value={"status": "ok"})
        qr, view = await self.shop.woolix.receipt_attachments(out.order)
        self.assertEqual(qr, b"\x89PNGfake")
        self.assertEqual(view.children[0].item.custom_id, f"shop:cfa:here:{out.order['id']}")
        user = FakeUser(42)
        where = await self.shop.deliver(user, out.order)
        self.assertEqual(where, "dm")
        self.assertIn("file", user.sent[-1])
        self.assertIn("view", user.sent[-1])
        # check-in: only the customer, once a minute
        it = AsyncMock()
        it.user = FakeUser(99)
        await self.shop.woolix.check_in(it, out.order["id"])
        self.fake.cfa_checkin.assert_not_awaited()
        it.user = FakeUser(42)
        await self.shop.woolix.check_in(it, out.order["id"])
        self.fake.cfa_checkin.assert_awaited_once()
        await self.shop.woolix.check_in(it, out.order["id"])
        self.fake.cfa_checkin.assert_awaited_once()

    async def test_7brew_paging_and_variants(self):
        self.db.update_settings(lambda st: st["services"]["sevenbrew"].update(enabled=True))
        sess = Session("sevenbrew", user_id=42, zip="37216", store="s1", store_label="7 Brew Nashville")
        sess.cats = [{"id": "c", "name": "Classics", "drinks": [
            {"id": f"d{n}", "name": f"Drink {n}", "variants": [{"id": f"{n}a", "label": "Large Iced"},
                                                               {"id": f"{n}b", "label": "Large Hot"}]}
            for n in range(30)]}]
        sess.category_id = "c"
        it = AsyncMock()
        it.edits = []

        async def edit(**kw):
            it.edits.append(kw)
        it.edit_original_response = edit
        await self.shop.woolix.show_products(it, sess)
        labels = [getattr(c, "label", None) for c in it.edits[-1]["view"].children]
        self.assertIn("Next", labels)
        self.assertEqual(len(it.edits[-1]["view"].children[0].options), 25)
        await self.shop.woolix._show_items(it, sess, sess.listing, "x", 1)
        self.assertEqual(len(it.edits[-1]["view"].children[0].options), 5)
        sess.item_id, sess.item_name = "d3", "Drink 3"
        await self.shop.woolix.after_item(it, sess)
        self.assertEqual(it.edits[-1]["view"].children[0].placeholder, "Choose size / style…")

    def test_checkin_button_template(self):
        m = CheckInButton.__discord_ui_compiled_template__.fullmatch("shop:cfa:here:123")
        self.assertEqual(m["oid"], "123")

    def test_all_new_services_registered(self):
        for key in ("wb", "sevenbrew", "phut", "nbc", "cfa", *MOVED):
            self.assertIn(key, SERVICES)
        # /woolixcheck uses autocomplete so more than 25 services work without hitting Discord's choices limit.
        self.assertGreater(len([k for k in SERVICES if k not in sdb.ALT_OF]), 25)


ADDR = {"street": "1600 Amphitheatre Pkwy", "building": "Apt 2", "city": "Mountain View", "state": "CA",
        "zip": "94043", "phone": "4155550123", "tip_cents": 0}


class TestDeliveryParsing(unittest.TestCase):
    def test_phone_state_zip_and_body(self):
        self.assertEqual(normalize_phone("+1 (415) 555-0123"), "4155550123")
        self.assertIsNone(normalize_phone("555-0123"))
        self.assertIsNone(normalize_phone("0155550123"))            # area codes never start with 0/1
        self.assertEqual(parse_state_zip("ca 94043"), ("CA", "94043"))
        self.assertEqual(parse_state_zip("California, 94043-1234"), ("CA", "94043"))
        self.assertIsNone(parse_state_zip("ZZ 94043"))
        self.assertIsNone(parse_state_zip("CA"))
        self.assertEqual(food_delivery_fields({}), {})
        body = food_delivery_fields({**ADDR, "tip_cents": 300})
        self.assertEqual(body["delivery_address"], {"street": "1600 Amphitheatre Pkwy", "city": "Mountain View",
                                                    "state": "CA", "zip": "94043", "building": "Apt 2"})
        self.assertEqual((body["phone"], body["delivery_tip"]), ("4155550123", 3.0))
        self.assertNotIn("delivery_tip", food_delivery_fields(ADDR))
        food = build_order_body("fiveguys", {"cart_code": "3f9a2c", "delivery": ADDR}, submit=True,
                                first_name="Sam", last_name="Lee")
        self.assertEqual(food["delivery_address"]["zip"], "94043")
        self.assertEqual(food["phone"], "4155550123")
        q = normalize_food_preview({"delivery_mode": "dispatch", "subtotal": 27.18, "tax": 2.65, "delivery_fee": 8.5,
                                    "tip": 2, "minimum_order": 15, "total": 40.33, "pickup_open_now": False})
        self.assertEqual((q["delivery"], q["delivery_fee_cents"], q["tip_cents"], q["minimum_cents"], q["total_cents"]),
                         (True, 850, 200, 1500, 4033))
        self.assertFalse(normalize_food_preview({"total": 5})["delivery"])

    def test_only_delivery_chains_offer_it(self):
        for key in ("smoothieking", "redrobin"):
            self.assertTrue(SERVICES[key]["delivery"], key)
        for key in ("fiveguys", "coldstone"):
            self.assertFalse(SERVICES[key]["delivery"], key)
        self.assertFalse(SERVICES["taco"].get("delivery"))


class TestPickupTime(unittest.TestCase):
    def test_time_zone_words_are_dropped(self):
        from utils.woolix_client import clean_pickup_time
        for raw, want in (("9 pm central", "9:00 PM"), ("5:30pm EST", "5:30 PM"), ("6 p.m. pacific time", "6:00 PM"),
                          ("8:15 PM Eastern Standard Time", "8:15 PM"), ("tomorrow 12:30 PM", "tomorrow 12:30 PM"),
                          ("17:30", "17:30"), ("2026-12-15 17:30", "2026-12-15 17:30"), ("ASAP", "ASAP")):
            self.assertEqual(clean_pickup_time(raw), want, raw)


class TestReceiptsFollowThePlacingSupplier(FoodCase):
    def _delivered(self, provider, item):
        order = self.db.create_order_and_charge(42, "wingstop", "1", 1, 0, provider=provider)
        self.db.finish_order(order["id"], status="delivered", delivered_qty=1, items=[item], track_ids=["x"],
                             cost_cents=100, refund_cents=0, error=None)
        return self.db.get_order(order["id"])

    def test_woolix_wingstop_order_keeps_its_woolix_receipt_after_moving_to_nova(self):
        self.assertEqual(self.shop.settings()["services"]["wingstop"]["provider"], "nova")
        order = self._delivered("woolix", {"store": "Wingstop Fontana", "item": "1× 10 pc Classic Combo",
                                           "pickup_name": "Sam Lee", "job_id": "j1",
                                           "receipt": {"order_id": "WS-9", "vendor_name": "Wingstop Fontana",
                                                       "ready_time": "6:55 PM"}})
        text = str(self.shop.coupon_embeds(order)[0].to_dict())
        self.assertIn("WS-9", text)
        self.assertNotIn("Name for pickup", text)   # the Nova layout

    def test_nova_order_keeps_its_nova_receipt_after_moving_to_woolix(self):
        self.db.update_settings(lambda st: st["services"]["wingstop"].update(provider_choice="woolix"))
        order = self._delivered("nova", {"cart_code": "TG443E", "nova_id": "wso_1",
                                         "receipt": {"store": "Wingstop Northridge", "pickup_name": "Sam L",
                                                     "ready": "6:10 PM", "reference": "W123"}})
        text = str(self.shop.coupon_embeds(order)[0].to_dict())
        self.assertIn("Name for pickup", text)
        self.assertIn("pickup name", self.shop.order_header_embed(order).description)


class TestSwitchMidOrder(FoodCase):
    async def test_switching_supplier_mid_order_charges_nothing_and_says_why(self):
        self.db.adjust_balance(42, 5000, "topup")
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess, code="3f9a2c", first="Sam", last="Lee", slot="")
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(provider_choice="nova"))
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        self.assertFalse(out.ok)
        self.assertIn("switched ordering systems", out.message)
        self.assertEqual(self.db.get_balance(42), 5000)
        self.assertEqual(self.fake.placed, [])


class TestSecondChannelOrder(FoodCase):
    async def test_order_from_the_2_channel_goes_through_woolix_under_its_own_key(self):
        # fiveguys is on Woolix, so its 2 is Nova; move fiveguys to Nova and the Woolix one becomes fiveguys_2.
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(provider_choice="nova"))
        self.db.update_settings(lambda st: st["services"]["fiveguys_2"].update(enabled=True))
        sess = Session("fiveguys_2", user_id=42, cart_code="3f9a2c", first_name="Sam", last_name="Lee")
        self.db.adjust_balance(42, 1000, "topup")
        it = self.interaction()
        await self.shop.woolix.food_review(it, sess)
        self.assertEqual(sess.total_cents, 1507)
        out = await self.shop.woolix.place(self.user, sess, expected_price=603)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.fake.placed[0][0], "fiveguys_2")
        self.assertEqual((out.order["service"], out.order["provider"]), ("fiveguys_2", "woolix"))
        self.assertIn("fiveguys_2", self.shop.woolix.service_keys)        # so tracking picks it up
        # The main channel is Nova now, so a Woolix session for it is refused without charging.
        main = Session("fiveguys", user_id=42, cart_code="3f9a2c", first_name="Sam", last_name="Lee")
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(enabled=True))
        out = await self.shop.woolix.place(self.user, main, expected_price=603)
        self.assertFalse(out.ok)
        self.assertIn("switched ordering systems", out.message)


class TestDeliveryFlow(FoodCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db.update_settings(lambda st: st["services"]["redrobin"].update(enabled=True))
        self.sess.service_key = "redrobin"

    def buttons(self, it):
        return [type(c) for c in it.edits[-1]["view"].children]

    async def test_switch_to_delivery_reprices_and_places_with_address(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.assertIn(DeliveryButton, self.buttons(it))             # pickup quote offers delivery
        await self.shop.woolix.food_review(it, self.sess, delivery=ADDR)
        self.assertTrue(self.sess.is_delivery)
        self.assertEqual((self.sess.total_cents, self.sess.delivery_fee_cents), (1507 + 850, 850))
        off = self.shop.settings()["services"]["redrobin"]["offers"]["1"]
        price = self.shop.woolix.price_for(self.sess, off)
        self.assertEqual(price, 1453)                                # 40% of $15.07 plus $8.50
        text = str(it.edits[-1]["embed"].to_dict())
        self.assertIn("Mountain View", text)
        self.assertIn("···0123", text)
        self.assertNotIn("4155550123", text)                         # the full phone isn't echoed back
        self.assertIn(TipPicker, self.buttons(it))
        self.assertIn(PickupInsteadButton, self.buttons(it))
        # a tip re-quotes and raises the price
        await self.shop.woolix.food_review(it, self.sess, delivery={**ADDR, "tip_cents": 300})
        self.assertEqual(self.sess.tip_cents, 300)
        price = self.shop.woolix.price_for(self.sess, off)
        self.assertEqual(price, 1753)
        self.db.adjust_balance(42, 2000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=price)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.food.previews[-1]["street"], "1600 Amphitheatre Pkwy")   # the re-quote was for delivery
        _service, sel, _submit = self.fake.placed[0]
        self.assertEqual(sel["delivery"]["phone"], "4155550123")
        self.assertEqual(sel["delivery"]["tip_cents"], 300)
        receipt = str(self.shop.coupon_embeds(out.order)[0].to_dict())
        self.assertIn("Deliver to", receipt)
        self.assertIn("1600 Amphitheatre Pkwy", receipt)
        self.assertIn("delivered", self.shop.woolix.receipt_header(out.order).description)
        events = str(self.db.events_for(order_id=out.order["id"]))
        self.assertNotIn("4155550123", events)                       # the phone is redacted from the timeline

    async def test_back_to_pickup(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess, delivery=ADDR)
        await self.shop.woolix.food_review(it, self.sess, delivery={})
        self.assertFalse(self.sess.is_delivery)
        self.assertEqual((self.sess.total_cents, self.sess.tip_cents, self.sess.delivery_fee_cents), (1507, 0, 0))
        self.assertIsNone(self.food.previews[-1])

    async def test_undeliverable_address_keeps_nothing_and_offers_pickup(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.food.delivery_error = WoolixError(400, "This Five Guys location cannot deliver to that address right now.")
        await self.shop.woolix.food_review(it, self.sess, delivery=ADDR)
        self.assertFalse(self.sess.is_delivery)
        self.assertEqual(self.sess.quoted_code, "")                  # nothing can be ordered off the failed attempt
        self.assertIn("cannot deliver", str(it.edits[-1]["embed"].to_dict()))
        self.assertIn(PickupInsteadButton, self.buttons(it))
        self.assertIn(DeliveryButton, self.buttons(it))

    async def test_below_delivery_minimum(self):
        it = self.interaction()
        self.food.minimum = 1500
        await self.shop.woolix.food_review(it, self.sess, delivery=ADDR)
        self.assertFalse(self.sess.is_delivery)
        self.assertIn("$15.00", str(it.edits[-1]["embed"].to_dict()))

    async def test_saved_address_is_prefilled(self):
        from unittest.mock import AsyncMock
        self.fake.food_cart = AsyncMock(return_value={"fulfillment": "delivery", "address": ADDR})
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.assertEqual(self.sess.delivery["street"], ADDR["street"])
        self.assertFalse(self.sess.quoted_code)
        self.assertNotIn("phone", self.sess.delivery)

    async def test_cart_built_for_delivery_asks_for_the_address(self):
        it = self.interaction()
        self.food.fulfillment = "delivery"
        await self.shop.woolix.food_review(it, self.sess)
        self.assertEqual(self.sess.quoted_code, "")
        self.assertIn(DeliveryButton, self.buttons(it))
        self.assertEqual(self.food.previews, [])                     # not priced without the address

    async def test_delivery_failing_at_checkout_refuses_without_charge(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess, delivery=ADDR)
        self.db.adjust_balance(42, 2000, "topup")
        self.food.delivery_error = WoolixError(400, "No drivers available right now.")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=1453)
        self.assertFalse(out.ok)
        self.assertIn("drivers", out.message)
        self.assertEqual(self.db.get_balance(42), 2000)
        self.assertEqual(self.fake.placed, [])

    async def test_pickup_only_chain_ignores_delivery(self):
        self.db.update_settings(lambda st: st["services"]["coldstone"].update(enabled=True))
        sess = Session("coldstone", user_id=42, cart_code="3f9a2c", first_name="Sam", last_name="Lee")
        it = self.interaction()
        await self.shop.woolix.food_review(it, sess, delivery=ADDR)
        self.assertFalse(sess.is_delivery)
        self.assertNotIn(DeliveryButton, self.buttons(it))


class TestChannelsForFood(FoodCase):
    def test_restaurants_get_channels_by_default_free_items_on_request(self):
        self.db.update_settings(lambda st: st["services"]["cfa"].update(enabled=True))
        keys = self.shop.channels.candidates(include_food=False, include_disabled=False)
        self.assertIn("fiveguys", keys)
        self.assertNotIn("cfa", keys)
        self.assertNotIn("taco", keys)
        self.assertIn("cfa", self.shop.channels.candidates(include_food=True, include_disabled=False))

    async def test_food_channel_embed(self):
        self.shop.woolix.service_ready = lambda k: True
        e = await self.shop.channels.embed_for("fiveguys")
        text = str(e.to_dict())
        self.assertIn("40%", text)
        self.assertIn("cart code", text)
        self.assertEqual(self.shop.channels.view_for("fiveguys").children[0].item.label, "Order")


if __name__ == "__main__":
    unittest.main()
