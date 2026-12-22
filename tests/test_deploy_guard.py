import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from utils.deploy_guard import Guard, blockers
from utils.shop_db import ShopDB


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = ShopDB(Path(tmp.name) / "shop.db")
        self.addCleanup(self.db._conn.close)
        self.bot = MagicMock()
        self.bot.shop = SimpleNamespace(db=self.db, draining=False, _critical=0, user_locks={},
                                        nova=SimpleNamespace(open_count=lambda: 0),
                                        woolix=SimpleNamespace(_active=set()))
        self.guard = Guard(self.bot)

    def test_acquire_and_release(self):
        token = "a"*32
        self.guard.last = time.monotonic()
        self.assertNotEqual(self.guard.request("acquire", token), "idle-and-paused")
        self.guard.last = 0
        self.bot.shop._critical = 1
        self.assertEqual(self.guard.request("acquire", token), "busy")
        self.bot.shop._critical = 0
        self.assertEqual(self.guard.request("acquire", token), "idle-and-paused")
        self.guard.request("release", "b"*32)
        self.assertTrue(self.guard.paused())
        self.guard.request("release", token)
        self.assertFalse(self.guard.paused())

    def test_activity(self):
        self.db.add_event("click", user_id=1)
        self.assertIn("recent user event", blockers(self.db._conn, time.time()))
        self.assertFalse(blockers(self.db._conn, time.time()+901))

    def test_money_states(self):
        c = self.db._conn
        for table, status, label in [("payments","awaiting","payments"), ("payments","checking","payments"),
                                    ("payments","review","payments"), ("orders","processing","orders"),
                                    ("orders","held","orders"), ("pay_requests","open","payment requests"),
                                    ("card_pool","reserved","reservations")]:
            c.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table}(status TEXT,data TEXT)")
            c.execute(f"INSERT INTO {table} VALUES(?, '')",(status,))
            self.assertIn(label, blockers(c, time.time()))
            c.execute(f"DELETE FROM {table}")
