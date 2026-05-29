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
import email as email_lib
import logging
import re
import smtplib
import uuid
from collections import OrderedDict
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from html.parser import HTMLParser

from aiosmtpd.controller import Controller
from aiosmtpd.handlers import AsyncMessage

from gateway.core.channel import ChannelAdapter
from gateway.core.types import Attachment, InboundMessage, OutboundMessage

logger = logging.getLogger(__name__)

_REFERENCES_CACHE_MAX = 10_000
_MSGID_RE = re.compile(r"<[^<>\s]+>")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in ("p", "div", "tr", "li"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n[ \t]+", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def _html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return ""
    return parser.get_text()


def _parse_message_ids(header_value: str) -> list[str]:
    return _MSGID_RE.findall(header_value or "")


def _thread_root(own_msg_id: str, in_reply_to: str, references: list[str]) -> str:
    if references:
        return references[0]
    if in_reply_to:
        return in_reply_to
    return own_msg_id


class _InboundHandler(AsyncMessage):
    def __init__(self, adapter: EmailAdapter) -> None:
        super().__init__()
        self._adapter = adapter

    async def handle_message(self, message: email_lib.message.Message) -> None:
        sender = message.get("From", "")
        own_msg_id = message.get("Message-ID", "")
        in_reply_to_ids = _parse_message_ids(message.get("In-Reply-To", ""))
        in_reply_to = in_reply_to_ids[0] if in_reply_to_ids else ""
        references = _parse_message_ids(message.get("References", ""))
        if in_reply_to and in_reply_to not in references:
            references = [*references, in_reply_to]

        body, attachments = self._extract_body_and_attachments(message)
        conversation_id = _thread_root(own_msg_id, in_reply_to, references)

        if own_msg_id:
            self._adapter.remember_references(own_msg_id, references)

        msg = InboundMessage(
            channel=self._adapter.name,
            sender_id=sender,
            sender_name=sender,
            text=body,
            thread_id=own_msg_id or None,
            conversation_id=conversation_id or None,
            attachments=attachments,
        )
        await self._adapter.dispatch(msg)

    @staticmethod
    def _extract_body_and_attachments(
        message: email_lib.message.Message,
    ) -> tuple[str, list[Attachment]]:
        attachments: list[Attachment] = []
        plain_body = ""
        html_body = ""

        if message.is_multipart():
            for part in message.walk():
                content_type = part.get_content_type()
                disposition = str(part.get("Content-Disposition", ""))
                is_attachment = "attachment" in disposition
                is_container = content_type.startswith("multipart/")

                if is_attachment or (
                    content_type not in ("text/plain", "text/html") and not is_container
                ):
                    raw = part.get_payload(decode=True)
                    if isinstance(raw, bytes):
                        attachments.append(
                            Attachment(
                                data=raw,
                                mime_type=content_type,
                                filename=part.get_filename(),
                                size=len(raw),
                            )
                        )
                    continue

                if content_type == "text/plain" and not plain_body:
                    plain_body = _decode_text_part(part)
                elif content_type == "text/html" and not html_body:
                    html_body = _decode_text_part(part)
        else:
            raw = message.get_payload(decode=True)
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else ""
            if message.get_content_type() == "text/html":
                html_body = text
            else:
                plain_body = text

        body = plain_body or (_html_to_text(html_body) if html_body else "")
        return body, attachments


def _decode_text_part(part: email_lib.message.Message) -> str:
    raw = part.get_payload(decode=True)
    if not isinstance(raw, bytes):
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")


class EmailAdapter(ChannelAdapter):
    channel_type = "email"

    def __init__(
        self,
        *,
        listen_host: str = "localhost",
        listen_port: int = 1025,
        smtp_host: str = "localhost",
        smtp_port: int = 587,
        from_address: str = "agent@example.com",
        smtp_user: str = "",
        smtp_password: str = "",
        account_id: str = "default",
    ) -> None:
        super().__init__(account_id=account_id)
        self._listen_host = listen_host
        self._listen_port = listen_port
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._from_address = from_address
        self._smtp_user = smtp_user
        self._smtp_password = smtp_password
        self._controller: Controller | None = None
        self._references_cache: OrderedDict[str, list[str]] = OrderedDict()

    def remember_references(self, msg_id: str, references: list[str]) -> None:
        self._references_cache[msg_id] = references
        self._references_cache.move_to_end(msg_id)
        while len(self._references_cache) > _REFERENCES_CACHE_MAX:
            self._references_cache.popitem(last=False)

    def _references_for(self, in_reply_to: str) -> list[str]:
        if not in_reply_to:
            return []
        parent_refs = self._references_cache.get(in_reply_to, [])
        chain = [*parent_refs]
        if in_reply_to not in chain:
            chain.append(in_reply_to)
        return chain

    def _domain_for_message_id(self) -> str:
        if "@" in self._from_address:
            return self._from_address.rsplit("@", 1)[1].strip(" >")
        return "localhost"

    def enrollment_deep_link(self, token: str) -> str | None:
        # mailto: link the user can tap on a desktop client; pre-fills
        # `connect <token>` so the router's magic-prefix handler picks
        # it up on receipt. Use parseaddr so we handle full RFC 5322
        # forms like 'Display Name <agent@example.com>' correctly.
        from email.utils import parseaddr

        _, addr = parseaddr(self._from_address)
        if not addr or "@" not in addr:
            return None
        from urllib.parse import quote

        return (
            f"mailto:{addr}?subject={quote('connect')}&body={quote('connect ' + token)}"
        )

    async def start(self) -> None:
        handler = _InboundHandler(self)
        self._controller = Controller(
            handler,
            hostname=self._listen_host,
            port=self._listen_port,
        )
        await asyncio.to_thread(self._controller.start)
        logger.info(
            "email adapter started (SMTP on %s:%d, account=%s)",
            self._listen_host,
            self._listen_port,
            self._account_id,
        )

    async def stop(self) -> None:
        if self._controller:
            self._controller.stop()

    async def send(self, message: OutboundMessage) -> str | None:
        msg = EmailMessage(policy=SMTP_POLICY)
        msg["From"] = self._from_address
        msg["To"] = message.recipient_id
        msg["Subject"] = "Re: Agent Reply"
        msg["Message-ID"] = f"<{uuid.uuid4()}@{self._domain_for_message_id()}>"

        if message.thread_id:
            msg["In-Reply-To"] = message.thread_id
            references = self._references_for(message.thread_id)
            if references:
                msg["References"] = " ".join(references)

        msg.set_content(message.text or "", subtype="html")

        for att in message.attachments:
            if not att.data:
                continue
            maintype, _, subtype = att.mime_type.partition("/")
            if not subtype:
                maintype, subtype = "application", "octet-stream"
            msg.add_attachment(
                att.data,
                maintype=maintype,
                subtype=subtype,
                filename=att.filename or "file",
            )

        await asyncio.to_thread(self._smtp_send, msg)
        return None

    def _smtp_send(self, msg: EmailMessage) -> None:
        with smtplib.SMTP(self._smtp_host, self._smtp_port) as server:
            if self._smtp_user:
                server.starttls()
                server.login(self._smtp_user, self._smtp_password)
            server.send_message(msg)
