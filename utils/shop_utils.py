"""Pure helpers for the shop (no Discord imports, easy to unit test)."""

from __future__ import annotations

import math
import re
from urllib.parse import quote

# Custom emojis uploaded to this bot's application (Developer Portal -> Emojis).
PAYMENT_EMOJIS: dict[str, str] = {
    "zelle": "<:zelle:1576511919714476053>",
    "cashapp": "<:cashapp:1576511918498250784>",
    "paypal": "<:paypal:1576511917269323927>",
    "crypto": "<:crypto:1576511915885076571>",
    "venmo": "<:venmo:1576511914081788085>",
    "card": "<:card:1576512154725785741>",
}


# Extra notes shown on /prinpayments amount requests (the payment goes to these accounts).
DIRECT_METHOD_NOTES: dict[str, str] = {
    "zelle": "Name is **Bryan Gan**.",
    "venmo": "Friends & Family. Last 4 digits: **0054** (if asked).",
    "paypal": "Friends & Family only.",
    "cashapp": "Must be sent from your Cash App balance.",
}


def method_with_emoji(method: str, label: str) -> str:
    emoji = PAYMENT_EMOJIS.get(method)
    return f"{emoji} {label}" if emoji else label


_MONEY_RE = re.compile(r"^\$?\s*([0-9]{1,12}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,3})(?:\.([0-9]{1,2}))?$")


def fmt(cents: int | None) -> str:
    if cents is None:
        return "?"
    sign = "-" if cents < 0 else ""
    cents = abs(int(cents))
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def parse_money(text: str) -> int | None:
    """Parse "$12.50", "12.5", "12" into cents. Returns None if invalid."""
    text = (text or "").strip()
    m = _MONEY_RE.match(text)
    if not m:
        return None
    whole, frac = m.group(1).replace(",", ""), (m.group(2) or "")
    return int(whole) * 100 + int((frac + "00")[:2])


def card_charge_cents(amount_cents: int, fee_percent: float, fee_fixed_cents: int) -> int:
    """Total to charge by card so that, after Stripe's fee, ``amount_cents`` remains."""
    if fee_percent <= 0 and fee_fixed_cents <= 0:
        return amount_cents
    return math.ceil((amount_cents + fee_fixed_cents) / (1 - fee_percent / 100) - 1e-9)


def payment_link(method: str, handle: str, charge_cents: int, code: str) -> str | None:
    """A deep link that pre-fills the payment where the provider supports it."""
    amount = f"{charge_cents / 100:.2f}"
    handle = (handle or "").strip()
    if method == "cashapp" and handle:
        return f"https://cash.app/{'$' + handle.lstrip('$')}/{amount}"
    if method == "venmo" and handle:
        user = handle.lstrip("@")
        return (f"https://venmo.com/?txn=pay&audience=private&recipients={quote(user)}"
                f"&amount={amount}&note={quote(code)}")
    idx = handle.lower().find("paypal.me/")
    if method == "paypal" and idx >= 0:
        user = handle[idx + len("paypal.me/"):].strip("/").split("/")[0]
        if user:
            return f"https://paypal.me/{quote(user)}/{amount}USD"
    return None


def method_instructions(method: str, handle: str, charge_cents: int, code: str) -> list[str]:
    amt = fmt(charge_cents)
    if method == "cashapp":
        return [
            f"Open Cash App and send **exactly {amt}** to **{handle}**.",
            f"In the **For** field, type only your code: `{code}`",
        ]
    if method == "venmo":
        return [
            f"Send **exactly {amt}** to **{handle}** on Venmo (personal payment, not goods & services).",
            f"In the note, type only your code: `{code}`",
        ]
    if method == "zelle":
        return [
            f"Send **exactly {amt}** with Zelle to **{handle}**.",
            f"In the **memo**, type only your code: `{code}`",
        ]
    if method == "paypal":
        return [
            f"Send **exactly {amt}** on PayPal to **{handle}** as **Friends & Family**.",
            f"In the note, type only your code: `{code}`",
        ]
    if method == "card":
        return [
            f"Press **Pay by card** and pay **{amt}** on the secure Stripe checkout page.",
            "Your wallet is credited automatically once Stripe confirms the payment.",
        ]
    return [f"Send **{amt}** with the code `{code}`."]


def round_to(cents: float, step_cents: int) -> int:
    if step_cents <= 1:
        return int(round(cents))
    return int(math.ceil(cents / step_cents - 1e-9) * step_cents)
