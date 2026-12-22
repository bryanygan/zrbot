"""Local-only deployment interlock, queried through Railway SSH."""
import asyncio
import os
from pathlib import Path
import re
import time

SOCKET = Path("/tmp/zrbot-deploy.sock")
QUIET_SECONDS = 900
LEASE_SECONDS = 600


def blockers(db, now):
    checks = {
        "orders": "SELECT COUNT(*) FROM orders WHERE status IN ('processing','held')",
        "payments": "SELECT COUNT(*) FROM payments WHERE status IN ('awaiting','checking','review')",
        "payment requests": "SELECT COUNT(*) FROM pay_requests WHERE status='open'",
        "reservations": "SELECT COUNT(*) FROM card_pool WHERE status='reserved'",
        "memory-only cards": "SELECT COUNT(*) FROM card_pool WHERE status='available' AND data=''",
    }
    result = {}
    for label, sql in checks.items():
        count = db.execute(sql).fetchone()[0]
        if count:
            result[label] = count
    last = db.execute("SELECT MAX(ts) FROM events WHERE user_id IS NOT NULL").fetchone()[0]
    if last and now - last < QUIET_SECONDS:
        result["recent user event"] = 1
    return result


class Guard:
    def __init__(self, bot):
        self.bot = bot
        self.last = 0
        self.until = 0
        self.owner = None
        self.server = None

    def paused(self):
        return time.monotonic() < self.until

    def request(self, action, nonce):
        if not re.fullmatch("[a-f0-9]{32}", nonce):
            return "invalid request"
        if action == "release" and nonce == self.owner:
            self.until = 0
            return "released"
        if action != "acquire" or self.paused() or not self.bot.is_ready():
            return "unavailable"
        shop = self.bot.shop
        if self.last and time.monotonic() - self.last < QUIET_SECONDS:
            return "recent Discord activity"
        if (shop.draining or shop._critical or shop.nova.open_count() or shop.woolix._active
                or any(lock.locked() for lock in shop.user_locks.values())):
            return "busy"
        with shop.db._lock:
            active = blockers(shop.db._conn, time.time())
        if active:
            return str(active)
        # Same event loop as gateway dispatch, with no await between check and pause.
        self.owner = nonce
        self.until = time.monotonic() + LEASE_SECONDS
        return "idle-and-paused"

    async def handle(self, reader, writer):
        try:
            action, nonce = (await asyncio.wait_for(reader.readline(), 3)).decode().split()
            writer.write((self.request(action, nonce) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()

    async def start(self):
        if self.server is None:
            SOCKET.unlink(missing_ok=True)
            self.server = await asyncio.start_unix_server(self.handle, path=str(SOCKET))
            SOCKET.chmod(0o600)

    def install(self):
        import discord
        # on_interaction is dispatched after commands and component callbacks are
        # scheduled. Gate their shared gateway entry point before that happens.
        state = self.bot._connection
        original = state.parsers["INTERACTION_CREATE"]

        def dispatch(data):
            if not self.paused():
                self.last = time.monotonic()
                return original(data)
            interaction = discord.Interaction(data=data, state=state)
            if interaction.type == discord.InteractionType.autocomplete:
                reply = interaction.response.autocomplete([])
            else:
                reply = interaction.response.send_message("Updating the bot. Please retry shortly.", ephemeral=True)
            self.bot.shop.spawn(reply)

        state.parsers["INTERACTION_CREATE"] = dispatch
        self.bot.add_listener(self.start, "on_ready")


async def control(action, nonce):
    reader, writer = await asyncio.open_unix_connection(str(SOCKET))
    writer.write(f"{action} {nonce}\n".encode())
    await writer.drain()
    print((await asyncio.wait_for(reader.readline(), 5)).decode().strip())
    writer.close()


if __name__ == "__main__":
    import sys
    asyncio.run(control(*sys.argv[1:]))
