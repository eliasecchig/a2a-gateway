# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- **Multitenant Telegram support.** One bot can now serve N A2A users with
  per-user enrollment via a `/start <token>` handshake. Opt-in via
  `MULTITENANT_MODE=true` + `GATEWAY_ADMIN_TOKEN=...`. State persists in
  SQLite by default (zero infra) or any asyncpg-compatible Postgres
  (`pip install a2a-gateway[postgres]`). See `docs/multitenancy.md`.
- Admin API at `/admin/v1/links/{channel}/token` and `/unlink`, gated by
  the `X-Gateway-Admin-Token` header. Mounted only when the admin token
  is configured.
- A2A messages now carry `gateway/end_user_id` and `gateway/channel` in
  `message.metadata` so the agent can tell users apart. In single-user
  mode `end_user_id` equals the channel chat id (back-compat).
- Push API accepts `gateway/a2a_user_id` as an alternative to
  `gateway/recipient_id`; the gateway resolves it via the user-link
  store. Mutually exclusive — exactly one must be set.
- Persistent `DbSessionStore` (SQLAlchemy-backed) so A2A `contextId`s
  survive process restarts. Default in multitenant mode; opt-in
  elsewhere via `session.store: db`.
- Per-user A2A rate-limit keying `(channel, a2a_user_id)` so one chatty
  user cannot drain the global budget.

### Changed

- `SessionStore` is now an async `Protocol` (`SessionStoreProtocol`)
  with two implementations: `InMemorySessionStore` (the original LRU,
  default for single-user) and `DbSessionStore`. **Back-compat:**
  `from gateway.core.session import SessionStore` still resolves and is
  aliased to `InMemorySessionStore`, so existing imports keep working.
  Internal type hints use `SessionStoreProtocol`.
- Telegram `/start` (without a token) in single-user mode now sends a
  short welcome reply ("👋 Hi! Send me a message…"). Previously it was
  silently filtered out. No effect on multitenant mode where `/start`
  is the enrollment entry point.

### Added (infra)

- SQLAlchemy 2.0 async + Alembic. Default URL `sqlite+aiosqlite:///./gateway.db`,
  swap in `postgresql+asyncpg://...` for production. New optional extra:
  `pip install a2a-gateway[postgres]`.

## [0.1.0] - 2026-04-27

### Added

- Multi-channel A2A gateway with Slack, WhatsApp, Google Chat, and Email support
- A2A protocol client (JSON-RPC 2.0, `message/send`)
- Per-channel markdown adaptation (WhatsApp, Slack formatting)
- Message chunking with code fence awareness and per-channel limits
- Message debouncing with configurable window, max messages, and max chars
- Fixed-window rate limiting for A2A and per-channel sends
- Retry with exponential backoff and jitter
- Group policies (open / mention-only / disabled) with per-group overrides
- Multi-account support for all channels
- File attachment support (inbound and outbound) across all channels
- Comprehensive test suite (unit, integration, contract, live tests)
- Docker support
- GitHub Actions CI
