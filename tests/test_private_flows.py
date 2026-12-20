"""Shop screens must never replace a public channel post (everyone would see the customer's screen)."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


from commands import shop as shop_mod
from commands import woolix_shop


def interaction(*, guild=True, message="public"):
    it = MagicMock()
    it.guild = MagicMock() if guild else None
    if message is None:
        it.message = None
    else:
        it.message = MagicMock()
        it.message.flags.ephemeral = message == "ephemeral"
    it.response.defer = AsyncMock()
    it.response.send_message = AsyncMock()
    it.user.id = 42
    return it


class TestDeferFlow(unittest.IsolatedAsyncioTestCase):
    async def test_public_post_gets_a_new_private_reply(self):
        it = interaction(message="public")
        await shop_mod.defer_flow(it)
        it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    async def test_private_screen_is_edited_in_place(self):
        for it in (interaction(message="ephemeral"), interaction(guild=False, message="dm")):
            await shop_mod.defer_flow(it)
            it.response.defer.assert_awaited_once_with()

    async def test_zip_modal_from_service_channel_replies_privately(self):
        sess = woolix_shop.Session("taco", user_id=42)
        modal = woolix_shop.ZipModal(sess)
        modal.zip_code._value = "92126"
        it = interaction(message="public")
        flow = MagicMock()
        flow.show_stores = AsyncMock()
        with patch.object(woolix_shop, "_flow", return_value=flow):
            await modal.on_submit(it)
        it.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        flow.show_stores.assert_awaited_once()

    async def test_zip_modal_from_private_screen_edits_it(self):
        modal = woolix_shop.ZipModal(woolix_shop.Session("taco", user_id=42))
        modal.zip_code._value = "92126"
        it = interaction(message="ephemeral")
        flow = MagicMock()
        flow.show_stores = AsyncMock()
        with patch.object(woolix_shop, "_flow", return_value=flow):
            await modal.on_submit(it)
        it.response.defer.assert_awaited_once_with()


class TestShopViewGuard(unittest.IsolatedAsyncioTestCase):
    async def test_customer_screen_on_a_public_post_cannot_be_used(self):
        view = shop_mod.ShopView()
        it = interaction(message="public")
        self.assertFalse(await view.interaction_check(it))
        it.response.send_message.assert_awaited_once()
        self.assertTrue(it.response.send_message.call_args.kwargs.get("ephemeral"))

    async def test_private_screens_work(self):
        view = shop_mod.ShopView()
        self.assertTrue(await view.interaction_check(interaction(message="ephemeral")))
        self.assertTrue(await view.interaction_check(interaction(guild=False, message="dm")))


if __name__ == "__main__":
    unittest.main()
