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
import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


@dataclass
class MailboxEntry:
    id: str
    agent_id: str
    a2a_payload: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    delivered: bool = False


class MailboxManager:
    """In-memory store-and-forward mailbox for NAT-protected or pull-based agents."""

    def __init__(self, max_per_mailbox: int = 100):
        self._mailboxes: dict[str, list[MailboxEntry]] = defaultdict(list)
        self._lock = asyncio.Lock()
        self._max_per_mailbox = max_per_mailbox

    async def enqueue(self, agent_id: str, a2a_payload: dict[str, Any]) -> MailboxEntry:
        async with self._lock:
            msg_id = f"mb-{uuid.uuid4().hex[:12]}"
            entry = MailboxEntry(
                id=msg_id,
                agent_id=agent_id,
                a2a_payload=a2a_payload,
            )
            q = self._mailboxes[agent_id]
            q.append(entry)
            if len(q) > self._max_per_mailbox:
                q.pop(0)  # Evict oldest
            logger.info("Enqueued message %s for agent mailbox '%s'", msg_id, agent_id)
            return entry

    async def get_messages(self, agent_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            q = self._mailboxes.get(agent_id, [])
            for entry in q:
                entry.delivered = True
            return [
                {
                    "id": entry.id,
                    "agent_id": entry.agent_id,
                    "a2a_payload": entry.a2a_payload,
                    "created_at": entry.created_at,
                    "status": "DELIVERED"
                }
                for entry in q
            ]

    async def acknowledge(self, agent_id: str, message_ids: list[str]) -> int:
        if not isinstance(message_ids, (list, tuple, set)):
            raise ValueError("message_ids must be a list of strings")
        async with self._lock:
            if agent_id not in self._mailboxes:
                return 0
            before_len = len(self._mailboxes[agent_id])
            id_set = {str(mid) for mid in message_ids}
            self._mailboxes[agent_id] = [
                e for e in self._mailboxes[agent_id] if e.id not in id_set
            ]
            acked_count = before_len - len(self._mailboxes[agent_id])
            logger.info("Acknowledged %d message(s) in mailbox '%s'", acked_count, agent_id)
            return acked_count


# Global default manager
default_mailbox_manager = MailboxManager()


def mount_mailbox_routes(app: Any, manager: MailboxManager | None = None) -> None:
    mgr = manager or default_mailbox_manager
    router = APIRouter(prefix="/v1/mailbox", tags=["mailbox"])

    @router.get("/{agent_id}")
    async def get_mailbox(agent_id: str):
        messages = await mgr.get_messages(agent_id)
        return JSONResponse(content=messages)

    @router.post("/{agent_id}/ack")
    async def ack_mailbox(agent_id: str, request: Request):
        try:
            body = await request.json()
            message_ids = body.get("message_ids", [])
            if not isinstance(message_ids, list):
                raise HTTPException(status_code=400, detail="message_ids must be a list of strings")
            count = await mgr.acknowledge(agent_id, message_ids)
            return JSONResponse(content={"status": "ok", "acknowledged": count})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid ACK request: {e}")

    app.include_router(router)
    logger.info("Mounted /v1/mailbox routes for pull-based agent ingress")
