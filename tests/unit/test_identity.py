from __future__ import annotations

from gateway.core.identity import IdentityResolver


async def test_identity_resolver_passthrough_inbound():
    r = IdentityResolver()
    resolved = await r.resolve_inbound("telegram", "12345")
    assert resolved is not None
    assert resolved.a2a_user_id == "12345"
    assert resolved.display_name is None


async def test_identity_resolver_passthrough_outbound():
    r = IdentityResolver()
    resolved = await r.resolve_outbound("telegram", "user_42")
    assert resolved is not None
    assert resolved.channel == "telegram"
    assert resolved.chat_id == "user_42"


def test_identity_resolver_not_required():
    assert IdentityResolver().is_required() is False
