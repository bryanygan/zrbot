"""Tests for the shop: wallet storage, payment email matching and purchase flow."""

import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock

from utils import shop_db as sdb
from utils.otp_client import OTPError
from utils.payment_verifier import extract_amounts, is_authenticated, parse_email, primary_amount
from utils.shop_db import ShopDB
from utils.shop_utils import card_charge_cents, fmt, parse_money, payment_link, round_to
import base64
import subprocess

import dkim

from utils import payment_verifier


def _make_test_key():
    """A throwaway RSA key for DKIM-signing test emails (generated per run, never committed)."""
    pem = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, check=True).stdout
    der = subprocess.run(["openssl", "rsa", "-pubout", "-outform", "DER"], input=pem,
                         capture_output=True, check=True).stdout
    return pem, base64.b64encode(der)


TEST_DKIM_KEY, TEST_DKIM_PUB = _make_test_key()


def _fake_dns(name, timeout=5):
    if name.startswith(b"test._domainkey."):
        return b"v=DKIM1; k=rsa; p=" + TEST_DKIM_PUB
    return None


payment_verifier.DKIM_DNSFUNC = _fake_dns


def dkim_sign(raw: bytes, domain: str, headers: str = "from:to:subject:date") -> bytes:
    sig = dkim.sign(raw, b"test", domain.encode(), TEST_DKIM_KEY,
                    include_headers=[h.encode() for h in headers.split(":")])
    return sig + raw


def make_email(*, from_addr, subject, body, auth=None, extra_auth=None, html=False, date=None,
               to="owner@gmail.com", signed_headers="from:to:subject:date"):
    msg = EmailMessage()
    if auth is not None:
        msg["Authentication-Results"] = auth
    if extra_auth is not None:
        msg["Authentication-Results"] = extra_auth
    msg["From"] = from_addr
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{time.time_ns()}@test>"
    msg["Date"] = (date or datetime.now(timezone.utc)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    if html:
        msg.set_content("plain fallback")
        msg.add_alternative(body, subtype="html")
    else:
        msg.set_content(body)
    raw = msg.as_bytes()
    if signed_headers:
        raw = dkim_sign(raw, from_addr.rsplit("@", 1)[-1].rstrip(">"), signed_headers)
    return raw


def gmail_auth(domain):
    return (f"mx.google.com; dkim=pass header.i=@{domain} header.s=s1 header.b=abc123SI; "
            f"spf=pass (google.com: domain of x@{domain} designates 1.2.3.4) smtp.mailfrom=x@{domain}; "
            f"dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from={domain}")


class TestShopUtils(unittest.TestCase):
    def test_fmt_and_parse(self):
        self.assertEqual(fmt(150), "$1.50")
        self.assertEqual(fmt(-205), "-$2.05")
        self.assertEqual(parse_money("$12.5"), 1250)
        self.assertEqual(parse_money("7"), 700)
        self.assertEqual(parse_money("1,000.00"), 100000)
        self.assertEqual(parse_money("$1,000,000.25"), 100000025)
        for invalid in ("10,50", "1,00,000", ",5", "10,", "1,,000", "0,001", "$1,2345"):
            self.assertIsNone(parse_money(invalid))
        self.assertIsNone(parse_money("abc"))
        self.assertIsNone(parse_money("1.234"))
        self.assertIsNone(parse_money("-5"))

    def test_card_fee_leaves_requested_amount_after_stripe_fee(self):
        for amount in (100, 1000, 2000, 10000):
            charge = card_charge_cents(amount, 2.9, 30)
            stripe_fee = round(charge * 0.029) + 30
            self.assertGreaterEqual(charge - stripe_fee, amount)
            self.assertLessEqual(charge - stripe_fee - amount, 1)
        self.assertEqual(card_charge_cents(2000, 2.9, 30), 2091)

    def test_payment_links(self):
        self.assertEqual(payment_link("cashapp", "$bygan", 1000, "ZR-AAAAAA"), "https://cash.app/$bygan/10.00")
        self.assertIn("recipients=bghype", payment_link("venmo", "@bghype", 1000, "ZR-AAAAAA"))
        self.assertIn("note=ZR-AAAAAA", payment_link("venmo", "@bghype", 1000, "ZR-AAAAAA"))
        self.assertEqual(payment_link("paypal", "paypal.me/BGHype", 550, "x"), "https://paypal.me/BGHype/5.50USD")
        self.assertIsNone(payment_link("zelle", "priinplup@gmail.com", 550, "x"))

    def test_round_to(self):
        self.assertEqual(round_to(60, 25), 75)
        self.assertEqual(round_to(75, 25), 75)


class TestOTPResponseParsing(unittest.TestCase):
    def test_stock_shapes(self):
        from utils.otp_client import parse_stock
        expected = {"4": 86, "5": 49, "7": 0, "8": 31}
        shapes = [
            {"status": "success", "service": "cvs", "stock": {"4": 86, "5": 49, "7": 0, "8": 31}},  # documented
            {"stock": {"4": {"price": 0.2, "stock": 86, "bulk": None}, "5": {"price": 0.25, "stock": 49},
                       "7": {"price": 0.4, "stock": 0}, "8": {"price": 0.5, "stock": 31}}},
            {"stock": {"cvs4": {"In stock": "86"}, "cvs5": {"In stock": "49"}, "cvs7": {"In stock": "0"}, "cvs8": {"In stock": "31"}}},
            {"stock": {"cvs": {"4": 86, "5": 49, "7": 0, "8": 31}}},
            {"stock": [{"offer": 4, "count": 86}, {"offer": 5, "count": 49}, {"offer": 7, "count": 0}, {"offer": 8, "count": 31}]},
            {"stock": {"$4 off": 86, "$5 off": "49", "$7 off": None, "$8 off": 31.0}},
        ]
        for shape in shapes:
            with self.subTest(shape=shape):
                self.assertEqual(parse_stock(shape, "cvs"), expected)

    def test_unrecognised_stock_raises_clear_error(self):
        from utils.otp_client import parse_stock
        with self.assertRaises(ValueError):
            parse_stock({"stock": {"4": {"price": 0.2, "bulk": {"10": 0.18}, "foo": 3, "bar": 4}}}, "cvs")
        with self.assertRaises(ValueError):
            parse_stock({"status": "success"}, "cvs")

    def test_money_shapes(self):
        from utils.otp_client import parse_money_value
        self.assertEqual(parse_money_value(12.5, "balance"), 12.5)
        self.assertEqual(parse_money_value("$1,012.50", "balance"), 1012.5)
        self.assertEqual(parse_money_value({"balance": "3.20"}, "balance"), 3.2)


class TestOTPClientErrors(unittest.IsolatedAsyncioTestCase):
    async def test_bad_stock_format_becomes_otp_error(self):
        from utils.otp_client import OTPClient
        client = OTPClient("key")
        client._post = AsyncMock(return_value={"stock": {"4": {"weird": "x", "also": "y"}}})
        with self.assertRaises(OTPError) as ctx:
            await client.stock("cvs")
        self.assertIn("unexpected stock format", ctx.exception.message)
        client._post = AsyncMock(return_value={"stock": {"4": {"price": 0.2, "stock": 86}}})
        self.assertEqual(await client.stock("cvs"), {"4": 86})


class TestCvsDenominations(unittest.TestCase):
    def test_every_oh_my_otp_denomination_is_listed_and_priced_above_cost(self):
        from utils.shop_db import DEFAULT_SETTINGS
        offers = DEFAULT_SETTINGS["services"]["cvs"]["offers"]
        self.assertEqual(sorted((k for k in offers if k != "50%"), key=int), [str(d) for d in range(1, 21)])
        self.assertIn("50%", offers)
        for key, off in offers.items():
            self.assertGreater(off["price_cents"], off["cost_cents"], key)
        self.assertEqual((offers["11"]["cost_cents"], offers["12"]["cost_cents"], offers["50%"]["cost_cents"]), (75, 85, 1))

    def test_dated_stock(self):
        from utils.otp_client import parse_stock
        dates = {"2026-12-24": 5, "2026-12-28": 9}
        self.assertEqual(parse_stock({"stock": {"chevron": dates}}, "chevron"), dates)

    def test_amount_missing_from_stock_is_treated_as_sold_out(self):
        from commands.shop import Shop
        from unittest.mock import MagicMock
        svc = {"offers": {"1": {"label": "$1 off", "price_cents": 15, "enabled": True},
                          "21": {"label": "$21 off", "price_cents": 400, "enabled": True}}}
        text = Shop.catalog_text(MagicMock(), svc, {"1": 5}, hide_sold_out=True)
        self.assertIn("$1 off", text)
        self.assertNotIn("$21 off", text)


class TestShopDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))

    def tearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def test_settings_defaults_and_update(self):
        s = self.db.get_settings()
        self.assertEqual(s["services"]["cvs"]["offers"]["8"]["price_cents"], 110)
        self.db.update_settings(lambda st: st["services"]["cvs"]["offers"]["8"].__setitem__("price_cents", 175))
        s = self.db.get_settings()
        self.assertEqual(s["services"]["cvs"]["offers"]["8"]["price_cents"], 175)
        self.assertEqual(s["services"]["cvs"]["offers"]["4"]["price_cents"], 50)  # untouched

    def test_wallet_never_negative(self):
        self.assertEqual(self.db.adjust_balance(1, 500, "topup"), 500)
        self.assertIsNone(self.db.adjust_balance(1, -600, "purchase"))
        self.assertEqual(self.db.get_balance(1), 500)
        self.assertEqual(self.db.adjust_balance(1, -600, "x", clamp=True), 0)
        self.db.set_balance(1, 1234, actor_id=9)
        self.assertEqual(self.db.get_balance(1), 1234)
        self.assertEqual(sum(r["delta_cents"] for r in self.db.ledger_for(1, 50)), 1234)

    def test_order_charge_and_partial_refund(self):
        self.db.adjust_balance(1, 1000, "topup")
        self.assertIsNone(self.db.create_order_and_charge(1, "cvs", "8", 7, 150))  # $10.50 > $10
        self.assertEqual(self.db.orders_for_user(1), [])  # rolled back
        order = self.db.create_order_and_charge(1, "cvs", "8", 4, 150)
        self.assertEqual(self.db.get_balance(1), 400)
        new = self.db.finish_order(order["id"], status=sdb.ORDER_PARTIAL, delivered_qty=3, items=[{}, {}, {}],
                                   track_ids=["t"], cost_cents=150, refund_cents=150, error="stock")
        self.assertEqual(new, 550)
        refunded, bal = self.db.refund_order(order["id"], None, actor_id=9, note="x")
        self.assertEqual((refunded, bal), (450, 1000))
        self.assertEqual(self.db.refund_order(order["id"], None, actor_id=9, note="x"), (0, 1000))
        self.assertEqual(self.db.get_order(order["id"])["status"], sdb.ORDER_REFUNDED)

    def test_payment_completes_once(self):
        p = self.db.create_payment(1, "venmo", 1000, 1000, time.time() + 60)
        self.assertTrue(p["code"].startswith("ZR-"))
        self.assertEqual(self.db.complete_payment(p["id"], 1000, resolved_by=None), 1000)
        self.assertIsNone(self.db.complete_payment(p["id"], 1000, resolved_by=None))
        self.assertEqual(self.db.get_balance(1), 1000)

    def test_transition_and_active_payment(self):
        p = self.db.create_payment(1, "zelle", 500, 500, time.time() + 60, intent={"service": "cvs", "offer": "8", "qty": 2})
        self.assertEqual(self.db.active_payment_for_user(1)["id"], p["id"])
        self.assertEqual(self.db.get_payment(p["id"])["intent"]["qty"], 2)
        self.assertTrue(self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CHECKING, claimed_at=time.time()))
        self.assertFalse(self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CANCELLED))
        self.db.update_payment(p["id"], intent=None)
        self.assertIsNone(self.db.get_payment(p["id"])["intent"])

    def test_mark_email_once(self):
        self.assertTrue(self.db.mark_email("<a>", 1, "credited"))
        self.assertFalse(self.db.mark_email("<a>", 1, "credited"))
        self.assertTrue(self.db.email_processed("<a>"))


class TestEmailParsing(unittest.TestCase):
    def test_amounts(self):
        self.assertEqual(extract_amounts("paid you $1,234.5 and $3"), [123450, 300])
        self.assertEqual(primary_amount("John paid you $12.00", "balance $500.00"), 1200)
        self.assertEqual(primary_amount("You received money with Zelle", "Hi\nAmount: $25.00\nBalance $900"), 2500)

    def test_authentic_venmo_email_with_code(self):
        raw = make_email(from_addr="Venmo <venmo@venmo.com>", subject="John Smith paid you $10.00",
                         body="John Smith paid you $10.00\nzr k7q3pm\n", auth=gmail_auth("venmo.com"))
        em = parse_email(raw, "1")
        self.assertTrue(em.authentic)
        self.assertEqual(em.method, "venmo")
        self.assertEqual(em.amount_cents, 1000)
        self.assertEqual(em.find_code(["ZR-AAAAAA", "ZR-K7Q3PM"]), "ZR-K7Q3PM")

    def test_cashapp_html_email(self):
        raw = make_email(from_addr="Cash App <cash@square.com>", subject="Jane sent you $5 for ZR-ABCDEF",
                         body="<html><body><p>Jane sent you <b>$5.00</b></p><p>For ZR-ABCDEF</p></body></html>",
                         auth=gmail_auth("square.com"), html=True)
        em = parse_email(raw)
        self.assertTrue(em.authentic)
        self.assertEqual(em.method, "cashapp")
        self.assertEqual(em.amount_cents, 500)
        self.assertEqual(em.find_code(["ZR-ABCDEF"]), "ZR-ABCDEF")

    def test_wells_fargo_zelle_subdomain(self):
        raw = make_email(from_addr="Wells Fargo <alerts@notify.wellsfargo.com>", subject="You received money with Zelle",
                         body="Amount $25.00\nMemo ZR-QQQQQQ", auth=gmail_auth("notify.wellsfargo.com"))
        em = parse_email(raw)
        self.assertTrue(em.authentic)
        self.assertEqual(em.method, "zelle")
        self.assertEqual(em.amount_cents, 2500)

    def test_spoofed_emails_rejected(self):
        # Attacker-added header below Gmail's real (failing) one.
        raw = make_email(from_addr="service@paypal.com", subject="You've got money", body="You received $50.00 ZR-AAAAAA",
                         auth="mx.google.com; dkim=fail header.i=@evil.com; dmarc=fail header.from=paypal.com",
                         extra_auth=gmail_auth("paypal.com"))
        self.assertFalse(parse_email(raw).authentic)
        # No Authentication-Results at all.
        raw = make_email(from_addr="service@paypal.com", subject="You've got money", body="$50.00")
        self.assertFalse(parse_email(raw).authentic)
        # Lookalike domain.
        self.assertFalse(is_authenticated([gmail_auth("paypal.com.evil.com")], "paypal.com.evil.com"))
        # DKIM from an unrelated domain doesn't vouch for paypal.com.
        self.assertFalse(is_authenticated(["mx.google.com; dkim=pass header.i=@evil.com; dmarc=fail header.from=paypal.com"],
                                          "paypal.com"))


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name):
    """Load a sanitized fixture, replacing its placeholder DKIM signature with a real test one."""
    import re as _re
    with open(os.path.join(FIXTURES, name), "rb") as f:
        raw = f.read()
    raw = _re.sub(rb"^DKIM-Signature:.*?\r?\n(?![ \t])", b"", raw, flags=_re.S | _re.M)
    from_domain = parse_email(raw).from_domain
    return parse_email(dkim_sign(raw, from_domain, "from:to:subject:date:message-id"), name)


class TestRealProviderEmails(unittest.TestCase):
    """Sanitized copies of real Cash App / Venmo / Wells Fargo Zelle notifications."""

    CASES = [
        # file, method, amount, code that should be found (None = no code in the note)
        ("cashapp_received_code.eml", "cashapp", 8748, "ZR-K7Q3PM"),
        ("cashapp_received_no_code.eml", "cashapp", 1000, None),
        ("venmo_received_code.eml", "venmo", 700, "ZR-ABCD23"),
        ("zelle_wells_fargo_received_code.eml", "zelle", 1800, "ZR-QWER23"),
        ("zelle_capital_one_received_code.eml", "zelle", 2000, "ZR-CAP123"),
        ("paypal_received_code.eml", "paypal", 4500, "ZR-PAY234"),
    ]

    def test_real_emails(self):
        codes = ["ZR-K7Q3PM", "ZR-ABCD23", "ZR-QWER23", "ZR-CAP123", "ZR-PAY234", "ZR-ZZZZZZ"]
        for name, method, amount, code in self.CASES:
            with self.subTest(name):
                em = fixture(name)
                self.assertTrue(em.authentic, "Gmail authentication should pass")
                self.assertTrue(em.incoming)
                self.assertEqual(em.method, method)
                self.assertEqual(em.amount_cents, amount)
                self.assertEqual(em.find_code(codes), code)

    def test_outgoing_receipts_are_not_incoming(self):
        from utils.payment_verifier import is_incoming
        self.assertFalse(is_incoming("venmo", "You paid Sam Payer $7.00", "You paid Sam Payer $7.00 ZR-ABCD23"))
        self.assertFalse(is_incoming("zelle", "You sent money with Zelle", "You sent $18.00 to PAT PAYER"))
        self.assertFalse(is_incoming("cashapp", "Payment sent", "You sent $10 to Alex"))
        self.assertFalse(is_incoming("paypal", "You sent a payment", "You sent $5.00 USD to Alex"))

    def test_code_inside_a_url_is_ignored(self):
        raw = make_email(from_addr="venmo@venmo.com", subject="A paid you $3.00",
                         body="A paid you $3.00 https://venmo.com/story/ZRK7Q3PM123", auth=gmail_auth("venmo.com"))
        self.assertIsNone(parse_email(raw).find_code(["ZR-K7Q3PM"]))


class FakeIMAP:
    def __init__(self, messages):
        self.messages = messages  # uid -> raw bytes
        self.searches = []

    def noop(self):
        return "OK", [b""]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searches.append(args)
            return "OK", [" ".join(self.messages).encode()]
        if command == "FETCH":
            data = []
            for uid in args[0].split(","):
                data.append((f"1 (UID {uid} BODY[] {{100}}".encode(), self.messages[uid]))
                data.append(b")")
            return "OK", data
        raise AssertionError(command)


class TestGmailWatcher(unittest.TestCase):
    def test_fetch_new_parses_and_dedupes(self):
        from utils.payment_verifier import GmailWatcher
        raw = make_email(from_addr="venmo@venmo.com", subject="A paid you $3.00", body="ZR-ABCDEF", auth=gmail_auth("venmo.com"))
        w = GmailWatcher("me@gmail.com", "abcd efgh ijkl mnop")
        self.assertEqual(w.app_password, "abcdefghijklmnop")
        w._imap = FakeIMAP({"7": raw, "8": raw})
        since = datetime.now(timezone.utc)
        got = w.fetch_new(since)
        self.assertEqual([e.uid for e in got], ["7", "8"])
        self.assertTrue(all(e.authentic and e.amount_cents == 300 for e in got))
        criteria = w._imap.searches[0]
        self.assertEqual(criteria[0], "SINCE")
        self.assertIn('"venmo.com"', criteria)
        self.assertEqual(w.fetch_new(since), [])  # already seen

    def test_failed_login_logs_out_half_open_connection(self):
        import imaplib
        from unittest.mock import patch
        from utils.payment_verifier import GmailWatcher
        conn = MagicMock()
        conn.login.side_effect = imaplib.IMAP4.error("[ALERT] Too many simultaneous connections. (Failure)")
        w = GmailWatcher("me@gmail.com", "pw")
        with patch("utils.payment_verifier.imaplib.IMAP4_SSL", return_value=conn) as ctor:
            with self.assertRaises(imaplib.IMAP4.error):
                w.fetch_new(datetime.now(timezone.utc))
        conn.logout.assert_called()
        self.assertEqual(ctor.call_count, 1)   # no instant retry against the connection limit
        self.assertIsNone(w._imap)

    def test_check_login_reuses_healthy_connection(self):
        from unittest.mock import patch
        from utils.payment_verifier import GmailWatcher
        w = GmailWatcher("me@gmail.com", "pw")
        existing = MagicMock()
        w._imap = existing
        with patch("utils.payment_verifier.imaplib.IMAP4_SSL") as ctor:
            w.check_login()
        ctor.assert_not_called()
        existing.noop.assert_called_once()
        w.close()
        existing.logout.assert_called_once()
        self.assertIsNone(w._imap)

    def test_reconnect_logs_out_previous_connection(self):
        from unittest.mock import patch
        from utils.payment_verifier import GmailWatcher
        w = GmailWatcher("me@gmail.com", "pw")
        old = MagicMock()
        w._imap = old
        new = MagicMock()
        new.select.return_value = ("OK", [b"1"])
        new.response.return_value = ("OK", [b"1"])
        with patch("utils.payment_verifier.imaplib.IMAP4_SSL", return_value=new):
            w._connect()
        old.logout.assert_called_once()
        self.assertIs(w._imap, new)

    def test_connection_limit_detection(self):
        from utils.payment_verifier import is_connection_limit
        self.assertTrue(is_connection_limit("[ALERT] Too many simultaneous connections. (Failure)"))
        self.assertFalse(is_connection_limit("[AUTHENTICATIONFAILED] Invalid credentials"))


class FakeUser:
    def __init__(self, uid):
        self.id = uid
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    def __str__(self):
        return f"user{self.id}"


class TestShopFlows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from commands.shop import Shop
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.shop = Shop(MagicMock(), db=self.db)
        self.shop.recipients = {"owner@gmail.com", "owner@example.com"}
        self.shop.otp = MagicMock()
        self.shop.otp.configured = True
        self.shop.otp.stock = AsyncMock(return_value={"4": 86, "5": 49, "7": 0, "8": 31, "11": 0, "12": 0})
        self.shop.otp.balance = AsyncMock(return_value=50.0)
        self.purchase_calls = []

        async def purchase(service, offer, qty, key):
            self.purchase_calls.append((service, offer, qty, key))
            return {"status": "success", "cost": 0.5 * qty, "price_each": 0.5, "balance": 40.0, "track_id": f"T{len(self.purchase_calls)}",
                    "accounts": [{"deal": int(offer), "expiration": "2026-12-31", "barcode_url": "https://x/b.png",
                                  "extraCareNumber": "123"} for _ in range(qty)]}
        self.shop.otp.purchase = purchase
        self.shop.dm = AsyncMock(return_value=None)
        self.shop.alert_owner = AsyncMock()
        self.shop.log = AsyncMock()
        self.shop.refresh_dashboard_soon = AsyncMock()
        self.user = FakeUser(42)

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_purchase_success_charges_and_delivers(self):
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.purchase(self.user, "cvs", "8", 3)
        self.assertTrue(out.ok, out.message)
        self.assertEqual(self.db.get_balance(42), 1000 - 3 * 110)   # $8 off is $1.10
        self.assertEqual(out.order["delivered_qty"], 3)
        self.assertEqual(out.order["cost_cents"], 150)
        self.assertEqual(await self.shop.deliver(self.user, out.order), "dm")
        self.assertEqual(len(self.user.sent[0]["embeds"]), 4)  # header + 3 coupons

    def _inbox(self, address):
        w = MagicMock()
        w.configured = True
        w.address = address
        w.fetch_new.return_value = []
        return w

    async def test_gmail_connection_limit_alerts_only_if_it_persists(self):
        import imaplib
        from commands import shop as shop_mod
        self.db.create_payment(42, "venmo", 1000, 1000, time.time() + 600)
        self.shop.gmail = self._inbox("owner@gmail.com")
        self.shop.gmail.fetch_new.side_effect = imaplib.IMAP4.error("[ALERT] Too many simultaneous connections. (Failure)")
        await self.shop._check_emails()
        self.shop.alert_owner.assert_not_called()          # brief: likely a deploy's old connection
        self.shop.gmail_failing_since_by["owner@gmail.com"] -= shop_mod.GMAIL_LIMIT_ALERT_AFTER_SECONDS + 1
        await self.shop._check_emails()
        self.shop.alert_owner.assert_called_once()         # still failing: tell the owner
        self.shop.gmail.fetch_new.side_effect = None
        await self.shop._check_emails()
        self.assertEqual(self.shop.gmail_failing_since_by, {})
        self.assertIsNone(self.shop.gmail_error)

    async def test_zelle_inbox_is_polled_and_its_emails_credit(self):
        p = self.db.create_payment(42, "zelle", 2117, 2117, time.time() + 600)
        raw = make_email(from_addr="alerts@notify.wellsfargo.com", subject="You received money with Zelle",
                         body=f"SAM PAYER sent you $21.17\nMemo: {p['code']}", auth=gmail_auth("notify.wellsfargo.com"),
                         to="zelle@gmail.com")
        self.shop.gmail = self._inbox("owner@gmail.com")
        self.shop.zelle_gmail = self._inbox("zelle@gmail.com")
        self.shop.zelle_gmail.fetch_new.return_value = [parse_email(raw)]
        self.shop.recipients.add("zelle@gmail.com")
        await self.shop._check_emails()
        self.shop.gmail.fetch_new.assert_called_once()
        self.shop.zelle_gmail.fetch_new.assert_called_once()
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        self.assertEqual(self.db.get_balance(42), 2117)

    async def test_one_inbox_failing_does_not_block_the_other(self):
        import imaplib
        p = self.db.create_payment(42, "venmo", 1000, 1000, time.time() + 600)
        self.shop.gmail = self._inbox("owner@gmail.com")
        self.shop.gmail.fetch_new.return_value = [self._email(p["code"], "$10.00")]
        self.shop.zelle_gmail = self._inbox("zelle@gmail.com")
        self.shop.zelle_gmail.fetch_new.side_effect = imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        await self.shop._check_emails()
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        self.shop.alert_owner.assert_called_once()
        self.assertIn("zelle@gmail.com", self.shop.alert_owner.call_args.args[1])
        self.assertIn("zelle@gmail.com", self.shop.gmail_error)
        self.assertNotIn("owner@gmail.com", self.shop.gmail_errors)

    def test_zelle_inbox_same_account_is_not_polled_twice(self):
        self.shop.gmail = self._inbox("owner@gmail.com")
        self.shop.zelle_gmail = self._inbox("OWNER@gmail.com")
        self.assertEqual(self.shop.inboxes, [self.shop.gmail])
        self.shop.zelle_gmail.configured = False
        self.shop.zelle_gmail.address = "zelle@gmail.com"
        self.assertEqual(self.shop.inboxes, [self.shop.gmail])

    async def test_zelle_inbox_defaults_to_zelle_handle(self):
        from unittest.mock import patch
        from commands import shop as shop_mod
        with patch.object(shop_mod, "ZELLE_GMAIL_APP_PASSWORD", "pw"), patch.object(shop_mod, "ZELLE_GMAIL_ADDRESS", ""):
            s = shop_mod.Shop(MagicMock(), db=self.db)
        handle = self.db.get_settings()["payment_methods"]["zelle"]["handle"].lower()
        self.assertEqual(s.zelle_gmail.address, handle)
        self.assertTrue(s.zelle_gmail.configured)
        self.assertIn(handle, s.recipients)       # its emails can auto-credit
        with patch.object(shop_mod, "ZELLE_GMAIL_APP_PASSWORD", ""):
            s2 = shop_mod.Shop(MagicMock(), db=self.db)
        self.assertFalse(s2.zelle_gmail.configured)
        self.assertNotIn(handle, s2.recipients)

    async def test_insufficient_funds_reports_shortfall(self):
        self.db.adjust_balance(42, 100, "topup")
        out = await self.shop.purchase(self.user, "cvs", "8", 2)
        self.assertTrue(out.insufficient)
        self.assertEqual(out.shortfall_cents, 2 * 110 - 100)
        self.assertEqual(self.purchase_calls, [])

    async def test_out_of_stock_does_not_charge(self):
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.purchase(self.user, "cvs", "7", 1)
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_low_provider_balance_blocks_and_alerts(self):
        self.db.adjust_balance(42, 10000, "topup")
        self.shop.otp.balance = AsyncMock(return_value=1.0)
        out = await self.shop.purchase(self.user, "cvs", "8", 10)  # needs ~$5 of provider balance
        self.assertFalse(out.ok)
        self.assertIn("staff", out.message)
        self.assertEqual(self.db.get_balance(42), 10000)
        self.shop.alert_owner.assert_awaited()
        self.assertEqual(self.purchase_calls, [])

    async def test_large_order_is_chunked_with_unique_idempotency_keys(self):
        self.db.adjust_balance(42, 10000, "topup")
        out = await self.shop.purchase(self.user, "cvs", "4", 45)
        self.assertTrue(out.ok)
        self.assertEqual([c[2] for c in self.purchase_calls], [20, 20, 5])
        self.assertEqual(len({c[3] for c in self.purchase_calls}), 3)

    async def test_supplier_failure_midway_refunds_undelivered(self):
        self.db.adjust_balance(42, 10000, "topup")
        original = self.shop.otp.purchase
        calls = {"n": 0}

        async def flaky(service, offer, qty, key):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OTPError(409, "Not enough stock")
            return await original(service, offer, qty, key)
        self.shop.otp.purchase = flaky
        out = await self.shop.purchase(self.user, "cvs", "4", 30)
        self.assertTrue(out.ok)
        self.assertEqual(out.order["delivered_qty"], 20)
        self.assertEqual(out.order["status"], sdb.ORDER_PARTIAL)
        self.assertEqual(self.db.get_balance(42), 10000 - 20 * 50)

    async def test_total_failure_refunds_everything(self):
        self.db.adjust_balance(42, 1000, "topup")

        async def broken(*a):
            raise OTPError(402, "Not enough balance")
        self.shop.otp.purchase = broken
        out = await self.shop.purchase(self.user, "cvs", "8", 2)
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)

    def _email(self, code, amount, domain="venmo.com", sender="venmo@venmo.com", authentic=True):
        return parse_email(make_email(from_addr=sender, subject=f"Someone paid you {amount}",
                                      body=f"Note: {code}", auth=gmail_auth(domain) if authentic else None))

    async def test_matching_email_credits_wallet(self):
        p = self.db.create_payment(42, "venmo", 1000, 1000, time.time() + 600)
        await self.shop._handle_email(self._email(p["code"], "$10.00"), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 1000)
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        # Same email again does nothing.
        await self.shop._handle_email(self._email(p["code"], "$10.00"), {p["code"]: self.db.get_payment(p["id"])})
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_real_cashapp_email_credits_matching_payment(self):
        p = self.db.create_payment(42, "cashapp", 8748, 8748, time.time() + 600)
        self.db.update_payment(p["id"], code="ZR-K7Q3PM")
        p = self.db.get_payment(p["id"])
        await self.shop._handle_email(fixture("cashapp_received_code.eml"), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 8748)

    async def test_outgoing_receipt_never_credits(self):
        p = self.db.create_payment(42, "venmo", 700, 700, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="You paid Sam Payer $7.00",
                         body=f"You paid Sam Payer $7.00 {p['code']}", auth=gmail_auth("venmo.com"))
        await self.shop._handle_email(parse_email(raw), {p["code"]: p})
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.AWAITING)
        self.assertEqual(self.db.get_balance(42), 0)

    async def test_short_payment_goes_to_review(self):
        p = self.db.create_payment(42, "venmo", 1000, 1000, time.time() + 600)
        await self.shop._handle_email(self._email(p["code"], "$5.00"), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 0)
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.REVIEW)
        self.assertIn("mismatch", self.db.get_payment(p["id"])["review_reason"])

    async def test_spoofed_email_ignored(self):
        p = self.db.create_payment(42, "venmo", 1000, 1000, time.time() + 600)
        await self.shop._handle_email(self._email(p["code"], "$10.00", authentic=False), {p["code"]: p})
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.AWAITING)

    async def test_late_email_for_expired_request_goes_to_review(self):
        p = self.db.create_payment(42, "venmo", 1000, 1000, time.time() - 10)
        self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.EXPIRED, resolved_at=time.time())
        await self.shop._handle_email(self._email(p["code"], "$10.00"), {p["code"]: self.db.get_payment(p["id"])})
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.REVIEW)
        self.assertEqual(self.db.get_balance(42), 0)

    async def test_timeouts(self):
        s_verify = self.db.get_settings()["verify_timeout_minutes"] * 60
        unclaimed = self.db.create_payment(42, "zelle", 500, 500, time.time() - 1)
        claimed = self.db.create_payment(43, "zelle", 500, 500, time.time() + 600)
        self.db.transition_payment(claimed["id"], [sdb.AWAITING], sdb.CHECKING, claimed_at=time.time() - s_verify - 5)
        await self.shop._check_timeouts()
        self.assertEqual(self.db.get_payment(unclaimed["id"])["status"], sdb.EXPIRED)
        self.assertEqual(self.db.get_payment(claimed["id"])["status"], sdb.REVIEW)

    async def test_owner_custom_credit_and_deny(self):
        p = self.db.create_payment(42, "paypal", 2000, 2000, time.time() + 600)
        self.assertTrue(await self.shop.complete_payment(p, 1500, resolved_by=1, note="short"))
        self.assertEqual(self.db.get_balance(42), 1500)
        self.assertFalse(await self.shop.complete_payment(p, 1500, resolved_by=1))
        q = self.db.create_payment(42, "paypal", 2000, 2000, time.time() + 600)
        self.assertTrue(await self.shop.deny_payment(q, 1, "no payment"))
        self.assertEqual(self.db.get_payment(q["id"])["status"], sdb.DENIED)
        self.assertEqual(self.db.get_balance(42), 1500)


class TestCommandSchemas(unittest.TestCase):
    def test_all_commands_serialize(self):
        os.environ.setdefault("DATA_PATH", tempfile.mkdtemp())
        import bot
        names = set()
        for cmd in bot.bot.tree.get_commands():
            cmd.to_dict(bot.bot.tree)
            names.add(cmd.name)
        self.assertFalse(names.intersection({"backfill", "checkvouches", "setvouches", "clearvouches",
                                             "leaderboard", "track", "trackinglist", "trackdata", "cardpool"}))
        self.assertFalse(hasattr(bot.bot, "tracking_monitor"))
        for expected in ("Convert Address to CSV", "qc", "payments", "prinpayments", "wallet", "shopadmin", "balance", "setbalance", "addbalance", "refund", "orders", "stock", "payment"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()


class TestPrinPayments(unittest.IsolatedAsyncioTestCase):
    async def test_buttons_and_copy(self):
        from commands.prinpayments import CopyableView, PrinPaymentsView, method_embed
        view = PrinPaymentsView()
        view.to_components()
        self.assertEqual([b.label for b in view.children], ["Zelle", "Venmo", "PayPal", "CashApp", "Crypto"])
        self.assertTrue(all(b.custom_id.startswith("prinpay:") for b in view.children))
        self.assertEqual([b.emoji.id for b in view.children],
                         [1576511919714476053, 1576511914081788085, 1576511917269323927, 1576511918498250784, 1576511915885076571])
        self.assertIn("@BGHype", method_embed("venmo").fields[0].value)
        interaction = MagicMock()
        interaction.response.send_message = AsyncMock()
        await view.children[3].callback(interaction)
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertIn("$bygan", kwargs["embed"].fields[0].value)
        self.assertTrue(kwargs["ephemeral"])
        copy = CopyableView("cashapp")
        await copy.children[0].callback(interaction)
        self.assertEqual(interaction.response.send_message.await_args.args[0], "$bygan")


class TestWalletExploits(TestShopFlows):
    """Attacks a customer could try to get wallet credit without really paying."""

    async def _assert_not_credited(self, raw, p):
        await self.shop._handle_email(parse_email(raw), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 0)
        self.assertNotEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)

    async def test_venmo_payment_request_with_code_and_fake_wording(self):
        # A Venmo *request* to the owner (no money moves) with "paid you" + code in the note.
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Mallory requests $50.00",
                         body=f"Mallory requests $50.00\nNote: paid you {p['code']}", auth=gmail_auth("venmo.com"))
        await self._assert_not_credited(raw, p)

    async def test_paypal_invoice_with_code_never_auto_credits(self):
        p = self.db.create_payment(42, "paypal", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="service@paypal.com", subject="Mallory sent you an invoice for $50.00 USD",
                         body=f"You received an invoice. Note: {p['code']}", auth=gmail_auth("paypal.com"))
        await self._assert_not_credited(raw, p)
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.REVIEW)

    async def test_note_with_bigger_amount_does_not_auto_credit(self):
        # Pays $1 but writes "received $50.00" in the note. Every $ amount must agree.
        p = self.db.create_payment(42, "zelle", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="alerts@notify.wellsfargo.com", subject="You received money with Zelle",
                         body=f"MALLORY sent you $1.00\nMemo: received $50.00 {p['code']}",
                         auth=gmail_auth("notify.wellsfargo.com"))
        await self._assert_not_credited(raw, p)

    async def test_zelle_name_injection(self):
        p = self.db.create_payment(42, "zelle", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="alerts@notify.wellsfargo.com", subject="You received money with Zelle",
                         body=f"X sent you $50.00 sent you $1.00\nMemo: {p['code']}",
                         auth=gmail_auth("notify.wellsfargo.com"))
        await self._assert_not_credited(raw, p)

    async def test_cashapp_request_or_other_square_mail(self):
        p = self.db.create_payment(42, "cashapp", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="cash@square.com", subject="Mallory requested $50.00",
                         body=f"You were sent $50.00 by Mallory. For {p['code']}", auth=gmail_auth("square.com"))
        await self._assert_not_credited(raw, p)
        q = self.db.create_payment(43, "cashapp", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="invoicing@messaging.squareup.com", subject="Payment received",
                         body=f"You were sent $50.00 by Mallory. {q['code']}", auth=gmail_auth("messaging.squareup.com"))
        await self.shop._handle_email(parse_email(raw), {q["code"]: q})
        self.assertEqual(self.db.get_balance(43), 0)

    async def test_real_fixtures_still_auto_verify(self):
        for name, amount in [("cashapp_received_code.eml", 8748), ("venmo_received_code.eml", 700),
                             ("zelle_wells_fargo_received_code.eml", 1800),
                             ("zelle_capital_one_received_code.eml", 2000),
                             ("paypal_received_code.eml", 4500)]:
            with self.subTest(name):
                self.assertEqual(fixture(name).verified_amount_cents, amount)

    async def test_admin_refund_then_supplier_failure_never_over_refunds(self):
        self.db.adjust_balance(42, 1000, "topup")
        order = self.db.create_order_and_charge(42, "cvs", "8", 2, 150)
        self.db.refund_order(order["id"], None, actor_id=1, note="staff")
        self.db.finish_order(order["id"], status=sdb.ORDER_FAILED, delivered_qty=0, items=[], track_ids=[],
                             cost_cents=0, refund_cents=300, error="x")
        self.assertEqual(self.db.get_balance(42), 1000)

    async def test_price_change_between_confirm_and_buy(self):
        self.db.adjust_balance(42, 1000, "topup")
        out = await self.shop.purchase(self.user, "cvs", "8", 1, expected_unit_cents=100)
        self.assertFalse(out.ok)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.assertEqual(self.purchase_calls, [])

    async def test_card_cancel_after_paying_still_credits(self):
        self.shop.stripe = MagicMock()
        self.shop.stripe.configured = True
        self.shop.stripe.expire_checkout = AsyncMock()
        p = self.db.create_payment(42, "card", 1000, 1060, time.time() + 600)
        self.db.update_payment(p["id"], stripe_session_id="cs_1")
        self.shop.stripe.get_checkout = AsyncMock(return_value={
            "id": "cs_1", "payment_status": "paid", "client_reference_id": p["code"],
            "currency": "usd", "amount_total": 1060, "status": "complete"})
        inter = MagicMock()
        inter.user.id = 42
        inter.response.defer = AsyncMock()
        inter.edit_original_response = AsyncMock()
        await self.shop.on_cancel(inter, p["id"])
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        self.assertEqual(self.db.get_balance(42), 1000)
        self.shop.stripe.expire_checkout.assert_not_awaited()

    async def test_late_stripe_payment_on_cancelled_request_is_credited(self):
        self.shop.stripe = MagicMock()
        self.shop.stripe.configured = True
        p = self.db.create_payment(42, "card", 1000, 1060, time.time() + 600)
        self.db.update_payment(p["id"], stripe_session_id="cs_2")
        self.shop.stripe.get_checkout = AsyncMock(return_value={
            "id": "cs_2", "payment_status": "paid", "client_reference_id": p["code"],
            "currency": "usd", "amount_total": 1060, "status": "complete"})
        self.db.transition_payment(p["id"], [sdb.AWAITING], sdb.CANCELLED, resolved_at=time.time())
        await self.shop._check_stripe()
        self.assertEqual(self.db.get_balance(42), 1000)

    def test_top_level_service_stock_shape(self):
        from utils.otp_client import parse_stock
        self.assertEqual(parse_stock({"cvs": {"4": {"price": 0.2, "stock": 3}}}, "cvs"), {"4": 3})

    async def test_card_minimum_enforced(self):
        self.shop.stripe = MagicMock()
        self.shop.stripe.configured = True
        self.shop.stripe.create_checkout = AsyncMock()
        inter = MagicMock()
        inter.user.id = 42
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.send_message = AsyncMock()
        await self.shop.create_topup(inter, 400, "card", None)
        self.shop.stripe.create_checkout.assert_not_awaited()
        self.assertIn("$5.00", inter.response.send_message.call_args.args[0])
        self.assertIsNone(self.db.active_payment_for_user(42))

    async def test_dashboard_hides_sold_out_offers(self):
        embed = await self.shop.dashboard_embed()
        cvs = next(f.value for f in embed.fields if "CVS" in f.name)
        self.assertIn("$4 off", cvs)
        self.assertIn("$8 off", cvs)
        for gone in ("$7 off", "$11 off", "$12 off", "sold out"):
            self.assertNotIn(gone, cvs)
        self.shop.otp.stock = AsyncMock(return_value={k: 0 for k in ("4", "5", "7", "8", "11", "12")})
        self.shop._stock.clear()
        embed = await self.shop.dashboard_embed()
        self.assertIn("Sold out right now", next(f.value for f in embed.fields if "CVS" in f.name))


def fake_interaction(user_id):
    inter = MagicMock()
    inter.user.id = user_id
    inter.guild_id = 1
    inter.channel_id = 2
    inter.response.is_done = MagicMock(return_value=False)
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.followup.send = AsyncMock()
    return inter


class TestPrinPaymentRequests(TestShopFlows):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        import commands.shop as shop_mod
        self._old_shop = shop_mod._shop
        shop_mod._shop = self.shop
        self.shop.update_request_message = AsyncMock()
        self.req = self.db.create_request(42, 2500, 1, "hoodie")

    async def asyncTearDown(self):
        import commands.shop as shop_mod
        shop_mod._shop = self._old_shop
        await super().asyncTearDown()

    async def _start(self, method, user_id=42):
        from commands.prinpayments import start_payment
        inter = fake_interaction(user_id)
        await start_payment(inter, self.req["id"], method)
        return inter

    def _active(self):
        return [p for p in self.db.payments_for_request(self.req["id"]) if p["status"] in sdb.ACTIVE_PAYMENT_STATUSES]

    async def test_email_payment_marks_request_paid_without_wallet_credit(self):
        await self._start("venmo")
        p = self._active()[0]
        self.assertEqual((p["kind"], p["handle"], p["charge_cents"]), (sdb.KIND_DIRECT, "@BGHype", 2500))
        await self.shop._handle_email(self._email(p["code"], "$25.00"), {p["code"]: p})
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        self.assertEqual(self.db.get_balance(42), 0)
        req = self.db.get_request(self.req["id"])
        self.assertEqual((req["status"], req["paid_payment_id"]), (sdb.REQ_PAID, p["id"]))
        self.shop.update_request_message.assert_awaited()
        self.assertEqual(self.db.stats_since(0)["topups"], {})
        self.assertEqual(self.db.stats_since(0)["direct"]["received"], 2500)

    async def test_only_the_customer_can_pay(self):
        inter = await self._start("venmo", user_id=99)
        self.assertEqual(self._active(), [])
        self.assertIn("Only", inter.response.send_message.call_args.args[0])

    async def test_switching_method_retires_old_code_but_checking_is_kept(self):
        await self._start("venmo")
        first = self._active()[0]
        await self._start("cashapp")
        self.assertEqual(self.db.get_payment(first["id"])["status"], sdb.CANCELLED)
        second = self._active()[0]
        self.assertEqual(second["method"], "cashapp")
        self.db.transition_payment(second["id"], [sdb.AWAITING], sdb.CHECKING, claimed_at=time.time())
        await self._start("venmo")  # already said they paid: no new code
        self.assertEqual([p["id"] for p in self._active()], [second["id"]])

    async def test_direct_payment_does_not_block_shop_top_up(self):
        await self._start("zelle")
        self.assertIsNone(self.db.active_payment_for_user(42))
        self.assertIsNotNone(self.db.active_payment_for_user(42, sdb.KIND_DIRECT))

    async def test_closed_request_rejects_payment(self):
        self.db.resolve_request(self.req["id"], sdb.REQ_CANCELLED)
        await self._start("venmo")
        self.assertEqual(self._active(), [])

    async def test_staff_approval_after_request_paid_alerts_owner(self):
        await self._start("venmo")
        p = self._active()[0]
        self.assertTrue(await self.shop.complete_payment(p, 2500, resolved_by=1))
        self.db.update_payment(p["id"], status=sdb.CANCELLED)  # pretend a second code
        q = self.db.create_payment(42, "cashapp", 2500, 2500, time.time() + 600, kind=sdb.KIND_DIRECT,
                                   request_id=self.req["id"])
        self.shop.alert_owner.reset_mock()
        self.assertTrue(await self.shop.complete_payment(q, 2500, resolved_by=1))
        self.shop.alert_owner.assert_awaited()
        self.assertEqual(self.db.get_balance(42), 0)

    async def test_card_needs_minimum(self):
        small = self.db.create_request(42, 300, 1)
        from commands.prinpayments import start_payment
        self.shop.stripe = MagicMock()
        self.shop.stripe.configured = True
        self.shop.stripe.create_checkout = AsyncMock()
        await start_payment(fake_interaction(42), small["id"], "card")
        self.shop.stripe.create_checkout.assert_not_awaited()

    async def test_embeds_and_views_render(self):
        from commands.prinpayments import request_embed, request_view
        self.assertIn("$25.00", request_embed(self.req).title)
        self.assertGreaterEqual(len(request_view(self.req).children), 6)
        await self._start("paypal")
        p = self._active()[0]
        e = self.shop.payment_embed(p)
        self.assertTrue(e.title.startswith("\U0001f4b0 Pay $25.00"))
        self.assertIn("Friends & Family", " ".join(f.value for f in e.fields))


class TestMigration(unittest.TestCase):
    def test_old_payments_table_gets_new_columns(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "shop.db")
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL UNIQUE, "
                        "user_id INTEGER NOT NULL, method TEXT NOT NULL, amount_cents INTEGER NOT NULL, "
                        "charge_cents INTEGER NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, "
                        "expires_at REAL NOT NULL, claimed_at REAL, resolved_at REAL, credited_cents INTEGER, "
                        "resolved_by INTEGER, resolution_note TEXT, review_reason TEXT, stripe_session_id TEXT, "
                        "stripe_url TEXT, email_message_id TEXT, email_summary TEXT, owner_message_id INTEGER, "
                        "owner_channel_id INTEGER, intent TEXT)")
            con.execute("INSERT INTO payments(code, user_id, method, amount_cents, charge_cents, status, created_at, expires_at) "
                        "VALUES('ZR-AAAAAA', 1, 'venmo', 500, 500, 'awaiting', 0, 0)")
            con.commit(); con.close()
            db = ShopDB(path)
            self.assertEqual(db.get_payment_by_code("ZR-AAAAAA")["kind"], sdb.KIND_WALLET)
            self.assertIsNotNone(db.active_payment_for_user(1))
            db._conn.close()


class TestCapitalOneZelle(TestPrinPaymentRequests):
    async def test_capital_one_zelle_pays_request(self):
        await self._start("zelle")
        p = self._active()[0]
        self.db.update_payment(p["id"], code="ZR-CAP123", amount_cents=2000, charge_cents=2000)
        p = self.db.get_payment(p["id"])
        await self.shop._handle_email(fixture("zelle_capital_one_received_code.eml"), {p["code"]: p})
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)
        self.assertEqual(self.db.get_request(self.req["id"])["status"], sdb.REQ_PAID)

    async def test_capital_one_request_or_note_amount_needs_review(self):
        p = self.db.create_payment(42, "zelle", 5000, 5000, time.time() + 600)
        auth = ("mx.google.com; dkim=pass header.i=@notification.capitalone.com header.s=s header.b=x; "
                "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=notification.capitalone.com")
        raw = make_email(from_addr="capitalone@notification.capitalone.com", subject="MALLORY requested money with Zelle",
                         body=f"MALLORY has just sent you money with Zelle in the amount of $50.00. {p['code']}", auth=auth)
        await self._assert_not_credited(raw, p)
        raw = make_email(from_addr="capitalone@notification.capitalone.com",
                         subject="Good news: Someone sent you money with Zelle",
                         body=f"M has just sent you money with Zelle in the amount of $1.00.\n"
                              f"Here's the message from M: $50.00 {p['code']}", auth=auth)
        await self._assert_not_credited(raw, p)

    async def _assert_not_credited(self, raw, p):
        await self.shop._handle_email(parse_email(raw), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 0)
        self.assertNotEqual(self.db.get_payment(p["id"])["status"], sdb.COMPLETED)

    async def test_no_max_on_request_amount(self):
        self.assertEqual(parse_money("25000"), 2500000)


class TestPayPal(TestWalletExploits):
    def _paypal(self, subject, body):
        return make_email(from_addr="service@paypal.com", subject=subject, body=body, auth=gmail_auth("paypal.com"))

    async def test_paypal_payment_auto_credits(self):
        p = self.db.create_payment(42, "paypal", 4500, 4500, time.time() + 600)
        self.db.update_payment(p["id"], code="ZR-PAY234")
        p = self.db.get_payment(p["id"])
        await self.shop._handle_email(fixture("paypal_received_code.eml"), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 4500)

    async def test_echeck_goes_to_review(self):
        p = self.db.create_payment(42, "paypal", 4000, 4000, time.time() + 600)
        self.db.update_payment(p["id"], code="ZR-PAY234")
        p = self.db.get_payment(p["id"])
        em = fixture("paypal_echeck.eml")
        self.assertTrue(em.authentic)
        await self.shop._handle_email(em, {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 0)
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.REVIEW)

    async def test_paypal_invoice_request_and_fee_do_not_auto_credit(self):
        for subject, body in [
            ("Mallory sent you an invoice for $50.00 USD", "Mallory sent you $50.00 USD {code}"),
            ("Mallory requested $50.00 USD", "Mallory sent you $50.00 USD {code}"),
            ("Mallory sent you a money request for $50.00 USD", "{code}"),
            ("Mallory sent you $50.00 USD", "Amount $50.00 USD Fee -$1.75 USD {code}"),  # goods & services
            ("Mallory sent you $50.00 USD", "Note: $50.00 paid you {code} but really $1.00"),
        ]:
            with self.subTest(subject):
                p = self.db.create_payment(42, "paypal", 5000, 5000, time.time() + 600)
                await self._assert_not_credited(self._paypal(subject, body.format(code=p["code"])), p)
                self.db.update_payment(p["id"], status=sdb.CANCELLED)

    async def test_paypal_code_must_be_in_the_note(self):
        """Layout of a real PayPal "sent you" email: the code counts only inside "Note from <payer>"."""
        tx = "Transaction date December 18, 2026 Transaction ID 4JJ0TEST0000000D"
        p = self.db.create_payment(42, "paypal", 100, 100, time.time() + 600)
        ok = self._paypal("Sam Payer sent you $1.00 USD",
                          f"Sam Payer sent you $1.00 USD Amount $1.00 USD Note from Sam Payer {p['code']} {tx}")
        await self.shop._handle_email(parse_email(ok), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 100)
        # Code outside the note (e.g. stuffed into the payer's display name / elsewhere): review, never auto-credit.
        q = self.db.create_payment(43, "paypal", 100, 100, time.time() + 600)
        outside = self._paypal("Sam Payer sent you $1.00 USD",
                               f"Sam Payer sent you $1.00 USD {q['code']} Amount $1.00 USD Note from Sam Payer thanks {tx}")
        await self.shop._handle_email(parse_email(outside), {q["code"]: q})
        self.assertEqual(self.db.get_balance(43), 0)
        self.assertEqual(self.db.get_payment(q["id"])["status"], sdb.REVIEW)
        r = self.db.create_payment(44, "paypal", 100, 100, time.time() + 600)
        no_note = self._paypal("Sam Payer sent you $1.00 USD", f"Sam Payer sent you $1.00 USD Amount $1.00 USD {r['code']} {tx}")
        await self.shop._handle_email(parse_email(no_note), {r["code"]: r})
        self.assertEqual(self.db.get_balance(44), 0)

    def test_extract_note(self):
        from utils.payment_verifier import extract_note
        text = "Hello Sam Payer sent you $1.00 USD Amount $1.00 USD Note from Sam Payer ZR-ABC234 Transaction date Dec 18"
        self.assertEqual(extract_note("paypal", "Sam Payer sent you $1.00\xa0USD", text), "ZR-ABC234")
        self.assertIsNone(extract_note("paypal", "Sam Payer sent you $1.00 USD", "no note here Transaction ID 1"))
        self.assertIsNone(extract_note("venmo", "Sam paid you $1.00", text))

    async def test_paypal_from_other_address_needs_review(self):
        p = self.db.create_payment(42, "paypal", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="member@paypal.com", subject="Mallory sent you $50.00 USD",
                         body=p["code"], auth=gmail_auth("paypal.com"))
        await self._assert_not_credited(raw, p)


class TestReplayProtection(TestWalletExploits):
    async def test_receipt_sent_to_another_account_is_not_credited(self):
        # Customer pays their own second Venmo with the code, then replays that genuine email to us.
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Alt Account paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), to="customer-alt@gmail.com")
        await self._assert_not_credited(raw, p)
        self.assertEqual(self.db.get_payment(p["id"])["status"], sdb.REVIEW)
        self.assertIn("not addressed", self.db.get_payment(p["id"])["review_reason"])

    async def test_unsigned_to_header_is_not_trusted(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Alt Account paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), signed_headers="from:subject:date")
        await self._assert_not_credited(raw, p)

    async def test_gmail_alias_forms_still_match(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), to="Owner <O.W.N.E.R+shop@googlemail.com>")
        await self.shop._handle_email(parse_email(raw), {p["code"]: p})
        self.assertEqual(self.db.get_balance(42), 5000)

    async def test_name_prefix_with_digits_or_symbols_needs_review(self):
        for subject in ("Mallory 2 paid you $50.00", "Mallory: paid you $50.00"):
            with self.subTest(subject):
                p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
                raw = make_email(from_addr="venmo@venmo.com", subject=subject, body=p["code"], auth=gmail_auth("venmo.com"))
                await self._assert_not_credited(raw, p)
                self.db.update_payment(p["id"], status=sdb.CANCELLED)

    async def test_paypal_needs_transaction_block_and_spaced_echeck_rejected(self):
        p = self.db.create_payment(42, "paypal", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="service@paypal.com", subject="Sam Payer sent you $50.00 USD",
                         body=f"Sam Payer sent you $50.00 USD {p['code']}", auth=gmail_auth("paypal.com"))
        await self._assert_not_credited(raw, p)  # no "Transaction ID" block
        q = self.db.create_payment(43, "paypal", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="service@paypal.com", subject="Sam Payer sent you $50.00 USD",
                         body=f"Sam Payer sent you $50.00 USD Transaction ID 1 sent as an e - Check {q['code']}",
                         auth=gmail_auth("paypal.com"))
        await self.shop._handle_email(parse_email(raw), {q["code"]: q})
        self.assertEqual(self.db.get_balance(43), 0)


class TestDkimToBinding(TestWalletExploits):
    async def test_extra_unverified_dkim_signature_is_ignored(self):
        # Real signature doesn't cover To; attacker adds a fake signature that claims it does.
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), signed_headers="from:subject:date")
        raw = (b"DKIM-Signature: v=1; a=rsa-sha256; d=venmo.com; s=test; h=from:to:subject; bh=x; b=FORGEDFORGED\n" + raw)
        await self._assert_not_credited(raw, p)

    async def test_duplicate_to_header_is_rejected(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), to="customer-alt@gmail.com")
        raw = b"To: owner@gmail.com\n" + raw  # unsigned extra To: above the signed one
        await self._assert_not_credited(raw, p)

    async def test_to_with_an_extra_recipient_is_rejected(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), to="owner@gmail.com, customer-alt@gmail.com")
        await self._assert_not_credited(raw, p)


class TestLocalDkim(TestWalletExploits):
    async def test_tampered_body_fails_dkim_and_is_not_credited(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=f"{p['code']} original",
                         auth=gmail_auth("venmo.com"))
        raw = raw.replace(b"original", b"tampered")
        em = parse_email(raw)
        self.assertFalse(em.dkim_verified)
        await self._assert_not_credited(raw, p)

    async def test_signature_from_other_domain_does_not_count(self):
        p = self.db.create_payment(42, "venmo", 5000, 5000, time.time() + 600)
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $50.00", body=p["code"],
                         auth=gmail_auth("venmo.com"), signed_headers=None)
        raw = dkim_sign(raw, "evil.com")  # valid signature, wrong domain
        self.assertFalse(parse_email(raw).to_signed)
        await self._assert_not_credited(raw, p)

    def test_auth_results_comment_cannot_fake_a_pass(self):
        # Attacker-chosen envelope sender echoed inside Gmail's SPF comment.
        hdr = ('mx.google.com; spf=pass (google.com: domain of "x; dmarc=pass header.from=venmo.com"@evil.com '
               'designates 1.2.3.4) smtp.mailfrom=evil.com; dkim=fail header.d=evil.com; dmarc=fail header.from=venmo.com')
        self.assertFalse(is_authenticated([hdr], "venmo.com"))
        hdr2 = "mx.google.com; dkim=pass (header.d=venmo.com) header.i=@venmo.com.evil.com header.b=x"
        self.assertFalse(is_authenticated([hdr2], "venmo.com"))
        self.assertTrue(is_authenticated([gmail_auth("venmo.com")], "venmo.com"))
        # A ")" inside a quoted address must not close the comment early.
        hdr3 = ('mx.google.com; spf=pass (google.com: domain of "a); dmarc=pass header.from=venmo.com; (x"@evil.com '
                'designates 1.2.3.4) smtp.mailfrom=evil.com; dmarc=fail header.from=venmo.com')
        self.assertFalse(is_authenticated([hdr3], "venmo.com"))
        hdr4 = 'mx.google.com; spf=pass (domain of a\\); dmarc=pass header.from=venmo.com; \\(@evil.com) smtp.mailfrom=evil.com'
        self.assertFalse(is_authenticated([hdr4], "venmo.com"))


class TestAuthParserLimits(unittest.TestCase):
    def test_semicolon_inside_quotes_does_not_split(self):
        hdr = ('mx.google.com; spf=pass smtp.mailfrom="x;dmarc=pass header.from=venmo.com"@evil.com; '
               'dmarc=fail header.from=venmo.com')
        self.assertFalse(is_authenticated([hdr], "venmo.com"))
        from utils.payment_verifier import _split_unquoted
        self.assertEqual(_split_unquoted('a; b="c;d"; e', ";"), ["a", ' b="c;d"', " e"])
        self.assertEqual(_split_unquoted('dkim=pass  header.d=x "a b"', None), ["dkim=pass", "header.d=x", '"a b"'])

    def test_many_signatures_are_capped(self):
        from unittest.mock import patch
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $5.00", body="x",
                         auth=gmail_auth("venmo.com"), signed_headers=None)
        fake = b"".join(b"DKIM-Signature: v=1; a=rsa-sha256; d=venmo.com; s=test; h=from:to; bh=x; b=AAAA%d\n" % i
                        for i in range(50))
        calls = []

        def counting(name, timeout=5):
            calls.append(name)
            return _fake_dns(name)
        with patch.object(payment_verifier, "DKIM_DNSFUNC", counting):
            self.assertIsNone(payment_verifier.verify_provider_dkim(fake + raw, "venmo.com"))
        self.assertLessEqual(len(calls), payment_verifier.MAX_DKIM_SIGNATURES)

    def test_unauthenticated_email_skips_dkim_work(self):
        from unittest.mock import patch
        raw = make_email(from_addr="venmo@venmo.com", subject="Sam Payer paid you $5.00", body="x")  # no auth header
        with patch.object(payment_verifier, "verify_provider_dkim") as v:
            parse_email(raw)
        v.assert_not_called()


class TestPrinPaymentsInDMs(TestPrinPaymentRequests):
    def test_command_allowed_in_dms_and_user_installs(self):
        import discord
        from discord.ext import commands as dcommands
        from commands import prinpayments
        bot = dcommands.Bot(command_prefix="!", intents=discord.Intents.none())
        prinpayments.setup(bot)
        payload = bot.tree.get_command("prinpayments").to_dict(bot.tree)
        self.assertEqual(sorted(payload["contexts"]), [0, 1, 2])            # guild, bot DM, private channel
        self.assertEqual(sorted(payload["integration_types"]), [0, 1])      # guild + user install

    async def test_clicking_a_closed_request_refreshes_the_message(self):
        from commands.prinpayments import RequestButton
        self.db.resolve_request(self.req["id"], sdb.REQ_CANCELLED)
        inter = fake_interaction(42)
        inter.response.edit_message = AsyncMock()
        await RequestButton(self.req["id"], "venmo").callback(inter)
        inter.response.edit_message.assert_awaited()
        self.assertIsNone(inter.response.edit_message.call_args.kwargs["view"])
        self.assertIn("cancelled", inter.response.edit_message.call_args.kwargs["embed"].title.lower())
        self.assertEqual(self._active(), [])
