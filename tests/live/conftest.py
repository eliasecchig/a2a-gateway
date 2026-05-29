from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from gateway.core.a2a_client import A2AClient
from gateway.core.channel import ChannelAdapter
from gateway.core.db import create_all, create_engine, make_session_factory
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.user_links import DbUserResolver, UserLink, UserLinkStore

ECHO_AGENT_PORT = 8001
ECHO_AGENT_URL = f"http://127.0.0.1:{ECHO_AGENT_PORT}"


def require_env(*vars: str) -> dict[str, str]:
    missing = [v for v in vars if not os.environ.get(v)]
    if missing:
        pytest.skip(f"Missing env vars: {', '.join(missing)}")
    return {v: os.environ[v] for v in vars}


@pytest.fixture(scope="session")
def echo_agent():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "tests.live.echo_agent:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(ECHO_AGENT_PORT),
        ],
        cwd=str(Path(__file__).parents[2]),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    for _ in range(30):
        try:
            r = httpx.get(f"{ECHO_AGENT_URL}/health", timeout=1.0)
            if r.status_code == 200:
                break
        except httpx.ConnectError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("Echo agent failed to start")

    yield ECHO_AGENT_URL

    proc.terminate()
    proc.wait(timeout=5)


@dataclass
class LiveStack:
    """Live multitenant test stack with all A2A calls recorded."""

    router: Router
    store: UserLinkStore
    adapter: ChannelAdapter
    sent_calls: list[dict[str, str | bool | None]]
    engine: AsyncEngine
    client: A2AClient

    async def aclose(self) -> None:
        await self.router.stop_all()  # stops adapter + closes A2A client
        await self.engine.dispose()


def _wrap_recording(
    client: A2AClient, sent_calls: list[dict[str, str | bool | None]]
) -> None:
    """Record what the gateway forwards to A2A on both call paths."""
    orig_send = client.send_message
    orig_stream = client.send_message_stream

    async def recording_send(
        text, context_id=None, task_id=None, *, end_user_id=None, channel=None
    ):
        sent_calls.append(
            {
                "text": text,
                "context_id": context_id,
                "end_user_id": end_user_id,
                "channel": channel,
                "streaming": False,
            }
        )
        return await orig_send(
            text,
            context_id=context_id,
            task_id=task_id,
            end_user_id=end_user_id,
            channel=channel,
        )

    async def recording_stream(
        text, context_id=None, task_id=None, *, end_user_id=None, channel=None
    ):
        sent_calls.append(
            {
                "text": text,
                "context_id": context_id,
                "end_user_id": end_user_id,
                "channel": channel,
                "streaming": True,
            }
        )
        async for ev in orig_stream(
            text,
            context_id=context_id,
            task_id=task_id,
            end_user_id=end_user_id,
            channel=channel,
        ):
            yield ev

    client.send_message = recording_send  # type: ignore[method-assign]
    client.send_message_stream = recording_stream  # type: ignore[method-assign]


async def build_multitenant_stack(
    echo_agent_url: str,
    adapter: ChannelAdapter,
    db_path: str | Path,
    **router_kwargs: object,
) -> LiveStack:
    """Build a multitenant Router around `adapter`, backed by a tmp sqlite DB."""
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    await create_all(engine)
    session_factory = make_session_factory(engine)
    resolver = DbUserResolver(session_factory)

    client = A2AClient(echo_agent_url)
    sent_calls: list[dict[str, str | bool | None]] = []
    _wrap_recording(client, sent_calls)

    router = Router(
        client,
        user_resolver=resolver,
        backoff_config=BackoffConfig(max_retries=0),
        **router_kwargs,
    )
    router.register(adapter, context_enabled=False)
    return LiveStack(
        router=router,
        store=resolver.store,
        adapter=adapter,
        sent_calls=sent_calls,
        engine=engine,
        client=client,
    )


async def seed_link(
    store: UserLinkStore, a2a_user_id: str, channel: str, chat_id: str
) -> UserLink:
    """Mint → consume → upsert a link out-of-band (no live handshake)."""
    token = await store.mint_token(a2a_user_id, channel, 600)
    claim = await store.consume_token(token.token)
    return await store.upsert_link(claim, chat_id=chat_id)
