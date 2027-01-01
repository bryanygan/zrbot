"""Pure helpers for shop categories, search, pricing summaries, directions, and order stages."""

from __future__ import annotations

from urllib.parse import quote_plus

from utils.shop_utils import fmt

CATEGORY_ORDER = ("restaurants", "drinks", "coupons", "other")
CATEGORY_META: dict[str, dict[str, str]] = {
    "restaurants": {
        "label": "Restaurants",
        "emoji": "\U0001f354",
        "description": "Pickup and delivery food orders",
    },
    "drinks": {
        "label": "Drinks",
        "emoji": "\u2615",
        "description": "Coffee, smoothies & specialty drinks",
    },
    "coupons": {
        "label": "Coupons",
        "emoji": "\U0001f39f\ufe0f",
        "description": "Instant barcodes & reward accounts",
    },
    "other": {
        "label": "Other",
        "emoji": "\U0001f6cd\ufe0f",
        "description": "More shop services",
    },
}

DRINK_KEYS = {"blackrock", "dbros", "dbros_nova", "ellianos", "peets", "sevenbrew", "tropicalsmoothie"}
DELIVERY_WOOLIX_KEYS = {"smoothieking", "redrobin", "tropicalsmoothie", "peets", "sevennow"}
DELIVERY_NOVA_KEYS = {"fiveguys", "carlsjr", "hardees", "wingstop", "smoothieking", "redrobin", "peets"}


def _base_key(key: str) -> str:
    return key[:-2] if key.endswith("_2") else key


def service_category(key: str, svc: dict) -> str:
    provider = svc.get("provider") or "otp"
    if provider in ("otp", "woolix_coupon"):
        return "coupons"
    if _base_key(key) in DRINK_KEYS:
        return "drinks"
    if provider in ("woolix", "nova"):
        return "restaurants"
    return "other"


def service_fulfillment(key: str, svc: dict) -> set[str]:
    provider = svc.get("provider") or "otp"
    if provider in ("otp", "woolix_coupon"):
        return {"instant"}
    base = _base_key(key)
    out = {"pickup"}
    if provider == "woolix" and base in DELIVERY_WOOLIX_KEYS:
        out.add("delivery")
    elif provider == "nova" and base in DELIVERY_NOVA_KEYS:
        out.add("delivery")
    return out


def fulfillment_badge(key: str, svc: dict) -> str:
    modes = service_fulfillment(key, svc)
    if "instant" in modes:
        return "Instant DM"
    if "delivery" in modes:
        return "Pickup & Delivery"
    return "Pickup"


def service_price_summary(svc: dict) -> str:
    offers = [o for o in (svc.get("offers") or {}).values() if o.get("enabled")]
    if not offers:
        return "Unavailable"
    pct = next((o for o in offers if o.get("percent") is not None), None)
    if pct is not None:
        p = float(pct["percent"])
        off = 100 - p
        min_c = int(pct.get("price_cents") or 0)
        return f"{off:g}% off (min {fmt(min_c)})" if min_c else f"Pay {p:g}%"
    prices = sorted(int(o.get("price_cents") or 0) for o in offers)
    if len(set(prices)) == 1:
        return fmt(prices[0])
    return f"from {fmt(prices[0])}"


def maps_urls(address: str | None) -> tuple[str | None, str | None]:
    """Return (google_maps_url, apple_maps_url) for a store address, or (None, None) if unusable."""
    clean = (address or "").strip()
    if not clean or clean in ("—", "-", "?", "None"):
        return None, None
    q = quote_plus(clean)
    return (
        f"https://www.google.com/maps/search/?api=1&query={q}",
        f"https://maps.apple.com/?q={q}",
    )


def format_error_message(
    what: str,
    *,
    charged: bool = False,
    next_step: str | None = None,
    ref: str | None = None,
) -> str:
    """Standard 3-part customer error message: what happened, charge status, next step."""
    lines = [what.strip()]
    lines.append(
        "Your wallet **was** charged — check your order status before ordering again."
        if charged
        else "You have **not** been charged."
    )
    if next_step:
        lines.append(f"**Next:** {next_step.strip()}")
    if ref:
        lines.append(f"-# Reference: `{ref}`")
    return "\n".join(lines)


def order_meta_from_order(order: dict, db_meta: dict | None = None) -> dict:
    """Extract unified display metadata from an order row + optional supplier meta."""
    meta = dict(db_meta or {})
    items = order.get("items") or []
    first = items[0] if items and isinstance(items[0], dict) else {}
    rc = first.get("receipt") if isinstance(first.get("receipt"), dict) else {}
    store = rc.get("store") or rc.get("address") or first.get("store") or meta.get("store") or ""
    pickup_name = rc.get("pickup_name") or first.get("pickup_name") or meta.get("pickup_name") or ""
    reference = (
        rc.get("pickup_number")
        or rc.get("reference")
        or rc.get("order_id")
        or rc.get("confirmation_code")
        or ""
    )
    ready = rc.get("ready") or first.get("slot") or meta.get("slot") or ""
    deliver_to = first.get("deliver_to") or meta.get("deliver_to") or rc.get("address") or ""
    is_delivery = bool(rc.get("delivery") or first.get("deliver_to") or meta.get("deliver_to") or meta.get("delivery"))
    track_url = rc.get("track_url") if isinstance(rc.get("track_url"), str) and rc.get("track_url", "").startswith("https://") else None
    item_summary = first.get("item") or ""
    if not item_summary and isinstance(rc.get("items"), list) and rc["items"]:
        parts = []
        for it in rc["items"][:5]:
            if isinstance(it, dict):
                parts.append(f"{it.get('quantity', 1)}× {it.get('name', 'Item')}")
        item_summary = ", ".join(parts)
    if not item_summary and isinstance(first.get("items"), list) and first["items"]:
        parts = []
        for it in first["items"][:5]:
            if isinstance(it, dict):
                parts.append(f"{it.get('quantity', 1)}× {it.get('name', 'Item')}")
        item_summary = ", ".join(parts)
    return {
        "store": str(store)[:200] if store else "",
        "pickup_name": str(pickup_name)[:100] if pickup_name else "",
        "reference": str(reference)[:100] if reference else "",
        "ready": str(ready)[:100] if ready else "",
        "deliver_to": str(deliver_to)[:250] if is_delivery and deliver_to else "",
        "is_delivery": is_delivery,
        "track_url": track_url,
        "item_summary": str(item_summary)[:250] if item_summary else "",
    }


def order_stages(order: dict, provider: str | None) -> list[tuple[str, str]]:
    """Build honest status stages from what the bot/supplier actually recorded.

    Never invents restaurant preparation progress.
    """
    status = order["status"]
    has_track = bool(order.get("track_ids"))
    stages: list[tuple[str, str]] = [("\U0001f7e2", "Payment confirmed")]
    if provider == "otp" or provider is None:
        if status == "delivered":
            stages.append(("\U0001f7e2", "Items fulfilled & ready"))
        elif status == "partial":
            stages.append(("\U0001f7e1", f"Partially fulfilled ({order['delivered_qty']}/{order['qty']}) — remainder refunded"))
        elif status == "failed":
            stages.append(("\U0001f534", "Failed — refunded to wallet"))
        elif status == "refunded":
            stages.append(("\u21a9\ufe0f", "Refunded to wallet"))
        elif status == "held":
            stages.append(("\u23f8\ufe0f", "Held for staff review"))
        else:
            stages.append(("\U0001f7e1", "Fulfilling order"))
        return stages

    # Woolix / Nova
    if status == "delivered":
        stages.append(("\U0001f7e2", "Order submitted to supplier"))
        stages.append(("\U0001f7e2", "Confirmed by supplier"))
    elif status == "processing":
        stages.append(("\U0001f7e2" if has_track else "\U0001f7e1",
                       "Order submitted to supplier" if has_track else "Submitting order"))
        stages.append(("\U0001f7e1", "Waiting for supplier confirmation"))
    elif status == "held":
        stages.append(("\U0001f7e1", "Outcome unclear — held for staff check"))
        stages.append(("\u26aa", "Please do not reorder yet"))
    elif status == "failed":
        stages.append(("\U0001f534", "Order not placed — refunded to wallet"))
    elif status == "refunded":
        stages.append(("\u21a9\ufe0f", "Refunded to wallet"))
    return stages


def search_services(services: list[tuple[str, dict]], query: str) -> list[tuple[str, dict]]:
    """Case-insensitive substring + token match over service name, key, description, and category."""
    q = (query or "").strip().lower()
    if not q:
        return services
    tokens = [t for t in q.split() if t]
    scored: list[tuple[int, str, dict]] = []
    for key, svc in services:
        name = (svc.get("name") or "").lower()
        desc = (svc.get("description") or "").lower()
        cat = service_category(key, svc)
        modes = " ".join(sorted(service_fulfillment(key, svc)))
        haystack = f"{key} {name} {desc} {cat} {modes}"
        if all(t in haystack for t in tokens):
            score = 0 if name.startswith(q) else (1 if q in name else (2 if q in key else 3))
            scored.append((score, key, svc))
    scored.sort(key=lambda item: (item[0], item[2].get("name", item[1]).lower()))
    return [(k, v) for _, k, v in scored]
