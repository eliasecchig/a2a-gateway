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

Channel-agnostic: the route accepts any ``{channel}`` segment as long as
an adapter by that name is registered on the Router. Each adapter
contributes its own ``enrollment_deep_link(token)`` formatter (returning
None when the platform has no native deep link, in which case clients
should instruct users to send ``connect <token>`` to the bot in DM).
"""

from __future__ import annotations

import logging
import secrets
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from gateway.core.user_links import UserLinkStore

if TYPE_CHECKING:
    from gateway.core.router import Router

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


def build_links_router(
    router: Router,
    store: UserLinkStore,
    admin_token: str,
    token_ttl_seconds: int,
) -> APIRouter:
    def _auth(request: Request) -> None:
        _require_admin(request, admin_token)

    fastapi_router = APIRouter(
        prefix=ADMIN_PATH_PREFIX,
        tags=["admin-links"],
        dependencies=[Depends(_auth)],
    )

    def _resolve_adapter(channel: str):
        # Accept either the bare channel type ("telegram") or a
        # multi-account name ("telegram:workspace_a"). The Router's
        # ``channels`` dict is keyed by ``adapter.name`` which is the
        # latter form for non-default accounts.
        adapter = router.channels.get(channel)
        if adapter is not None:
            return adapter
        # Convenience: caller passed "telegram" but only "telegram:foo"
        # is registered. Pick the first matching one deterministically.
        prefix = f"{channel}:"
        for name, adapter in sorted(router.channels.items()):
            if name == channel or name.startswith(prefix):
                return adapter
        return None

    @fastapi_router.post(
        "/{channel}/token",
        response_model=MintTokenResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def mint_token(
        channel: str, body: MintTokenRequest
    ) -> MintTokenResponse:
        adapter = _resolve_adapter(channel)
        if adapter is None:
            registered = sorted(router.channels)
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"channel {channel!r} is not registered "
                    f"(available: {registered})"
                ),
            )
        # Use the RESOLVED adapter name (e.g. "slack:workspace_a") not
        # the user-supplied path segment ("slack"). Otherwise a
        # prefix-fallback would mint tokens whose channel is the bare
        # type while inbound messages arrive on the multi-account name,
        # causing the lookup to miss.
        token = await store.mint_token(
            a2a_user_id=body.a2a_user_id,
            channel=adapter.name,
            ttl_seconds=token_ttl_seconds,
            display_name=body.display_name,
        )
        return MintTokenResponse(
            token=token.token,
            deep_link=adapter.enrollment_deep_link(token.token),
            expires_at=token.expires_at.isoformat() + "Z",
        )

    @fastapi_router.post(
        "/{channel}/unlink",
        response_model=UnlinkResponse,
    )
    async def unlink(
        channel: str, body: UnlinkRequest
    ) -> UnlinkResponse:
        removed = await store.unlink(channel=channel, a2a_user_id=body.a2a_user_id)
        return UnlinkResponse(unlinked=removed)

    return fastapi_router
