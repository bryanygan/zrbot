# Retired vouch counter and USPS tracker

Reference snapshot from fc317a0. The worker never imports these files. The excerpts show the old event hooks, command registration, settings and shutdown logic. The legacy directory contains the earlier JavaScript implementation and dependency manifests. Use Git history for the full original bot. Runtime databases and dependencies are intentionally omitted.

Before porting any code, add server-scoped runtime permission checks, ensure a repeated recount cannot double totals, and restrict package buttons to the recipient and authorized staff. Review legacy dependencies before use. Keep existing production data separate from development fixtures.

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
