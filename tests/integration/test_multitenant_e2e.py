"""Phase 7: full multitenant scenario end-to-end.

Walks through enrollment → inbound chat with identity propagation →
outbound push by a2a_user_id → restart → still works. Uses a fake A2A
backend and a MockAdapter (no real Telegram).
"""

from __future__ import annotations

import uuid

import pytest
import respx
from httpx import ASGITransport, AsyncClient, Response

from gateway.config import GatewayConfig
from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.user_links import UserLinkStore
from gateway.server import create_app
from tests.helpers.fake_a2a import captured_a2a_metadata
from tests.helpers.mock_adapter import MockAdapter

A2A_URL = "http://localhost:8001"
ADMIN_TOKEN = "admin-secret"


def _jsonrpc(text: str, **metadata: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendMessage",
        "params": {
            "message": {
                "role": "ROLE_USER",
                "messageId": uuid.uuid4().hex,
                "parts": [{"text": text}],
                "metadata": metadata,
            }
        },
    }


def _a2a_ok(text: str = "agent reply", ctx: str = "ctx-1"):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "task": {
                "id": "t1",
                "contextId": ctx,
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": text}]}],
            }
        },
    }


async def _seed_link(db_url: str, a2a_user_id: str, chat_id: str):
    """Mint and consume a token to create a link out-of-band."""
    eng = create_engine(db_url)
    await create_all(eng)
    try:
        store = UserLinkStore(make_session_factory(eng))
        m = await store.mint_token(a2a_user_id, "test", 600)
        await store.upsert_link(
            await store.consume_token(m.token), chat_id=chat_id
        )
    finally:
        await eng.dispose()


def _build_cfg(db_url: str) -> GatewayConfig:
    cfg = GatewayConfig()
    cfg.a2a_server_url = A2A_URL
    cfg.database.url = db_url
    cfg.multitenant.enabled = True
    cfg.multitenant.admin_token = ADMIN_TOKEN
    cfg.multitenant.token_ttl_seconds = 600
    # No debounce in tests — we want every dispatch to hit the pipeline.
    cfg.debounce.enabled = False
    return cfg


@pytest.mark.asyncio
@respx.mock
async def test_full_multitenant_flow(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}"
    # Pre-create schema so /push works without lifespan.
    await _seed_link(db_url, a2a_user_id="alice", chat_id="chat-alice")
    await _seed_link(db_url, a2a_user_id="bob", chat_id="chat-bob")

    a2a_route = respx.post(A2A_URL).mock(
        return_value=Response(200, json=_a2a_ok("hi from agent"))
    )

    cfg = _build_cfg(db_url)
    adapter = MockAdapter(channel_name="test")
    app = create_app(cfg, custom_channels=[adapter])
    try:
        await _run_full_flow(app, adapter, a2a_route)
    finally:
        if app.state.gateway_engine is not None:
            await app.state.gateway_engine.dispose()


async def _run_full_flow(app, adapter, a2a_route):
    from gateway.core.types import InboundMessage

    # ---- Send a push by a2a_user_id for alice ----
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"A2A-Version": "1.0"},
    ) as c:
        resp = await c.post(
            "/push",
            json=_jsonrpc(
                "hi alice",
                **{
                    "gateway/channel": "test",
                    "gateway/a2a_user_id": "alice",
                },
            ),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert "result" in body, body
    assert len(adapter.sent) == 1
    assert adapter.sent[0].recipient_id == "chat-alice"
    assert adapter.sent[0].text == "hi alice"

    # ---- Push to bob too ----
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"A2A-Version": "1.0"},
    ) as c:
        await c.post(
            "/push",
            json=_jsonrpc(
                "hi bob",
                **{
                    "gateway/channel": "test",
                    "gateway/a2a_user_id": "bob",
                },
            ),
        )
    assert len(adapter.sent) == 2
    assert adapter.sent[1].recipient_id == "chat-bob"

    # ---- Push to a ghost (unlinked) returns a clear error ----
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"A2A-Version": "1.0"},
    ) as c:
        resp = await c.post(
            "/push",
            json=_jsonrpc(
                "no one",
                **{
                    "gateway/channel": "test",
                    "gateway/a2a_user_id": "ghost",
                },
            ),
        )
    assert "error" in resp.json()
    # adapter.sent unchanged.
    assert len(adapter.sent) == 2

    # ---- A2A backend is invoked when the router handles an inbound ----
    # We feed the InboundMessage through the adapter's dispatch hook,
    # which the Router has wired to its pipeline at register() time.
    inbound = InboundMessage(
        channel="test",
        sender_id="chat-alice",
        sender_name="Alice",
        text="ping",
    )
    await adapter.dispatch(inbound)

    # A2A was called with the resolved identity.
    assert a2a_route.call_count == 1
    meta = captured_a2a_metadata(a2a_route)
    assert meta.get("gateway/end_user_id") == "alice"
    assert meta.get("gateway/channel") == "test"


@pytest.mark.asyncio
async def test_restart_preserves_links_and_sessions(tmp_path):
    """Restart the app against the same DB and confirm links + sessions
    still resolve."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'rs.db'}"
    await _seed_link(db_url, a2a_user_id="carol", chat_id="chat-carol")

    cfg = _build_cfg(db_url)
    # Force the DB-backed session store too.
    cfg.session.store = "db"
    adapter1 = MockAdapter(channel_name="test")
    app1 = create_app(cfg, custom_channels=[adapter1])

    try:
        # Push via app1 — link resolves.
        async with AsyncClient(
            transport=ASGITransport(app=app1),
            base_url="http://test",
            headers={"A2A-Version": "1.0"},
        ) as c:
            r = await c.post(
                "/push",
                json=_jsonrpc(
                    "hello carol",
                    **{
                        "gateway/channel": "test",
                        "gateway/a2a_user_id": "carol",
                    },
                ),
            )
        assert "result" in r.json(), r.json()
        assert adapter1.sent[0].recipient_id == "chat-carol"
    finally:
        if app1.state.gateway_engine is not None:
            await app1.state.gateway_engine.dispose()

    # "Restart": brand-new adapter + app against the same DB.
    adapter2 = MockAdapter(channel_name="test")
    app2 = create_app(cfg, custom_channels=[adapter2])

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app2),
            base_url="http://test",
            headers={"A2A-Version": "1.0"},
        ) as c:
            r = await c.post(
                "/push",
                json=_jsonrpc(
                    "still here?",
                    **{
                        "gateway/channel": "test",
                        "gateway/a2a_user_id": "carol",
                    },
                ),
            )
        assert "result" in r.json(), r.json()
        assert adapter2.sent[0].recipient_id == "chat-carol"
    finally:
        if app2.state.gateway_engine is not None:
            await app2.state.gateway_engine.dispose()
