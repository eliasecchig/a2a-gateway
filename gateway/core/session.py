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

import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from gateway.core.types import InboundMessage

logger = logging.getLogger(__name__)


def session_key_from_parts(
    channel: str,
    conversation_id: str | None,
    sender_id: str,
    thread_id: str | None = None,
) -> str:
    base = f"{channel}:{conversation_id or sender_id}"
    if thread_id:
        return f"{base}:{thread_id}"
    return base


def session_key_for(msg: InboundMessage) -> str:
    return session_key_from_parts(
        msg.channel, msg.conversation_id, msg.sender_id, msg.thread_id
    )


@dataclass(slots=True)
class SessionState:
    context_id: str | None = None
    last_activity: float = field(default_factory=time.monotonic)


class SessionStore:
    def __init__(self, max_entries: int = 10_000) -> None:
        if max_entries < 1:
            raise ValueError(f"SessionStore max_entries must be >= 1 (got {max_entries})")
        self._sessions: OrderedDict[str, SessionState] = OrderedDict()
        self._max_entries = max_entries

    def get(self, key: str) -> SessionState:
        if key in self._sessions:
            self._sessions.move_to_end(key)
            return self._sessions[key]
        if len(self._sessions) >= self._max_entries:
            evicted_key, _ = self._sessions.popitem(last=False)
            logger.debug("session evicted (LRU): %s", evicted_key)
        session = SessionState()
        self._sessions[key] = session
        return session

    def update(self, key: str, context_id: str | None) -> None:
        session = self.get(key)
        session.context_id = context_id
        session.last_activity = time.monotonic()

    def touch(self, key: str) -> None:
        session = self._sessions.get(key)
        if session:
            self._sessions.move_to_end(key)
            session.last_activity = time.monotonic()

    def remove(self, key: str) -> None:
        self._sessions.pop(key, None)

    @property
    def active_count(self) -> int:
        return len(self._sessions)
