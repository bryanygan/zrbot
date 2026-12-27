"""ZR Bot — shop, payments, QC and shipping addresses."""

import logging
import os

import discord
from discord import app_commands
from discord.ext import commands

from config import DISCORD_TOKEN, OWNER_ID, GUILD_ID, REACTION_CHANNEL_ID

from utils.logsafe import redact, setup_logging
setup_logging()   # console + /data/logs/zrbot.log, with secrets and card numbers redacted
logger = logging.getLogger("zrbot")

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.dm_messages = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_message(message: discord.Message):
    # React with ✅ / ❌ on every new message (including bots/webhooks) in the reaction channel
    if str(message.channel.id) == REACTION_CHANNEL_ID:
        for emoji in ("✅", "❌"):
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException as e:
                logger.error("Failed to add %s reaction to message %s: %s", emoji, message.id, e)
                break

    if message.author.bot:
        return

    if message.content.startswith("!"):
        import time
        if guard.paused():
            return
        guard.last = time.monotonic()
    await bot.process_commands(message)


@bot.tree.command(name="payments", description="Display payment methods")
async def payments(interaction: discord.Interaction):
    embed = discord.Embed(
        title="ZR's Payments",
        description="Select which payment method you would like to use!",
        color=0x9932CC,
    )
    row1 = discord.ui.View()
    row1.add_item(discord.ui.Button(
        custom_id="payment_zelle1", label="Zelle 1", style=discord.ButtonStyle.danger, emoji="\U0001f3e6"
    ))
    row1.add_item(discord.ui.Button(
        custom_id="payment_zelle2", label="Zelle 2", style=discord.ButtonStyle.danger, emoji="\U0001f3e6"
    ))
    row1.add_item(discord.ui.Button(
        custom_id="payment_paypal1", label="PayPal 1", style=discord.ButtonStyle.success, emoji="\U0001f49a"
    ))
    row1.add_item(discord.ui.Button(
        custom_id="payment_paypal2", label="PayPal 2", style=discord.ButtonStyle.success, emoji="\U0001f49a"
    ))
    await interaction.response.send_message(embed=embed, view=row1)


# Payment button data
PAYMENT_INFO = {
    "payment_zelle1": {"title": "Zelle Payment 1", "color": 0x6534D1, "field": "Phone Number:", "value": "857-756-2574", "note": "Send as Friends & Family"},
    "payment_zelle2": {"title": "Zelle Payment 2", "color": 0x6534D1, "field": "Email:", "value": "richardxu1400@gmail.com", "note": "Send as Friends & Family"},
    "payment_paypal1": {"title": "PayPal Payment 1", "color": 0x00CF31, "field": "Email:", "value": "richardxu1400@gmail.com", "note": "Friends & Family, no notes"},
    "payment_paypal2": {"title": "PayPal Payment 2", "color": 0x00CF31, "field": "Email:", "value": "testtesttestmaverick@gmail.com", "note": "Friends & Family, no notes"},
}


@bot.event
async def on_interaction(interaction: discord.Interaction):
    if interaction.type != discord.InteractionType.component:
        return

    custom_id = interaction.data.get("custom_id", "")

    if custom_id in PAYMENT_INFO:
        info = PAYMENT_INFO[custom_id]
        embed = discord.Embed(title=f"\U0001f4b3 {info['title']}", color=info["color"])
        embed.add_field(name=info["field"], value=f"```{info['value']}```", inline=False)
        embed.add_field(name="\U0001f4dd Note:", value=info["note"], inline=False)

        view = discord.ui.View()
        view.add_item(discord.ui.Button(
            custom_id=f"copyable_{custom_id}",
            label="\U0001f4cb Get Copyable Info",
            style=discord.ButtonStyle.secondary,
        ))
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    elif custom_id.startswith("copyable_payment_"):
        payment_key = custom_id.replace("copyable_", "")
        info = PAYMENT_INFO.get(payment_key)
        if info:
            await interaction.response.send_message(info["value"], ephemeral=True)


# ---------------------------------------------------------------------------
# Register command modules
# ---------------------------------------------------------------------------

from utils.deploy_guard import Guard
from commands import address as address_commands
from commands import yupoo as yupoo_commands
from commands import shop as shop_commands
from commands import prinpayments as prinpayments_commands
from commands import webhook_edit as webhook_edit_commands
from commands import shipping as shipping_commands

guard = Guard(bot)
if os.getenv("RAILWAY_DEPLOYMENT_ID") and os.name == "posix":
    guard.install()
address_commands.setup(bot)
yupoo_commands.setup(bot)
prinpayments_commands.setup(bot)
webhook_edit_commands.setup(bot)
shipping_commands.setup(bot)
shop_commands.setup(bot)  # wallet top-ups + oh-my-otp CVS shop (see commands/shop.py)


# ---------------------------------------------------------------------------
# Global error handlers — DM owner on any error
# ---------------------------------------------------------------------------

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Catch all slash command errors and DM the owner."""
    cmd_name = interaction.command.name if interaction.command else "unknown"
    logger.error("Command error in /%s: %s", cmd_name, error)
    try:
        owner = await bot.fetch_user(OWNER_ID)
        embed = discord.Embed(
            title="\u26a0\ufe0f Slash Command Error",
            description=(
                f"**Command:** `/{cmd_name}`\n"
                f"**User:** {interaction.user} (`{interaction.user.id}`)\n"
                f"**Error:**\n```{redact(str(error))}```"
            )[:4000],
            color=0xED4245,
            timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
        embed.set_footer(text="ZR Bot Error Notification")
        await owner.send(embed=embed)
    except Exception as dm_exc:
        logger.error("Failed to DM owner about command error: %s", dm_exc)

    try:
        if interaction.response.is_done():
            await interaction.followup.send("Something went wrong. The bot owner has been notified.", ephemeral=True)
        else:
            await interaction.response.send_message("Something went wrong. The bot owner has been notified.", ephemeral=True)
    except Exception:
        pass


@bot.event
async def on_error(event: str, *args, **kwargs):
    """Catch unhandled errors in event handlers and DM the owner."""
    import traceback
    error_tb = redact(traceback.format_exc())
    logger.error("Unhandled error in event %s:\n%s", event, error_tb)
    try:
        owner = await bot.fetch_user(OWNER_ID)
        embed = discord.Embed(
            title="\u26a0\ufe0f Unhandled Bot Error",
            description=f"**Event:** `{event}`\n```{error_tb[:3800]}```",
            color=0xED4245,
            timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
        embed.set_footer(text="ZR Bot Error Notification")
        await owner.send(embed=embed)
    except Exception as dm_exc:
        logger.error("Failed to DM owner about event error: %s", dm_exc)


# ---------------------------------------------------------------------------
# Bot ready + command sync
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    logger.info("Logged in as %s", bot.user)

    # Sync commands to the guild and globally (global needed for DM support)
    await bot.tree.sync()
    logger.info("Commands synced globally")
    if GUILD_ID:
        guild = discord.Object(id=int(GUILD_ID))
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        logger.info("Commands synced to guild %s", GUILD_ID)

# ---------------------------------------------------------------------------
# Run (with graceful shutdown)
# ---------------------------------------------------------------------------

SHUTDOWN_GRACE_SECONDS = float(os.environ.get("SHUTDOWN_GRACE_SECONDS", "45"))


async def _drain() -> None:
    """On SIGTERM (a Railway deploy): stop new payments/orders and let running ones finish."""
    from commands import shop as shop_mod
    if shop_mod._shop is not None:
        await shop_mod._shop.shutdown(SHUTDOWN_GRACE_SECONDS)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        print("Missing DISCORD_TOKEN in .env")
        exit(1)
    import asyncio
    from utils.lifecycle import serve
    discord.utils.setup_logging(root=False)   # what bot.run() did
    try:
        asyncio.run(serve(bot, DISCORD_TOKEN, _drain))
    except KeyboardInterrupt:
        pass
