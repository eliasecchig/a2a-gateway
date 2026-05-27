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

from telegram import Bot, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from gateway.core.channel import ChannelAdapter
from gateway.core.types import Attachment, InboundMessage, OutboundMessage
from gateway.core.user_links import (
    LinkError,
    TokenInvalid,
    UserLinkStore,
)

logger = logging.getLogger(__name__)


class TelegramAdapter(ChannelAdapter):
    channel_type = "telegram"

    def __init__(
        self,
        bot_token: str,
        account_id: str = "default",
        link_store: UserLinkStore | None = None,
    ) -> None:
        super().__init__(account_id=account_id)
        self._bot_token = bot_token
        self._app: Application | None = None
        self._bot: Bot | None = None
        self._bot_username: str = ""
        # When set, ``/start <token>`` consumes the token and writes a link.
        # When None, ``/start`` just sends a welcome message (single-user mode).
        self._link_store = link_store

    @property
    def bot_username(self) -> str:
        return self._bot_username

    @property
    def supports_editing(self) -> bool:
        return True

    def enrollment_deep_link(self, token: str) -> str | None:
        # Telegram's "open the app and pre-fill /start <arg>" deep link.
        # Only useful once we've actually resolved the bot's username
        # (happens during start()).
        if not self._bot_username:
            return None
        return f"https://t.me/{self._bot_username}?start={token}"

    async def start(self) -> None:
        self._app = Application.builder().token(self._bot_token).build()
        self._bot = self._app.bot

        try:
            me = await self._bot.get_me()
            self._bot_username = me.username or ""
        except Exception:
            logger.error(
                "could not resolve telegram bot username, mention detection will not work"
            )

        self._app.add_handler(CommandHandler("start", self._on_start))
        self._app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self._on_message)
        )

        await self._app.initialize()
        await self._app.start()
        updater = self._app.updater
        if updater is None:
            raise RuntimeError("telegram updater not available")
        self._poll_task = asyncio.create_task(
            updater.start_polling(),
            name=f"telegram-poll-{self._account_id}",
        )
        self._poll_task.add_done_callback(self._on_task_done)
        logger.info(
            "telegram adapter started (polling, account=%s)",
            self._account_id,
        )

    def _on_task_done(self, task: asyncio.Task) -> None:  # type: ignore[type-arg]
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("telegram polling task failed: %s", exc)

    async def _on_start(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle ``/start`` and ``/start <token>``.

        Token-less /start is a no-op friendly welcome. Token-bearing /start
        is the enrollment handshake: consume the token, write the link,
        confirm.
        """
        message = update.message
        if message is None:
            return
        args = context.args or []
        # Single-user mode: no link store, just say hi.
        if self._link_store is None:
            await message.reply_text(
                "👋 Hi! Send me a message and I'll forward it to the agent."
            )
            return
        if not args:
            await message.reply_text(
                "👋 Hi! To connect your account, use the link from the app."
            )
            return
        token = args[0].strip()
        chat = update.effective_chat
        if chat is None:
            return
        if chat.type != "private":
            await message.reply_text(
                "Please link from a direct chat with me, not a group."
            )
            return
        try:
            claim = await self._link_store.consume_token(token)
        except TokenInvalid as exc:
            logger.info("link token rejected: %s", exc)
            await message.reply_text(
                "That link is invalid or expired. Please request a new one."
            )
            return
        except LinkError:
            logger.exception("link token consume failed")
            await message.reply_text(
                "Something went wrong linking your account. Please try again."
            )
            return

        sender = update.effective_user
        display = sender.full_name if sender else None
        try:
            link = await self._link_store.upsert_link(
                claim, chat_id=str(chat.id), display_name=display
            )
        except LinkError:
            logger.exception("link upsert failed")
            await message.reply_text(
                "Something went wrong saving your link. Please try again."
            )
            return

        name = link.display_name or link.a2a_user_id
        await message.reply_text(
            f"✅ Linked! You're now connected as {name}. Send any message to chat."
        )

    async def _on_message(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        message = update.message
        if not message or not message.text:
            return

        chat = message.chat
        is_group = chat.type in ("group", "supergroup")
        text = message.text

        is_mention = False
        if is_group and self._bot_username:
            mention = f"@{self._bot_username}"
            if mention in text:
                is_mention = True
                text = text.replace(mention, "").strip()

        sender = message.from_user
        sender_id = str(sender.id) if sender else ""
        sender_name = ""
        if sender:
            sender_name = sender.full_name or sender.username or sender_id

        attachments: list[Attachment] = []
        if message.document:
            doc = message.document
            attachments.append(
                Attachment(
                    mime_type=doc.mime_type or "application/octet-stream",
                    filename=doc.file_name,
                    size=doc.file_size,
                )
            )

        msg = InboundMessage(
            channel=self.name,
            sender_id=sender_id,
            sender_name=sender_name,
            text=text,
            thread_id=(
                str(message.message_thread_id) if message.message_thread_id else None
            ),
            conversation_id=str(chat.id),
            raw_event=update.to_dict(),
            is_group=is_group,
            is_mention=is_mention,
            attachments=attachments,
        )
        await self.dispatch(msg)

    async def send(self, message: OutboundMessage) -> str | None:
        if not self._bot:
            return None
        chat_id = message.conversation_id or message.recipient_id
        msg_id: str | None = None

        if message.text:
            sent = await self._bot.send_message(
                chat_id=chat_id,
                text=message.text,
                parse_mode="HTML",
                reply_to_message_id=(
                    int(message.thread_id) if message.thread_id else None
                ),
            )
            msg_id = str(sent.message_id)

        for att in message.attachments:
            if att.data:
                await self._bot.send_document(
                    chat_id=chat_id,
                    document=att.data,
                    filename=att.filename or "file",
                )
            elif att.url:
                await self._bot.send_message(chat_id=chat_id, text=att.url)

        return msg_id

    async def edit_message(
        self,
        message_id: str,
        conversation_id: str,
        text: str,
        thread_id: str | None = None,
    ) -> None:
        if not self._bot:
            return
        try:
            await self._bot.edit_message_text(
                chat_id=conversation_id,
                message_id=int(message_id),
                text=text,
                parse_mode="HTML",
            )
        except Exception:
            logger.warning("telegram message edit failed for msg_id=%s", message_id)

    async def send_typing(
        self,
        conversation_id: str,
        thread_id: str | None = None,
    ) -> None:
        if not self._bot:
            return
        try:
            await self._bot.send_chat_action(
                chat_id=conversation_id, action=ChatAction.TYPING
            )
        except Exception:
            logger.warning("telegram typing indicator failed")

    async def stop(self) -> None:
        if self._app:
            if self._app.updater and self._app.updater.running:
                await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()
        if hasattr(self, "_poll_task") and not self._poll_task.done():
            self._poll_task.cancel()
