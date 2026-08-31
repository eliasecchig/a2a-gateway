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

"""A2A push endpoint: deliver A2A messages to channel adapters."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

import httpx
from a2a.helpers import get_message_text
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
)

from gateway.core.session import session_key_with_identity
from gateway.core.types import OutboundMessage

if TYPE_CHECKING:
    from fastapi import FastAPI

    from gateway.core.router import Router

logger = logging.getLogger(__name__)

PUSH_PATH = "/push"

CHANNEL_KEY = "gateway/channel"
RECIPIENT_KEY = "gateway/recipient_id"
THREAD_KEY = "gateway/thread_id"
CONVERSATION_KEY = "gateway/conversation_id"
CONTEXT_ID_KEY = "gateway/context_id"
A2A_USER_ID_KEY = "gateway/a2a_user_id"
AGENT_KEY = "gateway/agent"


class PushRoutingError(Exception):
    """Raised when an inbound A2A message lacks valid routing metadata."""


def _require_string(metadata: dict, key: str) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value:
        raise PushRoutingError(f"missing or empty required metadata field: {key!r}")
    return value


def _optional_string(metadata: dict, key: str) -> str | None:
    value = metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise PushRoutingError(
            f"metadata field {key!r} must be a non-empty string when present"
        )
    return value


class GatewayPushExecutor(AgentExecutor):
    """Routes inbound A2A messages to a channel adapter via the Router."""

    def __init__(self, router: Router) -> None:
        self._router = router

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        if message is None:
            raise PushRoutingError("message is required")

        metadata = dict(message.metadata or {})
        channel = _require_string(metadata, CHANNEL_KEY)
        recipient_id_raw = _optional_string(metadata, RECIPIENT_KEY)
        a2a_user_id = _optional_string(metadata, A2A_USER_ID_KEY)
        if recipient_id_raw and a2a_user_id:
            raise PushRoutingError(
                f"specify exactly one of {RECIPIENT_KEY!r} or {A2A_USER_ID_KEY!r}, not both"
            )
        if not recipient_id_raw and not a2a_user_id:
            raise PushRoutingError(
                f"missing routing target: provide {RECIPIENT_KEY!r} or {A2A_USER_ID_KEY!r}"
            )
        recipient_id: str
        if a2a_user_id:
            # Links are keyed by the full ``adapter.name`` (e.g.
            # "slack:workspace_a"), the same value inbound messages carry,
            # so resolve against ``channel`` as-is rather than a stripped
            # base type.
            resolved = await self._router.user_resolver.resolve_outbound(
                channel, a2a_user_id
            )
            if resolved is None:
                raise PushRoutingError(
                    f"no linked {channel} chat for a2a_user_id={a2a_user_id!r}"
                )
            recipient_id = resolved.chat_id
        else:
            # Guaranteed non-None: the guards above reject the case where
            # both recipient_id_raw and a2a_user_id are absent.
            assert recipient_id_raw is not None
            recipient_id = recipient_id_raw
        thread_id = _optional_string(metadata, THREAD_KEY)
        conversation_id = _optional_string(metadata, CONVERSATION_KEY)
        context_id = _optional_string(metadata, CONTEXT_ID_KEY)
        agent_name = _optional_string(metadata, AGENT_KEY) or _optional_string(metadata, "agent")
        text = get_message_text(message)
        if not text:
            raise PushRoutingError("message has no text parts")

        adapter = self._router.channels.get(channel)
        if adapter is None:
            available = sorted(self._router.channels)
            raise PushRoutingError(
                f"channel {channel!r} not registered (available: {available})"
            )

        outbound = OutboundMessage(
            channel=channel,
            recipient_id=recipient_id,
            text=text,
            thread_id=thread_id,
            conversation_id=conversation_id,
        )
        if context_id:
            # Bind the context against the SAME key the inbound pipeline
            # will compute when the user replies. Inbound resolves the
            # sender chat_id to an a2a_user_id, so we must do the same here
            # (the recipient_id is that chat_id). In single-user mode the
            # resolver passes the id through unchanged.
            resolved_user = await self._router.user_resolver.resolve_inbound(
                channel, recipient_id
            )
            resolved_user_id = (
                resolved_user.a2a_user_id if resolved_user is not None else None
            )
            key = session_key_with_identity(
                channel=channel,
                conversation_id=conversation_id,
                sender_id=recipient_id,
                a2a_user_id=resolved_user_id,
                thread_id=thread_id,
            )
            if agent_name and self._router.agents:
                key = f"{key}@{agent_name}"
            await self._router._session_store.update(key, context_id)
        try:
            message_id = await adapter.send(outbound)
        except (OSError, httpx.HTTPError, RuntimeError, ValueError) as exc:
            logger.exception("push delivery failed on channel %s", channel)
            raise PushRoutingError(f"adapter send failed: {exc}") from exc

        reply_meta = {"gateway/message_id": message_id} if message_id else None
        reply = Message(
            message_id=uuid.uuid4().hex,
            role=Role.ROLE_AGENT,
            parts=[Part(text=f"delivered to {channel}")],
            context_id=context.context_id,
            metadata=reply_meta,
        )
        await event_queue.enqueue_event(reply)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return None


def build_push_agent_card(
    router: Router, public_base_url: str | None = None
) -> AgentCard:
    skills = [
        AgentSkill(
            id=f"send_{name}",
            name=f"Send via {name}",
            description=(
                f"Deliver a message through the {name!r} channel adapter. "
                f"Set message.metadata[{CHANNEL_KEY!r}] to {name!r}, and "
                f"EITHER message.metadata[{RECIPIENT_KEY!r}] (the raw "
                f"platform user/chat ID) OR message.metadata[{A2A_USER_ID_KEY!r}] "
                "(an A2A user id the gateway will resolve to a linked chat). "
                f"Optionally set message.metadata[{CONTEXT_ID_KEY!r}] "
                "to bind subsequent inbound replies to the same A2A context."
            ),
            tags=["push", "outbound", name],
        )
        for name in sorted(router.channels)
    ]
    base = public_base_url.rstrip("/") if public_base_url else ""
    interface_url = f"{base}{PUSH_PATH}"
    return AgentCard(
        name="a2a-gateway-push",
        description=(
            "Outbound delivery surface. Send an A2A message with channel "
            "routing metadata and the gateway forwards it to the matching "
            "channel adapter."
        ),
        version="1.0",
        default_input_modes=["text"],
        default_output_modes=["text"],
        capabilities=AgentCapabilities(streaming=False),
        skills=skills,
        supported_interfaces=[
            AgentInterface(
                url=interface_url,
                protocol_version="1.0",
                protocol_binding="JSONRPC",
            )
        ],
    )


def mount_push_a2a_routes(
    app: FastAPI, router: Router, public_base_url: str | None = None
) -> None:
    agent_card = build_push_agent_card(router, public_base_url=public_base_url)
    handler = DefaultRequestHandler(
        agent_executor=GatewayPushExecutor(router),
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )
    for route in create_agent_card_routes(
        agent_card, card_url=f"{PUSH_PATH}/.well-known/agent-card.json"
    ):
        app.router.routes.append(route)
    for route in create_jsonrpc_routes(handler, rpc_url=PUSH_PATH):
        app.router.routes.append(route)
