"""Phase 6: persistent SessionStore."""

from __future__ import annotations

import pytest

from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.session import DbSessionStore, InMemorySessionStore


@pytest.fixture
async def db_url(tmp_path):
    return f"sqlite+aiosqlite:///{tmp_path / 'sess.db'}"


@pytest.fixture
async def store_factory(db_url):
    """Returns a callable that yields a fresh DbSessionStore on the same DB.

    Used to simulate process restarts: each call rebuilds the engine /
    factory but talks to the same file.
    """
    engines: list = []

    async def _make() -> DbSessionStore:
        eng = create_engine(db_url)
        engines.append(eng)
        await create_all(eng)
        return DbSessionStore(make_session_factory(eng), retention_days=30)

    yield _make
    for e in engines:
        await e.dispose()


async def test_get_creates_row(store_factory):
    store = await store_factory()
    s = await store.get("k1")
    assert s.context_id is None
    # Second get returns same row, still no context.
    s2 = await store.get("k1")
    assert s2.context_id is None


async def test_update_then_get(store_factory):
    store = await store_factory()
    await store.update("k1", "ctx-A")
    assert (await store.get("k1")).context_id == "ctx-A"
    await store.update("k1", "ctx-B")
    assert (await store.get("k1")).context_id == "ctx-B"


async def test_remove(store_factory):
    store = await store_factory()
    await store.update("k1", "ctx-A")
    await store.remove("k1")
    # Fresh get creates a placeholder with no context.
    assert (await store.get("k1")).context_id is None


async def test_survives_restart(store_factory):
    """The whole point of Phase 6: contextIds survive a process restart."""
    store_a = await store_factory()
    await store_a.update("user:42", "agent-ctx-xyz")

    # Simulate restart: brand new engine, same DB file.
    store_b = await store_factory()
    assert (await store_b.get("user:42")).context_id == "agent-ctx-xyz"


async def test_evict_stale_removes_old_rows(store_factory, monkeypatch):
    """evict_stale honors retention_days."""
    from datetime import timedelta

    from gateway.core import db as db_module

    store = await store_factory()
    await store.update("recent", "ctx-now")

    # Make an "old" row by writing one with a hand-crafted timestamp.
    real_utcnow = db_module.utcnow
    long_ago = real_utcnow() - timedelta(days=99)
    monkeypatch.setattr(db_module, "utcnow", lambda: long_ago)
    await store.update("stale", "ctx-ancient")
    monkeypatch.setattr(db_module, "utcnow", real_utcnow)

    deleted = await store.evict_stale()
    assert deleted == 1
    # The fresh row stayed.
    assert (await store.get("recent")).context_id == "ctx-now"
    # The stale row was wiped (get re-creates it with no context).
    assert (await store.get("stale")).context_id is None


async def test_concurrent_get_for_fresh_key_does_not_race(store_factory):
    """Two parallel get() calls for the same brand-new key must not
    collide on a placeholder INSERT (they don't insert anything now)."""
    import asyncio

    store = await store_factory()
    a, b = await asyncio.gather(
        store.get("brand-new"),
        store.get("brand-new"),
    )
    assert a.context_id is None
    assert b.context_id is None


async def test_concurrent_update_for_fresh_key_does_not_race(store_factory):
    """Two parallel update() calls for the same brand-new key must both
    succeed: the loser of the INSERT race falls back to an UPDATE instead
    of raising IntegrityError."""
    import asyncio

    store = await store_factory()
    await asyncio.gather(
        store.update("brand-new", "ctx-A"),
        store.update("brand-new", "ctx-B"),
    )
    # Exactly one row exists with one of the two contexts.
    assert (await store.get("brand-new")).context_id in {"ctx-A", "ctx-B"}


async def test_update_recovers_when_insert_loses_the_race(store_factory):
    """Deterministically exercise the INSERT-conflict fallback in update().

    Simulate the race where the row doesn't exist at UPDATE time but does
    by INSERT time: pre-seed the row, then force update()'s first UPDATE to
    report a miss so it enters the INSERT branch. The real INSERT then hits
    a genuine PK conflict (IntegrityError); update() must roll back and
    UPDATE the existing row instead of propagating the error."""
    from sqlalchemy import Update

    store = await store_factory()
    # A row already exists for this key (the "winner" of the race).
    await store.update("racey", "ctx-seed")

    real_sf = store._sf

    class _MissedResult:
        rowcount = 0

    class _RacingSession:
        """Forces only the FIRST UPDATE to look like a miss, so the code
        proceeds to the (conflicting) INSERT; the fallback UPDATE runs for
        real."""

        def __init__(self, inner):
            self._inner = inner
            self._updates = 0

        async def execute(self, stmt, *args, **kwargs):
            if isinstance(stmt, Update):
                self._updates += 1
                if self._updates == 1:
                    return _MissedResult()
            return await self._inner.execute(stmt, *args, **kwargs)

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._inner.__aexit__(*exc)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    store._sf = lambda: _RacingSession(real_sf())
    try:
        await store.update("racey", "ctx-final")  # must NOT raise
    finally:
        store._sf = real_sf

    # The fallback UPDATE ran on top of the existing row.
    assert (await store.get("racey")).context_id == "ctx-final"


async def test_in_memory_and_db_match_on_basic_contract(db_url):
    """Both stores must satisfy the same contract for the simple
    update→get→remove flow."""
    mem = InMemorySessionStore()
    eng = create_engine(db_url)
    await create_all(eng)
    try:
        db = DbSessionStore(make_session_factory(eng))
        for store in (mem, db):
            await store.update("k", "ctx-1")
            assert (await store.get("k")).context_id == "ctx-1"
            await store.update("k", "ctx-2")
            assert (await store.get("k")).context_id == "ctx-2"
            await store.remove("k")
            assert (await store.get("k")).context_id is None
    finally:
        await eng.dispose()
