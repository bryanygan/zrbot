"""Owner-managed single-use card pool.

Only masked metadata and a fingerprint go to SQLite. Opt-in encrypted files live beside the database until reservation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import os
import secrets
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
    """Single-use credentials with masked records in the shop database."""

    def __init__(self, db, key: str = ""):
        self.db = db
        self._pending: dict[int, bytes] = {}
        self._fernet = None
        self._key = key.encode() if key else b""
        self._checked_month = None
        if key:
            try:
                from cryptography.fernet import Fernet
                self._fernet = Fernet(key.encode())
            except Exception:   # bad key, or the cryptography package is missing
                self._fernet = None

        self._dir = db.path.with_name(db.path.name + ".unused")
        self.locked = False
        if self._fernet:
            self._restore()

    def _sync(self):
        if os.name == "posix":
            fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _file(self, ref):
        if not re.fullmatch(r"sealed-v1:[0-9a-f]{32}", ref):
            raise CardPoolError("Invalid saved card reference.")
        return self._dir / ref.split(":")[1]

    def _restore(self):
        # A changed key or damaged file pauses the pool without losing the batch.
        rows = self.db._query("SELECT id, data, fingerprint FROM card_pool WHERE status=? AND data!=''", (AVAILABLE,))
        keep = set()
        try:
            for row in rows:
                path = self._file(row["data"])
                keep.add(path)
                blob = path.read_bytes()
                card = json.loads(self._fernet.decrypt(blob))
                if not hmac.compare_digest(self._fingerprint(card["number"]), row["fingerprint"]):
                    raise CardPoolError("Saved card identity mismatch.")
                self._pending[row["id"]] = blob
            if self._dir.exists():
                for path in self._dir.iterdir():
                    if path not in keep and re.fullmatch(r"[0-9a-f]{32}", path.name):
                        path.unlink()
        except Exception:
            self._pending.clear()
            self.locked = True

    def _discard(self, row):
        if row["data"]:
            path = self._file(row["data"])
            path.unlink(missing_ok=True)
            if self._dir.exists():
                self._sync()
        self._pending.pop(row["id"], None)

    def persisted_count(self):
        return self.db._query_one("SELECT COUNT(*) n FROM card_pool WHERE status=? AND data!=''", (AVAILABLE,))["n"]

    @property
    def enabled(self) -> bool:
        return self._fernet is not None and not self.locked

    def __repr__(self) -> str:
        return f"<CardPool enabled={self.enabled}>"

    def _fingerprint(self, number: str) -> str:
        return hmac.new(self._key, number.encode(), hashlib.sha256).hexdigest()

    # ── adding / listing ────────────────────────────────────────────────

    def add_many(self, cards: list[dict], *, persist=False) -> tuple[int, int]:
        """Store cards. Returns (added, already_in_pool). Cards already known (even used or burned) are skipped."""
        if not self.enabled:
            raise CardPoolError("Card pool locked. Check CARD_POOL_KEY and the volume.")
        if persist:
            self._dir.mkdir(mode=0o700, exist_ok=True)
        added = dupes = 0
        now = time.time()
        created = []
        pending = {}
        try:
            with self.db._tx() as c:
                for card in cards:
                    fp = self._fingerprint(card["number"])
                    if c.execute("SELECT 1 FROM card_pool WHERE fingerprint = ? UNION ALL "
                                 "SELECT 1 FROM retired_cards WHERE fingerprint = ?", (fp, fp)).fetchone():
                        dupes += 1
                        continue
                    blob = self._fernet.encrypt(json.dumps(card).encode())
                    ref = ""
                    if persist:
                        ref = "sealed-v1:" + secrets.token_hex(16)
                        path = self._file(ref)
                        with path.open("xb") as saved:
                            created.append(path)
                            saved.write(blob)
                            saved.flush()
                            os.fsync(saved.fileno())
                    cur = c.execute("INSERT INTO card_pool(fingerprint, data, last4, expiry, status, created_at) VALUES(?,?,?,?,?,?)",
                              (fp, ref, card["number"][-4:], f"{card['month']}/{card['year']}", AVAILABLE, now))
                    pending[cur.lastrowid] = blob
                    added += 1
                if persist:
                    self._sync()
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            raise
        self._pending.update(pending)
        return added, dupes

    def clear_all(self) -> int:
        """Clear inventory and masked history. Block reuse of previously submitted cards."""
        with self.db._tx() as c:
            if c.execute("SELECT 1 FROM card_pool WHERE status = ?", (RESERVED,)).fetchone():
                raise CardPoolError("An order is using a card. Wait for submission to finish and retry.")
            c.execute("INSERT OR IGNORE INTO retired_cards SELECT fingerprint FROM card_pool "
                      "WHERE status IN (?, ?) AND fingerprint NOT LIKE 'expired-session:%'", (USED, BURNED))
            for row in c.execute("SELECT id,data FROM card_pool WHERE status=?", (AVAILABLE,)).fetchall():
                self._discard(row)
            deleted = c.execute("DELETE FROM card_pool").rowcount
        self._pending.clear()
        self.locked = False
        return deleted

    def expire(self):
        if not self.enabled:
            return
        now = datetime.now()
        month = now.strftime("%y%m")
        if month == self._checked_month:
            return
        with self.db._tx() as c:
            expired = c.execute("SELECT id,data FROM card_pool WHERE status = ? "
                                "AND substr(expiry,4,2)||substr(expiry,1,2) < ?", (AVAILABLE, month)).fetchall()
            for row in expired:
                self._discard(row)
                c.execute("UPDATE card_pool SET data='', status = ? WHERE id = ?", (BURNED, row["id"]))
        self._checked_month = month

    def counts(self) -> dict[str, int]:
        self.expire()
        out = {AVAILABLE: 0, RESERVED: 0, USED: 0, BURNED: 0}
        for row in self.db._query("SELECT status, COUNT(*) n FROM card_pool GROUP BY status"):
            out[row["status"]] = row["n"]
        return out

    def available_count(self) -> int:
        if not self.enabled:
            return 0
        self.expire()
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
        self.expire()
        with self.db._tx() as c:
            while True:
                row = c.execute("SELECT id,data FROM card_pool WHERE status = ? ORDER BY id LIMIT 1", (AVAILABLE,)).fetchone()
                if row is None:
                    return None
                try:
                    card = json.loads(self._fernet.decrypt(self._pending[row["id"]]))
                except Exception:   # unreadable (wrong key): park it rather than loop forever
                    self._discard(row)
                    c.execute("UPDATE card_pool SET data='', status = ? WHERE id = ?", (BURNED, row["id"]))
                    continue
                self._discard(row)
                c.execute("UPDATE card_pool SET data='', status = ?, order_id = ?, used_at = ? WHERE id = ?",
                          (RESERVED, order_id, time.time(), row["id"]))
                card["id"] = row["id"]
                return card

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

    def clear_available(self) -> int:
        with self.db._tx() as c:
            for row in c.execute("SELECT id,data FROM card_pool WHERE status=?", (AVAILABLE,)).fetchall():
                self._discard(row)
            self.locked = False
            return c.execute("DELETE FROM card_pool WHERE status = ?", (AVAILABLE,)).rowcount
