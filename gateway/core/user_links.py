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

"""User-link persistence + the DB-backed UserResolver.

A ``UserLink`` is the durable mapping ``(a2a_user_id, channel) ↔ chat_id``.
Linking happens via a short-lived single-use ``LinkToken``: your app mints
one, surfaces a deep link to the user, and the channel adapter consumes
the token when the user clicks it.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, delete, select
from sqlalchemy.exc import IntegrityError

from gateway.core.db import link_tokens, user_links, utcnow
from gateway.core.identity import ResolvedChat, ResolvedUser

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import async_sessionmaker

logger = logging.getLogger(__name__)


class LinkError(Exception):
    """Raised for any user-link operation that cannot complete."""


class TokenInvalid(LinkError):
    """Token doesn't exist, already consumed, or expired."""


@dataclass(frozen=True, slots=True)
class UserLink:
    a2a_user_id: str
    channel: str
    chat_id: str
    display_name: str | None
    linked_at: datetime


@dataclass(frozen=True, slots=True)
class LinkToken:
    token: str
    a2a_user_id: str
    channel: str
    display_name: str | None
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TokenClaim:
    """Returned by ``consume_token`` — the proof that we may now write a link."""

    a2a_user_id: str
    channel: str
    display_name: str | None


class UserLinkStore:
    """SQLAlchemy-backed link store. Driver-agnostic (sqlite or postgres)."""

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._sf = session_factory

    # ---- token lifecycle ------------------------------------------------

    async def mint_token(
        self,
        a2a_user_id: str,
        channel: str,
        ttl_seconds: int,
        display_name: str | None = None,
    ) -> LinkToken:
        token = secrets.token_urlsafe(24)
        now = utcnow()
        expires = now + timedelta(seconds=ttl_seconds)
        async with self._sf() as session:
            await session.execute(
                link_tokens.insert().values(
                    token=token,
                    a2a_user_id=a2a_user_id,
                    channel=channel,
                    display_name=display_name,
                    created_at=now,
                    expires_at=expires,
                    consumed_at=None,
                )
            )
            await session.commit()
        return LinkToken(
            token=token,
            a2a_user_id=a2a_user_id,
            channel=channel,
            display_name=display_name,
            expires_at=expires,
        )

    async def consume_token(self, token: str) -> TokenClaim:
        """Atomically mark a token used and return its claim, or raise.

        Implemented as a conditional UPDATE (one statement, atomic on both
        sqlite and postgres) so two concurrent consumers cannot both
        succeed. Rowcount tells us whether we won the race; we then SELECT
        the claim fields for the caller.
        """
        now = utcnow()
        async with self._sf() as session:
            # Conditional UPDATE: only flip consumed_at if it's still NULL
            # AND the token hasn't expired. Whichever transaction commits
            # first wins; the other sees rowcount=0.
            from sqlalchemy import update as sa_update

            result = await session.execute(
                sa_update(link_tokens)
                .where(link_tokens.c.token == token)
                .where(link_tokens.c.consumed_at.is_(None))
                .where(link_tokens.c.expires_at > now)
                .values(consumed_at=now)
            )
            if result.rowcount == 0:
                # Either the token doesn't exist, was already consumed,
                # or expired. Disambiguate for a clearer error message.
                row = (
                    await session.execute(
                        select(link_tokens).where(link_tokens.c.token == token)
                    )
                ).first()
                await session.commit()
                if row is None:
                    raise TokenInvalid("unknown token")
                if row.consumed_at is not None:
                    raise TokenInvalid("token already consumed")
                raise TokenInvalid("token expired")
            row = (
                await session.execute(
                    select(link_tokens).where(link_tokens.c.token == token)
                )
            ).first()
            await session.commit()
            assert row is not None  # we just won the UPDATE, row must exist
            return TokenClaim(
                a2a_user_id=row.a2a_user_id,
                channel=row.channel,
                display_name=row.display_name,
            )

    async def purge_expired_tokens(self) -> int:
        """Delete tokens past their expiry; returns count deleted."""
        async with self._sf() as session:
            result = await session.execute(
                delete(link_tokens).where(link_tokens.c.expires_at <= utcnow())
            )
            await session.commit()
            return result.rowcount or 0

    # ---- link lifecycle -------------------------------------------------

    async def upsert_link(
        self,
        claim: TokenClaim,
        chat_id: str,
        display_name: str | None = None,
    ) -> UserLink:
        """Create or replace the link for a user on a channel.

        Enforces the "one chat per user" rule: a second ``/start`` from the
        same user replaces the previous binding. Also disowns any *other*
        user that previously held this chat_id (a chat can only belong to
        one user).
        """
        now = utcnow()
        effective_name = display_name or claim.display_name
        async with self._sf() as session:
            # 1. Steal the chat_id away from any other user that holds it.
            await session.execute(
                delete(user_links).where(
                    and_(
                        user_links.c.channel == claim.channel,
                        user_links.c.channel_chat_id == chat_id,
                        user_links.c.a2a_user_id != claim.a2a_user_id,
                    )
                )
            )
            # 2. Upsert this user's link. Cross-dialect: try insert, on
            #    conflict update. SQLite and Postgres both support
            #    ON CONFLICT but with slightly different syntax — use a
            #    delete-then-insert pattern that works everywhere.
            await session.execute(
                delete(user_links).where(
                    and_(
                        user_links.c.a2a_user_id == claim.a2a_user_id,
                        user_links.c.channel == claim.channel,
                    )
                )
            )
            await session.execute(
                user_links.insert().values(
                    a2a_user_id=claim.a2a_user_id,
                    channel=claim.channel,
                    channel_chat_id=chat_id,
                    display_name=effective_name,
                    linked_at=now,
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                # Lost a race with another concurrent /start that
                # acquired the same chat_id for a different user. Surface
                # a clean error instead of an opaque DB exception.
                await session.rollback()
                raise LinkError(
                    "link conflict: chat is being claimed by another user"
                ) from exc
        return UserLink(
            a2a_user_id=claim.a2a_user_id,
            channel=claim.channel,
            chat_id=chat_id,
            display_name=effective_name,
            linked_at=now,
        )

    async def lookup_by_chat(
        self, channel: str, chat_id: str
    ) -> UserLink | None:
        async with self._sf() as session:
            row = (
                await session.execute(
                    select(user_links).where(
                        and_(
                            user_links.c.channel == channel,
                            user_links.c.channel_chat_id == chat_id,
                        )
                    )
                )
            ).first()
        if row is None:
            return None
        return UserLink(
            a2a_user_id=row.a2a_user_id,
            channel=row.channel,
            chat_id=row.channel_chat_id,
            display_name=row.display_name,
            linked_at=row.linked_at,
        )

    async def lookup_by_user(
        self, channel: str, a2a_user_id: str
    ) -> UserLink | None:
        async with self._sf() as session:
            row = (
                await session.execute(
                    select(user_links).where(
                        and_(
                            user_links.c.channel == channel,
                            user_links.c.a2a_user_id == a2a_user_id,
                        )
                    )
                )
            ).first()
        if row is None:
            return None
        return UserLink(
            a2a_user_id=row.a2a_user_id,
            channel=row.channel,
            chat_id=row.channel_chat_id,
            display_name=row.display_name,
            linked_at=row.linked_at,
        )

    async def unlink(self, channel: str, a2a_user_id: str) -> bool:
        async with self._sf() as session:
            result = await session.execute(
                delete(user_links).where(
                    and_(
                        user_links.c.channel == channel,
                        user_links.c.a2a_user_id == a2a_user_id,
                    )
                )
            )
            await session.commit()
            return (result.rowcount or 0) > 0


class DbUserResolver:
    """``UserResolver`` backed by ``UserLinkStore``."""

    def __init__(self, session_factory: async_sessionmaker) -> None:
        self._store = UserLinkStore(session_factory)

    @property
    def store(self) -> UserLinkStore:
        return self._store

    async def resolve_inbound(
        self, channel: str, chat_id: str
    ) -> ResolvedUser | None:
        link = await self._store.lookup_by_chat(channel, chat_id)
        if link is None:
            return None
        return ResolvedUser(
            a2a_user_id=link.a2a_user_id, display_name=link.display_name
        )

    async def resolve_outbound(
        self, channel: str, a2a_user_id: str
    ) -> ResolvedChat | None:
        link = await self._store.lookup_by_user(channel, a2a_user_id)
        if link is None:
            return None
        return ResolvedChat(channel=channel, chat_id=link.chat_id)

    def is_required(self) -> bool:
        return True
