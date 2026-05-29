# Multitenant Live Tests (Slack & Discord) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Convert the Slack and Discord live tests to run in multitenant mode (real enrollment for Slack, synthetic inbound for Discord) and wire both into CI.

**Architecture:** Shared multitenant scaffolding in `tests/live/conftest.py` builds a sqlite-backed `DbUserResolver` + `Router` with a recording A2A wrapper. Slack drives a real `connect <token>` DM via a user token; Discord seeds a link and calls the real adapter's pipeline directly (real A2A + real Discord send). Two new CI jobs run the files, skipping cleanly when secrets are absent.

**Tech Stack:** pytest (`asyncio_mode=auto`), SQLAlchemy async + aiosqlite, `slack_sdk` AsyncWebClient, `discord.py`, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-05-29-multitenant-live-tests-slack-discord-design.md`

---

## File Structure

- `tests/live/conftest.py` — **modify**: add `LiveStack` dataclass, `build_multitenant_stack(...)`, `seed_link(...)`.
- `tests/live/test_slack_live.py` — **rewrite**: multitenant enrollment + round-trip + feature tests.
- `tests/live/test_discord_live.py` — **rewrite**: synthetic-inbound multitenant tests.
- `.github/workflows/test.yml` — **modify**: add `live-slack` and `live-discord` jobs.

---

## Task 1: Multitenant scaffolding in conftest

**Files:**
- Modify: `tests/live/conftest.py`

- [ ] **Step 1: Add imports and the `LiveStack` helper + factories**

Append to `tests/live/conftest.py` (keep existing `require_env` / `echo_agent`):

```python
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.core.a2a_client import A2AClient
from gateway.core.channel import ChannelAdapter
from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.user_links import DbUserResolver, UserLink, UserLinkStore


@dataclass
class LiveStack:
    """A live multitenant test stack: real adapter + real A2A client +
    sqlite-backed user resolver, with every A2A call recorded."""

    router: Router
    store: UserLinkStore
    adapter: ChannelAdapter
    sent_calls: list[dict]
    engine: AsyncEngine
    client: A2AClient

    async def aclose(self) -> None:
        await self.router.stop_all()  # stops adapter + closes A2A client
        await self.engine.dispose()


def _wrap_recording(client: A2AClient, sent_calls: list[dict]) -> None:
    """Record what the gateway forwards to A2A on both call paths."""
    orig_send = client.send_message
    orig_stream = client.send_message_stream

    async def recording_send(
        text, context_id=None, task_id=None, *, end_user_id=None, channel=None
    ):
        sent_calls.append(
            {"text": text, "context_id": context_id, "end_user_id": end_user_id,
             "channel": channel, "streaming": False}
        )
        return await orig_send(
            text, context_id=context_id, task_id=task_id,
            end_user_id=end_user_id, channel=channel,
        )

    async def recording_stream(
        text, context_id=None, task_id=None, *, end_user_id=None, channel=None
    ):
        sent_calls.append(
            {"text": text, "context_id": context_id, "end_user_id": end_user_id,
             "channel": channel, "streaming": True}
        )
        async for ev in orig_stream(
            text, context_id=context_id, task_id=task_id,
            end_user_id=end_user_id, channel=channel,
        ):
            yield ev

    client.send_message = recording_send  # type: ignore[method-assign]
    client.send_message_stream = recording_stream  # type: ignore[method-assign]


async def build_multitenant_stack(
    echo_agent_url: str, adapter: ChannelAdapter, db_path, **router_kwargs
) -> LiveStack:
    """Build a multitenant Router around `adapter`, backed by a tmp sqlite DB."""
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    await create_all(engine)
    session_factory = make_session_factory(engine)
    resolver = DbUserResolver(session_factory)

    client = A2AClient(echo_agent_url)
    sent_calls: list[dict] = []
    _wrap_recording(client, sent_calls)

    router = Router(
        client,
        user_resolver=resolver,
        backoff_config=BackoffConfig(max_retries=0),
        **router_kwargs,
    )
    router.register(adapter, context_enabled=False)
    return LiveStack(
        router=router,
        store=resolver.store,
        adapter=adapter,
        sent_calls=sent_calls,
        engine=engine,
        client=client,
    )


async def seed_link(
    store: UserLinkStore, a2a_user_id: str, channel: str, chat_id: str
) -> UserLink:
    """Mint → consume → upsert a link out-of-band (no live handshake)."""
    token = await store.mint_token(a2a_user_id, channel, 600)
    claim = await store.consume_token(token.token)
    return await store.upsert_link(claim, chat_id=chat_id)
```

- [ ] **Step 2: Verify the module imports cleanly (no live creds needed)**

Run: `uv run python -c "import tests.live.conftest as c; print(c.LiveStack, c.build_multitenant_stack, c.seed_link)"`
Expected: prints the three objects, no ImportError.

- [ ] **Step 3: Lint**

Run: `uv run ruff check tests/live/conftest.py && uv run ruff format tests/live/conftest.py`
Expected: clean (formatter may reflow; that's fine).

- [ ] **Step 4: Commit**

```bash
git add tests/live/conftest.py
git commit -m "test(live): multitenant stack + seed_link helpers"
```

---

## Task 2: Convert the Slack live test to multitenant

**Files:**
- Rewrite: `tests/live/test_slack_live.py`
- Test: itself (live)

- [ ] **Step 1: Replace the file contents**

```python
"""Real Slack multitenant round-trip.

Drives the full enrollment handshake (a user DM's `connect <token>` to the
bot) then verifies a linked message round-trips with identity propagated.

Requires env vars:
  SLACK_BOT_TOKEN    — xoxb-* bot token (Socket Mode, message.im subscribed)
  SLACK_APP_TOKEN    — xapp-* for Socket Mode
  SLACK_USER_TOKEN   — xoxp-* user token that DMs the bot (the test "user")
"""

from __future__ import annotations

import asyncio

import pytest
from slack_sdk.web.async_client import AsyncWebClient

from gateway.channels.slack import SlackAdapter
from gateway.core.chunking import ChunkConfig
from tests.live.conftest import build_multitenant_stack, require_env

A2A_USER = "live-user"
POLL_S = 1.0
POLL_TRIES = 8


async def _dm_history(user_client: AsyncWebClient, dm_id: str) -> list[dict]:
    resp = await user_client.conversations_history(channel=dm_id, limit=15)
    return resp.get("messages", [])


async def _wait_for_bot_reply(
    user_client: AsyncWebClient, dm_id: str, needle: str
) -> str | None:
    for _ in range(POLL_TRIES):
        await asyncio.sleep(POLL_S)
        for m in await _dm_history(user_client, dm_id):
            if m.get("bot_id") and needle in m.get("text", ""):
                return m["text"]
    return None


@pytest.mark.live
class TestSlackMultitenantLive:
    @pytest.fixture
    async def linked(self, echo_agent: str, tmp_path):
        """Start the multitenant stack, run the real enrollment handshake,
        and yield (stack, user_client, dm_id) with `live-user` linked."""
        env = require_env("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_USER_TOKEN")
        adapter = SlackAdapter(
            bot_token=env["SLACK_BOT_TOKEN"], app_token=env["SLACK_APP_TOKEN"]
        )
        stack = await build_multitenant_stack(
            echo_agent, adapter, tmp_path / "slack.db", chunk_config=ChunkConfig()
        )
        await stack.router.start_all()

        user_client = AsyncWebClient(token=env["SLACK_USER_TOKEN"])
        opened = await user_client.conversations_open(users=adapter._bot_user_id)
        dm_id = opened["channel"]["id"]

        token = await stack.store.mint_token(A2A_USER, "slack", 600)
        await user_client.chat_postMessage(channel=dm_id, text=f"connect {token.token}")
        linked_reply = await _wait_for_bot_reply(user_client, dm_id, "Linked")
        assert linked_reply is not None, "enrollment did not produce a Linked reply"

        try:
            yield stack, user_client, dm_id
        finally:
            await stack.aclose()

    async def test_enrollment_and_round_trip(self, linked):
        stack, user_client, dm_id = linked
        await user_client.chat_postMessage(channel=dm_id, text="live-test-ping")
        reply = await _wait_for_bot_reply(user_client, dm_id, "ECHO:")
        assert reply is not None, "no ECHO reply after linking"
        assert "live-test-ping" in reply
        assert stack.sent_calls, "no A2A call recorded"
        assert stack.sent_calls[-1]["end_user_id"] == A2A_USER

    async def test_file_attachment(self, linked):
        stack, user_client, dm_id = linked
        await user_client.chat_postMessage(channel=dm_id, text="/file please")
        for _ in range(POLL_TRIES):
            await asyncio.sleep(POLL_S)
            files = [
                m for m in await _dm_history(user_client, dm_id)
                if m.get("bot_id") and m.get("files")
            ]
            if files:
                assert files[0]["files"][0]["name"] == "test.png"
                return
        pytest.fail("no file attachment delivered")

    async def test_long_message_chunking(self, linked):
        stack, user_client, dm_id = linked
        await user_client.chat_postMessage(channel=dm_id, text="/long")
        for _ in range(POLL_TRIES):
            await asyncio.sleep(POLL_S)
            sections = [
                m for m in await _dm_history(user_client, dm_id)
                if m.get("bot_id") and "Section" in m.get("text", "")
            ]
            if len(sections) >= 2:
                return
        pytest.fail("expected chunked response (>=2 messages)")

    async def test_markdown_formatting(self, linked):
        stack, user_client, dm_id = linked
        await user_client.chat_postMessage(channel=dm_id, text="/markdown")
        text = await _wait_for_bot_reply(user_client, dm_id, "bold")
        assert text is not None, "no markdown reply"
        assert "*bold text*" in text
        assert "```" in text
```

- [ ] **Step 2: Verify it skips cleanly without credentials**

Run: `env -u SLACK_BOT_TOKEN -u SLACK_APP_TOKEN -u SLACK_USER_TOKEN uv run pytest -m live tests/live/test_slack_live.py -v`
Expected: all tests SKIPPED with "Missing env vars: SLACK_BOT_TOKEN, ..." (no errors, no collection failure).

- [ ] **Step 3: Lint**

Run: `uv run ruff check tests/live/test_slack_live.py && uv run ruff format tests/live/test_slack_live.py`
Expected: clean.

- [ ] **Step 4: Commit**

```bash
git add tests/live/test_slack_live.py
git commit -m "test(live): multitenant Slack enrollment + round-trip"
```

---

## Task 3: Convert the Discord live test to synthetic-inbound multitenant

**Files:**
- Rewrite: `tests/live/test_discord_live.py`
- Test: itself (live)

- [ ] **Step 1: Replace the file contents**

```python
"""Discord multitenant test: synthetic inbound, real outbound + real A2A.

Discord filters all bot authors and its own messages, so a real inbound
message cannot be produced by ToS-compliant automation. We therefore seed a
link, synthesize the inbound message into the real adapter's pipeline, and let
the real A2A round-trip and real Discord send-to-channel happen.

Requires env vars:
  DISCORD_BOT_TOKEN    — bot token
  DISCORD_TEST_CHANNEL — channel ID the bot posts replies into
"""

from __future__ import annotations

import asyncio

import discord
import pytest

from gateway.channels.discord import DiscordAdapter
from gateway.core.chunking import ChunkConfig
from gateway.core.types import InboundMessage
from tests.live.conftest import build_multitenant_stack, require_env, seed_link

A2A_USER = "live-user"
LINKED_SENDER = "live-sender-1"


async def _wait_ready(adapter: DiscordAdapter, timeout: float = 15.0) -> None:
    for _ in range(int(timeout / 0.5)):
        await asyncio.sleep(0.5)
        if adapter._client.is_ready():
            return
    pytest.fail("Discord client did not become ready")


def _inbound(channel_id: str, sender_id: str, text: str) -> InboundMessage:
    return InboundMessage(
        channel="discord",
        sender_id=sender_id,
        sender_name=sender_id,
        text=text,
        conversation_id=channel_id,
        is_group=True,
    )


async def _channel_history(adapter: DiscordAdapter, channel_id: int, limit: int = 20):
    channel = adapter._client.get_channel(channel_id)
    assert channel and isinstance(channel, discord.abc.Messageable)
    return [m async for m in channel.history(limit=limit)]


@pytest.mark.live
class TestDiscordMultitenantLive:
    @pytest.fixture
    async def stack_env(self, echo_agent: str, tmp_path):
        env = require_env("DISCORD_BOT_TOKEN", "DISCORD_TEST_CHANNEL")
        adapter = DiscordAdapter(bot_token=env["DISCORD_BOT_TOKEN"])
        stack = await build_multitenant_stack(
            echo_agent, adapter, tmp_path / "discord.db", chunk_config=ChunkConfig()
        )
        await stack.router.start_all()
        await _wait_ready(adapter)
        try:
            yield stack, env
        finally:
            await stack.aclose()

    async def test_linked_round_trip(self, stack_env):
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        await stack.adapter.on_message(
            _inbound(channel_id, LINKED_SENDER, "live-test-ping")
        )

        assert stack.sent_calls, "no A2A call recorded"
        assert stack.sent_calls[-1]["end_user_id"] == A2A_USER

        await asyncio.sleep(3.0)
        history = await _channel_history(stack.adapter, int(channel_id))
        bot = stack.adapter._client.user
        echoes = [
            m for m in history
            if m.author == bot and m.content and "ECHO:" in m.content
        ]
        assert echoes and "live-test-ping" in echoes[0].content

    async def test_unlinked_sender_rejected(self, stack_env):
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]

        await stack.adapter.on_message(
            _inbound(channel_id, "unlinked-sender-xyz", "should not reach agent")
        )

        # No A2A call for an unlinked sender; an enrollment prompt is sent.
        assert stack.sent_calls == []

    async def test_file_attachment(self, stack_env):
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        await stack.adapter.on_message(_inbound(channel_id, LINKED_SENDER, "/file go"))

        await asyncio.sleep(3.0)
        history = await _channel_history(stack.adapter, int(channel_id))
        bot = stack.adapter._client.user
        files = [m for m in history if m.author == bot and len(m.attachments) > 0]
        assert files, "no file attachment delivered to channel"

    async def test_long_message_chunking(self, stack_env):
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        await stack.adapter.on_message(_inbound(channel_id, LINKED_SENDER, "/long"))

        await asyncio.sleep(4.0)
        history = await _channel_history(stack.adapter, int(channel_id), limit=30)
        bot = stack.adapter._client.user
        sections = [
            m for m in history
            if m.author == bot and m.content and "Section" in m.content
        ]
        assert len(sections) >= 3, f"expected >=3 chunks, got {len(sections)}"
```

- [ ] **Step 2: Verify it skips cleanly without credentials**

Run: `env -u DISCORD_BOT_TOKEN -u DISCORD_TEST_CHANNEL uv run pytest -m live tests/live/test_discord_live.py -v`
Expected: all tests SKIPPED with "Missing env vars: DISCORD_BOT_TOKEN, DISCORD_TEST_CHANNEL".

- [ ] **Step 3: Lint**

Run: `uv run ruff check tests/live/test_discord_live.py && uv run ruff format tests/live/test_discord_live.py`
Expected: clean.

- [ ] **Step 4: Commit**

```bash
git add tests/live/test_discord_live.py
git commit -m "test(live): multitenant Discord synthetic-inbound round-trip"
```

---

## Task 4: Add CI jobs

**Files:**
- Modify: `.github/workflows/test.yml`

- [ ] **Step 1: Append two jobs after `live-session-handling`**

Add to `.github/workflows/test.yml` (sibling of the existing `live-*` jobs):

```yaml
  live-slack:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v4
        with:
          enable-cache: true
      - name: Set up Python
        run: uv python install 3.12
      - name: Install dependencies
        run: uv sync
      - name: Run live Slack tests
        run: uv run pytest -m live tests/live/test_slack_live.py -v
        env:
          SLACK_BOT_TOKEN: ${{ secrets.SLACK_BOT_TOKEN }}
          SLACK_APP_TOKEN: ${{ secrets.SLACK_APP_TOKEN }}
          SLACK_USER_TOKEN: ${{ secrets.SLACK_USER_TOKEN }}

  live-discord:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v4
        with:
          enable-cache: true
      - name: Set up Python
        run: uv python install 3.12
      - name: Install dependencies
        run: uv sync
      - name: Run live Discord tests
        run: uv run pytest -m live tests/live/test_discord_live.py -v
        env:
          DISCORD_BOT_TOKEN: ${{ secrets.DISCORD_BOT_TOKEN }}
          DISCORD_TEST_CHANNEL: ${{ secrets.DISCORD_TEST_CHANNEL }}
```

- [ ] **Step 2: Validate YAML parses**

Run: `uv run python -c "import yaml; yaml.safe_load(open('.github/workflows/test.yml')); print('ok')"`
Expected: prints `ok`.

- [ ] **Step 3: Commit**

```bash
git add .github/workflows/test.yml
git commit -m "ci: add live-slack and live-discord jobs"
```

---

## Task 5: Full verification & docs note

**Files:**
- Modify: `docs/multitenancy.md` (append a short "Live tests" note)

- [ ] **Step 1: Run the whole non-live suite + lint (no regressions)**

Run: `uv run pytest -q -m 'not live' && uv run ruff check gateway/ tests/ && uv run ruff format --check gateway/ tests/`
Expected: all pass, ruff clean.

- [ ] **Step 2: Confirm both live files skip cleanly with no creds**

Run: `uv run pytest -m live tests/live/test_slack_live.py tests/live/test_discord_live.py -v`
Expected: every test SKIPPED (assuming no live creds in the shell), exit code 0.

- [ ] **Step 3: Append a Live-tests note to `docs/multitenancy.md`**

Add this section at the end of `docs/multitenancy.md`:

```markdown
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

CI runs them as the `live-slack` / `live-discord` jobs, gated on repo secrets.
```

- [ ] **Step 4: Commit**

```bash
git add docs/multitenancy.md
git commit -m "docs: note multitenant live tests for Slack/Discord"
```

---

## Self-Review notes

- **Spec coverage:** conftest scaffolding (Task 1) ✓; Slack full enrollment + round-trip + feature tests (Task 2) ✓; Discord synthetic inbound + unlinked-rejected + feature tests (Task 3) ✓; CI jobs (Task 4) ✓; skip-path/lint/docs validation (Task 5) ✓.
- **Identity assertion** uses `sent_calls[-1]["end_user_id"] == "live-user"` consistently; recording wrapper sets `end_user_id` on both paths.
- **Channel naming:** default accounts → `adapter.name == "slack"` / `"discord"`; links seeded under the bare name, matching inbound `msg.channel`. Consistent with the post-PR resolution rules.
- **Lifecycle:** `LiveStack.aclose()` calls `router.stop_all()` (stops adapter + closes A2A client) then `engine.dispose()`; tests call it in `finally`.
