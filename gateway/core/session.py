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
from typing import TYPE_CHECKING, Protocol

from gateway.core.types import InboundMessage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import async_sessionmaker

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
    # When we have a resolved A2A user identity, namespace the session by
    # it so two A2A users sharing a single chat (e.g. a group) never share
    # a contextId. In single-user mode IdentityResolver sets
    # a2a_user_id == sender_id, and conversation_id is typically the same
    # as sender_id for DMs, so the key reduces to the legacy form.
    if msg.a2a_user_id and msg.a2a_user_id != (
        msg.conversation_id or msg.sender_id
    ):
        base_conv = msg.conversation_id or msg.sender_id
        key = f"{msg.channel}:{base_conv}#{msg.a2a_user_id}"
        if msg.thread_id:
            return f"{key}:{msg.thread_id}"
        return key
    return session_key_from_parts(
        msg.channel,
        msg.conversation_id,
        msg.a2a_user_id or msg.sender_id,
        msg.thread_id,
    )


@dataclass(slots=True)
class SessionState:
    context_id: str | None = None
    last_activity: float = field(default_factory=time.monotonic)


class SessionStoreProtocol(Protocol):
    """Async session-state interface.

    Two implementations: ``InMemorySessionStore`` (default, fast, lost on
    restart) and ``DbSessionStore`` (Phase 6, survives restarts and is
    safe to share across a small number of replicas).
    """

    async def get(self, key: str) -> SessionState: ...
    async def update(self, key: str, context_id: str | None) -> None: ...
    async def touch(self, key: str) -> None: ...
    async def remove(self, key: str) -> None: ...

    @property
    def active_count(self) -> int: ...


class InMemorySessionStore:
    """LRU-evicting in-memory store. Same behavior as the original
    synchronous SessionStore, just with awaitable methods so it plugs into
    the same Protocol as ``DbSessionStore``."""

    def __init__(self, max_entries: int = 10_000) -> None:
        if max_entries < 1:
            raise ValueError(
                f"InMemorySessionStore max_entries must be >= 1 (got {max_entries})"
            )
        self._sessions: OrderedDict[str, SessionState] = OrderedDict()
        self._max_entries = max_entries

    async def get(self, key: str) -> SessionState:
        if key in self._sessions:
            self._sessions.move_to_end(key)
            return self._sessions[key]
        if len(self._sessions) >= self._max_entries:
            evicted_key, _ = self._sessions.popitem(last=False)
            logger.debug("session evicted (LRU): %s", evicted_key)
        session = SessionState()
        self._sessions[key] = session
        return session

    async def update(self, key: str, context_id: str | None) -> None:
        session = await self.get(key)
        session.context_id = context_id
        session.last_activity = time.monotonic()

    async def touch(self, key: str) -> None:
        session = self._sessions.get(key)
        if session:
            self._sessions.move_to_end(key)
            session.last_activity = time.monotonic()

    async def remove(self, key: str) -> None:
        self._sessions.pop(key, None)

    @property
    def active_count(self) -> int:
        return len(self._sessions)


class DbSessionStore:
    """Persistent ``sessions``-table-backed store.

    ``last_activity`` is tracked as a wall-clock UTC datetime (so it
    survives restarts) rather than ``time.monotonic`` like the in-memory
    store. The ``SessionState`` returned to callers still reports a
    ``time.monotonic`` value to keep the typing happy — but the
    authoritative liveness signal in the DB is the wall-clock column.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker,
        retention_days: int = 30,
    ) -> None:
        self._sf = session_factory
        self._retention_days = retention_days
        # Lazy active_count cache: we only need this for /health, and we
        # don't want a SELECT COUNT(*) per request. Updated on writes.
        self._active_count: int | None = None

    async def get(self, key: str) -> SessionState:
        from sqlalchemy import select

        from gateway.core.db import sessions as sessions_tbl

        async with self._sf() as s:
            row = (
                await s.execute(
                    select(sessions_tbl).where(sessions_tbl.c.session_key == key)
                )
            ).first()
        if row is None:
            # Fresh key: return a transient SessionState. We deliberately
            # do NOT INSERT a placeholder row here; two concurrent get()
            # calls for the same fresh key would race the INSERT and the
            # loser would trip the PK unique constraint. ``update()``
            # below is the only write path and it handles its own upsert.
            return SessionState()
        return SessionState(
            context_id=row.context_id,
            last_activity=time.monotonic(),
        )

    async def update(self, key: str, context_id: str | None) -> None:
        from sqlalchemy import update as sa_update

        from gateway.core.db import sessions as sessions_tbl
        from gateway.core.db import utcnow

        async with self._sf() as s:
            # Ensure the row exists first (cheaper than a full upsert dance).
            existing = (
                await s.execute(
                    sa_update(sessions_tbl)
                    .where(sessions_tbl.c.session_key == key)
                    .values(context_id=context_id, last_activity=utcnow())
                )
            ).rowcount
            if not existing:
                await s.execute(
                    sessions_tbl.insert().values(
                        session_key=key,
                        context_id=context_id,
                        last_activity=utcnow(),
                    )
                )
            await s.commit()
        self._active_count = None

    async def touch(self, key: str) -> None:
        from sqlalchemy import update as sa_update

        from gateway.core.db import sessions as sessions_tbl
        from gateway.core.db import utcnow

        async with self._sf() as s:
            await s.execute(
                sa_update(sessions_tbl)
                .where(sessions_tbl.c.session_key == key)
                .values(last_activity=utcnow())
            )
            await s.commit()

    async def remove(self, key: str) -> None:
        from sqlalchemy import delete as sa_delete

        from gateway.core.db import sessions as sessions_tbl

        async with self._sf() as s:
            await s.execute(
                sa_delete(sessions_tbl).where(sessions_tbl.c.session_key == key)
            )
            await s.commit()
        self._active_count = None

    async def evict_stale(self) -> int:
        """Remove rows older than ``retention_days``. Returns count deleted."""
        from datetime import timedelta

        from sqlalchemy import delete as sa_delete

        from gateway.core.db import sessions as sessions_tbl
        from gateway.core.db import utcnow

        cutoff = utcnow() - timedelta(days=self._retention_days)
        async with self._sf() as s:
            result = await s.execute(
                sa_delete(sessions_tbl).where(sessions_tbl.c.last_activity < cutoff)
            )
            await s.commit()
        self._active_count = None
        return result.rowcount or 0

    @property
    def active_count(self) -> int:
        # Best-effort, cached. /health is the only caller; precision isn't
        # critical.
        return self._active_count or 0


# Back-compat alias: external callers used to do
#   `from gateway.core.session import SessionStore` and instantiate it.
# We've split the original sync ``SessionStore`` into an async Protocol
# (``SessionStoreProtocol``) and a concrete in-memory implementation
# (``InMemorySessionStore``). Keep ``SessionStore`` resolvable so existing
# imports don't crash — point it at the concrete class. ``Router``/server
# code uses ``SessionStoreProtocol`` for typing.
SessionStore = InMemorySessionStore
