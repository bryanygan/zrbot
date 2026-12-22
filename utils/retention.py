"""Retention & rewards engine: happy hour, VIP discounts, promo codes, cashback, and referrals.

All financial rewards and discounts default to OFF (False / 0) until the owner enables them.
Every discounted price is floored at cost + configured minimum margin so promotions cannot cause a loss.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - fallback when tzdata is unavailable
    EASTERN = timezone.utc

logger = logging.getLogger("zrbot.retention")

RETENTION_DEFAULTS: dict[str, Any] = {
    "loyalty_enabled": False,
    "cashback_percent": 0.0,
    "cashback_min_profit_cents": 25,
    "referral_enabled": False,
    "referral_referrer_cents": 0,
    "referral_referee_cents": 0,
    "referral_min_order_cents": 300,
    "happy_hour_enabled": False,
    "happy_hour_percent": 0.0,
    "happy_hour_start_hour": 14,
    "happy_hour_end_hour": 17,
    "happy_hour_services": [],
    "vip_enabled": False,
    "vip_role_id": "",
    "vip_discount_percent": 0.0,
    "max_total_discount_percent": 25.0,
}


def retention_settings(settings: dict) -> dict[str, Any]:
    raw = settings.get("retention") or {}
    return {**RETENTION_DEFAULTS, **raw}


@dataclass
class PriceBreakdown:
    base_cents: int
    final_cents: int
    discount_cents: int = 0
    labels: list[str] = field(default_factory=list)
    promo_code: str | None = None
    promo_discount_cents: int = 0


def is_happy_hour_now(settings: dict, service_key: str | None = None, now: float | None = None) -> bool:
    r = retention_settings(settings)
    if not r.get("happy_hour_enabled") or float(r.get("happy_hour_percent") or 0) <= 0:
        return False
    allowed = [s.strip() for s in (r.get("happy_hour_services") or []) if s and s.strip()]
    if service_key and allowed:
        base = service_key[:-2] if service_key.endswith("_2") else service_key
        if service_key not in allowed and base not in allowed:
            return False
    ts = now if now is not None else time.time()
    hour = datetime.fromtimestamp(ts, tz=EASTERN).hour
    start = int(r.get("happy_hour_start_hour", 0)) % 24
    end = int(r.get("happy_hour_end_hour", 0)) % 24
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def validate_promo(
    db,
    code: str | None,
    user_id: int,
    service_key: str | None,
    order_cents: int,
    *,
    now: float | None = None,
    allow_wallet_credit: bool = False,
) -> tuple[dict | None, str | None]:
    """Validate a promo code. Returns (promo_dict, None) or (None, customer_error)."""
    norm = (code or "").strip().upper()
    if not norm:
        return None, "Enter a promo code."
    promo = db.get_promo(norm)
    if not promo or not promo.get("active"):
        return None, f"Promo code `{norm}` wasn't found or is inactive."
    ts = now if now is not None else time.time()
    if promo.get("expires_at") and ts > float(promo["expires_at"]):
        return None, f"Promo code `{norm}` has expired."
    if promo["kind"] == "wallet_credit" and not allow_wallet_credit:
        return None, f"`{norm}` is a wallet credit code — redeem it with `/rewards`."
    if promo["kind"] != "wallet_credit" and allow_wallet_credit:
        return None, f"`{norm}` is an order discount code — apply it at checkout."
    max_uses = int(promo.get("max_uses") or 0)
    if max_uses > 0 and int(promo.get("uses") or 0) >= max_uses:
        return None, f"Promo code `{norm}` has reached its usage limit."
    per_user = int(promo.get("per_user_limit") or 1)
    if per_user > 0 and db.count_promo_uses_by_user(norm, user_id) >= per_user:
        return None, f"You've already used promo code `{norm}`."
    if promo["kind"] != "wallet_credit":
        min_order = int(promo.get("min_order_cents") or 0)
        if order_cents < min_order:
            return None, f"Promo code `{norm}` requires an order of at least **${min_order / 100:.2f}**."
        svcs = promo.get("services") or []
        if svcs and service_key:
            base = service_key[:-2] if service_key.endswith("_2") else service_key
            if service_key not in svcs and base not in svcs:
                return None, f"Promo code `{norm}` doesn't apply to this service."
    return promo, None


def compute_price_breakdown(
    settings: dict,
    base_price_cents: int,
    floor_cents: int,
    *,
    service_key: str | None = None,
    is_vip: bool = False,
    promo: dict | None = None,
    now: float | None = None,
) -> PriceBreakdown:
    """Compute final price after happy hour, VIP, and promo discounts, respecting margin floor and cap."""
    base = max(1, int(base_price_cents))
    floor = max(1, int(floor_cents))
    r = retention_settings(settings)

    pct_discount = 0.0
    fixed_discount = 0
    labels: list[str] = []
    promo_code: str | None = None
    promo_raw_disc = 0

    if is_happy_hour_now(settings, service_key, now=now):
        hh_pct = max(0.0, float(r.get("happy_hour_percent") or 0))
        if hh_pct > 0:
            pct_discount += hh_pct
            labels.append(f"Happy Hour (-{hh_pct:g}%)")

    if r.get("vip_enabled") and is_vip:
        vip_pct = max(0.0, float(r.get("vip_discount_percent") or 0))
        if vip_pct > 0:
            pct_discount += vip_pct
            labels.append(f"VIP (-{vip_pct:g}%)")

    if promo and promo.get("kind") in ("percent", "fixed_cents"):
        promo_code = promo["code"]
        if promo["kind"] == "percent":
            d = math.floor(base * max(0, int(promo["value"])) / 100)
        else:
            d = max(0, int(promo["value"]))
        cap_d = int(promo.get("max_discount_cents") or 0)
        if cap_d > 0:
            d = min(d, cap_d)
        promo_raw_disc = d
        fixed_discount += d
        labels.append(f"Promo {promo_code}")

    if pct_discount == 0 and fixed_discount == 0:
        return PriceBreakdown(base_cents=base, final_cents=base)

    total_raw_disc = math.floor(base * pct_discount / 100) + fixed_discount
    max_pct = max(0.0, min(100.0, float(r.get("max_total_discount_percent") or 25.0)))
    max_disc = math.floor(base * max_pct / 100)
    allowed_disc = min(total_raw_disc, max_disc)
    final = max(base - allowed_disc, floor, 1)
    actual_disc = max(0, base - final)

    if actual_disc <= 0:
        return PriceBreakdown(base_cents=base, final_cents=base)

    promo_actual = min(promo_raw_disc, actual_disc) if promo_code else 0
    return PriceBreakdown(
        base_cents=base,
        final_cents=final,
        discount_cents=actual_disc,
        labels=labels,
        promo_code=promo_code if promo_actual > 0 else None,
        promo_discount_cents=promo_actual,
    )


def calculate_cashback_cents(settings: dict, total_cents: int, cost_cents: int, status: str) -> int:
    """Compute loyalty cashback for a delivered order, respecting the minimum profit margin guard."""
    if status != "delivered":
        return 0
    r = retention_settings(settings)
    if not r.get("loyalty_enabled"):
        return 0
    pct = float(r.get("cashback_percent") or 0)
    if pct <= 0 or total_cents <= 0:
        return 0
    min_profit = max(0, int(r.get("cashback_min_profit_cents") or 0))
    profit = max(0, int(total_cents) - max(0, int(cost_cents)))
    max_cb = max(0, profit - min_profit)
    raw = math.floor(int(total_cents) * pct / 100)
    return min(raw, max_cb)


def apply_order_rewards(db, order_id: int) -> dict[str, int | None]:
    """Idempotently credit loyalty cashback and first-order referral rewards for a delivered order."""
    out: dict[str, int | None] = {
        "cashback_cents": 0,
        "referrer_id": None,
        "referrer_reward": 0,
        "referee_reward": 0,
    }
    order = db.get_order(order_id)
    if not order or order["status"] != "delivered":
        return out
    settings = db.get_settings()
    r = retention_settings(settings)
    net_paid = max(0, int(order["total_cents"]) - int(order["refunded_cents"]))

    # Cashback (once per order)
    if not int(order.get("cashback_cents") or 0):
        cb = calculate_cashback_cents(settings, net_paid, int(order.get("cost_cents") or 0), order["status"])
        if cb > 0 and db.credit_order_cashback(order_id, cb):
            out["cashback_cents"] = cb

    # Referral reward (once per referee, on qualifying first delivered order)
    if r.get("referral_enabled"):
        min_ord = max(0, int(r.get("referral_min_order_cents") or 0))
        ref_row = db.get_referral_for_referee(order["user_id"])
        if ref_row and ref_row["status"] == "pending" and net_paid >= min_ord:
            rr_amt = max(0, int(r.get("referral_referrer_cents") or 0))
            re_amt = max(0, int(r.get("referral_referee_cents") or 0))
            if (rr_amt > 0 or re_amt > 0) and db.reward_referral(order["user_id"], order_id, rr_amt, re_amt):
                out["referrer_id"] = ref_row["referrer_id"]
                out["referrer_reward"] = rr_amt
                out["referee_reward"] = re_amt
    return out
