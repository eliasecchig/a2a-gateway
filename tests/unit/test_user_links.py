"""Unit tests for UserLinkStore + DbUserResolver."""

from __future__ import annotations

import asyncio

import pytest

from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.user_links import (
    DbUserResolver,
    TokenInvalid,
    UserLinkStore,
)


@pytest.fixture
async def store(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    await create_all(engine)
    factory = make_session_factory(engine)
    yield UserLinkStore(factory)
    await engine.dispose()


async def test_mint_and_consume_token(store):
    minted = await store.mint_token(
        a2a_user_id="alice", channel="telegram", ttl_seconds=600
    )
    assert minted.token
    claim = await store.consume_token(minted.token)
    assert claim.a2a_user_id == "alice"
    assert claim.channel == "telegram"


async def test_consume_token_twice_fails(store):
    minted = await store.mint_token("alice", "telegram", 600)
    await store.consume_token(minted.token)
    with pytest.raises(TokenInvalid):
        await store.consume_token(minted.token)


async def test_consume_unknown_token_fails(store):
    with pytest.raises(TokenInvalid):
        await store.consume_token("does-not-exist")


async def test_expired_token_fails(store):
    minted = await store.mint_token("alice", "telegram", ttl_seconds=0)
    # ttl_seconds=0 → expires_at == created_at, instantly expired
    await asyncio.sleep(0.001)
    with pytest.raises(TokenInvalid):
        await store.consume_token(minted.token)


async def test_upsert_and_lookup_roundtrip(store):
    minted = await store.mint_token("alice", "telegram", 600, display_name="Alice")
    claim = await store.consume_token(minted.token)
    link = await store.upsert_link(claim, chat_id="555")

    assert link.a2a_user_id == "alice"
    assert link.chat_id == "555"
    assert link.display_name == "Alice"

    by_chat = await store.lookup_by_chat("telegram", "555")
    assert by_chat is not None
    assert by_chat.a2a_user_id == "alice"

    by_user = await store.lookup_by_user("telegram", "alice")
    assert by_user is not None
    assert by_user.chat_id == "555"


async def test_second_link_overwrites_first(store):
    # Alice links chat 111.
    m1 = await store.mint_token("alice", "telegram", 600)
    await store.upsert_link(await store.consume_token(m1.token), chat_id="111")
    # Alice re-runs /start from chat 222: old binding is replaced.
    m2 = await store.mint_token("alice", "telegram", 600)
    await store.upsert_link(await store.consume_token(m2.token), chat_id="222")

    by_user = await store.lookup_by_user("telegram", "alice")
    assert by_user is not None
    assert by_user.chat_id == "222"

    # The old chat_id no longer resolves to alice.
    by_old_chat = await store.lookup_by_chat("telegram", "111")
    assert by_old_chat is None


async def test_chat_steal_when_another_user_claims_it(store):
    # Alice owns chat 999.
    m1 = await store.mint_token("alice", "telegram", 600)
    await store.upsert_link(await store.consume_token(m1.token), chat_id="999")
    # Bob's /start from the SAME chat (someone shared the link) steals it.
    m2 = await store.mint_token("bob", "telegram", 600)
    await store.upsert_link(await store.consume_token(m2.token), chat_id="999")

    assert (await store.lookup_by_user("telegram", "alice")) is None
    by_chat = await store.lookup_by_chat("telegram", "999")
    assert by_chat is not None
    assert by_chat.a2a_user_id == "bob"


async def test_unlink(store):
    m = await store.mint_token("alice", "telegram", 600)
    await store.upsert_link(await store.consume_token(m.token), chat_id="555")
    assert await store.unlink("telegram", "alice") is True
    assert await store.lookup_by_user("telegram", "alice") is None
    # Idempotent.
    assert await store.unlink("telegram", "alice") is False


async def test_db_resolver_inbound_outbound(store):
    m = await store.mint_token("alice", "telegram", 600, display_name="Alice")
    await store.upsert_link(await store.consume_token(m.token), chat_id="42")

    resolver = DbUserResolver(store._sf)  # type: ignore[attr-defined]
    assert resolver.is_required() is True

    inbound = await resolver.resolve_inbound("telegram", "42")
    assert inbound is not None and inbound.a2a_user_id == "alice"

    outbound = await resolver.resolve_outbound("telegram", "alice")
    assert outbound is not None and outbound.chat_id == "42"

    assert await resolver.resolve_inbound("telegram", "unknown") is None
    assert await resolver.resolve_outbound("telegram", "unknown") is None


async def test_concurrent_consume_only_one_wins(store):
    """consume_token must be atomic — two concurrent consumers can't both win."""
    import asyncio

    m = await store.mint_token("alice", "telegram", 600)
    results = await asyncio.gather(
        store.consume_token(m.token),
        store.consume_token(m.token),
        return_exceptions=True,
    )
    wins = [r for r in results if not isinstance(r, Exception)]
    losses = [r for r in results if isinstance(r, TokenInvalid)]
    assert len(wins) == 1, f"exactly one consumer must win; got {results!r}"
    assert len(losses) == 1
    assert "already consumed" in str(losses[0])


async def test_purge_expired(store):
    m = await store.mint_token("alice", "telegram", ttl_seconds=0)
    await asyncio.sleep(0.001)
    deleted = await store.purge_expired_tokens()
    assert deleted >= 1
    # The expired token is now truly gone.
    with pytest.raises(TokenInvalid):
        await store.consume_token(m.token)
