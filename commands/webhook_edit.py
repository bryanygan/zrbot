"""/editwebhook — admin command to edit webhook messages in-place via a pre-filled modal."""

from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from config import SHOP_ADMIN_IDS

logger = logging.getLogger("zrbot.webhook_edit")

_MSG_LINK_RE = re.compile(r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)")


def parse_message_ref(ref: str, default_channel_id: int | None = None) -> tuple[int | None, int | None]:
    """Parse a Discord message link or raw message ID into ``(channel_id, message_id)``."""
    raw = ref.strip()
    m = _MSG_LINK_RE.match(raw)
    if m:
        return int(m.group(1)), int(m.group(2))
    if raw.isdigit():
        return default_channel_id, int(raw)
    return None, None


class EditWebhookModal(discord.ui.Modal, title="Edit Webhook Message"):
    content = discord.ui.TextInput(
        label="Message Content",
        style=discord.TextStyle.paragraph,
        max_length=2000,
        required=True,
    )

    def __init__(self, webhook: discord.Webhook, message_id: int, current_content: str):
        super().__init__()
        self.webhook = webhook
        self.message_id = message_id
        self.content.default = (current_content or "")[:2000]

    async def on_submit(self, interaction: discord.Interaction):
        await self.webhook.edit_message(self.message_id, content=self.content.value)
        await interaction.response.send_message(
            f"Updated webhook message `{self.message_id}`.", ephemeral=True
        )


def setup(bot: commands.Bot) -> None:
    @bot.tree.command(name="editwebhook", description="Admin: edit a webhook message using a pre-filled modal")
    @app_commands.describe(
        message="Message ID or full Discord message link",
        channel="Channel containing the message (defaults to current channel or link's channel)",
    )
    async def editwebhook(
        interaction: discord.Interaction,
        message: str,
        channel: discord.TextChannel | None = None,
    ):
        if interaction.user.id not in SHOP_ADMIN_IDS:
            return await interaction.response.send_message("Only admins can use this command.", ephemeral=True)

        default_ch_id = channel.id if channel else (interaction.channel.id if interaction.channel else None)
        ch_id, msg_id = parse_message_ref(message, default_channel_id=default_ch_id)
        if ch_id is None or msg_id is None:
            return await interaction.response.send_message(
                "Provide a valid message ID or Discord message link.", ephemeral=True
            )

        target_ch = channel if (channel and channel.id == ch_id) else interaction.guild.get_channel(ch_id)
        if target_ch is None or not isinstance(target_ch, discord.TextChannel):
            return await interaction.response.send_message(
                f"Could not access text channel `{ch_id}`.", ephemeral=True
            )

        try:
            target_msg = await target_ch.fetch_message(msg_id)
        except discord.NotFound:
            return await interaction.response.send_message(
                f"Message `{msg_id}` not found in {target_ch.mention}.", ephemeral=True
            )
        except discord.HTTPException as exc:
            return await interaction.response.send_message(f"Failed to fetch message: {exc}", ephemeral=True)

        if not target_msg.webhook_id:
            return await interaction.response.send_message(
                "That message was not sent by a webhook.", ephemeral=True
            )

        webhooks = await target_ch.webhooks()
        webhook = next((w for w in webhooks if w.id == target_msg.webhook_id and w.token), None)
        if webhook is None:
            return await interaction.response.send_message(
                "No editable webhook (with token) found for that message in this channel.", ephemeral=True
            )

        await interaction.response.send_modal(EditWebhookModal(webhook, msg_id, target_msg.content))

    logger.info("Registered /editwebhook")
