# ZR Bot — Handoff Notes

Context for the next agent working on this repo: what the owner asked for, what was built, its current state, and what's queued up.

---

## 1. Current state

| Item | Status |
|---|---|
| Repo | `bryanygan/zrbot` (Python, discord.py 2.x, hosted on **Railway** as a worker: `Procfile` → `python bot.py`) |
| Working branch | `claude/vigilant-darwin-vkhhan` |
| PR #3 | **Merged.** Removed the Weekend Deal Hunter commands |
| PR #4 | **Open, not merged.** Shop, `/prinpayments`, custom emojis, stock-format fix. <https://github.com/bryanygan/zrbot/pull/4> |
| Tests | `python -m pytest -q tests/ --ignore=tests/test_yupoo_live.py`: **113 pass** on Python 3.11 and 3.13 |
| Live verification | Nov 29 2026, read-only via `railway run`: oh-my-otp `/stock` + `/balance` OK, Gmail IMAP login OK, Stripe live restricted key authenticates, `DATA_PATH=/data` is the volume. Live top-up/purchase tests still to do (§10) |

Commits on the branch (oldest first):

1. `fba29eb` chore: remove Weekend Deal Hunter commands *(merged via #3)*
2. `025ac38` feat: wallet shop with verified top-ups and oh-my-otp CVS coupons
3. `1e512f8` feat: /prinpayments command and stricter payment email matching
4. `7795343` feat: custom payment emojis on /prinpayments and shop top-ups
5. `56076a7` fix: handle oh-my-otp stock responses with per-offer objects

---

## 2. Requests, in order

1. **Remove the deal-watching commands.** Done: `commands/deals.py` was deleted, along with `/deals`, `/dealstatus`, `/watch`, `/unwatch`, `/watchlist`, `/preferences` and the feedback buttons. All other commands were verified to still register.
2. **Build a shop on top of oh-my-otp (CVS only for now)**, with a 7-step flow:
   1. A Discord dashboard message lists services and prices.
   2. The customer tops up a wallet with Cash App, Venmo, Zelle, PayPal F&F, or card via Stripe.
   3. Each payment gets a unique code. The bot watches the owner's Gmail (app password) for a matching confirmation email until it finds one or times out.
   4. The customer presses "I paid". The bot checks email or Stripe, confirms, and shows the wallet balance. If the customer started an order without enough funds, the bot sends them back to it; otherwise it shows the services.
   5. If the payment isn't found, the bot DMs the owner (user `745694160002089130`) all the details and lets them approve, deny or change the amount.
   6. The customer picks a service and quantity.
   7. Items are delivered by DM.
3. **Use the real email samples**, keep `/payments` unchanged, and add `/prinpayments` using the payment info from the owner's other bot (`views.py`).
4. **Add the custom emojis** for payment methods, with the `card` emoji for Stripe.
5. **Open a PR.** PR #4 already existed with a default title, so its title and body were updated instead.
6. **Fix the `/shopadmin` crash** (`int() argument must be ... not 'dict'`). Done; see §8.

### Owner's answers to clarifying questions (these are binding decisions)

| Topic | Decision |
|---|---|
| Pricing (sell price) | $4 off → $0.50, $5 off → $0.75, $8 off → $1.50. The agent set $7 → $1.25, $11 → $2.25, $12 → $3.00 (about 3× cost). All editable in `/shopadmin` |
| Costs (owner's oh-my-otp price) | $4 $0.20 · $5 $0.25 · $7 $0.40 · $8 $0.50 · $11 $0.75 · $12 $1.00 |
| Free $4/$5 offers | **Sell them** (oh-my-otp docs say they're free, shared at 2/day, resetting at midnight EST) |
| Quantity | No max except stock. The API caps at 20 per request, so the bot splits orders into batches |
| Before purchasing | Check the owner's oh-my-otp balance first. If too low, DM the owner and show the customer a generic "contact staff" error **without charging** |
| API failure after charge | Auto-refund the wallet and alert the owner |
| Shop payment handles | Set in `/shopadmin` → Payment methods (defaults in `utils/shop_db.py`) |
| PayPal note | OK to include the code in the note (overrides the old "no notes" instruction) |
| Top-up limits | Min $1, max $100, preset buttons plus custom amount |
| Card fees | Added on top: 2.9% + $0.30, editable |
| Zelle bank | Wells Fargo |
| Unique-cents trick | **Declined.** Matching relies on the code in the note |
| Verify timeout | Poll every 30s for 30 minutes after "I paid", then send to manual review |
| UI placement | Permanent dashboard message in a specific channel; the rest in ephemeral replies plus DM delivery |
| Customer notifications on review | Yes: notify the customer on approve, deny or adjusted amount |
| Admin | `/balance`, `/setbalance`, `/refund`, `/orders`, `/stock`, plus a dashboard for margins, enabling/disabling services, payment methods and anything else useful |
| Storage | Owner has a **Railway Volume**, so SQLite on `DATA_PATH` |

---

## 3. Architecture (new and changed files)

```
bot.py                     # registers prinpayments + shop modules (deals import removed)
config.py                  # new shop env vars (see §6)
commands/
  shop.py                  # Shop service class, dashboard, customer flows, payment checker, owner review, DynamicItems
  shop_admin.py            # /shopadmin dashboard + /balance /setbalance /addbalance /refund /orders /stock /payment
  prinpayments.py          # /prinpayments buttons (ported from the owner's other bot)
utils/
  shop_db.py               # SQLite: wallets, ledger, payments, orders, kv settings, processed_emails
  otp_client.py            # oh-my-otp client (balance/stock/purchase) + defensive response parsing
  payment_verifier.py      # Gmail IMAP watcher + email parsing, authenticity, code/amount extraction
  stripe_client.py         # Stripe Checkout REST client (polled, no webhook)
  shop_utils.py            # money parse/format, card fee math, payment deep links, PAYMENT_EMOJIS
tests/
  test_shop.py             # 40 shop tests (DB, parsing, flows, emails, prinpayments, command schemas)
  fixtures/*.eml           # SANITIZED real Cash App / Venmo / Wells Fargo Zelle emails (no PII)
README.md                  # shop + /prinpayments docs, env vars, structure
```

### How the pieces fit
- `commands/shop.py::setup(bot)` builds a module-level `Shop` singleton (`get_shop()`, also `bot.shop`). It registers the persistent `DashboardView`, the dynamic buttons, an `on_ready` listener and `/wallet`, then calls `shop_admin.setup(bot, shop)`.
- **`on_ready`** starts two `tasks.loop`s:
  - `checker`, every 30s: `run_checks()` runs the Stripe, email and timeout checks.
  - `dashboard_refresher`, every 180s: edits the dashboard message only when its content has changed.

  It also tests the Gmail login and DMs the owner if it fails.
- **Restart-safe buttons** use `discord.ui.DynamicItem` (templates):

  | Button | Custom ID |
  |---|---|
  | I've paid | `shop:paid:<pid>` |
  | Cancel | `shop:cancelpay:<pid>` |
  | Copy code | `shop:copy:<pid>` |
  | Complete my order | `shop:resume:<pid>` |
  | Owner review | `shop:rv:(ok|amt|no):<pid>` |

  The dashboard uses static IDs `shop:dash:browse|topup|wallet`, and `/prinpayments` uses `prinpay:<method>`. Ephemeral wizard steps use normal views with a 15-minute timeout.
- **Old `/payments`** is in `bot.py` with `payment_zelle1` and similar IDs handled in `on_interaction`. **Leave it unchanged** (owner's request).

### Payment lifecycle (`payments.status`)
```
awaiting ──"I've paid"──▶ checking ──30 min, no email──▶ review ──owner──▶ completed / denied
   │                         │                              ▲
   │ pay window (60m)        │ matching email ─────────▶ completed (auto)
   ▼                         │ amount mismatch ─────────────┘
expired / cancelled ── late matching email ──▶ review
```
- **Auto-credit:** requires an authentic, incoming provider email containing the code **and** whose primary amount equals `charge_cents` exactly.
- **Wrong amount:** goes to immediate review, with the email shown in the owner DM.
- **Second email for an already-completed code:** sends the owner an FYI only (suggesting `/addbalance`).
- **No email found:** the owner DM lists "possible matches", meaning recent authentic emails with the same amount but no or a wrong code (useful for mistyped codes).
- **Card:** Stripe Checkout Session, expiring after max(window, 31) minutes. The checker polls `payment_status == "paid"`. The card fee is charged on top; the wallet is credited with the requested amount.
- **Crediting once:** `ShopDB.complete_payment` is idempotent, and `processed_emails` means an email can credit at most once.
- **One active top-up per user** at a time.
- **Late emails:** Gmail is polled only while a payment is active or one closed within 24h. Emails are matched against non-card payments from the last 3 days.

### Purchase flow (`Shop.purchase`)
1. Check: shop open, service and offer enabled, API key set, no concurrent purchase for the user (per-user lock).
2. Wallet balance ≥ total; otherwise return the shortfall. The UI offers **Top up $X**, carrying an `intent` (service/offer/qty) on the payment.
3. Live `/stock` check, then live `/balance` check (≥ cost × qty). If the oh-my-otp balance is too low: alert the owner, return a generic error, **no charge**.
4. `create_order_and_charge` (atomic), then buy in batches of up to 20 with `Idempotency-Key = zr-<install_id>-o<order>-<chunk>`. `install_id` is random per database, so a wiped DB can't replay old keys.
5. Refund any undelivered portion automatically. Alert the owner on errors or when the oh-my-otp balance drops below the threshold.
6. Deliver by DM: a header embed plus one embed per coupon (barcode image, expiry, ExtraCare #). If DMs are closed, fall back to an ephemeral followup. Customers can resend from **Wallet → Resend**; admins from `/orders <user> <order_id>`.

### Data model (`DATA_PATH/shop.db`; all money in integer cents)
- `kv`: `settings` JSON (merged over `DEFAULT_SETTINGS`), `dashboard_message_id`, `install_id`
- `wallets(user_id, balance_cents ≥ 0)`
- `ledger`: every balance change (`topup`, `purchase`, `refund`, `admin_set`, `admin_adjust`)
- `payments`: code, method, amount_cents (wallet credit), charge_cents (amount to pay; includes the card fee), status, timestamps, stripe ids, email evidence, owner review message id, `intent`
- `orders`: qty, unit price, total, cost, delivered_qty, refunded_cents, items JSON (coupons), track_ids, error
- `processed_emails(message_id, payment_id, outcome)`

### Settings (`/shopadmin`, stored in `kv.settings`; defaults in `utils/shop_db.py::DEFAULT_SETTINGS`)
- **Shop and catalog:** shop open/closed; per-service and per-offer enabled flags, `price_cents` and `cost_cents`.
- **Payment methods:** label, handle and enabled flag for each. Card is auto-hidden without `STRIPE_SECRET_KEY`.
- **Top ups:** min/max and presets.
- **Fees and timing:** card fee % and fixed fee; payment window (60m); verify timeout (30m); low oh-my-otp balance alert ($5).
- **Other dashboard tools:** cost × markup pricing, pending payments (with review buttons), stats (24h/7d/30d/all: top-ups by method, revenue, cost, profit, wallet liability), repost the shop message, test Gmail, check payments now.
- **Costs are not auto-updated from purchases** (removed deliberately: free $4/$5 claims could report $0). Profit stats use each order's actual cost from the API.

### Admins
`SHOP_ADMIN_IDS = {OWNER_ID} | env SHOP_ADMIN_IDS`. Review DMs always go to `OWNER_ID` (`745694160002089130`, the default in `config.py`). Admin slash commands also have `default_permissions(administrator=True)`.

---

## 4. Email verification details (`utils/payment_verifier.py`)

- **IMAP:** `imap.gmail.com`, read-only `BODY.PEEK[]` (nothing is marked read). Folder `GMAIL_FOLDER`, default `[Gmail]/All Mail`, falling back to INBOX. Searches since the oldest relevant payment, FROM any provider domain.
- **Provider domains:**
  - Cash App: `square.com`, `cash.app`, `squareup.com`
  - Venmo: `venmo.com`
  - PayPal: `paypal.com`
  - Zelle: `wellsfargo.com`

  Subdomains are OK.
- **Authenticity:** only the **top-most** `Authentication-Results` header with authserv-id `mx.google.com` is used. It must show `dmarc=pass header.from=<from domain>`, or `dkim=pass header.i/d=` within the provider's domain. Attacker-added headers below Gmail's are ignored.
- **Incoming only:** each provider has "received" wording (`INCOMING_PATTERNS`), so an outgoing receipt, such as a refund with a code in the note, never credits.
- **Code match:** subject plus body text (HTML is converted to text), **with URLs stripped**, uppercased and non-alphanumerics removed, then a substring search for the normalized code. Codes look like `ZR-XXXXXX` and use an alphabet with no I, O, 0 or 1.
- **Amount:** first `$` amount in the subject; else the first `$` after "amount / received / paid you / sent you / were sent / you've got"; else the first `$` in the body.
- **Real formats observed** (sanitized fixtures in `tests/fixtures/`):
  - **Cash App** (`cash@square.com`, moving to `noreply@notifications.cash.app`): subject `Payment received`. Plain text: `You were sent $87.48 by <name>`. The HTML has `For <note>` and `+$87.48`.
  - **Venmo** (`venmo@venmo.com`): subject `<Name> paid you $7.00`. The plain text part is empty. The note is in HTML `<p class="transaction-note">`.
  - **Wells Fargo Zelle** (`alerts@notify.wellsfargo.com`; DMARC `header.from=wellsfargo.com`, DKIM `notify.wellsfargo.com`): subject `You received money with Zelle`. HTML only: `<NAME> sent you $18.00`, `Memo: <note>`.
  - **Capital One Zelle** (`capitalone@notification.capitalone.com`, DMARC `notification.capitalone.com`): see §9a+9b.
  - **PayPal** (`service@paypal.com`, DMARC `paypal.com`, HTML only): subject `<Name> sent you $45.00 USD` (non-breaking space before USD); body `Hello, <owner> <Name> sent you $45.00 USD Amount $45.00 USD Transaction date … Transaction ID …`. The eCheck variant has subject `You've got money` and says "This was sent as an eCheck" (review only). **Where the note appears is still unconfirmed** (no sample with a note yet); the code is searched in the whole email. The owner will send a sample with a code.
- All samples were delivered to the owner's Gmail, which is the inbox to use for `GMAIL_ADDRESS`. The Wells Fargo alerts land there too.

---

## 5. `/prinpayments` (`commands/prinpayments.py`)

- A public message with persistent buttons: Zelle, Venmo, PayPal, CashApp, Crypto. Each shows an ephemeral embed plus a "Get Copyable Info" button.
- **Info** carried over from the owner's other bot (`views.py`):

  | Method | Account | Note |
  |---|---|---|
  | Zelle | see `PRIN_METHODS` in `commands/prinpayments.py` | Recipient name note |
  | Venmo | see `PRIN_METHODS` | Friends & Family, single emoji note only; account last-4 note |
  | PayPal | see `PRIN_METHODS` | Friends & Family, no notes |
  | CashApp | see `PRIN_METHODS` | Must be from balance, single emoji note only |
  | Crypto | ETH, LTC, SOL, BTC, USDT, USDC | Message me for wallet addresses |

- **Differences from the original `views.py`:**
  - Copyable info is **ephemeral**; the original posted it publicly.
  - **No** per-method enable/disable toggles; the original used a separate `db` module.
- **Custom emojis** (`utils/shop_utils.py::PAYMENT_EMOJIS`). They're also used on shop top-up buttons, lists and titles; Stripe uses `card`.
  ```
  zelle   <:zelle:1576511919714476053>
  cashapp <:cashapp:1576511918498250784>
  paypal  <:paypal:1576511917269323927>
  crypto  <:crypto:1576511915885076571>
  venmo   <:venmo:1576511914081788085>
  card    <:card:1576512154725785741>
  ```
  ⚠️ These must be usable by this bot: uploaded as application emojis, or in a server the bot is in. Otherwise Discord rejects any message containing those buttons, which would break the shop's payment screens. Running `/prinpayments` once after deploying is a quick check.
- ⚠️ **Handle mismatch to confirm with the owner:** the shop's Zelle and PayPal handles (`/shopadmin` → Payment methods) differ from the ones `/prinpayments` uses (`REQUEST_HANDLES` in `commands/prinpayments.py`). The shop handles can be changed in `/shopadmin` → Payment methods.

---

## 6. Configuration (Railway → service → Variables)

| Variable | Required | Notes |
|---|---|---|
| `DATA_PATH` | **Yes** | Must be the Railway Volume mount path, or wallets reset on every redeploy |
| `OTP_API_KEY` | **Yes** | oh-my-otp key. Never commit it |
| `OTP_API_BASE` | No | Default `https://dev.oh-my-otp.com` |
| `SHOP_CHANNEL_ID` | **Yes** | Channel for the permanent dashboard message (bot needs View/Send/Embed Links/Read History) |
| `GMAIL_ADDRESS` | **Yes** | Inbox receiving Cash App / Venmo / PayPal / Wells Fargo emails |
| `GMAIL_APP_PASSWORD` | **Yes** | Google App password (requires 2-Step Verification) |
| `GMAIL_FOLDER` | No | Default `[Gmail]/All Mail` |
| `STRIPE_SECRET_KEY` | For card | Restricted key with **Checkout Sessions: Write**. No webhook needed |
| `SHOP_LOG_CHANNEL_ID` | No | Staff activity log channel |
| `SHOP_ADMIN_IDS` | No | Extra admin user IDs, comma-separated |
| `PAYMENT_RECIPIENTS` | No | Extra addresses payment emails may be sent to (besides `GMAIL_ADDRESS`), comma-separated. Only needed if a provider emails a different address that forwards into this inbox |

Pre-existing variables (`DISCORD_TOKEN`, `GUILD_ID`, `OWNER_ID`, `TRACKING_ENABLED`, USPS keys, etc.) are unchanged. `requirements.txt` adds `dkimpy` and `dnspython` (local DKIM verification); IMAP is in the standard library and Stripe/oh-my-otp use `aiohttp`.

---

## 7. oh-my-otp API notes

Full doc was provided by the owner. Relevant parts:

- **Base URL and auth:** `https://dev.oh-my-otp.com`, header `x-api-key`.
- **`POST /balance`** → `{"balance": float}`.
- **`POST /stock` `{"service":"cvs"}`** → the documented shape is `{"stock": {"4": 12, ...}}`, but **the real response nests the counts under the service name: `{"status":"success","stock":{"cvs":{"4":89,...}},"service":"cvs"}`** (that caused the crash; verified live Nov 29 2026).
- **`POST /purchase` `{"service":"cvs","offer":N,"qty":Q}`:**
  - Q is at most 20.
  - Optional `Idempotency-Key` (8–128 characters); retrying with the same key returns the first result without charging again.
  - CVS success: `accounts: [{deal, expiration, barcode_url, extraCareNumber}]`, plus `cost`, `price_each`, `balance`, `track_id`.
  - Errors: 402 not enough balance, 409 not enough stock, 429 rate limit/temp hold, 400 invalid.
- Offers are 4, 5, 7, 8, 11 and 12. $4 and $5 are "free, shared 2/day (resets midnight EST)" per the owner's instructions.
- The doc also lists other services (chevron, burgerking, cvsgen, SMS/OTP endpoints). **Only CVS is in scope for now.** The shop's settings and service structure are generic, so new stock-type services can be added to `DEFAULT_SETTINGS["services"]`.

---

## 8. Bug fixed after the first deploy attempt

`/shopadmin` crashed with `TypeError: int() argument must be ... not 'dict'` because `/stock` returns objects per offer. `utils/otp_client.py` now has `parse_stock`, `parse_count` and `parse_money_value`. They accept:
- plain numbers and numeric strings
- objects with a `stock`/`in_stock`/`count`/… field (keys normalized, so "In stock" works)
- lists of rows
- `cvs4` / `$4 off` keys
- responses nested under `"cvs"`

Unknown shapes raise `OTPError("unexpected stock format …<raw response>")`, shown in `/shopadmin` and `/stock`. **Still unverified against the live API.** After deploying, run `/stock`; if it shows "Stock check failed", the raw response is in that message, so adjust the parser to match.

---

## 8b. Security hardening (Nov 29 2026)

- **Critical fix: auto-credit now uses strict per-provider rules** (`payment_verifier.STRICT_RULES` / `strict_amount`). Before, the "incoming" wording and the amount could come from the payer's *note*, so a Venmo/Cash App/Zelle **payment request** or a **PayPal invoice** sent to the owner with the code in the note (e.g. "paid you ZR-XXXXXX") auto-credited the wallet with no money paid. Now auto-credit needs: an exact sender (`venmo@venmo.com`, `cash@square.com`/`*.notifications.cash.app`, `*.wellsfargo.com`), the provider's exact "money received" subject, the amount in a provider-written spot, and **every** `$` amount in the email agreeing. Anything else that has a code goes to owner review (`outcome = "unverified"`).
- PayPal auto-credits only the `<Name> sent you $X USD` format from `service@paypal.com` (added Nov 29 2026 from 3 real samples). "You've got money" eCheck emails, and anything mentioning an eCheck, go to review.
- Card: Cancel checks Stripe first (no more "paid, then cancelled, never credited"). Cancelled or expired card requests are re-checked with Stripe for 24h.
- `finish_order` can't refund more than was paid (if staff ran `/refund` during processing).
- Purchases are blocked if the price changed between the confirm screen and the click.
- Card top-ups have a **$5 minimum** (`card_min_cents`, editable in `/shopadmin` → Limits).
- Top-up requests are limited per user per hour (`topup_requests_per_hour`, default 5; admins exempt; edit through settings JSON).
- `/shopadmin` and `/stock` catch any stock/balance parsing exception and show it, so they can't crash.
- **Recipient binding (replay protection, Nov 29 2026):** a genuine provider receipt for money the customer sent to *their own* second account could be re-sent to the owner's Gmail with DKIM still passing. Auto-credit now also requires the `To:` address to be `GMAIL_ADDRESS` (or `PAYMENT_RECIPIENTS`, comma-separated env; Gmail dots/+tags normalized) **and** the provider's DKIM signature `h=` to cover `To`. **DKIM is verified locally** with `dkimpy` (+`dnspython` for the key lookup; `payment_verifier.verify_provider_dkim`; only for emails Gmail already authenticated, at most 3 provider-domain signatures, 5s DNS timeout), and `h=` is read from the provider-domain signature that actually verifies, so forged extra DKIM-Signature headers count for nothing. Gmail's `Authentication-Results` is parsed RFC 8601-style (comments stripped, `;` and spaces split only outside quoted strings, domains must be plain domain characters) for the `authentic` flag. Tests sign emails with a throwaway RSA key generated per run (needs `openssl`) and serve it via `payment_verifier.DKIM_DNSFUNC`; fixtures' DKIM headers are placeholders that the test loader replaces. There must be **exactly one** `To:` header (DKIM signs only the bottom-most), and **every** address in it must be ours. All real samples from every provider sign `To` and are addressed to `GMAIL_ADDRESS` (verified). Otherwise the email goes to review with a ⚠️ "not addressed to your account" reason (`outcome = "wrong_recipient"`).
- Venmo/PayPal subject name prefixes are limited to letters, spaces and `. ' -`; PayPal also needs the body "sent you $X USD … Transaction ID" block; the eCheck check ignores spacing.
- Regression tests: `tests/test_shop.py::TestWalletExploits`, `TestReplayProtection`, `TestPayPal`.

## 9. Backburner (requested, NOT implemented)

### 9a + 9b. `/prinpayments amount:` (DONE, Nov 29 2026)
- `/prinpayments amount:25 customer:@user note:...` (staff only; no maximum, $1 minimum) posts a public request message pinging the customer, with restart-safe buttons `prinreq:<rid>:<method|cancel>`.
- Only the customer can pick a method. They get a `ZR-XXXXXX` code (note = code only) and press "I've paid"; Card gives a Stripe link (fee on top, $5 minimum). Crypto just shows the info (manual).
- Stored as `payments.kind = 'direct'` (wallet top-ups are `'wallet'`), with `handle` (the /prinpayments account) and `request_id`. `pay_requests` table holds the request. Migration adds the columns to existing DBs.
- Verified by the same email/Stripe checker. Completion **never credits a wallet**: it marks the request paid, edits the public message to "Paid", and DMs the customer and owner. Review buttons read "Mark paid" / "Received a different amount".
- Switching method retires the unused code; a payment already in "checking"/"review" is shown instead of a new code; max 10 codes per request. Staff can "Cancel request".
- `/prinpayments` works in servers, the bot's DMs, and (as a user-installed app) any DM or group DM. In user-to-user DMs the bot can't edit the request message later, so it doesn't flip to "Paid" automatically: the customer and owner still get bot DMs, and the next click on any of its buttons refreshes it to its final state.
- Direct payments don't block shop top-ups and are excluded from top-up stats (shown separately as "/prinpayments").
- **Zelle for /prinpayments goes to Capital One** (same inbox as `GMAIL_ADDRESS`); alerts come from `capitalone@notification.capitalone.com`, subject `Good news: Someone sent you money with Zelle`, body `<NAME> has just sent you money with Zelle in the amount of $X.` then `Here's the message from <NAME>: <memo>`. Strict rule added; sanitized fixture `tests/fixtures/zelle_capital_one_received_code.eml`.

### 9c. Other offered or open items (not requested yet)
- Per-method enable/disable toggles for `/prinpayments` (their old bot had them), e.g. in `/shopadmin`.
- Possibly switch `/prinpayments` "Get Copyable Info" back to public if the owner prefers the old behaviour.
- More services beyond CVS ("for now, just CVS").
- A PayPal sample **with a code in the note**, to confirm where the note appears (rules are in place; see §4).

---

## 10. Go-live checklist (owner actions)
1. Set the Railway variables in §6 (especially `DATA_PATH` on the volume).
2. Create the Gmail app password; create the Stripe restricted key.
3. Make sure the custom emojis are usable by this bot (§5).
4. Merge PR #4 (assuming Railway deploys from `main`; otherwise point Railway at the branch).
5. In Discord: run `/stock` (check the stock format, §8), `/shopadmin` (Gmail ✅, Stripe ✅, balance shown), and `/prinpayments` (emojis render). Check prices and handles.
6. Live tests:
   - a $1 top-up with each method (**especially PayPal**)
   - one wrong-amount payment, to see the review DM
   - one $4 coupon purchase, to confirm DM delivery

---

## 11. Conventions and gotchas for future changes
- **Commits** end with the attribution trailers used throughout this branch (`Co-Authored-By: …`, `Claude-Session: …`). Don't put model identifiers anywhere else in commits or PRs.
- **Railway's Python version is unknown, so stay compatible with 3.11:**
  - No backslashes inside f-string expressions; use constants (see `ON`/`OFF` in `shop_admin.py`).
  - Slash-command parameter annotations must use `Optional[...]`, not `X | None`, because discord.py evaluates them at runtime.
- **SQLite `executescript`** commits implicitly; don't wrap it in `ShopDB._tx()`.
- **Dynamic buttons:** discord.py dispatches `DynamicItem`s by template only, even when they sit inside a stored view, so there's no double dispatch.
- **Never commit** secrets, the old API key, or unsanitized emails. The `tests/fixtures` emails had names, addresses, account digits, transaction IDs and URLs replaced.
- **Simulation harness:** a mocked-interaction script that clicks through every shop and admin screen was used during development but **isn't in the repo** (it lived in a temporary scratchpad). Recreating it is worthwhile before larger UI changes. The pattern was: build fake `Interaction` objects whose `response` and `followup` methods record calls and validate embed and component limits, then call the views' callbacks directly.
