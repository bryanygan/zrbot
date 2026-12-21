# ZR Bot

A Discord bot created for ZRServer for vouch tracking, USPS package tracking, QC image fetching, a wallet-based shop (CVS coupons and Chevron accounts via oh-my-otp, food and restaurant pickup orders via Woolix, Wingstop / Raising Cane's / Black Rock Coffee via Nova Labs), and payment requests with automatic payment checking.

## Features

### Vouch Counter

- Automatically counts vouches when users post images in a designated channel
- Sends notifications to a configured channel when a user receives a new vouch
- Backfill support to count vouches from existing messages

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/checkvouches [user]` | Check your vouch count (or another user's) | Everyone (others require Manage Guild) |
| `/setvouches <user> <count>` | Override a user's vouch count | Administrator |
| `/clearvouches [user]` | Clear vouches for a user or all users | Administrator |
| `/leaderboard [limit]` | Show top vouch earners | Everyone |
| `/backfill` | Recount vouches from message history | Manage Guild |

### USPS Package Tracking (optional — gated by `TRACKING_ENABLED`)

- Real-time package tracking via the USPS API
- Live-updating embeds that automatically edit with the latest status on each poll cycle
- Rich embeds with progress bar, tracking history, route, current location, and ETA countdown
- Package labels/nicknames shown in embeds (e.g., "Jordan 4s for @user")
- Smart input parsing: accepts `Name : TrackingNumber` format for automatic labeling
- DM support: static embeds in user-to-user DMs with opt-in live updates via bot DM
- "Confirm Received" button on delivered packages prompting customers to leave a vouch
- "Get Live Updates" / "Stop Live Updates" buttons for customer-controlled DM tracking
- Automatic DM notifications to owner for deliveries, alerts, and status changes
- 3-tier priority polling: high (10 min), normal (30 min), low (60 min)
- Activity logging to a Discord channel (new tracks, deliveries, status changes, errors)
- Shipping statistics with historical delivery data
- Auto-removal of delivered/returned packages after notification
- Periodic backups of tracking data (every 6 hours, keeps last 10)
- Graceful shutdown with state save

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/track <tracking_number> [user] [label]` | Start tracking a package (supports `Name : TN` format) | Authorized users |
| `/bulktrack <tracking_numbers> [user]` | Track multiple packages at once (comma, space, or `Name : TN` format) | Authorized users |
| `/untrack <tracking_number>` | Stop tracking a package | Authorized users |
| `/trackinglist` | Show all tracked packages (paginated, 8 per page) | Authorized users |
| `/trackinfo <tracking_number>` | Get current tracking details for any tracking number | Authorized users |
| `/trackrefresh [tracking_number] [user]` | Force refresh all, one, or a user's packages | Authorized users |
| `/stats` | Show shipping statistics (active, delivered, avg delivery time) | Authorized users |

### Yupoo QC Images

- Fetch QC (quality check) pictures from any Yupoo album and send them as Discord messages
- Supports multiple vendors (rmqc, tmf001, tmf002, zengshuaige, and any other Yupoo store)
- Images are sent as standalone bot messages — the Yupoo URL stays hidden from other users
- Smart image distribution across messages using Discord's mosaic layout (7 or 10 images per first message for a hero image + grid)
- Remaining images split evenly across follow-up messages (no more 10+10+1 splits)
- Rate-limited downloads (1s between requests) to avoid Yupoo throttling
- Handles Discord limits: max 10 files per message, 25MB per file
- Configurable max image cap (default 50)

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/qc <url> [max_images]` | Fetch QC images from a Yupoo album URL | Authorized users |

### Address Parsing

- Right-click a message containing an address to generate a shipping CSV
- Addresses are validated and standardized via the USPS Address API
- Modal prompt for package weight input
- Outputs a formatted CSV line with from/to addresses and weight

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `Convert Address to CSV` (context menu) | Parse a message's address into a shipping CSV | Authorized users |

### Shop (wallet top-ups, CVS coupons, Chevron accounts, food and pickup orders)

- Permanent dashboard message in `SHOP_CHANNEL_ID` with live prices and stock, plus **Shop**, **Top Up** and **Wallet** buttons. It refreshes every 3 minutes and whenever settings change. Sold-out offers are hidden, and food services are grouped into one **Food & drinks · store pickup** section. The "How it works" steps adapt to what's on sale (coupons, food pickup, or both).
- Customers top up a wallet with Cash App, Venmo, Zelle, PayPal F&F, or card (Stripe Checkout, fee added on top, **$5 minimum** by default)
- Each top up gets a unique code (e.g. `ZR-K7Q3PM`) for the payment note. The bot watches Gmail every 30s and credits the wallet automatically when an authenticated payment email with that code and the exact amount arrives
- If a payment can't be verified within the timeout, the amount is wrong, or it arrives late, the owner gets a DM with **Approve**, **Credit different amount** and **Deny** buttons
- If a customer didn't have enough funds for an order, the top-up confirmation DM has a **Complete my order** button
- Purchases check stock and your oh-my-otp balance before charging; failed or partial supplier orders are refunded to the wallet automatically. Coupons (barcode, expiry, ExtraCare #) are delivered by DM
- **Chevron** (oh-my-otp): a Chevron Texaco Rewards account with a welcome offer (phone, email, password, offer and expiry, plus a station-finder link), delivered by DM. Sold as one item with live stock. Starts **disabled** at $3.00 against a $1.50 cost (bulk orders cost the supplier less; the real cost is recorded per order).
- Customers can open at most 5 top-up requests per hour (configurable)
- `/shopadmin` dashboard: prices and costs (with a "markup × cost" tool), services, payment handles, top-up limits (including the card minimum), card fee, timeouts, open/close the shop, pending payments, stats and profit (including `/prinpayments` totals)
  - **Services**: one menu turns services on/off, a second opens a per-service screen to toggle that service and its individual offers. ⚠️ marks a service that is on but hidden because it's missing its Woolix key or card.

#### Payment email security

Only real payment notifications can credit money. An email must pass every check, or it goes to the owner for manual review instead of auto-crediting:

- **Sender authentication**: Gmail's own `Authentication-Results` (authserv-id `mx.google.com`) must show a DKIM pass aligned with the provider's domain, or DMARC pass. The header is parsed strictly (comments and quoted strings can't inject a fake `dkim=pass`).
- **Strict per-provider rules**: sender address, subject format and amount location must match a known notification type:
  - Cash App: `cash@square.com`
  - Venmo: `venmo@venmo.com`
  - Zelle: Wells Fargo, and Capital One (`capitalone@notification.capitalone.com`)
  - PayPal: `service@paypal.com` "<Name> sent you $X USD" emails, which must include a Transaction ID. PayPal **eChecks** always go to review (they can still bounce).
  - The sender-name part of the subject may only contain letters, spaces and `. ' -`, and every dollar amount in the email must agree. Requests, invoices and "you sent" emails never credit.
- **Recipient binding**: the email must have exactly one `To` header, every address in it must be `GMAIL_ADDRESS` or one of `PAYMENT_RECIPIENTS` (Gmail dots and `+tags` normalized), and `To` must be covered by a provider DKIM signature that the bot re-verifies itself (dkimpy, at most 3 signatures, 5s DNS timeout). This stops a payment to someone else being forwarded in to credit a wallet.
- **Replay protection**: each email can credit once, and only the payment whose code is in the note.

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/wallet` | Show your balance, activity, and resend past orders | Everyone |
| `/shopadmin` | Shop admin dashboard | Shop admins |
| `/balance <user>` | Customer balance, ledger and recent top ups | Shop admins |
| `/setbalance <user> <amount> [note] [notify]` | Set a wallet balance | Shop admins |
| `/addbalance <user> <amount> [note] [notify]` | Add to / subtract from a wallet (`-2.50` subtracts) | Shop admins |
| `/refund <order_id> [amount] [note]` | Refund an order to the customer's wallet | Shop admins |
| `/orders <user> [order_id]` | List orders, or show one order's coupons with a resend button | Shop admins |
| `/stock` | Live oh-my-otp stock, prices, margins and balance | Shop admins |
| `/payment <code>` | Look up a top up by code and approve / deny it | Shop admins |
| `/shopchannels setup <category_id>` / `refresh` / `remove` | One channel with its own buttons per service | Shop admins |

Shop admins are `OWNER_ID` plus anyone in `SHOP_ADMIN_IDS`. Wallets, orders and settings are stored in `shop.db` (SQLite) inside `DATA_PATH`.

#### Free food orders (Woolix)

With `WOOLIX_API_KEY` set, the shop can sell free welcome-reward orders from the [Woolix Order API](https://woolixdoc.com): **Taco Bell, Dutch Bros, Insomnia Cookies, Bojangles, Ellianos, KFC, Panda Express, Burger King, Whataburger, 7 Brew, Pizza Hut, Nothing Bundt Cakes and Chick-fil-A**. The customer picks the service, enters a ZIP, then picks a store, an item and (where offered) a pickup time. The wallet is charged, the order is placed, and the receipt (pickup number, ready time, store) arrives by DM.

- All start **disabled**; turn them on in `/shopadmin` → Services. The five free services are priced at $1.00 (Dutch Bros $1.10) with a 46 cent cost, which is 2 credits at $185 per 800. Edit price or cost in `/shopadmin` → Pricing if your rate changes.
- **KFC**: 18 rewards items for carry-out, priced in four tiers by their Woolix credit cost: Small item (2 credits, e.g. 5pc Nuggets, a side or a drink) $1.00, Regular item (4 credits, e.g. Pot Pie, 8pc Nuggets, Kids Meal) $1.85, Combo (8 credits, e.g. 3pc Tenders Combo) $3.50, Big combo (12 credits, e.g. Big Box) $5.25. Each tier can be priced or switched off on its own; an item whose reported credit cost doesn't match its documented tier is hidden rather than sold at the wrong price. No card needed. Starts **disabled**.
- The wallet is charged first and refunded automatically if Woolix rejects or fails the order. A real order is never retried, because the API has no idempotency key.
- **Unclear outcomes are held, not refunded.** If Woolix may have placed an order (network error, 5xx, no job id, unknown job, or a job unfinished after an hour) the customer stays charged and you get a DM with the order, job id and last known state. Check Woolix, then `/refund order_id:<n>` if it didn't go through, or send them the details yourself if it did. Clear rejections (bad request, no credits, rate limit) are still refunded automatically.
- A reconciler runs every 30 seconds with the payment checker: it delivers or refunds finished jobs, so orders that outlive the bot or a restart are always settled or handed to you.
- Supplier text is untrusted: redirects are never followed (a redirect would resend the card), the API base must be `https://`, card-shaped digits and CVVs are redacted from anything the API returns, and receipts are reduced to known/harmless fields before being stored or shown.
- oh-my-otp (CVS) orders interrupted by a restart are replayed on startup with their original idempotency keys, so already-bought chunks aren't charged twice. Ones older than an hour are held for you instead.
- `/woolixcheck <service> <zip>` (admins) walks the whole flow as a free dry run: no food, no credits. Run it for each service after deploying.
- **Panda Express and Burger King** are birthday gifts and need a payment card on every real order. Customers never enter card details; you supply a **pool of single-use cards** and each order takes the next one.
  - Set `CARD_POOL_KEY` in Railway (generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and keep a backup: cards are stored encrypted and unreadable without it).
  - `/cardpool add file:<cards.txt>` (admins) uploads cards, one per line as `number,MM/YY,CVV,ZIP`, e.g. `5187123456789324,11/31,123,19104`. Bad, expired and duplicate lines are reported by line number without echoing card data. Cards are skipped if already in the pool, even if used.
  - `/cardpool status` shows counts and the last 4 digits only. `/cardpool restore <last4>` puts a burned card back. `/cardpool clear` deletes unused cards.
  - A card is **used** once Woolix accepts the order, **released** if Woolix rejects the request outright (bad key, no credits, rate limit), and **burned** if the job later fails or the outcome is unclear (it may have been declined; check it, then restore it). You're warned when 3 or fewer remain; with none left the services hide and orders are refunded.
  - Fallback: if the pool is empty, a single card in `WOOLIX_CARD_NUMBER`/`_MONTH`/`_YEAR`/`_CVV`/`_ZIP` is used for every order. Prefer a virtual card with a spend limit.
  - The card is only sent with real orders (never dry runs), never logged, and the full number is only decrypted at the moment an order is placed. Discord keeps uploaded attachments, so delete the file from your device afterwards.
  - Panda: the customer picks a gift and a side (only sides $2.50 or less); the side is charged to your card (about $2.94 total), so it sells at $5.99 against a $3.40 cost. The receipt includes the pool account email and password.
  - Burger King: burgers and sandwiches are 6 credits ($2.75 sell, $1.39 cost), soft serve is 4 credits ($1.85 sell, $0.93 cost). The order total is $0.00; the card is only required by the supplier.
- **Whataburger** (free sandwich, 2 credits, $1.00), **7 Brew** (free Large drink, any flavor, 2 credits, $1.00), **Pizza Hut** (1-topping Personal Pan Pizza, 4 credits, $1.85), **Nothing Bundt Cakes** (Bundtlet, ready at the bakery's next pickup window, 4 credits, $1.85). No card needed. Start **disabled**.
- **Chick-fil-A**: today's catalog (it changes daily), priced in two tiers by Woolix's credit cost: Item (up to 4 credits) $1.85, Meal (5–8 credits) $3.50; pricier items are hidden. The receipt DM has the pickup QR code and an **I'm here** button the customer presses on arrival so the kitchen starts the order. 7 Brew receipts include a QR code too.
- Every Woolix order records its real cost from the credits Woolix reports it used.
- Optional `WOOLIX_OWNER_ID`: the `owner_id` Woolix bills real orders to. Leave it unset unless the dry run or a first real order shows it's needed.

#### Restaurant pickup (Woolix Food Pickup)

**Five Guys, Carl's Jr., Hardee's, Smoothie King, Red Robin** and **Cold Stone** go through Woolix by default (about 15% cheaper than Nova, and a $60 limit instead of $40). Start **disabled**.

**Switching suppliers.** These six and **Wingstop** are sold by both Woolix and Nova. `/shopadmin` → Services → **🔀 Suppliers** lists which supplier each one uses (Wingstop starts on Nova) and moves one to the other with a single pick. The on/off switch and percent price carry over, the service channel updates right away, and the switch is logged. Every order records the supplier that placed it, so orders already in progress are finished, and old receipts shown, by the right supplier. A customer who was mid-order when you switched is told to press **Order** again and isn't charged. A switch is refused if the other supplier's API key isn't set.

- The customer presses **Order** and gets a link to Woolix's order page for that restaurant, picks a store and items, presses **Get Cart Code**, and pastes the 6-character code in Discord with the pickup name (and optionally a pickup time like `5:30 PM`; a time-zone word such as "9 pm central" is dropped, since Woolix wants the store's local time). The bot gets a free quote and shows the review; **nothing is charged until Confirm**. The receipt (order number, ready time, confirmation page) arrives by DM.
- **Delivery** (Five Guys, Carl's Jr., Hardee's, Smoothie King, Red Robin; not Cold Stone or Wingstop): after the quote, the customer can press **Deliver it instead** and enter a street address, apt/suite, city, state + ZIP and a 10-digit phone for the driver. The bot re-quotes for delivery: the store's delivery fee (about $8.50) and an optional driver tip ($0/$2/$3/$5) are added to the total, so the price follows. The store's delivery minimum (often $15 before tax) and range are checked before anything is charged, and **Pick it up instead** switches back. The cart is always built as **Pickup** on the order page; Woolix's own Delivery mode on that page currently rejects addresses, so a cart built that way just asks for the address in Discord. Phone numbers are redacted from logs and order timelines; the address is kept for support and shown on the receipt. Woolix bills credits on the food subtotal only, so delivery doesn't change the cost, but if it ever bills more than the quote you get a DM.
- **Pricing**: the customer pays a percent of the store's total including tax (default **40%**, minimum $2.00). Woolix bills `max(2, round(subtotal × 0.80))` credits, about 18.5% of the subtotal; the bot never charges less than that, and records the real cost from the credits used. Change it in `/shopadmin` → Pricing.
- **Order page links**: Woolix allows 10 new links an hour per key, each lasting an hour and holding 10 cart codes, so the bot shares one link per restaurant and makes a new one when it's nearly used up or about to expire. If the limit is hit, customers are asked to try again later and you get a DM.
- Woolix cart codes and Nova cart codes are different and not interchangeable.
- There's no free dry run for Food Pickup (`/woolixcheck` only checks stores); place one small real order to test. A placement that fails clearly is refunded; an unclear one (network error) is held for you, since the API has no idempotency key.

#### Wingstop, Raising Cane's and Black Rock Coffee (Nova Labs)

With `NOVA_API` set, the shop sells **Wingstop, Raising Cane's** and **Black Rock Coffee** (and any restaurant you move to Nova under **Suppliers**, above) through the [Nova Labs API](https://novalabs.solutions/docs). All start **disabled**; turn them on in `/shopadmin` → Services.

- The customer builds their order on the [Nova pickup cart site](https://pickup-cart-production.up.railway.app/) (store, items, pickup name), presses **Order** in Discord and pastes the cart code. Nova prices it and the bot shows a review (store, items, pickup name, price). **Nothing is charged until they press Confirm.** The receipt (order number, ready time, tracking link) arrives by DM.
- **Pricing.** Restaurants: the customer pays a **percent of the menu total** (default **40%**, minimum charge $2.00); Nova's own fee is 20% of the total, so the default keeps half. Black Rock is one drink per order at a flat price (default **$3.00**; Nova's fee is $1.50). Change both in `/shopadmin` → Pricing. The bot never charges less than Nova's fee for that order.
- Limits from Nova: $40 food subtotal per restaurant order (`over_limit`), 3 orders in progress at once, and a review expires after 5 minutes (the bot cancels it at Nova when the customer walks away).
- **Balance.** Before charging a customer, the bot checks that your Nova balance covers the fee; if not, the customer isn't charged and you get a DM. You're also warned when the balance drops under $5.
- **Safety.** The Nova order id is saved with the charge. If the confirm times out, the bot restarts, or a deploy interrupts it, the reconciler (every 30s) finishes it: a charged review is confirmed, a failure is refunded, and `placement_unknown` / `placement_unconfirmed` (may have gone through) are **held** for you instead of refunded. Check the Nova bot's placed orders, then `/refund` if it didn't go through.
- `NOVA_CART_SITE` overrides the cart site link; `NOVA_API_BASE` the API base URL.

#### Supplier balance message

A message in `SHOP_BALANCE_CHANNEL_ID` always shows your balance at each supplier: **oh-my-otp** and **Nova Labs** in dollars, **Woolix** in credits (with the dollar value at your credit cost), plus a total. It updates a few seconds after any order settles (a burst of orders makes one update) and every `SHOP_BALANCE_REFRESH_SECONDS` (default 5 minutes) to catch orders you place yourself outside the bot. Admins can press **🔄 Refresh** for an instant update. A balance under its warning line (oh-my-otp: the low-balance setting, Nova: $5, Woolix: 40 credits) is flagged, and a supplier that can't be reached keeps its last balance with when it was read. The message is edited in place across restarts; if it's deleted, a new one is posted. Woolix has no balance endpoint, so the bot reads it from a free CVS quote (`submit: false`), which charges and reserves nothing. Suppliers without an API key are left out.

#### Service channels (`/shopchannels`)

Give each service its own channel with its own message and buttons:

- `/shopchannels setup category_id:<id>` creates a read-only channel under that category for every **enabled** oh-my-otp, Nova and pickup-restaurant service (CVS, Chevron, Five Guys, Wingstop, Black Rock…), each with a service message (price, live stock or how to order, payment methods) and **Buy / Order**, **Top Up** and **Wallet** buttons. Options: `include_food:True` adds the free Woolix items (Taco Bell, KFC, Chick-fil-A…), `include_disabled:True` adds services that are off. Run it again after turning on more services: existing channels are reused, new ones added. The bot needs **Manage Channels** and **Manage Permissions** on the category. To copy a category ID, turn on Developer Mode in Discord, then right-click the category → **Copy Category ID**.
- The messages refresh with the main shop message. A service that's turned off (or the shop closing) greys out its button and says it's unavailable.
- The main shop message lists services that have their own channel as links instead of full sections; **Shop** still offers everything.
- `/shopchannels refresh` re-posts or updates every message now; `/shopchannels remove [service]` deletes the channels (asks first).

### Logs and troubleshooting

Every order and payment keeps a **timeline** in the database (kept for a year): what the customer picked, the price shown, the supplier request and answer, IDs, charges, refunds, holds and whether the DM got through. Payment emails record why they matched (or didn't). Admin commands send it as a text file you can read or paste:

- `/shoplog order order_id:12`: the order, its supplier IDs, receipt, cost/profit and every step
- `/shoplog payment code:ZR-AB12CD`: a top up or payment request, including the email match
- `/shoplog user user:@someone`: their wallet, ledger, recent orders/payments and latest steps
- `/shoplog search text:E-1A2B3C`: lines in the log file (customers who hit an error are shown a reference like `E-1A2B3C`)
- `/shoplog file lines:500`: the end of the log file

The log file is written to `$DATA_PATH/logs/zrbot.log` (10 × 5 MB, survives redeploys) as well as Railway's console. Every supplier API call is logged with its status and timing; order-related calls include the request and response. Set `LOG_LEVEL=DEBUG` to also log menu/store responses and order progress steps.

Secrets are redacted before anything is written: the values of every secret environment variable, card numbers (`[CARD]`), Bearer tokens, Stripe keys, card/CVV/password/email fields. Coupon codes aren't written to log lines (only counts); they're on the order itself.

### Payment Methods

- Displays available payment options with interactive buttons
- Supports multiple Zelle and PayPal accounts
- Copyable payment info via button interaction

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/payments` | Display payment method buttons | Everyone |
| `/prinpayments` | Display Prin's payment buttons (Zelle, Venmo, PayPal, CashApp, Crypto) with copyable info | Everyone |
| `/prinpayments amount:<usd> customer:<user> [note]` | Request a specific amount from a customer, checked automatically | Shop admins |

`/prinpayments` works in servers, DMs with the bot, and (with the app added to your account) your own DMs and group DMs.

#### Payment requests (`/prinpayments amount:...`)

- Posts a request for the customer with buttons for **Zelle, Venmo, PayPal, Cash App, Card** and **Crypto**, plus **Cancel** for staff. Minimum $1, no maximum.
- Picking a method gives the customer a unique code to put in the payment note (the note should contain **only** the code) and the exact amount. The bot watches Gmail with the same checks as wallet top-ups and confirms by DM to both of you.
- These payments **never credit a wallet**; they are tracked separately and shown in `/shopadmin` stats.
- Each method shows the handle to pay; Zelle goes to a Capital One account. Card uses Stripe Checkout with the card fee added.
- Wrong amounts or unverifiable emails go to the owner for review with **Mark paid**, **Received a different amount** and **Deny**.
- In a server or bot DM the request message updates itself to ✅ Paid. In user-to-user DMs the bot can't edit the message, so it updates the next time anyone presses one of its buttons (the confirmation DMs still arrive straight away).
- Up to 10 payment attempts per request.

## Setup

### Prerequisites

- Python 3.10+
- A Discord bot token
- USPS API credentials (optional, for tracking/address features)

### Environment Variables

Create a `.env` file in the project root:

```env
DISCORD_TOKEN=your_discord_bot_token
CLIENT_ID=your_bot_client_id
GUILD_ID=your_guild_id
OWNER_ID=your_discord_user_id

TARGET_CHANNEL_ID=channel_for_vouch_images
NOTIFICATION_CHANNEL_ID=channel_for_vouch_notifications

USPS_CONSUMER_KEY=your_usps_consumer_key
USPS_CONSUMER_SECRET=your_usps_consumer_secret

# Optional: enable USPS tracking (disabled by default)
TRACKING_ENABLED=1

# Optional: TrackingMore API fallback for tracking
TRACKINGMORE_API_KEY=your_trackingmore_api_key

# Optional: persistent data directory (e.g., Railway Volume mount)
DATA_PATH=/path/to/persistent/data

# Shop: oh-my-otp API key (required for purchases)
OTP_API_KEY=your_oh_my_otp_key

# Shop: Woolix API key for the food services (free items + Five Guys, Carl's Jr., Hardee's, Smoothie King, Red Robin, Cold Stone)
WOOLIX_API_KEY=your_woolix_key
# WOOLIX_OWNER_ID=   (optional) WOOLIX_API_BASE=https://woolix.net

# Shop: Nova Labs API key for Wingstop, Raising Cane's + Black Rock Coffee (hidden if unset)
NOVA_API=your_nova_key
# NOVA_CART_SITE=https://pickup-cart-production.up.railway.app/   (optional) NOVA_API_BASE=https://api.novalabs.solutions/v1

# Shop: channel for the permanent shop message, and an optional log channel
SHOP_CHANNEL_ID=123456789012345678
SHOP_LOG_CHANNEL_ID=123456789012345678
# Always-on supplier balance message (has a default; set it empty to turn it off) and how often it re-checks
SHOP_BALANCE_CHANNEL_ID=123456789012345678
SHOP_BALANCE_REFRESH_SECONDS=300

# Shop: Gmail that receives Cash App / Venmo / PayPal / Zelle (Wells Fargo, Capital One) emails
GMAIL_ADDRESS=you@gmail.com
GMAIL_APP_PASSWORD=abcdabcdabcdabcd
# Optional: other addresses that receive payments and forward into GMAIL_ADDRESS (comma-separated)
PAYMENT_RECIPIENTS=
# Optional: IMAP folder to watch (default "[Gmail]/All Mail")
GMAIL_FOLDER=

# Shop: Stripe secret key for card top ups (card is hidden if unset)
STRIPE_SECRET_KEY=sk_live_...

# Shop: optional extra admins (comma-separated Discord user IDs)
SHOP_ADMIN_IDS=

# Woolix Panda Express / Burger King cards (see "Free food orders")
CARD_POOL_KEY=
# WOOLIX_CARD_NUMBER= WOOLIX_CARD_MONTH= WOOLIX_CARD_YEAR= WOOLIX_CARD_CVV= WOOLIX_CARD_ZIP=   (optional fallback card)

```

### Installation

```bash
pip install -r requirements.txt
python bot.py
```

### Tests

```bash
pip install pytest
python -m pytest -q tests/ --ignore=tests/test_yupoo_live.py
```

Payment email tests sign their fixtures with a throwaway DKIM key generated per run (needs `openssl`), so no network access is required.

GitHub Actions (`.github/workflows/tests.yml`) runs the same tests on Python 3.13 (production's version) for every pull request and push to `main`. `main` requires the **test** check to pass before a PR can merge.

### Deployment

A `Procfile` is included for deploying to platforms like Railway or Heroku.

For persistent data on Railway, create a Volume and set `DATA_PATH` to the mount path. Railway deploys automatically from `main`.

**Graceful shutdown.** On a deploy Railway sends `SIGTERM` to the old instance, then kills it after `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` (set to `60`). On `SIGTERM` the bot:

1. stops starting anything that moves money: new top ups, purchases, food orders and `/prinpayments` payments get "the bot is updating, back in about a minute" (nobody is charged);
2. waits up to `SHUTDOWN_GRACE_SECONDS` (default `45`) for work already running: a wallet charge plus its supplier purchase, or a payment check. Food orders only count until their Woolix job id is saved, after which the startup reconciler can finish them;
3. stops the payment checker and dashboard loops, closes its connections, and disconnects from Discord.

Anything still cut off is recovered on the next start as before (CVS/Chevron orders replayed with their idempotency keys, Woolix jobs reconciled, payments rechecked). Ephemeral menus a customer had open stop responding after a restart, so they need to press **Shop** again.

## Project Structure

```
zrbot/
├── bot.py                    # Main bot entry point
├── config.py                 # Configuration and environment variables
├── requirements.txt          # Python dependencies
├── Procfile                  # Deployment process file
├── commands/
│   ├── address.py            # Address-to-CSV context menu command
│   ├── prinpayments.py       # /prinpayments payment buttons and amount requests
│   ├── shop.py               # Shop dashboard, top ups, payment checks, purchases
│   ├── shop_admin.py         # /shopadmin and wallet/order/stock admin commands
│   ├── woolix_shop.py        # Woolix free-food flow (ZIP, store, item, pickup time) + /woolixcheck
│   ├── balance_board.py      # Always-on supplier balance message
│   ├── nova_shop.py          # Nova Labs pickup / Black Rock flow (cart code, review, confirm, reconcile)
│   ├── service_channels.py   # /shopchannels: one channel + message + buttons per service
│   ├── tracking.py           # /track, /bulktrack, /untrack, /trackinglist, etc.
│   └── yupoo.py              # /qc — Yupoo QC image fetching
├── utils/
│   ├── address_parser.py     # Address parsing and USPS validation
│   ├── otp_client.py         # oh-my-otp API client
│   ├── lifecycle.py          # SIGTERM-aware runner: drain the shop, then disconnect
│   ├── card_pool.py          # Encrypted single-use card pool for Panda / Burger King
│   ├── payment_verifier.py   # Payment email parsing, sender auth, DKIM recipient binding
│   ├── shop_db.py            # SQLite wallets, ledger, payments, payment requests, orders, settings
│   ├── shop_utils.py         # Money formatting, card fees, payment links
│   ├── stripe_client.py      # Stripe Checkout client
│   ├── woolix_client.py      # Woolix Order API client
│   ├── nova_client.py        # Nova Labs API client
│   ├── tracking_monitor.py   # USPS polling, embeds, and notifications
│   └── yupoo.py              # Yupoo album scraper and image downloader
├── tests/
│   ├── test_shop.py          # Wallet, payment email security, /prinpayments and purchase tests
│   ├── test_woolix.py        # Woolix flow, card pool, admin services screen and dashboard tests
│   ├── test_services_and_shutdown.py  # Chevron, KFC, graceful shutdown and the SIGTERM runner
│   ├── test_nova.py          # Nova orders (charge, refund, hold, reconcile) and service channels
│   ├── test_woolix_food.py   # Woolix Food Pickup (cart codes) and the Dec 2026 free items
│   ├── test_logging.py       # redaction, order/payment timelines, /shoplog
│   ├── fixtures/             # Sanitized real payment emails used by test_shop.py
│   ├── test_yupoo.py         # Unit tests for Yupoo scraper
│   └── test_yupoo_live.py    # Live integration tests against real Yupoo albums
├── assets/                   # Static assets (USPS logos)
└── data/                     # Auto-created runtime data (gitignored)
    ├── vouches.json
    ├── tracking.json
    ├── stats.json
    └── backups/              # Periodic tracking backups
```
