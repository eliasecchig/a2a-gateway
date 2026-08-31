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
import re
import time
from collections import OrderedDict

from gateway.config import AgentTargetConfig
from gateway.core.a2a_client import A2AClient, A2AResponse, A2AStreamEvent
from gateway.core.capabilities import AgentCapabilities, CapabilityDiscovery
from gateway.core.channel import ChannelAdapter
from gateway.core.chunking import CHANNEL_LIMITS, ChunkConfig, MessageChunker
from gateway.core.concurrency import ConcurrencyLimiter
from gateway.core.context import ChannelContextInjector
from gateway.core.debounce import DebounceConfig, Debouncer
from gateway.core.health import HealthMonitor
from gateway.core.identity import IdentityResolver, UserResolver
from gateway.core.mailbox import MailboxManager, default_mailbox_manager
from gateway.core.markdown import get_markdown_adapter
from gateway.core.policies import GroupPolicyChecker
from gateway.core.rate_limit import (
    BackoffConfig,
    RateLimitConfig,
    RateLimiter,
    RetryWithBackoff,
)
from gateway.core.session import (
    InMemorySessionStore,
    SessionState,
    SessionStoreProtocol,
    session_key_for,
)
from gateway.core.types import Attachment, InboundMessage, OutboundMessage
from gateway.core.typing_indicator import TypingIndicator
from gateway.core.user_links import LinkError, TokenInvalid

logger = logging.getLogger(__name__)


class Router:
    def __init__(
        self,
        a2a_client: A2AClient,
        *,
        policy_checker: GroupPolicyChecker | None = None,
        debounce_config: DebounceConfig | None = None,
        chunk_config: ChunkConfig | None = None,
        a2a_rate_limit: RateLimitConfig | None = None,
        channel_rate_limits: dict[str, RateLimitConfig] | None = None,
        backoff_config: BackoffConfig | None = None,
        backoff_overrides: dict[str, BackoffConfig] | None = None,
        health_monitor: HealthMonitor | None = None,
        session_max_entries: int = 10_000,
        session_store: SessionStoreProtocol | None = None,
        concurrency_limiter: ConcurrencyLimiter | None = None,
        typing_indicator: TypingIndicator | None = None,
        ack_config: dict[str, dict] | None = None,
        streaming_update_interval_ms: int | None = None,
        agent_card_path: str = "/.well-known/agent-card.json",
        user_resolver: UserResolver | None = None,
        enrollment_url: str = "",
        agents: dict[str, AgentTargetConfig] | None = None,
        mailbox_manager: MailboxManager | None = None,
    ) -> None:
        self.a2a = a2a_client
        self.agents: dict[str, AgentTargetConfig] = agents or {}
        self._mailbox_manager: MailboxManager = mailbox_manager or default_mailbox_manager
        self._agent_clients: dict[str, A2AClient] = {}
        self.channels: dict[str, ChannelAdapter] = {}
        self._user_resolver: UserResolver = user_resolver or IdentityResolver()
        self._enrollment_url = enrollment_url
        self._session_store: SessionStoreProtocol = session_store or InMemorySessionStore(
            max_entries=session_max_entries
        )
        self._account_features: dict[str, dict[str, bool]] = {}
        self._health = health_monitor
        self._concurrency = concurrency_limiter
        self._typing = typing_indicator
        self._ack_config = ack_config
        self._capability_discovery = CapabilityDiscovery(agent_card_path)
        self._agent_capabilities: AgentCapabilities | None = None
        self._streaming_update_interval_ms = streaming_update_interval_ms

        self._policy = policy_checker
        self._chunker = MessageChunker(chunk_config) if chunk_config else None
        self._retry = RetryWithBackoff(backoff_config)
        self._channel_retries: dict[str, RetryWithBackoff] = {}
        if backoff_overrides:
            for ch, bo in backoff_overrides.items():
                self._channel_retries[ch] = RetryWithBackoff(bo)

        self._a2a_limiter = RateLimiter(a2a_rate_limit) if a2a_rate_limit else None
        self._channel_limiters: dict[str, RateLimiter] = {}
        if channel_rate_limits:
            for ch, cfg in channel_rate_limits.items():
                self._channel_limiters[ch] = RateLimiter(cfg)

        self._debouncer: Debouncer | None = None
        if debounce_config:
            self._debouncer = Debouncer(debounce_config, self._handle_inner)

        self._context_injector = ChannelContextInjector()
        # Per-(channel, sender) sliding-window count of enrollment
        # attempts; values are (window_start_monotonic, count). LRU-capped
        # so a flood of distinct senders can't grow it without bound.
        self._enroll_buckets: OrderedDict[tuple[str, str], tuple[float, int]] = (
            OrderedDict()
        )

    @property
    def user_resolver(self) -> UserResolver:
        return self._user_resolver

    def register(
        self,
        adapter: ChannelAdapter,
        *,
        features: dict[str, bool] | None = None,
        context_template: str = "",
        context_enabled: bool = True,
    ) -> None:
        self._context_injector.register(
            adapter.name,
            template=context_template,
            enabled=context_enabled,
        )
        if features:
            self._account_features[adapter.name] = features

        pipeline = self._debouncer.submit if self._debouncer else self._handle_inner

        if self._ack_config and self._feature_enabled(adapter.name, "ack"):
            base_ch = self._base_channel(adapter.name)
            ch_ack_config = self._ack_config.get(base_ch)

            async def _ack_then_pipeline(
                msg, _adapter=adapter, _cfg=ch_ack_config, _next=pipeline
            ):
                try:
                    await _adapter.send_ack(msg, _cfg)
                except Exception:
                    logger.debug("ack failed for %s", msg.channel)
                await _next(msg)

            adapter.on_message = _ack_then_pipeline
        else:
            adapter.on_message = pipeline

        self.channels[adapter.name] = adapter
        logger.info("registered channel: %s", adapter.name)

    def resolve_adapter(self, channel: str) -> ChannelAdapter | None:
        """Map a channel argument to a registered adapter.

        Accepts the exact registered name (``telegram`` or
        ``telegram:workspace_a``) or a bare channel type that maps to a
        single multi-account adapter (``telegram`` → ``telegram:workspace_a``).
        This is the one place that normalizes a caller-supplied channel to
        the ``adapter.name`` under which links and sessions are keyed.
        """
        adapter = self.channels.get(channel)
        if adapter is not None:
            return adapter
        prefix = f"{channel}:"
        for name, candidate in sorted(self.channels.items()):
            if name.startswith(prefix):
                return candidate
        return None

    def _feature_enabled(self, channel_name: str, feature: str) -> bool:
        acct_features = self._account_features.get(channel_name)
        if acct_features is None:
            return True
        return acct_features.get(feature, True)

    async def start_all(self) -> None:
        self._agent_capabilities = await self._capability_discovery.discover(
            self.a2a.server_url
        )
        logger.info(
            "agent capabilities: streaming=%s",
            self._agent_capabilities.streaming,
        )

        for adapter in self.channels.values():
            await adapter.start()
            if self._health:
                self._health.record_connect(adapter.name)

    def get_cached_capabilities(self) -> AgentCapabilities | None:
        return self._capability_discovery.get_cached()

    async def stop_all(self) -> None:
        if self._debouncer:
            await self._debouncer.close()
        for adapter in self.channels.values():
            if self._health:
                self._health.record_disconnect(adapter.name)
            await adapter.stop()
        await self.a2a.close()

    async def _resolve_identity(self, msg: InboundMessage) -> bool:
        """Resolve the message's sender to an A2A user identity.

        Returns True if processing should continue, False otherwise (in
        which case an enrollment prompt may have been sent). Sets
        ``msg.a2a_user_id`` as a side effect. Per-user A2A rate limits,
        session keying, and outbound metadata all key off the result.
        """
        resolved = await self._user_resolver.resolve_inbound(msg.channel, msg.sender_id)
        if resolved is None:
            if self._user_resolver.is_required():
                await self._send_enrollment_prompt(msg)
            return False
        msg.a2a_user_id = resolved.a2a_user_id
        return True

    # The magic-prefix users type in channels without native command
    # support (Slack DM, Discord DM, WhatsApp, email, …) to start the
    # enrollment handshake. Case-insensitive match; surrounding
    # whitespace tolerated.
    _ENROLLMENT_PREFIX = "connect "
    # Per-sender rate limit on enrollment attempts. Prevents abuse where
    # a bot spams ``connect <random>`` to probe for valid tokens.
    _ENROLLMENT_RATE_WINDOW_S = 60.0
    _ENROLLMENT_RATE_MAX = 5
    _ENROLLMENT_BUCKETS_MAX = 10_000

    # Tokens produced by ``secrets.token_urlsafe(24)`` use only
    # [A-Za-z0-9_-]. We refuse to treat a message as enrollment unless
    # what follows ``connect `` is exactly one token-shaped word. This
    # avoids hijacking real messages like "connect to the database"
    # for linked users in multitenant mode.
    _TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{16,}$")

    def _extract_enrollment_token(self, msg: InboundMessage) -> str | None:
        """Return the token from a ``connect <token>`` message, or None
        if the message doesn't look like an enrollment attempt.

        We require: the prefix matches, exactly one whitespace-separated
        word follows, and that word looks like a token (URL-safe charset,
        min 16 chars). Anything else falls through to the normal
        pipeline so regular messages starting with "connect" still work.
        """
        text = msg.text.strip() if msg.text else ""
        prefix = self._ENROLLMENT_PREFIX
        if len(text) < len(prefix) + 1:
            return None
        if text[: len(prefix)].lower() != prefix:
            return None
        rest = text[len(prefix) :].strip()
        # Exactly one word — extra words mean this is a plain message,
        # not an enrollment attempt.
        words = rest.split()
        if len(words) != 1:
            return None
        candidate = words[0]
        if not self._TOKEN_SHAPE.match(candidate):
            return None
        return candidate

    def _enroll_rate_check(self, msg: InboundMessage) -> bool:
        """Sliding 1-minute window per (channel, sender). True ⇒ allowed,
        False ⇒ rate-limited and the caller should refuse with a
        message instead of touching the store."""
        key = (msg.channel, msg.sender_id)
        now = time.monotonic()
        window_start, count = self._enroll_buckets.get(key, (now, 0))
        if now - window_start >= self._ENROLLMENT_RATE_WINDOW_S:
            window_start, count = now, 0
        allowed = count < self._ENROLLMENT_RATE_MAX
        self._enroll_buckets[key] = (
            (window_start, count + 1) if allowed else (window_start, count)
        )
        self._enroll_buckets.move_to_end(key)
        while len(self._enroll_buckets) > self._ENROLLMENT_BUCKETS_MAX:
            self._enroll_buckets.popitem(last=False)
        return allowed

    async def _maybe_consume_enrollment(self, msg: InboundMessage) -> bool:
        """If this message looks like ``connect <token>``, consume the
        token and write the link. Returns True iff the pipeline should
        stop here (either because we linked, or because we surfaced a
        recognized-but-bad-token error to the user).

        No-op in single-user mode (no link store available).
        """
        link_store = getattr(self._user_resolver, "store", None)
        if link_store is None:
            return False
        token = self._extract_enrollment_token(msg)
        if token is None:
            return False
        adapter = self.channels.get(msg.channel)
        if msg.is_group:
            await self._safe_reply(
                adapter, msg, "Please link from a direct chat, not a group."
            )
            return True
        if not self._enroll_rate_check(msg):
            logger.info("enrollment rate-limited for %s/%s", msg.channel, msg.sender_id)
            await self._safe_reply(
                adapter,
                msg,
                "Too many link attempts. Please wait a minute and try again.",
            )
            return True
        await self._do_enrollment(link_store, adapter, msg, token)
        return True

    async def _do_enrollment(
        self,
        link_store,
        adapter: ChannelAdapter | None,
        msg: InboundMessage,
        token: str,
    ) -> None:
        try:
            claim = await link_store.consume_token(token)
        except TokenInvalid as exc:
            logger.info("link token rejected: %s", exc)
            await self._safe_reply(
                adapter,
                msg,
                "That link is invalid or expired. Please request a new one.",
            )
            return
        except LinkError:
            logger.exception("link token consume failed")
            await self._safe_reply(
                adapter,
                msg,
                "Something went wrong linking your account. Please try again.",
            )
            return
        try:
            link = await link_store.upsert_link(
                claim,
                chat_id=msg.sender_id,
                display_name=msg.sender_name or None,
            )
        except LinkError:
            logger.exception("link upsert failed")
            await self._safe_reply(
                adapter,
                msg,
                "Something went wrong saving your link. Please try again.",
            )
            return
        name = link.display_name or link.a2a_user_id
        await self._safe_reply(
            adapter,
            msg,
            f"✅ Linked! You're now connected as {name}. Send any message to chat.",
        )

    async def _safe_reply(
        self, adapter: ChannelAdapter | None, msg: InboundMessage, text: str
    ) -> None:
        if adapter is None:
            return
        try:
            await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text=text,
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                )
            )
        except Exception:
            logger.exception("enrollment reply send failed")

    async def _send_enrollment_prompt(self, msg: InboundMessage) -> None:
        """Reply to an unlinked user with a "go connect your account" hint."""
        adapter = self.channels.get(msg.channel)
        if adapter is None:
            return
        if self._enrollment_url:
            text = (
                f"Hi! You're not linked to an account yet. "
                f"Visit {self._enrollment_url} to connect."
            )
        else:
            text = (
                "Hi! You're not linked to an account yet. "
                "Please contact your administrator to set up access."
            )
        try:
            await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text=text,
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                )
            )
        except Exception:
            logger.exception("failed to send enrollment prompt")

    @staticmethod
    def _base_channel(channel: str) -> str:
        return channel.partition(":")[0]

    async def _should_continue(self, msg: InboundMessage) -> bool:
        """Run the pre-pipeline gates: group policy, magic-prefix
        enrollment, and identity resolution. Returns False if the
        message has been handled or rejected at this stage."""
        if self._policy and not self._policy.should_process(msg):
            return False
        # Magic-prefix enrollment: if the user typed ``connect <token>``
        # in a DM and we're in multitenant mode, consume the token and
        # short-circuit. Channel-agnostic alternative to Telegram's
        # native /start handler.
        if await self._maybe_consume_enrollment(msg):
            return False
        return await self._resolve_identity(msg)

    async def _handle_inner(self, msg: InboundMessage) -> None:
        if not await self._should_continue(msg):
            return

        target_agent, client = self._resolve_target_agent(msg.text)
        agent_name = target_agent.name if target_agent else ("default" if self.agents else None)
        base_session_key = session_key_for(msg)
        session_key = f"{base_session_key}@{agent_name}" if agent_name else base_session_key
        session = await self._session_store.get(session_key)
        text = self._context_injector.inject(msg.text, msg.channel, session)
        base_ch = self._base_channel(msg.channel)

        if self._health:
            self._health.record_heartbeat(msg.channel)

        log_extra = {
            "channel": msg.channel,
            "sender_id": msg.sender_id,
            "a2a_user_id": msg.a2a_user_id,
        }
        logger.info(
            "[%s] %s: %s",
            msg.channel,
            msg.sender_name,
            msg.text[:80],
            extra=log_extra,
        )
        logger.debug("[%s] user: %s", msg.channel, msg.text)

        if self._a2a_limiter:
            await self._a2a_limiter.acquire(f"{base_ch}:{msg.a2a_user_id}")

        adapter = self.channels.get(msg.channel)
        if self._typing and adapter and self._feature_enabled(msg.channel, "typing"):
            await self._typing.start(
                adapter,
                session_key,
                msg.conversation_id or msg.sender_id,
                msg.thread_id,
            )

        use_streaming = (
            self._streaming_update_interval_ms is not None
            and self._agent_capabilities is not None
            and self._agent_capabilities.streaming
            and adapter is not None
            and adapter.supports_editing
        )

        try:
            if use_streaming:
                assert adapter is not None
                await self._handle_streaming(
                    msg=msg,
                    session=session,
                    session_key=session_key,
                    base_ch=base_ch,
                    adapter=adapter,
                    log_extra=log_extra,
                    text=text,
                )
                return

            result = await self._call_a2a(msg, session, session_key, log_extra, text=text)
        finally:
            if self._typing:
                await self._typing.stop(session_key)

        if result is None:
            return
        resp, a2a_ms = result

        await self._session_store.update(session_key, resp.context_id)

        formatted_text = get_markdown_adapter(base_ch).format_text(resp.text)

        chunks = (
            self._chunker.chunk(formatted_text, base_ch)
            if self._chunker
            else [formatted_text]
        )

        logger.info(
            "[%s] response: %d chars, %d chunk(s), %.0fms",
            msg.channel,
            len(resp.text),
            len(chunks),
            a2a_ms,
            extra={
                **log_extra,
                "a2a_duration_ms": round(a2a_ms, 1),
                "chunks_sent": len(chunks),
            },
        )
        logger.debug("[%s] agent: %s", msg.channel, resp.text)

        if not adapter:
            return

        await self._send_chunks(
            adapter=adapter,
            msg=msg,
            base_ch=base_ch,
            chunks=chunks,
            attachments=resp.attachments,
        )

    async def _send_chunks(
        self,
        *,
        adapter: ChannelAdapter,
        msg: InboundMessage,
        base_ch: str,
        chunks: list[str],
        attachments: list[Attachment],
    ) -> None:
        limiter = self._channel_limiters.get(base_ch)
        for i, chunk_text in enumerate(chunks):
            is_last = i == len(chunks) - 1
            reply = OutboundMessage(
                channel=msg.channel,
                recipient_id=msg.sender_id,
                text=chunk_text,
                thread_id=msg.thread_id,
                conversation_id=msg.conversation_id,
                attachments=attachments if is_last else [],
            )
            if limiter:
                await limiter.acquire()
            await adapter.send(reply)

    async def _handle_streaming(
        self,
        *,
        msg: InboundMessage,
        session: SessionState,
        session_key: str,
        base_ch: str,
        adapter: ChannelAdapter,
        log_extra: dict[str, str | None],
        text: str,
    ) -> None:
        t0 = time.monotonic()
        interval_s = (self._streaming_update_interval_ms or 500) / 1000.0
        last_update = 0.0
        sent_msg_id: str | None = None
        accumulated_text = ""
        final_event: A2AStreamEvent | None = None

        retry = self._get_retry(msg.channel)
        try:
            async for event in retry.execute_stream(
                self.a2a.send_message_stream,
                text=text,
                context_id=session.context_id,
                end_user_id=msg.a2a_user_id,
                channel=self._base_channel(msg.channel),
            ):
                if event.text:
                    accumulated_text = event.text

                if event.is_final:
                    final_event = event
                    break

                sent_msg_id, last_update = await self._maybe_emit_partial(
                    accumulated_text=accumulated_text,
                    sent_msg_id=sent_msg_id,
                    last_update=last_update,
                    interval_s=interval_s,
                    adapter=adapter,
                    msg=msg,
                    base_ch=base_ch,
                )
        except Exception:
            logger.exception("streaming A2A call failed for session %s", session_key)
            if self._health:
                self._health.record_error(msg.channel, "a2a_stream_failed")
            await self._send_streaming_error(adapter=adapter, msg=msg)
            return
        finally:
            if self._typing:
                await self._typing.stop(session_key)

        a2a_ms = (time.monotonic() - t0) * 1000

        if final_event and final_event.text:
            accumulated_text = final_event.text

        if final_event:
            await self._session_store.update(session_key, final_event.context_id)

        await self._finalize_streamed_message(
            accumulated_text=accumulated_text,
            sent_msg_id=sent_msg_id,
            adapter=adapter,
            msg=msg,
            base_ch=base_ch,
            final_event=final_event,
        )

        logger.info(
            "[%s] streamed response: %d chars, %.0fms",
            msg.channel,
            len(accumulated_text),
            a2a_ms,
            extra={
                **log_extra,
                "a2a_duration_ms": round(a2a_ms, 1),
                "streaming": True,
            },
        )
        logger.debug("[%s] agent: %s", msg.channel, accumulated_text)

    @staticmethod
    def _truncate_to_channel_limit(text: str, base_ch: str) -> str:
        limit = CHANNEL_LIMITS.get(base_ch, 0)
        if limit <= 0 or len(text) <= limit:
            return text
        return text[: max(limit - 1, 0)].rstrip() + "…"

    async def _maybe_emit_partial(
        self,
        *,
        accumulated_text: str,
        sent_msg_id: str | None,
        last_update: float,
        interval_s: float,
        adapter: ChannelAdapter,
        msg: InboundMessage,
        base_ch: str,
    ) -> tuple[str | None, float]:
        now = time.monotonic()
        if not accumulated_text or (now - last_update) < interval_s:
            return sent_msg_id, last_update

        formatted = get_markdown_adapter(base_ch).format_text(accumulated_text)
        formatted = self._truncate_to_channel_limit(formatted, base_ch)
        if sent_msg_id is None:
            sent_msg_id = await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text=formatted,
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                )
            )
        else:
            await adapter.edit_message(
                sent_msg_id,
                msg.conversation_id or msg.sender_id,
                formatted,
                msg.thread_id,
            )
        return sent_msg_id, now

    async def _send_streaming_error(
        self, *, adapter: ChannelAdapter, msg: InboundMessage
    ) -> None:
        await adapter.send(
            OutboundMessage(
                channel=msg.channel,
                recipient_id=msg.sender_id,
                text="Sorry, I couldn't process your message right now.",
                thread_id=msg.thread_id,
                conversation_id=msg.conversation_id,
            )
        )

    async def _finalize_streamed_message(
        self,
        *,
        accumulated_text: str,
        sent_msg_id: str | None,
        adapter: ChannelAdapter,
        msg: InboundMessage,
        base_ch: str,
        final_event: A2AStreamEvent | None,
    ) -> None:
        formatted = get_markdown_adapter(base_ch).format_text(accumulated_text)
        chunks = (
            self._chunker.chunk(formatted, base_ch)
            if self._chunker and formatted
            else [formatted]
            if formatted
            else []
        )
        attachments = final_event.attachments if final_event else []

        if sent_msg_id is not None and chunks:
            await adapter.edit_message(
                sent_msg_id,
                msg.conversation_id or msg.sender_id,
                chunks[0],
                msg.thread_id,
            )
            overflow_chunks = chunks[1:]
        elif chunks:
            await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text=chunks[0],
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                )
            )
            overflow_chunks = chunks[1:]
        else:
            overflow_chunks = []

        for i, chunk_text in enumerate(overflow_chunks):
            is_last_chunk = i == len(overflow_chunks) - 1
            await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text=chunk_text,
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                    attachments=attachments if is_last_chunk else [],
                )
            )

        if attachments and not overflow_chunks:
            await adapter.send(
                OutboundMessage(
                    channel=msg.channel,
                    recipient_id=msg.sender_id,
                    text="",
                    thread_id=msg.thread_id,
                    conversation_id=msg.conversation_id,
                    attachments=attachments,
                )
            )

    def _get_retry(self, channel: str) -> RetryWithBackoff:
        base_ch = self._base_channel(channel)
        return self._channel_retries.get(base_ch, self._retry)

    def _resolve_target_agent(self, text: str) -> tuple[AgentTargetConfig | None, A2AClient]:
        if not self.agents or not text:
            return None, self.a2a
        lower_text = text.lower()
        for name, cfg in self.agents.items():
            candidates = [f"@{name.lower()}", name.lower()] + [m.lower() for m in cfg.mentions]
            for candidate in candidates:
                if candidate in lower_text:
                    if cfg.mode == "push" and cfg.url:
                        client = self._agent_clients.setdefault(name, A2AClient(cfg.url))
                        return cfg, client
                    return cfg, self.a2a
        return None, self.a2a

    async def _call_a2a(
        self,
        msg: InboundMessage,
        session: SessionState,
        session_key: str,
        log_extra: dict[str, str | None],
        *,
        text: str,
    ) -> tuple[A2AResponse, float] | None:
        target_agent, client = self._resolve_target_agent(text)
        agent_name = target_agent.name if target_agent else ("default" if self.agents else None)
        extra_meta = {
            "gateway/thread_id": msg.thread_id,
            "gateway/conversation_id": msg.conversation_id,
            "gateway/sender_id": msg.sender_id,
            "gateway/sender_name": msg.sender_name,
        }
        if agent_name:
            extra_meta["gateway/agent"] = agent_name

        # Mode: Mailbox pull-based queueing
        if target_agent and target_agent.mode == "mailbox" and self._mailbox_manager:
            payload = {
                "jsonrpc": "2.0",
                "method": "SendMessage",
                "params": {
                    "message": {
                        "role": "user",
                        "parts": [{"text": text}],
                        "contextId": session.context_id,
                        "metadata": {
                            "gateway/channel": self._base_channel(msg.channel),
                            "gateway/sender_id": msg.sender_id,
                            "gateway/sender_name": msg.sender_name,
                            "gateway/thread_id": msg.thread_id,
                            "gateway/conversation_id": msg.conversation_id,
                            "gateway/context_id": session.context_id,
                            "gateway/agent": agent_name,
                        }
                    }
                }
            }
            await self._mailbox_manager.enqueue(target_agent.name, payload)
            sim_resp = A2AResponse(
                text=f"Task assigned to @{target_agent.name} (enqueued to mailbox).",
                context_id=session.context_id,
            )
            return sim_resp, 10.0

        retry = self._get_retry(msg.channel)

        async def _do_call() -> tuple[A2AResponse, float]:
            t0 = time.monotonic()
            resp = await retry.execute(
                client.send_message,
                text=text,
                context_id=session.context_id,
                end_user_id=msg.a2a_user_id,
                channel=self._base_channel(msg.channel),
                extra_metadata=extra_meta,
            )
            return resp, (time.monotonic() - t0) * 1000

        try:
            if self._concurrency:
                key = self._concurrency.resolve_key(msg)
                async with self._concurrency.acquire(key):
                    return await _do_call()
            else:
                return await _do_call()
        except Exception:
            a2a_ms = 0.0
            logger.exception(
                "A2A call failed for session %s",
                session_key,
                extra={
                    **log_extra,
                    "a2a_duration_ms": round(a2a_ms, 1),
                },
            )
            if self._health:
                self._health.record_error(msg.channel, "a2a_call_failed")
            adapter = self.channels.get(msg.channel)
            if adapter:
                await adapter.send(
                    OutboundMessage(
                        channel=msg.channel,
                        recipient_id=msg.sender_id,
                        text="Sorry, I couldn't process your message right now.",
                        thread_id=msg.thread_id,
                        conversation_id=msg.conversation_id,
                    )
                )
            return None
