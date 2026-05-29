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
POLL_TRIES = 12


async def _dm_history(user_client: AsyncWebClient, dm_id: str) -> list[dict]:
    resp = await user_client.conversations_history(channel=dm_id, limit=15)
    return resp.get("messages", [])


async def _wait_for_bot_reply(
    user_client: AsyncWebClient, dm_id: str, needle: str, after_ts: str = "0"
) -> str | None:
    for _ in range(POLL_TRIES):
        await asyncio.sleep(POLL_S)
        for m in await _dm_history(user_client, dm_id):
            if (
                m.get("ts", "0") > after_ts
                and m.get("bot_id")
                and needle in m.get("text", "")
            ):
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
        posted = await user_client.chat_postMessage(
            channel=dm_id, text=f"connect {token.token}"
        )
        linked_reply = await _wait_for_bot_reply(
            user_client, dm_id, "Linked", after_ts=posted["ts"]
        )
        assert linked_reply is not None, "enrollment did not produce a Linked reply"

        try:
            yield stack, user_client, dm_id
        finally:
            await stack.aclose()

    async def test_enrollment_and_round_trip(self, linked):
        stack, user_client, dm_id = linked
        posted = await user_client.chat_postMessage(channel=dm_id, text="live-test-ping")
        reply = await _wait_for_bot_reply(
            user_client, dm_id, "ECHO:", after_ts=posted["ts"]
        )
        assert reply is not None, "no ECHO reply after linking"
        assert "live-test-ping" in reply
        assert stack.sent_calls, "no A2A call recorded"
        assert stack.sent_calls[-1]["end_user_id"] == A2A_USER

    async def test_file_attachment(self, linked):
        _stack, user_client, dm_id = linked
        posted = await user_client.chat_postMessage(channel=dm_id, text="/file please")
        for _ in range(POLL_TRIES):
            await asyncio.sleep(POLL_S)
            files = [
                m
                for m in await _dm_history(user_client, dm_id)
                if m.get("ts", "0") > posted["ts"] and m.get("bot_id") and m.get("files")
            ]
            if files:
                assert files[0]["files"][0]["name"] == "test.png"
                return
        pytest.fail("no file attachment delivered")

    async def test_long_message_chunking(self, linked):
        _stack, user_client, dm_id = linked
        posted = await user_client.chat_postMessage(channel=dm_id, text="/long")
        for _ in range(POLL_TRIES):
            await asyncio.sleep(POLL_S)
            sections = [
                m
                for m in await _dm_history(user_client, dm_id)
                if m.get("ts", "0") > posted["ts"]
                and m.get("bot_id")
                and "Section" in m.get("text", "")
            ]
            if len(sections) >= 2:
                return
        pytest.fail("expected chunked response (>=2 messages)")

    async def test_markdown_formatting(self, linked):
        _stack, user_client, dm_id = linked
        posted = await user_client.chat_postMessage(channel=dm_id, text="/markdown")
        text = await _wait_for_bot_reply(
            user_client, dm_id, "bold", after_ts=posted["ts"]
        )
        assert text is not None, "no markdown reply"
        assert "*bold text*" in text
        assert "```" in text
