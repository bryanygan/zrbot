"""/shoplog: everything the bot knows about an order, payment or customer, as a text file to read or paste.

    /shoplog order order_id:12      the order, its supplier ids and receipt, and every step it went through
    /shoplog payment code:ZR-AB12CD  a top up / payment request and every step (email match, review, credit)
    /shoplog user user:@someone     their wallet, recent orders and payments, and their latest steps
    /shoplog search text:E-1A2B3C   lines in the log file containing some text (an error reference, a job id…)
    /shoplog file lines:500         the end of the log file

Admin only. Secrets and card numbers are redacted before anything is stored, so the files are safe to paste.
"""

from __future__ import annotations

import io
import json
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.logsafe import redact, tail
from utils.shop_utils import fmt

if TYPE_CHECKING:
    from commands.shop import Shop


def ts(t: float | None) -> str:
    if not t:
        return "-"
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%m-%d %H:%M:%S.") + f"{int(t * 1000) % 1000:03d}"


def timeline_text(events: list[dict]) -> str:
    if not events:
        return "  (no recorded steps)\n"
    lines = []
    for ev in events:
        ids = " ".join(x for x in (f"order#{ev['order_id']}" if ev.get("order_id") else "",
                                   f"payment#{ev['payment_id']}" if ev.get("payment_id") else "") if x)
        detail = json.dumps(ev.get("detail") or {}, ensure_ascii=False, default=str, separators=(", ", ": "))
        lines.append(f"  {_clock(ev['ts'])}  [{ev['source']}] {ev['event']}{(' ' + ids) if ids else ''}  {detail}")
    return "\n".join(lines) + "\n"


def order_report(shop: "Shop", order: dict) -> str:
    s = shop.settings()
    svc, off = shop.offer_info(s, order["service"], order["offer"])
    name = svc["name"] if svc else order["service"]
    provider = (svc or {}).get("provider") or "otp"
    meta = shop.db.kv_get(f"{'nova' if provider == 'nova' else 'woolix'}_meta:{order['id']}") or {}
    profit = order["total_cents"] - order["refunded_cents"] - order["cost_cents"]
    out = [
        f"ORDER #{order['id']}  {name}  ({order['service']} / offer {order['offer']} / supplier {provider})",
        f"customer:   {order['user_id']}  (<@{order['user_id']}>)",
        f"status:     {order['status']}   delivered {order['delivered_qty']}/{order['qty']}",
        f"created:    {ts(order['created_at'])}    last update: {ts(order['updated_at'])}",
        f"charged:    {fmt(order['total_cents'])} ({order['qty']} x {fmt(order['unit_price_cents'])})   "
        f"refunded: {fmt(order['refunded_cents'])}   our cost: {fmt(order['cost_cents'])}   profit: {fmt(profit)}",
        f"supplier ids: {', '.join(map(str, order['track_ids'])) or '-'}",
        f"error:      {order.get('error') or '-'}",
        f"wallet now: {fmt(shop.db.get_balance(order['user_id']))}",
        "",
        "CONTEXT (store, item, cart, pickup name…):",
        "  " + (json.dumps(meta, ensure_ascii=False, default=str) if meta else "-"),
        "",
        f"DELIVERED ITEMS / RECEIPT ({len(order['items'])}):",
    ]
    for i, item in enumerate(order["items"], 1):
        out.append(f"  {i}. {json.dumps(item, ensure_ascii=False, default=str)}")
    if not order["items"]:
        out.append("  -")
    out += ["", "TIMELINE (UTC):", timeline_text(shop.db.events_for(order_id=order["id"]))]
    return "\n".join(out)


def payment_report(shop: "Shop", p: dict) -> str:
    out = [
        f"PAYMENT #{p['id']}  code {p['code']}  ({p['method']}, {p.get('kind')})",
        f"customer:   {p['user_id']}  (<@{p['user_id']}>)",
        f"status:     {p['status']}",
        f"amount:     {fmt(p['amount_cents'])}   to pay: {fmt(p['charge_cents'])}   "
        f"credited: {fmt(p.get('credited_cents') or 0)}",
        f"created:    {ts(p['created_at'])}   expires: {ts(p.get('expires_at'))}   resolved: {ts(p.get('resolved_at'))}",
        f"resolved by: {p.get('resolved_by') or '-'}   note: {p.get('resolution_note') or '-'}",
        f"request:    {p.get('request_id') or '-'}   handle: {p.get('handle') or '-'}",
        f"email:      {p.get('email_message_id') or '-'}",
        f"            {p.get('email_summary') or ''}",
        f"stripe:     {'checkout link created' if p.get('stripe_url') else '-'}",
        "",
        "TIMELINE (UTC):",
        timeline_text(shop.db.events_for(payment_id=p["id"])),
    ]
    return "\n".join(out)


def user_report(shop: "Shop", user_id: int, limit: int = 400) -> str:
    out = [f"CUSTOMER {user_id}  (<@{user_id}>)", f"wallet: {fmt(shop.db.get_balance(user_id))}", "", "RECENT ORDERS:"]
    for o in shop.db.orders_for_user(user_id, 15):
        out.append(f"  #{o['id']}  {ts(o['created_at'])}  {o['service']}/{o['offer']}  {o['status']}  "
                   f"{fmt(o['total_cents'])}  refunded {fmt(o['refunded_cents'])}  ids {o['track_ids']}"
                   + (f"  error: {o['error']}" if o.get("error") else ""))
    out += ["", "RECENT PAYMENTS:"]
    for p in shop.db.payments_for_user(user_id, 15):
        out.append(f"  #{p['id']}  {p['code']}  {ts(p['created_at'])}  {p['method']}  {p['status']}  "
                   f"{fmt(p['charge_cents'])}  credited {fmt(p.get('credited_cents') or 0)}")
    out += ["", "WALLET LEDGER (newest first):"]
    for row in shop.db.ledger_for(user_id, 25):
        out.append(f"  {ts(row['created_at'])}  {row['delta_cents']:+d}c -> {fmt(row['balance_after_cents'])}  "
                   f"{row['kind']}  {row.get('ref') or ''}  {row.get('note') or ''}")
    out += ["", f"LATEST STEPS (up to {limit}, UTC):", timeline_text(shop.db.events_for(user_id=user_id, limit=limit))]
    return "\n".join(out)


def as_file(text: str, name: str) -> discord.File:
    header = f"# zrbot log export, {ts(time.time())}. Secrets and card numbers are redacted.\n\n"
    return discord.File(io.BytesIO(redact(header + text).encode("utf-8")), filename=name)


def setup(bot: commands.Bot, shop: "Shop") -> None:
    from commands.shop_admin import _deny

    group = app_commands.Group(
        name="shoplog", description="Admin: full history of an order, payment or customer, as a file",
        default_permissions=discord.Permissions(administrator=True),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True))

    async def send(interaction: discord.Interaction, summary: str, text: str, name: str):
        await interaction.response.send_message(summary[:1900], file=as_file(text, name), ephemeral=True)

    @group.command(name="order", description="Everything about one order: supplier ids, receipt and every step")
    @app_commands.describe(order_id="The order number (shown on receipts as Order #…)")
    async def order_cmd(interaction: discord.Interaction, order_id: int):
        if await _deny(interaction):
            return
        order = shop.db.get_order(order_id)
        if order is None:
            return await interaction.response.send_message(f"No order #{order_id}.", ephemeral=True)
        await send(interaction, f"Order **#{order_id}**: `{order['status']}`, {fmt(order['total_cents'])}, "
                                f"<@{order['user_id']}>", order_report(shop, order), f"order-{order_id}.txt")

    @group.command(name="payment", description="Everything about a top up or payment request")
    @app_commands.describe(code="The payment code (ZR-…) or payment number")
    async def payment_cmd(interaction: discord.Interaction, code: str):
        if await _deny(interaction):
            return
        code = code.strip()
        p = shop.db.get_payment(int(code)) if code.isdigit() else shop.db.get_payment_by_code(code.upper())
        if p is None:
            return await interaction.response.send_message(f"No payment `{code}`.", ephemeral=True)
        await send(interaction, f"Payment **{p['code']}**: `{p['status']}`, {fmt(p['charge_cents'])}, <@{p['user_id']}>",
                   payment_report(shop, p), f"payment-{p['code']}.txt")

    @group.command(name="user", description="A customer's wallet, orders, payments and latest steps")
    @app_commands.describe(user="The customer", user_id="Or their user ID (if they've left the server)")
    async def user_cmd(interaction: discord.Interaction, user: discord.User | None = None, user_id: str | None = None):
        if await _deny(interaction):
            return
        uid = user.id if user else (int(user_id) if user_id and user_id.strip().isdigit() else None)
        if uid is None:
            return await interaction.response.send_message("Pick a user or give a user ID.", ephemeral=True)
        await send(interaction, f"Customer <@{uid}>: wallet {fmt(shop.db.get_balance(uid))}",
                   user_report(shop, uid), f"user-{uid}.txt")

    @group.command(name="search", description="Find lines in the log file (an error reference, job id, payment code…)")
    @app_commands.describe(text="What to look for, e.g. E-1A2B3C", lines="Most matching lines to return (default 300)")
    async def search_cmd(interaction: discord.Interaction, text: str, lines: app_commands.Range[int, 1, 5000] = 300):
        if await _deny(interaction):
            return
        found = tail(lines=lines, grep=text.strip())
        await send(interaction, f"{len(found.splitlines()) if found else 0} line(s) matching `{text[:80]}`",
                   found or "(nothing found in the current log files)", "log-search.txt")

    @group.command(name="file", description="The end of the bot's log file")
    @app_commands.describe(lines="How many lines (default 500)")
    async def file_cmd(interaction: discord.Interaction, lines: app_commands.Range[int, 1, 20000] = 500):
        if await _deny(interaction):
            return
        await send(interaction, f"Last {lines} log lines", tail(lines=lines) or "(log file is empty)", "zrbot-log.txt")

    bot.tree.add_command(group)
