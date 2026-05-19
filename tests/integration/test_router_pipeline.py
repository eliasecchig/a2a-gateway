from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
import respx
from httpx import Response

from gateway.core.a2a_client import A2AClient
from gateway.core.chunking import ChunkConfig, ChunkMode
from gateway.core.debounce import DebounceConfig
from gateway.core.policies import GroupMode, GroupPolicyChecker, GroupPolicyConfig
from gateway.core.rate_limit import BackoffConfig, RateLimitConfig
from gateway.core.router import Router
from gateway.core.types import InboundMessage
from tests.helpers.mock_adapter import MockAdapter

A2A_URL = "http://localhost:8001"


def _a2a_result(
    text: str = "agent reply",
    task_id: str = "t1",
    context_id: str = "c1",
    file_parts: list | None = None,
):
    parts = [{"text": text}]
    if file_parts:
        parts.extend(file_parts)
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "task": {
                "id": task_id,
                "contextId": context_id,
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": parts}],
            }
        },
    }


def _msg(channel: str = "test", text: str = "hi", **kw) -> InboundMessage:
    defaults = {
        "channel": channel,
        "sender_id": "u1",
        "sender_name": "Alice",
        "text": text,
        "conversation_id": "conv1",
    }
    defaults.update(kw)
    return InboundMessage(**defaults)


@pytest.mark.asyncio
class TestRouterPipeline:
    @respx.mock
    async def test_happy_path(self):
        respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_result("hello back"))
        )
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter()
        router.register(adapter)

        await router._handle_inner(_msg(thread_id="t1"))

        assert len(adapter.sent) == 1
        assert adapter.sent[0].text == "hello back"
        assert adapter.sent[0].recipient_id == "u1"
        assert adapter.sent[0].thread_id == "t1"
        await client.close()

    @respx.mock
    async def test_group_policy_blocks(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result()))
        policy = GroupPolicyChecker({"test": GroupPolicyConfig(mode=GroupMode.DISABLED)})
        client = A2AClient(A2A_URL)
        router = Router(
            client, policy_checker=policy, backoff_config=BackoffConfig(max_retries=0)
        )
        adapter = MockAdapter()
        router.register(adapter)

        await router._handle_inner(_msg(is_group=True))

        assert len(adapter.sent) == 0
        assert route.call_count == 0
        await client.close()

    @respx.mock
    async def test_debouncing_coalesces(self):
        respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_result("combined reply"))
        )
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            debounce_config=DebounceConfig(
                window_ms=100, max_messages=10, max_chars=4000
            ),
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = MockAdapter()
        router.register(adapter)

        await adapter.dispatch(_msg(text="one"))
        await adapter.dispatch(_msg(text="two"))
        await adapter.dispatch(_msg(text="three"))
        await asyncio.sleep(0.2)

        assert len(adapter.sent) == 1
        await client.close()

    @respx.mock
    async def test_chunking_splits_long_response(self):
        long_text = "word " * 1000
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result(long_text)))
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            chunk_config=ChunkConfig(mode=ChunkMode.NEWLINE, default_limit=200),
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = MockAdapter(channel_name="slack")
        router.register(adapter)

        await router._handle_inner(_msg(channel="slack"))

        assert len(adapter.sent) > 1
        await client.close()

    @respx.mock
    async def test_attachments_on_last_chunk(self):
        file_parts = [
            {"url": "https://x.com/f.png", "mediaType": "image/png"},
        ]
        long_text = "word " * 1000
        respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_result(long_text, file_parts=file_parts))
        )
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            chunk_config=ChunkConfig(mode=ChunkMode.NEWLINE, default_limit=200),
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = MockAdapter(channel_name="slack")
        router.register(adapter)

        await router._handle_inner(_msg(channel="slack"))

        assert len(adapter.sent) > 1
        for msg in adapter.sent[:-1]:
            assert msg.attachments == []
        assert len(adapter.sent[-1].attachments) == 1
        await client.close()

    @respx.mock
    async def test_session_continuity(self):
        route = respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_result(context_id="c1", task_id="t1"))
        )
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter()
        router.register(adapter)

        await router._handle_inner(_msg())
        await router._handle_inner(_msg())

        second_req = json.loads(route.calls[1].request.content)
        assert second_req["params"]["message"]["contextId"] == "c1"
        assert "taskId" not in second_req["params"]["message"]
        await client.close()

    @respx.mock
    async def test_threads_in_same_channel_isolated(self):
        route = respx.post(A2A_URL).mock(
            side_effect=[
                Response(200, json=_a2a_result(context_id="ctx-A", task_id="t-A1")),
                Response(200, json=_a2a_result(context_id="ctx-B", task_id="t-B1")),
                Response(200, json=_a2a_result(context_id="ctx-A", task_id="t-A2")),
            ]
        )
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter()
        router.register(adapter)

        await router._handle_inner(
            _msg(channel="test", conversation_id="C1", thread_id="T-A", text="a1")
        )
        await router._handle_inner(
            _msg(channel="test", conversation_id="C1", thread_id="T-B", text="b1")
        )
        await router._handle_inner(
            _msg(channel="test", conversation_id="C1", thread_id="T-A", text="a2")
        )

        first_a = json.loads(route.calls[0].request.content)
        first_b = json.loads(route.calls[1].request.content)
        followup_a = json.loads(route.calls[2].request.content)

        assert "contextId" not in first_a["params"]["message"]
        assert "contextId" not in first_b["params"]["message"]
        assert followup_a["params"]["message"]["contextId"] == "ctx-A"
        await client.close()

    @respx.mock
    async def test_a2a_error_sends_error_reply(self):
        respx.post(A2A_URL).mock(return_value=Response(500, text="server error"))
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter()
        router.register(adapter)

        await router._handle_inner(_msg())

        assert len(adapter.sent) == 1
        assert "couldn't process" in adapter.sent[0].text.lower()
        await client.close()

    @respx.mock
    async def test_markdown_adaptation_applied(self):
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result("**bold**")))
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="whatsapp")
        router.register(adapter)

        await router._handle_inner(_msg(channel="whatsapp"))

        assert adapter.sent[0].text == "*bold*"
        await client.close()

    @respx.mock
    async def test_multi_account_routing(self):
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result("reply")))
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="slack", account_id="ws_a")
        router.register(adapter)

        assert "slack:ws_a" in router.channels
        await router._handle_inner(_msg(channel="slack:ws_a"))

        assert len(adapter.sent) == 1
        await client.close()

    @respx.mock
    async def test_rate_limiting_acquire_called(self):
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result("reply")))
        client = A2AClient(A2A_URL)
        a2a_rate = RateLimitConfig(max_requests=60, window_seconds=60)
        ch_rates = {"test": RateLimitConfig(max_requests=30, window_seconds=60)}
        router = Router(
            client,
            a2a_rate_limit=a2a_rate,
            channel_rate_limits=ch_rates,
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = MockAdapter()
        router.register(adapter)

        with (
            patch.object(
                router._a2a_limiter, "acquire", new_callable=AsyncMock
            ) as a2a_acq,
            patch.object(
                router._channel_limiters["test"], "acquire", new_callable=AsyncMock
            ) as ch_acq,
        ):
            await router._handle_inner(_msg())

        a2a_acq.assert_called_once()
        ch_acq.assert_called_once()
        assert len(adapter.sent) == 1
        await client.close()

    @respx.mock
    async def test_context_injection_first_message(self):
        route = respx.post(A2A_URL).mock(
            return_value=Response(
                200,
                json=_a2a_result(context_id="c1", task_id="t1"),
            )
        )
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="slack")
        router.register(adapter, context_enabled=True)

        await router._handle_inner(_msg(channel="slack"))

        req_body = json.loads(route.calls[0].request.content)
        sent_text = req_body["params"]["message"]["parts"][0]["text"]
        assert sent_text.startswith("[Channel: Slack")
        assert "hi" in sent_text
        await client.close()

    @respx.mock
    async def test_context_injection_skipped_on_second_message(self):
        route = respx.post(A2A_URL).mock(
            return_value=Response(
                200,
                json=_a2a_result(context_id="c1", task_id="t1"),
            )
        )
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="slack")
        router.register(adapter, context_enabled=True)

        await router._handle_inner(_msg(channel="slack"))
        await router._handle_inner(_msg(channel="slack"))

        req_body_2 = json.loads(route.calls[1].request.content)
        sent_text_2 = req_body_2["params"]["message"]["parts"][0]["text"]
        assert not sent_text_2.startswith("[Channel:")
        assert sent_text_2 == "hi"
        await client.close()

    @respx.mock
    async def test_context_injection_disabled(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result()))
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="slack")
        router.register(adapter, context_enabled=False)

        await router._handle_inner(_msg(channel="slack"))

        req_body = json.loads(route.calls[0].request.content)
        sent_text = req_body["params"]["message"]["parts"][0]["text"]
        assert sent_text == "hi"
        await client.close()

    @respx.mock
    async def test_context_injection_custom_template(self):
        route = respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result()))
        client = A2AClient(A2A_URL)
        router = Router(client, backoff_config=BackoffConfig(max_retries=0))
        adapter = MockAdapter(channel_name="slack")
        router.register(
            adapter,
            context_template="Platform: {channel}",
        )

        await router._handle_inner(_msg(channel="slack"))

        req_body = json.loads(route.calls[0].request.content)
        sent_text = req_body["params"]["message"]["parts"][0]["text"]
        assert sent_text == "Platform: Slack\n\nhi"
        await client.close()


class _TrackingAckAdapter(MockAdapter):
    def __init__(self, channel_name: str = "slack", account_id: str = "default") -> None:
        super().__init__(channel_name=channel_name, account_id=account_id)
        self.events: list[tuple[str, dict | None]] = []
        self.ack_should_fail = False

    async def send_ack(self, message: InboundMessage, config: dict | None = None) -> None:
        self.events.append(("ack", config))
        if self.ack_should_fail:
            raise RuntimeError("ack boom")

    async def send(self, message):
        self.events.append(("send", None))
        return await super().send(message)


@pytest.mark.asyncio
class TestRouterAckPipeline:
    @respx.mock
    async def test_ack_fires_before_a2a_call_with_correct_config(self):
        route = respx.post(A2A_URL).mock(
            return_value=Response(200, json=_a2a_result("reply"))
        )
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            ack_config={"slack": {"emoji": "wave"}},
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = _TrackingAckAdapter("slack", account_id="workspace_a")
        router.register(adapter)

        assert adapter.name == "slack:workspace_a"
        await adapter.on_message(_msg(channel="slack:workspace_a"))

        kinds = [e[0] for e in adapter.events]
        assert kinds.index("ack") < kinds.index("send")
        assert route.call_count == 1
        ack_events = [cfg for kind, cfg in adapter.events if kind == "ack"]
        assert ack_events == [{"emoji": "wave"}]
        await client.close()

    @respx.mock
    async def test_ack_failure_does_not_block_delivery(self):
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result("reply")))
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            ack_config={"slack": {"emoji": "eyes"}},
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = _TrackingAckAdapter("slack")
        adapter.ack_should_fail = True
        router.register(adapter)

        await adapter.on_message(_msg(channel="slack"))

        assert len(adapter.sent) == 1
        assert adapter.sent[0].text == "reply"
        await client.close()

    @respx.mock
    @pytest.mark.parametrize(
        "ack_config,features,channel,expected_ack_calls",
        [
            (None, None, "slack", 0),
            ({"slack": {"emoji": "eyes"}}, {"ack": False}, "slack", 0),
            ({"slack": {"emoji": "eyes"}}, None, "whatsapp", 1),
        ],
        ids=[
            "no_ack_config_globally",
            "feature_flag_disables_ack",
            "channel_missing_from_ack_config",
        ],
    )
    async def test_ack_skip_conditions(
        self,
        ack_config: dict | None,
        features: dict | None,
        channel: str,
        expected_ack_calls: int,
    ):
        respx.post(A2A_URL).mock(return_value=Response(200, json=_a2a_result("reply")))
        client = A2AClient(A2A_URL)
        router = Router(
            client,
            ack_config=ack_config,
            backoff_config=BackoffConfig(max_retries=0),
        )
        adapter = _TrackingAckAdapter(channel_name=channel)
        router.register(adapter, features=features)

        await adapter.on_message(_msg(channel=channel))

        ack_events = [cfg for kind, cfg in adapter.events if kind == "ack"]
        assert len(ack_events) == expected_ack_calls
        if expected_ack_calls:
            assert ack_events[0] is None
        assert len(adapter.sent) == 1
        await client.close()
