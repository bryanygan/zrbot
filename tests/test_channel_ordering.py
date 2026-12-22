"""Tests for keeping disabled service channels at the bottom and restoring enabled ones to their home position."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from commands import service_channels as sc_mod
from utils import shop_db as sdb


def _fake_channel(cid: int, pos: int, cat_id: int, guild):
    return SimpleNamespace(id=cid, position=pos, category_id=cat_id, guild=guild)


class TestChannelOrdering(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sdb.ShopDB(Path(self.tmp.name) / "shop.db")
        self.bulk = AsyncMock()
        self.guild = SimpleNamespace(
            id=1,
            _state=SimpleNamespace(http=SimpleNamespace(bulk_channel_update=self.bulk)),
        )
        self.channels_by_id = {
            10: _fake_channel(10, 1, 100, self.guild),   # taco (pos 0 is non-service channel, must stay untouched)
            11: _fake_channel(11, 2, 100, self.guild),   # fiveguys
            12: _fake_channel(12, 3, 100, self.guild),   # wingstop
            13: _fake_channel(13, 4, 100, self.guild),   # cvs
        }
        self.bot = SimpleNamespace(get_channel=lambda cid: self.channels_by_id.get(cid))
        self.shop = SimpleNamespace(db=self.db, bot=self.bot)
        self.sc = sc_mod.ServiceChannels(self.shop)

        self.db.update_settings(lambda st: [
            st["services"][k].update(enabled=True) for k in ("taco", "fiveguys", "wingstop", "cvs")
        ])
        self.mapping = {
            "taco": {"channel_id": 10, "message_id": 1},
            "fiveguys": {"channel_id": 11, "message_id": 2},
            "wingstop": {"channel_id": 12, "message_id": 3},
            "cvs": {"channel_id": 13, "message_id": 4},
        }
        self.db.kv_set(sc_mod.KV_KEY, self.mapping)

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def test_disable_moves_to_bottom_and_enable_restores_home_position(self):
        # First pass records home_pos while all enabled -> no reorder call
        await self.sc._sync_category_order(self.sc.mapping())
        self.bulk.assert_not_awaited()
        saved = self.sc.mapping()
        self.assertEqual([saved[k]["home_pos"] for k in ("taco", "fiveguys", "wingstop", "cvs")], [1, 2, 3, 4])

        # Disable fiveguys -> moves to bottom (slot 4), others shift up cleanly within slots 1..4
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(enabled=False))
        await self.sc._sync_category_order(self.sc.mapping())
        self.bulk.assert_awaited_once()
        payload = self.bulk.await_args.args[1]
        self.assertEqual(payload, [
            {"id": "10", "position": 1},
            {"id": "12", "position": 2},
            {"id": "13", "position": 3},
            {"id": "11", "position": 4},
        ])

        # Simulate Discord applying those positions
        for item in payload:
            self.channels_by_id[int(item["id"])].position = item["position"]
        self.bulk.reset_mock()

        # Re-run while unchanged -> no redundant API call
        await self.sc._sync_category_order(self.sc.mapping())
        self.bulk.assert_not_awaited()

        # Re-enable fiveguys -> restores directly back to home slot 2!
        self.db.update_settings(lambda st: st["services"]["fiveguys"].update(enabled=True))
        await self.sc._sync_category_order(self.sc.mapping())
        self.bulk.assert_awaited_once()
        payload2 = self.bulk.await_args.args[1]
        self.assertEqual(payload2, [
            {"id": "10", "position": 1},
            {"id": "11", "position": 2},
            {"id": "12", "position": 3},
            {"id": "13", "position": 4},
        ])


if __name__ == "__main__":
    unittest.main()
