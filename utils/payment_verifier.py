"""Gmail payment-notification verification.

Reads payment notification emails (Cash App, Venmo, PayPal, Zelle via Wells
Fargo) over IMAP and matches them to pending payment codes.

Safety rules:
* Only emails whose From domain belongs to a known payment provider are used.
* The sender must be authenticated by Gmail itself: the top-most
  ``Authentication-Results`` header (added by mx.google.com on receipt) must
  show DMARC or DKIM passing for that provider's domain. A forged "you got
  paid" email from anyone else fails this check.
* An email can only ever credit one payment (tracked in ``processed_emails``).
"""

from __future__ import annotations

import email
import email.policy
import html
import imaplib
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

logger = logging.getLogger("zrbot.payments.email")

# Which sender domains count as which payment method.
PROVIDER_DOMAINS: dict[str, tuple[str, ...]] = {
    "cashapp": ("square.com", "cash.app", "squareup.com"),
    "venmo": ("venmo.com",),
    "paypal": ("paypal.com",),
    "zelle": ("wellsfargo.com", "capitalone.com"),
}

ALL_DOMAINS: tuple[str, ...] = tuple(d for ds in PROVIDER_DOMAINS.values() for d in ds)

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

AMOUNT_RE = re.compile(r"\$\s?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)")
KEYWORD_AMOUNT_RE = re.compile(
    r"(?:amount|received|paid you|sent you|were sent|you've got|you got)[^$]{0,80}"
    r"\$\s?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)",
    re.IGNORECASE,
)


# Wording that only appears on money *received* notices. Outgoing receipts
# ("You paid ...", "You sent money with Zelle") never match, so a refund you
# send with a customer's code in the note can't credit their wallet.
INCOMING_PATTERNS: dict[str, re.Pattern] = {
    "cashapp": re.compile(r"you were sent|paid you|payment received", re.IGNORECASE),
    "venmo": re.compile(r"paid you", re.IGNORECASE),
    "zelle": re.compile(r"you received money|sent you", re.IGNORECASE),
    "paypal": re.compile(r"you've got money|you received|sent you", re.IGNORECASE),
}

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_AMT = r"\$\s?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
# A payer's display name at the start of a subject: letters, spaces and . ' - only.
_NAME = r"(?:[^\W\d_]|[ .'\-]){1,100}"

# Strict, provider-specific rules for AUTO-crediting. Everything here is text
# the provider writes itself (sender, subject, the opening line), never the
# payer's note. A payer controls the note, so a note like "paid you $50" or a
# payment *request* / invoice with the code in it must never auto-credit.
# Emails that don't match these rules still reach the owner as a review.
STRICT_RULES: dict[str, list[dict]] = {
    "cashapp": [{
        "senders": ("cash@square.com",),
        "sender_domains": ("notifications.cash.app",),
        "subject": re.compile(r"^\s*payment received\s*$", re.IGNORECASE),
        "amount_in": "text",
        "amount": re.compile(r"^\s*You were sent " + _AMT + r" by ", re.IGNORECASE),
    }],
    "venmo": [{
        "senders": ("venmo@venmo.com",),
        "sender_domains": (),
        "subject": re.compile(r"^" + _NAME + r" paid you " + _AMT + r"\s*$", re.IGNORECASE),
        "amount_in": "subject",
        "amount": re.compile(r" paid you " + _AMT + r"\s*$", re.IGNORECASE),
    }],
    "zelle": [{  # Wells Fargo
        "senders": (),
        "sender_domains": ("wellsfargo.com",),
        "subject": re.compile(r"^\s*you received money with zelle\s*$", re.IGNORECASE),
        "amount_in": "text",
        "amount": re.compile(r"sent you " + _AMT, re.IGNORECASE),
    }, {  # Capital One
        "senders": ("capitalone@notification.capitalone.com",),
        "sender_domains": (),
        "subject": re.compile(r"^\s*good news: someone sent you money with zelle\s*$", re.IGNORECASE),
        "amount_in": "text",
        "amount": re.compile(r"has just sent you money with Zelle in the amount of " + _AMT, re.IGNORECASE),
    }],
    # PayPal: "<Name> sent you $45.00 USD". The "You've got money" format is
    # used for eChecks, which can still bounce, so it (and anything mentioning
    # an eCheck) goes to review. Invoices ("sent you an invoice for $X") and
    # money requests don't match the subject.
    "paypal": [{
        "senders": ("service@paypal.com",),
        "sender_domains": (),
        "subject": re.compile(r"^" + _NAME + r" sent you " + _AMT + r"\s*USD\s*$", re.IGNORECASE),
        "amount_in": "subject",
        "amount": re.compile(r" sent you " + _AMT + r"\s*USD\s*$", re.IGNORECASE),
        "require": re.compile(r" sent you " + _AMT + r"\s*USD.*Transaction ID", re.IGNORECASE | re.DOTALL),
        "reject": re.compile(r"e\s*-?\s*check", re.IGNORECASE),
    }],
}


# Where the payer's note sits in a provider's "money received" email. When a provider is listed here, a code
# auto-credits only if it's inside that note: the rest of the email (including the payer's display name in the
# subject) is ignored for matching, and a code found elsewhere goes to review.
#   PayPal: "<Name> sent you $1.00 USD Amount $1.00 USD Note from <Name> <note> Transaction date ..."
def extract_note(method: str | None, subject: str, text: str) -> str | None:
    """The payer's note, if this provider has a known note position and the email has one; else None."""
    if method != "paypal":
        return None
    m = re.match(r"^\s*(" + _NAME + r") sent you ", subject, re.IGNORECASE)
    if not m:
        return None
    flat = re.sub(r"\s+", " ", text)
    note = re.search(r"\bNote from " + re.escape(m.group(1).strip()) + r" (.*?) Transaction (?:date|ID)\b", flat,
                     re.IGNORECASE)
    return note.group(1).strip() if note else None


NOTE_PROVIDERS = {"paypal"}


def is_incoming(method: str | None, subject: str, text: str) -> bool:
    pattern = INCOMING_PATTERNS.get(method or "")
    return bool(pattern and pattern.search(subject + "\n" + text))


def strict_amount(method: str | None, from_addr: str, subject: str, text: str,
                  all_amounts: list[int]) -> int | None:
    """The received amount, if this email can be trusted for auto-credit; else None.

    Requires a known sender, the provider's exact "money received" subject, the
    amount in a provider-written position, and every dollar amount in the email
    to agree (a note containing a different "$" amount sends it to review).
    """
    addr = from_addr.lower().strip()
    domain = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    for rule in STRICT_RULES.get(method or "", []):
        if addr not in rule["senders"] and not any(domain_matches(domain, d) for d in rule["sender_domains"]):
            continue
        if not rule["subject"].search(subject):
            continue
        flat = re.sub(r"\s+", " ", subject + "\n" + text)
        if rule.get("reject") and rule["reject"].search(flat):
            return None
        if rule.get("require") and not rule["require"].search(flat):
            return None
        m = rule["amount"].search(subject if rule["amount_in"] == "subject" else text)
        if not m:
            continue
        amount = _to_cents(m.group(1))
        if any(a != amount for a in all_amounts):
            return None
        return amount
    return None


def normalize_address(addr: str) -> str:
    """Lowercase; for Gmail, drop dots and +tags so aliases compare equal."""
    addr = (addr or "").strip().lower()
    if "@" not in addr:
        return addr
    local, domain = addr.rsplit("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        local = local.split("+", 1)[0].replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


# Override in tests to serve DKIM public keys without real DNS.
DKIM_DNSFUNC = None
MAX_DKIM_SIGNATURES = 3   # provider-domain signatures checked per email (each costs a DNS lookup + RSA)
DKIM_DNS_TIMEOUT = 5      # seconds per key lookup


def verify_provider_dkim(raw: bytes, from_domain: str) -> set[str] | None:
    """Verify the provider's DKIM signature ourselves.

    Returns the set of header names covered by a signature that cryptographically
    verifies and whose ``d=`` is within the sender's provider domain, or None.
    Reading ``h=`` from the signature that actually verified (rather than matching
    Authentication-Results text back to a header) means a forged extra
    DKIM-Signature header can't vouch for anything.
    """
    base = next((b for b in ALL_DOMAINS if domain_matches(from_domain, b)), None)
    if base is None:
        return None
    try:
        import dkim
    except ImportError:  # pragma: no cover - dependency missing: never auto-credit
        logger.error("dkimpy is not installed; payment emails can't be auto-verified")
        return None
    try:
        d = dkim.DKIM(raw, timeout=DKIM_DNS_TIMEOUT)  # parse once
        count = len(email.message_from_bytes(raw).get_all("DKIM-Signature") or [])
    except Exception as exc:
        logger.info("DKIM parse error: %s", exc)
        return None
    checked = 0
    for idx in range(min(count, 20)):
        if checked >= MAX_DKIM_SIGNATURES:
            break
        try:
            prep = d.verify_headerprep(idx)
            if not prep:
                continue
            sig, include_headers, _ = prep
            if not domain_matches(sig.get(b"d", b"").decode("ascii", "replace"), base):
                continue  # cheap skip: not the provider's own signature
            checked += 1
            ok = d.verify(idx=idx, dnsfunc=DKIM_DNSFUNC) if DKIM_DNSFUNC else d.verify(idx=idx)
        except Exception as exc:  # malformed signature, DNS failure, ...
            logger.info("DKIM verification error (sig %d): %s", idx, exc)
            continue
        if ok:
            return {h.decode("ascii", "replace").lower() for h in include_headers}
    return None


def domain_matches(domain: str, base: str) -> bool:
    domain = domain.lower().strip(".")
    return domain == base or domain.endswith("." + base)


def method_for_domain(domain: str) -> str | None:
    for method, bases in PROVIDER_DOMAINS.items():
        if any(domain_matches(domain, b) for b in bases):
            return method
    return None


def _to_cents(num: str) -> int:
    num = num.replace(",", "")
    if "." in num:
        whole, frac = num.split(".", 1)
        frac = (frac + "00")[:2]
    else:
        whole, frac = num, "00"
    return int(whole or 0) * 100 + int(frac)


def extract_amounts(text: str) -> list[int]:
    return [_to_cents(m.group(1)) for m in AMOUNT_RE.finditer(text)]


def primary_amount(subject: str, text: str) -> int | None:
    """Best guess at the amount received: subject first, then "amount/received ... $X", then first $X."""
    subj = extract_amounts(subject)
    if subj:
        return subj[0]
    m = KEYWORD_AMOUNT_RE.search(text)
    if m:
        return _to_cents(m.group(1))
    amounts = extract_amounts(text)
    return amounts[0] if amounts else None


def normalize(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</td>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(raw))


def _strip_comments(value: str) -> str:
    """Remove (possibly nested) comments. Quoted strings and backslash escapes are
    honoured at every depth, so a ")" inside a quoted address can't end a comment early."""
    out, depth, quoted, escaped = [], 0, False, False
    for ch in value:
        keep = depth == 0
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif quoted:
            quoted = ch != '"'
        elif ch == '"':
            quoted = True
        elif ch == "(":
            depth += 1
            keep = False
        elif ch == ")" and depth:
            depth -= 1
            keep = False
        if keep:
            out.append(ch)
    return "".join(out)


def _split_unquoted(value: str, sep: str | None) -> list[str]:
    """Split on ``sep`` (or runs of whitespace when None) only outside quoted strings."""
    out, cur, quoted, escaped = [], [], False, False
    for ch in value:
        if escaped:
            escaped = False
            cur.append(ch)
            continue
        if ch == "\\":
            escaped = True
            cur.append(ch)
            continue
        if ch == '"':
            quoted = not quoted
        if not quoted and ((sep is None and ch.isspace()) or ch == sep):
            if cur or sep is not None:
                out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if cur or (sep is not None and out):
        out.append("".join(cur))
    return [t for t in out if t.strip()] if sep is None else out


def parse_auth_results(header: str) -> tuple[str, list[tuple[str, str, dict[str, str]]]]:
    """Parse an Authentication-Results header into (authserv_id, [(method, result, props)]).

    Comments are dropped first, so text inside them (e.g. an attacker-chosen
    envelope sender echoed in an SPF comment) can never look like a result.
    """
    parts = [p.strip() for p in _split_unquoted(_strip_comments(header), ";")]
    first = _split_unquoted(parts[0], None) if parts else []
    authserv = first[0].lower() if first else ""
    results = []
    for part in parts[1:]:
        tokens = _split_unquoted(part, None)
        if not tokens or "=" not in tokens[0]:
            continue
        method, result = tokens[0].split("=", 1)
        props = {}
        for tok in tokens[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                props[k.lower()] = v.strip('"')
        results.append((method.lower(), result.lower(), props))
    return authserv, results


def is_authenticated(auth_results: list[str], from_domain: str) -> bool:
    """Check the top-most Gmail Authentication-Results header for this sender."""
    if not auth_results or not from_domain:
        return False
    authserv, results = parse_auth_results(auth_results[0])
    if authserv != "mx.google.com":
        return False
    base = next((b for b in ALL_DOMAINS if domain_matches(from_domain, b)), None)
    if base is None:
        return False
    for method, result, props in results:
        if result != "pass":
            continue
        if method == "dmarc":
            hf = props.get("header.from", "").lower()
            if re.fullmatch(r"[a-z0-9.-]+", hf) and hf == from_domain.lower() and domain_matches(hf, base):
                return True
        elif method == "dkim":
            signer = props.get("header.d") or props.get("header.i", "").rsplit("@", 1)[-1]
            if signer and re.fullmatch(r"[A-Za-z0-9.-]+", signer) and domain_matches(signer, base):
                return True
    return False


@dataclass
class PaymentEmail:
    uid: str
    message_id: str
    from_addr: str
    from_name: str
    from_domain: str
    subject: str
    text: str
    received_at: datetime | None
    authentic: bool
    method: str | None
    amount_cents: int | None
    amounts: list[int] = field(default_factory=list)
    incoming: bool = False
    # Set only when the email passes STRICT_RULES; the only amount trusted for auto-credit.
    verified_amount_cents: int | None = None
    to_addrs: list[str] = field(default_factory=list)  # normalized addresses of the single To: header
    to_signed: bool = False  # exactly one To: header, covered by the verified provider DKIM signature
    dkim_verified: bool = False  # a provider-domain DKIM signature verified locally
    note: str | None = None  # the payer's note, where the provider has a known note position (PayPal)

    def addressed_to(self, recipients) -> bool:
        """True if this email was (provably) sent only to ``recipients``."""
        wanted = {normalize_address(r) for r in recipients if r}
        return self.to_signed and bool(self.to_addrs) and all(a in wanted for a in self.to_addrs)

    @property
    def normalized(self) -> str:
        # Drop links first: receipt/tracking URLs are long random strings.
        return normalize(URL_RE.sub(" ", self.subject + " " + self.text))

    def find_code(self, codes: list[str]) -> str | None:
        norm = self.normalized
        for code in codes:
            if normalize(code) in norm:
                return code
        return None

    def code_in_note(self, code: str) -> bool:
        """For providers with a known note position, the code must be inside the payer's note."""
        if self.method not in NOTE_PROVIDERS:
            return True
        return self.note is not None and normalize(code) in normalize(self.note)

    def snippet(self, length: int = 300) -> str:
        body = re.sub(r"\s+", " ", self.text).strip()
        return body[:length] + ("…" if len(body) > length else "")

    def summary(self) -> str:
        amt = f"${self.amount_cents / 100:.2f}" if self.amount_cents is not None else "?"
        when = self.received_at.strftime("%Y-%m-%d %H:%M UTC") if self.received_at else "?"
        return f"{self.method or '?'} | {amt} | {self.subject[:120]} | {when}"


def parse_email(raw: bytes, uid: str = "") -> PaymentEmail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    from_domain = from_addr.rsplit("@", 1)[-1].lower() if "@" in from_addr else ""
    subject = str(msg.get("Subject", "") or "")
    message_id = str(msg.get("Message-ID", "") or "").strip() or f"uid:{uid}"
    try:
        received_at = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
        if received_at and received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        received_at = None

    plain_parts, html_parts = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain_parts if ctype == "text/plain" else html_parts).append(content)
    text = "\n".join(plain_parts + [html_to_text(h) for h in html_parts])

    auth = [str(h) for h in (msg.get_all("Authentication-Results") or [])]
    method = method_for_domain(from_domain)
    amounts = extract_amounts(subject + "\n" + text)
    to_headers = [str(x) for x in (msg.get_all("To") or [])]
    to_addrs = [normalize_address(a) for _, a in getaddresses(to_headers) if a]
    authentic = is_authenticated(auth, from_domain)
    # Cheap check first: only spend DNS/RSA on provider emails Gmail already authenticated.
    signed = verify_provider_dkim(raw, from_domain) if method and authentic else None
    return PaymentEmail(
        uid=uid,
        message_id=message_id,
        from_addr=from_addr,
        from_name=from_name,
        from_domain=from_domain,
        subject=subject,
        text=text,
        received_at=received_at,
        authentic=authentic,
        method=method,
        amount_cents=primary_amount(subject, text),
        amounts=amounts,
        incoming=is_incoming(method, subject, text),
        verified_amount_cents=strict_amount(method, from_addr, subject, text, amounts),
        to_addrs=to_addrs,
        dkim_verified=signed is not None,
        note=extract_note(method, subject, text),
        # DKIM signs only the bottom-most To: header, so an extra (unsigned) To:
        # could be added above it. Require exactly one, covered by a verified signature.
        to_signed=len(to_headers) == 1 and signed is not None and "to" in signed,
    )


def imap_date(dt: datetime) -> str:
    return f"{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt.year}"


def _from_criteria(domains: tuple[str, ...]) -> list[str]:
    terms: list[str] = []
    for d in domains:
        terms += ["FROM", f'"{d}"']
    return ["OR"] * (len(domains) - 1) + terms


def _logout_quietly(imap) -> None:
    try:
        imap.logout()
    except Exception:
        try:
            imap.shutdown()
        except Exception:
            pass


def is_connection_limit(exc: BaseException | str) -> bool:
    """Gmail's "Too many simultaneous connections": temporary, clears as stale connections time out."""
    return "too many simultaneous connections" in str(exc).lower()


class GmailWatcher:
    """Blocking IMAP client. Call its methods via ``asyncio.to_thread``."""

    def __init__(self, address: str, app_password: str, folder: str = "[Gmail]/All Mail",
                 host: str = "imap.gmail.com"):
        self.address = address
        self.app_password = app_password.replace(" ", "")
        self.folder = folder
        self.host = host
        self._imap: imaplib.IMAP4_SSL | None = None
        self._uidvalidity: str | None = None
        self._seen: set[str] = set()
        # The payment checker, the startup login check and /shopadmin "Test Gmail" each run in their own
        # thread. Without this lock two of them could connect at once, and the replaced connection was
        # never logged out. Gmail allows only ~15 connections per account, so a few leaks lock it out.
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.address and self.app_password)

    def _connect(self) -> None:
        self._close()   # never hold two connections
        imap = imaplib.IMAP4_SSL(self.host, 993, timeout=30)
        try:
            imap.login(self.address, self.app_password)
            typ, _ = imap.select(f'"{self.folder}"', readonly=True)
            if typ != "OK":
                logger.warning("Could not open %s, falling back to INBOX", self.folder)
                typ, _ = imap.select("INBOX", readonly=True)
                if typ != "OK":
                    raise imaplib.IMAP4.error("could not select a mailbox")
        except BaseException:
            _logout_quietly(imap)   # a half-open connection still counts against Gmail's limit
            raise
        _, data = imap.response("UIDVALIDITY")
        validity = data[0].decode() if data and data[0] else None
        if validity != self._uidvalidity:
            self._seen.clear()
            self._uidvalidity = validity
        self._imap = imap

    def _close(self) -> None:
        if self._imap is not None:
            _logout_quietly(self._imap)
            self._imap = None

    def close(self) -> None:
        """Log out (call on shutdown so the connection doesn't linger on Gmail's side)."""
        with self._lock:
            self._close()

    def check_login(self) -> None:
        """Raise if the credentials don't work. Reuses a healthy connection instead of opening another."""
        with self._lock:
            if self._imap is not None:
                try:
                    self._imap.noop()
                    return
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError):
                    pass
            self._connect()

    def fetch_new(self, since: datetime) -> list[PaymentEmail]:
        """Return provider emails received since ``since`` that this watcher hasn't returned before."""
        with self._lock:
            for attempt in range(2):
                try:
                    return self._fetch_new(since)
                except (imaplib.IMAP4.abort, imaplib.IMAP4.error, OSError) as exc:
                    logger.warning("IMAP error (attempt %d): %s", attempt + 1, exc)
                    self._close()
                    if attempt == 1 or is_connection_limit(exc):
                        raise   # retrying straight away can't help when Gmail is refusing new connections
        return []

    def _fetch_new(self, since: datetime) -> list[PaymentEmail]:
        if self._imap is None:
            self._connect()
        else:
            self._imap.noop()
        assert self._imap is not None
        criteria = ["SINCE", imap_date(since - timedelta(days=1))] + _from_criteria(ALL_DOMAINS)
        typ, data = self._imap.uid("SEARCH", *criteria)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"search failed: {data}")
        uids = [u.decode() for u in (data[0] or b"").split()]
        new = [u for u in uids if u not in self._seen]
        results: list[PaymentEmail] = []
        for i in range(0, len(new), 25):
            chunk = new[i:i + 25]
            typ, msgdata = self._imap.uid("FETCH", ",".join(chunk), "(BODY.PEEK[])")
            if typ != "OK":
                raise imaplib.IMAP4.error(f"fetch failed: {msgdata}")
            for item in msgdata:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                m = re.search(rb"UID (\d+)", item[0])
                uid = m.group(1).decode() if m else ""
                try:
                    parsed = parse_email(item[1], uid)
                except Exception as exc:  # never let one bad email stop the loop
                    logger.warning("Failed to parse email uid=%s: %s", uid, exc)
                    continue
                if parsed.received_at and parsed.received_at < since - timedelta(hours=1):
                    continue
                results.append(parsed)
            self._seen.update(chunk)
        return results


def evaluate_match(found_cents: int | None, expected_cents: int) -> str:
    """'ok' when the amount received equals what was requested, else 'mismatch'."""
    return "ok" if found_cents == expected_cents else "mismatch"
