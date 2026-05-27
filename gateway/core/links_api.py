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

"""Admin HTTP surface for minting / revoking user-channel link tokens.

Mounted only when ``cfg.multitenant.enabled`` is True and an admin token
is configured. Single-user deploys never see these routes.
"""

from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from gateway.core.user_links import UserLinkStore

logger = logging.getLogger(__name__)


ADMIN_PATH_PREFIX = "/admin/v1/links"


class MintTokenRequest(BaseModel):
    a2a_user_id: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=255)


class MintTokenResponse(BaseModel):
    token: str
    deep_link: str | None
    expires_at: str


class UnlinkRequest(BaseModel):
    a2a_user_id: str = Field(min_length=1, max_length=255)


class UnlinkResponse(BaseModel):
    unlinked: bool


def _require_admin(request: Request, admin_token: str) -> None:
    presented = request.headers.get("X-Gateway-Admin-Token", "")
    if not admin_token:
        # Defense in depth: should never get here because the router isn't
        # mounted, but make sure we never accept an empty token.
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not presented or not secrets.compare_digest(presented, admin_token):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing X-Gateway-Admin-Token",
        )


def _telegram_deep_link(bot_username: str, token: str) -> str | None:
    if not bot_username:
        return None
    return f"https://t.me/{bot_username}?start={token}"


def build_links_router(
    store: UserLinkStore,
    admin_token: str,
    token_ttl_seconds: int,
    telegram_bot_username: str = "",
) -> APIRouter:
    def _auth(request: Request) -> None:
        _require_admin(request, admin_token)

    router = APIRouter(
        prefix=ADMIN_PATH_PREFIX,
        tags=["admin-links"],
        dependencies=[Depends(_auth)],
    )

    @router.post(
        "/{channel}/token",
        response_model=MintTokenResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def mint_token(
        channel: str, body: MintTokenRequest
    ) -> MintTokenResponse:
        if channel != "telegram":
            # v1 only supports telegram; the seam is channel-agnostic but
            # the deep-link format is platform-specific.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"channel {channel!r} not supported for linking (v1: telegram only)",
            )
        token = await store.mint_token(
            a2a_user_id=body.a2a_user_id,
            channel=channel,
            ttl_seconds=token_ttl_seconds,
            display_name=body.display_name,
        )
        return MintTokenResponse(
            token=token.token,
            deep_link=_telegram_deep_link(telegram_bot_username, token.token),
            expires_at=token.expires_at.isoformat() + "Z",
        )

    @router.post(
        "/{channel}/unlink",
        response_model=UnlinkResponse,
    )
    async def unlink(
        channel: str, body: UnlinkRequest
    ) -> UnlinkResponse:
        removed = await store.unlink(channel=channel, a2a_user_id=body.a2a_user_id)
        return UnlinkResponse(unlinked=removed)

    return router
