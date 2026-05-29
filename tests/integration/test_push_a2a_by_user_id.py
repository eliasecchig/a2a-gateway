"""Phase 5: push API resolves gateway/a2a_user_id to a chat_id."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from gateway.config import GatewayConfig
from gateway.server import create_app
from tests.helpers.mock_adapter import MockAdapter


def _jsonrpc_send(text: str, **metadata: str) -> dict:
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


async def _post(app, payload):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"A2A-Version": "1.0"},
    ) as c:
        return await c.post("/push", json=payload)


@pytest.mark.asyncio
async def test_push_with_a2a_user_id_in_single_user_mode_passes_through():
    """In single-user mode IdentityResolver passes a2a_user_id through as
    chat_id, so push by user-id should still deliver."""
    adapter = MockAdapter(channel_name="test")
    app = create_app(GatewayConfig(), custom_channels=[adapter])

    resp = await _post(
        app,
        _jsonrpc_send(
            "hi",
            **{"gateway/channel": "test", "gateway/a2a_user_id": "user-42"},
        ),
    )
    assert resp.status_code == 200, resp.text
    assert "result" in resp.json()
    assert len(adapter.sent) == 1
    assert adapter.sent[0].recipient_id == "user-42"


@pytest.mark.asyncio
async def test_push_with_both_keys_is_rejected():
    adapter = MockAdapter(channel_name="test")
    app = create_app(GatewayConfig(), custom_channels=[adapter])

    resp = await _post(
        app,
        _jsonrpc_send(
            "hi",
            **{
                "gateway/channel": "test",
                "gateway/recipient_id": "X",
                "gateway/a2a_user_id": "Y",
            },
        ),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "error" in body
    assert "exactly one" in body["error"]["message"].lower()
    assert len(adapter.sent) == 0


@pytest.mark.asyncio
async def test_push_with_neither_key_is_rejected():
    adapter = MockAdapter(channel_name="test")
    app = create_app(GatewayConfig(), custom_channels=[adapter])

    resp = await _post(app, _jsonrpc_send("hi", **{"gateway/channel": "test"}))
    assert resp.status_code == 200
    body = resp.json()
    assert "error" in body
    msg = body["error"]["message"].lower()
    assert "recipient_id" in msg and "a2a_user_id" in msg


async def _ensure_schema(db_url: str) -> None:
    from gateway.core.db import create_all, create_engine

    eng = create_engine(db_url)
    await create_all(eng)
    await eng.dispose()


@pytest.mark.asyncio
async def test_push_with_unlinked_user_in_multitenant_mode_errors(tmp_path):
    """In multitenant mode an unlinked a2a_user_id surfaces as a clear
    JSON-RPC error rather than a silent drop."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"
    await _ensure_schema(db_url)

    cfg = GatewayConfig()
    cfg.database.url = db_url
    cfg.multitenant.enabled = True
    cfg.multitenant.admin_token = "x"  # required for /admin/links to mount

    adapter = MockAdapter(channel_name="test")
    app = create_app(cfg, custom_channels=[adapter])

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"A2A-Version": "1.0"},
        ) as c:
            resp = await c.post(
                "/push",
                json=_jsonrpc_send(
                    "hi",
                    **{
                        "gateway/channel": "test",
                        "gateway/a2a_user_id": "ghost",
                    },
                ),
            )
        assert resp.status_code == 200
        body = resp.json()
        assert "error" in body, body
        msg = body["error"]["message"].lower()
        assert "no linked" in msg and "ghost" in msg
    finally:
        if app.state.gateway_engine is not None:
            await app.state.gateway_engine.dispose()


@pytest.mark.asyncio
async def test_push_with_linked_user_in_multitenant_mode_delivers(tmp_path):
    """Happy path: mint token, link a user, push by a2a_user_id, observe
    the adapter received it with the resolved chat_id."""
    from gateway.core.db import create_all, create_engine, make_session_factory
    from gateway.core.user_links import UserLinkStore

    db_url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"

    # Seed a link out-of-band.
    seed_engine = create_engine(db_url)
    await create_all(seed_engine)
    seed_store = UserLinkStore(make_session_factory(seed_engine))
    m = await seed_store.mint_token("alice", "test", 600)
    await seed_store.upsert_link(
        await seed_store.consume_token(m.token), chat_id="chat-777"
    )
    await seed_engine.dispose()

    cfg = GatewayConfig()
    cfg.database.url = db_url
    cfg.multitenant.enabled = True
    cfg.multitenant.admin_token = "x"

    adapter = MockAdapter(channel_name="test")
    app = create_app(cfg, custom_channels=[adapter])

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"A2A-Version": "1.0"},
        ) as c:
            resp = await c.post(
                "/push",
                json=_jsonrpc_send(
                    "hello alice!",
                    **{
                        "gateway/channel": "test",
                        "gateway/a2a_user_id": "alice",
                    },
                ),
            )
        assert resp.status_code == 200
        assert "result" in resp.json()
        assert len(adapter.sent) == 1
        assert adapter.sent[0].recipient_id == "chat-777"
        assert adapter.sent[0].text == "hello alice!"
    finally:
        if app.state.gateway_engine is not None:
            await app.state.gateway_engine.dispose()


@pytest.mark.asyncio
async def test_push_by_user_id_resolves_multi_account_channel(tmp_path):
    """Links are keyed by the full adapter name ("test:acct"); push must
    resolve against that name, not a stripped base type."""
    from gateway.core.db import create_all, create_engine, make_session_factory
    from gateway.core.user_links import UserLinkStore

    db_url = f"sqlite+aiosqlite:///{tmp_path / 't.db'}"

    seed_engine = create_engine(db_url)
    await create_all(seed_engine)
    seed_store = UserLinkStore(make_session_factory(seed_engine))
    m = await seed_store.mint_token("alice", "test:acct", 600)
    await seed_store.upsert_link(
        await seed_store.consume_token(m.token), chat_id="chat-acct-1"
    )
    await seed_engine.dispose()

    cfg = GatewayConfig()
    cfg.database.url = db_url
    cfg.multitenant.enabled = True
    cfg.multitenant.admin_token = "x"

    adapter = MockAdapter(channel_name="test", account_id="acct")
    assert adapter.name == "test:acct"
    app = create_app(cfg, custom_channels=[adapter])

    try:
        resp = await _post(
            app,
            _jsonrpc_send(
                "hi alice",
                **{"gateway/channel": "test:acct", "gateway/a2a_user_id": "alice"},
            ),
        )
        assert resp.status_code == 200, resp.text
        assert "result" in resp.json(), resp.json()
        assert len(adapter.sent) == 1
        assert adapter.sent[0].recipient_id == "chat-acct-1"
    finally:
        if app.state.gateway_engine is not None:
            await app.state.gateway_engine.dispose()
