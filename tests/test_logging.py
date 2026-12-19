"""Logging: redaction, the per-order timeline, /shoplog reports and supplier call lines."""

import logging
import os
import tempfile
import time
import unittest
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

from utils import logsafe
from utils.logsafe import redact, safe_json, scrub
from utils.shop_db import ShopDB
from tests.test_woolix_food import FoodCase


class TestRedaction(unittest.TestCase):
    def test_card_numbers_are_masked_but_discord_ids_and_order_numbers_survive(self):
        self.assertEqual(redact("card 4111111111111111 ok"), "card [CARD] ok")
        self.assertEqual(redact("card 4111 1111 1111 1111"), "card [CARD]")
        self.assertEqual(redact("amex 378282246310005"), "amex [CARD]")
        self.assertIn("1583707790981996716", redact("user 1583707790981996716"))   # 19-digit Discord id
        self.assertIn("4111111111111112", redact("not luhn 4111111111111112"))
        self.assertEqual(redact("order #12 total 603"), "order #12 total 603")

    def test_secret_env_values_and_token_shapes(self):
        with mock.patch.dict(os.environ, {"WOOLIX_API_KEY": "wlx_supersecretvalue123"}):
            logsafe.refresh_secrets()
            try:
                self.assertEqual(redact("key=wlx_supersecretvalue123!"), "key=[REDACTED:WOOLIX_API_KEY]!")
            finally:
                logsafe.refresh_secrets()
        self.assertEqual(redact("Authorization: Bearer abcdefghijklmnop"), "Authorization: Bearer [REDACTED]")
        self.assertIn("[REDACTED:stripe-key]", redact("sk_live_abcdefghijklmnop"))
        self.assertNotIn("123", redact('{"cvv": "123"}'))

    def test_scrub_and_safe_json(self):
        body = {"store_id": "393", "card": {"number": "4111111111111111", "cvv": "123"}, "email": "a@b.c"}
        self.assertEqual(scrub(body), {"store_id": "393", "card": "[REDACTED]", "email": "[REDACTED]"})
        out = safe_json({"note": "x" * 5000}, limit=200)
        self.assertLess(len(out), 260)
        self.assertNotIn("4111", safe_json({"echo": "paid with 4111111111111111"}))

    def test_formatter_redacts_tracebacks_too(self):
        fmt = logsafe.RedactingFormatter("%(message)s")
        try:
            raise ValueError("bad card 4111111111111111")
        except ValueError:
            import sys
            rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
        self.assertNotIn("4111111111111111", fmt.format(rec))

    def test_log_http_orderish_includes_request_and_response(self):
        log = logging.getLogger("test.http")
        with self.assertLogs(log, level="INFO") as cm:
            logsafe.log_http(log, "woolix", "POST", "/food/api/v1/orders", 202, time.monotonic(),
                             body={"cart_code": "3f9a2c", "card": {"number": "4111111111111111"}},
                             payload={"job_id": "abc"})
            logsafe.log_http(log, "woolix", "GET", "/wb/api/v1/stores", 200, time.monotonic(), params={"zip": "78201"},
                             payload={"stores": [1, 2, 3]})
        self.assertIn("job_id", cm.output[0])
        self.assertIn("3f9a2c", cm.output[0])
        self.assertNotIn("4111", cm.output[0])
        self.assertNotIn("response=", cm.output[1])                       # lookups: no body at INFO
        self.assertIn("78201", cm.output[1])


class TestNovaLogLines(unittest.TestCase):
    def test_nova_responses_are_sanitized_before_logging(self):
        from utils.nova_client import _loggable
        raw = {"id": "n1", "status": "review", "customer_email": "x@y.z",
               "review": {"store": "Wingstop", "customer": {"first_name": "Sam", "last_name": "Lee",
                                                            "email": "sam@example.com", "phone": "5551234567"},
                          "total": 12.5, "nova_fee": 2.5, "items": []}}
        text = str(_loggable(raw))
        self.assertNotIn("sam@example.com", text)
        self.assertNotIn("5551234567", text)
        self.assertNotIn("x@y.z", text)
        self.assertIn("Wingstop", text)
        self.assertEqual(_loggable({"balance_cents": 700}), {"balance_cents": 700})
        self.assertEqual(_loggable({"weird": {"phone": "5551234567"}}), {"keys": ["weird"]})


class TestTimeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "s.db"))

    def tearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def test_db_changes_record_themselves(self):
        self.db.adjust_balance(7, 1000, "topup")
        order = self.db.create_order_and_charge(7, "taco", "1", 1, 100)
        self.db.set_order_tracking(order["id"], ["job9"])
        self.db.finish_order(order["id"], status="failed", delivered_qty=0, items=[], track_ids=["job9"],
                             cost_cents=0, refund_cents=100, error="store closed")
        events = [e["event"] for e in self.db.events_for(order_id=order["id"])]
        self.assertEqual(events, ["wallet", "order_created", "supplier_ids_saved", "order_finished", "wallet"])
        refund = self.db.events_for(order_id=order["id"])[-1]["detail"]
        self.assertEqual((refund["delta_cents"], refund["balance_after_cents"]), (100, 1000))
        self.assertGreaterEqual(len(self.db.events_for(user_id=7)), 6)    # includes the top up

    def test_sensitive_detail_is_never_stored(self):
        self.db.add_event("x", order_id=1, card={"number": "4111111111111111"}, note="4111111111111111")
        stored = self.db._query("SELECT detail FROM events")[0]["detail"]
        self.assertNotIn("4111", stored)

    def test_payments_record_themselves(self):
        p = self.db.create_payment(7, "paypal", 500, 500, time.time() + 3600)
        self.db.transition_payment(p["id"], ["awaiting"], "checking")
        self.db.complete_payment(p["id"], 500, resolved_by=None)
        events = [e["event"] for e in self.db.events_for(payment_id=p["id"])]
        self.assertEqual(events[0], "payment_created")
        self.assertIn("payment_completed", events)
        self.assertIn("wallet", events)


class TestOrderTraceAndReport(FoodCase):
    async def test_food_order_has_a_full_story(self):
        from commands import shop_logs
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)
        oid = out.order["id"]
        names = [e["event"] for e in self.db.events_for(order_id=oid)]
        for step in ("order_created", "supplier_submit", "supplier_ids_saved", "supplier_accepted", "supplier_result",
                     "settling", "order_finished", "purchase_outcome"):
            self.assertIn(step, names)
        user_steps = [e["event"] for e in self.db.events_for(user_id=42)]
        for step in ("food_quoted", "confirm_shown", "purchase_requested", "food_requote"):
            self.assertIn(step, user_steps)
        report = shop_logs.order_report(self.shop, self.db.get_order(oid))
        for text in (f"ORDER #{oid}", "Five Guys", "3f9a2c", "job1", "supplier_submit", "profit", "FG-1"):
            self.assertIn(text, report)
        self.assertIn("food_quoted", shop_logs.user_report(self.shop, 42))

    async def test_refused_before_charging_is_traced(self):
        it = self.interaction()
        await self.shop.woolix.food_review(it, self.sess)
        out = await self.shop.woolix.place(self.user, self.sess, expected_price=603)   # wallet is empty
        self.assertFalse(out.ok)
        outcome = [e for e in self.db.events_for(user_id=42) if e["event"] == "purchase_outcome"][-1]
        self.assertEqual(outcome["detail"]["title"], "Not enough funds")

    async def test_interaction_error_gets_a_reference(self):
        from commands import shop as shop_mod
        inter = MagicMock()
        inter.user.id = 42
        inter.data = {"custom_id": "shop:svc:buy:taco"}
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.send_message = AsyncMock()
        with mock.patch.object(shop_mod, "_shop", self.shop):
            async def boom():
                raise RuntimeError("kaboom")
            await shop_mod.run_safely(inter, boom())
        sent = inter.response.send_message.call_args
        text = sent.args[0] if sent.args else sent.kwargs.get("content", "")
        self.assertIn("reference `E-", text)
        ev = [e for e in self.db.events_for(user_id=42) if e["event"] == "interaction_error"][-1]
        self.assertIn("shop:svc:buy:taco", ev["detail"]["context"])


class TestTail(unittest.TestCase):
    def test_tail_reads_rotated_file_and_filters(self):
        with tempfile.TemporaryDirectory() as d:
            path = logsafe.Path(d) / "zrbot.log"
            logsafe.Path(f"{path}.1").write_text("old E-AAAAAA\nold other\n")
            path.write_text("new line\nnew E-AAAAAA\n")
            self.assertEqual(logsafe.tail(path, lines=10, grep="e-aaaaaa").splitlines(),
                             ["old E-AAAAAA", "new E-AAAAAA"])
            self.assertEqual(logsafe.tail(path, lines=1), "new E-AAAAAA")


if __name__ == "__main__":
    unittest.main()
