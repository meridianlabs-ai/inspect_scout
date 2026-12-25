"""SDK-backed tests for the observe capture proxies.

Real OpenAI/Anthropic SDK stream objects over mocked HTTP, wrapped by the
capture proxies the providers install, plus the ObjectProxy attribute
isolation and unwrapping those proxies rely on.
"""

import inspect
import json
from types import FunctionType
from typing import Any, Literal

import anthropic
import httpx2
import openai
import pytest
from anthropic.resources.messages import AsyncMessages, Messages
from anthropic.types import Message
from inspect_scout._observe.providers.anthropic import (
    AnthropicAsyncStreamCapture,
    AnthropicAsyncStreamManagerCapture,
    AnthropicStreamCapture,
    AnthropicStreamManagerCapture,
)
from inspect_scout._observe.providers.openai import (
    OpenAIChatAsyncStreamCapture,
    OpenAIChatStreamCapture,
    OpenAIResponsesAsyncStreamCapture,
    OpenAIResponsesStreamCapture,
)
from inspect_scout._observe.providers.provider import ObjectProxyBase
from openai.resources.chat.completions import AsyncCompletions, Completions
from openai.resources.responses import AsyncResponses, Responses


@pytest.fixture(autouse=True)
def _unpatched_sdk_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    # Other observe tests leave process-wide capture hooks installed. Keep the
    # SDK's own function decorators, and restore the existing hooks afterward.
    for resource, name in (
        (Completions, "create"),
        (AsyncCompletions, "create"),
        (Responses, "create"),
        (AsyncResponses, "create"),
        (Messages, "create"),
        (AsyncMessages, "create"),
        (Messages, "stream"),
        (AsyncMessages, "stream"),
    ):
        method = getattr(resource, name)
        monkeypatch.setattr(
            resource,
            name,
            inspect.unwrap(method, stop=lambda fn: type(fn) is FunctionType),
        )


def _sse(*events: dict[str, Any]) -> bytes:
    return "".join(
        f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"
        for event in events
    ).encode()


def _response(body: bytes) -> httpx2.Response:
    return httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=httpx2.ByteStream(body),
    )


def _transport(response: httpx2.Response) -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda _request: response)


def _openai_response(api: Literal["chat", "responses"]) -> httpx2.Response:
    if api == "chat":
        return _response(
            _sse(
                {
                    "id": "chat-test",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "test",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "hello"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )
        )
    return _response(
        _sse(
            {
                "type": "response.completed",
                "sequence_number": 0,
                "response": {
                    "id": "response-test",
                    "object": "response",
                    "created_at": 0,
                    "model": "test",
                    "output": [],
                    "parallel_tool_calls": False,
                    "tool_choice": "auto",
                    "tools": [],
                    "status": "completed",
                },
            }
        )
    )


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_openai_sync_sdk_stream(api: Literal["chat", "responses"]) -> None:
    response = _openai_response(api)
    captures: list[dict[str, Any]] = []
    with openai.OpenAI(
        api_key="test", http_client=httpx2.Client(transport=_transport(response))
    ) as client:
        if api == "chat":
            stream = client.chat.completions.create(
                model="test", messages=[], stream=True
            )
            proxy = OpenAIChatStreamCapture(stream, {}, captures.append)
            assert proxy.__wrapped__ is stream
            assert isinstance(proxy, openai.Stream)
            assert not hasattr(stream, "_self_accumulator")
            chunks = list(proxy)
            assert chunks[0].choices[0].delta.content == "hello"
        else:
            events = list(
                OpenAIResponsesStreamCapture(
                    client.responses.create(model="test", input="hi", stream=True),
                    {},
                    captures.append,
                )
            )
            assert events[0].type == "response.completed"
    assert len(captures) == 1
    assert captures[0]["api"] == ("completions" if api == "chat" else "responses")
    assert response.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses"])
async def test_openai_async_sdk_stream(api: Literal["chat", "responses"]) -> None:
    response = _openai_response(api)
    captures: list[dict[str, Any]] = []
    async with openai.AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=_transport(response))
    ) as client:
        if api == "chat":
            stream = await client.chat.completions.create(
                model="test", messages=[], stream=True
            )
            proxy = OpenAIChatAsyncStreamCapture(stream, {}, captures.append)
            assert proxy.__wrapped__ is stream
            assert isinstance(proxy, openai.AsyncStream)
            chunks = [chunk async for chunk in proxy]
            assert chunks[0].choices[0].delta.content == "hello"
        else:
            events = [
                event
                async for event in OpenAIResponsesAsyncStreamCapture(
                    await client.responses.create(
                        model="test", input="hi", stream=True
                    ),
                    {},
                    captures.append,
                )
            ]
            assert events[0].type == "response.completed"
    assert len(captures) == 1
    assert response.is_closed


def _anthropic_response(*, fail: bool = False) -> httpx2.Response:
    body = _sse(
        {
            "type": "message_start",
            "message": {
                "id": "msg-test",
                "type": "message",
                "role": "assistant",
                "model": "test",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "hello"},
        },
    )
    body += (
        _sse(
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "overloaded"},
            }
        )
        if fail
        else _sse(
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        )
    )
    return _response(body)


def test_anthropic_sync_sdk_stream() -> None:
    response = _anthropic_response()
    captures: list[dict[str, Any]] = []
    with anthropic.Anthropic(
        api_key="test", http_client=httpx2.Client(transport=_transport(response))
    ) as client:
        stream = client.messages.create(
            model="test", max_tokens=5, messages=[], stream=True
        )
        proxy = AnthropicStreamCapture(stream, {}, captures.append)
        assert proxy.__wrapped__ is stream
        events = list(proxy)
        assert events[-1].type == "message_stop"
    assert len(captures) == 1
    assert captures[0]["response"]["content"][0]["text"] == "hello"
    assert response.is_closed


@pytest.mark.asyncio
async def test_anthropic_async_sdk_stream() -> None:
    response = _anthropic_response()
    captures: list[dict[str, Any]] = []
    async with anthropic.AsyncAnthropic(
        api_key="test", http_client=httpx2.AsyncClient(transport=_transport(response))
    ) as client:
        stream = await client.messages.create(
            model="test", max_tokens=5, messages=[], stream=True
        )
        proxy = AnthropicAsyncStreamCapture(stream, {}, captures.append)
        assert proxy.__wrapped__ is stream
        events = [event async for event in proxy]
        assert events[-1].type == "message_stop"
    assert len(captures) == 1
    assert response.is_closed


@pytest.mark.parametrize("via", ["iter", "text", "final"])
@pytest.mark.parametrize("fail", [False, True])
def test_anthropic_sync_sdk_manager(via: str, fail: bool) -> None:
    response = _anthropic_response(fail=fail)
    captures: list[dict[str, Any]] = []
    with anthropic.Anthropic(
        api_key="test", http_client=httpx2.Client(transport=_transport(response))
    ) as client:
        manager = AnthropicStreamManagerCapture(
            client.messages.stream(model="test", max_tokens=5, messages=[]),
            {},
            captures.append,
        )
        error: anthropic.APIError | None = None
        try:
            with manager as stream:
                if via == "iter":
                    list(stream)
                elif via == "text":
                    assert "".join(stream.text_stream) == "hello"
                else:
                    assert isinstance(stream.get_final_message(), Message)
                assert stream.get_final_text() == "hello"
        except anthropic.APIError as exc:
            error = exc
        assert response.is_closed
    assert len(captures) == 1
    if fail:
        assert error is not None
        assert captures[0]["error"] is error
    else:
        assert error is None
        assert "error" not in captures[0]
    message = captures[0]["response"]
    assert isinstance(message, Message)
    assert message.content[0].type == "text"
    assert message.content[0].text == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["iter", "text", "final"])
@pytest.mark.parametrize("fail", [False, True])
async def test_anthropic_async_sdk_manager(via: str, fail: bool) -> None:
    response = _anthropic_response(fail=fail)
    captures: list[dict[str, Any]] = []
    async with anthropic.AsyncAnthropic(
        api_key="test", http_client=httpx2.AsyncClient(transport=_transport(response))
    ) as client:
        manager = AnthropicAsyncStreamManagerCapture(
            client.messages.stream(model="test", max_tokens=5, messages=[]),
            {},
            captures.append,
        )
        error: anthropic.APIError | None = None
        try:
            async with manager as stream:
                if via == "iter":
                    async for _ in stream:
                        pass
                elif via == "text":
                    assert (
                        "".join([text async for text in stream.text_stream]) == "hello"
                    )
                else:
                    assert isinstance(await stream.get_final_message(), Message)
                assert await stream.get_final_text() == "hello"
        except anthropic.APIError as exc:
            error = exc
        assert response.is_closed
    assert len(captures) == 1
    if fail:
        assert error is not None
        assert captures[0]["error"] is error
    else:
        assert error is None
        assert "error" not in captures[0]
    message = captures[0]["response"]
    assert isinstance(message, Message)
    assert message.content[0].type == "text"
    assert message.content[0].text == "hello"


class _Counter:
    value = 0


class _CounterProxy(ObjectProxyBase):
    value: int
    _self_marker: str


def test_proxy_attribute_isolation_and_unwrapping() -> None:
    counter = _Counter()
    proxy = _CounterProxy(counter)
    proxy.value = 5
    proxy._self_marker = "private"
    assert counter.value == 5
    assert proxy.value == 5
    assert proxy._self_marker == "private"
    assert not hasattr(counter, "_self_marker")
    assert proxy.__wrapped__ is counter
    assert isinstance(proxy, _Counter)


def _chat_chunk(content: str, finish_reason: str | None) -> dict[str, Any]:
    return {
        "id": "chat-test",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "test",
        "choices": [
            {
                "index": 0,
                "delta": {"content": content},
                "finish_reason": finish_reason,
            }
        ],
    }


def _raw_stream_response(
    provider: Literal["openai", "anthropic"], *, fail: bool = False
) -> httpx2.Response:
    if provider == "anthropic":
        return _anthropic_response(fail=fail)
    if fail:
        return _response(
            _sse(_chat_chunk("hello", None), {"error": {"message": "overloaded"}})
        )
    return _response(_sse(_chat_chunk("hel", None), _chat_chunk("lo", "stop")))


def _sync_raw_capture(
    provider: Literal["openai", "anthropic"],
    response: httpx2.Response,
    captures: list[dict[str, Any]],
) -> OpenAIChatStreamCapture | AnthropicStreamCapture:
    http_client = httpx2.Client(transport=_transport(response))
    if provider == "openai":
        return OpenAIChatStreamCapture(
            openai.OpenAI(
                api_key="test", http_client=http_client
            ).chat.completions.create(model="test", messages=[], stream=True),
            {},
            captures.append,
        )
    return AnthropicStreamCapture(
        anthropic.Anthropic(api_key="test", http_client=http_client).messages.create(
            model="test", max_tokens=5, messages=[], stream=True
        ),
        {},
        captures.append,
    )


async def _async_raw_capture(
    provider: Literal["openai", "anthropic"],
    response: httpx2.Response,
    captures: list[dict[str, Any]],
) -> OpenAIChatAsyncStreamCapture | AnthropicAsyncStreamCapture:
    http_client = httpx2.AsyncClient(transport=_transport(response))
    if provider == "openai":
        return OpenAIChatAsyncStreamCapture(
            await openai.AsyncOpenAI(
                api_key="test", http_client=http_client
            ).chat.completions.create(model="test", messages=[], stream=True),
            {},
            captures.append,
        )
    return AnthropicAsyncStreamCapture(
        await anthropic.AsyncAnthropic(
            api_key="test", http_client=http_client
        ).messages.create(model="test", max_tokens=5, messages=[], stream=True),
        {},
        captures.append,
    )


def _captured_text(data: dict[str, Any]) -> str:
    response = data["response"]
    message = response["choices"][0]["message"] if "api" in data else response
    content = message["content"]
    return content if isinstance(content, str) else str(content[0]["text"])


RAW_STREAM_PROVIDERS = pytest.mark.parametrize("provider", ["openai", "anthropic"])
RAW_STREAM_READS = pytest.mark.parametrize("read", ["iter", "next", "break", "resume"])


@RAW_STREAM_PROVIDERS
@RAW_STREAM_READS
@pytest.mark.parametrize("managed", [True, False])
def test_raw_sync_stream_reads(
    provider: Literal["openai", "anthropic"], read: str, managed: bool
) -> None:
    response = _raw_stream_response(provider)
    captures: list[dict[str, Any]] = []
    stream = _sync_raw_capture(provider, response, captures)

    def consume(s: Any) -> None:
        if read == "next":
            next(s)
        elif read != "iter":
            for _ in s:
                break
        if read != "break":
            list(s)

    if managed:
        with stream as s:
            consume(s)
        assert len(captures) == 1
        assert response.is_closed
    else:
        consume(stream)
    assert "error" not in captures[-1]
    if read != "break":
        assert _captured_text(captures[-1]) == "hello"


@pytest.mark.asyncio
@RAW_STREAM_PROVIDERS
@RAW_STREAM_READS
@pytest.mark.parametrize("managed", [True, False])
async def test_raw_async_stream_reads(
    provider: Literal["openai", "anthropic"], read: str, managed: bool
) -> None:
    response = _raw_stream_response(provider)
    captures: list[dict[str, Any]] = []
    stream = await _async_raw_capture(provider, response, captures)

    async def consume(s: Any) -> None:
        if read == "next":
            await anext(s)
        elif read != "iter":
            iterator = aiter(s)
            await anext(iterator)
            await iterator.aclose()
        if read != "break":
            async for _ in s:
                pass

    if managed:
        async with stream as s:
            await consume(s)
        assert len(captures) == 1
        assert response.is_closed
    else:
        await consume(stream)
    assert "error" not in captures[-1]
    if read != "break":
        assert _captured_text(captures[-1]) == "hello"


@RAW_STREAM_PROVIDERS
def test_raw_sync_stream_error_in_context_manager(
    provider: Literal["openai", "anthropic"],
) -> None:
    response = _raw_stream_response(provider, fail=True)
    captures: list[dict[str, Any]] = []
    with pytest.raises((openai.APIError, anthropic.APIError)) as exc_info:
        with _sync_raw_capture(provider, response, captures) as stream:
            list(stream)
    assert len(captures) == 1
    assert captures[0]["error"] is exc_info.value
    assert _captured_text(captures[0]) == "hello"
    assert response.is_closed


@pytest.mark.asyncio
@RAW_STREAM_PROVIDERS
async def test_raw_async_stream_error_in_context_manager(
    provider: Literal["openai", "anthropic"],
) -> None:
    response = _raw_stream_response(provider, fail=True)
    captures: list[dict[str, Any]] = []
    with pytest.raises((openai.APIError, anthropic.APIError)) as exc_info:
        async with await _async_raw_capture(provider, response, captures) as stream:
            async for _ in stream:
                pass
    assert len(captures) == 1
    assert captures[0]["error"] is exc_info.value
    assert _captured_text(captures[0]) == "hello"
    assert response.is_closed


def _unusable_chunk_response() -> httpx2.Response:
    return _response(
        _sse(
            _chat_chunk("hel", None),
            _chat_chunk("", None) | {"choices": None},
            _chat_chunk("lo", "stop"),
        )
    )


@pytest.mark.parametrize("managed", [True, False])
def test_sync_stream_survives_a_chunk_that_cannot_be_recorded(managed: bool) -> None:
    captures: list[dict[str, Any]] = []
    stream = _sync_raw_capture("openai", _unusable_chunk_response(), captures)
    if managed:
        with stream as s:
            chunks = list(s)
    else:
        chunks = list(stream)
    assert len(chunks) == 3
    assert len(captures) == 1
    assert isinstance(captures[0]["error"], TypeError)
    assert _captured_text(captures[0]) == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_async_stream_survives_a_chunk_that_cannot_be_recorded(
    managed: bool,
) -> None:
    captures: list[dict[str, Any]] = []
    stream = await _async_raw_capture("openai", _unusable_chunk_response(), captures)
    if managed:
        async with stream as s:
            chunks = [chunk async for chunk in s]
    else:
        chunks = [chunk async for chunk in stream]
    assert len(chunks) == 3
    assert len(captures) == 1
    assert isinstance(captures[0]["error"], TypeError)
    assert _captured_text(captures[0]) == "hello"
