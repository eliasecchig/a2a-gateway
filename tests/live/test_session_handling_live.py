"""Live verification of the session-handling fixes against the echo agent.

Boots no extra services — reuses the session-scoped `echo_agent` fixture
from conftest.py. Each test exercises one fix end-to-end through a real
A2A wire round-trip:

  - Thread/topic in session key  → two threads in the same conversation
    receive distinct A2A contexts.
  - Group sender attribution     → debounced multi-sender flush is
    prefixed with sender names.
  - Push context_id round-trip   → context_id supplied via push metadata
    is forwarded on the next inbound's A2A request.

The LRU cap is not covered here — exercising it needs 10k+ sessions and
is fully tested in tests/unit/test_session.py.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from a2a.types import Message, Part, Role

from gateway.core.a2a_client import A2AClient
from gateway.core.debounce import DebounceConfig
from gateway.core.push_a2a import (
    CHANNEL_KEY,
    CONTEXT_ID_KEY,
    CONVERSATION_KEY,
    RECIPIENT_KEY,
    GatewayPushExecutor,
)
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.simple_channel import SimpleChannel
from gateway.core.types import InboundMessage, OutboundMessage

DEBOUNCE_WINDOW_MS = 150
FLUSH_WAIT_S = 0.3


class CapturingChannel(SimpleChannel):
    channel_type = "test"

    def __init__(self) -> None:
        super().__init__(account_id="default")
        self.sent: list[OutboundMessage] = []

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        return f"mid-{len(self.sent)}"


def _make_router(
    echo_agent_url: str,
) -> tuple[Router, CapturingChannel, list[dict[str, str | None]]]:
    """Build a Router pointed at the echo agent, with a recording wrapper
    around A2AClient.send_message so tests can assert what the gateway
    actually forwarded.
    """
    client = A2AClient(echo_agent_url)
    sent_calls: list[dict[str, str | None]] = []
    original = client.send_message

    async def recording(
        text,
        context_id=None,
        task_id=None,
        *,
        end_user_id=None,
        channel=None,
    ):
        sent_calls.append(
            {
                "text": text,
                "context_id": context_id,
                "task_id": task_id,
                "end_user_id": end_user_id,
                "channel": channel,
            }
        )
        return await original(
            text,
            context_id=context_id,
            task_id=task_id,
            end_user_id=end_user_id,
            channel=channel,
        )

    client.send_message = recording  # type: ignore[method-assign]

    router = Router(
        client,
        debounce_config=DebounceConfig(window_ms=DEBOUNCE_WINDOW_MS, max_messages=10),
        backoff_config=BackoffConfig(max_retries=0),
    )
    adapter = CapturingChannel()
    router.register(adapter, context_enabled=False)
    return router, adapter, sent_calls


@pytest.mark.live
class TestSessionHandlingLive:
    async def test_threads_in_same_conversation_hold_distinct_contexts(self, echo_agent):
        router, adapter, sent_calls = _make_router(echo_agent)
        await router.start_all()
        try:
            base = {
                "channel": "test",
                "sender_id": "U1",
                "sender_name": "alice",
                "conversation_id": "C-threads",
            }
            await adapter.on_message(
                InboundMessage(text="first A", thread_id="T-A", **base)
            )
            await adapter.on_message(
                InboundMessage(text="first B", thread_id="T-B", **base)
            )
            await asyncio.sleep(FLUSH_WAIT_S)

            # Both first messages are session-fresh: no contextId in request.
            assert sent_calls[0]["context_id"] is None
            assert sent_calls[1]["context_id"] is None

            # Each thread now has its own context_id from the agent.
            # Keys are identity-namespaced (sender U1 differs from the
            # C-threads conversation), so the form is conv#user:thread.
            ctx_a = (await router._session_store.get("test:C-threads#U1:T-A")).context_id
            ctx_b = (await router._session_store.get("test:C-threads#U1:T-B")).context_id
            assert ctx_a and ctx_b
            assert ctx_a != ctx_b

            # Follow-up on thread A reuses ctx_a, not ctx_b.
            sent_calls.clear()
            await adapter.on_message(
                InboundMessage(text="follow A", thread_id="T-A", **base)
            )
            await asyncio.sleep(FLUSH_WAIT_S)
            assert sent_calls[0]["context_id"] == ctx_a
        finally:
            await router.stop_all()

    async def test_group_chat_multi_sender_attribution(self, echo_agent):
        router, adapter, sent_calls = _make_router(echo_agent)
        await router.start_all()
        try:
            base = {
                "channel": "test",
                "conversation_id": "C-group",
                "thread_id": None,
                "is_group": True,
            }
            await adapter.on_message(
                InboundMessage(sender_id="U1", sender_name="alice", text="hi all", **base)
            )
            await adapter.on_message(
                InboundMessage(sender_id="U2", sender_name="bob", text="hey", **base)
            )
            await asyncio.sleep(FLUSH_WAIT_S * 2)

            # One coalesced A2A call with sender-prefixed text.
            assert len(sent_calls) == 1
            assert sent_calls[0]["text"] == "alice: hi all\nbob: hey"

            # Echo agent reflects the prefixed text back to the channel.
            assert len(adapter.sent) == 1
            assert "alice: hi all" in adapter.sent[0].text
            assert "bob: hey" in adapter.sent[0].text
        finally:
            await router.stop_all()

    async def test_push_context_id_round_trip(self, echo_agent):
        router, adapter, sent_calls = _make_router(echo_agent)
        await router.start_all()
        try:
            executor = GatewayPushExecutor(router)
            push_msg = Message(
                message_id="push-live-1",
                role=Role.ROLE_USER,
                parts=[Part(text="agent kicks off with context X")],
                metadata={
                    CHANNEL_KEY: "test",
                    RECIPIENT_KEY: "U99",
                    CONVERSATION_KEY: "C-push",
                    CONTEXT_ID_KEY: "ctx-from-agent",
                },
            )
            ctx_mock = AsyncMock()
            ctx_mock.message = push_msg
            ctx_mock.context_id = None
            ctx_mock.task_id = None
            await executor.execute(ctx_mock, AsyncMock())

            # Push bound the context against the destination's session key.
            # The key is identity-namespaced (recipient U99 differs from the
            # C-push conversation), matching what the inbound reply computes.
            assert (
                await router._session_store.get("test:C-push#U99")
            ).context_id == "ctx-from-agent"

            # User's reply on the same conversation must carry ctx-from-agent
            # to the A2A server.
            sent_calls.clear()
            await adapter.on_message(
                InboundMessage(
                    channel="test",
                    sender_id="U99",
                    sender_name="user",
                    text="user replies after push",
                    conversation_id="C-push",
                )
            )
            await asyncio.sleep(FLUSH_WAIT_S)
            assert sent_calls[0]["context_id"] == "ctx-from-agent"
        finally:
            await router.stop_all()
