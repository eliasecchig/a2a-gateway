from __future__ import annotations

import pytest

from gateway.core.simple_channel import SimpleChannel
from gateway.core.types import InboundMessage, OutboundMessage


class StubChannel(SimpleChannel):
    channel_type = "stub"

    def __init__(self, account_id: str = "default") -> None:
        super().__init__(account_id=account_id)
        self.sent: list[OutboundMessage] = []

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        return "msg-1"


class TestSimpleChannel:
    async def test_dispatch_calls_on_message(self):
        from unittest.mock import AsyncMock

        ch = StubChannel()
        mock = AsyncMock()
        ch.on_message = mock
        inbound = InboundMessage(
            channel="stub",
            sender_id="u1",
            sender_name="Alice",
            text="hi",
        )
        await ch.dispatch(inbound)
        mock.assert_called_once_with(inbound)

    async def test_send_raises_not_implemented_on_base(self):
        ch = SimpleChannel()
        msg = OutboundMessage(
            channel="test",
            recipient_id="user-1",
            text="hello",
        )
        with pytest.raises(NotImplementedError):
            await ch.send(msg)
