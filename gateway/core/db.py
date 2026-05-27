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

"""Async SQLAlchemy engine + schema for multitenant state.

Driver-agnostic: ``sqlite+aiosqlite`` (default, single-process) and
``postgresql+asyncpg`` (production) both work against the same schema.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

logger = logging.getLogger(__name__)


DEFAULT_SQLITE_URL = "sqlite+aiosqlite:///./gateway.db"


metadata = MetaData()


user_links = Table(
    "user_links",
    metadata,
    Column("a2a_user_id", String(255), nullable=False),
    Column("channel", String(64), nullable=False),
    Column("channel_chat_id", String(255), nullable=False),
    Column("display_name", String(255), nullable=True),
    Column("linked_at", DateTime, nullable=False),
    PrimaryKeyConstraint("a2a_user_id", "channel", name="user_links_pk"),
    UniqueConstraint("channel", "channel_chat_id", name="user_links_chat_unique"),
)


link_tokens = Table(
    "link_tokens",
    metadata,
    Column("token", String(128), primary_key=True),
    Column("a2a_user_id", String(255), nullable=False),
    Column("channel", String(64), nullable=False),
    Column("display_name", String(255), nullable=True),
    Column("created_at", DateTime, nullable=False),
    Column("expires_at", DateTime, nullable=False),
    Column("consumed_at", DateTime, nullable=True),
    Index("link_tokens_expires_idx", "expires_at"),
)


sessions = Table(
    "sessions",
    metadata,
    Column("session_key", String(512), primary_key=True),
    Column("context_id", String(255), nullable=True),
    Column("last_activity", DateTime, nullable=False),
    Index("sessions_last_activity_idx", "last_activity"),
)


def resolve_database_url(config_url: str | None) -> str:
    """Pick the DB URL: env > config > default SQLite."""
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    if config_url:
        return config_url
    return DEFAULT_SQLITE_URL


def create_engine(
    url: str | None = None,
    *,
    echo: bool = False,
    pool_size: int = 5,
) -> AsyncEngine:
    resolved = resolve_database_url(url)
    # SQLite ignores pool_size; only pass it to non-sqlite drivers.
    kwargs: dict[str, object] = {"echo": echo, "future": True}
    if not resolved.startswith("sqlite"):
        kwargs["pool_size"] = pool_size
        kwargs["pool_pre_ping"] = True
    logger.info("db: engine url=%s", _redact(resolved))
    return create_async_engine(resolved, **kwargs)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


async def create_all(engine: AsyncEngine) -> None:
    """Create tables if missing. Used by tests and the auto-migrate startup path.

    Production deploys should prefer ``alembic upgrade head``; this is a
    convenience for the single-user SQLite case where running Alembic is
    overkill.
    """
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)


def _redact(url: str) -> str:
    # Hide passwords in logs: scheme://user:***@host/db
    if "@" not in url or "://" not in url:
        return url
    scheme, _, rest = url.partition("://")
    creds, _, host = rest.partition("@")
    if ":" in creds:
        user, _, _ = creds.partition(":")
        return f"{scheme}://{user}:***@{host}"
    return url


def utcnow() -> datetime:
    """Naive UTC datetime — SQLite has no tz support so we strip the
    timezone for storage and re-apply UTC on read. One representation that
    round-trips on both backends."""
    return datetime.now(UTC).replace(tzinfo=None)
