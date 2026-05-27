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

"""The single identity seam.

Everything that needs to know "who is this inbound chat?" or "what chat
does this user have?" goes through ``UserResolver``. Two implementations:

- ``IdentityResolver`` — single-user passthrough. ``chat_id`` *is* the
  ``a2a_user_id``. Zero DB cost. No enrollment required.
- ``DbUserResolver`` — backed by the ``user_links`` table; unlinked chats
  resolve to ``None`` and the caller is expected to prompt for enrollment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ResolvedUser:
    a2a_user_id: str
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedChat:
    channel: str
    chat_id: str


class UserResolver(Protocol):
    """Maps between channel chat IDs and stable A2A user IDs."""

    async def resolve_inbound(
        self, channel: str, chat_id: str
    ) -> ResolvedUser | None:
        """Given a chat_id arriving on ``channel``, return the linked user
        (or None when unlinked)."""

    async def resolve_outbound(
        self, channel: str, a2a_user_id: str
    ) -> ResolvedChat | None:
        """Given an A2A user, find the chat to deliver to (or None)."""

    def is_required(self) -> bool:
        """If True, unlinked inbound messages should be rejected with an
        enrollment prompt. If False (single-user mode), everyone is
        implicitly "linked" — chat_id == a2a_user_id."""


class IdentityResolver:
    """Single-user mode. Channel chat_id IS the A2A user_id.

    This is what preserves the ``docker run -e TELEGRAM_BOT_TOKEN=...``
    experience: the gateway needs zero state to work, the agent sees the
    raw Telegram user_id as the end-user identity, and there's no
    enrollment step.
    """

    async def resolve_inbound(
        self, channel: str, chat_id: str
    ) -> ResolvedUser | None:
        return ResolvedUser(a2a_user_id=chat_id)

    async def resolve_outbound(
        self, channel: str, a2a_user_id: str
    ) -> ResolvedChat | None:
        return ResolvedChat(channel=channel, chat_id=a2a_user_id)

    def is_required(self) -> bool:
        return False
