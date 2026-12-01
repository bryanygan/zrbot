# ZR Bot

A Discord bot created for ZRServer for vouch tracking, USPS package tracking, QC image fetching, a wallet-based shop (CVS coupons via oh-my-otp), and payment management.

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

### Shop (wallet top-ups + CVS coupons)

- Permanent dashboard message in `SHOP_CHANNEL_ID` with live prices and stock, plus **Shop**, **Top Up** and **Wallet** buttons
- Customers top up a wallet with Cash App, Venmo, Zelle, PayPal F&F, or card (Stripe Checkout, fee added on top)
- Each top up gets a unique code (e.g. `ZR-K7Q3PM`) for the payment note. The bot watches Gmail every 30s and credits the wallet automatically when an authenticated payment email with that code and the exact amount arrives
- Gmail sender authentication (DKIM/DMARC as verified by Gmail) blocks forged "you got paid" emails; each email can only credit once
- If a payment can't be verified within the timeout, the amount is wrong, or it arrives late, the owner gets a DM with **Approve**, **Credit different amount** and **Deny** buttons
- If a customer didn't have enough funds for an order, the top-up confirmation DM has a **Complete my order** button
- Purchases check stock and your oh-my-otp balance before charging; failed or partial supplier orders are refunded to the wallet automatically. Coupons (barcode, expiry, ExtraCare #) are delivered by DM
- `/shopadmin` dashboard: prices and costs (with a "markup × cost" tool), enable/disable services and offers, edit payment handles, top-up limits, card fee, timeouts, open/close the shop, pending payments, stats and profit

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

Shop admins are `OWNER_ID` plus anyone in `SHOP_ADMIN_IDS`. Wallets, orders and settings are stored in `shop.db` (SQLite) inside `DATA_PATH`.

#### Free food orders (Woolix)

With `WOOLIX_API_KEY` set, the shop can sell free welcome-reward orders from the [Woolix Order API](https://woolixdoc.com): **Taco, Dutch Bros, Insomnia Cookies, Bojangles, Ellianos, Panda Express and Burger King**. The customer picks the service, enters a ZIP, then picks a store, an item and (where offered) a pickup time. The wallet is charged, the order is placed, and the receipt (pickup number, ready time, store) arrives by DM.

- All start **disabled**. The five free services are priced at $1.00 (Dutch Bros $1.10) with a 46 cent cost, which is 2 credits at $185 per 800. Turn them on in `/shopadmin` and edit price or cost there if your rate changes.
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
- Optional `WOOLIX_OWNER_ID`: the `owner_id` Woolix bills real orders to. Leave it unset unless the dry run or a first real order shows it's needed.

### Payment Methods

- Displays available payment options with interactive buttons
- Supports multiple Zelle and PayPal accounts
- Copyable payment info via button interaction

**Commands:**

| Command | Description | Permission |
|---------|-------------|------------|
| `/payments` | Display payment method buttons | Everyone |
| `/prinpayments` | Display Prin's payment buttons (Zelle, Venmo, PayPal, CashApp, Crypto) with copyable info | Everyone |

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

# Shop: Woolix API key for the free food services (Taco, Dutch Bros, Insomnia, Bojangles, Ellianos)
WOOLIX_API_KEY=your_woolix_key
# WOOLIX_OWNER_ID=   (optional) WOOLIX_API_BASE=https://woolix.net

# Shop: channel for the permanent shop message, and an optional log channel
SHOP_CHANNEL_ID=123456789012345678
SHOP_LOG_CHANNEL_ID=123456789012345678

# Shop: Gmail that receives Cash App / Venmo / PayPal / Wells Fargo Zelle emails
GMAIL_ADDRESS=you@gmail.com
GMAIL_APP_PASSWORD=abcdabcdabcdabcd

# Shop: Stripe secret key for card top ups (card is hidden if unset)
STRIPE_SECRET_KEY=sk_live_...

# Shop: optional extra admins (comma-separated Discord user IDs)
SHOP_ADMIN_IDS=

```

### Installation

```bash
pip install -r requirements.txt
python bot.py
```

### Deployment

A `Procfile` is included for deploying to platforms like Railway or Heroku.

For persistent data on Railway, create a Volume and set `DATA_PATH` to the mount path.

## Project Structure

```
zrbot/
├── bot.py                    # Main bot entry point
├── config.py                 # Configuration and environment variables
├── requirements.txt          # Python dependencies
├── Procfile                  # Deployment process file
├── commands/
│   ├── address.py            # Address-to-CSV context menu command
│   ├── prinpayments.py       # /prinpayments payment buttons
│   ├── shop.py               # Shop dashboard, top ups, payment checks, purchases
│   ├── shop_admin.py         # /shopadmin and wallet/order/stock admin commands
│   ├── woolix_shop.py        # Woolix free-food flow (ZIP, store, item, pickup time) + /woolixcheck
│   ├── tracking.py           # /track, /bulktrack, /untrack, /trackinglist, etc.
│   └── yupoo.py              # /qc — Yupoo QC image fetching
├── utils/
│   ├── address_parser.py     # Address parsing and USPS validation
│   ├── otp_client.py         # oh-my-otp API client
│   ├── card_pool.py          # Encrypted single-use card pool for Panda / Burger King
│   ├── payment_verifier.py   # Gmail IMAP payment email matching
│   ├── shop_db.py            # SQLite wallets, ledger, payments, orders, settings
│   ├── shop_utils.py         # Money formatting, card fees, payment links
│   ├── stripe_client.py      # Stripe Checkout client
│   ├── woolix_client.py      # Woolix Order API client
│   ├── tracking_monitor.py   # USPS polling, embeds, and notifications
│   └── yupoo.py              # Yupoo album scraper and image downloader
├── tests/
│   ├── test_shop.py          # Shop wallet, email matching and purchase tests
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
