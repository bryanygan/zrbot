"""An always-on message with the shop's balance at each supplier (oh-my-otp, Nova Labs, Woolix).

It lives in ``SHOP_BALANCE_CHANNEL_ID`` and is edited in place (the message id is kept in the database, so a
restart reuses it; if it's deleted a new one is posted). It refreshes:

* a few seconds after any order settles (``ShopDB.on_order_finished``); a burst of orders makes one refresh
* on a timer, to catch orders placed outside the bot: every 30 min from noon to 2 AM Eastern, every 2 h
  overnight (``SHOP_BALANCE_DAY_MINUTES`` / ``SHOP_BALANCE_NIGHT_MINUTES``); any refresh restarts the timer
* when an admin presses **Refresh**

A supplier that can't be read keeps showing its last known balance, marked with when it was read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import discord
from discord.ext import tasks

from config import SHOP_BALANCE_CHANNEL_ID, SHOP_BALANCE_DAY_MINUTES, SHOP_BALANCE_NIGHT_MINUTES
from utils.shop_utils import fmt
from utils.woolix_client import credits_cost_cents

if TYPE_CHECKING:
    from commands.shop import Shop

logger = logging.getLogger("zrbot.shop.balances")

KV_MESSAGE = "balance_board_message_id"
POKE_DELAY_SECONDS = 8       # after an order: wait a moment so the supplier has booked it, and bursts coalesce
MIN_GAP_SECONDS = 20         # never read the suppliers more often than this (the Refresh button skips it)
READ_TIMEOUT_SECONDS = 25
WOOLIX_LOW_CREDITS = 40      # about $9 of Woolix credits
NOVA_LOW_CENTS = 500         # same as Nova's own low-balance DM

EASTERN = ZoneInfo("America/New_York")   # follows EST/EDT
DAY_START_HOUR, DAY_END_HOUR = 12, 2     # "day" is noon to 2 AM Eastern; the rest is night
TICK_SECONDS = 60

COLOR_OK = 0x2ECC71
COLOR_WARN = 0xF1C40F


def _shop_mod():
    from commands import shop as shop_mod
    return shop_mod


def is_daytime(now: float | None = None) -> bool:
    hour = datetime.fromtimestamp(time.time() if now is None else now, EASTERN).hour
    return hour >= DAY_START_HOUR or hour < DAY_END_HOUR


def poll_interval_seconds(now: float | None = None) -> int:
    return (SHOP_BALANCE_DAY_MINUTES if is_daytime(now) else SHOP_BALANCE_NIGHT_MINUTES) * 60


def _every(minutes: int) -> str:
    return f"{minutes // 60} h" if minutes % 60 == 0 else f"{minutes} min"


def _err_text(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "timed out"
    status = getattr(exc, "status", None)
    return f"HTTP {status}" if isinstance(status, int) and status else exc.__class__.__name__


class BalanceBoard:
    def __init__(self, shop: "Shop"):
        self.shop = shop
        # supplier -> {"cents", "credits", "low", "read_at", "error", "error_at"}
        self.readings: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._poke_pending = False
        self._last_run = 0.0          # monotonic time of the last read (any trigger)
        self.loop = tasks.loop(seconds=TICK_SECONDS)(self._tick)

    @property
    def channel_id(self) -> int | None:
        return int(SHOP_BALANCE_CHANNEL_ID) if str(SHOP_BALANCE_CHANNEL_ID).isdigit() else None

    # ── triggers ───────────────────────────────────────────────────────

    def start(self) -> None:
        if self.channel_id and not self.loop.is_running():
            self.loop.start()

    def stop(self) -> None:
        if self.loop.is_running():
            self.loop.cancel()

    async def _tick(self) -> None:
        """Every minute: read the suppliers if the day/night interval has passed since the last read."""
        if self.shop.draining:
            return
        if self._last_run and time.monotonic() - self._last_run < poll_interval_seconds():
            return
        await self.refresh(force=True)

    def poke(self, _order_id: int | None = None) -> None:
        """An order settled: refresh shortly. Safe to call from anywhere (no-op without a running event loop)."""
        if not self.channel_id or self._poke_pending or not self.loop.is_running():
            return   # before start() (or in tests) there's no board to update
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._poke_pending = True
        self.shop.spawn(self._after_poke())

    async def _after_poke(self) -> None:
        try:
            await asyncio.sleep(POKE_DELAY_SECONDS)
        finally:
            self._poke_pending = False
        await self.refresh(force=True)

    # ── reading ────────────────────────────────────────────────────────

    def _sources(self) -> dict[str, object]:
        out = {}
        if self.shop.otp.configured:
            out["otp"] = self._read_otp
        if self.shop.nova.configured:
            out["nova"] = self._read_nova
        if self.shop.woolix.configured:
            out["woolix"] = self._read_woolix
        return out

    async def _read_otp(self) -> dict:
        cents = round(await self.shop.otp.balance() * 100)
        return {"cents": cents, "low": cents < int(self.shop.settings().get("provider_low_balance_cents") or 0)}

    async def _read_nova(self) -> dict:
        cents = await self.shop.nova.client.balance_cents()
        return {"cents": cents, "low": cents < NOVA_LOW_CENTS}

    async def _read_woolix(self) -> dict:
        credits = await self.shop.woolix.client.credit_balance()
        return {"credits": credits, "cents": credits_cost_cents(credits), "low": credits < WOOLIX_LOW_CREDITS}

    async def read_all(self) -> None:
        sources = self._sources()
        for gone in set(self.readings) - set(sources):
            self.readings.pop(gone)
        results = await asyncio.gather(*(asyncio.wait_for(fn(), READ_TIMEOUT_SECONDS) for fn in sources.values()),
                                       return_exceptions=True)
        now = time.time()
        for key, res in zip(sources, results):
            prev = self.readings.get(key, {})
            if isinstance(res, BaseException):
                logger.warning("Balance check failed for %s: %s", key, _err_text(res))
                failures = prev.get("failures", 0) + 1
                self.readings[key] = {**prev, "error": _err_text(res), "error_at": now, "failures": failures}
                if failures == 2:
                    await self.shop.alert_owner(f"provider-down-{key}", f"Two balance checks failed for {key}. Ordering paused until recovery.")
            else:
                self.readings[key] = {**res, "read_at": now, "error": None}

    # ── message ────────────────────────────────────────────────────────

    def embed(self) -> discord.Embed:
        now = int(time.time())
        names = {"otp": "\U0001f3ab oh-my-otp", "nova": "\U0001f680 Nova Labs", "woolix": "\U0001f354 Woolix"}
        e = discord.Embed(title="\U0001f4b0 Supplier balances", color=COLOR_OK)
        warn = False
        total = 0
        for key in ("otp", "nova", "woolix"):
            r = self.readings.get(key)
            if r is None:
                continue
            lines = []
            if r.get("cents") is None:
                lines.append("**?**")
            elif key == "woolix":
                lines.append(f"**{r['credits']:,} credits**")
                lines.append(f"≈ {fmt(r['cents'])}")
            else:
                lines.append(f"**{fmt(r['cents'])}**")
            if r.get("cents") is not None:
                total += r["cents"]
            if r.get("low"):
                lines.append("⚠️ **Low, top up soon**")
                warn = True
            if r.get("error"):
                warn = True
                seen = f" (last read <t:{int(r['read_at'])}:R>)" if r.get("read_at") else ""
                lines.append(f"⚠️ Couldn't check: {r['error']}{seen}")
            e.add_field(name=names[key], value="\n".join(lines)[:1024], inline=True)
        if not self.readings:
            e.description = "No supplier API keys are set."
        else:
            e.description = (f"Total ≈ **{fmt(total)}**\n"
                             f"Updated <t:{now}:R> · refreshes after every order, every "
                             f"{_every(SHOP_BALANCE_DAY_MINUTES)} from noon to 2 AM ET and every "
                             f"{_every(SHOP_BALANCE_NIGHT_MINUTES)} overnight")
        if warn:
            e.color = COLOR_WARN
        e.set_footer(text="Woolix credits are valued at your credit cost.")
        return e

    async def refresh(self, *, force: bool = False) -> str:
        """Re-read every supplier and update (or post) the message."""
        cid = self.channel_id
        if not cid:
            return "SHOP_BALANCE_CHANNEL_ID is not set."
        async with self._lock:
            if not force and time.monotonic() - self._last_run < MIN_GAP_SECONDS:
                return "Checked moments ago."
            self._last_run = time.monotonic()
            await self.read_all()
            return await self._post(cid)

    async def _post(self, cid: int) -> str:
        bot = self.shop.bot
        try:
            channel = bot.get_channel(cid) or await bot.fetch_channel(cid)
        except discord.HTTPException as exc:
            logger.warning("Balance board: can't open channel %s: %s", cid, exc)
            return f"Could not open the balance channel: {exc}"
        embed, view = self.embed(), BalanceView()
        mid = self.shop.db.kv_get(KV_MESSAGE)
        if mid:
            try:
                msg = await channel.fetch_message(int(mid))
                await msg.edit(embed=embed, view=view)
                return "Balance message updated."
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                logger.warning("Balance board: edit failed: %s", exc)
                return f"Could not update the balance message: {exc}"
        try:
            msg = await channel.send(embed=embed, view=view)
        except discord.HTTPException as exc:
            logger.warning("Balance board: post failed: %s", exc)
            return f"Could not post the balance message: {exc}"
        self.shop.db.kv_set(KV_MESSAGE, msg.id)
        return "Balance message posted."


class BalanceRefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=r"shop:balances:refresh"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Refresh", emoji="\U0001f504", style=discord.ButtonStyle.secondary,
                                           custom_id="shop:balances:refresh"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        shop_mod = _shop_mod()
        if not shop_mod.is_admin(interaction.user.id):
            return await interaction.response.send_message("Not authorized.", ephemeral=True)
        await interaction.response.defer()
        await shop_mod.get_shop().balances.refresh(force=True)


class BalanceView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(BalanceRefreshButton())
