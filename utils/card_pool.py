"""A pool of single-use payment cards for the Woolix services that need one (Panda, Burger King).

The owner uploads a file with one card per line::

    5187123456789324,11/31,123,19104        number, MM/YY (or MM/YYYY), CVV, billing ZIP

Every real order takes the next unused card. Cards are encrypted at rest with
``CARD_POOL_KEY`` (a Fernet key); the full number is only decrypted at the moment
an order is placed and is never logged, shown or kept in memory afterwards.

Card lifecycle::

    available -> reserved (an order is placing it)
                    |-- supplier rejected the request   -> available again
                    |-- supplier accepted the job       -> used
                    '-- unsure (network error, restart) -> burned
    used --job later failed (maybe declined)--> burned
    burned --owner runs /cardpool restore--> available
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import datetime

AVAILABLE = "available"
RESERVED = "reserved"
USED = "used"
BURNED = "burned"

MAX_LINES = 500
MAX_FILE_BYTES = 100_000

_NUMBER_RE = re.compile(r"^\d{13,19}$")
_EXPIRY_RE = re.compile(r"^(\d{1,2})\s*/\s*(\d{2}|\d{4})$")
_CVV_RE = re.compile(r"^\d{3,4}$")
_ZIP_RE = re.compile(r"^\d{5}$")


class CardPoolError(Exception):
    pass


def parse_cards(text: str, *, now: datetime | None = None) -> tuple[list[dict], list[tuple[int, str]]]:
    """Parse an uploaded file. Returns (cards, errors); errors never include card data."""
    now = now or datetime.now()
    cards: list[dict] = []
    errors: list[tuple[int, str]] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(text.lstrip("﻿").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 4:
            errors.append((lineno, "expected 4 comma-separated values: number,MM/YY,CVV,ZIP"))
            continue
        number, expiry, cvv, zip_code = parts
        number = re.sub(r"[ -]", "", number)
        if not _NUMBER_RE.match(number):
            errors.append((lineno, "card number must be 13-19 digits"))
            continue
        m = _EXPIRY_RE.match(expiry)
        if not m or not 1 <= int(m.group(1)) <= 12:
            errors.append((lineno, "expiry must look like 11/31"))
            continue
        month, year = int(m.group(1)), int(m.group(2))
        year += 2000 if year < 100 else 0
        if (year, month) < (now.year, now.month):
            errors.append((lineno, "card is expired"))
            continue
        if not _CVV_RE.match(cvv):
            errors.append((lineno, "CVV must be 3 or 4 digits"))
            continue
        if not _ZIP_RE.match(zip_code):
            errors.append((lineno, "ZIP must be 5 digits"))
            continue
        if number in seen:
            errors.append((lineno, "duplicate of an earlier line"))
            continue
        seen.add(number)
        cards.append({"number": number, "month": f"{month:02d}", "year": f"{year % 100:02d}", "cvv": cvv, "zip": zip_code})
    return cards, errors


def make_key() -> str:
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode()


class CardPool:
    """Encrypted, single-use card storage on top of the shop database."""

    def __init__(self, db, key: str = ""):
        self.db = db
        self._fernet = None
        self._key = key.encode() if key else b""
        if key:
            try:
                from cryptography.fernet import Fernet
                self._fernet = Fernet(key.encode())
            except Exception:   # bad key, or the cryptography package is missing
                self._fernet = None

    @property
    def enabled(self) -> bool:
        return self._fernet is not None

    def __repr__(self) -> str:
        return f"<CardPool enabled={self.enabled}>"

    def _fingerprint(self, number: str) -> str:
        return hmac.new(self._key, number.encode(), hashlib.sha256).hexdigest()

    def _decrypt(self, blob: str) -> dict:
        return json.loads(self._fernet.decrypt(blob.encode()))

    # ── adding / listing ────────────────────────────────────────────────

    def add_many(self, cards: list[dict]) -> tuple[int, int]:
        """Store cards. Returns (added, already_in_pool). Cards already known (even used or burned) are skipped."""
        if not self.enabled:
            raise CardPoolError("CARD_POOL_KEY is not set")
        added = dupes = 0
        now = time.time()
        with self.db._tx() as c:
            for card in cards:
                fp = self._fingerprint(card["number"])
                if c.execute("SELECT 1 FROM card_pool WHERE fingerprint = ?", (fp,)).fetchone():
                    dupes += 1
                    continue
                blob = self._fernet.encrypt(json.dumps(card).encode()).decode()
                c.execute("INSERT INTO card_pool(fingerprint, data, last4, expiry, status, created_at) VALUES(?,?,?,?,?,?)",
                          (fp, blob, card["number"][-4:], f"{card['month']}/{card['year']}", AVAILABLE, now))
                added += 1
        return added, dupes

    def counts(self) -> dict[str, int]:
        out = {AVAILABLE: 0, RESERVED: 0, USED: 0, BURNED: 0}
        for row in self.db._query("SELECT status, COUNT(*) n FROM card_pool GROUP BY status"):
            out[row["status"]] = row["n"]
        return out

    def available_count(self) -> int:
        row = self.db._query_one("SELECT COUNT(*) n FROM card_pool WHERE status = ?", (AVAILABLE,))
        return row["n"] if row else 0

    def listing(self, limit: int = 40) -> list[dict]:
        """Masked view of the pool: last4, expiry, status, order. Never the full number."""
        rows = self.db._query("SELECT id, last4, expiry, status, order_id, used_at FROM card_pool ORDER BY id DESC LIMIT ?",
                              (limit,))
        return [dict(r) for r in rows]

    # ── using ───────────────────────────────────────────────────────────

    def reserve(self, order_id: int) -> dict | None:
        """Atomically take the oldest available card for an order. Returns the decrypted card, or None if the pool is empty."""
        if not self.enabled:
            return None
        with self.db._tx() as c:
            while True:
                row = c.execute("SELECT id, data FROM card_pool WHERE status = ? ORDER BY id LIMIT 1", (AVAILABLE,)).fetchone()
                if row is None:
                    return None
                try:
                    card = self._decrypt(row["data"])
                except Exception:   # unreadable (wrong key): park it rather than loop forever
                    c.execute("UPDATE card_pool SET status = ? WHERE id = ?", (BURNED, row["id"]))
                    continue
                c.execute("UPDATE card_pool SET status = ?, order_id = ?, used_at = ? WHERE id = ?",
                          (RESERVED, order_id, time.time(), row["id"]))
                card["id"] = row["id"]
                return card

    def release(self, card_id: int) -> None:
        """The supplier never accepted the request, so the card is untouched."""
        with self.db._tx() as c:
            c.execute("UPDATE card_pool SET status = ?, order_id = NULL, used_at = NULL WHERE id = ? AND status = ?",
                      (AVAILABLE, card_id, RESERVED))

    def mark(self, card_id: int, status: str) -> None:
        with self.db._tx() as c:
            c.execute("UPDATE card_pool SET status = ? WHERE id = ? AND status IN (?, ?)", (status, card_id, RESERVED, USED))

    def burn_for_order(self, order_id: int) -> None:
        """The job failed after the card was sent: it may have been declined, so don't reuse it blindly."""
        with self.db._tx() as c:
            c.execute("UPDATE card_pool SET status = ? WHERE order_id = ? AND status = ?", (BURNED, order_id, USED))

    def settle_stale_reservations(self, order_has_job) -> int:
        """After a restart: reserved cards whose order never got a job id are burned (unsure); the rest are used."""
        n = 0
        for row in self.db._query("SELECT id, order_id FROM card_pool WHERE status = ?", (RESERVED,)):
            self.mark(row["id"], USED if order_has_job(row["order_id"]) else BURNED)
            n += 1
        return n

    # ── admin ───────────────────────────────────────────────────────────

    def restore(self, last4: str) -> int:
        with self.db._tx() as c:
            cur = c.execute("UPDATE card_pool SET status = ?, order_id = NULL WHERE last4 = ? AND status = ?",
                            (AVAILABLE, last4, BURNED))
            return cur.rowcount

    def clear_available(self) -> int:
        with self.db._tx() as c:
            return c.execute("DELETE FROM card_pool WHERE status = ?", (AVAILABLE,)).rowcount
