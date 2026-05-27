from __future__ import annotations

import pytest
from sqlalchemy import select

from gateway.core.db import (
    DEFAULT_SQLITE_URL,
    create_all,
    create_engine,
    make_session_factory,
    resolve_database_url,
    user_links,
    utcnow,
)


def test_resolve_database_url_default(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert resolve_database_url(None) == DEFAULT_SQLITE_URL
    assert resolve_database_url("") == DEFAULT_SQLITE_URL


def test_resolve_database_url_env_wins(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///./from_env.db")
    assert (
        resolve_database_url("sqlite+aiosqlite:///./from_config.db")
        == "sqlite+aiosqlite:///./from_env.db"
    )


def test_resolve_database_url_config_used(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert resolve_database_url("sqlite+aiosqlite:///./x.db") == (
        "sqlite+aiosqlite:///./x.db"
    )


async def test_create_all_and_round_trip(tmp_path):
    db_path = tmp_path / "t.db"
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        await create_all(engine)
        factory = make_session_factory(engine)
        async with factory() as session:
            await session.execute(
                user_links.insert().values(
                    a2a_user_id="u1",
                    channel="telegram",
                    channel_chat_id="chat-1",
                    display_name="Alice",
                    linked_at=utcnow(),
                )
            )
            await session.commit()
            row = (
                await session.execute(
                    select(user_links).where(user_links.c.a2a_user_id == "u1")
                )
            ).first()
            assert row is not None
            assert row.channel == "telegram"
            assert row.channel_chat_id == "chat-1"
    finally:
        await engine.dispose()


async def test_unique_chat_per_channel(tmp_path):
    """One chat_id can only be linked to one a2a_user_id per channel."""
    import sqlalchemy.exc

    db_path = tmp_path / "t.db"
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        await create_all(engine)
        factory = make_session_factory(engine)
        async with factory() as session:
            await session.execute(
                user_links.insert().values(
                    a2a_user_id="u1",
                    channel="telegram",
                    channel_chat_id="chat-1",
                    display_name=None,
                    linked_at=utcnow(),
                )
            )
            await session.commit()

        with pytest.raises(sqlalchemy.exc.IntegrityError):
            async with factory() as session:
                await session.execute(
                    user_links.insert().values(
                        a2a_user_id="u2",  # different user
                        channel="telegram",
                        channel_chat_id="chat-1",  # same chat — must fail
                        display_name=None,
                        linked_at=utcnow(),
                    )
                )
                await session.commit()
    finally:
        await engine.dispose()
