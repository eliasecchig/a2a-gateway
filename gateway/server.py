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

import asyncio
import contextlib
import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from gateway.config import GatewayConfig
from gateway.core.a2a_client import A2AClient
from gateway.core.auth import (
    AuthProvider,
    GoogleAccessTokenAuth,
    GoogleIDTokenAuth,
    StaticTokenAuth,
)
from gateway.core.channel import ChannelAdapter
from gateway.core.chunking import ChunkConfig, ChunkMode
from gateway.core.concurrency import ConcurrencyLimiter
from gateway.core.db import (
    create_all,
    create_engine,
    make_session_factory,
)
from gateway.core.debounce import DebounceConfig
from gateway.core.health import HealthMonitor
from gateway.core.identity import IdentityResolver, UserResolver
from gateway.core.policies import GroupMode, GroupPolicyChecker, GroupPolicyConfig
from gateway.core.push_a2a import mount_push_a2a_routes
from gateway.core.rate_limit import BackoffConfig, RateLimitConfig
from gateway.core.router import Router
from gateway.core.session import (
    DbSessionStore,
    InMemorySessionStore,
    SessionStoreProtocol,
)
from gateway.core.typing_indicator import TypingIndicator

logger = logging.getLogger(__name__)


def create_app(
    config: GatewayConfig,
    custom_channels: list[ChannelAdapter] | None = None,
) -> FastAPI:
    health = _build_health(config)

    # Build the DB engine eagerly ONLY if some component actually needs
    # it (multitenant mode or db-backed sessions). Single-user deploys
    # never touch the DB and shouldn't have to spin one up.
    needs_db = config.multitenant.enabled or config.session.store == "db"
    engine = (
        create_engine(
            config.database.url or None,
            echo=config.database.echo,
            pool_size=config.database.pool_size,
        )
        if needs_db
        else None
    )
    session_factory = make_session_factory(engine) if engine is not None else None

    router = _build_router(config, health, session_factory)

    webhook_adapters: list[ChannelAdapter] = []
    webhook_adapters.extend(_register_builtin_channels(router, config))
    webhook_adapters.extend(_register_configured_custom_channels(router, config))
    webhook_adapters.extend(
        _register_extra_custom_channels(router, custom_channels or [])
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if engine is not None and config.database.auto_create:
            await create_all(engine)
        await router.start_all()
        # Background sweep tasks (no-ops in single-user mode).
        sweep_task: asyncio.Task | None = None
        if engine is not None:
            sweep_task = asyncio.create_task(
                _background_sweeps(router, session_factory),
                name="gateway-sweeps",
            )
        logger.info(
            "gateway started — %d channel(s) active, A2A server: %s",
            len(router.channels),
            config.a2a_server_url,
        )
        try:
            yield
        finally:
            if sweep_task is not None:
                sweep_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sweep_task
            await router.stop_all()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(title="a2a-gateway", lifespan=lifespan)
    # Expose internals for tests + introspection. NOT part of the public
    # API contract.
    app.state.gateway_engine = engine
    app.state.gateway_router = router

    for adapter in webhook_adapters:
        app.include_router(adapter.router)

    mount_push_a2a_routes(app, router, public_base_url=config.public_base_url)
    _register_health_routes(app, router, health, config)
    _mount_links_admin(app, router, config)

    return app


def _get_link_store(router: Router):
    """Return the UserLinkStore if multitenant; None otherwise.

    Avoids leaking DB-backed types into single-user mode by sniffing the
    resolver attached to the router.
    """
    resolver = router.user_resolver
    return getattr(resolver, "store", None)


def _mount_links_admin(
    app: FastAPI, router: Router, config: GatewayConfig
) -> None:
    if not config.multitenant.enabled:
        return
    if not config.multitenant.admin_token:
        logger.warning(
            "multitenant.enabled=True but admin_token is empty; "
            "admin link API will NOT be mounted"
        )
        return
    store = _get_link_store(router)
    if store is None:
        logger.warning(
            "multitenant mode without a link store; admin API not mounted"
        )
        return
    # Best-effort: surface the first configured Telegram bot username for
    # convenient deep-link generation. The adapter may not have resolved it
    # yet at app-build time; the mint endpoint omits the deep_link in that
    # case and clients can build it themselves.
    bot_username = ""
    telegram_adapter = router.channels.get("telegram")
    if telegram_adapter is not None and hasattr(telegram_adapter, "bot_username"):
        bot_username = telegram_adapter.bot_username or ""

    from gateway.core.links_api import build_links_router

    app.include_router(
        build_links_router(
            store=store,
            admin_token=config.multitenant.admin_token,
            token_ttl_seconds=config.multitenant.token_ttl_seconds,
            telegram_bot_username=bot_username,
        )
    )


def _build_router(
    config: GatewayConfig,
    health: HealthMonitor | None,
    session_factory: Any = None,
) -> Router:
    policy_checker = _build_policy_checker(config)
    debounce_cfg = _build_debounce(config)
    chunk_cfg = _build_chunk(config)
    a2a_rate, channel_rates, backoff, backoff_overrides = _build_rate_limiting(config)
    concurrency = _build_concurrency(config)
    typing = _build_typing(config)
    ack_cfg = _build_ack(config)
    a2a_auth = _build_a2a_auth(config)
    user_resolver = _build_user_resolver(config, session_factory)
    session_store = _build_session_store(config, session_factory)

    return Router(
        A2AClient(
            config.a2a_server_url,
            auth=a2a_auth,
            agent_card_path=config.a2a_agent_card_path,
        ),
        policy_checker=policy_checker,
        debounce_config=debounce_cfg,
        chunk_config=chunk_cfg,
        a2a_rate_limit=a2a_rate,
        channel_rate_limits=channel_rates,
        backoff_config=backoff,
        backoff_overrides=backoff_overrides,
        health_monitor=health,
        session_max_entries=config.session.max_entries,
        concurrency_limiter=concurrency,
        typing_indicator=typing,
        ack_config=ack_cfg,
        user_resolver=user_resolver,
        enrollment_url=config.multitenant.enrollment_url,
        session_store=session_store,
        streaming_update_interval_ms=(
            config.streaming.update_interval_ms if config.streaming.enabled else None
        ),
        agent_card_path=config.a2a_agent_card_path,
    )


def _register_builtin_channels(
    router: Router, config: GatewayConfig
) -> list[ChannelAdapter]:
    webhook_adapters: list[ChannelAdapter] = []

    for acct in config.slack_accounts:
        from gateway.channels.slack import SlackAdapter

        router.register(
            SlackAdapter(
                bot_token=acct.bot_token,
                app_token=acct.app_token,
                account_id=acct.account_id,
            ),
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )

    for acct in config.whatsapp_accounts:
        from gateway.channels.whatsapp import WhatsAppAdapter

        adapter = WhatsAppAdapter(
            access_token=acct.access_token,
            phone_number_id=acct.phone_number_id,
            verify_token=acct.verify_token,
            app_secret=acct.app_secret,
            account_id=acct.account_id,
        )
        router.register(
            adapter,
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )
        webhook_adapters.append(adapter)

    for acct in config.google_chat_accounts:
        from gateway.channels.google_chat import GoogleChatAdapter

        adapter = GoogleChatAdapter(
            service_account_path=acct.service_account_path,
            account_id=acct.account_id,
            audience=acct.audience,
        )
        router.register(
            adapter,
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )
        webhook_adapters.append(adapter)

    for acct in config.discord_accounts:
        from gateway.channels.discord import DiscordAdapter

        router.register(
            DiscordAdapter(
                bot_token=acct.bot_token,
                account_id=acct.account_id,
            ),
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )

    for acct in config.telegram_accounts:
        from gateway.channels.telegram import TelegramAdapter

        router.register(
            TelegramAdapter(
                bot_token=acct.bot_token,
                account_id=acct.account_id,
                link_store=_get_link_store(router),
            ),
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )

    for acct in config.email_accounts:
        from gateway.channels.email import EmailAdapter

        router.register(
            EmailAdapter(
                listen_host=acct.listen_host,
                listen_port=acct.listen_port,
                smtp_host=acct.smtp_host,
                smtp_port=acct.smtp_port,
                from_address=acct.from_address,
                smtp_user=acct.smtp_user,
                smtp_password=acct.smtp_password,
                account_id=acct.account_id,
            ),
            features=acct.features,
            context_template=acct.context_template,
            context_enabled=acct.context_enabled,
        )

    return webhook_adapters


def _register_configured_custom_channels(
    router: Router, config: GatewayConfig
) -> list[ChannelAdapter]:
    webhook_adapters: list[ChannelAdapter] = []
    for custom in config.custom_channels:
        if "." not in custom.class_path:
            raise ValueError(
                f"custom channel class_path must be a dotted path,"
                f" got: {custom.class_path!r}"
            )
        module_path, class_name = custom.class_path.rsplit(".", 1)
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name, None)
        if cls is None:
            raise ImportError(
                f"{custom.class_path}: {class_name!r} not found in module {module_path!r}"
            )
        if not (isinstance(cls, type) and issubclass(cls, ChannelAdapter)):
            raise TypeError(f"{custom.class_path} is not a ChannelAdapter subclass")
        adapter = cls(account_id=custom.account_id, **custom.kwargs)
        router.register(adapter, features=custom.features)
        if hasattr(adapter, "router"):
            webhook_adapters.append(adapter)
    return webhook_adapters


def _register_extra_custom_channels(
    router: Router, adapters: list[ChannelAdapter]
) -> list[ChannelAdapter]:
    webhook_adapters: list[ChannelAdapter] = []
    for adapter in adapters:
        router.register(adapter)
        if hasattr(adapter, "router"):
            webhook_adapters.append(adapter)
    return webhook_adapters


def _register_health_routes(
    app: FastAPI,
    router: Router,
    health: HealthMonitor | None,
    config: GatewayConfig,
) -> None:
    @app.get("/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready", response_model=None)
    async def ready() -> dict[str, str] | JSONResponse:
        if health and not health.is_ready():
            return JSONResponse(
                status_code=503,
                content={"status": "not ready"},
            )
        return {"status": "ok"}

    @app.get("/health")
    async def health_endpoint() -> dict[str, Any]:
        base: dict[str, object] = {
            "status": "ok",
            "channels": list(router.channels.keys()),
            "a2a_server": config.a2a_server_url,
        }
        if health:
            base.update(health.get_status())
        caps = router.get_cached_capabilities()
        if caps:
            base["agent_capabilities"] = {
                "streaming": caps.streaming,
                "max_message_length": caps.max_message_length,
                "supported_content_types": caps.supported_content_types,
            }
        return base


def _build_user_resolver(
    config: GatewayConfig, session_factory: Any
) -> UserResolver:
    """Single-user mode → IdentityResolver. Multitenant → DbUserResolver."""
    if not config.multitenant.enabled:
        return IdentityResolver()
    # Imported here to avoid a hard dependency when single-user mode is used
    # without a populated DB.
    from gateway.core.user_links import DbUserResolver

    if session_factory is None:
        raise RuntimeError(
            "multitenant mode requires a DB session factory; check database config"
        )
    return DbUserResolver(session_factory)


def _build_session_store(
    config: GatewayConfig, session_factory: Any
) -> SessionStoreProtocol:
    """In single-user mode (and tests) keep the fast in-memory LRU. In
    multitenant mode default to the DB-backed store so contextIds survive
    restarts. Explicit ``session.store`` config overrides either default."""
    store = config.session.store
    if not store:
        store = "db" if config.multitenant.enabled else "memory"
    if store == "memory":
        return InMemorySessionStore(max_entries=config.session.max_entries)
    if store == "db":
        if session_factory is None:
            raise RuntimeError("session.store='db' requires a database")
        return DbSessionStore(
            session_factory, retention_days=config.session.db_retention_days
        )
    raise ValueError(f"unknown session.store: {store!r}")


async def _background_sweeps(router: Router, session_factory: Any) -> None:
    """Periodic cleanup of expired link tokens and stale session rows.

    Runs forever (hourly) until cancelled at shutdown. Failures are logged
    and swallowed so a single bad sweep doesn't kill the loop.
    """
    from gateway.core.session import DbSessionStore
    from gateway.core.user_links import UserLinkStore

    link_store: UserLinkStore | None = None
    resolver = router.user_resolver
    if hasattr(resolver, "store"):
        link_store = resolver.store

    session_store = router._session_store
    db_session_store: DbSessionStore | None = (
        session_store if isinstance(session_store, DbSessionStore) else None
    )

    SWEEP_INTERVAL_S = 3600
    try:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_S)
            if link_store is not None:
                try:
                    purged = await link_store.purge_expired_tokens()
                    if purged:
                        logger.info("sweep: purged %d expired link tokens", purged)
                except Exception:
                    logger.exception("sweep: link-token purge failed")
            if db_session_store is not None:
                try:
                    evicted = await db_session_store.evict_stale()
                    if evicted:
                        logger.info("sweep: evicted %d stale sessions", evicted)
                except Exception:
                    logger.exception("sweep: session eviction failed")
    except asyncio.CancelledError:
        return


def _build_a2a_auth(config: GatewayConfig) -> AuthProvider | None:
    a = config.a2a_auth
    if not a or not a.type:
        return None
    if a.type == "google_id_token":
        return GoogleIDTokenAuth(audience=config.a2a_server_url)
    if a.type == "google_access_token":
        return GoogleAccessTokenAuth(scopes=a.scopes if a.scopes else None)
    if a.type == "token":
        if not a.token:
            raise ValueError("A2A auth type 'token' requires a token value")
        return StaticTokenAuth(token=a.token)
    raise ValueError(f"unknown A2A auth type: {a.type!r}")


def _build_ack(config: GatewayConfig) -> dict[str, dict] | None:
    a = config.ack
    if not a:
        return None
    return {
        "slack": a.slack,
        "whatsapp": a.whatsapp,
        "google_chat": a.google_chat,
    }


def _build_typing(config: GatewayConfig) -> TypingIndicator | None:
    t = config.typing
    if not t or not t.enabled:
        return None
    return TypingIndicator(ttl_seconds=t.ttl_seconds)


def _build_concurrency(config: GatewayConfig) -> ConcurrencyLimiter | None:
    if not config.concurrency.enabled:
        return None
    return ConcurrencyLimiter(config.concurrency)


def _build_health(config: GatewayConfig) -> HealthMonitor | None:
    if not config.health.enabled:
        return None
    return HealthMonitor(stale_timeout_seconds=config.health.stale_timeout_seconds)


def _build_policy_checker(config: GatewayConfig) -> GroupPolicyChecker | None:
    gp = config.group_policies
    if not gp:
        return None

    policies: dict[str, GroupPolicyConfig] = {}
    for channel, entry in [
        ("slack", gp.slack),
        ("whatsapp", gp.whatsapp),
        ("google_chat", gp.google_chat),
        ("telegram", gp.telegram),
        ("discord", gp.discord),
        ("email", gp.email),
    ]:
        mode = GroupMode(entry.mode)
        overrides = {k: GroupMode(v) for k, v in entry.overrides.items()}
        policies[channel] = GroupPolicyConfig(mode=mode, overrides=overrides)

    return GroupPolicyChecker(policies)


def _build_debounce(config: GatewayConfig) -> DebounceConfig | None:
    d = config.debounce
    if not d.enabled:
        return None
    return DebounceConfig(
        window_ms=d.window_ms,
        max_messages=d.max_messages,
        max_chars=d.max_chars,
    )


def _build_chunk(config: GatewayConfig) -> ChunkConfig | None:
    if not config.chunking.enabled:
        return None
    return ChunkConfig(
        mode=ChunkMode(config.chunking.mode),
        default_limit=config.chunking.default_limit,
    )


def _build_rate_limiting(
    config: GatewayConfig,
) -> tuple[
    RateLimitConfig | None,
    dict[str, RateLimitConfig] | None,
    BackoffConfig,
    dict[str, BackoffConfig] | None,
]:
    rl = config.rate_limiting

    backoff = BackoffConfig(
        initial=rl.backoff.initial,
        factor=rl.backoff.factor,
        max_delay=rl.backoff.max_delay,
        max_retries=rl.backoff.max_retries,
    )

    backoff_overrides: dict[str, BackoffConfig] | None = None
    if rl.backoff_overrides:
        backoff_overrides = {
            ch: BackoffConfig(
                initial=bo.initial,
                factor=bo.factor,
                max_delay=bo.max_delay,
                max_retries=bo.max_retries,
            )
            for ch, bo in rl.backoff_overrides.items()
        }

    if not rl.enabled:
        return None, None, backoff, backoff_overrides

    a2a_rate = RateLimitConfig(
        max_requests=rl.a2a.max_requests,
        window_seconds=rl.a2a.window_seconds,
    )

    channel_rate = RateLimitConfig(
        max_requests=rl.channel.max_requests,
        window_seconds=rl.channel.window_seconds,
    )
    channel_rates: dict[str, RateLimitConfig] = dict.fromkeys(
        ("slack", "whatsapp", "google_chat", "email", "telegram", "discord"),
        channel_rate,
    )
    for ch, override in rl.channel_overrides.items():
        channel_rates[ch] = RateLimitConfig(
            max_requests=override.max_requests,
            window_seconds=override.window_seconds,
        )

    return a2a_rate, channel_rates, backoff, backoff_overrides
