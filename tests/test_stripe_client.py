import unittest
from unittest.mock import AsyncMock, patch

from utils.stripe_client import API_VERSION, StripeClient, StripeError


class TestStripeCheckoutParams(unittest.IsolatedAsyncioTestCase):
    async def test_card_only_uses_allowed_payment_method_types(self):
        client = StripeClient("sk_test_x")
        with patch.object(client, "_request", AsyncMock(return_value={"id": "cs_1"})) as req:
            await client.create_checkout(amount_cents=530, product_name="Top up", reference="ZR-ABC",
                                         metadata={"code": "ZR-ABC"}, success_url="https://x", expires_at=1)
        data = req.call_args.args[2]
        self.assertEqual(data["allowed_payment_method_types[0]"], "card")
        # Removed in 2026-09-30.endive: sending it is a 400
        self.assertFalse(any(k.startswith("payment_method_types") for k in data))

    async def test_expiration_propagates_failures_and_returns_verified_response(self):
        client = StripeClient("sk_test_x")
        expired = {"id": "cs_1", "status": "expired", "payment_status": "unpaid"}
        with patch.object(client, "_request", AsyncMock(side_effect=[StripeError("timeout"), expired])):
            with self.assertRaises(StripeError):
                await client.expire_checkout("cs_1")
            self.assertEqual(await client.expire_checkout("cs_1"), expired)

    def test_api_version_is_pinned(self):
        self.assertTrue(API_VERSION.startswith("2026-09-30"))
