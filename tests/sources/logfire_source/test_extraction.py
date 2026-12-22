"""Tests for Logfire data extraction."""

import json
import subprocess
import sys
from typing import Any

import pytest
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    Content,
    ContentDocument,
    ContentImage,
    ContentText,
)
from inspect_scout.sources._logfire.detection import Instrumentor
from inspect_scout.sources._logfire.extraction import (
    extract_input_messages,
    extract_output,
    extract_tools,
    extract_usage,
    sum_latency,
    sum_tokens,
)

from .mocks import (
    create_anthropic_llm_span,
    create_openai_llm_span,
    create_openai_tools,
)


def _tool_round_trip_span(
    system: str, response: Any = "Sunny", response_key: str = "response"
) -> dict[str, Any]:
    input_messages = [
        {"role": "user", "parts": [{"type": "text", "content": "Weather?"}]},
        {
            "role": "assistant",
            "parts": [
                {
                    "type": "tool_call",
                    "id": "toolu_1",
                    "name": "get_weather",
                    "arguments": {"city": "Paris"},
                }
            ],
        },
        {
            "role": "user",
            "parts": [
                {"type": "tool_call_response", "id": "toolu_1", response_key: response}
            ],
        },
    ]
    return {
        "attributes": {
            "gen_ai.system": system,
            "request_data": {"model": "test-model"},
            "gen_ai.input.messages": json.dumps(input_messages),
        },
        "otel_events": [],
    }


# Runs in a fresh interpreter: blocking openai after something else in the
# process has imported it doesn't simulate an uninstalled SDK.
_EXTRACT_ANTHROPIC_WITHOUT_OPENAI = """
import asyncio, json, sys
sys.path = json.loads(sys.argv[2])
sys.modules["openai"] = None
from inspect_scout.sources._logfire.detection import Instrumentor
from inspect_scout.sources._logfire.extraction import extract_input_messages
span = json.loads(sys.argv[1])
messages = asyncio.run(extract_input_messages(span, Instrumentor.ANTHROPIC))
print(json.dumps([m.role for m in messages]))
"""


def test_extract_anthropic_input_messages_without_openai_sdk() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _EXTRACT_ANTHROPIC_WITHOUT_OPENAI,
            json.dumps(_tool_round_trip_span("anthropic")),
            json.dumps(sys.path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["user", "assistant", "tool"]


class TestExtractInputMessages:
    """Tests for extract_input_messages function."""

    @pytest.mark.asyncio
    async def test_extract_from_events_openai(self) -> None:
        """Extract messages from span events for OpenAI."""
        span = create_openai_llm_span(
            input_messages=[
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "Hello!"},
            ]
        )
        messages = await extract_input_messages(span, Instrumentor.OPENAI)

        # Should have system and user messages
        assert len(messages) >= 1
        # Check that we got the user message at minimum
        user_msgs = [m for m in messages if hasattr(m, "role") and m.role == "user"]
        assert len(user_msgs) >= 1

    @pytest.mark.asyncio
    async def test_extract_from_events_anthropic(self) -> None:
        """Extract messages from span events for Anthropic."""
        span = create_anthropic_llm_span(
            input_messages=[{"role": "user", "content": "Hello!"}],
            system="You are helpful.",
        )
        messages = await extract_input_messages(span, Instrumentor.ANTHROPIC)

        assert len(messages) >= 1

    @pytest.mark.asyncio
    async def test_extract_from_indexed_attributes(self) -> None:
        """Extract messages from indexed attributes."""
        span = {
            "attributes": {
                "gen_ai.prompt.0.role": "user",
                "gen_ai.prompt.0.content": "Hello!",
                "gen_ai.prompt.1.role": "assistant",
                "gen_ai.prompt.1.content": "Hi there!",
            },
            "otel_events": [],
        }
        messages = await extract_input_messages(span, Instrumentor.OPENAI)

        assert len(messages) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "system,instrumentor",
        [
            ("anthropic", Instrumentor.ANTHROPIC),
            ("openai", Instrumentor.OPENAI),
        ],
    )
    async def test_extract_from_input_messages_with_tool_call(
        self, system: str, instrumentor: Instrumentor
    ) -> None:
        """Extract a tool round trip from gen_ai.input.messages (semconv v2)."""
        span = _tool_round_trip_span(system)
        messages = await extract_input_messages(span, instrumentor)

        assert [m.role for m in messages] == ["user", "assistant", "tool"]
        assistant = messages[1]
        assert isinstance(assistant, ChatMessageAssistant)
        assert assistant.tool_calls is not None
        assert assistant.tool_calls[0].function == "get_weather"
        assert assistant.tool_calls[0].arguments == {"city": "Paris"}
        tool = messages[2]
        assert isinstance(tool, ChatMessageTool)
        assert tool.tool_call_id == "toolu_1"
        assert tool.text == "Sunny"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response,expected",
        [
            pytest.param(
                [{"type": "text", "content": "Sunny"}],
                [ContentText(text="Sunny")],
                id="text",
            ),
            pytest.param(
                [
                    {"type": "text", "content": "Screenshot"},
                    {
                        "type": "blob",
                        "modality": "image",
                        "content": "iVBORw0KGgo=",
                        "mime_type": "image/png",
                    },
                ],
                [
                    ContentText(text="Screenshot"),
                    ContentImage(image="data:image/png;base64,iVBORw0KGgo="),
                ],
                id="image",
            ),
            pytest.param(
                [
                    {
                        "type": "blob",
                        "modality": "document",
                        "content": "JVBERi0=",
                        "mime_type": "application/pdf",
                    }
                ],
                [
                    ContentDocument(
                        document="data:application/pdf;base64,JVBERi0=",
                        mime_type="application/pdf",
                    )
                ],
                id="document",
            ),
            pytest.param(
                [{"type": "uri", "modality": "image", "uri": "https://x.test/a.png"}],
                [ContentImage(image="https://x.test/a.png")],
                id="url",
            ),
            pytest.param(
                [{"type": "file", "modality": "image", "file_id": "file_1"}],
                [
                    ContentText(
                        text='{"type": "file", "modality": "image", "file_id": "file_1"}'
                    )
                ],
                id="unknown-part",
            ),
            pytest.param(
                [{"type": "uri", "modality": "image", "uri": 5}],
                [ContentText(text='{"type": "uri", "modality": "image", "uri": 5}')],
                id="malformed-uri",
            ),
            pytest.param(
                [
                    {
                        "type": "blob",
                        "modality": "image",
                        "content": [105, 86],
                        "mime_type": "image/png",
                    }
                ],
                [
                    ContentText(
                        text='{"type": "blob", "modality": "image", '
                        '"content": [105, 86], "mime_type": "image/png"}'
                    )
                ],
                id="malformed-blob",
            ),
            pytest.param(
                [{"type": "text", "content": "Sunny", "score": 1}],
                [ContentText(text='{"type": "text", "content": "Sunny", "score": 1}')],
                id="text-with-other-fields",
            ),
            pytest.param([], [], id="empty"),
        ],
    )
    async def test_extract_anthropic_tool_result_parts(
        self, response: list[dict[str, Any]], expected: list[Content]
    ) -> None:
        """An Anthropic tool result recorded as a list of parts keeps them."""
        span = _tool_round_trip_span("anthropic", response)
        messages = await extract_input_messages(span, Instrumentor.ANTHROPIC)

        tool = messages[2]
        assert isinstance(tool, ChatMessageTool)
        assert tool.tool_call_id == "toolu_1"
        assert tool.content == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response_key,value",
        [
            pytest.param("response", ["red", "blue"], id="strings"),
            pytest.param("response", [{"type": "fruit", "name": "fig"}], id="rows"),
            pytest.param(
                "response", [{"type": "text", "content": "red"}, "blue"], id="mixed"
            ),
            pytest.param("result", ["red", "blue"], id="pydantic-ai-strings"),
            pytest.param(
                "result",
                [{"type": "text", "content": "red"}],
                id="pydantic-ai-rows-like-parts",
            ),
            pytest.param("result", [], id="pydantic-ai-empty"),
        ],
    )
    async def test_extract_anthropic_ordinary_list_result(
        self, response_key: str, value: list[Any]
    ) -> None:
        """A list that isn't message parts stays one value (Pydantic AI on Claude)."""
        span = _tool_round_trip_span("anthropic", value, response_key)
        messages = await extract_input_messages(span, Instrumentor.ANTHROPIC)

        tool = messages[2]
        assert isinstance(tool, ChatMessageTool)
        assert tool.content == str(value)

    @pytest.mark.asyncio
    async def test_empty_span_returns_empty_list(self) -> None:
        """Empty span attributes returns empty message list."""
        span: dict[str, Any] = {"attributes": {}, "otel_events": []}
        messages = await extract_input_messages(span, Instrumentor.OPENAI)

        assert messages == []


class TestExtractOutput:
    """Tests for extract_output function."""

    @pytest.mark.asyncio
    async def test_extract_output_from_events(self) -> None:
        """Extract output from span events."""
        span = create_openai_llm_span(output_content="Hello! I can help.")
        output = await extract_output(span, Instrumentor.OPENAI)

        assert output.model == "gpt-4o-mini"
        # Check that output has content
        if output.choices:
            assert output.choices[0].message.content is not None

    @pytest.mark.asyncio
    async def test_extract_output_with_usage(self) -> None:
        """Extract output includes usage information."""
        span = create_openai_llm_span(input_tokens=100, output_tokens=50)
        output = await extract_output(span, Instrumentor.OPENAI)

        assert output.usage is not None
        assert output.usage.input_tokens == 100
        assert output.usage.output_tokens == 50


class TestExtractUsage:
    """Tests for extract_usage function."""

    def test_extract_usage_from_attributes(self) -> None:
        """Extract usage from gen_ai.usage attributes."""
        span = {
            "attributes": {
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.output_tokens": 50,
            }
        }
        usage = extract_usage(span)

        assert usage is not None
        assert usage.input_tokens == 100
        assert usage.output_tokens == 50
        assert usage.total_tokens == 150

    def test_extract_usage_missing_returns_none(self) -> None:
        """Return None when no usage attributes."""
        span: dict[str, Any] = {"attributes": {}}
        usage = extract_usage(span)

        assert usage is None

    def test_extract_usage_partial(self) -> None:
        """Extract usage with only input or output tokens."""
        span = {"attributes": {"gen_ai.usage.input_tokens": 100}}
        usage = extract_usage(span)

        assert usage is not None
        assert usage.input_tokens == 100
        assert usage.output_tokens == 0


class TestExtractTools:
    """Tests for extract_tools function."""

    def test_extract_tools_from_definitions(self) -> None:
        """Extract tools from gen_ai.tool.definitions."""
        import json

        tools = create_openai_tools()
        span = {"attributes": {"gen_ai.tool.definitions": json.dumps(tools)}}

        extracted = extract_tools(span)

        assert len(extracted) == 2
        assert extracted[0].name == "get_weather"
        assert extracted[1].name == "get_time"

    def test_extract_tools_empty(self) -> None:
        """Empty attributes returns empty tool list."""
        span: dict[str, Any] = {"attributes": {}}
        extracted = extract_tools(span)

        assert extracted == []


class TestSumTokens:
    """Tests for sum_tokens function."""

    def test_sum_tokens_single_span(self) -> None:
        """Sum tokens from single span."""
        span = create_openai_llm_span(input_tokens=100, output_tokens=50)
        total = sum_tokens([span])

        assert total == 150

    def test_sum_tokens_multiple_spans(self) -> None:
        """Sum tokens across multiple spans."""
        span1 = create_openai_llm_span(input_tokens=100, output_tokens=50)
        span2 = create_anthropic_llm_span(input_tokens=200, output_tokens=100)

        total = sum_tokens([span1, span2])

        assert total == 450

    def test_sum_tokens_missing_attributes(self) -> None:
        """Handle spans without token attributes."""
        span: dict[str, Any] = {"attributes": {}}
        total = sum_tokens([span])

        assert total == 0


class TestSumLatency:
    """Tests for sum_latency function."""

    def test_sum_latency_single_span(self) -> None:
        """Sum latency from single span."""
        span = {"duration": 1.5}
        total = sum_latency([span])

        assert total == 1.5

    def test_sum_latency_multiple_spans(self) -> None:
        """Sum latency across multiple spans."""
        span1 = {"duration": 1.0}
        span2 = {"duration": 2.0}

        total = sum_latency([span1, span2])

        assert total == 3.0

    def test_sum_latency_missing_duration(self) -> None:
        """Handle spans without duration."""
        span: dict[str, Any] = {}
        total = sum_latency([span])

        assert total == 0.0
