"""G3: router-level ``connect <token>`` enrollment for channels without a
native command system (Slack, Discord, WhatsApp, Email, Google Chat)."""

from __future__ import annotations

import pytest
import respx
from httpx import Response

from gateway.core.a2a_client import A2AClient
from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.types import InboundMessage
from gateway.core.user_links import DbUserResolver, UserLinkStore
from tests.helpers.mock_adapter import MockAdapter

A2A_URL = "http://localhost:8001"


def _a2a_ok():
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "task": {
                "id": "t1",
                "contextId": "c1",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": "reply"}]}],
            }
        },
    }


@pytest.fixture
async def store_and_resolver(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    await create_all(engine)
    factory = make_session_factory(engine)
    store = UserLinkStore(factory)
    resolver = DbUserResolver(factory)
    yield store, resolver
    await engine.dispose()


def _make_router(resolver):
    client = A2AClient(A2A_URL)
    router = Router(
        client,
        backoff_config=BackoffConfig(max_retries=0),
        user_resolver=resolver,
    )
    return router, client


@pytest.mark.asyncio
@respx.mock
async def test_connect_prefix_links_user_in_dm(store_and_resolver):
    """A user typing ``connect <token>`` in a DM links them up."""
    store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    a2a_route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    # Mint a token out-of-band (as the admin API would).
    minted = await store.mint_token("alice", "slack", 600, display_name="Alice")

    # User sends `connect <token>` from Slack chat "U-alice".
    await router._handle_inner(
        InboundMessage(
            channel="slack",
            sender_id="U-alice",
            sender_name="Alice",
            text=f"connect {minted.token}",
            conversation_id="U-alice",
        )
    )

    # The link now exists.
    link = await store.lookup_by_chat("slack", "U-alice")
    assert link is not None
    assert link.a2a_user_id == "alice"

    # The user got a friendly confirmation.
    assert len(adapter.sent) == 1
    assert "Linked" in adapter.sent[0].text

    # The pipeline did NOT forward this to A2A.
    assert a2a_route.call_count == 0
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_connect_is_case_insensitive_and_tolerates_whitespace(
    store_and_resolver,
):
    store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    minted = await store.mint_token("alice", "slack", 600)
    await router._handle_inner(
        InboundMessage(
            channel="slack",
            sender_id="U-alice",
            sender_name="Alice",
            text=f"   CONNECT  {minted.token}   ",
            conversation_id="U-alice",
        )
    )
    assert (await store.lookup_by_chat("slack", "U-alice")) is not None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_connect_in_group_is_refused(store_and_resolver):
    """Magic-prefix in a group chat must NOT link — same rule as
    Telegram /start."""
    store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    minted = await store.mint_token("alice", "slack", 600)
    await router._handle_inner(
        InboundMessage(
            channel="slack",
            sender_id="U-alice",
            sender_name="Alice",
            text=f"connect {minted.token}",
            conversation_id="C-group",
            is_group=True,
        )
    )
    # No link written.
    assert (await store.lookup_by_chat("slack", "U-alice")) is None
    # Token NOT consumed.
    claim = await store.consume_token(minted.token)
    assert claim.a2a_user_id == "alice"
    # User got a refusal.
    assert any("direct chat" in m.text for m in adapter.sent)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_invalid_token_gets_friendly_reply_not_a2a_call(store_and_resolver):
    _, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    a2a_route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    await router._handle_inner(
        InboundMessage(
            channel="slack",
            sender_id="U-alice",
            sender_name="Alice",
            text="connect not-a-real-token",
            conversation_id="U-alice",
        )
    )
    # Did NOT go to A2A.
    assert a2a_route.call_count == 0
    # Got a friendly error.
    assert any("invalid or expired" in m.text for m in adapter.sent)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_normal_message_still_routes_to_a2a(store_and_resolver):
    """A regular message (not starting with ``connect``) must NOT be
    intercepted — it should go through identity resolution as usual."""
    store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    a2a_route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    # Pre-link alice.
    m = await store.mint_token("alice", "slack", 600)
    await store.upsert_link(await store.consume_token(m.token), chat_id="U-alice")

    await router._handle_inner(
        InboundMessage(
            channel="slack",
            sender_id="U-alice",
            sender_name="Alice",
            text="hey agent, what's up?",
            conversation_id="U-alice",
        )
    )
    assert a2a_route.call_count == 1
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_connect_with_real_text_falls_through_to_a2a(store_and_resolver):
    """A linked user typing 'connect to the database please' is NOT an
    enrollment attempt — it should reach A2A like any other message
    (regression test for the magic-prefix false-positive concern)."""
    store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    a2a_route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    # Pre-link alice.
    m = await store.mint_token("alice", "slack", 600)
    await store.upsert_link(await store.consume_token(m.token), chat_id="U-alice")

    for text in [
        "connect to the database please",
        "connect me",
        "connect ABC DEF",  # two-word "token" — not enrollment
        "connect short",    # too short to be a real token
    ]:
        await router._handle_inner(
            InboundMessage(
                channel="slack",
                sender_id="U-alice",
                sender_name="Alice",
                text=text,
                conversation_id="U-alice",
            )
        )

    # All four messages reached A2A; none were intercepted.
    assert a2a_route.call_count == 4
    # And no enrollment-confirmation replies were sent.
    assert not any("Linked" in m.text for m in adapter.sent)
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_enrollment_is_rate_limited_per_sender(store_and_resolver):
    """Beyond the per-minute cap, further `connect <token>` attempts
    get a 'too many attempts' reply and do NOT touch the store."""
    _store, resolver = store_and_resolver
    router, client = _make_router(resolver)
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_ok()))

    bogus = "A" * 32  # token-shaped but not a real token
    # Send max + 2 attempts. None will succeed (token is bogus); we just
    # want to confirm the rate limiter kicks in past the max.
    for _ in range(router._ENROLLMENT_RATE_MAX + 2):
        await router._handle_inner(
            InboundMessage(
                channel="slack",
                sender_id="U-spam",
                sender_name="S",
                text=f"connect {bogus}",
                conversation_id="U-spam",
            )
        )

    # Last 2 attempts should have gotten the rate-limit reply.
    rate_replies = [m for m in adapter.sent if "Too many" in m.text]
    assert len(rate_replies) == 2
    await client.close()


@pytest.mark.asyncio
async def test_connect_prefix_is_noop_in_single_user_mode():
    """In single-user mode (IdentityResolver, no link store), a message
    starting with ``connect`` should NOT be intercepted — it's just
    regular text the user happens to be sending."""
    # Use IdentityResolver (the default — no link store attached).
    client = A2AClient(A2A_URL)
    router = Router(client, backoff_config=BackoffConfig(max_retries=0))
    adapter = MockAdapter(channel_name="slack")
    router.register(adapter)
    with respx.mock:
        a2a_route = respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_ok())
        )
        await router._handle_inner(
            InboundMessage(
                channel="slack",
                sender_id="U-alice",
                sender_name="Alice",
                text="connect to the database please",
                conversation_id="U-alice",
            )
        )
        # The message went through to A2A as normal.
        assert a2a_route.call_count == 1
    await client.close()
