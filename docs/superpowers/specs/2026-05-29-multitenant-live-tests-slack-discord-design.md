# Multitenant live tests for Slack & Discord — design

Date: 2026-05-29

## Goal

Convert the Slack and Discord live tests to run in **multitenant** mode and
wire them into CI, so the multitenant identity path (enrollment, link
resolution, `gateway/end_user_id` propagation) is exercised against the real
platforms — not just in unit/integration tests.

## Background / constraints

- Multitenancy is opt-in via a `DbUserResolver` on the `Router`. Unlinked
  inbound messages are rejected with an enrollment prompt; linked ones get an
  `a2a_user_id` and propagate `gateway/end_user_id` to the A2A server.
- Slack and Discord enroll via the **router-level magic prefix** (`connect
  <token>` in a DM); no per-adapter code is involved. The prefix handler
  **refuses group chats**, so enrollment must happen in a DM.
- **Slack** filters messages carrying `bot_id`. A Slack **user token** (xoxp)
  posts as a real user (no `bot_id`) and is processed normally — so Slack can
  be driven end-to-end live.
- **Discord** filters *all* bot authors (`message.author.bot`) and its own
  messages. ToS-compliant automation can only use bot accounts, so **no real
  inbound Discord message can be produced in an automated test**. (This also
  means the pre-existing Discord live test, which posted as the bot, never
  actually exercised the pipeline.)

## Decisions

| Topic | Decision |
|---|---|
| Test scope | Full enrollment handshake + message round-trip (not push-by-user-id) |
| Slack user side | Real `connect <token>` DM via a Slack user token (xoxp) |
| Discord user side | Synthetic inbound (call the real adapter's pipeline directly); real A2A round-trip and real Discord send-to-channel |
| Existing tests | Convert `test_slack_live.py` / `test_discord_live.py` in place |
| CI | Add `live-slack` and `live-discord` jobs gated on repo secrets |
| Test code structure | Shared multitenant scaffolding in `tests/live/conftest.py` |
| Linked identity value | `a2a_user_id = "live-user"` |

## Components

### 1. `tests/live/conftest.py` — shared multitenant scaffolding

- `build_multitenant_stack(echo_agent_url, adapter, tmp_path) -> Stack`
  - Creates a tmp-file sqlite engine (`sqlite+aiosqlite:///<tmp>/live.db`),
    runs `create_all`.
  - Builds `DbUserResolver(session_factory)` and a `Router(client,
    user_resolver=resolver, backoff_config=BackoffConfig(max_retries=0))`.
  - Wraps `client.send_message` **and** `client.send_message_stream` to record
    `{text, context_id, end_user_id, channel}` into a `sent_calls` list (same
    recording pattern as `test_session_handling_live.py`).
  - Registers the adapter.
  - Returns an object/tuple exposing `router`, `store` (the `UserLinkStore`
    from `resolver.store`), `sent_calls`, and `engine`. Caller disposes
    `engine` and stops the router/adapter in `finally`.
- `seed_link(store, a2a_user_id, channel, chat_id) -> UserLink`
  - `mint_token` → `consume_token` → `upsert_link(chat_id=...)`; returns the
    link. Used by the Discord test (and any seed-based case).

### 2. `tests/live/test_slack_live.py` — full live enrollment (converted)

New env: `SLACK_USER_TOKEN` (xoxp). Existing: `SLACK_BOT_TOKEN`,
`SLACK_APP_TOKEN`. `SLACK_TEST_CHANNEL` no longer required (DM is derived).

Setup (class/module fixture):
1. Start the real `SlackAdapter` (socket mode) inside the multitenant stack.
2. Resolve the bot user id via `auth.test` (bot token).
3. Open the IM with the user token: `conversations_open(users=<bot_user_id>)`
   → DM channel id.

Tests:
- `test_enrollment_links_user`: mint a token for `live-user`; the user posts
  `connect <token>` into the DM (user token `chat_postMessage`); poll DM
  history for the bot's `✅ Linked!` reply.
- `test_linked_user_round_trip`: as the linked user, post a normal message in
  the DM; assert (a) an `ECHO:` reply appears, and (b)
  `sent_calls[-1]["end_user_id"] == "live-user"`.
- Feature sub-tests (file `/file`, chunking `/long`, markdown `/markdown`)
  posted as the linked user in the DM; same assertions as today plus they
  rely on the established link.

### 3. `tests/live/test_discord_live.py` — synthetic inbound (converted)

Env unchanged: `DISCORD_BOT_TOKEN`, `DISCORD_TEST_CHANNEL`.

Setup:
1. Start the real `DiscordAdapter`; wait until ready; resolve the test channel.
2. `seed_link(store, "live-user", "discord", chat_id=<author_id>)` where
   `author_id` is a stable synthetic sender id used by the test.

Tests:
- `test_linked_round_trip`: build `InboundMessage(channel="discord",
  sender_id=<author_id>, conversation_id=DISCORD_TEST_CHANNEL, is_group=True,
  text="live-test-ping")` and `await adapter.on_message(msg)`. Assert the real
  A2A round-trip happened (`sent_calls[-1]["end_user_id"] == "live-user"`) and
  the bot posted the `ECHO:` reply to the channel (read back via the bot's
  `channel.history`).
- `test_unlinked_sender_rejected`: synthetic inbound from an **unlinked**
  sender id → assert no A2A call recorded and an enrollment-prompt message was
  delivered to the channel.
- Existing feature sub-tests (file/chunk/unicode) re-expressed as synthetic
  inbound from the linked sender, verifying real Discord delivery.

### 4. CI — `.github/workflows/test.yml`

Add two jobs mirroring `live-email`:

```yaml
live-slack:
  runs-on: ubuntu-latest
  timeout-minutes: 5
  steps: [checkout, setup-uv, python 3.12, uv sync]
  - run: uv run pytest -m live tests/live/test_slack_live.py -v
    env:
      SLACK_BOT_TOKEN: ${{ secrets.SLACK_BOT_TOKEN }}
      SLACK_APP_TOKEN: ${{ secrets.SLACK_APP_TOKEN }}
      SLACK_USER_TOKEN: ${{ secrets.SLACK_USER_TOKEN }}

live-discord:
  ... env: DISCORD_BOT_TOKEN, DISCORD_TEST_CHANNEL
```

`require_env` skips when secrets are absent, so both jobs stay green in forks /
when secrets are unset.

## Data flow

- **Slack:** user-token DM → Slack WS → `SlackAdapter` → router magic prefix
  consumes `connect <token>` → `UserLinkStore` write → `✅ Linked!` reply.
  Subsequent linked DM → resolver sets `a2a_user_id` → A2A call carries
  `gateway/end_user_id` → echo → Slack DM reply.
- **Discord:** `seed_link` → synthetic `adapter.on_message` → resolver →
  real A2A round-trip → real `DiscordAdapter.send` to the channel.

## Error handling & isolation

- Fresh tmp sqlite db per test → no cross-test state.
- `finally`: `engine.dispose()`, `adapter.stop()`, `client.close()`.
- Missing credentials → `pytest.skip` (via `require_env`).
- `BackoffConfig(max_retries=0)` so failures surface fast.

## Validating the tests themselves

- Run locally with credentials:
  `uv run pytest -m live tests/live/test_slack_live.py tests/live/test_discord_live.py -v`.
- Run without credentials and confirm both files **skip** cleanly (proves CI
  is green when secrets are unset).
- `ruff check` / `ruff format --check` clean.

## Out of scope (YAGNI)

- Push-by-`a2a_user_id` live coverage (already integration-tested).
- Real Discord inbound over the WebSocket (not automatable within ToS).
- Per-user A2A auth credentials.
