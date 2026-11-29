"""/prinpayments — payment method buttons (carried over from the other bot's views.py).

Separate from /payments, which is left unchanged.
"""

import logging

import discord
from discord import ButtonStyle
from discord.ext import commands

from utils.shop_utils import PAYMENT_EMOJIS

logger = logging.getLogger("zrbot.prinpayments")

# Order = button order. Button emojis come from PAYMENT_EMOJIS (this bot's
# application emojis); "emoji" below is the fallback.
PRIN_METHODS: dict[str, dict] = {
    "zelle": {
        "label": "Zelle", "style": ButtonStyle.danger, "emoji": "\U0001f3e6",
        "title": "\U0001f4b3 Zelle Payment", "color": 0x6534D1,
        "field": "Email:", "value": "ganbryanbts@gmail.com",
        "note": "Name is **Bryan Gan**",
        "copy": "ganbryanbts@gmail.com",
    },
    "venmo": {
        "label": "Venmo", "style": ButtonStyle.primary, "emoji": "\U0001f499",
        "title": "\U0001f499 Venmo Payment", "color": 0x008CFF,
        "field": "Username:", "value": "@BGHype",
        "note": "Friends & Family, single emoji note only\nLast 4 digits: **0054** (if required)",
        "copy": "@BGHype",
    },
    "paypal": {
        "label": "PayPal", "style": ButtonStyle.success, "emoji": "\U0001f49a",
        "title": "\U0001f49a PayPal Payment", "color": 0x00CF31,
        "field": "Email:", "value": "ganbryanbts@gmail.com",
        "note": "Friends & Family, no notes",
        "copy": "ganbryanbts@gmail.com",
    },
    "cashapp": {
        "label": "CashApp", "style": ButtonStyle.success, "emoji": "\U0001f4b5",
        "title": "\U0001f4b5 CashApp Payment", "color": 0x00D632,
        "field": "CashTag:", "value": "$bygan",
        "note": "Must be from balance, single emoji note only",
        "copy": "$bygan",
    },
    "crypto": {
        "label": "Crypto", "style": ButtonStyle.secondary, "emoji": "\U0001fa99",
        "title": "\U0001fa99 Crypto Payment", "color": 0xFFA500,
        "field": "Available:", "value": "ETH, LTC, SOL, BTC, USDT, USDC",
        "note": "Message me for more details and wallet addresses",
        "copy": "**Crypto Payment Info:**\nAvailable: ETH, LTC, SOL, BTC, USDT, USDC\nNote: Message me for wallet addresses",
        "code_block": False,
    },
}


def method_embed(key: str) -> discord.Embed:
    m = PRIN_METHODS[key]
    embed = discord.Embed(title=m["title"], color=m["color"])
    value = f"```{m['value']}```" if m.get("code_block", True) else m["value"]
    embed.add_field(name=m["field"], value=value, inline=False)
    embed.add_field(name="\U0001f4dd Note:", value=m["note"], inline=False)
    return embed


class PrinMethodButton(discord.ui.Button):
    def __init__(self, key: str):
        m = PRIN_METHODS[key]
        super().__init__(label=m["label"], style=m["style"], emoji=PAYMENT_EMOJIS.get(key, m["emoji"]),
                         custom_id=f"prinpay:{key}")
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=method_embed(self.key), view=CopyableView(self.key), ephemeral=True)


class PrinPaymentsView(discord.ui.View):
    """Persistent: buttons keep working after the bot restarts."""

    def __init__(self):
        super().__init__(timeout=None)
        for key in PRIN_METHODS:
            self.add_item(PrinMethodButton(key))


class CopyableView(discord.ui.View):
    def __init__(self, key: str):
        super().__init__(timeout=300)
        self.key = key

    @discord.ui.button(label="Get Copyable Info", style=ButtonStyle.secondary, emoji="\U0001f4f1")
    async def get_copyable_info(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(PRIN_METHODS[self.key]["copy"], ephemeral=True)


def setup(bot: commands.Bot) -> None:
    bot.add_view(PrinPaymentsView())

    @bot.tree.command(name="prinpayments", description="Display Prin's payment methods")
    async def prinpayments(interaction: discord.Interaction):
        embed = discord.Embed(
            title="Prin's Payments",
            description="Select which payment method you would like to use!",
            color=0x9932CC,
        )
        await interaction.response.send_message(embed=embed, view=PrinPaymentsView())

    logger.info("Registered /prinpayments")
