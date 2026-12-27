"""Offline tests for ShipAway client, address parsing, and private label helpers."""

from __future__ import annotations

import base64
import unittest

from commands.shipping import customer_price_cents, parse_shipping_address
from utils.shipaway_client import (
    ShipAwayError,
    _summarize_payload,
    build_label_payload,
    decode_label_pdf,
    normalize_service_list,
)


class TestShipAway(unittest.TestCase):
    def test_normalize_service_list_all_shapes(self):
        usps = normalize_service_list("usps", {"data": {"Priority Manifested": 3}})
        self.assertEqual(usps[0]["service_speed"], "USPS Priority Manifested")
        self.assertEqual(usps[0]["price_cents"], 300)
        self.assertEqual(usps[0]["country"], "US")

        ca = normalize_service_list("canadapost", {"data": {"Canada XpressPost": 12}})
        self.assertEqual(ca[0]["service_speed"], "Canada Post Canada XpressPost")
        self.assertEqual(ca[0]["price_cents"], 1200)
        self.assertEqual(ca[0]["country"], "CA")

        ups = normalize_service_list("ups", {"data": {"CA": {"Standard": 11.5}, "US": {"Ground": 8.0}}})
        self.assertEqual(len(ups), 2)
        self.assertEqual({(x["country"], x["service_speed"]) for x in ups},
                         {("CA", "UPS Standard"), ("US", "UPS Ground")})

    def test_build_label_payload_carrier_rules(self):
        addr = {"name": "A", "company": "", "address1": "1 Main St", "address2": "",
                "city": "Chicago", "state": "IL", "postal_code": "60601", "phone": "3125550100"}
        pkg = {"length": 10, "width": 8, "height": 4, "weight": 3, "description": "Clothing", "references": ["REF1"]}

        ups = build_label_payload("ups", "k", "Ground", addr, addr, pkg, country="US", saturday_delivery=True)
        self.assertEqual(ups["country"], "US")
        self.assertEqual(ups["service_speed"], "UPS Ground")
        self.assertTrue(ups["package"]["saturday_delivery"])

        usps = build_label_payload("usps", "k", "USPS Priority Manifested", addr, addr, pkg)
        self.assertNotIn("country", usps)
        self.assertNotIn("saturday_delivery", usps["package"])
        self.assertEqual(usps["service_speed"], "USPS Priority Manifested")

        fedex = build_label_payload("fedex", "k", "Ground", addr, addr, pkg, country="CA")
        self.assertEqual(fedex["country"], "CA")
        self.assertNotIn("saturday_delivery", fedex["package"])

        cp = build_label_payload("canadapost", "k", "Canada XpressPost Signature", addr, addr, pkg)
        self.assertNotIn("country", cp)
        self.assertEqual(cp["service_speed"], "Canada Post Canada XpressPost Signature")

    def test_decode_pdf_and_redaction(self):
        good = base64.b64encode(b"%PDF-1.4 sample").decode()
        self.assertEqual(decode_label_pdf(good), b"%PDF-1.4 sample")
        with self.assertRaises(ShipAwayError):
            decode_label_pdf(base64.b64encode(b"not a pdf").decode())

        red = _summarize_payload({"uuid": "secret-uuid", "sender": {"name": "Jane"}, "data": {"tracking": "123", "label_pdf": "AAA"}})
        self.assertEqual(red["uuid"], "[REDACTED]")
        self.assertEqual(red["sender"], "[ADDRESS]")
        self.assertEqual(red["data"]["label_pdf"], "[REDACTED_PDF]")
        self.assertEqual(red["data"]["tracking"], "123")

    def test_parse_shipping_address_us_and_ca(self):
        us = parse_shipping_address("Jane Doe\n2814 Starview Ave\nChicago, IL 60601\n312-555-0123", country="US")
        self.assertEqual((us["name"], us["city"], us["state"], us["postal_code"], us["phone"]),
                         ("Jane Doe", "Chicago", "IL", "60601", "3125550123"))

        ca = parse_shipping_address("Jane Doe\n123 King St W\nToronto, ON M5V 2T6\n416-555-0199", country="CA")
        self.assertEqual((ca["name"], ca["city"], ca["state"], ca["postal_code"], ca["phone"]),
                         ("Jane Doe", "Toronto", "ON", "M5V 2T6", "4165550199"))

    def test_customer_markup_pricing(self):
        # Priority gets $4 markup; everything else gets $3 markup.
        self.assertEqual(customer_price_cents("USPS Priority Manifested", 300), 700)
        self.assertEqual(customer_price_cents("USPS Priority Express", 900), 1300)
        self.assertEqual(customer_price_cents("Canada Post Canada XpressPost", 1200), 1500)
        self.assertEqual(customer_price_cents("UPS Ground", 800), 1100)
        self.assertEqual(customer_price_cents("FedEx Ground", 950), 1250)


if __name__ == "__main__":
    unittest.main()
