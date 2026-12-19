# Telegram setup

The Monitor System never sees a raw Telegram URL after you set
``MONITOR_APPRISE_URLS``. Notifications are dispatched through
[Apprise](https://github.com/caronc/apprise); you provide a single URL
and Apprise handles the network call. The worker stores only a
non-reversible destination id (e.g. ``telegram:telegram:a3f9b1c4d2``)
in the SQLite outbox.

## One-time setup

1. Open Telegram and chat with [@BotFather](https://t.me/BotFather).
2. Send ``/newbot`` and follow the prompts. BotFather returns a bot
   **token** like ``123456789:AAH...``.
3. Start a chat with your new bot. Send any message so the bot has
   permission to message you.
4. Read your **chat id**:
   - In a browser, visit
     ``https://api.telegram.org/bot<token>/getUpdates``
   - Find the ``chat`` -> ``id`` field (a positive integer for personal
     chats, a negative one for groups).
5. Set the environment variable:

   ```bash
   export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>"
   ```

   On Windows:

   ```powershell
   $env:MONITOR_APPRISE_URLS = "tgram://<bot_token>/<chat_id>"
   ```

## Verify

Run the worker once and trigger a test message:

```bash
monitor-cli notify-test
```

You should see output like:

```
telegram:telegram:a3f9b1c4d2: success=True error=None
```

The ``telegram:telegram:...`` token is a **non-reversible** identifier;
the underlying bot token is never printed, logged or returned. If you
see your bot token anywhere in the worker's output, stop and file a
security issue.

## Multiple destinations

Apprise URLs can be combined with commas:

```bash
export MONITOR_APPRISE_URLS="tgram://<bot_token>/<chat_id>,discord://<webhook_id>/<webhook_token>"
```

Each URL becomes its own non-sensitive ``destination_id`` in the
outbox; the dispatcher sends one message per destination. The
dashboard's **Outbox** tab lists each destination with its delivery
status.

## Personal target prices

The Phase 2A dashboard does not auto-generate "recommended entry
prices" - any target price you set is your own decision. To add an
alert against a price you picked yourself:

```bash
# 1. (Optional) seed the demonstration watchlist
monitor-cli default-watchlist

# 2. Add a stock to the watchlist (skip if default-watchlist was used)
monitor-cli add NVDA --name "NVIDIA"

# 3. Look up the current price
monitor-cli quote NVDA

# 4. Create the alert at the price you picked
monitor-cli alert NVDA "personal-target" price_above 175.00 --direction above --mode recurring
```

The dashboard's **Alerts** tab shows the rule plus its armed/cross
state; **Live Quotes** shows the current quote and **fresh** vs
**stale** badges.

## Restarting after Telegram errors

The outbox is durable. If Telegram is unreachable for a few minutes,
the worker records every failed attempt with the sanitised error
message in ``notification_outbox.last_error``; the dispatcher retries
up to ``MAX_NOTIFICATION_ATTEMPTS = 5`` with exponential back-off and
then marks the row ``failed``. You can inspect failures from the
dashboard's **Outbox** tab or via:

```bash
monitor-cli alerts-list
```

> **Exact-once delivery cannot be guaranteed.** A network failure
> after Apprise reports success but before the worker persists
> ``delivered_at`` will cause the dispatcher to retry on the next
> pass. Telegram itself deduplicates by ``message_id`` when the bot
> token permits; this is the only place we cannot avoid a duplicate.
