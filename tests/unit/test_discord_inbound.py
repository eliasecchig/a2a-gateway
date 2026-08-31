# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import pytest
from unittest.mock import AsyncMock, MagicMock
import discord
from gateway.channels.discord import DiscordAdapter
from gateway.core.types import InboundMessage


@pytest.mark.asyncio
async def test_discord_on_message_mention_stripping_and_auto_threading():
    adapter = DiscordAdapter(bot_token="fake-token")
    dispatched_msgs: list[InboundMessage] = []

    async def _on_msg(msg: InboundMessage):
        dispatched_msgs.append(msg)

    adapter.on_message = _on_msg

    # Mock client user on connection
    bot_user = MagicMock(spec=discord.ClientUser)
    bot_user.id = 9999
    bot_user.mentioned_in = MagicMock(return_value=True)
    adapter._client._connection.user = bot_user

    # Mock top-level text channel message
    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.id = 12345
    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.id = 54321

    mock_thread = MagicMock(spec=discord.Thread)
    mock_thread.id = 67890

    mock_msg = MagicMock(spec=discord.Message)
    mock_msg.author = MagicMock()
    mock_msg.author.id = 1111
    mock_msg.author.display_name = "Alan"
    mock_msg.author.bot = False
    mock_msg.channel = mock_channel
    mock_msg.guild = mock_guild
    mock_msg.id = 8888
    mock_msg.content = "<@!9999> build auth service"
    mock_msg.attachments = []
    mock_msg.create_thread = AsyncMock(return_value=mock_thread)

    await adapter._client.on_message(mock_msg)

    # Verify thread was created
    mock_msg.create_thread.assert_awaited_once()
    assert mock_msg.create_thread.call_args[1]["name"] == "🎯 build auth service"

    # Verify dispatched message
    assert len(dispatched_msgs) == 1
    inbound = dispatched_msgs[0]
    assert inbound.text == "build auth service"
    assert inbound.is_mention is True
    assert inbound.conversation_id == "67890"  # Set to thread id
    assert inbound.thread_id == "67890"


@pytest.mark.asyncio
async def test_discord_in_thread_followup_message():
    adapter = DiscordAdapter(bot_token="fake-token")
    dispatched_msgs: list[InboundMessage] = []

    async def _on_msg(msg: InboundMessage):
        dispatched_msgs.append(msg)

    adapter.on_message = _on_msg

    bot_user = MagicMock(spec=discord.ClientUser)
    bot_user.id = 9999
    bot_user.mentioned_in = MagicMock(return_value=False)
    adapter._client._connection.user = bot_user

    # Mock inside-thread message
    mock_thread = MagicMock(spec=discord.Thread)
    mock_thread.id = 67890
    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.id = 54321

    mock_msg = MagicMock(spec=discord.Message)
    mock_msg.author = MagicMock()
    mock_msg.author.id = 1111
    mock_msg.author.display_name = "Alan"
    mock_msg.author.bot = False
    mock_msg.channel = mock_thread
    mock_msg.guild = mock_guild
    mock_msg.id = 8889
    mock_msg.content = "Here are the additional requirements"
    mock_msg.attachments = []

    await adapter._client.on_message(mock_msg)

    assert len(dispatched_msgs) == 1
    inbound = dispatched_msgs[0]
    assert inbound.text == "Here are the additional requirements"
    # Inside thread, message is treated as part of active context
    assert inbound.is_mention is True
    assert inbound.conversation_id == "67890"
    assert inbound.thread_id == "67890"
