# Immich to Telegram Sync

Syncs one Immich album into a Telegram channel. It keeps SQLite state so reruns are safe, downloads only assets that have not been uploaded yet, and publishes new items as Telegram media groups.

Telegram media groups support 2-10 media items. If more than 10 new assets appear, the worker publishes multiple grouped posts.

## What Is Included

- Immich album polling by API key
- Photo/video download, with optional preference for Immich's transcoded video playback endpoint
- Telegram channel upload through either public Bot API or local Bot API
- SQLite state with Immich asset IDs, Telegram message IDs, Telegram file IDs, and message links
- Backfill mode with date-based archive captions
- Daily loop mode, defaulting to `06:00 Europe/Madrid`
- Retry/backoff for temporary Immich, Telegram, or network outages during a sync
- Weekly reaction-winner announcement that replies to the original winning post
- Docker Compose deployment

For a cautious first run, keep `MAX_ASSETS_PER_RUN=10`, run a real one-shot sync, confirm the channel output looks right, then raise the limit to `50` or `100`. After the initial backfill is done, set `SYNC_MODE=daily` and `MAX_ASSETS_PER_RUN=0`.

## Required Setup

1. Fill `.env`.
2. For a private Telegram channel, set `TELEGRAM_CHANNEL_ID` to the numeric `-100...` channel ID. Invite links such as `https://t.me/+...` are useful for humans, but bots cannot publish to a channel using the invite link as `chat_id`.
3. If using local Bot API, add `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from `https://my.telegram.org`.
4. Start the stack.

```bash
docker compose up -d --build
```

For a quick one-shot dry run:

```bash
docker compose run --rm immich-telegram-sync immich-telegram-sync once --dry-run
```

For a real one-shot backfill:

```bash
docker compose run --rm immich-telegram-sync immich-telegram-sync once
```

After that, leave the service running. It will sync daily at `SYNC_TIME`.

## Immich Network Mode

The default Compose file attaches the worker to Immich's Docker network. This lets the bot talk to Immich directly inside Docker:

```dotenv
IMMICH_BASE_URL=http://immich_server:2283
IMMICH_DOCKER_NETWORK=immich_default
```

This avoids public DNS, proxy, or router hairpin issues during scheduled syncs. If your Immich Compose project uses a different network name, set `IMMICH_DOCKER_NETWORK` accordingly.

If you prefer to use a public Immich URL instead, set `IMMICH_BASE_URL` to that URL and adjust the Compose network stanza for your deployment.

## Telegram Control Bot

The long-running container starts in `serve` mode. It listens for commands and also runs the daily scheduler.

Available commands:

```text
/id - show your Telegram user ID
/status - show sync status and SQLite counts
/sync_start - run a sync now
/sync_stop - request stop after the current batch and pause the schedule
/resume - resume the daily schedule
```

Only users listed in `TELEGRAM_ADMIN_USER_IDS` can run status/start/stop commands. To enable this:

1. Send `/id` to the bot in Telegram.
2. Put the returned numeric ID in `.env`:

```dotenv
TELEGRAM_ADMIN_USER_IDS=123456789
```

Multiple admins can be comma-separated.

`/sync_stop` stops between Telegram batches. It does not interrupt an upload that is already in progress, which avoids half-written state.

## HEIC/HEIF Images

Immich originals often arrive as `.HEIC`. Telegram photo posts need Telegram-friendly images, so the worker converts HEIC/HEIF photos to JPEG locally before upload.

The worker first downloads the Immich original. For HEIC/HEIF only, it uses `pillow-heif` + Pillow to create a high-quality `.jpg` in the temp directory, then uploads that JPEG to Telegram. The original Immich asset ID, original filename, checksum, Telegram file ID, and message ID are still preserved in SQLite.

## Systemd Timer Alternative

If you prefer a once-a-day systemd timer instead of the container's built-in loop, copy the units:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/immich-telegram-sync.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now immich-telegram-sync.timer
```

Then use the public API override or edit the service file if you are not using the default `docker-compose.yml`.

## Public Bot API Mode

If you do not have `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` yet, use the public Bot API compose override:

```bash
docker compose -f docker-compose.public-api.yml up -d --build
```

The public Bot API has much smaller upload limits than local Bot API, so local Bot API is recommended for videos.

## Finding A Private Channel ID

Private channels usually cannot be addressed by display name. Use one of these approaches:

- Temporarily forward a channel post to a helper bot such as `@JsonDumpBot`.
- Add the bot to the channel as admin, post one test message, then call:

```bash
./scripts/telegram-get-updates.sh
```

Look for a chat ID starting with `-100`, then put it in `.env`:

```dotenv
TELEGRAM_CHANNEL_ID=-1001234567890
```

## Notes About Authentik

The worker calls Immich API endpoints using the `x-api-key` header. If Authentik blocks API traffic before it reaches Immich, add a bypass/policy for `/api/*` or for this service's source IP. Immich itself still validates the API key.

## State

SQLite lives at `./data/state.sqlite3`. Do not delete it unless you want to republish the album from scratch.

Useful query:

```bash
sqlite3 data/state.sqlite3 "select asset_id, filename, telegram_file_id, telegram_message_id, telegram_link, immich_created_at, batch_caption from assets where status='uploaded' order by uploaded_at desc limit 20;"
```

Export uploaded file references for future scripts:

```bash
sqlite3 -header -csv data/state.sqlite3 "select asset_id, filename, asset_type, checksum, telegram_file_id, telegram_message_id, telegram_link, immich_created_at, uploaded_at from assets where status='uploaded' order by immich_created_at;" > uploaded-assets.csv
```

## Deploy To The Mini-PC

Set your SSH destination and copy the folder to the host:

```bash
KEY_PATH="$HOME/.ssh/id_ed25519" \
REMOTE="user@homeserver.example.com" \
./scripts/deploy.sh
```

Or deploy manually:

```bash
scp -r -i "$HOME/.ssh/id_ed25519" . user@homeserver.example.com:~/immich-telegram-sync
ssh -i "$HOME/.ssh/id_ed25519" user@homeserver.example.com
cd ~/immich-telegram-sync
docker compose up -d --build
```

If you already have a larger Compose file for Immich, this service can remain separate. Keep `IMMICH_DOCKER_NETWORK` pointed at the external Docker network that contains the Immich server container, or edit the Compose networking if you intentionally use a public Immich URL instead.
