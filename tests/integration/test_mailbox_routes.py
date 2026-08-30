# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import pytest
from httpx import ASGITransport, AsyncClient
from gateway.config import GatewayConfig
from gateway.server import create_app
from gateway.core.mailbox import default_mailbox_manager


@pytest.mark.asyncio
async def test_mailbox_http_routes():
    app = create_app(GatewayConfig())
    # Enqueue a test message
    entry = await default_mailbox_manager.enqueue(
        "test-agent",
        {"jsonrpc": "2.0", "method": "SendMessage", "params": {"text": "integration-test"}}
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test"
    ) as client:
        # GET messages
        get_resp = await client.get("/v1/mailbox/test-agent")
        assert get_resp.status_code == 200
        data = get_resp.json()
        assert len(data) >= 1
        assert any(m["id"] == entry.id for m in data)

        # ACK message
        ack_resp = await client.post(
            "/v1/mailbox/test-agent/ack",
            json={"message_ids": [entry.id]}
        )
        assert ack_resp.status_code == 200
        ack_data = ack_resp.json()
        assert ack_data["status"] == "ok"
        assert ack_data["acknowledged"] >= 1

        # Verify cleared
        get_resp2 = await client.get("/v1/mailbox/test-agent")
        assert get_resp2.status_code == 200
        data2 = get_resp2.json()
        assert not any(m["id"] == entry.id for m in data2)
