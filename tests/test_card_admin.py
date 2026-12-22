import base64
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from commands import card_admin
from utils.card_pool import CardPool, make_key
from utils.shop_db import ShopDB


class TestOwnerCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = ShopDB(os.path.join(self.tmp.name, "shop.db"))
        self.shop = MagicMock()
        self.pool = CardPool(self.db, make_key())
        self.shop.woolix.cards = self.pool
        self.shop.woolix.check_pool = AsyncMock()
        bot = MagicMock()
        card_admin.setup(bot, self.shop)
        self.group = bot.tree.add_command.call_args.args[0]
        self.it = MagicMock()
        self.it.user.id = card_admin.OWNER_ID
        self.it.response = AsyncMock()
        self.it.followup = AsyncMock()

    async def asyncTearDown(self):
        self.db._conn.close()
        self.tmp.cleanup()

    async def call(self, name, **kwargs):
        await self.group.get_command(name).callback(self.it, **kwargs)

    async def test_restart_preserves_only_saved_cards_and_consumes_once(self):
        key = make_key()
        pool = CardPool(self.db, key)
        from utils.card_pool import parse_cards
        cards, errors = parse_cards("4111111111111111,11/39,123,19104\n5555555555554444,11/39,456,19104")
        self.assertFalse(errors)
        pool.add_many(cards[:1])
        pool.add_many(cards[1:], persist=True)
        path, = pool._dir.iterdir()
        self.assertNotIn(cards[1]["number"].encode(), path.read_bytes())
        self.db._conn.close()
        self.db = ShopDB(self.db.path)
        wrong = CardPool(self.db, make_key())
        self.assertTrue(wrong.locked)
        self.assertEqual(wrong.available_count(), 0)
        self.assertTrue(path.exists())
        pool = CardPool(self.db, key)
        self.assertEqual(pool.available_count(), 1)
        self.assertEqual(pool.persisted_count(), 1)
        self.assertEqual(pool.reserve(14)["number"], cards[1]["number"])
        self.assertFalse(path.exists())
        self.db._conn.close()
        self.db = ShopDB(self.db.path)
        pool = CardPool(self.db, key)
        self.assertIsNone(pool.reserve(15))
        self.assertEqual(pool.add_many(cards, persist=True), (1, 1))
        pool.settle_stale_reservations(lambda _: False)
        pool.clear_all()
        self.assertEqual(list(pool._dir.iterdir()), [])

    async def test_failed_write_and_expiry_remove_ciphertext(self):
        from unittest.mock import patch
        from utils.card_pool import parse_cards
        cards, _ = parse_cards("4111111111111111,11/39,123,19104")
        with patch.object(self.pool, "_sync", side_effect=OSError("volume unavailable")):
            with self.assertRaises(OSError):
                self.pool.add_many(cards, persist=True)
        self.assertFalse(list(self.pool._dir.iterdir()))
        self.assertFalse(self.pool._pending)
        self.assertFalse(self.pool.persisted_count())
        self.pool.add_many(cards, persist=True)
        self.db._conn.execute("UPDATE card_pool SET expiry='01/20'")
        self.assertEqual(self.pool.available_count(), 0)
        self.assertFalse(list(self.pool._dir.iterdir()))

    async def test_owner_only(self):
        self.it.user.id += 1
        for name, kwargs in [("prepare", {}), ("add", {}), ("status", {}), ("clear", {"confirm": True})]:
            await self.call(name, **kwargs)
        self.assertEqual(self.it.response.send_message.await_count, 4)
        self.it.followup.send.assert_not_awaited()
        self.it.response.send_modal.assert_not_awaited()

    async def test_owner_file_import_and_clear(self):
        await self.call("prepare")
        form = self.it.followup.send.await_args.kwargs["file"].fp.read()
        encoded = form.split(b'const publicKey = "')[1].split(b'"')[0]
        public = serialization.load_der_public_key(base64.b64decode(encoded))
        key, iv = AESGCM.generate_key(bit_length=256), os.urandom(12)
        wrapped = public.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                    algorithm=hashes.SHA256(), label=None))
        fixture = b"4111111111111111,11/39,123,19104"
        encrypted = AESGCM(key).encrypt(iv, fixture, None)
        packet = b"ZR1." + base64.b64encode(wrapped + iv + encrypted)
        file = MagicMock(filename="cards.zr1", size=len(packet), read=AsyncMock(return_value=packet))
        await self.call("add", batch=file, persist=True)
        self.assertEqual(self.pool.persisted_count(), 1)
        self.assertEqual(self.pool.available_count(), 1)
        await self.call("status")
        self.assertNotIn("4111111111111111", str(self.it.response.send_message.await_args))
        await self.call("clear", confirm=False)
        self.assertEqual(self.pool.available_count(), 1)
        await self.call("clear", confirm=True)
        await self.call("add", batch=file)
        self.assertEqual(self.pool.available_count(), 0)
