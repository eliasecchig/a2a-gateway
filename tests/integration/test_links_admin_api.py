"""Integration tests for /admin/v1/links/* endpoints."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from gateway.core.channel import ChannelAdapter
from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.links_api import build_links_router
from gateway.core.router import Router
from gateway.core.types import OutboundMessage
from gateway.core.user_links import UserLinkStore


class _FakeTelegramAdapter(ChannelAdapter):
    """Stand-in for TelegramAdapter that returns a deep link without
    needing the python-telegram-bot machinery."""

    channel_type = "telegram"

    def __init__(self, bot_username: str = "mybot") -> None:
        super().__init__(account_id="default")
        self._bot_username = bot_username

    async def start(self) -> None:  # pragma: no cover — never called in tests
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, message: OutboundMessage) -> str | None:  # pragma: no cover
        return None

    def enrollment_deep_link(self, token: str) -> str | None:
        return f"https://t.me/{self._bot_username}?start={token}"


class _FakeSlackAdapter(ChannelAdapter):
    """Stand-in for a channel that supports linking but has no deep link."""

    channel_type = "slack"

    def __init__(self) -> None:
        super().__init__(account_id="default")

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, message: OutboundMessage) -> str | None:  # pragma: no cover
        return None


class _FakeRouter:
    """Minimal Router stand-in for the admin API — only needs ``.channels``
    plus the real ``resolve_adapter`` (which itself only reads ``.channels``)."""

    resolve_adapter = Router.resolve_adapter

    def __init__(self, adapters: list[ChannelAdapter]) -> None:
        self.channels: dict[str, ChannelAdapter] = {a.name: a for a in adapters}


@pytest.fixture
async def app_and_store(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    await create_all(engine)
    store = UserLinkStore(make_session_factory(engine))
    fake_router = _FakeRouter([_FakeTelegramAdapter(), _FakeSlackAdapter()])
    app = FastAPI()
    app.include_router(
        build_links_router(
            router=fake_router,
            store=store,
            admin_token="sekret",
            token_ttl_seconds=600,
        )
    )
    yield app, store
    await engine.dispose()


async def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_mint_requires_auth(app_and_store):
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post("/admin/v1/links/telegram/token", json={"a2a_user_id": "alice"})
        assert r.status_code == 401


async def test_mint_with_wrong_token(app_and_store):
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/telegram/token",
            headers={"X-Gateway-Admin-Token": "nope"},
            json={"a2a_user_id": "alice"},
        )
        assert r.status_code == 401


async def test_mint_success_returns_deep_link(app_and_store):
    app, store = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/telegram/token",
            headers={"X-Gateway-Admin-Token": "sekret"},
            json={"a2a_user_id": "alice", "display_name": "Alice"},
        )
    assert r.status_code == 201
    body = r.json()
    assert body["token"]
    assert body["deep_link"] == f"https://t.me/mybot?start={body['token']}"
    # The token is consumable.
    claim = await store.consume_token(body["token"])
    assert claim.a2a_user_id == "alice"
    assert claim.display_name == "Alice"


async def test_mint_for_channel_without_deep_link_returns_null(app_and_store):
    """Slack/Discord/etc have no deep link — the response surfaces
    deep_link=null and clients are expected to tell the user to send
    ``connect <token>`` in DM."""
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/slack/token",
            headers={"X-Gateway-Admin-Token": "sekret"},
            json={"a2a_user_id": "alice"},
        )
    assert r.status_code == 201
    body = r.json()
    assert body["token"]
    assert body["deep_link"] is None


async def test_unregistered_channel_rejected(app_and_store):
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/whatsapp/token",  # not registered in this test rig
            headers={"X-Gateway-Admin-Token": "sekret"},
            json={"a2a_user_id": "alice"},
        )
    assert r.status_code == 400
    detail = r.json().get("detail", "").lower()
    assert "not registered" in detail


async def test_unlink_endpoint(app_and_store):
    app, store = app_and_store
    # Seed a link.
    m = await store.mint_token("alice", "telegram", 600)
    await store.upsert_link(await store.consume_token(m.token), chat_id="42")

    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/telegram/unlink",
            headers={"X-Gateway-Admin-Token": "sekret"},
            json={"a2a_user_id": "alice"},
        )
    assert r.status_code == 200
    assert r.json() == {"unlinked": True}
    assert await store.lookup_by_user("telegram", "alice") is None


class _MultiAccountSlack(ChannelAdapter):
    channel_type = "slack"

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, message: OutboundMessage) -> str | None:  # pragma: no cover
        return None


async def test_mint_and_unlink_resolve_multi_account_name(tmp_path):
    """A bare path segment ("slack") must resolve to the registered
    multi-account adapter ("slack:workspace_a") for BOTH mint and unlink,
    so an admin can revoke a link they minted."""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    await create_all(engine)
    store = UserLinkStore(make_session_factory(engine))
    adapter = _MultiAccountSlack(account_id="workspace_a")
    assert adapter.name == "slack:workspace_a"
    fake_router = _FakeRouter([adapter])
    app = FastAPI()
    app.include_router(
        build_links_router(
            router=fake_router, store=store, admin_token="sekret", token_ttl_seconds=600
        )
    )
    try:
        async with await _client(app) as c:
            mint = await c.post(
                "/admin/v1/links/slack/token",
                headers={"X-Gateway-Admin-Token": "sekret"},
                json={"a2a_user_id": "alice"},
            )
            assert mint.status_code == 201, mint.text
            # Link stored under the resolved name, not the bare path segment.
            await store.upsert_link(
                await store.consume_token(mint.json()["token"]), chat_id="42"
            )
            assert await store.lookup_by_user("slack:workspace_a", "alice") is not None

            unlink = await c.post(
                "/admin/v1/links/slack/unlink",
                headers={"X-Gateway-Admin-Token": "sekret"},
                json={"a2a_user_id": "alice"},
            )
        assert unlink.status_code == 200
        assert unlink.json() == {"unlinked": True}
        assert await store.lookup_by_user("slack:workspace_a", "alice") is None
    finally:
        await engine.dispose()
