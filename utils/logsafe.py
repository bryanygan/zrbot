"""Logging setup and redaction.

Everything the bot logs goes through ``RedactingFormatter``, so a secret can't reach the console, the log file or a
pasted log even if some code (or a supplier echoing a request back) puts one in a message or traceback:

- the exact values of every secret environment variable (tokens, API keys, passwords, the fallback card) are replaced
  with ``[REDACTED:<NAME>]``;
- card-number-shaped digit runs (15-16 digits passing the Luhn check, optionally grouped with spaces or dashes) become
  ``[CARD]``. Discord IDs are 17-19 digits, so they survive;
- ``Bearer`` tokens, Stripe keys and ``"cvv": "123"``-style pairs are masked.

``safe_json`` renders a supplier payload for a log line: sensitive keys dropped, long values cut, bounded length.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
from pathlib import Path

SECRET_ENV_VARS = (
    "DISCORD_TOKEN", "OTP_API_KEY", "WOOLIX_API_KEY", "NOVA_API", "STRIPE_SECRET_KEY", "GMAIL_APP_PASSWORD",
    "CARD_POOL_KEY", "WOOLIX_CARD_NUMBER", "WOOLIX_CARD_CVV", "USPS_CONSUMER_KEY", "USPS_CONSUMER_SECRET",
)

_CARDISH = re.compile(r"(?<![\d])(?:\d[ -]?){14,15}\d(?![\d])")
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_STRIPE = re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{8,}")
_KV_SECRET = re.compile(r"""(?i)(["']?(?:cvv|cvc|card_?number|password|api_?key|secret|token)["']?\s*[:=]\s*)(["']?)[^"',\s}]+""")
SENSITIVE_KEYS = re.compile(r"(?i)^(vcc|card|cvv|cvc|number|pan|card_?number|exp(iry)?(_month|_year)?|month|year|"
                            r"password|secret|token|api_?key|authorization|x-api-key|email|customer_email|qr_code|phone|address|delivery_address|deliver_to|street|building|instructions)$")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def _secret_values() -> list[tuple[str, str]]:
    out = []
    for name in SECRET_ENV_VARS:
        val = (os.environ.get(name) or "").strip()
        if len(val) >= 6:          # too-short values (a 3-digit CVV) would mangle ordinary numbers
            out.append((val, name))
    return sorted(out, key=lambda p: -len(p[0]))


_SECRETS = _secret_values()


def refresh_secrets() -> None:
    global _SECRETS
    _SECRETS = _secret_values()


def redact(text: str) -> str:
    if not text:
        return text
    for val, name in _SECRETS:
        if val in text:
            text = text.replace(val, f"[REDACTED:{name}]")

    def card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[CARD]" if len(digits) in (15, 16) and _luhn_ok(digits) else m.group(0)
    text = _CARDISH.sub(card, text)
    text = _BEARER.sub(r"\1 [REDACTED]", text)
    text = _STRIPE.sub("[REDACTED:stripe-key]", text)
    text = _KV_SECRET.sub(r"\1\2[REDACTED]", text)
    return text


def scrub(obj, depth: int = 0):
    """A copy of a JSON-like value with sensitive keys removed and long strings cut."""
    if depth > 6:
        return "…"
    if isinstance(obj, dict):
        return {k: ("[REDACTED]" if SENSITIVE_KEYS.match(str(k)) else scrub(v, depth + 1)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        items = [scrub(v, depth + 1) for v in obj[:30]]
        return items + ([f"… {len(obj) - 30} more"] if len(obj) > 30 else [])
    if isinstance(obj, str) and len(obj) > 300:
        return obj[:300] + "…"
    return obj


def safe_json(obj, limit: int = 1500) -> str:
    try:
        text = json.dumps(scrub(obj), default=str, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        text = repr(obj)
    text = redact(text)
    return text if len(text) <= limit else text[:limit] + f"…(+{len(text) - limit} chars)"


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def log_dir() -> Path:
    base = Path(os.environ.get("DATA_PATH") or Path(__file__).resolve().parent.parent / "data")
    return base / "logs"


def log_file() -> Path:
    return log_dir() / "zrbot.log"


def setup_logging() -> None:
    """Console + a rotating file on the data volume (10 x 5 MB), both redacted. LOG_LEVEL sets the level."""
    level = getattr(logging, (os.environ.get("LOG_LEVEL") or "INFO").upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = RedactingFormatter(LOG_FORMAT)
    # Route DEBUG/INFO to stdout and WARNING+ to stderr so platforms like Railway don't tag INFO lines as errors.
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(fmt)
    stdout_handler.addFilter(lambda rec: rec.levelno < logging.WARNING)
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(fmt)
    root.addHandler(stdout_handler)
    root.addHandler(stderr_handler)
    try:
        log_dir().mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(log_file(), maxBytes=5_000_000, backupCount=10, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as exc:
        logging.getLogger("zrbot").warning("Log file unavailable (%s); console only", exc)
    # discord.py's gateway chatter at INFO isn't useful; keep its warnings and errors.
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    logging.getLogger("discord.client").setLevel(max(level, logging.INFO))


def tail(path: Path | None = None, lines: int = 400, grep: str | None = None) -> str:
    """The last ``lines`` lines of the log (across the newest rotated file too), optionally filtered."""
    path = path or log_file()
    chunks = []
    for p in (Path(f"{path}.1"), path):
        try:
            chunks.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    rows = "".join(chunks).splitlines()
    if grep:
        g = grep.lower()
        rows = [r for r in rows if g in r.lower()]
    return "\n".join(rows[-lines:])


_ORDERISH = re.compile(r"/(orders?|cart|preview|purchase|checkin|links|confirm)", re.I)


def log_http(log: logging.Logger, supplier: str, method: str, path: str, status: int | str, started: float, *,
             params: dict | None = None, body=None, payload=None, attempt: int = 0,
             orderish: bool | None = None) -> None:
    """One line per supplier API call. Order-related calls carry the (redacted) request and response; lookups
    (stores, menus) carry their response only at DEBUG, since those are large and harmless."""
    import time as _time
    ms = int((_time.monotonic() - started) * 1000)
    if orderish is None:
        orderish = method.upper() != "GET" or bool(_ORDERISH.search(path))
    head = f"{supplier} {method.upper()} {path} -> {status} in {ms}ms" + (f" (retry {attempt})" if attempt else "")
    if params:
        head += f" params={safe_json(params, 300)}"
    failed = not isinstance(status, int) or status >= 400
    if orderish or failed:
        if body is not None:
            head += f" request={safe_json(body, 800)}"
        if payload is not None:
            head += f" response={safe_json(payload, 2500)}"
        log.log(logging.WARNING if failed else logging.INFO, head)
    else:
        log.info(head)
        if payload is not None and log.isEnabledFor(logging.DEBUG):
            log.debug("%s %s response=%s", supplier, path, safe_json(payload, 2500))
