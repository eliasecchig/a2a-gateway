# Multitenancy: one bot, many users

By default the gateway is single-user: one bot (Telegram, Slack,
WhatsApp, …), one A2A agent, no concept of "who is this human." That's
perfect for `docker run -e TELEGRAM_BOT_TOKEN=...` and stays that way.
This doc describes the **opt-in** multitenant mode, where a single bot
on any supported channel serves N users and each one maps to a distinct
A2A user identity.

## When you want this

You have an existing app with its own users (`user_42`, `user_43`, …)
and you want them to:

- Chat with the agent over their preferred channel — Telegram, Slack,
  WhatsApp, Discord, Google Chat, Email, or any custom channel — with
  the agent knowing *which* user is talking, regardless of which channel
  they used.
- Receive proactive notifications from the agent, by posting an A2A
  push that targets `a2a_user_id="user_42"` (instead of a raw
  `chat_id`). The gateway resolves to whatever channel the user linked.

The same user can link multiple channels at once (the link table is
keyed on `(a2a_user_id, channel)`), so user 42 can have both a Slack
DM *and* a Telegram chat connected to the same agent identity.

If instead you want **one bot per user** (e.g. each user brings their
own BotFather token), that's a different and much larger project —
out of scope here.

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

The `{channel}` segment is whatever you registered the adapter as —
`telegram`, `slack`, `discord`, `whatsapp`, `email`, `google_chat`, or
any custom adapter you've plugged in. For multi-account setups you can
also pass `slack:workspace_a`-style names; passing the bare channel
type picks the first registered account.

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
The `deep_link` shape depends on the channel — see
[Per-channel enrollment](#per-channel-enrollment) below. When the channel
has no platform-native deep link (Slack, Discord, Google Chat, or
WhatsApp without a configured display number) `deep_link` is `null` and
your app should instruct the user to send `connect <token>` to the bot
in a direct chat.

### Unlink

```bash
curl -X POST https://gateway.example.com/admin/v1/links/telegram/unlink \
  -H "X-Gateway-Admin-Token: $GATEWAY_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"a2a_user_id": "user_42"}'
```

## Per-channel enrollment

Two enrollment patterns are supported. Pick whichever the user's
channel naturally offers:

- **Native command** — Telegram. The deep link
  `https://t.me/{bot}?start={token}` triggers a `/start <token>`
  message in the DM, which the Telegram adapter handles with a
  dedicated command handler.
- **Magic prefix** — Slack, Discord, WhatsApp, Email, Google Chat, and
  any custom adapter. The user types `connect <token>` (case-insensitive,
  leading/trailing whitespace tolerated) as a plain message in a DM.
  The Router sniffs the prefix before identity resolution and consumes
  the token. No adapter changes required.

  Real messages like `connect to the database` or `connect us!` are
  NOT intercepted: the magic-prefix handler only triggers when exactly
  one token-shaped word (URL-safe characters, ≥16 chars) follows
  `connect`. Anything else falls through to the agent as normal.

  Per-sender rate-limited to 5 attempts per minute so a bot can't
  brute-force tokens by spamming `connect <random>`.

| Channel | Deep link returned by `/admin/v1/links/{channel}/token` | User-facing handshake |
|---|---|---|
| Telegram | `https://t.me/{bot}?start={token}` | tap link → app auto-sends `/start <token>` |
| WhatsApp | `https://wa.me/{phone}?text=connect%20{token}` *(only when `display_phone_number` is configured; null otherwise)* | tap link → message pre-filled; user hits send |
| Email | `mailto:{from_address}?subject=connect&body=connect%20{token}` | tap link → mail client opens with body pre-filled |
| Slack | `null` | user opens DM with the bot and types `connect <token>` |
| Discord | `null` | user opens DM with the bot and types `connect <token>` |
| Google Chat | `null` | user opens DM with the bot and types `connect <token>` |

Regardless of which path delivered the token, the gateway then:

1. Validates the token (exists, not consumed, not expired).
2. Refuses if the chat is a group (linking is per-user-DM only).
3. Atomically:
   - Removes any other user that previously held this `chat_id`.
   - Removes any previous link for this user (a user can re-link from a
     new chat — the new binding wins).
   - Writes the new `(a2a_user_id, channel, chat_id)` row.
   - Marks the token consumed.
4. Replies `✅ Linked! You're now connected as Alice.`

If anything fails the user sees a clear, actionable error
("That link is invalid or expired. Please request a new one.").

### WhatsApp setup note

The `wa.me` deep link requires the bot's *display* phone number in
E.164 format (digits only, no `+`). Set it via
`WHATSAPP_DISPLAY_PHONE_NUMBER` env or `display_phone_number:` in the
WhatsApp account config. This is distinct from `phone_number_id` (which
is a Graph API resource ID, not a phone number). Without it the admin
API returns `deep_link: null` and you fall back to instructing users to
send `connect <token>` manually.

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

## Limitations

- **Linking is DM-only.** Group chats can be allowed through to A2A
  (governed by the existing group-policy config) but cannot be the
  target of a link — both `/start` (Telegram) and the `connect <token>`
  magic prefix refuse to write a link from a group context.
- **No per-user A2A auth.** All traffic to the A2A backend uses the
  gateway's single configured auth. If you need users to call the agent
  *as themselves* (per-user OAuth), that's a separate change.
- **One process per channel adapter.** Horizontal scaling of a single
  bot across multiple gateway replicas would need coordinated long-poll
  / webhook ownership; out of scope.
- **No OAuth-style "Add to Slack" / "Add to Discord" install flows.**
  The magic-prefix path covers the v1 use case; an OAuth-based install
  flow would add convenience but requires per-platform OAuth client
  configuration.

## Live tests

`tests/live/test_slack_live.py` and `tests/live/test_discord_live.py` exercise
the multitenant path against the real platforms (skipped unless credentials are
set):

- **Slack** runs the full enrollment handshake: a user token (`SLACK_USER_TOKEN`)
  DMs the bot `connect <token>`, then a linked message round-trips through the
  echo agent. Requires the Slack app to subscribe to `message.im` and run in
  Socket Mode.
- **Discord** seeds a link and drives a synthetic inbound message into the real
  adapter (Discord filters all bot authors, so real inbound can't be automated
  within ToS); the A2A round-trip and the send-to-channel are real.

CI runs them as the `live-slack` / `live-discord` jobs; with the platform
secrets passed through as env vars, they run for real, and they skip cleanly
when the secrets are unset (e.g. on forks).
