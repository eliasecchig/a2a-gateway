"""G4: per-channel ``enrollment_deep_link`` formatters."""

from __future__ import annotations

from gateway.channels.email import EmailAdapter
from gateway.channels.whatsapp import WhatsAppAdapter
from gateway.core.channel import ChannelAdapter
from gateway.core.types import OutboundMessage


class _BareAdapter(ChannelAdapter):
    """A channel without a custom deep-link override — should fall back
    to the base ``None``."""

    channel_type = "bare"

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send(self, message: OutboundMessage) -> str | None:
        return None


def test_default_returns_none():
    a = _BareAdapter()
    assert a.enrollment_deep_link("tok123") is None


def test_whatsapp_omits_link_without_display_number():
    a = WhatsAppAdapter(
        access_token="x",
        phone_number_id="123",
        verify_token="y",
        app_secret="z",
    )
    assert a.enrollment_deep_link("tok123") is None


def test_whatsapp_returns_wame_link_when_display_number_set():
    a = WhatsAppAdapter(
        access_token="x",
        phone_number_id="123",
        verify_token="y",
        app_secret="z",
        display_phone_number="14155551234",
    )
    link = a.enrollment_deep_link("tok-abc")
    assert link is not None
    assert link.startswith("https://wa.me/14155551234?text=")
    # "connect tok-abc" URL-encoded — the space becomes %20.
    assert "connect%20tok-abc" in link


def test_whatsapp_normalizes_phone_number():
    """Operators paste numbers like '+1 (415) 555-1234'; wa.me needs bare
    digits, so the formatter strips non-digit characters."""
    a = WhatsAppAdapter(
        access_token="x",
        phone_number_id="123",
        verify_token="y",
        app_secret="z",
        display_phone_number="+1 (415) 555-1234",
    )
    link = a.enrollment_deep_link("tok-abc")
    assert link is not None
    assert link.startswith("https://wa.me/14155551234?text=")


def test_email_returns_mailto():
    a = EmailAdapter(from_address="bot@example.com")
    link = a.enrollment_deep_link("tok-xyz")
    assert link is not None
    assert link.startswith("mailto:bot@example.com?")
    assert "connect%20tok-xyz" in link


def test_email_omits_link_with_invalid_address():
    a = EmailAdapter(from_address="not-an-email")
    assert a.enrollment_deep_link("tok-xyz") is None


def test_email_handles_rfc5322_display_name():
    """from_address may be 'Agent <bot@example.com>'; the deep link
    should still target the bare address, not the display name form."""
    a = EmailAdapter(from_address="Agent Bot <bot@example.com>")
    link = a.enrollment_deep_link("tok-xyz")
    assert link is not None
    assert link.startswith("mailto:bot@example.com?")
    assert "Agent" not in link
    assert "<" not in link
    assert ">" not in link
