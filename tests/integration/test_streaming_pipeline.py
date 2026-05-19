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

import pytest
import respx
from httpx import Response

from gateway.core.a2a_client import A2AClient
from gateway.core.chunking import ChunkConfig, ChunkMode
from gateway.core.rate_limit import BackoffConfig
from gateway.core.router import Router
from gateway.core.types import InboundMessage, OutboundMessage
from tests.helpers.mock_adapter import MockAdapter

A2A_URL = "http://localhost:8001"
AGENT_CARD_URL = f"{A2A_URL}/.well-known/agent-card.json"


def _agent_card(streaming: bool) -> dict:
    return {
        "name": "test-agent",
        "description": "test",
        "version": "1.0",
        "capabilities": {"streaming": streaming},
        "skills": [],
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
    }


def _sse_stream(events: list[tuple[str, str, bool]]) -> str:
    """Build an SSE body from (text, task_id, is_final) tuples."""
    body = ""
    for text, task_id, is_final in events:
        state = "TASK_STATE_COMPLETED" if is_final else "TASK_STATE_WORKING"
        body += (
            'data: {"jsonrpc":"2.0","id":1,"result":{"task":{'
            f'"id":"{task_id}","contextId":"c1",'
            f'"status":{{"state":"{state}"}},'
            f'"artifacts":[{{"parts":[{{"text":"{text}"}}]}}]'
            "}}}\n\n"
        )
    return body


def _non_streaming_result(text: str = "agent reply") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "task": {
                "id": "t1",
                "contextId": "c1",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": text}]}],
            }
        },
    }


def _msg(channel: str = "slack", text: str = "hi") -> InboundMessage:
    return InboundMessage(
        channel=channel,
        sender_id="u1",
        sender_name="Alice",
        text=text,
        conversation_id="conv1",
    )


class EditableAdapter(MockAdapter):
    def __init__(self, channel_name: str = "slack") -> None:
        super().__init__(channel_name)
        self.edits: list[tuple[str, str, str]] = []
        self._send_counter = 0

    @property
    def supports_editing(self) -> bool:
        return True

    async def send(self, message: OutboundMessage) -> str | None:
        self.sent.append(message)
        self._send_counter += 1
        return f"msg-{self._send_counter}"

    async def edit_message(
        self,
        message_id: str,
        conversation_id: str,
        text: str,
        thread_id: str | None = None,
    ) -> None:
        self.edits.append((message_id, conversation_id, text))


@pytest.mark.asyncio
class TestStreamingPipeline:
    @respx.mock
    async def test_streaming_path_for_editable_adapter_with_streaming_agent(self):
        respx.get(AGENT_CARD_URL).mock(
            return_value=Response(200, json=_agent_card(streaming=True))
        )
        sse = _sse_stream(
            [
                ("partial", "t1", False),
                ("final answer", "t1", True),
            ]
        )
        respx.post(A2A_URL).mock(
            return_value=Response(
                200,
                content=sse,
                headers={"content-type": "text/event-stream"},
            )
        )

        client = A2AClient(A2A_URL)
        router = Router(
            client,
            streaming_update_interval_ms=0,
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = EditableAdapter("slack")
        router.register(adapter)
        await router.start_all()

        await router._handle_inner(_msg())

        assert adapter.sent, "expected at least one outbound send"
        final_text = adapter.edits[-1][2] if adapter.edits else adapter.sent[-1].text
        assert final_text == "final answer"
        await client.close()

    @respx.mock
    async def test_streaming_finalize_chunks_overflow_into_new_messages(self):
        respx.get(AGENT_CARD_URL).mock(
            return_value=Response(200, json=_agent_card(streaming=True))
        )
        long_text = ("para. " * 200 + "\n\n") * 5
        sse = (
            'data: {"jsonrpc":"2.0","id":1,"result":{"task":{'
            '"id":"t1","contextId":"c1",'
            '"status":{"state":"TASK_STATE_COMPLETED"},'
            '"artifacts":[{"parts":[{"text":'
            + repr(long_text).replace("'", '"')
            + "}]}]"
            "}}}\n\n"
        )
        respx.post(A2A_URL).mock(
            return_value=Response(
                200,
                content=sse,
                headers={"content-type": "text/event-stream"},
            )
        )

        client = A2AClient(A2A_URL)
        router = Router(
            client,
            streaming_update_interval_ms=0,
            backoff_config=BackoffConfig(max_retries=0),
            chunk_config=ChunkConfig(mode=ChunkMode.NEWLINE, default_limit=2000),
        )
        adapter = EditableAdapter("discord")
        router.register(adapter)
        await router.start_all()

        await router._handle_inner(_msg(channel="discord"))

        all_chunks = [e[2] for e in adapter.edits] + [m.text for m in adapter.sent]
        assert all(
            len(c) <= 2000 for c in all_chunks if c
        ), f"chunks exceeded discord limit: {[len(c) for c in all_chunks]}"
        assert len(all_chunks) > 1, "long streamed text must produce multiple chunks"
        await client.close()

    @respx.mock
    async def test_streaming_final_attachments_sent_after_edit(self):
        respx.get(AGENT_CARD_URL).mock(
            return_value=Response(200, json=_agent_card(streaming=True))
        )
        sse = (
            'data: {"jsonrpc":"2.0","id":1,"result":{"task":{'
            '"id":"t1","contextId":"c1",'
            '"status":{"state":"TASK_STATE_WORKING"},'
            '"artifacts":[{"parts":[{"text":"partial"}]}]'
            "}}}\n\n"
            'data: {"jsonrpc":"2.0","id":1,"result":{"task":{'
            '"id":"t1","contextId":"c1",'
            '"status":{"state":"TASK_STATE_COMPLETED"},'
            '"artifacts":[{"parts":['
            '{"text":"final answer"},'
            '{"url":"https://example.com/report.pdf",'
            '"mediaType":"application/pdf","filename":"report.pdf"}'
            "]}]"
            "}}}\n\n"
        )
        respx.post(A2A_URL).mock(
            return_value=Response(
                200,
                content=sse,
                headers={"content-type": "text/event-stream"},
            )
        )

        client = A2AClient(A2A_URL)
        router = Router(
            client,
            streaming_update_interval_ms=0,
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = EditableAdapter("slack")
        router.register(adapter)
        await router.start_all()

        await router._handle_inner(_msg())

        assert adapter.edits, "expected text to be edited in place"
        assert adapter.edits[-1][2] == "final answer"
        followup = [m for m in adapter.sent if m.attachments]
        assert len(followup) == 1, "attachments must arrive as one follow-up send"
        assert followup[0].text == ""
        assert followup[0].attachments[0].url == "https://example.com/report.pdf"
        await client.close()

    @respx.mock
    @pytest.mark.parametrize(
        "agent_streaming,adapter_editable,update_interval_ms",
        [
            (True, False, 100),
            (False, True, 100),
            (True, True, None),
        ],
        ids=[
            "non_editable_adapter",
            "non_streaming_agent",
            "streaming_disabled_in_router",
        ],
    )
    async def test_falls_back_to_non_streaming_path(
        self,
        agent_streaming: bool,
        adapter_editable: bool,
        update_interval_ms: int | None,
    ):
        respx.get(AGENT_CARD_URL).mock(
            return_value=Response(200, json=_agent_card(streaming=agent_streaming))
        )
        post_route = respx.post(A2A_URL).mock(
            return_value=Response(200, json=_non_streaming_result("plain reply"))
        )

        client = A2AClient(A2A_URL)
        router = Router(
            client,
            streaming_update_interval_ms=update_interval_ms,
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter: MockAdapter = (
            EditableAdapter("slack") if adapter_editable else MockAdapter("whatsapp")
        )
        router.register(adapter)
        await router.start_all()

        channel = adapter.name
        await router._handle_inner(_msg(channel=channel))

        assert len(adapter.sent) == 1
        assert adapter.sent[0].text == "plain reply"
        request = post_route.calls[0].request
        assert request.headers.get("content-type", "").startswith("application/json")
        body = request.content.decode()
        assert "SendMessage" in body and "SendStreamingMessage" not in body
        if isinstance(adapter, EditableAdapter):
            assert adapter.edits == []
        await client.close()

    @respx.mock
    @pytest.mark.parametrize(
        "side_effects,max_retries,expected_text",
        [
            (
                [ConnectionError("refused")] * 3,
                2,
                "Sorry",
            ),
            (
                [
                    ConnectionError("refused"),
                    ConnectionError("refused"),
                    Response(
                        200,
                        content=_sse_stream([("recovered", "t1", True)]),
                        headers={"content-type": "text/event-stream"},
                    ),
                ],
                3,
                "recovered",
            ),
        ],
        ids=["gives_up_after_max_retries", "succeeds_after_retries"],
    )
    async def test_streaming_retries_on_connection_error(
        self,
        side_effects: list,
        max_retries: int,
        expected_text: str,
    ):
        respx.get(AGENT_CARD_URL).mock(
            return_value=Response(200, json=_agent_card(streaming=True))
        )
        respx.post(A2A_URL).mock(side_effect=side_effects)

        client = A2AClient(A2A_URL)
        router = Router(
            client,
            streaming_update_interval_ms=0,
            backoff_config=BackoffConfig(
                max_retries=max_retries, initial=0.01, factor=1.0
            ),
        )
        adapter = EditableAdapter("slack")
        router.register(adapter)
        await router.start_all()

        await router._handle_inner(_msg())

        assert len(adapter.sent) == 1
        assert expected_text in adapter.sent[0].text
        await client.close()
