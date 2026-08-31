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
from unittest.mock import AsyncMock
from gateway.config import AgentTargetConfig
from gateway.core.a2a_client import A2AClient, A2AResponse
from gateway.core.mailbox import MailboxManager
from gateway.core.router import Router
from gateway.core.session import SessionState, session_key_for
from gateway.core.types import InboundMessage


@pytest.mark.asyncio
async def test_resolve_target_agent_by_mention():
    default_client = A2AClient("http://localhost:8001")
    agents = {
        "coder": AgentTargetConfig(name="coder", url="http://localhost:8002", mentions=["@coder", "dev"]),
        "reviewer": AgentTargetConfig(name="reviewer", mode="mailbox", mentions=["@reviewer"]),
    }
    router = Router(default_client, agents=agents)

    # Match push agent
    target, client = router._resolve_target_agent("Hey @coder can you fix this?")
    assert target is not None
    assert target.name == "coder"
    assert client.server_url == "http://localhost:8002"

    # Match mailbox agent
    target2, client2 = router._resolve_target_agent("Please @reviewer check the diff")
    assert target2 is not None
    assert target2.name == "reviewer"
    assert target2.mode == "mailbox"

    # No match falls back to default client
    target3, client3 = router._resolve_target_agent("Hello world")
    assert target3 is None
    assert client3 == default_client


@pytest.mark.asyncio
async def test_call_a2a_enqueues_to_mailbox():
    default_client = A2AClient("http://localhost:8001")
    mailbox_mgr = MailboxManager()
    agents = {
        "reviewer": AgentTargetConfig(name="reviewer", mode="mailbox", mentions=["@reviewer"]),
    }
    router = Router(default_client, agents=agents, mailbox_manager=mailbox_mgr)

    msg = InboundMessage(
        channel="discord",
        sender_id="u123",
        sender_name="Alice",
        text="@reviewer please audit PR",
        conversation_id="c123",
        thread_id="t123",
    )
    session = SessionState(context_id="ctx-abc")

    resp, duration = await router._call_a2a(
        msg,
        session,
        "test-session",
        {},
        text="@reviewer please audit PR"
    )

    assert resp is not None
    assert "Task assigned to @reviewer" in resp.text

    # Verify mailbox contains the enqueued message
    messages = await mailbox_mgr.get_messages("reviewer")
    assert len(messages) == 1
    assert messages[0]["a2a_payload"]["params"]["message"]["parts"][0]["text"] == "@reviewer please audit PR"
    assert messages[0]["a2a_payload"]["params"]["message"]["metadata"]["gateway/sender_name"] == "Alice"


@pytest.mark.asyncio
async def test_multi_agent_session_isolation_in_same_thread():
    default_client = A2AClient("http://localhost:8001")
    antigravity_client = A2AClient("http://localhost:8003")
    antigravity_client.send_message = AsyncMock(return_value=A2AResponse(text="Antigravity done", context_id="ctx-antigravity-123"))
    
    agents = {
        "antigravity": AgentTargetConfig(name="antigravity", url="http://localhost:8003", mentions=["@antigravity"]),
        "coder": AgentTargetConfig(name="coder", url="http://localhost:8004", mentions=["@coder"]),
    }
    router = Router(default_client, agents=agents)
    router._agent_clients["antigravity"] = antigravity_client

    msg_antigravity = InboundMessage(
        channel="discord",
        sender_id="u123",
        sender_name="Alice",
        text="@antigravity check status",
        conversation_id="thread-999",
        thread_id="thread-999",
    )

    # First turn to antigravity
    await router._handle_inner(msg_antigravity)
    base_key = session_key_for(msg_antigravity)
    session_antigravity = await router._session_store.get(f"{base_key}@antigravity")
    assert session_antigravity.context_id == "ctx-antigravity-123"

    # Session for coder in the same thread should still be fresh/unaffected
    session_coder = await router._session_store.get(f"{base_key}@coder")
    assert session_coder.context_id is None


