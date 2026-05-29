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
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path

import discord
import pytest
from discord.utils import utcnow

from gateway.channels.discord import DiscordAdapter
from gateway.core.chunking import ChunkConfig
from gateway.core.types import InboundMessage
from tests.live.conftest import (
    LiveStack,
    build_multitenant_stack,
    require_env,
    seed_link,
)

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


async def _channel_history(
    adapter: DiscordAdapter,
    channel_id: int,
    *,
    after: datetime | None = None,
    limit: int = 30,
) -> list[discord.Message]:
    channel = adapter._client.get_channel(channel_id)
    assert channel and isinstance(channel, discord.abc.Messageable)
    return [m async for m in channel.history(limit=limit, after=after)]


@pytest.mark.live
class TestDiscordMultitenantLive:
    @pytest.fixture
    async def stack_env(
        self, echo_agent: str, tmp_path: Path
    ) -> AsyncIterator[tuple[LiveStack, dict[str, str]]]:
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

    async def test_linked_round_trip(self, stack_env) -> None:
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        marker = utcnow()
        await stack.adapter.on_message(
            _inbound(channel_id, LINKED_SENDER, "live-test-ping")
        )

        assert stack.sent_calls, "no A2A call recorded"
        assert stack.sent_calls[-1]["end_user_id"] == A2A_USER

        await asyncio.sleep(3.0)
        history = await _channel_history(stack.adapter, int(channel_id), after=marker)
        bot = stack.adapter._client.user
        echoes = [
            m for m in history if m.author == bot and m.content and "ECHO:" in m.content
        ]
        assert echoes and "live-test-ping" in echoes[0].content

    async def test_unlinked_sender_rejected(self, stack_env) -> None:
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]

        await stack.adapter.on_message(
            _inbound(channel_id, "unlinked-sender-xyz", "should not reach agent")
        )

        # An enrollment-prompt message IS posted to the channel here (harmless
        # to other tests); we only assert no A2A call happened.
        assert stack.sent_calls == []

    async def test_file_attachment(self, stack_env) -> None:
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        marker = utcnow()
        await stack.adapter.on_message(_inbound(channel_id, LINKED_SENDER, "/file go"))

        await asyncio.sleep(3.0)
        history = await _channel_history(stack.adapter, int(channel_id), after=marker)
        bot = stack.adapter._client.user
        files = [m for m in history if m.author == bot and len(m.attachments) > 0]
        assert files, "no file attachment delivered to channel"

    async def test_long_message_chunking(self, stack_env) -> None:
        stack, env = stack_env
        channel_id = env["DISCORD_TEST_CHANNEL"]
        await seed_link(stack.store, A2A_USER, "discord", LINKED_SENDER)

        marker = utcnow()
        await stack.adapter.on_message(_inbound(channel_id, LINKED_SENDER, "/long"))

        await asyncio.sleep(4.0)
        history = await _channel_history(stack.adapter, int(channel_id), after=marker)
        bot = stack.adapter._client.user
        sections = [
            m for m in history if m.author == bot and m.content and "Section" in m.content
        ]
        assert len(sections) >= 3, f"expected >=3 chunks, got {len(sections)}"
