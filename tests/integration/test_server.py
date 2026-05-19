from __future__ import annotations

import hashlib
import hmac
import json
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from gateway.config import (
    ChunkingConfig,
    ConcurrencyConfig,
    DebounceConfig,
    GatewayConfig,
    GoogleChatAccountConfig,
    HealthConfig,
    RateLimitingConfig,
    StreamingConfig,
    WhatsAppAccountConfig,
)
from gateway.server import create_app


@pytest.mark.asyncio
class TestServer:
    async def test_live_endpoint(self):
        config = GatewayConfig()
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/live")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    async def test_ready_returns_503_with_no_adapters(self):
        config = GatewayConfig()
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/ready")
        assert resp.status_code == 503

    async def test_health_endpoint(self):
        config = GatewayConfig()
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["channels"] == []
        assert data["a2a_server"] == "http://localhost:8001"

    async def test_whatsapp_verification_webhook(self):
        config = GatewayConfig(
            whatsapp_accounts=[
                WhatsAppAccountConfig(
                    enabled=True,
                    verify_token="test-token",
                    access_token="fake",
                    phone_number_id="123",
                    app_secret="app-secret",
                )
            ]
        )
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/webhooks/whatsapp",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "test-token",
                    "hub.challenge": "challenge_value",
                },
            )
        assert resp.status_code == 200
        assert resp.text == "challenge_value"

    async def test_whatsapp_verification_rejects_bad_token(self):
        config = GatewayConfig(
            whatsapp_accounts=[
                WhatsAppAccountConfig(
                    enabled=True,
                    verify_token="test-token",
                    access_token="fake",
                    phone_number_id="123",
                    app_secret="app-secret",
                )
            ]
        )
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(
                "/webhooks/whatsapp",
                params={
                    "hub.mode": "subscribe",
                    "hub.verify_token": "wrong-token",
                    "hub.challenge": "challenge_value",
                },
            )
        assert resp.status_code == 403

    async def test_whatsapp_webhook_post(self):
        app_secret = "app-secret"
        config = GatewayConfig(
            whatsapp_accounts=[
                WhatsAppAccountConfig(
                    enabled=True,
                    verify_token="tok",
                    access_token="fake",
                    phone_number_id="123",
                    app_secret=app_secret,
                )
            ]
        )
        app = create_app(config)
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "123"},
                                "contacts": [
                                    {"wa_id": "5511999", "profile": {"name": "Alice"}}
                                ],
                                "messages": [
                                    {
                                        "from": "5511999",
                                        "type": "text",
                                        "text": {"body": "hello"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
        raw = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/webhooks/whatsapp",
                content=raw,
                headers={
                    "content-type": "application/json",
                    "x-hub-signature-256": sig,
                },
            )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    async def test_whatsapp_webhook_rejects_unsigned(self):
        config = GatewayConfig(
            whatsapp_accounts=[
                WhatsAppAccountConfig(
                    enabled=True,
                    verify_token="tok",
                    access_token="fake",
                    phone_number_id="123",
                    app_secret="app-secret",
                )
            ]
        )
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post("/webhooks/whatsapp", json={"entry": []})
        assert resp.status_code == 401

    async def test_google_chat_webhook_post(self):
        audience = "https://example.com/webhooks/google-chat"
        with (
            patch(
                "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
            ),
            patch(
                "gateway.channels.google_chat.id_token.verify_oauth2_token",
                return_value={
                    "email": "chat@system.gserviceaccount.com",
                    "email_verified": True,
                    "aud": audience,
                },
            ),
        ):
            config = GatewayConfig(
                google_chat_accounts=[
                    GoogleChatAccountConfig(
                        enabled=True,
                        service_account_path="fake.json",
                        audience=audience,
                    )
                ]
            )
            app = create_app(config)
            event = {
                "type": "MESSAGE",
                "message": {
                    "sender": {"name": "users/123", "displayName": "Alice"},
                    "text": "hi bot",
                    "thread": {"name": "spaces/abc/threads/t1"},
                },
                "space": {"name": "spaces/abc", "type": "DM"},
            }
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    "/webhooks/google-chat",
                    json=event,
                    headers={"authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.fake.sig"},
                )
        assert resp.status_code == 200

    async def test_google_chat_webhook_rejects_unauthenticated(self):
        with patch(
            "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
        ):
            config = GatewayConfig(
                google_chat_accounts=[
                    GoogleChatAccountConfig(
                        enabled=True,
                        service_account_path="fake.json",
                        audience="https://example.com/webhooks/google-chat",
                    )
                ]
            )
            app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post("/webhooks/google-chat", json={"type": "MESSAGE"})
        assert resp.status_code == 401

    async def test_google_chat_webhook_rejects_token_with_wrong_issuer(self):
        audience = "https://example.com/webhooks/google-chat"
        with (
            patch(
                "gateway.channels.google_chat.service_account.Credentials.from_service_account_file"
            ),
            patch(
                "gateway.channels.google_chat.id_token.verify_oauth2_token",
                return_value={
                    "email": "attacker@evil.example.com",
                    "email_verified": True,
                    "aud": audience,
                },
            ),
        ):
            config = GatewayConfig(
                google_chat_accounts=[
                    GoogleChatAccountConfig(
                        enabled=True,
                        service_account_path="fake.json",
                        audience=audience,
                    )
                ]
            )
            app = create_app(config)
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    "/webhooks/google-chat",
                    json={"type": "MESSAGE"},
                    headers={"authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.fake.sig"},
                )
        assert resp.status_code == 401

    async def test_all_defaults_disabled(self):
        config = GatewayConfig(
            chunking=ChunkingConfig(enabled=False),
            debounce=DebounceConfig(enabled=False),
            rate_limiting=RateLimitingConfig(enabled=False),
            health=HealthConfig(enabled=False),
            concurrency=ConcurrencyConfig(enabled=False),
            streaming=StreamingConfig(enabled=False),
        )
        app = create_app(config)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/live")
            assert resp.status_code == 200
            resp = await client.get("/ready")
            assert resp.status_code == 200
            resp = await client.get("/health")
            assert resp.status_code == 200

    async def test_lifespan_starts_and_stops_adapters(self):
        config = GatewayConfig(
            whatsapp_accounts=[
                WhatsAppAccountConfig(
                    enabled=True,
                    verify_token="tok",
                    access_token="fake",
                    phone_number_id="123",
                    app_secret="app-secret",
                )
            ]
        )
        app = create_app(config)

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert "whatsapp" in resp.json()["channels"]
