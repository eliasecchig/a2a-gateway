from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from gateway.channels.discord import DiscordAdapter
from gateway.channels.email import EmailAdapter
from gateway.channels.telegram import TelegramAdapter
from gateway.channels.whatsapp import WhatsAppAdapter
from gateway.core.channel import ChannelAdapter
from gateway.core.simple_channel import SimpleChannel
from gateway.core.types import InboundMessage, OutboundMessage


class _ContractStubChannel(SimpleChannel):
    channel_type = "contract_stub"

    async def send(self, message: OutboundMessage) -> str | None:
        return None


def _make_adapters() -> list[tuple[str, ChannelAdapter]]:
    adapters: list[tuple[str, ChannelAdapter]] = []

    adapters.append(("contract_stub", _ContractStubChannel()))

    adapters.append(("email", EmailAdapter()))

    adapters.append(
        (
            "whatsapp",
            WhatsAppAdapter(
                access_token="fake",
                phone_number_id="123",
                verify_token="tok",
                app_secret="secret",
            ),
        )
    )

    with patch("gateway.channels.slack.AsyncApp"):
        from gateway.channels.slack import SlackAdapter

        adapters.append(
            (
                "slack",
                SlackAdapter(bot_token="xoxb-fake", app_token="xapp-fake"),
            )
        )

    with patch(
        "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
    ):
        from gateway.channels.google_chat import GoogleChatAdapter

        adapters.append(
            (
                "google_chat",
                GoogleChatAdapter(
                    service_account_path="fake.json",
                    audience="https://example.com/webhooks/google-chat",
                ),
            )
        )

    with patch("gateway.channels.discord.discord.Client"):
        adapters.append(("discord", DiscordAdapter(bot_token="fake-discord-token")))

    adapters.append(("telegram", TelegramAdapter(bot_token="fake-telegram-token")))

    return adapters


@pytest.fixture(
    params=[
        "contract_stub",
        "email",
        "whatsapp",
        "slack",
        "google_chat",
        "discord",
        "telegram",
    ]
)
def adapter(request: pytest.FixtureRequest) -> ChannelAdapter:
    adapters = _make_adapters()
    lookup = dict(adapters)
    return lookup[request.param]


class TestChannelContract:
    def test_is_channel_adapter(self, adapter: ChannelAdapter):
        assert isinstance(adapter, ChannelAdapter)

    def test_name_returns_string(self, adapter: ChannelAdapter):
        assert isinstance(adapter.name, str)
        assert len(adapter.name) > 0

    def test_has_start_method(self, adapter: ChannelAdapter):
        assert asyncio.iscoroutinefunction(adapter.start)

    def test_has_stop_method(self, adapter: ChannelAdapter):
        assert asyncio.iscoroutinefunction(adapter.stop)

    def test_has_send_method(self, adapter: ChannelAdapter):
        assert asyncio.iscoroutinefunction(adapter.send)

    def test_on_message_settable(self, adapter: ChannelAdapter):
        assert adapter.on_message is None
        adapter.on_message = AsyncMock()
        assert adapter.on_message is not None
        adapter.on_message = None

    @pytest.mark.asyncio
    async def test_dispatch_calls_on_message(self, adapter: ChannelAdapter):
        mock = AsyncMock()
        adapter.on_message = mock
        msg = InboundMessage(
            channel=adapter.name,
            sender_id="u1",
            sender_name="Test",
            text="hello",
        )
        await adapter.dispatch(msg)
        mock.assert_called_once_with(msg)

    @pytest.mark.asyncio
    async def test_dispatch_noop_when_no_callback(self, adapter: ChannelAdapter):
        adapter.on_message = None
        msg = InboundMessage(
            channel=adapter.name,
            sender_id="u1",
            sender_name="Test",
            text="hello",
        )
        await adapter.dispatch(msg)

    def test_email_default_name(self):
        adapter = EmailAdapter()
        assert adapter.name == "email"

    def test_email_custom_account_name(self):
        adapter = EmailAdapter(account_id="support")
        assert adapter.name == "email:support"

    def test_whatsapp_default_name(self):
        adapter = WhatsAppAdapter(
            access_token="x", phone_number_id="1", verify_token="t", app_secret="s"
        )
        assert adapter.name == "whatsapp"

    def test_whatsapp_custom_account_name(self):
        adapter = WhatsAppAdapter(
            access_token="x",
            phone_number_id="1",
            verify_token="t",
            app_secret="s",
            account_id="biz",
        )
        assert adapter.name == "whatsapp:biz"

    def test_slack_default_name(self):
        with patch("gateway.channels.slack.AsyncApp"):
            from gateway.channels.slack import SlackAdapter

            adapter = SlackAdapter(bot_token="xoxb-x", app_token="xapp-x")
            assert adapter.name == "slack"

    def test_slack_custom_account_name(self):
        with patch("gateway.channels.slack.AsyncApp"):
            from gateway.channels.slack import SlackAdapter

            adapter = SlackAdapter(
                bot_token="xoxb-x", app_token="xapp-x", account_id="ws_a"
            )
            assert adapter.name == "slack:ws_a"

    def test_google_chat_default_name(self):
        with patch(
            "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
        ):
            from gateway.channels.google_chat import GoogleChatAdapter

            adapter = GoogleChatAdapter(
                service_account_path="fake.json",
                audience="https://example.com/webhooks/google-chat",
            )
            assert adapter.name == "google_chat"

    def test_google_chat_custom_account_name(self):
        with patch(
            "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
        ):
            from gateway.channels.google_chat import GoogleChatAdapter

            adapter = GoogleChatAdapter(
                service_account_path="fake.json",
                audience="https://example.com/webhooks/google-chat",
                account_id="org1",
            )
            assert adapter.name == "google_chat:org1"

    def test_simple_channel_default_name(self):
        ch = _ContractStubChannel()
        assert ch.name == "contract_stub"

    def test_simple_channel_custom_account_name(self):
        ch = _ContractStubChannel(account_id="custom")
        assert ch.name == "contract_stub:custom"

    def test_discord_default_name(self):
        with patch("gateway.channels.discord.discord.Client"):
            adapter = DiscordAdapter(bot_token="fake")
            assert adapter.name == "discord"

    def test_discord_custom_account_name(self):
        with patch("gateway.channels.discord.discord.Client"):
            adapter = DiscordAdapter(bot_token="fake", account_id="prod")
            assert adapter.name == "discord:prod"

    def test_telegram_default_name(self):
        adapter = TelegramAdapter(bot_token="fake")
        assert adapter.name == "telegram"

    def test_telegram_custom_account_name(self):
        adapter = TelegramAdapter(bot_token="fake", account_id="prod")
        assert adapter.name == "telegram:prod"
