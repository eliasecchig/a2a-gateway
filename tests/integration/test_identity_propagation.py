"""Phase 3: identity propagation into A2A metadata + enrollment prompt."""

from __future__ import annotations

import pytest
import respx
from httpx import Response

from gateway.core.a2a_client import A2AClient
from gateway.core.identity import IdentityResolver, ResolvedUser
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.types import InboundMessage
from tests.helpers.fake_a2a import captured_a2a_metadata
from tests.helpers.mock_adapter import MockAdapter

A2A_URL = "http://localhost:8001"


def _ok_response(text: str = "agent reply", context_id: str = "c1"):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "task": {
                "id": "t1",
                "contextId": context_id,
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": text}]}],
            }
        },
    }


def _msg(sender_id: str = "12345", text: str = "hi", channel: str = "test"):
    return InboundMessage(
        channel=channel,
        sender_id=sender_id,
        sender_name="Alice",
        text=text,
        conversation_id=sender_id,
    )


class _FakeLinkedResolver:
    """Multitenant-mode stand-in: chat_id 'chat-1' → a2a_user_id 'alice'."""

    def __init__(self) -> None:
        self.links: dict[str, ResolvedUser] = {
            "chat-1": ResolvedUser("alice", display_name="Alice"),
            "chat-2": ResolvedUser("bob", display_name="Bob"),
        }

    async def resolve_inbound(self, channel: str, chat_id: str):
        return self.links.get(chat_id)

    async def resolve_outbound(self, channel: str, a2a_user_id: str):
        return None

    def is_required(self) -> bool:
        return True


@pytest.mark.asyncio
class TestIdentityPropagation:
    @respx.mock
    async def test_single_user_mode_sends_chat_id_as_end_user(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_ok_response()))
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            backoff_config=BackoffConfig(max_retries=0),
            user_resolver=IdentityResolver(),
        )
        router.register(MockAdapter())

        await router._handle_inner(_msg(sender_id="12345"))

        meta = captured_a2a_metadata(route)
        assert meta.get("gateway/end_user_id") == "12345"
        assert meta.get("gateway/channel") == "test"
        await client.close()

    @respx.mock
    async def test_multitenant_mode_sends_resolved_user_id(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_ok_response()))
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            backoff_config=BackoffConfig(max_retries=0),
            user_resolver=_FakeLinkedResolver(),
        )
        router.register(MockAdapter())

        await router._handle_inner(_msg(sender_id="chat-1"))

        meta = captured_a2a_metadata(route)
        # The agent sees the stable A2A id, not the raw Telegram chat_id.
        assert meta.get("gateway/end_user_id") == "alice"
        await client.close()

    @respx.mock
    async def test_unlinked_user_gets_enrollment_prompt_and_no_a2a_call(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_ok_response()))
        client = A2AClient(A2A_URL)
        adapter = MockAdapter()
        router = Router(
            client,
            backoff_config=BackoffConfig(max_retries=0),
            user_resolver=_FakeLinkedResolver(),
            enrollment_url="https://app.example.com/connect",
        )
        router.register(adapter)

        await router._handle_inner(_msg(sender_id="not-linked"))

        # A2A was never called.
        assert route.call_count == 0
        # The user got a helpful reply.
        assert len(adapter.sent) == 1
        sent = adapter.sent[0]
        assert "https://app.example.com/connect" in sent.text
        assert sent.recipient_id == "not-linked"
        await client.close()

    @respx.mock
    async def test_two_users_same_group_get_different_contexts(self):
        """Session key derives from a2a_user_id, not just conversation_id,
        so a shared group chat doesn't collapse two users' contexts."""
        respx.post(A2A_URL).mock(
            return_value=Response(200, json=_ok_response(context_id="ctx-fresh"))
        )
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            backoff_config=BackoffConfig(max_retries=0),
            user_resolver=_FakeLinkedResolver(),
        )
        router.register(MockAdapter())

        alice = InboundMessage(
            channel="test",
            sender_id="chat-1",
            sender_name="A",
            text="hi",
            conversation_id="group-1",
        )
        bob = InboundMessage(
            channel="test",
            sender_id="chat-2",
            sender_name="B",
            text="hi",
            conversation_id="group-1",
        )
        await router._handle_inner(alice)
        await router._handle_inner(bob)

        # Two distinct sessions.
        from gateway.core.session import session_key_for

        assert session_key_for(alice) != session_key_for(bob)
        await client.close()
