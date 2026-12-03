"""Run the bot until it stops or receives SIGTERM/SIGINT, then shut down gracefully.

Railway sends SIGTERM before replacing a deployment and waits ``RAILWAY_DEPLOYMENT_DRAINING_SECONDS``
before killing the process. Without a handler Python exits on SIGTERM immediately, cutting off whatever
was running. ``serve`` turns the signal into an orderly shutdown: ``drain()`` runs first (the shop stops
taking new payments/orders and lets running ones finish), then the Discord connection closes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from typing import Awaitable, Callable

logger = logging.getLogger("zrbot.lifecycle")


async def serve(bot, token: str, drain: Callable[[], Awaitable[None]],
                signals: tuple[int, ...] = (signal.SIGTERM, signal.SIGINT)) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    installed = []
    for sig in signals:
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):   # e.g. Windows, or not the main thread
            pass
    try:
        async with bot:
            runner = asyncio.create_task(bot.start(token))
            waiter = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait({runner, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if runner in done:
                    runner.result()          # the bot stopped on its own: re-raise a crash
                    return
                logger.info("Stop signal received: shutting down gracefully")
                try:
                    await drain()
                except Exception:
                    logger.exception("Graceful drain failed")
            finally:
                waiter.cancel()
                await bot.close()
                if not runner.done():
                    runner.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await runner
        logger.info("Shutdown complete")
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
