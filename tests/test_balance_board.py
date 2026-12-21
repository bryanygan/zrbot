"""The always-on supplier balance message."""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from commands import balance_board as bb
from utils.shop_db import ShopDB
from utils.woolix_client import WoolixClient, WoolixError


class FakeMessage:
    def __init__(self, mid):
        self.id = mid
        self.edits = []

    async def edit(self, **kw):
        self.edits.append(kw)


class FakeChannel:
    def __init__(self):
        self.messages: dict[int, FakeMessage] = {}
        self.sent = []

    async def send(self, **kw):
        msg = FakeMessage(1000 + len(self.sent))
        self.sent.append(kw)
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[mid]


class BoardCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.channel = FakeChannel()
        shop = MagicMock()
        shop.db = self.db
        shop.draining = False
        shop.settings = self.db.get_settings
        shop.bot.get_channel = MagicMock(return_value=self.channel)
        shop.otp.configured = True
        shop.otp.balance = AsyncMock(return_value=12.34)
        shop.nova.configured = True
        shop.nova.client.balance_cents = AsyncMock(return_value=300)
        shop.woolix.configured = True
        shop.woolix.client.credit_balance = AsyncMock(return_value=120)
        shop.spawn = lambda coro: asyncio.ensure_future(coro)
        self.shop = shop
        self.board = bb.BalanceBoard(shop)

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    def text(self, embed):
        return str(embed.to_dict())


class TestBalanceBoard(BoardCase):
    async def test_shows_every_supplier_and_flags_low(self):
        await self.board.read_all()
        e = self.board.embed()
        text = self.text(e)
        self.assertIn("$12.34", text)
        self.assertIn("$3.00", text)                 # Nova, under its $5 warning line
        self.assertIn("120 credits", text)
        self.assertIn("Low, top up soon", text)
        self.assertEqual(e.color.value, bb.COLOR_WARN)

    async def test_failed_read_keeps_last_balance(self):
        await self.board.read_all()
        self.shop.otp.balance = AsyncMock(side_effect=WoolixError(503, "down"))
        await self.board.read_all()
        text = self.text(self.board.embed())
        self.assertIn("$12.34", text)
        self.assertIn("Couldn't check: HTTP 503", text)

    async def test_supplier_without_key_is_left_out(self):
        self.shop.nova.configured = False
        await self.board.read_all()
        self.assertNotIn("Nova", self.text(self.board.embed()))

    async def test_posts_once_then_edits_and_reposts_if_deleted(self):
        with patch.object(bb, "SHOP_BALANCE_CHANNEL_ID", "555"):
            self.assertEqual(await self.board.refresh(force=True), "Balance message posted.")
            self.assertEqual(await self.board.refresh(force=True), "Balance message updated.")
            self.assertEqual(len(self.channel.sent), 1)
            self.assertEqual(await self.board.refresh(), "Checked moments ago.")   # rate limit without force
            self.channel.messages.clear()
            self.assertEqual(await self.board.refresh(force=True), "Balance message posted.")
        self.assertEqual(self.db.kv_get(bb.KV_MESSAGE), 1001)
        view = self.channel.sent[0]["view"]
        self.assertEqual(view.children[0].custom_id, "shop:balances:refresh")

    async def test_settled_order_triggers_one_refresh(self):
        self.board.refresh = AsyncMock()
        self.db.on_order_finished = self.board.poke
        order = self.db.create_order_and_charge(1, "taco", "1", 1, 0)
        with patch.object(bb, "SHOP_BALANCE_CHANNEL_ID", "555"), patch.object(bb, "POKE_DELAY_SECONDS", 0):
            self.db.finish_order(order["id"], status="delivered", delivered_qty=1, items=[], track_ids=[],
                                 cost_cents=0, refund_cents=0, error=None)
            self.board.refresh.assert_not_called()          # not started: nothing to update
            with patch.object(self.board.loop, "is_running", return_value=True):
                for _ in range(3):                           # a burst of orders: one refresh
                    self.db.finish_order(order["id"], status="delivered", delivered_qty=1, items=[], track_ids=[],
                                         cost_cents=0, refund_cents=0, error=None)
                await asyncio.sleep(0.05)
        self.board.refresh.assert_awaited_once_with(force=True)

    async def test_refresh_button_is_admin_only(self):
        inter = MagicMock()
        inter.user.id = 999
        inter.response.send_message = AsyncMock()
        with patch("commands.shop.is_admin", return_value=False):
            await bb.BalanceRefreshButton().callback(inter)
        inter.response.send_message.assert_awaited_once()
        self.assertIn("Not authorized", inter.response.send_message.call_args.args[0])


class TestSchedule(BoardCase):
    def at(self, y, mo, d, h, mi=0):
        from datetime import datetime
        return datetime(y, mo, d, h, mi, tzinfo=bb.EASTERN).timestamp()

    def test_day_is_noon_to_2am_eastern(self):
        for h, day in ((11, False), (12, True), (18, True), (23, True), (0, True), (1, True), (2, False), (6, False)):
            self.assertEqual(bb.is_daytime(self.at(2026, 12, 21, h, 30)), day, h)
            self.assertEqual(bb.poll_interval_seconds(self.at(2026, 12, 21, h, 30)), (30 if day else 120) * 60)
        self.assertTrue(bb.is_daytime(self.at(2026, 7, 4, 13)))      # daylight saving time too
        self.assertFalse(bb.is_daytime(self.at(2026, 7, 4, 3)))

    async def test_tick_reads_on_start_then_waits_for_the_interval(self):
        self.board.refresh = AsyncMock()
        await self.board._tick()                                   # first tick after start: read now
        self.board.refresh.assert_awaited_once()
        self.board._last_run = bb.time.monotonic() - 29 * 60
        with patch.object(bb, "poll_interval_seconds", return_value=30 * 60):
            await self.board._tick()
            self.assertEqual(self.board.refresh.await_count, 1)    # 29 min: not yet
            self.board._last_run = bb.time.monotonic() - 31 * 60
            await self.board._tick()
            self.assertEqual(self.board.refresh.await_count, 2)

    async def test_embed_states_the_schedule(self):
        await self.board.read_all()
        self.assertIn("every 30 min from noon to 2 AM ET and every 2 h overnight", self.text(self.board.embed()))


class TestWoolixCreditBalance(unittest.IsolatedAsyncioTestCase):
    async def test_reads_credit_balance_from_a_free_cvs_quote(self):
        client = WoolixClient("dda_test")
        calls = []

        async def request(method, path, body=None, **kw):
            calls.append(body)
            if body["offer"] == 3:
                raise WoolixError(400, "unknown offer")
            return {"credit_balance": 120, "submit": False}
        client._request = request
        self.assertEqual(await client.credit_balance(), 120)
        self.assertTrue(all(b["submit"] is False and b["qty"] == 1 for b in calls))
        self.assertEqual(client._balance_offer, 5)

    async def test_other_errors_are_raised(self):
        client = WoolixClient("dda_test")
        client._request = AsyncMock(side_effect=WoolixError(401, "bad key"))
        with self.assertRaises(WoolixError):
            await client.credit_balance()
