"""Integration tests for /admin/v1/links/* endpoints."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.links_api import build_links_router
from gateway.core.user_links import UserLinkStore


@pytest.fixture
async def app_and_store(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    await create_all(engine)
    store = UserLinkStore(make_session_factory(engine))
    app = FastAPI()
    app.include_router(
        build_links_router(
            store=store,
            admin_token="sekret",
            token_ttl_seconds=600,
            telegram_bot_username="mybot",
        )
    )
    yield app, store
    await engine.dispose()


async def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_mint_requires_auth(app_and_store):
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/telegram/token", json={"a2a_user_id": "alice"}
        )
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


async def test_unsupported_channel_rejected(app_and_store):
    app, _ = app_and_store
    async with await _client(app) as c:
        r = await c.post(
            "/admin/v1/links/slack/token",
            headers={"X-Gateway-Admin-Token": "sekret"},
            json={"a2a_user_id": "alice"},
        )
    assert r.status_code == 400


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
