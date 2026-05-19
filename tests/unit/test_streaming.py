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

from gateway.config import load_config
from gateway.core.a2a_client import A2AClient, A2AError, A2AStreamEvent


class TestA2AStreamEvent:
    def test_from_result_working_state(self):
        result = {
            "task": {
                "id": "task-1",
                "contextId": "ctx-1",
                "status": {"state": "TASK_STATE_WORKING"},
                "artifacts": [{"parts": [{"text": "partial"}]}],
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.text == "partial"
        assert event.is_final is False
        assert event.task_id == "task-1"

    def test_from_result_completed_state(self):
        result = {
            "task": {
                "id": "task-1",
                "contextId": "ctx-1",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": "done"}]}],
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.text == "done"
        assert event.is_final is True

    def test_from_result_failed_state(self):
        result = {
            "task": {
                "status": {"state": "TASK_STATE_FAILED"},
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.is_final is True

    def test_non_final_ignores_status_message_text(self):
        result = {
            "task": {
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {"parts": [{"text": "thinking"}]},
                },
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.text == ""

    def test_final_uses_status_message_fallback(self):
        result = {
            "task": {
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {"parts": [{"text": "done"}]},
                },
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.text == "done"

    def test_message_event_treated_as_final(self):
        # StreamResponse can carry a Message event when the executor emits a
        # final agent message without a Task. The wrapped Message is terminal.
        result = {
            "message": {
                "messageId": "m1",
                "contextId": "ctx-1",
                "role": "ROLE_AGENT",
                "parts": [{"text": "answer"}],
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.is_final is True
        assert event.text == "answer"
        assert event.context_id == "ctx-1"

    def test_unwrap_status_update_event(self):
        result = {
            "statusUpdate": {
                "taskId": "abc",
                "contextId": "ctx-1",
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "thinking..."}],
                    },
                },
                "final": False,
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.task_id == "abc"
        assert event.context_id == "ctx-1"
        assert event.is_final is False
        assert event.text == "thinking..."

    def test_unwrap_status_update_event_final_state(self):
        result = {
            "statusUpdate": {
                "taskId": "abc",
                "contextId": "ctx-1",
                "status": {
                    "state": "TASK_STATE_COMPLETED",
                    "message": {
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "done"}],
                    },
                },
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.is_final is True
        assert event.text == "done"

    def test_unwrap_status_update_event_explicit_final_flag(self):
        result = {
            "statusUpdate": {
                "taskId": "abc",
                "contextId": "ctx-1",
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {
                        "role": "ROLE_AGENT",
                        "parts": [{"text": "done early"}],
                    },
                },
                "final": True,
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.is_final is True
        assert event.text == "done early"

    def test_unwrap_artifact_update_event(self):
        result = {
            "artifactUpdate": {
                "taskId": "abc",
                "contextId": "ctx-1",
                "artifact": {"parts": [{"text": "partial answer"}]},
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.task_id == "abc"
        assert event.context_id == "ctx-1"
        assert event.is_final is False
        assert event.text == "partial answer"

    def test_rejected_state_is_terminal(self):
        result = {
            "task": {
                "id": "t",
                "contextId": "c",
                "status": {"state": "TASK_STATE_REJECTED"},
            }
        }
        event = A2AStreamEvent.from_result(result)
        assert event.is_final is True


@pytest.mark.asyncio
class TestSendMessageStream:
    @respx.mock
    async def test_send_message_stream_raises_on_error_event(self):
        sse_body = (
            "event: error\n"
            'data: {"jsonrpc":"2.0","id":1,'
            '"error":{"code":-32603,"message":"executor blew up"}}\n'
            "\n"
        )
        respx.post("http://localhost:8001").mock(
            return_value=Response(
                200,
                content=sse_body,
                headers={"content-type": "text/event-stream"},
            )
        )
        client = A2AClient("http://localhost:8001")
        with pytest.raises(A2AError, match="executor blew up"):
            async for _ in client.send_message_stream("hi"):
                pass
        await client.close()

    @respx.mock
    async def test_send_message_stream_yields_after_event_block(self):
        sse_body = (
            "event: error\n"
            'data: {"error":{"code":-32603,"message":"first"}}\n'
            "\n"
            'data: {"result":{"task":{"id":"t1","contextId":"c1",'
            '"status":{"state":"TASK_STATE_COMPLETED"},'
            '"artifacts":[{"parts":[{"text":"after"}]}]}}}\n'
            "\n"
        )
        respx.post("http://localhost:8001").mock(
            return_value=Response(
                200,
                content=sse_body,
                headers={"content-type": "text/event-stream"},
            )
        )
        client = A2AClient("http://localhost:8001")
        with pytest.raises(A2AError, match="first"):
            async for _ in client.send_message_stream("hi"):
                pass
        await client.close()


class TestStreamingConfig:
    def test_parsed_from_yaml(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
streaming:
  enabled: true
  update_interval_ms: 300
"""
        )
        cfg = load_config(config_file)
        assert cfg.streaming is not None
        assert cfg.streaming.update_interval_ms == 300
