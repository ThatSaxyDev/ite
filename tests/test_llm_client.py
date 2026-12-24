import unittest
import asyncio
from unittest.mock import AsyncMock
from unittest.mock import patch
import httpx
import base64
import json
from types import SimpleNamespace
from typing import Any

from ite.client.response import StreamEvent
from ite.client.response import StreamEventType
from ite.client.response import TextDelta
from ite.client.llm_client import LLMClient
from ite.config.config import Config
from ite.model_metadata import detect_vision_from_model_name


class _FakeResponse:
    status_code = 200

    def __init__(
        self,
        *,
        status_code: int = 200,
        payload: dict | None = None,
        stream_events: list[dict] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload or {"ok": True, "output": "hi", "usage": {}}
        self._stream_events = stream_events

    def json(self):
        return self._payload

    async def aread(self):
        return json.dumps(self._payload).encode("utf-8")

    async def aiter_lines(self):
        if self.status_code != 200:
            yield json.dumps(self._payload)
            return
        if self._stream_events is not None:
            for event in self._stream_events:
                yield json.dumps(event)
            return
        yield json.dumps(
            {
                "type": "message_complete",
                "finishReason": "stop",
                "usage": {},
            }
        )


class _FakeStreamContext:
    def __init__(self, response: object) -> None:
        self._response = response

    async def __aenter__(self):
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAsyncClient:
    def __init__(self, *, capture: list[dict], responses: list[object] | None = None) -> None:
        self._capture = capture
        self._responses = responses or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aclose(self):
        pass

    async def post(self, url, headers=None, json=None):
        self._capture.append({"url": url, "headers": headers or {}, "json": json or {}})
        if self._responses:
            response = self._responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return _FakeResponse()

    def stream(self, _method, url, headers=None, json=None):
        self._capture.append({"url": url, "headers": headers or {}, "json": json or {}})
        if self._responses:
            return _FakeStreamContext(self._responses.pop(0))
        return _FakeStreamContext(_FakeResponse())


class _Obj:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeChatCompletions:
    def __init__(self, response):
        self._response = response

    async def create(self, **_kwargs):
        return self._response


class _FakeOpenAIClient:
    def __init__(self, response):
        self.chat = _Obj(completions=_FakeChatCompletions(response))


class _AsyncChunks:
    def __init__(self, chunks):
        self._chunks = chunks

    def __aiter__(self):
        self._iter = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


def _decode_cloud_envelope(payload: dict) -> dict:
    assert payload["payloadEncoding"] == "base64json"
    return json.loads(base64.urlsafe_b64decode(payload["payload"]).decode("utf-8"))


class LLMClientTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _config() -> Config:
        return Config(model={"name": "local-test"})

    @staticmethod
    def _bundled_config(model_name: str = "moonshotai/kimi-k2.5") -> Config:
        return Config(model={"name": model_name, "source_kind": "bundled"})

    async def test_complete_text_returns_final_text(self) -> None:
        client = LLMClient(self._config())
        client._non_stream_response = AsyncMock(
            return_value=StreamEvent(
                type=StreamEventType.MESSAGE_COMPLETE,
                text_delta=TextDelta(content="feat: simplify commits"),
            )
        )
        client.get_client = lambda: object()

        text = await client.complete_text([{"role": "user", "content": "hello"}])

        self.assertEqual(text, "feat: simplify commits")

    async def test_complete_text_raises_on_empty_output(self) -> None:
        client = LLMClient(self._config())
        client._non_stream_response = AsyncMock(
            return_value=StreamEvent(type=StreamEventType.MESSAGE_COMPLETE)
        )
        client.get_client = lambda: object()

        with self.assertRaisesRegex(
            ValueError, "Commit subject generation returned an empty response."
        ):
            await client.complete_text([{"role": "user", "content": "hello"}])

    async def test_cloud_requests_omit_optional_tool_fields_when_unused(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)

        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(capture=captured)

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
        ):
            events = []
            async for event in client._cloud_chat_completion(
                [{"role": "user", "content": "hello"}],
                tools=None,
            ):
                events.append(event)

        self.assertTrue(events)
        envelope = captured[0]["json"]
        payload = _decode_cloud_envelope(envelope)
        self.assertEqual(payload["model"], "moonshotai/kimi-k2.5")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hello"}])
        self.assertNotIn("tools", payload)
        self.assertNotIn("toolChoice", payload)
        self.assertNotIn("hello", json.dumps(envelope))

    async def test_subq_cloud_requests_use_provider_default_and_selected_effort(self) -> None:
        client = LLMClient(self._bundled_config("subq-savant-1.4"))
        messages = [{"role": "user", "content": "hello"}]
        session = object()
        streamed = []

        async def stream(_session, payload):
            streamed.append(payload)
            yield StreamEvent(type=StreamEventType.MESSAGE_COMPLETE, reasoning_content="working")

        with (
            patch.object(client, "_resolve_cloud_session", return_value=session),
            patch.object(client, "_stream_cloud_inference_events", side_effect=stream),
            patch.object(client, "_post_cloud_inference", AsyncMock(return_value=(200, {"ok": True, "output": "hello"}))) as post,
        ):
            events = [event async for event in client._cloud_chat_completion(messages)]
            self.assertNotIn("reasoningEffort", streamed[0])
            self.assertEqual(events[-1].reasoning_content, "working")
            client.config.model.reasoning_effort = "max"
            self.assertEqual(await client._cloud_complete_text(messages), "hello")
            self.assertEqual(post.await_args.args[1]["reasoningEffort"], "max")

    async def test_subq_savant_1_5_forces_temperature_one_for_text_and_chat(self) -> None:
        client = LLMClient(self._bundled_config("subq-savant-1.5"))
        messages = [{"role": "user", "content": "hello"}]
        session = object()
        streamed = []

        async def stream(_session, payload):
            streamed.append(payload)
            yield StreamEvent(type=StreamEventType.MESSAGE_COMPLETE, reasoning_content="working")

        client.config.model.temperature = 0.2
        with (
            patch.object(client, "_resolve_cloud_session", return_value=session),
            patch.object(client, "_stream_cloud_inference_events", side_effect=stream),
            patch.object(
                client,
                "_post_cloud_inference",
                AsyncMock(return_value=(200, {"ok": True, "output": "hello"})),
            ) as post,
        ):
            events = [event async for event in client._cloud_chat_completion(messages)]
            self.assertEqual(events[-1].reasoning_content, "working")
            self.assertEqual(streamed[0]["temperature"], 1.0)
            self.assertEqual(
                await client._cloud_complete_text(messages, temperature=0.2),
                "hello",
            )
            self.assertEqual(post.await_args.args[1]["temperature"], 1.0)

    async def test_cloud_requests_use_configured_max_output_tokens_over_defaults(self) -> None:
        messages = [{"role": "user", "content": "hello"}]
        session = object()
        streamed: list[dict] = []

        async def stream(_session, payload):
            streamed.append(payload)
            yield StreamEvent(type=StreamEventType.MESSAGE_COMPLETE, reasoning_content="working")

        def _client(model_name: str, *, source_kind: str = "bundled", max_output_tokens=None):
            config = Config(
                model={
                    "name": model_name,
                    "source_kind": source_kind,
                    "max_output_tokens": max_output_tokens,
                }
            )
            return LLMClient(config)

        cases = [
            ("subq-savant-1.5", "bundled", None, 32_768),
            ("deepseek-v4-pro", "bundled", None, 8_192),
            ("moonshotai/kimi-k2.5", "bundled", None, 4_096),
            ("subq-savant-1.5", "bundled", 16_384, 16_384),
            ("subq-savant-1.5", "bundled", 65_536, 65_536),
        ]
        for model_name, source_kind, max_output_tokens, expected in cases:
            client = _client(
                model_name,
                source_kind=source_kind,
                max_output_tokens=max_output_tokens,
            )
            with (
                patch.object(client, "_resolve_cloud_session", return_value=session),
                patch.object(client, "_stream_cloud_inference_events", side_effect=stream),
            ):
                streamed.clear()
                _ = [event async for event in client._cloud_chat_completion(messages)]
            self.assertEqual(streamed[0]["maxTokens"], expected, model_name)
            self.assertEqual(
                client.cloud_agent_max_output_tokens(),
                expected,
                model_name,
            )

    async def test_cloud_stream_falls_back_to_plain_payload_for_old_api(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        responses: list[object] = [
            _FakeResponse(
                status_code=400,
                payload={
                    "ok": False,
                    "error": {
                        "code": "invalid_request",
                        "details": {
                            "issues": {
                                "fieldErrors": {
                                    "model": ["Required"],
                                    "messages": ["Required"],
                                }
                            }
                        },
                    },
                },
            ),
            _FakeResponse(),
        ]

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(capture=captured, responses=responses)

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
        ):
            events = []
            async for event in client._cloud_chat_completion(
                [{"role": "user", "content": "hello"}],
                tools=None,
            ):
                events.append(event)

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["json"]["payloadEncoding"], "base64json")
        self.assertEqual(captured[1]["json"]["model"], "moonshotai/kimi-k2.5")
        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)

    async def test_cloud_stream_reuses_transport_and_refreshes_rejected_token_once(self) -> None:
        client = LLMClient(self._bundled_config())
        old = SimpleNamespace(api_url="http://127.0.0.1:4000", access_token="old")
        new = SimpleNamespace(api_url=old.api_url, access_token="new")
        captured = []
        transport = _FakeAsyncClient(
            capture=captured,
            responses=[
                _FakeResponse(status_code=401, payload={"error": {"code": "auth_required"}}),
                _FakeResponse(),
                _FakeResponse(),
            ],
        )
        with (
            patch("ite.client.llm_client.get_cloud_session", side_effect=[old, new, new]) as resolve,
            patch("ite.client.llm_client.httpx.AsyncClient", return_value=transport) as make_client,
        ):
            for expected in (
                [StreamEventType.RETRYING, StreamEventType.MESSAGE_COMPLETE],
                [StreamEventType.MESSAGE_COMPLETE],
            ):
                events = [
                    event.type async for event in client.chat_completion(
                        [{"role": "user", "content": "hello"}]
                    )
                ]
                self.assertEqual(events, expected)
            await client.close()
        make_client.assert_called_once()
        self.assertEqual([r["headers"]["authorization"] for r in captured], [
            "Bearer old", "Bearer new", "Bearer new",
        ])
        self.assertEqual(
            [call.kwargs for call in resolve.call_args_list],
            [
                {"verify_access": False, "rejected_access_token": None},
                {"verify_access": False, "rejected_access_token": "old"},
                {"verify_access": False, "rejected_access_token": None},
            ],
        )

    async def test_cloud_retries_stalled_headers_without_timing_out_stream_body(self) -> None:
        client = LLMClient(self._bundled_config())
        session = SimpleNamespace(api_url="http://localhost:4000", access_token="test")
        cancelled = asyncio.Event()
        attempts = 0

        class SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                await asyncio.sleep(0.03)
                yield b'{"type":"start"}\n{"type":"message_complete","finishReason":"stop"}\n'

        async def handle(_request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return httpx.Response(200, stream=SlowStream())

        client._cloud_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(client.close)
        with patch("ite.client.llm_client.CLOUD_RESPONSE_HEADERS_TIMEOUT", 0.02):
            async with asyncio.timeout(3):
                events = [
                    event.type async for event in client._stream_cloud_inference_events(session, {})
                ]
        self.assertTrue(cancelled.is_set())
        self.assertEqual(attempts, 2)
        self.assertEqual(events, [StreamEventType.RETRYING, StreamEventType.MESSAGE_COMPLETE])

    async def test_cloud_retries_disconnected_accepted_stream_before_output(self) -> None:
        client = LLMClient(self._bundled_config())
        session = SimpleNamespace(api_url="http://localhost:4000", access_token="test")
        attempts = 0

        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"type":"start"}\n'
                raise httpx.RemoteProtocolError("disconnected")

        class HealthyStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"type":"text_delta","content":"Recovered."}\n'
                yield b'{"type":"message_complete","finishReason":"stop","usage":{}}\n'

        async def handle(_request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(200, stream=BrokenStream())
            return httpx.Response(200, stream=HealthyStream())

        client._cloud_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(client.close)
        with patch("ite.client.llm_client.asyncio.sleep", new=AsyncMock()):
            events = []
            async for event in client._stream_cloud_inference_events(session, {}):
                events.append(event)
        self.assertEqual(attempts, 2)
        self.assertEqual(
            [event.type for event in events],
            [
                StreamEventType.RETRYING,
                StreamEventType.TEXT_DELTA,
                StreamEventType.MESSAGE_COMPLETE,
            ],
        )

    async def test_cloud_does_not_retry_disconnected_accepted_stream_after_output(
        self,
    ) -> None:
        client = LLMClient(self._bundled_config())
        session = SimpleNamespace(api_url="http://localhost:4000", access_token="test")
        attempts = 0

        class PartiallyDeliveredStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"type":"text_delta","content":"partial"}\n'
                raise httpx.RemoteProtocolError("disconnected")

        async def handle(_request):
            nonlocal attempts
            attempts += 1
            return httpx.Response(200, stream=PartiallyDeliveredStream())

        client._cloud_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(client.close)
        with (
            self.assertRaises(httpx.RemoteProtocolError),
            patch("ite.client.llm_client.asyncio.sleep", new=AsyncMock()),
        ):
            async for _ in client._stream_cloud_inference_events(session, {}):
                pass
        self.assertEqual(attempts, 1)

    async def test_cloud_stream_http_error_hides_endpoint_and_status(self) -> None:
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        original_async_client = httpx.AsyncClient

        def _handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                str(request.url),
                "http://127.0.0.1:4000/inference/chat",
            )
            return httpx.Response(502, content=b"")

        def _fake_async_client(*args, **kwargs):
            return original_async_client(
                transport=httpx.MockTransport(_handler),
                timeout=kwargs.get("timeout"),
            )

        with patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client):
            events = []
            async for event in client._stream_cloud_inference_events(
                session, {"model": "moonshotai/kimi-k2.5"}
            ):
                events.append(event)

        self.assertEqual(events[0].type, StreamEventType.ERROR)
        self.assertIn("Please try again shortly", events[0].error)
        self.assertNotIn("http://127.0.0.1:4000/inference/chat", events[0].error)

    async def test_cloud_stream_html_403_is_safe_for_users(self) -> None:
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        original_async_client = httpx.AsyncClient

        def _handler(request: httpx.Request) -> httpx.Response:
            self.assertTrue(request.headers["user-agent"].startswith("ite-agent/"))
            self.assertEqual(request.headers["x-ite-client"], "terminal-runtime")
            return httpx.Response(
                403,
                content=b"<!DOCTYPE html><html><head><title>Blocked</title></head></html>",
                headers={"content-type": "text/html"},
            )

        def _fake_async_client(*args, **kwargs):
            return original_async_client(
                transport=httpx.MockTransport(_handler),
                timeout=kwargs.get("timeout"),
            )

        with patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client):
            events = []
            async for event in client._stream_cloud_inference_events(
                session, {"model": "moonshotai/kimi-k2.5"}
            ):
                events.append(event)

        self.assertEqual(events[0].type, StreamEventType.ERROR)
        self.assertIn("Please try again shortly", events[0].error)
        self.assertNotIn("HTTP 403", events[0].error)
        self.assertNotIn("<!DOCTYPE html>", events[0].error)

    async def test_cloud_stream_generic_error_hides_endpoint(self) -> None:
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        original_async_client = httpx.AsyncClient

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=(
                    b'{"type":"error","error":'
                    b'{"message":"Bundled inference request failed."}}\n'
                ),
            )

        def _fake_async_client(*args, **kwargs):
            return original_async_client(
                transport=httpx.MockTransport(_handler),
                timeout=kwargs.get("timeout"),
            )

        with patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client):
            events = []
            async for event in client._stream_cloud_inference_events(
                session, {"model": "moonshotai/kimi-k2.5"}
            ):
                events.append(event)

        self.assertEqual(events[0].type, StreamEventType.ERROR)
        self.assertIn("Please try again shortly", events[0].error)
        self.assertNotIn("http://127.0.0.1:4000/inference/chat", events[0].error)

    def test_cloud_read_error_is_retryable(self) -> None:
        client = LLMClient(self._config())

        self.assertTrue(
            client._is_retryable_cloud_failure(
                error=httpx.ReadError("bad record mac")
            )
        )

    def test_format_cloud_error_hides_provider_failure_details(self) -> None:
        client = LLMClient(self._config())

        message = client._format_cloud_error(
            {
                "error": {
                    "code": "provider_request_failed",
                    "message": "Bundled inference provider request failed.",
                    "details": {
                        "provider": "minimax",
                        "providerStatus": 500,
                        "providerRef": "abc-123",
                        "providerMessage": "Provider request failed (500): Internal Server Error",
                    },
                }
            }
        )

        self.assertIn("Please try again shortly", message)
        self.assertNotIn("minimax", message.lower())
        self.assertNotIn("500", message)
        self.assertNotIn("abc-123", message)

    def test_operator_failures_never_show_legacy_api_diagnostics(self) -> None:
        client = LLMClient(self._config())
        for code in ("provider_request_failed", "provider_unavailable", "provider_not_configured", "internal_error", "unexpected_error"):
            with self.subTest(code=code):
                message = client._format_cloud_error({"error": {
                    "code": code, "message": "Insufficient Balance secret-upstream-reference",
                    "details": {"provider": "deepseek", "providerStatus": 402,
                                "providerMessage": "Insufficient Balance secret-upstream-reference"},
                }})
                self.assertEqual(message, "iTE couldn’t complete that request right now. Please try again shortly.")

    def test_format_cloud_error_points_entitlement_denied_to_pricing(self) -> None:
        client = LLMClient(self._config())

        message = client._format_cloud_error(
            {
                "error": {
                    "code": "entitlement_denied",
                    "message": "Bundled access is not enabled for this account.",
                }
            }
        )

        self.assertIn("/pricing", message)
        self.assertIn("iTE Pro", message)
        self.assertIn("own model provider", message)

    def test_format_cloud_error_points_quota_exhausted_to_billing_usage(self) -> None:
        client = LLMClient(self._config())

        message = client._format_cloud_error(
            {
                "error": {
                    "code": "quota_exhausted",
                    "message": "Bundled usage limit reached.",
                    "details": {"window": "seven_day"},
                }
            }
        )

        self.assertIn("account billing", message)
        self.assertIn("own key", message)
        self.assertIn("local model", message)

    def test_format_cloud_error_labels_monthly_quota_window(self) -> None:
        client = LLMClient(self._config())

        message = client._format_cloud_error(
            {
                "error": {
                    "code": "quota_exhausted",
                    "message": "Bundled usage limit reached.",
                    "details": {"window": "thirty_day"},
                }
            }
        )

        self.assertIn("30-day window", message)

    def test_cloud_suffix_uses_local_provider_when_user_base_url_is_configured(self) -> None:
        config = Config(
            model={"name": "kimi-k2.5:cloud"},
            api_key="ollama",
            base_url="http://localhost:11434/v1",
        )
        client = LLMClient(config)

        self.assertFalse(client._is_cloud_model())

    def test_model_without_user_credentials_routes_through_cloud(self) -> None:
        config = Config(
            model={"name": "moonshotai/kimi-k2.5", "source_kind": "bundled"},
            api_key="",
            base_url="",
        )
        client = LLMClient(config)

        self.assertTrue(client._is_cloud_model())

    def test_saved_profile_for_current_model_prevents_cloud_routing(self) -> None:
        config = Config(
            model={"name": "moonshotai/kimi-k2.5"},
            api_key="",
            base_url="",
        )
        client = LLMClient(config)

        with patch(
            "ite.client.llm_client.load_saved_custom_provider",
            return_value={
                "moonshotai/kimi-k2.5": {
                    "model_name": "moonshotai/kimi-k2.5",
                    "api_key": "sk-local",
                    "base_url": "https://openrouter.ai/api/v1",
                }
            },
        ):
            self.assertFalse(client._is_cloud_model())

    def test_cloud_model_name_resolution_preserves_canonical_bundled_ids(self) -> None:
        self.assertEqual(
            LLMClient(
                Config(model={"name": "minimax/minimax-m2.5", "source_kind": "bundled"})
            )._resolve_cloud_model_name(),
            "minimax/minimax-m2.5",
        )
        self.assertEqual(
            LLMClient(
                Config(model={"name": "moonshotai/kimi-k2.6", "source_kind": "bundled"})
            )._resolve_cloud_model_name(),
            "moonshotai/kimi-k2.6",
        )

    async def test_cloud_chat_completion_retries_transient_provider_failure(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        responses: list[object] = [
            _FakeResponse(
                status_code=502,
                payload={
                    "ok": False,
                    "error": {
                        "code": "provider_request_failed",
                        "details": {
                            "provider": "ollama-dev",
                            "providerStatus": 500,
                            "providerMessage": "Internal Server Error",
                        },
                    },
                },
            ),
            _FakeResponse(),
        ]

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(capture=captured, responses=responses)

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
            patch("ite.client.llm_client.asyncio.sleep", new=AsyncMock()),
        ):
            events = []
            async for event in client._cloud_chat_completion(
                [{"role": "user", "content": "hello"}],
                tools=None,
            ):
                events.append(event)

        self.assertEqual(len(captured), 2)
        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)

    async def test_cloud_chat_completion_preserves_usage_summary_quotas(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        quotas = {"fiveHour": {"usedUsdCents": 0.5, "capUsdCents": 100}}
        responses: list[object] = [
            _FakeResponse(
                stream_events=[
                    {
                        "type": "message_complete",
                        "finishReason": "stop",
                        "usage": {
                            "promptTokens": 10,
                            "completionTokens": 2,
                            "totalTokens": 12,
                        },
                        "quotas": quotas,
                    }
                ]
            )
        ]

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(capture=captured, responses=responses)

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
        ):
            events = []
            async for event in client._cloud_chat_completion(
                [{"role": "user", "content": "hello"}],
                tools=None,
            ):
                events.append(event)

        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)
        self.assertEqual(events[-1].usage_summary, {"quotas": quotas})

    async def test_cloud_complete_text_retries_transient_connection_error(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()
        responses: list[object] = [
            httpx.ConnectError("connection reset"),
            _FakeResponse(payload={"ok": True, "output": "continued", "usage": {}}),
        ]

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(capture=captured, responses=responses)

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
            patch("ite.client.llm_client.asyncio.sleep", new=AsyncMock()),
        ):
            text = await client._cloud_complete_text([{"role": "user", "content": "hello"}])

        self.assertEqual(text, "continued")
        self.assertEqual(len(captured), 2)

    async def test_cloud_chat_completion_falls_back_to_saved_provider_on_entitlement_denied(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(
                capture=captured,
                responses=[
                    _FakeResponse(
                        status_code=403,
                        payload={
                            "ok": False,
                            "error": {
                                "code": "entitlement_denied",
                                "message": "Bundled access is not enabled for this account.",
                            },
                        },
                    )
                ],
            )

        async def _fake_stream_response(_client, kwargs):
            self.assertEqual(kwargs["model"], "ollama/deepseek-r1")
            yield StreamEvent(
                type=StreamEventType.TEXT_DELTA,
                text_delta=TextDelta(content="Recovered locally."),
            )
            yield StreamEvent(type=StreamEventType.MESSAGE_COMPLETE)

        client.get_client = lambda: object()
        client._stream_response = _fake_stream_response

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
            patch(
                "ite.client.llm_client.load_saved_custom_provider",
                return_value={
                    "ollama/deepseek-r1": {
                        "model_name": "ollama/deepseek-r1",
                        "api_key": "ollama",
                        "base_url": "http://localhost:11434/v1",
                    }
                },
            ),
        ):
            events = []
            async for event in client.chat_completion(
                [{"role": "user", "content": "hello"}],
                tools=None,
            ):
                events.append(event)

        self.assertEqual(events[0].type, StreamEventType.RETRYING)
        self.assertEqual(events[1].text_delta.content, "Recovered locally.")
        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)
        self.assertEqual(client.config.model_name, "ollama/deepseek-r1")
        self.assertEqual(client.config.base_url, "http://localhost:11434/v1")
        self.assertEqual(client.config.model.source_kind, "saved")

    async def test_cloud_complete_text_falls_back_to_saved_provider_on_entitlement_denied(self) -> None:
        captured: list[dict] = []
        config = self._bundled_config()
        client = LLMClient(config)
        session = type(
            "CloudSessionStub",
            (),
            {"api_url": "http://127.0.0.1:4000", "access_token": "token"},
        )()

        def _fake_async_client(*args, **kwargs):
            return _FakeAsyncClient(
                capture=captured,
                responses=[
                    _FakeResponse(
                        status_code=403,
                        payload={
                            "ok": False,
                            "error": {
                                "code": "entitlement_denied",
                                "message": "Bundled access is not enabled for this account.",
                            },
                        },
                    )
                ],
            )

        client.get_client = lambda: object()
        client._non_stream_response = AsyncMock(
            return_value=StreamEvent(
                type=StreamEventType.MESSAGE_COMPLETE,
                text_delta=TextDelta(content="Recovered locally."),
            )
        )

        with (
            patch("ite.client.llm_client.get_cloud_session", return_value=session),
            patch("ite.client.llm_client.httpx.AsyncClient", side_effect=_fake_async_client),
            patch(
                "ite.client.llm_client.load_saved_custom_provider",
                return_value={
                    "ollama/deepseek-r1": {
                        "model_name": "ollama/deepseek-r1",
                        "api_key": "ollama",
                        "base_url": "http://localhost:11434/v1",
                    }
                },
            ),
        ):
            messages = [{"role": "user", "content": "hello"}]
            with self.assertRaises(RuntimeError):
                await client.complete_text(messages, allow_provider_fallback=False)
            self.assertEqual(client.config.model.source_kind, "bundled")
            client._non_stream_response.assert_not_awaited()

            text = await client.complete_text(messages)

        self.assertEqual(text, "Recovered locally.")
        self.assertEqual(client.config.model_name, "ollama/deepseek-r1")
        self.assertEqual(client.config.base_url, "http://localhost:11434/v1")
        self.assertEqual(client.config.model.source_kind, "saved")

    async def test_chat_completion_preserves_model_name_for_user_provider_requests(self) -> None:
        config = Config(
            model={"name": "kimi-k2.5:cloud"},
            api_key="ollama",
            base_url="http://localhost:11434/v1",
        )
        client = LLMClient(config)

        captured_kwargs: dict = {}

        async def _fake_stream_response(_client, kwargs):
            captured_kwargs.update(kwargs)
            yield StreamEvent(type=StreamEventType.MESSAGE_COMPLETE)

        client.get_client = lambda: object()
        client._stream_response = _fake_stream_response

        events = []
        async for event in client.chat_completion(
            [{"role": "user", "content": "hello"}],
            tools=None,
        ):
            events.append(event)

        self.assertEqual(captured_kwargs["model"], "kimi-k2.5:cloud")
        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)

    async def test_stream_response_captures_reasoning_content_for_replay(self) -> None:
        chunks = _AsyncChunks(
            [
                _Obj(
                    usage=None,
                    choices=[
                        _Obj(
                            finish_reason=None,
                            delta=_Obj(
                                content=None,
                                reasoning_content="look up the date",
                                tool_calls=None,
                            ),
                        )
                    ],
                ),
                _Obj(
                    usage=None,
                    choices=[
                        _Obj(
                            finish_reason="tool_calls",
                            delta=_Obj(
                                content="I will check.",
                                reasoning_content=None,
                                tool_calls=None,
                            ),
                        )
                    ],
                ),
            ]
        )
        client = LLMClient(self._config())

        events = [
            event
            async for event in client._stream_response(
                _FakeOpenAIClient(chunks),
                {"model": "deepseek-v4-pro", "messages": [], "stream": True},
            )
        ]

        self.assertEqual(events[-1].type, StreamEventType.MESSAGE_COMPLETE)
        self.assertEqual(events[-1].reasoning_content, "look up the date")

    def test_sanitize_messages_preserves_deepseek_v4_reasoning_content(self) -> None:
        client = LLMClient(
            Config(
                model={"name": "deepseek-v4-pro"},
                api_key="sk-test",
                base_url="https://api.deepseek.com",
            )
        )

        sanitized = client._sanitize_messages(
            [
                {
                    "role": "assistant",
                    "content": "I will check.",
                    "reasoning_content": "I need a tool result.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "shell", "arguments": "{}"},
                        }
                    ],
                }
            ]
        )

        self.assertEqual(sanitized[0]["reasoning_content"], "I need a tool result.")

    def test_sanitize_messages_omits_reasoning_content_for_other_providers(self) -> None:
        client = LLMClient(
            Config(
                model={"name": "gpt-5.4"},
                api_key="sk-test",
                base_url="https://api.openai.com/v1",
            )
        )

        sanitized = client._sanitize_messages(
            [
                {
                    "role": "assistant",
                    "content": "I will check.",
                    "reasoning_content": "provider-private reasoning",
                }
            ]
        )

        self.assertNotIn("reasoning_content", sanitized[0])

    def test_deepseek_v4_pro_is_not_detected_as_vision_capable(self) -> None:
        """deepseek-v4-pro is text-only when called directly (BYOK), so its
        names must NOT resolve as vision-capable on the client. Bundled DeepSeek V4 Pro
        image routing is driven by cloud capabilities, not the name heuristic."""
        self.assertFalse(detect_vision_from_model_name("deepseek-v4-pro"))
        self.assertFalse(detect_vision_from_model_name("deepseek/deepseek-v4-pro"))
        self.assertFalse(detect_vision_from_model_name("kimi-k2.5"))
        self.assertTrue(detect_vision_from_model_name("gpt-4o"))
        self.assertTrue(detect_vision_from_model_name("claude-3-5-sonnet"))

    def test_sanitize_messages_strips_image_url_parts_when_model_lacks_vision(self) -> None:
        """When config.model.supports_vision is False, image_url entries are
        removed from multimodel content arrays and text parts are joined."""
        client = LLMClient(
            Config(
                model={"name": "deepseek-v4-pro", "supports_vision": False},
                api_key="sk-test",
                base_url="https://api.deepseek.com",
            )
        )

        sanitized = client._sanitize_messages(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,abc123"},
                        },
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_read_img",
                    "content": [
                        {"type": "text", "text": '{"dimensions": {"width": 100, "height": 200}}'},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,def456"},
                        },
                    ],
                },
            ]
        )

        self.assertEqual(sanitized[0]["content"], "Describe this image.")
        self.assertIsInstance(sanitized[0]["content"], str)
        self.assertEqual(
            sanitized[1]["content"],
            '{"dimensions": {"width": 100, "height": 200}}',
        )
        self.assertIsInstance(sanitized[1]["content"], str)

    def test_sanitize_messages_preserves_multimodal_content_when_vision_supported(self) -> None:
        """When config.model.supports_vision is True (default), multimodal
        content arrays pass through unchanged."""
        client = LLMClient(
            Config(
                model={"name": "minimax-m3"},
                api_key="sk-test",
                base_url="https://api.minimax.chat/v1",
            )
        )

        multimodal: list[dict[str, Any]] = [
            {"type": "text", "text": "Describe this image."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc123"}},
        ]
        sanitized = client._sanitize_messages(
            [{"role": "user", "content": multimodal}]
        )

        self.assertEqual(sanitized[0]["content"], multimodal)
        self.assertIsInstance(sanitized[0]["content"], list)
        self.assertEqual(len(sanitized[0]["content"]), 2)


if __name__ == "__main__":
    unittest.main()
