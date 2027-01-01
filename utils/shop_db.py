"""SQLite storage for the shop: wallets, ledger, payments, orders and settings.

All money is stored as integer cents. Every balance change goes through a
transaction that also writes a ledger row, so balances are always auditable.
"""

from __future__ import annotations

import copy
import json
import logging
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable

from utils.nova_client import SERVICES as NOVA_SERVICES
from utils.woolix_client import CREDIT_COST_CENTS_PER_ORDER, DEFAULT_PRICE_CENTS, SERVICES as WOOLIX_SERVICES

# Payment code alphabet: no 0/O/1/I to avoid customers mistyping codes.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_PREFIX = "ZR"

# Payment statuses
AWAITING = "awaiting"      # code issued, customer hasn't pressed "I paid"
CHECKING = "checking"      # customer pressed "I paid", bot is looking for it
REVIEW = "review"          # sent to the owner for a manual decision
COMPLETED = "completed"
DENIED = "denied"
EXPIRED = "expired"
CANCELLED = "cancelled"

ACTIVE_PAYMENT_STATUSES = (AWAITING, CHECKING, REVIEW)

# Payment kinds
KIND_WALLET = "wallet"   # shop top up: credits the customer's wallet
KIND_DIRECT = "direct"   # /prinpayments amount request: paid to the owner, no wallet credit

# Payment request statuses (/prinpayments amount:...)
REQ_OPEN = "open"
REQ_PAID = "paid"
REQ_CANCELLED = "cancelled"

# Order statuses
ORDER_PROCESSING = "processing"
ORDER_DELIVERED = "delivered"
ORDER_PARTIAL = "partial"
ORDER_FAILED = "failed"
ORDER_REFUNDED = "refunded"
EVENT_RETENTION_SECONDS = 365 * 86400
ORDER_HELD = "held"          # charged, outcome unknown: staff decides (/refund, or deliver by hand)


DEFAULT_SETTINGS: dict[str, Any] = {
    "shop_open": True,
    "services": {
        "cvs": {
            "name": "CVS",
            "emoji": "\U0001f48a",
            "api_service": "cvs",
            "enabled": True,
            "description": "CVS ExtraCare coupons, delivered as a scannable barcode. Valid for 2 days after purchase.",
            # Every denomination oh-my-otp sells ($1-$20). Costs are oh-my-otp's prices (Dec 2026); the real cost
            # of each order is recorded from the purchase response. Out-of-stock ones are hidden automatically.
            "offers": {
                "1": {"label": "$1 off", "price_cents": 15, "cost_cents": 5, "enabled": True},
                "2": {"label": "$2 off", "price_cents": 25, "cost_cents": 10, "enabled": True},
                "3": {"label": "$3 off", "price_cents": 35, "cost_cents": 15, "enabled": True},
                "4": {"label": "$4 off", "price_cents": 50, "cost_cents": 20, "enabled": True},
                "5": {"label": "$5 off", "price_cents": 60, "cost_cents": 25, "enabled": True},
                "6": {"label": "$6 off", "price_cents": 75, "cost_cents": 35, "enabled": True},
                "7": {"label": "$7 off", "price_cents": 85, "cost_cents": 40, "enabled": True},
                "8": {"label": "$8 off", "price_cents": 110, "cost_cents": 50, "enabled": True},
                "9": {"label": "$9 off", "price_cents": 125, "cost_cents": 60, "enabled": True},
                "10": {"label": "$10 off", "price_cents": 140, "cost_cents": 70, "enabled": True},
                "11": {"label": "$11 off", "price_cents": 150, "cost_cents": 75, "enabled": True},
                "12": {"label": "$12 off", "price_cents": 200, "cost_cents": 85, "enabled": True},
                "13": {"label": "$13 off", "price_cents": 225, "cost_cents": 110, "enabled": True},
                "14": {"label": "$14 off", "price_cents": 240, "cost_cents": 120, "enabled": True},
                "15": {"label": "$15 off", "price_cents": 260, "cost_cents": 130, "enabled": True},
                "16": {"label": "$16 off", "price_cents": 280, "cost_cents": 140, "enabled": True},
                "17": {"label": "$17 off", "price_cents": 300, "cost_cents": 150, "enabled": True},
                "18": {"label": "$18 off", "price_cents": 320, "cost_cents": 160, "enabled": True},
                "19": {"label": "$19 off", "price_cents": 340, "cost_cents": 170, "enabled": True},
                "20": {"label": "$20 off", "price_cents": 360, "cost_cents": 180, "enabled": True},
                "50%": {"label": "50% off 1 full-price item", "price_cents": 10, "cost_cents": 1, "enabled": True},
            },
        },
        "ikea": {
            "name": "IKEA",
            "emoji": "\U0001f6cb\ufe0f",
            "api_service": "ikea",
            "enabled": False,
            "description": "IKEA Family rewards delivered as a scannable QR card image. Valid ~1 month.",
            "offers": {
                "20off": {"label": "$20 off", "price_cents": 750, "cost_cents": 400, "enabled": True},
                "entree": {"label": "Entree", "price_cents": 500, "cost_cents": 275, "enabled": True},
            },
        },
        "ikea_woolix": {
            "name": "IKEA 2",
            "emoji": "\U0001f6cb\ufe0f",
            "api_service": "ikea_woolix",
            "provider": "woolix_coupon",
            "enabled": False,
            "description": "IKEA Family rewards delivered as a scannable QR card image (alternate supplier). Valid ~1 month.",
            "offers": {
                "20off": {"label": "$20 off", "price_cents": 750, "cost_cents": 380, "enabled": True},
                "entree": {"label": "Entree", "price_cents": 500, "cost_cents": 261, "enabled": True},
            },
        },
        # oh-my-otp sells Chevron as one product (offer "1"). Starts disabled: check the price, then turn it on.
        # Cost is the single-account price; bigger orders are cheaper (5+ $1.25, 20+ $1.00) and the real cost
        # of each order is recorded from the supplier's response.
        "chevron": {
            "name": "Chevron",
            "emoji": "\u26fd",
            "api_service": "chevron",
            "enabled": False,
            "description": "Chevron Texaco Rewards account with a welcome offer, delivered by DM.",
            "offers": {
                "1": {"label": "Account", "price_cents": 300, "cost_cents": 150, "enabled": True},
            },
        },
        # oh-my-otp Burger King stock accounts (no payment card needed). Starts disabled so owner can opt in.
        "bk_otp": {
            "name": "Burger King (Account)",
            "emoji": "\U0001f354",
            "api_service": "burgerking",
            "enabled": False,
            "description": "Burger King Rewards account (Whopper Jr., Original Chicken Sandwich, Cheeseburger, 8 Pc. Chicken Fries, or Soft Serve — 1 item per account).",
            "offers": {
                "1": {"label": "Account", "price_cents": 275, "cost_cents": 150, "enabled": True},
            },
        },
    },
    "payment_methods": {
        "cashapp": {"label": "Cash App", "handle": "$bygan", "enabled": True},
        "venmo": {"label": "Venmo", "handle": "@bghype", "enabled": True},
        "zelle": {"label": "Zelle", "handle": "priinplup@gmail.com", "enabled": True},
        "paypal": {"label": "PayPal F&F", "handle": "paypal.me/BGHype", "enabled": True},
        "card": {"label": "Card", "handle": "Stripe", "enabled": True},
    },
    "topup_min_cents": 100,
    "topup_max_cents": 10000,
    "topup_presets_cents": [500, 1000, 2500, 5000],
    "card_min_cents": 500,
    "card_fee_percent": 2.9,
    "card_fee_fixed_cents": 30,
    "payment_window_minutes": 60,
    "verify_timeout_minutes": 30,
    "provider_low_balance_cents": 500,
    "topup_requests_per_hour": 5,
    "retention": {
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
    },
    "card_guardrails": {
        "max_ccf_extra_cents": 250,
        "max_panda_extra_cents": 250,
        "max_habit_retail_cents": 2500,
        "daily_spend_cap_cents": 2500,
        "daily_max_orders": 15,
        "max_consecutive_failures": 2,
    },
}

# Woolix services: one offer each ("1"; Burger King has two price tiers), so /shopadmin pricing
# and enable toggles work unchanged. They start disabled with a placeholder price;
# cost_cents is 2 credits at $185 per 800 credits; edit it in /shopadmin if your rate changes.
# Restaurants both suppliers sell: /shopadmin -> Services -> Suppliers moves them between the two. Each one
# starts on its default supplier; the admin's pick is saved as "provider_choice".
SWITCHABLE: tuple[str, ...] = tuple(k for k in WOOLIX_SERVICES if k in NOVA_SERVICES)
PROVIDERS = ("woolix", "nova")
ALT_SUFFIX = "_2"
ALT_OF: dict[str, str] = {f"{k}{ALT_SUFFIX}": k for k in SWITCHABLE}
_DEFAULT_PROVIDER = {"wingstop": "nova", "tropicalsmoothie": "nova", "chilis": "nova", "dennys": "nova"}   # the rest of SWITCHABLE start on Woolix


def default_provider(key: str) -> str | None:
    if key in ALT_OF:
        return other_provider(default_provider(ALT_OF[key]))
    if key in SWITCHABLE:
        return _DEFAULT_PROVIDER.get(key, "woolix")
    if key in WOOLIX_SERVICES:
        return "woolix"
    if key in NOVA_SERVICES:
        return "nova"
    return None


def provider_spec(key: str, provider: str) -> dict | None:
    return (WOOLIX_SERVICES if provider == "woolix" else NOVA_SERVICES if provider == "nova" else {}).get(key)


# Nova Labs services. Pickup restaurants are priced as a percent of the store's food total (Nova's own fee is
# 20% of it), with price_cents as the minimum charge; Black Rock is one drink at a flat price (Nova's fee: $1.50).
NOVA_PICKUP_PERCENT = 40


def _default_offers(key: str, provider: str) -> dict:
    spec = provider_spec(key, provider)
    if provider == "woolix":
        return {okey: {**o, "enabled": True} for okey, o in (spec.get("offers") or {"1": {
            "label": "Order",
            "price_cents": spec.get("price_cents", DEFAULT_PRICE_CENTS),
            "cost_cents": CREDIT_COST_CENTS_PER_ORDER}}).items()}
    return {"1": {"label": "Order", "price_cents": 200, "cost_cents": 0, "percent": NOVA_PICKUP_PERCENT, "enabled": True}
            if spec["kind"] == "pickup" else
            {"label": spec.get("label") or ("Drink" if spec["kind"] == "drink" else "Item"),
             "price_cents": spec.get("price_cents", 300),
             "cost_cents": spec.get("cost_cents", 150),
             "enabled": True}}


def _service_entry(key: str, provider: str) -> dict:
    """A service's starting settings (disabled) on this supplier."""
    spec = provider_spec(key, provider)
    return {"name": spec["name"], "emoji": spec["emoji"], "api_service": key, "provider": provider,
            "enabled": False, "description": spec["description"], "offers": _default_offers(key, provider)}


# Woolix and Nova services start disabled on their default supplier.
for _key in {**WOOLIX_SERVICES, **NOVA_SERVICES}:
    DEFAULT_SETTINGS["services"][_key] = _service_entry(_key, default_provider(_key))

# Second channels: every switchable restaurant also has a "<key>_2" service that always runs on the supplier
# its main service is NOT on (so "wingstop" on Woolix means "wingstop_2" on Nova, and switching the main one in
# /shopadmin -> Suppliers flips the second one too). It has its own on/off switch and prices, and orders are
# saved under the "_2" key. The supplier specs are registered under the "_2" key as well, so the order flows
# and supplier clients treat it like any other service.
def base_key(key: str) -> str:
    """The restaurant behind a service key ("wingstop_2" -> "wingstop")."""
    return ALT_OF.get(key, key)


def alt_key(key: str) -> str | None:
    return f"{key}{ALT_SUFFIX}" if key in SWITCHABLE else None


def partner_key(key: str) -> str | None:
    """The other channel of a switchable restaurant: "wingstop" <-> "wingstop_2"."""
    return ALT_OF.get(key) or alt_key(key)


def pair_order(keys: list[str]) -> list[str]:
    """``keys`` with each "_2" service moved to right after its main one (if that's in the list)."""
    present = set(keys)
    out = []
    for k in keys:
        if k in ALT_OF and ALT_OF[k] in present:
            continue
        out.append(k)
        alt = alt_key(k)
        if alt in present:
            out.append(alt)
    return out


def other_provider(provider: str) -> str:
    return "nova" if provider == "woolix" else "woolix"


for _alt, _key in ALT_OF.items():
    WOOLIX_SERVICES.setdefault(_alt, WOOLIX_SERVICES[_key])
    NOVA_SERVICES.setdefault(_alt, NOVA_SERVICES[_key])
    DEFAULT_SETTINGS["services"][_alt] = _service_entry(_alt, other_provider(default_provider(_key)))

PAYMENT_METHOD_ORDER = ["cashapp", "venmo", "zelle", "paypal", "card"]


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def generate_code() -> str:
    return CODE_PREFIX + "-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))


def _now() -> float:
    return time.time()


class ShopDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        # Called with the order id after an order is settled (delivered, failed, refunded): the balance board
        # uses it to re-read the suppliers' balances.
        self.on_order_finished: Callable[[int], None] | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._migrate()

    # ── plumbing ────────────────────────────────────────────────────────

    @contextmanager
    def _tx(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def _query_one(self, sql: str, params: Iterable = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _migrate(self) -> None:
        # executescript manages its own transaction, so don't wrap it in _tx().
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wallets (
                    user_id INTEGER PRIMARY KEY,
                    balance_cents INTEGER NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    delta_cents INTEGER NOT NULL,
                    balance_after_cents INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    ref TEXT,
                    note TEXT,
                    actor_id INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id, id);
                CREATE TABLE IF NOT EXISTS payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    method TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    charge_cents INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    claimed_at REAL,
                    resolved_at REAL,
                    credited_cents INTEGER,
                    resolved_by INTEGER,
                    resolution_note TEXT,
                    review_reason TEXT,
                    stripe_session_id TEXT,
                    stripe_url TEXT,
                    email_message_id TEXT,
                    email_summary TEXT,
                    owner_message_id INTEGER,
                    owner_channel_id INTEGER,
                    intent TEXT
                );
                CREATE INDEX IF NOT EXISTS payments_status ON payments(status);
                CREATE INDEX IF NOT EXISTS payments_user ON payments(user_id, id);
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    service TEXT NOT NULL,
                    offer TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    unit_price_cents INTEGER NOT NULL,
                    total_cents INTEGER NOT NULL,
                    cost_cents INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    delivered_qty INTEGER NOT NULL DEFAULT 0,
                    refunded_cents INTEGER NOT NULL DEFAULT 0,
                    items TEXT NOT NULL DEFAULT '[]',
                    track_ids TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id, id);
                CREATE TABLE IF NOT EXISTS pay_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id INTEGER NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    note TEXT,
                    created_by INTEGER NOT NULL,
                    channel_id INTEGER,
                    message_id INTEGER,
                    status TEXT NOT NULL,
                    paid_payment_id INTEGER,
                    created_at REAL NOT NULL,
                    resolved_at REAL
                );
                CREATE TABLE IF NOT EXISTS card_pool (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    last4 TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    order_id INTEGER,
                    created_at REAL NOT NULL,
                    used_at REAL
                );
                -- Legacy encrypted records included CVVs. Keep masked audit metadata only.
                UPDATE card_pool SET data = '' WHERE data != '' AND data NOT LIKE 'sealed-v1:%';
                UPDATE card_pool SET status = 'burned', fingerprint = 'expired-session:' || id
                    WHERE status = 'available' AND data = '';
                CREATE TABLE IF NOT EXISTS retired_cards (fingerprint TEXT PRIMARY KEY);
                CREATE INDEX IF NOT EXISTS card_pool_status ON card_pool(status, id);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    order_id INTEGER,
                    payment_id INTEGER,
                    user_id INTEGER,
                    source TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS events_order ON events(order_id, id);
                CREATE INDEX IF NOT EXISTS events_payment ON events(payment_id, id);
                CREATE INDEX IF NOT EXISTS events_user ON events(user_id, id);
                CREATE TABLE IF NOT EXISTS processed_emails (
                    message_id TEXT PRIMARY KEY,
                    payment_id INTEGER,
                    outcome TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_prefs (
                    user_id INTEGER PRIMARY KEY,
                    favorites TEXT NOT NULL DEFAULT '[]',
                    default_zip TEXT,
                    default_pickup_name TEXT,
                    preferred_fulfillment TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkout_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    service TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    expected_total_cents INTEGER NOT NULL,
                    payment_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS checkout_sessions_user ON checkout_sessions(user_id, id);
                CREATE TABLE IF NOT EXISTS promo_codes (
                    code TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    value INTEGER NOT NULL,
                    min_order_cents INTEGER NOT NULL DEFAULT 0,
                    max_discount_cents INTEGER NOT NULL DEFAULT 0,
                    max_uses INTEGER NOT NULL DEFAULT 0,
                    uses INTEGER NOT NULL DEFAULT 0,
                    per_user_limit INTEGER NOT NULL DEFAULT 1,
                    services TEXT NOT NULL DEFAULT '[]',
                    expires_at REAL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_by INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS promo_redemptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    order_id INTEGER,
                    discount_cents INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS promo_redemptions_code_user ON promo_redemptions(code, user_id);
                CREATE TABLE IF NOT EXISTS referral_codes (
                    user_id INTEGER PRIMARY KEY,
                    code TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER NOT NULL,
                    referee_id INTEGER NOT NULL UNIQUE,
                    code TEXT NOT NULL,
                    order_id INTEGER,
                    reward_cents INTEGER NOT NULL DEFAULT 0,
                    referee_reward_cents INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    rewarded_at REAL
                );
                CREATE TABLE IF NOT EXISTS referral_invites (
                    invite_code TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL UNIQUE,
                    channel_id INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invite_cache (
                    invite_code TEXT PRIMARY KEY,
                    uses INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            # Which supplier placed an order, so a service moved between Woolix and Nova keeps its old orders
            # with the supplier that has them. Older rows are filled in from what each supplier saves.
            order_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(orders)")}
            if "provider" not in order_cols:
                self._conn.execute("ALTER TABLE orders ADD COLUMN provider TEXT")
            for name, decl in (
                ("list_price_cents", "INTEGER"),
                ("discount_cents", "INTEGER NOT NULL DEFAULT 0"),
                ("promo_code", "TEXT"),
                ("cashback_cents", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in order_cols:
                    self._conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {decl}")
            self._conn.execute("UPDATE orders SET provider = 'nova' WHERE provider IS NULL AND items LIKE '%\"nova_id\"%'")
            self._conn.execute("UPDATE orders SET provider = 'woolix' WHERE provider IS NULL AND items LIKE '%\"job_id\"%'")
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(payments)")}
            for name, decl in (("kind", f"TEXT NOT NULL DEFAULT '{KIND_WALLET}'"), ("handle", "TEXT"),
                               ("request_id", "INTEGER")):
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE payments ADD COLUMN {name} {decl}")
            # The timeline is for support: a year is plenty, and it keeps the database small.
            self._conn.execute("DELETE FROM events WHERE ts < ?", (_now() - EVENT_RETENTION_SECONDS,))
            # Saved checkouts can hold a delivery address and phone: drop them a day after they expire.
            self._conn.execute("DELETE FROM checkout_sessions WHERE expires_at < ?", (_now() - 86400,))

    # ── event timeline (support / debugging) ────────────────────────────

    def _event(self, c: sqlite3.Connection, event: str, *, order_id: int | None = None,
               payment_id: int | None = None, user_id: int | None = None, source: str = "db", **detail: Any) -> None:
        from utils.logsafe import redact, scrub
        try:
            text = redact(json.dumps(scrub(detail), default=str, ensure_ascii=False))
            c.execute("INSERT INTO events(ts, order_id, payment_id, user_id, source, event, detail) "
                      "VALUES(?, ?, ?, ?, ?, ?, ?)", (_now(), order_id, payment_id, user_id, source, event, text))
        except Exception:     # the timeline must never break a payment or an order
            logging.getLogger("zrbot.shop.db").exception("Couldn't record event %s", event)

    def claim_success_number(self, order_id: int, *, start_at: int = 35) -> int | None:
        """Atomically assign the next persistent success counter number to an order.

        Returns ``None`` if this order was already assigned a success number (prevents double-posting).
        """
        posted_key = f"success_posted:{int(order_id)}"
        with self._lock:
            existing = self.kv_get(posted_key)
            if existing is not None:
                return None
            current = self.kv_get("success_counter")
            if isinstance(current, int) and current >= start_at - 1:
                num = current + 1
            else:
                num = start_at
            self.kv_set("success_counter", num)
            self.kv_set(posted_key, num)
            return num

    def add_event(self, event: str, *, order_id: int | None = None, payment_id: int | None = None,
                  user_id: int | None = None, source: str = "shop", **detail: Any) -> None:
        try:
            with self._tx() as c:
                self._event(c, event, order_id=order_id, payment_id=payment_id, user_id=user_id, source=source,
                            **detail)
        except Exception:
            logging.getLogger("zrbot.shop.db").exception("Couldn't record event %s", event)

    def events_for(self, *, order_id: int | None = None, payment_id: int | None = None,
                   user_id: int | None = None, limit: int = 1000) -> list[dict]:
        """Oldest first. For a user: their own events plus every event on their orders and payments."""
        if order_id is not None:
            rows = self._query("SELECT * FROM events WHERE order_id = ? ORDER BY id DESC LIMIT ?", (order_id, limit))
        elif payment_id is not None:
            rows = self._query("SELECT * FROM events WHERE payment_id = ? ORDER BY id DESC LIMIT ?", (payment_id, limit))
        else:
            rows = self._query(
                "SELECT * FROM events WHERE user_id = ? OR order_id IN (SELECT id FROM orders WHERE user_id = ?) "
                "OR payment_id IN (SELECT id FROM payments WHERE user_id = ?) ORDER BY id DESC LIMIT ?",
                (user_id, user_id, user_id, limit))
        out = []
        for r in reversed(rows):
            d = dict(r)
            try:
                d["detail"] = json.loads(d["detail"] or "{}")
            except ValueError:
                d["detail"] = {"raw": d["detail"]}
            out.append(d)
        return out

    # ── settings / key-value ────────────────────────────────────────────

    def kv_get(self, key: str, default: Any = None) -> Any:
        row = self._query_one("SELECT value FROM kv WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    def get_settings(self) -> dict:
        settings = _deep_merge(DEFAULT_SETTINGS, self.kv_get("settings", {}) or {})
        # Woolix display fields aren't editable in /shopadmin, so the code is the source of truth:
        # a rename (e.g. "Taco" -> "Taco Bell") reaches databases that saved the old name.
        # The provider too: it follows the code, except for a switchable restaurant, where the admin's pick
        # ("provider_choice", set in /shopadmin -> Services -> Suppliers) wins.
        # A "_2" service runs on whichever supplier its main service doesn't.
        services = settings["services"]
        for key in {**WOOLIX_SERVICES, **NOVA_SERVICES}:
            svc = services.get(key)
            if svc is None or key in ALT_OF:
                continue
            provider = default_provider(key)
            if key in SWITCHABLE and svc.get("provider_choice") in PROVIDERS:
                provider = svc["provider_choice"]
            spec = provider_spec(key, provider)
            svc.update(name=spec["name"], emoji=spec["emoji"], description=spec["description"], provider=provider)
            if provider == "woolix" and spec.get("offline"):
                svc["enabled"] = False
        for alt, key in ALT_OF.items():
            svc, main = services.get(alt), services.get(key)
            if svc is None or main is None:
                continue
            provider = other_provider(main["provider"])
            spec = provider_spec(alt, provider)
            svc.update(name=f"{spec['name']} 2", emoji=spec["emoji"], description=spec["description"],
                       provider=provider)
            if provider == "woolix" and spec.get("offline"):
                svc["enabled"] = False
        # Replace the old standard credit estimates, preserving custom costs, and remove misleading "Free order" labels.
        for key, spec in WOOLIX_SERVICES.items():
            for tier, offer in services[key]["offers"].items():
                if offer.get("label") == "Free order":
                    offer["label"] = "Order"
                if key == "panda" and offer.get("label") == "Gift + extra":
                    offer["label"] = "Item + extra"
                old = offer.get("cost_cents")
                updated = {46: 48, 93: 95, 139: 143, 185: 190, 278: 285}.get(old)
                if updated and _default_offers(key, "woolix").get(tier, {}).get("cost_cents") == updated:
                    offer["cost_cents"] = updated
        cvs_50 = services.get("cvs", {}).get("offers", {}).get("50%")
        if cvs_50 and cvs_50.get("label") == "50% off":
            cvs_50["label"] = "50% off 1 full-price item"
        for key in ("coldstone", *[k for k, base in ALT_OF.items() if base == "coldstone"]):
            if key in services:
                services[key]["enabled"] = False
        return settings

    def service_provider(self, key: str) -> str | None:
        svc = self.get_settings()["services"].get(key)
        return svc.get("provider") if svc else None

    def update_settings(self, mutate: Callable[[dict], None]) -> dict:
        """Apply ``mutate`` to the current settings and persist the result."""
        with self._lock:
            settings = self.get_settings()
            mutate(settings)
            self.kv_set("settings", settings)
            return settings

    # ── wallets ─────────────────────────────────────────────────────────

    def get_balance(self, user_id: int) -> int:
        row = self._query_one("SELECT balance_cents FROM wallets WHERE user_id = ?", (user_id,))
        return row["balance_cents"] if row else 0

    def _apply_delta(self, c: sqlite3.Connection, user_id: int, delta: int, kind: str,
                     ref: str | None, note: str | None, actor_id: int | None,
                     allow_negative: bool = False) -> int | None:
        row = c.execute("SELECT balance_cents FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
        current = row["balance_cents"] if row else 0
        new = current + delta
        if new < 0:
            if not allow_negative:
                return None
            delta, new = -current, 0
        now = _now()
        c.execute(
            "INSERT INTO wallets(user_id, balance_cents, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET balance_cents = excluded.balance_cents, updated_at = excluded.updated_at",
            (user_id, new, now),
        )
        c.execute(
            "INSERT INTO ledger(user_id, delta_cents, balance_after_cents, kind, ref, note, actor_id, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, delta, new, kind, ref, note, actor_id, now),
        )
        oid = int(ref.split(":", 1)[1]) if ref and ref.startswith("order:") and ref[6:].isdigit() else None
        pid = int(ref.split(":", 1)[1]) if ref and ref.startswith("payment:") and ref[8:].isdigit() else None
        self._event(c, "wallet", order_id=oid, payment_id=pid, user_id=user_id, kind=kind, delta_cents=delta,
                    balance_before_cents=current, balance_after_cents=new, ref=ref, note=note, actor_id=actor_id)
        return new

    def adjust_balance(self, user_id: int, delta: int, kind: str, *, ref: str | None = None,
                       note: str | None = None, actor_id: int | None = None,
                       clamp: bool = False) -> int | None:
        """Add ``delta`` cents. Returns the new balance, or None if it would go negative.

        With ``clamp=True`` a negative result is clamped to zero instead.
        """
        with self._tx() as c:
            return self._apply_delta(c, user_id, delta, kind, ref, note, actor_id, allow_negative=clamp)

    def set_balance(self, user_id: int, new_balance: int, *, actor_id: int | None, note: str | None = None) -> int:
        if new_balance < 0:
            raise ValueError("balance cannot be negative")
        with self._tx() as c:
            current = self.get_balance(user_id)
            self._apply_delta(c, user_id, new_balance - current, "admin_set", None, note, actor_id)
            return new_balance

    def ledger_for(self, user_id: int, limit: int = 10) -> list[dict]:
        rows = self._query("SELECT * FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
        return [dict(r) for r in rows]

    def total_wallet_liability(self) -> int:
        row = self._query_one("SELECT COALESCE(SUM(balance_cents), 0) AS s FROM wallets")
        return row["s"]

    # ── payments ────────────────────────────────────────────────────────

    def create_payment(self, user_id: int, method: str, amount_cents: int, charge_cents: int,
                       expires_at: float, intent: dict | None = None, *, kind: str = KIND_WALLET,
                       handle: str | None = None, request_id: int | None = None) -> dict:
        now = _now()
        with self._tx() as c:
            for _ in range(20):
                code = generate_code()
                if not c.execute("SELECT 1 FROM payments WHERE code = ?", (code,)).fetchone():
                    break
            else:  # pragma: no cover - astronomically unlikely
                raise RuntimeError("could not generate a unique payment code")
            cur = c.execute(
                "INSERT INTO payments(code, user_id, method, amount_cents, charge_cents, status, created_at, expires_at, "
                "intent, kind, handle, request_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (code, user_id, method, amount_cents, charge_cents, AWAITING, now, expires_at,
                 json.dumps(intent) if intent else None, kind, handle, request_id),
            )
            pid = cur.lastrowid
            self._event(c, "payment_created", payment_id=pid, user_id=user_id, code=code, method=method,
                        amount_cents=amount_cents, charge_cents=charge_cents, kind=kind, handle=handle,
                        request_id=request_id, expires_in_s=int(expires_at - now), intent=intent)
        return self.get_payment(pid)

    @staticmethod
    def _payment_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["intent"] = json.loads(d["intent"]) if d.get("intent") else None
        return d

    def get_payment(self, payment_id: int) -> dict | None:
        return self._payment_row(self._query_one("SELECT * FROM payments WHERE id = ?", (payment_id,)))

    def get_payment_by_code(self, code: str) -> dict | None:
        return self._payment_row(self._query_one("SELECT * FROM payments WHERE code = ?", (code.upper(),)))

    def update_payment(self, payment_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "intent" in fields and fields["intent"] is not None:
            fields["intent"] = json.dumps(fields["intent"])
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as c:
            c.execute(f"UPDATE payments SET {cols} WHERE id = ?", (*fields.values(), payment_id))
            self._event(c, "payment_updated", payment_id=payment_id,
                        **{k: v for k, v in fields.items() if k not in ("intent", "email_summary")})

    def transition_payment(self, payment_id: int, from_statuses: Iterable[str], to_status: str, **fields: Any) -> bool:
        """Atomically move a payment between statuses. Returns False if it wasn't in ``from_statuses``."""
        from_statuses = tuple(from_statuses)
        fields["status"] = to_status
        cols = ", ".join(f"{k} = ?" for k in fields)
        placeholders = ", ".join("?" for _ in from_statuses)
        with self._tx() as c:
            cur = c.execute(
                f"UPDATE payments SET {cols} WHERE id = ? AND status IN ({placeholders})",
                (*fields.values(), payment_id, *from_statuses),
            )
            self._event(c, "payment_status" if cur.rowcount == 1 else "payment_status_skipped", payment_id=payment_id,
                        from_statuses=list(from_statuses), to_status=to_status,
                        **{k: v for k, v in fields.items() if k not in ("status", "intent", "email_summary")})
            return cur.rowcount == 1

    def payments_with_status(self, statuses: Iterable[str], since: float | None = None) -> list[dict]:
        statuses = tuple(statuses)
        placeholders = ", ".join("?" for _ in statuses)
        sql = f"SELECT * FROM payments WHERE status IN ({placeholders})"
        params: list[Any] = list(statuses)
        if since is not None:
            sql += " AND created_at >= ?"
            params.append(since)
        sql += " ORDER BY id"
        return [self._payment_row(r) for r in self._query(sql, params)]

    def active_payment_for_user(self, user_id: int, kind: str = KIND_WALLET) -> dict | None:
        placeholders = ", ".join("?" for _ in ACTIVE_PAYMENT_STATUSES)
        return self._payment_row(self._query_one(
            f"SELECT * FROM payments WHERE user_id = ? AND kind = ? AND status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
            (user_id, kind, *ACTIVE_PAYMENT_STATUSES),
        ))

    def count_payments_since(self, user_id: int, since: float, kind: str = KIND_WALLET) -> int:
        row = self._query_one("SELECT COUNT(*) AS n FROM payments WHERE user_id = ? AND kind = ? AND created_at >= ?",
                              (user_id, kind, since))
        return row["n"]

    def payments_for_request(self, request_id: int) -> list[dict]:
        rows = self._query("SELECT * FROM payments WHERE request_id = ? ORDER BY id", (request_id,))
        return [self._payment_row(r) for r in rows]

    # ── payment requests (/prinpayments amount:...) ─────────────────────

    def create_request(self, customer_id: int, amount_cents: int, created_by: int, note: str | None = None) -> dict:
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO pay_requests(customer_id, amount_cents, note, created_by, status, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (customer_id, amount_cents, note, created_by, REQ_OPEN, _now()),
            )
            rid = cur.lastrowid
        return self.get_request(rid)

    def get_request(self, request_id: int) -> dict | None:
        row = self._query_one("SELECT * FROM pay_requests WHERE id = ?", (request_id,))
        return dict(row) if row else None

    def set_request_message(self, request_id: int, channel_id: int, message_id: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE pay_requests SET channel_id = ?, message_id = ? WHERE id = ?",
                      (channel_id, message_id, request_id))

    def resolve_request(self, request_id: int, status: str, payment_id: int | None = None) -> bool:
        """Close an open request. Returns False if it was already closed."""
        with self._tx() as c:
            cur = c.execute(
                "UPDATE pay_requests SET status = ?, paid_payment_id = ?, resolved_at = ? WHERE id = ? AND status = ?",
                (status, payment_id, _now(), request_id, REQ_OPEN),
            )
            return cur.rowcount == 1

    def payments_for_user(self, user_id: int, limit: int = 10) -> list[dict]:
        rows = self._query("SELECT * FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
        return [self._payment_row(r) for r in rows]

    def complete_payment(self, payment_id: int, credited_cents: int, *, resolved_by: int | None,
                         note: str | None = None, email_message_id: str | None = None,
                         email_summary: str | None = None) -> int | None:
        """Mark a payment completed and credit the wallet, exactly once.

        Returns the new wallet balance, or None if the payment was already completed.
        """
        with self._tx() as c:
            row = c.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
            if row is None or row["status"] == COMPLETED:
                return None
            c.execute(
                "UPDATE payments SET status = ?, resolved_at = ?, credited_cents = ?, resolved_by = ?, "
                "resolution_note = ?, email_message_id = COALESCE(?, email_message_id), "
                "email_summary = COALESCE(?, email_summary) WHERE id = ?",
                (COMPLETED, _now(), credited_cents, resolved_by, note, email_message_id, email_summary, payment_id),
            )
            self._event(c, "payment_completed", payment_id=payment_id, user_id=row["user_id"], method=row["method"],
                        code=row["code"], credited_cents=credited_cents, charge_cents=row["charge_cents"],
                        previous_status=row["status"], resolved_by=resolved_by, note=note,
                        email_message_id=email_message_id, email_summary=email_summary)
            if credited_cents <= 0 or row["kind"] == KIND_DIRECT:
                row2 = c.execute("SELECT balance_cents FROM wallets WHERE user_id = ?", (row["user_id"],)).fetchone()
                return row2["balance_cents"] if row2 else 0
            return self._apply_delta(
                c, row["user_id"], credited_cents, "topup", f"payment:{payment_id}",
                f"{row['method']} {row['code']}" + (f" ({note})" if note else ""), resolved_by,
            )

    # ── orders ──────────────────────────────────────────────────────────

    @staticmethod
    def _order_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["items"] = json.loads(d["items"] or "[]")
        d["track_ids"] = json.loads(d["track_ids"] or "[]")
        return d

    def create_order_and_charge(self, user_id: int, service: str, offer: str, qty: int,
                                unit_price_cents: int, provider: str | None = None, *,
                                list_price_cents: int | None = None, discount_cents: int = 0,
                                promo_code: str | None = None) -> dict | None:
        """Create an order and debit the wallet atomically. None if funds are insufficient.

        ``provider``: the supplier placing it ("woolix" / "nova"); None for oh-my-otp.
        """
        total = unit_price_cents * qty
        now = _now()
        try:
            with self._tx() as c:
                cur = c.execute(
                    "INSERT INTO orders(user_id, service, offer, qty, unit_price_cents, total_cents, status, created_at, "
                    "updated_at, provider, list_price_cents, discount_cents, promo_code) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (user_id, service, str(offer), qty, unit_price_cents, total, ORDER_PROCESSING, now, now, provider,
                     list_price_cents, max(0, int(discount_cents or 0)), promo_code),
                )
                oid = cur.lastrowid
                if promo_code:   # re-checked here: two buyers can both pass validation before either is charged
                    promo = c.execute("SELECT uses, max_uses, per_user_limit FROM promo_codes WHERE code = ?",
                                      (promo_code.upper(),)).fetchone()
                    mine = c.execute("SELECT COUNT(*) AS n FROM promo_redemptions WHERE code = ? AND user_id = ?",
                                     (promo_code.upper(), user_id)).fetchone()["n"]
                    if promo and ((promo["max_uses"] > 0 and promo["uses"] >= promo["max_uses"])
                                  or mine >= (promo["per_user_limit"] or 1)):
                        raise _Insufficient()
                if self._apply_delta(c, user_id, -total, "purchase", f"order:{oid}",
                                     f"{qty}x {service} {offer}", None) is None:
                    raise _Insufficient()  # rolls back the order row too
                if promo_code:
                    c.execute("UPDATE promo_codes SET uses = uses + 1 WHERE code = ?", (promo_code.upper(),))
                    c.execute(
                        "INSERT INTO promo_redemptions(code, user_id, order_id, discount_cents, created_at) "
                        "VALUES(?, ?, ?, ?, ?)",
                        (promo_code.upper(), user_id, oid, max(0, int(discount_cents or 0)), now),
                    )
                self._event(c, "order_created", order_id=oid, user_id=user_id, service=service, offer=str(offer),
                            qty=qty, unit_price_cents=unit_price_cents, total_cents=total, provider=provider,
                            list_price_cents=list_price_cents, discount_cents=discount_cents, promo_code=promo_code)
        except _Insufficient:
            return None
        return self.get_order(oid)

    def finish_order(self, order_id: int, *, status: str, delivered_qty: int, items: list,
                     track_ids: list, cost_cents: int, refund_cents: int, error: str | None) -> int | None:
        """Record the order outcome and refund the undelivered part. Returns the new balance if refunded."""
        with self._tx() as c:
            row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            # Never refund more than was paid (staff may already have run /refund on it).
            refund_cents = max(0, min(refund_cents, row["total_cents"] - row["refunded_cents"]))
            c.execute(
                "UPDATE orders SET status = ?, delivered_qty = ?, items = ?, track_ids = ?, cost_cents = ?, "
                "refunded_cents = refunded_cents + ?, error = ?, updated_at = ? WHERE id = ?",
                (status, delivered_qty, json.dumps(items), json.dumps(track_ids), cost_cents,
                 refund_cents, error, _now(), order_id),
            )
            # Nothing was delivered, so the customer gets their promo back.
            if status == ORDER_FAILED and row["promo_code"]:
                if c.execute("DELETE FROM promo_redemptions WHERE order_id = ?", (order_id,)).rowcount:
                    c.execute("UPDATE promo_codes SET uses = MAX(0, uses - 1) WHERE code = ?",
                              (row["promo_code"].upper(),))
            self._event(c, "order_finished", order_id=order_id, user_id=row["user_id"], status=status,
                        previous_status=row["status"], delivered_qty=delivered_qty, qty=row["qty"],
                        cost_cents=cost_cents, refund_cents=refund_cents, error=error, track_ids=track_ids,
                        items_count=len(items))
            new_balance = None
            if refund_cents > 0:
                new_balance = self._apply_delta(c, row["user_id"], refund_cents, "refund", f"order:{order_id}",
                                                "automatic refund for undelivered items", None)
        if self.on_order_finished is not None:
            try:
                self.on_order_finished(order_id)
            except Exception:
                logging.getLogger("zrbot.shop.db").exception("on_order_finished hook failed")
        return new_balance

    def refund_order(self, order_id: int, amount_cents: int | None, *, actor_id: int, note: str | None) -> tuple[int, int] | None:
        """Refund (part of) an order to the wallet. Returns (refunded, new_balance) or None."""
        with self._tx() as c:
            row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            if row is None:
                return None
            refundable = row["total_cents"] - row["refunded_cents"]
            amount = refundable if amount_cents is None else min(amount_cents, refundable)
            if amount <= 0:
                return (0, self.get_balance(row["user_id"]))
            fully = amount == refundable
            c.execute(
                "UPDATE orders SET refunded_cents = refunded_cents + ?, status = ?, updated_at = ? WHERE id = ?",
                (amount, ORDER_REFUNDED if fully else row["status"], _now(), order_id),
            )
            self._event(c, "order_refunded", order_id=order_id, user_id=row["user_id"], amount_cents=amount,
                        full=fully, previous_status=row["status"], actor_id=actor_id, note=note)
            new = self._apply_delta(c, row["user_id"], amount, "refund", f"order:{order_id}", note, actor_id)
            return (amount, new)

    def hold_order(self, order_id: int, reason: str) -> bool:
        """Park a processing order for staff. The wallet stays charged. False if it was no longer processing."""
        with self._tx() as c:
            cur = c.execute(
                "UPDATE orders SET status = ?, error = ?, updated_at = ? WHERE id = ? AND status = ?",
                (ORDER_HELD, reason[:300], _now(), order_id, ORDER_PROCESSING))
            self._event(c, "order_held" if cur.rowcount == 1 else "order_hold_skipped", order_id=order_id,
                        reason=reason[:500])
            return cur.rowcount == 1

    def set_order_tracking(self, order_id: int, track_ids: list) -> None:
        """Record supplier job ids on an order as soon as they exist (so a restart can resume it)."""
        with self._tx() as c:
            c.execute("UPDATE orders SET track_ids = ?, updated_at = ? WHERE id = ?",
                      (json.dumps(track_ids), _now(), order_id))
            self._event(c, "supplier_ids_saved", order_id=order_id, track_ids=track_ids)

    def orders_with_status(self, status: str, services: Iterable[str] | None = None,
                           provider: str | None = None) -> list[dict]:
        """Orders in ``status``, optionally only these services and/or only those this supplier placed."""
        rows = self._query("SELECT * FROM orders WHERE status = ? ORDER BY id", (status,))
        out = [self._order_row(r) for r in rows]
        if services is not None:
            wanted = set(services)
            out = [o for o in out if o["service"] in wanted]
        if provider is not None:
            out = [o for o in out if self.order_provider(o) == provider]
        return out

    def order_provider(self, order: dict) -> str | None:
        """The supplier that placed this order: saved on the order, else (older orders) the service's current one."""
        return order.get("provider") or self.service_provider(order["service"])

    def get_order(self, order_id: int) -> dict | None:
        return self._order_row(self._query_one("SELECT * FROM orders WHERE id = ?", (order_id,)))

    def orders_for_user(self, user_id: int, limit: int = 10, *, offset: int = 0,
                        active_only: bool = False) -> list[dict]:
        if active_only:
            rows = self._query(
                "SELECT * FROM orders WHERE user_id = ? AND status IN (?, ?) ORDER BY id DESC LIMIT ? OFFSET ?",
                (user_id, ORDER_PROCESSING, ORDER_HELD, limit, offset),
            )
        else:
            rows = self._query(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (user_id, limit, offset),
            )
        return [self._order_row(r) for r in rows]

    def count_orders_for_user(self, user_id: int, *, active_only: bool = False) -> int:
        if active_only:
            row = self._query_one(
                "SELECT COUNT(*) AS n FROM orders WHERE user_id = ? AND status IN (?, ?)",
                (user_id, ORDER_PROCESSING, ORDER_HELD),
            )
        else:
            row = self._query_one("SELECT COUNT(*) AS n FROM orders WHERE user_id = ?", (user_id,))
        return int(row["n"]) if row else 0

    def user_stats(self, user_id: int) -> dict:
        row = self._query_one(
            "SELECT COUNT(*) AS total_orders, "
            "SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS delivered_orders, "
            "COALESCE(SUM(CASE WHEN status IN (?, ?) THEN total_cents - refunded_cents ELSE 0 END), 0) AS net_spent_cents, "
            "COALESCE(SUM(CASE WHEN status = ? AND list_price_cents IS NOT NULL AND list_price_cents > (total_cents - refunded_cents) "
            "    THEN list_price_cents - (total_cents - refunded_cents) "
            "    WHEN status = ? THEN discount_cents ELSE 0 END), 0) AS savings_cents, "
            "COALESCE(SUM(cashback_cents), 0) AS cashback_cents "
            "FROM orders WHERE user_id = ?",
            (ORDER_DELIVERED, ORDER_DELIVERED, ORDER_PARTIAL, ORDER_DELIVERED, ORDER_DELIVERED, user_id),
        )
        recent_rows = self._query(
            "SELECT service, MAX(id) AS last_id FROM orders WHERE user_id = ? AND status = ? "
            "GROUP BY service ORDER BY last_id DESC LIMIT 5",
            (user_id, ORDER_DELIVERED),
        )
        ref = self.referral_stats(user_id)
        return {
            "total_orders": int((row["total_orders"] if row else 0) or 0),
            "delivered_orders": int((row["delivered_orders"] if row else 0) or 0),
            "net_spent_cents": int((row["net_spent_cents"] if row else 0) or 0),
            "savings_cents": int((row["savings_cents"] if row else 0) or 0),
            "cashback_cents": int((row["cashback_cents"] if row else 0) or 0),
            "referral_earnings_cents": ref["earnings_cents"],
            "recent_services": [r["service"] for r in recent_rows],
        }

    # ── user preferences & favorites ────────────────────────────────────

    def get_user_prefs(self, user_id: int) -> dict:
        row = self._query_one("SELECT * FROM user_prefs WHERE user_id = ?", (user_id,))
        if not row:
            return {"user_id": user_id, "favorites": [], "default_zip": None,
                    "default_pickup_name": None, "preferred_fulfillment": None}
        d = dict(row)
        try:
            d["favorites"] = json.loads(d["favorites"] or "[]")
        except ValueError:
            d["favorites"] = []
        return d

    def update_user_prefs(self, user_id: int, **fields: Any) -> dict:
        cur = self.get_user_prefs(user_id)
        for k in ("favorites", "default_zip", "default_pickup_name", "preferred_fulfillment"):
            if k in fields:
                cur[k] = fields[k]
        with self._tx() as c:
            c.execute(
                "INSERT INTO user_prefs(user_id, favorites, default_zip, default_pickup_name, preferred_fulfillment, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET favorites = excluded.favorites, default_zip = excluded.default_zip, "
                "default_pickup_name = excluded.default_pickup_name, preferred_fulfillment = excluded.preferred_fulfillment, "
                "updated_at = excluded.updated_at",
                (user_id, json.dumps(cur["favorites"]), cur["default_zip"], cur["default_pickup_name"],
                 cur["preferred_fulfillment"], _now()),
            )
        return self.get_user_prefs(user_id)

    def toggle_favorite(self, user_id: int, service_key: str) -> bool:
        """Toggle ``service_key`` in favorites. Returns True if now favorited."""
        prefs = self.get_user_prefs(user_id)
        favs = list(prefs["favorites"])
        if service_key in favs:
            favs.remove(service_key)
            now_fav = False
        else:
            favs.append(service_key)
            now_fav = True
        self.update_user_prefs(user_id, favorites=favs[-25:])
        return now_fav

    # ── persistent checkout sessions (Phase 5) ──────────────────────────

    @staticmethod
    def _checkout_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["payload"] = json.loads(d["payload"] or "{}")
        return d

    def create_checkout_session(self, user_id: int, provider: str, service: str, payload: dict,
                                expected_total_cents: int, *, ttl_seconds: float = 7200) -> dict:
        now = _now()
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO checkout_sessions(user_id, provider, service, payload, expected_total_cents, "
                "status, created_at, expires_at) VALUES(?, ?, ?, ?, ?, 'active', ?, ?)",
                (user_id, provider, service, json.dumps(payload), int(expected_total_cents), now, now + ttl_seconds),
            )
            sid = cur.lastrowid
        return self.get_checkout_session(sid)

    def get_checkout_session(self, session_id: int) -> dict | None:
        return self._checkout_row(self._query_one("SELECT * FROM checkout_sessions WHERE id = ?", (session_id,)))

    def update_checkout_session(self, session_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "payload" in fields and fields["payload"] is not None:
            fields["payload"] = json.dumps(fields["payload"])
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as c:
            c.execute(f"UPDATE checkout_sessions SET {cols} WHERE id = ?", (*fields.values(), session_id))

    def consume_checkout_session(self, session_id: int, *, status: str = "consumed") -> bool:
        with self._tx() as c:
            cur = c.execute(
                "UPDATE checkout_sessions SET status = ? WHERE id = ? AND status = 'active'",
                (status, session_id),
            )
            return cur.rowcount == 1

    # ── promo codes (Phase 10) ──────────────────────────────────────────

    @staticmethod
    def _promo_row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["services"] = json.loads(d["services"] or "[]")
        d["active"] = bool(d["active"])
        return d

    def upsert_promo(self, code: str, kind: str, value: int, *, min_order_cents: int = 0,
                     max_discount_cents: int = 0, max_uses: int = 0, per_user_limit: int = 1,
                     services: list[str] | None = None, expires_at: float | None = None,
                     active: bool = True, created_by: int | None = None) -> dict:
        norm = code.strip().upper()
        with self._tx() as c:
            c.execute(
                "INSERT INTO promo_codes(code, kind, value, min_order_cents, max_discount_cents, max_uses, uses, "
                "per_user_limit, services, expires_at, active, created_by, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(code) DO UPDATE SET kind = excluded.kind, value = excluded.value, "
                "min_order_cents = excluded.min_order_cents, max_discount_cents = excluded.max_discount_cents, "
                "max_uses = excluded.max_uses, per_user_limit = excluded.per_user_limit, "
                "services = excluded.services, expires_at = excluded.expires_at, active = excluded.active",
                (norm, kind, int(value), max(0, int(min_order_cents)), max(0, int(max_discount_cents)),
                 max(0, int(max_uses)), max(0, int(per_user_limit)), json.dumps(services or []),
                 expires_at, 1 if active else 0, created_by, _now()),
            )
        return self.get_promo(norm)

    def get_promo(self, code: str) -> dict | None:
        return self._promo_row(self._query_one("SELECT * FROM promo_codes WHERE code = ?", (code.strip().upper(),)))

    def list_promos(self, *, active_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM promo_codes" + (" WHERE active = 1" if active_only else "") + " ORDER BY created_at DESC"
        return [self._promo_row(r) for r in self._query(sql)]

    def has_active_promos(self) -> bool:
        now = _now()
        row = self._query_one(
            "SELECT 1 FROM promo_codes WHERE active = 1 AND (expires_at IS NULL OR expires_at > ?) "
            "AND (max_uses = 0 OR uses < max_uses) AND kind != 'wallet_credit' LIMIT 1",
            (now,),
        )
        return row is not None

    def delete_promo(self, code: str) -> bool:
        with self._tx() as c:
            cur = c.execute("DELETE FROM promo_codes WHERE code = ?", (code.strip().upper(),))
            return cur.rowcount == 1

    def count_promo_uses_by_user(self, code: str, user_id: int) -> int:
        row = self._query_one(
            "SELECT COUNT(*) AS n FROM promo_redemptions WHERE code = ? AND user_id = ?",
            (code.strip().upper(), user_id),
        )
        return int(row["n"]) if row else 0

    def redeem_wallet_promo(self, code: str, user_id: int) -> tuple[int, int] | None:
        """Atomically redeem a ``wallet_credit`` promo code. Returns (credited_cents, new_balance) or None."""
        norm = code.strip().upper()
        now = _now()
        with self._tx() as c:
            p = c.execute("SELECT * FROM promo_codes WHERE code = ?", (norm,)).fetchone()
            if not p or not p["active"] or p["kind"] != "wallet_credit":
                return None
            if p["expires_at"] and now > float(p["expires_at"]):
                return None
            if p["max_uses"] > 0 and p["uses"] >= p["max_uses"]:
                return None
            used = c.execute("SELECT COUNT(*) AS n FROM promo_redemptions WHERE code = ? AND user_id = ?",
                             (norm, user_id)).fetchone()["n"]
            if p["per_user_limit"] > 0 and used >= p["per_user_limit"]:
                return None
            credit = int(p["value"])
            if credit <= 0:
                return None
            c.execute("UPDATE promo_codes SET uses = uses + 1 WHERE code = ?", (norm,))
            c.execute(
                "INSERT INTO promo_redemptions(code, user_id, order_id, discount_cents, created_at) VALUES(?, ?, NULL, ?, ?)",
                (norm, user_id, credit, now),
            )
            new_bal = self._apply_delta(c, user_id, credit, "promo", f"promo:{norm}", f"Promo code {norm}", None)
            return (credit, new_bal)

    # ── referrals & cashback (Phase 10) ─────────────────────────────────

    def get_or_create_referral_code(self, user_id: int) -> str:
        row = self._query_one("SELECT code FROM referral_codes WHERE user_id = ?", (user_id,))
        if row:
            return row["code"]
        with self._tx() as c:
            row = c.execute("SELECT code FROM referral_codes WHERE user_id = ?", (user_id,)).fetchone()
            if row:
                return row["code"]
            for _ in range(20):
                code = "REF-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
                if not c.execute("SELECT 1 FROM referral_codes WHERE code = ?", (code,)).fetchone():
                    break
            else:  # pragma: no cover
                raise RuntimeError("could not generate referral code")
            c.execute("INSERT INTO referral_codes(user_id, code, created_at) VALUES(?, ?, ?)", (user_id, code, _now()))
            return code

    def get_referrer_by_code(self, code: str) -> int | None:
        row = self._query_one("SELECT user_id FROM referral_codes WHERE code = ?", (code.strip().upper(),))
        return int(row["user_id"]) if row else None

    def get_referral_for_referee(self, referee_id: int) -> dict | None:
        row = self._query_one("SELECT * FROM referrals WHERE referee_id = ?", (referee_id,))
        return dict(row) if row else None

    def link_referral(self, referee_id: int, code: str) -> tuple[bool, str]:
        norm = code.strip().upper()
        referrer_id = self.get_referrer_by_code(norm)
        if not referrer_id:
            return False, f"Referral code `{norm}` wasn't found."
        return self.link_referral_by_user(referee_id, referrer_id, norm)

    def link_referral_by_user(self, referee_id: int, referrer_id: int, code_label: str) -> tuple[bool, str]:
        if referrer_id == referee_id:
            return False, "You can't use your own referral code."
        if self.count_orders_for_user(referee_id) > 0:
            return False, "Referral codes can only be applied before your first order."
        with self._tx() as c:
            existing = c.execute("SELECT 1 FROM referrals WHERE referee_id = ?", (referee_id,)).fetchone()
            if existing:
                return False, "You've already applied a referral code."
            c.execute(
                "INSERT INTO referrals(referrer_id, referee_id, code, status, created_at) VALUES(?, ?, ?, 'pending', ?)",
                (referrer_id, referee_id, code_label, _now()),
            )
            self._event(c, "referral_linked", user_id=referee_id, referrer_id=referrer_id, code=code_label)
        return True, f"Referral `{code_label}` applied! You'll earn your reward after your first qualifying order."

    # ── Discord invite-based referrals ──────────────────────────────────

    def get_referral_invite(self, user_id: int) -> dict | None:
        row = self._query_one("SELECT * FROM referral_invites WHERE user_id = ?", (user_id,))
        return dict(row) if row else None

    def set_referral_invite(self, user_id: int, invite_code: str, channel_id: int | None) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM referral_invites WHERE user_id = ?", (user_id,))
            c.execute(
                "INSERT INTO referral_invites(invite_code, user_id, channel_id, created_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(invite_code) DO UPDATE SET user_id = excluded.user_id, channel_id = excluded.channel_id",
                (invite_code, user_id, channel_id, _now()),
            )

    def get_referrer_by_invite(self, invite_code: str) -> int | None:
        row = self._query_one("SELECT user_id FROM referral_invites WHERE invite_code = ?", (invite_code,))
        return int(row["user_id"]) if row else None

    def get_invite_cache(self) -> dict[str, int]:
        rows = self._query("SELECT invite_code, uses FROM invite_cache")
        return {r["invite_code"]: int(r["uses"]) for r in rows}

    def save_invite_cache(self, mapping: dict[str, int]) -> None:
        now = _now()
        with self._tx() as c:
            c.execute("DELETE FROM invite_cache")
            c.executemany(
                "INSERT INTO invite_cache(invite_code, uses, updated_at) VALUES(?, ?, ?)",
                [(code, int(uses), now) for code, uses in mapping.items()],
            )

    def referral_stats(self, user_id: int) -> dict:
        row = self._query_one(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'rewarded' THEN 1 ELSE 0 END) AS rewarded, "
            "COALESCE(SUM(CASE WHEN status = 'rewarded' THEN reward_cents ELSE 0 END), 0) AS earned "
            "FROM referrals WHERE referrer_id = ?",
            (user_id,),
        )
        as_referee = self._query_one(
            "SELECT COALESCE(referee_reward_cents, 0) AS earned FROM referrals WHERE referee_id = ? AND status = 'rewarded'",
            (user_id,),
        )
        return {
            "total": int((row["total"] if row else 0) or 0),
            "rewarded": int((row["rewarded"] if row else 0) or 0),
            "earnings_cents": int((row["earned"] if row else 0) or 0) + int((as_referee["earned"] if as_referee else 0) or 0),
        }

    def credit_order_cashback(self, order_id: int, cashback_cents: int) -> bool:
        """Atomically credit cashback for a delivered order once."""
        if cashback_cents <= 0:
            return False
        with self._tx() as c:
            row = c.execute("SELECT user_id, status, cashback_cents FROM orders WHERE id = ?", (order_id,)).fetchone()
            if not row or row["status"] != ORDER_DELIVERED or int(row["cashback_cents"] or 0) > 0:
                return False
            c.execute("UPDATE orders SET cashback_cents = ?, updated_at = ? WHERE id = ?",
                      (int(cashback_cents), _now(), order_id))
            self._apply_delta(c, row["user_id"], int(cashback_cents), "cashback", f"order:{order_id}",
                              f"Cashback for order #{order_id}", None)
            return True

    def reward_referral(self, referee_id: int, order_id: int, referrer_cents: int, referee_cents: int) -> bool:
        """Atomically reward both parties for a referee's qualifying first order."""
        with self._tx() as c:
            ref = c.execute("SELECT * FROM referrals WHERE referee_id = ? AND status = 'pending'",
                            (referee_id,)).fetchone()
            if not ref:
                return False
            now = _now()
            c.execute(
                "UPDATE referrals SET status = 'rewarded', order_id = ?, reward_cents = ?, referee_reward_cents = ?, "
                "rewarded_at = ? WHERE id = ?",
                (order_id, max(0, int(referrer_cents)), max(0, int(referee_cents)), now, ref["id"]),
            )
            if referrer_cents > 0:
                self._apply_delta(c, ref["referrer_id"], int(referrer_cents), "referral", f"order:{order_id}",
                                  "Referral reward", None)
            if referee_cents > 0:
                self._apply_delta(c, referee_id, int(referee_cents), "referral", f"order:{order_id}",
                                  "Welcome referral bonus", None)
            return True

    # ── processed emails ────────────────────────────────────────────────

    def mark_email(self, message_id: str, payment_id: int | None, outcome: str) -> bool:
        """Record an email as handled. Returns False if it was already recorded."""
        with self._tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO processed_emails(message_id, payment_id, outcome, created_at) VALUES(?, ?, ?, ?)",
                (message_id, payment_id, outcome, _now()),
            )
            return cur.rowcount == 1

    def email_processed(self, message_id: str) -> bool:
        return self._query_one("SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,)) is not None

    # ── stats ───────────────────────────────────────────────────────────

    def stats_since(self, since: float) -> dict:
        topups = self._query(
            "SELECT method, COUNT(*) AS n, COALESCE(SUM(credited_cents), 0) AS credited, "
            "COALESCE(SUM(CASE WHEN credited_cents IS NOT NULL THEN charge_cents ELSE 0 END), 0) AS charged "
            "FROM payments WHERE status = ? AND resolved_at >= ? AND kind = ? GROUP BY method",
            (COMPLETED, since, KIND_WALLET),
        )
        orders = self._query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(delivered_qty), 0) AS items, "
            "COALESCE(SUM(total_cents - refunded_cents), 0) AS revenue, COALESCE(SUM(cost_cents), 0) AS cost "
            "FROM orders WHERE created_at >= ? AND status != ?",
            (since, ORDER_PROCESSING),
        )
        direct = self._query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(credited_cents), 0) AS received FROM payments "
            "WHERE status = ? AND resolved_at >= ? AND kind = ?",
            (COMPLETED, since, KIND_DIRECT),
        )
        return {
            "direct": dict(direct),
            "topups": {r["method"]: {"count": r["n"], "credited": r["credited"], "charged": r["charged"]} for r in topups},
            "orders": dict(orders),
        }


class _Insufficient(Exception):
    pass


InsufficientFunds = _Insufficient
