"""Owner-only card administration. Discord receives a sealed batch, never plaintext from the form."""
import asyncio
import base64
import io
import time
from pathlib import Path

import discord
from discord import app_commands
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import OWNER_ID
from utils import card_pool as cp


class ImportSession:
    def __init__(self):
        self.key = None
        self.until = 0

    def prepare(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.until = time.monotonic() + 900
        public = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                     serialization.PublicFormat.SubjectPublicKeyInfo)
        template = Path(__file__).with_name("card_import.html").read_text(encoding="utf8")
        return template.replace("PUBLIC_KEY_HERE", base64.b64encode(public).decode()).encode()

    def open(self, packet):
        if not self.key or time.monotonic() >= self.until:
            self.key = None
            raise cp.CardPoolError("Run /cards prepare for a new form. Forms expire after 15 minutes.")
        if not packet.startswith(b"ZR1.") or len(packet) > 140000:
            raise cp.CardPoolError("Use only the encrypted output from /cards prepare.")
        try:
            data = base64.b64decode(packet[4:], validate=True)
            key = self.key.decrypt(data[:256], padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),
                                                          algorithm=hashes.SHA256(), label=None))
            text = AESGCM(key).decrypt(data[256:268], data[268:], None).decode("utf-8-sig")
        except Exception:
            raise cp.CardPoolError("Invalid batch. Use the most recent form and try again.") from None
        if len(text.encode()) > cp.MAX_FILE_BYTES or len(text.splitlines()) > cp.MAX_LINES:
            raise cp.CardPoolError("Limit each batch to 500 lines and 100 KB.")
        return cp.parse_cards(text)


async def owner(it):
    if it.user.id == OWNER_ID:
        return True
    await it.response.send_message("Only the bot owner can manage payment cards.", ephemeral=True)
    return False


def setup(bot, shop):
    session = ImportSession()
    pool = shop.woolix.cards
    group = app_commands.Group(name="cards", description="Manage single-use Woolix cards",
                               default_permissions=discord.Permissions(administrator=True))

    @group.command(name="prepare", description="Download a one-time offline form for a text file or pasted cards")
    async def prepare(interaction: discord.Interaction):
        if not await owner(interaction):
            return
        if not pool.enabled:
            return await interaction.response.send_message("The pool key is unavailable.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        form = await asyncio.to_thread(session.prepare)
        asyncio.get_running_loop().call_later(901, expire, session.until)
        await interaction.followup.send(
            "Save and open this form locally. Load a .txt or paste lines there. Use /cards add with its encrypted "
            "output within 15 minutes. Never send raw card data to Discord. For approved pre-authorization storage only, choose persist:true to save unused cards including CVVs encrypted across restarts. Keep the pool out of backups.",
            file=discord.File(io.BytesIO(form), filename="prepare-cards.html"), ephemeral=True)

    def expire(until):
        if session.until == until:
            session.key = None

    async def ingest(it, packet, persist):
        try:
            cards, errors = session.open(packet.strip())
            if errors or not cards:
                details = "\n".join(f"Line {n}: {why}" for n, why in errors[:12])
                raise cp.CardPoolError("Nothing imported. Fix the file and use the same form again.\n" + details)
            added, duplicates = pool.add_many(cards, persist=persist)
            cards.clear()
            session.key = None
        except OSError:
            return await it.followup.send("Storage unavailable. Check /cards status before retrying.", ephemeral=True)
        except cp.CardPoolError as exc:
            return await it.followup.send(str(exc), ephemeral=True)
        await it.followup.send(f"Added {added}, skipped {duplicates} duplicates. {pool.available_count()} available, {pool.persisted_count()} saved across restarts.",
                               ephemeral=True)
        await shop.woolix.check_pool()

    class Paste(discord.ui.Modal, title="Import encrypted cards"):
        batch = discord.ui.TextInput(label="Encrypted ZR1 output only", style=discord.TextStyle.paragraph,
                                     placeholder="Use /cards prepare first. Never paste raw card data.")

        def __init__(self, persist):
            super().__init__()
            self.persist = persist

        async def on_submit(self, interaction):
            if await owner(interaction):
                await interaction.response.defer(ephemeral=True, thinking=True)
                await ingest(interaction, self.batch.value.encode(), self.persist)

    @group.command(name="add", description="Import encrypted output from /cards prepare by attachment or paste")
    @app_commands.describe(batch="Encrypted .zr1 file only. Omit for encrypted paste.",
                           persist="Save encrypted unused cards incl. CVVs only if permitted before authorization. No backups.")
    async def add(interaction: discord.Interaction, batch: discord.Attachment = None, persist: bool = False):
        if not await owner(interaction):
            return
        if not batch:
            return await interaction.response.send_modal(Paste(persist))
        if not batch.filename.endswith(".zr1") or batch.size > 140000:
            return await interaction.response.send_message("Choose the .zr1 file from /cards prepare.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            packet = await batch.read()
        except discord.HTTPException:
            return await interaction.followup.send("Cannot read this attachment. Please retry.", ephemeral=True)
        await ingest(interaction, packet, persist)

    @group.command(name="status", description="See inventory and the most recent masked card records")
    async def status(interaction: discord.Interaction):
        if not await owner(interaction):
            return
        counts = pool.counts()
        lines = [" / ".join(f"{k}: {v}" for k, v in counts.items())]
        saved = pool.persisted_count()
        lines.append(f"Saved across restarts: {saved} / Memory only: {counts[cp.AVAILABLE] - saved}")
        if not pool.enabled:
            lines.append("Pool locked. Check CARD_POOL_KEY and the volume before clearing.")
        lines.extend(f"#{r['id']} ending {r['last4']} · {r['status']}" for r in pool.listing(25))
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @group.command(name="clear", description="Clear inventory and masked history. Submitted cards stay blocked.")
    @app_commands.describe(confirm="Set true to confirm clearing the entire pool")
    async def clear(interaction: discord.Interaction, confirm: bool):
        if not await owner(interaction):
            return
        if not confirm:
            return await interaction.response.send_message("Nothing cleared.", ephemeral=True)
        try:
            deleted = pool.clear_all()
        except cp.CardPoolError as exc:
            return await interaction.response.send_message(str(exc), ephemeral=True)
        session.key = None
        await interaction.response.send_message(f"Cleared {deleted} records. Submitted cards remain blocked.", ephemeral=True)
        await shop.woolix.check_pool()

    bot.tree.add_command(group)
