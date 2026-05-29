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

from __future__ import annotations

from unittest.mock import patch

import pytest

from gateway.core.session import InMemorySessionStore as SessionStore
from gateway.core.session import session_key_for
from gateway.core.types import InboundMessage


def _msg(**overrides) -> InboundMessage:
    base = {
        "channel": "slack",
        "sender_id": "U1",
        "sender_name": "alice",
        "text": "hi",
    }
    base.update(overrides)
    return InboundMessage(**base)


class TestSessionKeyFor:
    def test_dm_uses_sender_when_no_conversation(self):
        assert session_key_for(_msg(channel="slack", sender_id="U1")) == "slack:U1"

    def test_uses_conversation_when_present(self):
        assert (
            session_key_for(_msg(conversation_id="C123", sender_id="U1")) == "slack:C123"
        )

    def test_thread_appended_when_present(self):
        assert (
            session_key_for(_msg(conversation_id="C123", thread_id="T999"))
            == "slack:C123:T999"
        )

    def test_thread_appended_to_dm_fallback(self):
        assert session_key_for(_msg(sender_id="U1", thread_id="T999")) == "slack:U1:T999"

    def test_multi_account_channel_preserved(self):
        assert (
            session_key_for(
                _msg(channel="slack:ws_a", conversation_id="C1", thread_id="T1")
            )
            == "slack:ws_a:C1:T1"
        )


class TestSessionStore:
    async def test_get_creates_new_session(self):
        store = SessionStore()
        session = await store.get("key1")
        assert session.context_id is None
        assert store.active_count == 1

    async def test_get_returns_existing_session(self):
        store = SessionStore()
        s1 = await store.get("key1")
        s1.context_id = "ctx-1"
        s2 = await store.get("key1")
        assert s2.context_id == "ctx-1"
        assert store.active_count == 1

    async def test_update_sets_fields(self):
        store = SessionStore()
        await store.get("key1")
        await store.update("key1", "ctx-1")
        session = await store.get("key1")
        assert session.context_id == "ctx-1"

    async def test_update_refreshes_timestamp(self):
        store = SessionStore()
        session = await store.get("key1")
        old_activity = session.last_activity
        with patch(
            "gateway.core.session.time.monotonic",
            return_value=old_activity + 100,
        ):
            await store.update("key1", "ctx-1")
        assert (await store.get("key1")).last_activity == old_activity + 100

    async def test_touch_refreshes_timestamp(self):
        store = SessionStore()
        session = await store.get("key1")
        old_activity = session.last_activity
        with patch(
            "gateway.core.session.time.monotonic",
            return_value=old_activity + 50,
        ):
            await store.touch("key1")
        assert (await store.get("key1")).last_activity == old_activity + 50

    async def test_touch_nonexistent_is_noop(self):
        store = SessionStore()
        await store.touch("nonexistent")
        assert store.active_count == 0

    async def test_remove(self):
        store = SessionStore()
        await store.get("key1")
        await store.remove("key1")
        assert store.active_count == 0

    async def test_remove_nonexistent_is_noop(self):
        store = SessionStore()
        await store.remove("nonexistent")

    async def test_lru_evicts_oldest_when_cap_reached(self):
        store = SessionStore(max_entries=3)
        await store.update("a", "ctx-a")
        await store.update("b", "ctx-b")
        await store.update("c", "ctx-c")
        await store.update("d", "ctx-d")  # should evict 'a'
        assert store.active_count == 3
        assert "a" not in store._sessions
        assert {"b", "c", "d"} == set(store._sessions.keys())

    async def test_get_promotes_to_most_recent(self):
        store = SessionStore(max_entries=3)
        await store.update("a", "ctx-a")
        await store.update("b", "ctx-b")
        await store.update("c", "ctx-c")
        _ = await store.get("a")  # touch 'a' → becomes MRU
        await store.update("d", "ctx-d")  # should now evict 'b', not 'a'
        assert "a" in store._sessions
        assert "b" not in store._sessions

    def test_default_cap_is_ten_thousand(self):
        store = SessionStore()
        assert store._max_entries == 10_000

    def test_max_entries_below_one_rejected(self):
        with pytest.raises(ValueError):
            SessionStore(max_entries=0)
        with pytest.raises(ValueError):
            SessionStore(max_entries=-1)


def test_sessionstore_backcompat_alias():
    """`from gateway.core.session import SessionStore` followed by
    instantiation must keep working — it's a public-API contract for
    anyone who imported it before the async refactor."""
    from gateway.core.session import (
        InMemorySessionStore,
    )
    from gateway.core.session import (
        SessionStore as Alias,
    )

    assert Alias is InMemorySessionStore
    # Smoke: it instantiates without raising.
    inst = Alias(max_entries=5)
    assert inst.active_count == 0
