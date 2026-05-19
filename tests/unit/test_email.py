from __future__ import annotations

from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock

import pytest

from gateway.channels.email import (
    EmailAdapter,
    _html_to_text,
    _InboundHandler,
    _parse_message_ids,
    _thread_root,
)
from gateway.core.types import Attachment, OutboundMessage


def _build_inbound(
    *,
    from_addr: str = "alice@example.com",
    subject: str = "hello",
    msg_id: str = "<a@example.com>",
    in_reply_to: str = "",
    references: str = "",
    text_plain: str | None = None,
    text_html: str | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = "bot@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references

    if text_plain is not None and text_html is not None:
        msg.set_content(text_plain)
        msg.add_alternative(text_html, subtype="html")
    elif text_html is not None:
        msg.set_content(text_html, subtype="html")
    else:
        msg.set_content(text_plain or "")
    return msg


class TestHTMLConversion:
    def test_strips_tags(self):
        assert _html_to_text("<p>Hello <b>world</b></p>") == "Hello world"

    def test_drops_script_and_style(self):
        out = _html_to_text(
            "<p>visible</p><script>alert(1)</script><style>x{}</style>"
        )
        assert "alert" not in out
        assert "x{}" not in out
        assert "visible" in out

    def test_newlines_for_block_elements(self):
        out = _html_to_text("<p>one</p><p>two</p>")
        assert "one" in out
        assert "two" in out
        assert "\n" in out

    def test_decodes_entities(self):
        assert _html_to_text("Tom &amp; Jerry") == "Tom & Jerry"


class TestMessageIDParsing:
    def test_parses_multiple(self):
        refs = _parse_message_ids("<a@x.com> <b@x.com>\n<c@x.com>")
        assert refs == ["<a@x.com>", "<b@x.com>", "<c@x.com>"]

    def test_empty(self):
        assert _parse_message_ids("") == []


class TestThreadRoot:
    def test_prefers_references_root(self):
        assert (
            _thread_root("<own>", "<parent>", ["<root>", "<mid>"]) == "<root>"
        )

    def test_falls_back_to_in_reply_to(self):
        assert _thread_root("<own>", "<parent>", []) == "<parent>"

    def test_falls_back_to_own(self):
        assert _thread_root("<own>", "", []) == "<own>"


class TestInboundHTMLOnly:
    async def test_html_only_email_extracts_body(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        msg = _build_inbound(text_html="<p>Hello <b>HTML</b> world</p>")
        await handler.handle_message(msg)
        adapter.on_message.assert_called_once()
        inbound = adapter.on_message.await_args.args[0]
        assert "Hello" in inbound.text
        assert "HTML" in inbound.text
        assert "<" not in inbound.text

    async def test_multipart_prefers_plain_over_html(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        msg = _build_inbound(
            text_plain="PLAIN VERSION",
            text_html="<p>HTML version</p>",
        )
        await handler.handle_message(msg)
        inbound = adapter.on_message.await_args.args[0]
        assert inbound.text.strip() == "PLAIN VERSION"


class TestInboundThreading:
    async def test_conversation_id_uses_references_root(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        msg = _build_inbound(
            msg_id="<reply2@x.com>",
            in_reply_to="<reply1@x.com>",
            references="<root@x.com> <reply1@x.com>",
            text_plain="follow up",
        )
        await handler.handle_message(msg)
        inbound = adapter.on_message.await_args.args[0]
        assert inbound.conversation_id == "<root@x.com>"
        assert inbound.thread_id == "<reply2@x.com>"

    async def test_conversation_id_falls_back_to_in_reply_to(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        msg = _build_inbound(
            msg_id="<reply@x.com>",
            in_reply_to="<orig@x.com>",
            text_plain="reply",
        )
        await handler.handle_message(msg)
        inbound = adapter.on_message.await_args.args[0]
        assert inbound.conversation_id == "<orig@x.com>"

    async def test_conversation_id_falls_back_to_own_message_id(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        msg = _build_inbound(msg_id="<orig@x.com>", text_plain="first email")
        await handler.handle_message(msg)
        inbound = adapter.on_message.await_args.args[0]
        assert inbound.conversation_id == "<orig@x.com>"
        assert inbound.thread_id == "<orig@x.com>"

    async def test_two_replies_in_same_thread_share_conversation_id(self):
        adapter = EmailAdapter()
        adapter.on_message = AsyncMock()
        handler = _InboundHandler(adapter)
        await handler.handle_message(
            _build_inbound(
                msg_id="<a@x.com>", in_reply_to="<root@x.com>", text_plain="1"
            )
        )
        await handler.handle_message(
            _build_inbound(
                msg_id="<b@x.com>",
                in_reply_to="<a@x.com>",
                references="<root@x.com> <a@x.com>",
                text_plain="2",
            )
        )
        first_call, second_call = adapter.on_message.await_args_list
        assert first_call.args[0].conversation_id == "<root@x.com>"
        assert second_call.args[0].conversation_id == "<root@x.com>"


def _parse_smtp_message(captured: list[EmailMessage]) -> EmailMessage:
    raw = bytes(captured[0])
    return BytesParser(policy=policy.SMTP).parsebytes(raw)


class TestOutboundHeaders:
    async def test_generates_message_id(self, monkeypatch):
        adapter = EmailAdapter(from_address="bot@example.com")
        captured: list[EmailMessage] = []
        monkeypatch.setattr(
            adapter, "_smtp_send", lambda m: captured.append(m)
        )
        await adapter.send(
            OutboundMessage(
                channel="email",
                recipient_id="alice@example.com",
                text="hello",
            )
        )
        out = _parse_smtp_message(captured)
        msgid = out["Message-ID"]
        assert msgid is not None
        assert msgid.endswith("@example.com>")
        assert msgid.startswith("<")

    async def test_in_reply_to_and_references_chain(self, monkeypatch):
        adapter = EmailAdapter(from_address="bot@example.com")
        adapter.remember_references(
            "<parent@x.com>", ["<root@x.com>"]
        )
        captured: list[EmailMessage] = []
        monkeypatch.setattr(
            adapter, "_smtp_send", lambda m: captured.append(m)
        )
        await adapter.send(
            OutboundMessage(
                channel="email",
                recipient_id="alice@example.com",
                text="reply body",
                thread_id="<parent@x.com>",
            )
        )
        out = _parse_smtp_message(captured)
        assert out["In-Reply-To"] == "<parent@x.com>"
        assert out["References"] == "<root@x.com> <parent@x.com>"

    async def test_references_omitted_when_no_history(self, monkeypatch):
        adapter = EmailAdapter(from_address="bot@example.com")
        captured: list[EmailMessage] = []
        monkeypatch.setattr(
            adapter, "_smtp_send", lambda m: captured.append(m)
        )
        await adapter.send(
            OutboundMessage(
                channel="email",
                recipient_id="alice@example.com",
                text="new conversation",
            )
        )
        out = _parse_smtp_message(captured)
        assert out["In-Reply-To"] is None
        assert out["References"] is None

    async def test_non_ascii_from_address_is_rfc2047_encoded(self, monkeypatch):
        adapter = EmailAdapter(from_address="Café Bot <bot@example.com>")
        captured: list[EmailMessage] = []
        monkeypatch.setattr(
            adapter, "_smtp_send", lambda m: captured.append(m)
        )
        await adapter.send(
            OutboundMessage(
                channel="email",
                recipient_id="alice@example.com",
                text="hi",
            )
        )
        raw = bytes(captured[0])
        from_line = next(
            line for line in raw.splitlines() if line.startswith(b"From:")
        )
        assert all(c < 128 for c in from_line)
        assert b"=?utf-8?" in from_line.lower() or b"=?UTF-8?" in from_line


class TestAttachmentRoundtrip:
    async def test_attachment_added(self, monkeypatch):
        adapter = EmailAdapter(from_address="bot@example.com")
        captured: list[EmailMessage] = []
        monkeypatch.setattr(
            adapter, "_smtp_send", lambda m: captured.append(m)
        )
        await adapter.send(
            OutboundMessage(
                channel="email",
                recipient_id="alice@example.com",
                text="see attached",
                attachments=[
                    Attachment(
                        data=b"hello world",
                        mime_type="text/plain",
                        filename="note.txt",
                    )
                ],
            )
        )
        out = _parse_smtp_message(captured)
        attachments = list(out.iter_attachments())
        assert len(attachments) == 1
        assert attachments[0].get_filename() == "note.txt"


class TestReferencesCacheBound:
    def test_lru_evicts(self):
        from gateway.channels import email as email_module

        adapter = EmailAdapter()
        monkey_max = 5
        original = email_module._REFERENCES_CACHE_MAX
        email_module._REFERENCES_CACHE_MAX = monkey_max
        try:
            for i in range(monkey_max + 3):
                adapter.remember_references(f"<id{i}@x>", [f"<r{i}@x>"])
            assert len(adapter._references_cache) == monkey_max
            assert "<id0@x>" not in adapter._references_cache
            assert f"<id{monkey_max + 2}@x>" in adapter._references_cache
        finally:
            email_module._REFERENCES_CACHE_MAX = original


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
