"""Regression tests for card settlement, provider outages and repeated clicks."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from commands import prinpayments, shop
from utils import shop_db as db
from utils.stripe_client import StripeError


class CheckoutSafety(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = db.ShopDB(Path(tmp.name) / "shop.db")
        self.addCleanup(self.db._conn.close)
        self.shop = shop.Shop(MagicMock(), db=self.db)
        self.shop.dm = AsyncMock()
        self.shop.log = AsyncMock()
        self.shop.alert_owner = AsyncMock()
        self.shop.update_request_message = AsyncMock()
        self.shop.stripe = MagicMock(configured=True)
        self.inter = MagicMock()
        self.inter.user.id = 42
        self.inter.response.defer = AsyncMock()
        self.inter.followup.send = AsyncMock()
        self.inter.edit_original_response = AsyncMock()

    def checkout(self, request_id=None):
        p = self.db.create_payment(42, "card", 1000, 1060, time.time() + 600,
                                   kind=db.KIND_DIRECT if request_id else db.KIND_WALLET,
                                   request_id=request_id)
        self.db.update_payment(p["id"], stripe_session_id="cs_test")
        self.p = self.db.get_payment(p["id"])
        self.session = dict(id="cs_test", amount_total=1060, currency="usd", client_reference_id=p["code"],
                            status="open", payment_status="unpaid")
        self.shop.stripe.get_checkout = AsyncMock(return_value=self.session)
        self.shop.stripe.expire_checkout = AsyncMock(return_value=dict(self.session, status="expired"))

    def status(self):
        return self.db.get_payment(self.p["id"])["status"]

    async def test_cancel_requires_confirmed_expiry(self):
        self.checkout()
        await self.shop.on_cancel(self.inter, self.p["id"])
        self.assertEqual(self.status(), db.CANCELLED)
        self.shop.stripe.expire_checkout.assert_awaited_once_with("cs_test")

    async def test_unknown_status_blocks_cancellation_denial_and_local_timeout(self):
        self.checkout()
        self.shop.stripe.get_checkout.side_effect = StripeError("offline")
        self.db.update_payment(self.p["id"], expires_at=time.time() - 700)
        await self.shop.on_cancel(self.inter, self.p["id"])
        self.assertFalse(await self.shop.deny_payment(self.p, 1, None))
        await self.shop._check_timeouts()
        self.assertEqual(self.status(), db.AWAITING)
        self.shop.stripe.expire_checkout.assert_not_awaited()

    async def test_concurrent_payment_during_expiration_credits_once(self):
        self.checkout()
        paid = dict(self.session, status="complete", payment_status="paid")
        self.shop.stripe.get_checkout.side_effect = [self.session, paid, paid]
        self.shop.stripe.expire_checkout.side_effect = StripeError("already complete")
        await asyncio.gather(self.shop.on_cancel(self.inter, self.p["id"]), self.shop._stripe_state(self.p))
        self.assertEqual(self.status(), db.COMPLETED)
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_mismatch_never_credits_or_expires(self):
        self.checkout()
        for field, value in (("id", "other"), ("amount_total", 1000), ("currency", "eur"),
                             ("client_reference_id", None)):
            self.shop.stripe.get_checkout.return_value = dict(self.session, payment_status="paid", **{field: value})
            await self.shop._check_stripe()
            self.assertFalse(await self.shop.can_retire_payment(self.p))
        self.assertEqual(self.db.get_balance(42), 0)
        self.shop.stripe.expire_checkout.assert_not_awaited()

    async def test_recent_denial_and_old_open_payment_still_reconciled(self):
        for status in (db.DENIED, db.AWAITING):
            self.checkout()
            self.db.update_payment(self.p["id"], status=status, resolved_at=time.time(),
                                   created_at=time.time() - (0 if status == db.DENIED else 400000))
            self.session.update(status="complete", payment_status="paid")
            await self.shop._check_stripe()
            self.assertEqual(self.status(), db.COMPLETED)
        self.assertEqual(self.db.get_balance(42), 2000)

    async def test_switch_and_staff_cancel_cannot_abandon_live_checkout(self):
        req = self.db.create_request(42, 1000, 1)
        self.checkout(req["id"])
        self.shop.stripe.expire_checkout.side_effect = StripeError("timeout")
        with patch.object(shop, "_shop", self.shop), patch.object(shop, "is_admin", return_value=True):
            await prinpayments.start_payment(self.inter, req["id"], "venmo")
            await prinpayments.cancel_request(self.inter, req["id"])
        self.assertEqual(len(self.db.payments_for_request(req["id"])), 1)
        self.assertEqual(self.db.get_request(req["id"])["status"], db.REQ_OPEN)
        self.assertEqual(self.status(), db.AWAITING)

    async def test_duplicate_topup_during_defer_does_not_create_second_checkout(self):
        self.inter.response.defer.side_effect = self.checkout
        self.shop.open_topup = AsyncMock()
        self.shop.stripe.create_checkout = AsyncMock()
        await self.shop.create_topup(self.inter, 1000, "card", None)
        self.shop.open_topup.assert_awaited_once()
        self.shop.stripe.create_checkout.assert_not_awaited()
