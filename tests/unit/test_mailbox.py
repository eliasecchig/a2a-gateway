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
from gateway.core.mailbox import MailboxManager


@pytest.mark.asyncio
async def test_mailbox_enqueue_and_get():
    mgr = MailboxManager(max_per_mailbox=5)
    payload = {"jsonrpc": "2.0", "method": "SendMessage", "params": {"text": "hello"}}
    entry = await mgr.enqueue("agent-1", payload)

    assert entry.id.startswith("mb-")
    assert entry.agent_id == "agent-1"

    messages = await mgr.get_messages("agent-1")
    assert len(messages) == 1
    assert messages[0]["id"] == entry.id
    assert messages[0]["a2a_payload"] == payload
    assert messages[0]["status"] == "DELIVERED"


@pytest.mark.asyncio
async def test_mailbox_ack():
    mgr = MailboxManager()
    e1 = await mgr.enqueue("agent-2", {"msg": 1})
    e2 = await mgr.enqueue("agent-2", {"msg": 2})

    acked = await mgr.acknowledge("agent-2", [e1.id])
    assert acked == 1

    remaining = await mgr.get_messages("agent-2")
    assert len(remaining) == 1
    assert remaining[0]["id"] == e2.id


@pytest.mark.asyncio
async def test_mailbox_eviction_on_max():
    mgr = MailboxManager(max_per_mailbox=2)
    e1 = await mgr.enqueue("agent-3", {"msg": 1})
    e2 = await mgr.enqueue("agent-3", {"msg": 2})
    e3 = await mgr.enqueue("agent-3", {"msg": 3})

    messages = await mgr.get_messages("agent-3")
    assert len(messages) == 2
    # Oldest (e1) should have been evicted
    ids = [m["id"] for m in messages]
    assert e1.id not in ids
    assert e2.id in ids
    assert e3.id in ids
