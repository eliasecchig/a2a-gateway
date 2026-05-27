# Multitenancy: one bot, many users

By default the gateway is single-user: one Telegram bot, one A2A agent,
no concept of "who is this human." That's perfect for `docker run -e
TELEGRAM_BOT_TOKEN=...` and stays that way. This doc describes the
**opt-in** multitenant mode, where a single Telegram bot serves N users
and each one maps to a distinct A2A user identity.

## When you want this

You have an existing app with its own users (`user_42`, `user_43`, …)
and you want them to:

- Chat with the agent over Telegram, with the agent knowing which user
  is talking.
- Receive proactive notifications from the agent over Telegram, by
  posting an A2A push that targets `a2a_user_id="user_42"` (instead of a
  raw `chat_id`).

If instead you want **one Telegram bot per user**, that's a different
and much larger project — out of scope here.

## How it works

```
Your app                    Gateway                       Telegram
   │                           │                             │
   │ POST /admin/v1/links/        │                             │
   │   telegram/token          │                             │
   │   {a2a_user_id: 42}       │                             │
   ├──────────────────────────►│                             │
   │ {token, deep_link}        │                             │
   │◄──────────────────────────┤                             │
   │                           │                             │
   │ (show deep_link in UI)    │                             │
   │                           │                             │
   │                           │  /start <token>             │
   │                           │◄────────────────────────────┤
   │                           │  upsert_link(42, chat_id)   │
   │                           │  "✅ Linked!"               │
   │                           ├────────────────────────────►│
```

Once linked, both directions just work:

**Inbound** — user types in Telegram:
```
Telegram message (chat_id=555)
  → gateway looks up: chat_id=555 ↔ a2a_user_id=42
  → forward to A2A with message.metadata['gateway/end_user_id']='42'
```

**Outbound** — agent decides to notify user 42:
```
Your agent → POST gateway /push with metadata:
  gateway/channel: telegram
  gateway/a2a_user_id: '42'
  → gateway looks up: a2a_user_id=42 ↔ chat_id=555
  → sends Telegram message to chat 555
```

Unlinked users get a friendly "you're not connected, visit
{enrollment_url} to set up" reply rather than silent drops.

## Enabling multitenant mode

Set one of:

```bash
export MULTITENANT_MODE=true                       # opt-in
export GATEWAY_ADMIN_TOKEN=$(openssl rand -hex 32) # mints tokens, required
export GATEWAY_ENROLLMENT_URL=https://app.example.com/connect  # optional
export DATABASE_URL=postgresql+asyncpg://user:pass@host/db     # optional; SQLite default
```

Or via `config.yaml`:

```yaml
multitenant:
  enabled: true
  admin_token: "..."
  enrollment_url: "https://app.example.com/connect"
  token_ttl_seconds: 600  # 10 minutes, single-use
database:
  url: "postgresql+asyncpg://user:pass@host/db"  # omit for SQLite
session:
  store: db  # persistent contextIds (defaults to db in multitenant)
```

Setting `GATEWAY_ADMIN_TOKEN` implies `MULTITENANT_MODE=true`.

## The DB

- Default: SQLite at `./gateway.db` via `aiosqlite`. Zero infra; one file.
- Production: Postgres via `pip install a2a-gateway[postgres]`, then
  `DATABASE_URL=postgresql+asyncpg://...`.

Three tables:

| Table | What |
|---|---|
| `user_links` | the durable `(a2a_user_id, channel) ↔ chat_id` mapping |
| `link_tokens` | short-lived enrollment tokens (TTL configurable) |
| `sessions` | persistent A2A `contextId` per conversation (survives restart) |

Schema is managed by Alembic. The default startup path auto-creates
tables if missing (`database.auto_create=true`). For production, prefer
running `alembic upgrade head` explicitly.

> **Migrating from `auto_create` to Alembic.** If you initially deployed
> with `auto_create=true` and later want Alembic to manage schema
> changes, run `alembic stamp head` once against the existing DB. That
> tells Alembic "the schema is already at the latest revision" without
> trying to re-create tables. From then on, `alembic upgrade head` works
> normally for incremental migrations.

## Admin API

Mounted at `/admin/v1/links/*`, auth via `X-Gateway-Admin-Token` header.
Disabled (404) unless `multitenant.admin_token` is set.

### Mint a link token

```bash
curl -X POST https://gateway.example.com/admin/v1/links/telegram/token \
  -H "X-Gateway-Admin-Token: $GATEWAY_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"a2a_user_id": "user_42", "display_name": "Alice"}'
```

Returns:
```json
{
  "token": "kQ7w...",
  "deep_link": "https://t.me/mybot?start=kQ7w...",
  "expires_at": "2026-05-27T13:00:00Z"
}
```

Tokens are single-use and expire after `multitenant.token_ttl_seconds`.
The `deep_link` is `null` if the gateway hasn't resolved the bot's
username yet (e.g. immediately after startup); you can construct it
yourself with `https://t.me/{your_bot}?start={token}`.

### Unlink

```bash
curl -X POST https://gateway.example.com/admin/v1/links/telegram/unlink \
  -H "X-Gateway-Admin-Token: $GATEWAY_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"a2a_user_id": "user_42"}'
```

## The `/start` handshake

When a user taps the deep link, Telegram opens the chat and sends
`/start <token>`. The gateway:

1. Validates the token (exists, not consumed, not expired).
2. Refuses if the chat is a group (linking is per-user-DM only in v1).
3. Atomically:
   - Removes any other user that previously held this `chat_id`.
   - Removes any previous link for this user (a user can re-link from a
     new chat — the new binding wins).
   - Writes the new `(a2a_user_id, channel, chat_id)` row.
   - Marks the token consumed.
4. Replies `✅ Linked! You're now connected as Alice.`

If anything fails the user sees a clear, actionable error
("That link is invalid or expired. Please request a new one.").

## What the agent sees

Every inbound A2A `SendMessage` from the gateway now includes:

```json
{
  "params": {
    "message": {
      "role": "ROLE_USER",
      "parts": [{"text": "..."}],
      "metadata": {
        "gateway/end_user_id": "user_42",
        "gateway/channel": "telegram"
      }
    }
  }
}
```

In single-user mode `end_user_id` equals the raw Telegram chat_id (the
"identity" is just the chat). In multitenant mode it's the stable
`a2a_user_id` from your app.

## Push by user ID

The push API accepts **either** a raw `recipient_id` or a logical
`a2a_user_id` that the gateway resolves:

```json
{
  "params": {
    "message": {
      "parts": [{"text": "Weekly summary ready!"}],
      "metadata": {
        "gateway/channel": "telegram",
        "gateway/a2a_user_id": "user_42"
      }
    }
  }
}
```

The two keys are mutually exclusive — exactly one must be set. If the
user has no linked Telegram, you get a clear JSON-RPC error:
`"no linked telegram chat for a2a_user_id='user_42'"`.

See [push-api.md](push-api.md) for the full reference.

## Per-user rate limits

In multitenant mode the A2A-side rate limit is keyed on
`(channel, a2a_user_id)` rather than per-channel. One chatty user can't
drain everyone else's budget.

## Persistence guarantees

| What | Where | Survives restart? |
|---|---|---|
| User ↔ chat links | `user_links` table | yes |
| Pending link tokens | `link_tokens` table | yes (purged after expiry) |
| A2A `contextId` per conversation | `sessions` table (multitenant) or memory (single-user) | yes (multitenant) / no (single-user) |
| Channel adapter state (long-poll connection, etc.) | per-process | no — adapter restarts |

Background sweeps run hourly to purge expired tokens and evict
`sessions` rows older than `session.db_retention_days` (default 30).

## Limitations in v1

- **Telegram only.** The seam is channel-agnostic but the `/start` deep
  link and `/admin/v1/links/{channel}/token` are wired for Telegram.
  Slack/Discord/WhatsApp enrollment requires per-channel handshake
  logic.
- **Linking is DM-only.** Group chats can be allowed to A2A but cannot
  be the target of a `/start` link.
- **No per-user A2A auth.** All traffic to the A2A backend uses the
  gateway's single configured auth. If you need users to call the agent
  *as themselves* (per-user OAuth), that's a separate change.
- **Single process per Telegram bot.** Horizontal scaling of one bot
  across multiple gateway replicas needs coordinated long-poll
  ownership; out of scope.
