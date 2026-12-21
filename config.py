"""Configuration for the bot — all settings loaded from environment variables."""

import os
from dotenv import load_dotenv

load_dotenv()

# Discord
DISCORD_TOKEN = os.getenv('DISCORD_TOKEN', '')
CLIENT_ID = os.getenv('CLIENT_ID', '')
GUILD_ID = os.getenv('GUILD_ID', '')
OWNER_ID = int(os.getenv('OWNER_ID', '745694160002089130'))
AUTHORIZED_IDS = {OWNER_ID, 1108031578208219326}

# Vouch counter channels
TARGET_CHANNEL_ID = os.getenv('TARGET_CHANNEL_ID', '1108034288986898458')
NOTIFICATION_CHANNEL_ID = os.getenv('NOTIFICATION_CHANNEL_ID', '1377459975089295392')

# Channel where every new message gets a ✅ and ❌ reaction added by the bot
REACTION_CHANNEL_ID = os.getenv('REACTION_CHANNEL_ID', '1119390714686603385')

# USPS API
USPS_CONSUMER_KEY = os.getenv('USPS_CONSUMER_KEY', '')
USPS_CONSUMER_SECRET = os.getenv('USPS_CONSUMER_SECRET', '')

# Feature flag: when False, USPS tracking commands are not registered and the
# tracking monitor is not started. Flip to True (or set TRACKING_ENABLED=1 in
# .env) to bring tracking back online without code changes.
TRACKING_ENABLED = os.getenv('TRACKING_ENABLED', '0') in ('1', 'true', 'True')

# Shipping "From" address (for CSV generation)
SHIP_FROM_NAME = 'ZR Fulfillment'
SHIP_FROM_STREET = '2930 Chestnut St'
SHIP_FROM_STREET2 = ''
SHIP_FROM_CITY = 'Philadelphia'
SHIP_FROM_STATE = 'PA'
SHIP_FROM_ZIP = '19104'

# ---------------------------------------------------------------------------
# Shop (wallet top-ups + oh-my-otp CVS coupons)
# ---------------------------------------------------------------------------

# oh-my-otp API (https://dev.oh-my-otp.com). Required for purchases.
OTP_API_KEY = os.getenv('OTP_API_KEY', '')
OTP_API_BASE = os.getenv('OTP_API_BASE', 'https://dev.oh-my-otp.com')

# Gmail account that receives Cash App / Venmo / PayPal / Zelle notifications.
# GMAIL_APP_PASSWORD is a Google "App password" (requires 2-Step Verification).
GMAIL_ADDRESS = os.getenv('GMAIL_ADDRESS', '')
GMAIL_APP_PASSWORD = os.getenv('GMAIL_APP_PASSWORD', '')
GMAIL_FOLDER = os.getenv('GMAIL_FOLDER', '[Gmail]/All Mail')
# Payment emails only auto-credit when addressed (in the provider-signed To:
# header) to GMAIL_ADDRESS or one of these extra addresses (comma-separated).
PAYMENT_RECIPIENTS = {a.strip().lower() for a in os.getenv('PAYMENT_RECIPIENTS', '').split(',') if a.strip()}
# Optional second inbox for Zelle, when Zelle notifications go to a different Gmail account.
# ZELLE_GMAIL_ADDRESS defaults to the shop's Zelle handle (set in /shopadmin) when that's an email.
ZELLE_GMAIL_ADDRESS = os.getenv('ZELLE_GMAIL_ADDRESS', '')
ZELLE_GMAIL_APP_PASSWORD = os.getenv('ZELLE_GMAIL_APP_PASSWORD', '')

# Stripe secret key (sk_live_... or a restricted rk_live_... key). Card
# top-ups are hidden when this is empty.
STRIPE_SECRET_KEY = os.getenv('STRIPE_SECRET_KEY', '')

# Woolix Order API (https://woolixdoc.com): free welcome-reward food orders
# (Taco Bell, Dutch Bros, Insomnia, Bojangles, Ellianos). Those services stay hidden
# from the shop until a key is set. WOOLIX_OWNER_ID is the "owner_id" the API
# bills real orders to (your Woolix user id); leave empty to omit it.
WOOLIX_API_KEY = os.getenv('WOOLIX_API_KEY', '')
WOOLIX_API_BASE = os.getenv('WOOLIX_API_BASE', 'https://woolix.net')
WOOLIX_OWNER_ID = os.getenv('WOOLIX_OWNER_ID', '')
# Panda Express and Burger King need a payment card on every real order. Customers never
# enter card details. Preferred: upload a pool of single-use cards with /cardpool add
# (needs CARD_POOL_KEY, a Fernet key that encrypts them at rest; generate one with
# python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())").
# Fallback: one card for every order via WOOLIX_CARD_*. Set these as Railway variables only
# and never commit them. The services stay hidden when neither is available.
CARD_POOL_KEY = os.getenv('CARD_POOL_KEY', '')
WOOLIX_CARD_NUMBER = os.getenv('WOOLIX_CARD_NUMBER', '')
WOOLIX_CARD_MONTH = os.getenv('WOOLIX_CARD_MONTH', '')
WOOLIX_CARD_YEAR = os.getenv('WOOLIX_CARD_YEAR', '')
WOOLIX_CARD_CVV = os.getenv('WOOLIX_CARD_CVV', '')
WOOLIX_CARD_ZIP = os.getenv('WOOLIX_CARD_ZIP', '')

# Channel that holds the permanent shop dashboard message.
SHOP_CHANNEL_ID = os.getenv('SHOP_CHANNEL_ID', '')
# Optional channel for shop activity logs (top-ups, orders, reviews).
SHOP_LOG_CHANNEL_ID = os.getenv('SHOP_LOG_CHANNEL_ID', '')
# Channel with the always-on supplier balance message (oh-my-otp, Nova, Woolix). It refreshes after every
# order and every SHOP_BALANCE_REFRESH_SECONDS (for orders placed outside the bot). Empty turns it off.
SHOP_BALANCE_CHANNEL_ID = os.getenv('SHOP_BALANCE_CHANNEL_ID', '1584475065502662686')
SHOP_BALANCE_REFRESH_SECONDS = max(60, int(os.getenv('SHOP_BALANCE_REFRESH_SECONDS', '300') or 300))

# Who can use the shop admin commands/dashboard. The owner always can;
# add more Discord user IDs as a comma-separated list.
SHOP_ADMIN_IDS = {OWNER_ID} | {
    int(x) for x in os.getenv('SHOP_ADMIN_IDS', '').replace(' ', '').split(',') if x.isdigit()
}

# Nova Labs API (https://novalabs.solutions/docs): Wingstop and Raising Cane's pickup orders from a cart code, and
# Black Rock Coffee drinks. (Five Guys, Carl's Jr., Hardee's, Smoothie King, Red Robin, Cold Stone go through Woolix.)
# Customers build the cart on NOVA_CART_SITE and paste the code. The services stay hidden until NOVA_API is set.
NOVA_API_KEY = os.getenv('NOVA_API', '')
NOVA_API_BASE = os.getenv('NOVA_API_BASE', 'https://api.novalabs.solutions/v1')
NOVA_CART_SITE = os.getenv('NOVA_CART_SITE', 'https://pickup-cart-production.up.railway.app/')
