"""Tests for Google and OpenAI observe provider conversion via inspect_ai helpers."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable
from typing import Any, NamedTuple

import httpx
import httpx2
import openai
import pytest
from google import genai
from google.genai import types as genai_types
from inspect_ai.event import ModelEvent
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ContentDocument,
    ContentText,
    StopCategory,
    StopDetails,
)
from inspect_ai.tool import ToolFunction
from inspect_scout._observe.providers.google import GoogleProvider
from inspect_scout._observe.providers.openai import (
    OpenAIChatStreamAccumulator,
    OpenAIProvider,
)
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
)
from pydantic import BaseModel


class _CitySchema(BaseModel):
    name: str


def _google_response(text: str = "ok") -> genai_types.GenerateContentResponse:
    return genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                index=0,
                content=genai_types.Content(
                    role="model", parts=[genai_types.Part(text=text)]
                ),
            )
        ]
    )


async def _build_google_event(request_extra: dict[str, Any]) -> ModelEvent:
    event = await GoogleProvider().build_event(
        {
            "request": {
                "model": "gemini-test",
                "contents": [],
                **request_extra,
            },
            "response": _google_response(),
        }
    )
    assert isinstance(event, ModelEvent)
    return event


def _restore_google_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo, after the test, what GoogleProvider.install() wraps."""
    for attr in (
        "Models.generate_content",
        "AsyncModels.generate_content",
        "Models.generate_content_stream",
        "AsyncModels.generate_content_stream",
    ):
        cls_name, method_name = attr.split(".")
        cls = getattr(genai.models, cls_name)
        monkeypatch.setattr(cls, method_name, getattr(cls, method_name))


# --------------------------------------------------------------------------- #
# Google: real SDK capture shape (`config=...`), tools, tool_choice, gen config
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_google_installed_wrapper_extracts_sdk_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real google-genai calls pass tools, tool_config, and settings under `config`."""
    captures: list[dict[str, Any]] = []
    fake_response = _google_response("sunny")

    def fake_generate_content(self: Any, *args: Any, **kwargs: Any) -> Any:
        return fake_response

    _restore_google_methods(monkeypatch)
    monkeypatch.setattr(
        "google.genai.models.Models.generate_content", fake_generate_content
    )
    provider = GoogleProvider()
    provider.install(captures.append)

    client = genai.Client(api_key="test")
    sdk_config = genai_types.GenerateContentConfig(
        system_instruction="be terse",
        tools=[
            genai_types.Tool(
                function_declarations=[
                    genai_types.FunctionDeclaration(
                        name="get_weather",
                        description="Get weather",
                        parameters=genai_types.Schema(
                            type=genai_types.Type.OBJECT,
                            properties={
                                "city": genai_types.Schema(type=genai_types.Type.STRING)
                            },
                        ),
                    )
                ]
            ),
            genai_types.Tool(computer_use=genai_types.ComputerUse()),
        ],
        tool_config=genai_types.ToolConfig(
            function_calling_config=genai_types.FunctionCallingConfig(
                mode=genai_types.FunctionCallingConfigMode.ANY,
                allowed_function_names=["get_weather"],
            )
        ),
        temperature=0.7,
        top_p=0.9,
        thinking_config=genai_types.ThinkingConfig(thinking_budget=2048),
        response_schema=_CitySchema,
    )
    client.models.generate_content(
        model="gemini-test", contents="weather in paris", config=sdk_config
    )

    assert len(captures) == 1
    event = await provider.build_event(captures[0])
    assert isinstance(event, ModelEvent)
    assert event.input
    assert isinstance(event.input[0], ChatMessageSystem)
    assert event.input[0].text == "be terse"
    assert [t.name for t in event.tools] == ["get_weather", "computer"]
    assert event.tools[0].parameters.properties["city"].type == "string"
    assert event.tool_choice == ToolFunction(name="get_weather")
    assert event.config.temperature == 0.7
    assert event.config.top_p == 0.9
    assert event.config.reasoning_tokens == 2048
    assert event.config.response_schema is not None
    props = event.config.response_schema.json_schema.properties
    assert props is not None and props["name"].type == "string"


# --------------------------------------------------------------------------- #
# Google: `contents` (keyword-only in the SDK) becomes the event input
# --------------------------------------------------------------------------- #


class _InstalledGoogleProvider(NamedTuple):
    provider: GoogleProvider
    captures: list[dict[str, Any]]
    client: genai.Client


def _install_google_provider(
    monkeypatch: pytest.MonkeyPatch,
    during_request: Callable[[], None] = lambda: None,
) -> _InstalledGoogleProvider:
    """Install the provider over the real SDK methods, with HTTP mocked."""
    _restore_google_methods(monkeypatch)
    provider = GoogleProvider()
    captures: list[dict[str, Any]] = []
    provider.install(captures.append)

    body = _google_response().model_dump(mode="json", by_alias=True, exclude_none=True)

    def respond(request: httpx.Request) -> httpx.Response:
        during_request()
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(body)}\r\n\r\n",
            )
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(respond)
    client = genai.Client(
        api_key="test",
        http_options=genai_types.HttpOptions(
            client_args={"transport": transport},
            async_client_args={"transport": transport},
        ),
    )
    return _InstalledGoogleProvider(provider, captures, client)


async def _google_events(installed: _InstalledGoogleProvider) -> list[ModelEvent]:
    """Build an event from each captured call."""
    events: list[ModelEvent] = []
    for data in installed.captures:
        event = await installed.provider.build_event(data)
        assert isinstance(event, ModelEvent)
        assert event.output.completion == "ok"
        events.append(event)
    return events


async def _google_inputs(
    installed: _InstalledGoogleProvider,
) -> list[list[tuple[str, str]]]:
    """Return each captured call's input as (role, text) pairs."""
    events = await _google_events(installed)
    return [[(m.role, m.text) for m in event.input] for event in events]


async def _call_google(client: genai.Client, method: str, contents: Any) -> None:
    model = "gemini-test"
    if method == "sync":
        client.models.generate_content(model=model, contents=contents)
    elif method == "async":
        await client.aio.models.generate_content(model=model, contents=contents)
    elif method == "sync_stream":
        list(client.models.generate_content_stream(model=model, contents=contents))
    else:
        stream = await client.aio.models.generate_content_stream(
            model=model, contents=contents
        )
        async for _ in stream:
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["sync", "async", "sync_stream", "async_stream"])
@pytest.mark.parametrize(
    "contents",
    [
        "weather in paris",
        ["weather in paris"],
        [
            genai_types.Content(
                role="user", parts=[genai_types.Part(text="weather in paris")]
            )
        ],
    ],
    ids=["str", "list", "content"],
)
async def test_google_installed_wrapper_captures_contents(
    monkeypatch: pytest.MonkeyPatch, method: str, contents: Any
) -> None:
    sent = list(contents) if isinstance(contents, list) else contents

    def append_to_sent() -> None:
        # Events are built later, so this must not show up in the recorded input.
        if isinstance(sent, list):
            sent.append("added during the call")

    installed = _install_google_provider(monkeypatch, append_to_sent)

    await _call_google(installed.client, method, sent)

    assert await _google_inputs(installed) == [[("user", "weather in paris")]]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["first", ["first"]], ids=["str", "list"])
async def test_google_installed_wrapper_captures_chat_history(
    monkeypatch: pytest.MonkeyPatch, message: str | list[str]
) -> None:
    installed = _install_google_provider(monkeypatch)
    chat = installed.client.chats.create(model="gemini-test")

    chat.send_message(message)
    chat.send_message("second")

    assert await _google_inputs(installed) == [
        [("user", "first")],
        [("user", "first"), ("assistant", "ok"), ("user", "second")],
    ]


_GOOGLE_CALL_PART = genai_types.Part(
    function_call=genai_types.FunctionCall(name="get_weather", args={})
)
_GOOGLE_RESULT_PART = genai_types.Part(
    function_response=genai_types.FunctionResponse(
        name="get_weather", response={"sky": "clear"}
    )
)
_GOOGLE_TOOL_TURNS = [
    ("user", "weather?"),
    ("assistant", ""),
    ("tool", '{"sky": "clear"}'),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        (genai_types.Part(text="hi"), [("user", "hi")]),
        ({"role": "user", "parts": [{"text": "hi"}]}, [("user", "hi")]),
        ({"parts": [{"text": "hi"}]}, [("user", "hi")]),
        (genai_types.Content(parts=[genai_types.Part(text="hi")]), [("user", "hi")]),
        ({"text": "hi"}, [("user", "hi")]),
        (["one", "two"], [("user", "one\ntwo")]),
        ([["one"], "two"], [("user", "one"), ("user", "two")]),
        (["a", genai_types.UserContent("b")], [("user", "a"), ("user", "b")]),
        (["a", ["b"]], [("user", "a"), ("user", "b")]),
        (["weather?", _GOOGLE_CALL_PART, _GOOGLE_RESULT_PART], _GOOGLE_TOOL_TURNS),
        (
            [
                genai_types.UserContent("weather?"),
                genai_types.Content(parts=[_GOOGLE_CALL_PART]),
                genai_types.Content(parts=[_GOOGLE_RESULT_PART]),
            ],
            _GOOGLE_TOOL_TURNS,
        ),
        (
            [
                genai_types.UserContent("weather?"),
                genai_types.ModelContent([_GOOGLE_CALL_PART]),
                genai_types.Content(role="user", parts=[_GOOGLE_RESULT_PART]),
            ],
            _GOOGLE_TOOL_TURNS,
        ),
    ],
    ids=[
        "part",
        "dict",
        "dict_without_role",
        "content_without_role",
        "part_dict",
        "strings",
        "nested_list",
        "part_then_content",
        "part_then_list",
        "loose_tool_parts",
        "tool_turns_without_role",
        "tool_turns",
    ],
)
async def test_google_installed_wrapper_contents_shapes(
    monkeypatch: pytest.MonkeyPatch,
    contents: Any,
    expected: list[tuple[str, str]],
) -> None:
    installed = _install_google_provider(monkeypatch)

    await _call_google(installed.client, "sync", contents)

    [event] = await _google_events(installed)
    assert [(m.role, m.text) for m in event.input] == expected
    assert [
        call.function
        for m in event.input
        if isinstance(m, ChatMessageAssistant)
        for call in m.tool_calls or []
    ] == ["get_weather" for role, _ in expected if role == "assistant"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "tool", "function"])
async def test_google_installed_wrapper_captures_parallel_tool_results(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    installed = _install_google_provider(monkeypatch)
    results = [
        genai_types.Part(
            function_response=genai_types.FunctionResponse(
                name="get_weather", response={"sky": sky}
            )
        )
        for sky in ("sun", "rain")
    ]
    contents = [
        genai_types.UserContent("weather?"),
        genai_types.ModelContent([_GOOGLE_CALL_PART, _GOOGLE_CALL_PART]),
        genai_types.Content(role=role, parts=results),
    ]

    await _call_google(installed.client, "sync", contents)

    [inputs] = await _google_inputs(installed)
    assert inputs[2:] == [("tool", '{"sky": "sun"}'), ("tool", '{"sky": "rain"}')]


@pytest.mark.asyncio
async def test_google_installed_wrapper_captures_image_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = _install_google_provider(monkeypatch)
    image = genai_types.Part.from_bytes(data=b"x", mime_type="image/png")

    await _call_google(installed.client, "sync", [image, "what is this?"])

    [event] = await _google_events(installed)
    [message] = event.input
    assert isinstance(message.content, list)
    assert [c.type for c in message.content] == ["image", "text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["loose", "nested_list"])
async def test_google_installed_wrapper_captures_file_dict(
    monkeypatch: pytest.MonkeyPatch, nested: bool
) -> None:
    installed = _install_google_provider(monkeypatch)
    uri = "https://generativelanguage.googleapis.com/v1beta/files/example"
    contents: list[Any] = [
        "Summarize this",
        {"uri": uri, "mime_type": "application/pdf"},
    ]

    await _call_google(installed.client, "sync", [contents] if nested else contents)

    [event] = await _google_events(installed)
    [message] = event.input
    assert isinstance(message.content, list)
    text, document = message.content
    assert isinstance(text, ContentText)
    assert text.text == "Summarize this"
    assert isinstance(document, ContentDocument)
    assert document.document == uri


@pytest.mark.asyncio
async def test_google_installed_wrapper_captures_pil_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    installed = _install_google_provider(monkeypatch)

    await _call_google(
        installed.client, "sync", ["what is this?", pil_image.new("RGB", (2, 2))]
    )

    [event] = await _google_events(installed)
    [message] = event.input
    assert isinstance(message.content, list)
    assert [c.type for c in message.content] == ["text", "image"]


@pytest.mark.asyncio
async def test_google_build_event_keeps_event_when_contents_cannot_be_converted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        event = await _build_google_event(
            {
                "contents": genai_types.Content(
                    role="system", parts=[genai_types.Part(text="hi")]
                ),
                "config": {"system_instruction": "be terse"},
            }
        )

    assert [(m.role, m.text) for m in event.input] == [("system", "be terse")]
    assert event.output.completion == "ok"
    assert "Failed to extract Google contents" in caplog.text


def test_google_provider_import_does_not_require_google_genai() -> None:
    """Importing GoogleProvider without google-genai preserves the install() hint."""
    script = """
import sys
class _BlockGoogleGenai:
    def find_spec(self, fullname, path, target=None):
        if fullname == "google.genai" or fullname.startswith("google.genai."):
            raise ModuleNotFoundError("No module named 'google.genai'")
        return None
sys.meta_path.insert(0, _BlockGoogleGenai())
from inspect_scout._observe.providers.google import GoogleProvider
try:
    GoogleProvider().install(lambda _: None)
except ImportError as e:
    assert "pip install google-genai" in str(e), str(e)
else:
    raise AssertionError("Expected ImportError")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("google_tools", "expected_names", "expected_param_type"),
    [
        (
            [
                genai_types.Tool(
                    function_declarations=[
                        genai_types.FunctionDeclaration(
                            name="get_weather",
                            description="Get weather",
                            parameters=genai_types.Schema(
                                type=genai_types.Type.OBJECT,
                                properties={
                                    "city": genai_types.Schema(
                                        type=genai_types.Type.STRING
                                    )
                                },
                            ),
                        )
                    ]
                )
            ],
            ["get_weather"],
            "string",
        ),
        (
            [
                {
                    "function_declarations": [
                        genai_types.FunctionDeclaration(
                            name="search",
                            description="Search web",
                            parameters=genai_types.Schema(
                                type=genai_types.Type.OBJECT,
                                properties={
                                    "q": genai_types.Schema(
                                        type=genai_types.Type.STRING
                                    )
                                },
                            ),
                        )
                    ]
                }
            ],
            ["search"],
            "string",
        ),
        (
            [genai_types.Tool(computer_use=genai_types.ComputerUse())],
            ["computer"],
            None,
        ),
        (
            [{"computerUse": {}}],
            ["computer"],
            None,
        ),
        (
            [{"computer_use": {}}],
            ["computer"],
            None,
        ),
        (
            [genai_types.Tool(google_search=genai_types.GoogleSearch())],
            ["web_search"],
            None,
        ),
        (
            [{"google_search": {}}],
            ["web_search"],
            None,
        ),
        (
            [genai_types.Tool(code_execution=genai_types.ToolCodeExecution())],
            ["code_execution"],
            None,
        ),
        (
            [
                {
                    "function_declarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {"city": {"type": "STRING"}},
                            },
                        }
                    ]
                }
            ],
            ["get_weather"],
            "string",
        ),
        (
            [
                {
                    "function_declarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": genai_types.Schema(
                                type=genai_types.Type.OBJECT,
                                properties={
                                    "city": genai_types.Schema(
                                        type=genai_types.Type.STRING
                                    )
                                },
                            ),
                        }
                    ]
                }
            ],
            ["get_weather"],
            "string",
        ),
        (
            [
                {
                    "functionDeclarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": None,
                            "parametersJsonSchema": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                            },
                        }
                    ]
                }
            ],
            ["get_weather"],
            "string",
        ),
        (
            [
                {
                    "function_declarations": [
                        {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {"city": {"type": "STRING"}},
                                "required": None,
                            },
                        }
                    ]
                }
            ],
            ["get_weather"],
            "string",
        ),
    ],
    ids=[
        "sdk_enum_function_declaration",
        "dict_with_sdk_function_declaration",
        "sdk_computer_use",
        "camel_computer_use",
        "snake_computer_use",
        "sdk_google_search",
        "snake_google_search",
        "sdk_code_execution",
        "dict_uppercase_param_schema",
        "dict_nested_sdk_schema",
        "dict_null_parameters_with_json_schema",
        "dict_null_required_in_parameters",
    ],
)
async def test_google_build_event_tools(
    google_tools: list[Any],
    expected_names: list[str],
    expected_param_type: str | None,
) -> None:
    event = await _build_google_event({"config": {"tools": google_tools}})
    assert [t.name for t in event.tools] == expected_names
    if expected_param_type is not None:
        assert event.tools[0].parameters.type == "object"
        prop_name = next(iter(event.tools[0].parameters.properties))
        assert (
            event.tools[0].parameters.properties[prop_name].type == expected_param_type
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_config", "expected_choice"),
    [
        (
            genai_types.ToolConfig(
                function_calling_config=genai_types.FunctionCallingConfig(
                    mode=genai_types.FunctionCallingConfigMode.ANY,
                    allowed_function_names=["search"],
                )
            ),
            ToolFunction(name="search"),
        ),
        (
            {
                "functionCallingConfig": {
                    "mode": "ANY",
                    "allowedFunctionNames": ["search"],
                }
            },
            ToolFunction(name="search"),
        ),
        (
            {
                "function_calling_config": {
                    "mode": "ANY",
                    "allowed_function_names": ["search"],
                }
            },
            ToolFunction(name="search"),
        ),
        (
            genai_types.ToolConfig(
                function_calling_config=genai_types.FunctionCallingConfig(
                    mode=genai_types.FunctionCallingConfigMode.ANY,
                    allowed_function_names=["search", "browse"],
                )
            ),
            "any",
        ),
        (
            genai_types.ToolConfig(
                function_calling_config=genai_types.FunctionCallingConfig(
                    mode=genai_types.FunctionCallingConfigMode.NONE,
                )
            ),
            "none",
        ),
        (
            {"function_calling_config": {"mode": "none"}},
            "none",
        ),
        (
            {
                "function_calling_config": {
                    "mode": "any",
                    "allowed_function_names": ["search", "browse"],
                }
            },
            "any",
        ),
    ],
    ids=[
        "sdk_single_function_any",
        "camel_single_function_any",
        "snake_single_function_any",
        "sdk_multi_function_any",
        "sdk_none",
        "dict_lowercase_mode_none",
        "dict_lowercase_mode_any",
    ],
)
async def test_google_build_event_tool_choice(
    tool_config: Any, expected_choice: Any
) -> None:
    event = await _build_google_event({"config": {"tool_config": tool_config}})
    assert event.tool_choice == expected_choice


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed_names", "expected_choice"),
    [
        (["search"], ToolFunction(name="search")),
        (["search", "search"], ToolFunction(name="search")),
        (["search", "browse"], "any"),
        ([], "any"),
    ],
    ids=["single", "deduped_single", "multiple", "empty"],
)
async def test_google_single_function_any_fallback_for_older_inspect_ai(
    monkeypatch: pytest.MonkeyPatch,
    allowed_names: list[str],
    expected_choice: Any,
) -> None:
    """Single-function ANY maps to ToolFunction even when inspect_ai returns 'any' (0.3.295)."""
    import inspect_ai.agent._bridge.google_api_impl as google_api_impl

    monkeypatch.setattr(
        google_api_impl,
        "tool_choice_from_google_tool_config",
        lambda _tool_config: "any",
    )
    tool_config = genai_types.ToolConfig(
        function_calling_config=genai_types.FunctionCallingConfig(
            mode=genai_types.FunctionCallingConfigMode.ANY,
            allowed_function_names=allowed_names,
        )
    )
    event = await _build_google_event({"config": {"tool_config": tool_config}})
    assert event.tool_choice == expected_choice


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_extra", "expected_system"),
    [
        (
            {
                "config": genai_types.GenerateContentConfig(
                    system_instruction="be terse"
                )
            },
            "be terse",
        ),
        (
            {
                "config": genai_types.GenerateContentConfig(
                    system_instruction=genai_types.Content(
                        parts=[
                            genai_types.Part(text="be terse"),
                            genai_types.Part(text="use json"),
                        ]
                    )
                )
            },
            "be terse use json",
        ),
        (
            {
                "config": genai_types.GenerateContentConfig(
                    system_instruction=genai_types.Part(text="single part")
                )
            },
            "single part",
        ),
        (
            {
                "config": genai_types.GenerateContentConfig(
                    system_instruction=["first", "second"]
                )
            },
            "first second",
        ),
        (
            {
                "config": genai_types.GenerateContentConfig(
                    system_instruction=[
                        genai_types.Part(text="p1"),
                        genai_types.Part(text="p2"),
                    ]
                )
            },
            "p1 p2",
        ),
        (
            {"config": {"systemInstruction": {"parts": [{"text": "from dict"}]}}},
            "from dict",
        ),
        (
            {"config": {"system_instruction": "snake dict"}},
            "snake dict",
        ),
        (
            {
                "system_instruction": genai_types.Content(
                    parts=[
                        genai_types.Part(text="top level"),
                        genai_types.Part(
                            inline_data=genai_types.Blob(
                                mime_type="text/plain", data=b"x"
                            )
                        ),
                    ]
                )
            },
            "top level",
        ),
    ],
    ids=[
        "config_str",
        "config_content",
        "config_part",
        "config_list_str",
        "config_list_part",
        "dict_camel",
        "dict_snake",
        "top_level_content_with_non_text_part",
    ],
)
async def test_google_build_event_system_instruction(
    request_extra: dict[str, Any], expected_system: str
) -> None:
    event = await _build_google_event(request_extra)
    assert len(event.input) == 1
    assert isinstance(event.input[0], ChatMessageSystem)
    assert event.input[0].text == expected_system


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gen_config", "expected_fields"),
    [
        (
            {"temperature": 0.7, "topP": 0.9},
            {"temperature": 0.7, "top_p": 0.9},
        ),
        (
            {"presencePenalty": 0.5, "frequencyPenalty": 0.2},
            {"presence_penalty": 0.5, "frequency_penalty": 0.2},
        ),
        (
            {"responseLogprobs": True, "logprobs": 5},
            {"logprobs": True, "top_logprobs": 5},
        ),
        (
            {"thinkingConfig": {"thinkingBudget": 4096}},
            {"reasoning_tokens": 4096},
        ),
        (
            genai_types.GenerateContentConfig(
                temperature=0.7,
                top_p=0.9,
                thinking_config=genai_types.ThinkingConfig(thinking_budget=2048),
            ),
            {"temperature": 0.7, "top_p": 0.9, "reasoning_tokens": 2048},
        ),
        (
            genai_types.GenerateContentConfig(
                temperature=0.3,
                max_output_tokens=100,
                response_schema=list[_CitySchema],
            ),
            {"temperature": 0.3, "max_tokens": 100, "response_schema_type": "array"},
        ),
        (
            {
                "temperature": 0.3,
                "thinking_config": genai_types.ThinkingConfig(thinking_budget=1024),
                "response_schema": _CitySchema,
                "response_json_schema": None,
            },
            {
                "temperature": 0.3,
                "reasoning_tokens": 1024,
                "response_schema_prop_type": ("name", "string"),
            },
        ),
        (
            {
                "responseJsonSchema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                }
            },
            {"response_schema_prop_type": ("answer", "string")},
        ),
        (
            {
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {"ok": {"type": "BOOLEAN"}},
                }
            },
            {"response_schema_prop_type": ("ok", "boolean")},
        ),
    ],
    ids=[
        "temperature_and_top_p",
        "penalties",
        "logprobs",
        "thinking_budget_dict",
        "sdk_generate_content_config",
        "sdk_python_list_response_schema",
        "dict_with_nested_sdk_thinking_and_null_alt_schema",
        "response_json_schema",
        "response_openapi_schema",
    ],
)
async def test_google_build_event_generation_config(
    gen_config: Any, expected_fields: dict[str, Any]
) -> None:
    event = await _build_google_event({"config": gen_config})
    for key, expected in expected_fields.items():
        if key == "response_schema_prop_type":
            prop_name, prop_type = expected
            assert event.config.response_schema is not None
            props = event.config.response_schema.json_schema.properties
            assert props is not None
            assert props[prop_name].type == prop_type
        elif key == "response_schema_type":
            assert event.config.response_schema is not None
            assert event.config.response_schema.json_schema.type == expected
        else:
            assert getattr(event.config, key) == expected


@pytest.mark.asyncio
async def test_google_build_event_preserves_other_settings_on_invalid_response_schema(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An invalid response_schema logs a warning without dropping temperature/max_tokens."""
    with caplog.at_level(logging.WARNING):
        event = await _build_google_event(
            {
                "config": {
                    "temperature": 0.3,
                    "max_output_tokens": 100,
                    "response_schema": object(),
                }
            }
        )
    assert event.config.temperature == 0.3
    assert event.config.max_tokens == 100
    assert event.config.response_schema is None
    assert len(caplog.records) == 1


@pytest.mark.asyncio
async def test_google_build_event_logs_warning_on_malformed_request_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        event = await _build_google_event(
            {
                "tools": [{"function_declarations": [None]}],
                "tool_config": "not-an-object",
                "generation_config": "not-an-object",
            }
        )
    assert event.tools == []
    assert event.tool_choice == "auto"
    assert len(caplog.records) == 3


@pytest.mark.asyncio
async def test_google_build_event_preserves_other_settings_on_bridge_policy_schema_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dict responseSchema that raises BridgePolicyError still preserves other settings."""
    with caplog.at_level(logging.WARNING):
        event = await _build_google_event(
            {
                "config": {
                    "temperature": 0.4,
                    "responseSchema": {"properties": "oops"},
                }
            }
        )
    assert event.config.temperature == 0.4
    assert event.config.response_schema is None
    assert len(caplog.records) == 1


# --------------------------------------------------------------------------- #
# OpenAI: refusal and limit error mapping via openai_handle_bad_request
# --------------------------------------------------------------------------- #


def _openai_api_error(
    *,
    code: str | None,
    error_type: str | None,
    message: str,
    body_message: str | None = None,
    bad_request: bool = False,
) -> openai.APIError:
    req = httpx2.Request("POST", "http://test")
    body: dict[str, Any] = {
        "type": error_type,
        "code": code,
        "message": body_message if body_message is not None else message,
    }
    if bad_request:
        err: openai.APIError = openai.BadRequestError(
            message=message,
            response=httpx2.Response(400, request=req),
            body=body,
        )
    else:
        err = openai.APIError(message, request=req, body=body)
    err.code = code
    err.type = error_type
    return err


def _openai_status_error(
    status: int,
    *,
    code: str | None,
    error_type: str | None,
    message: str,
) -> openai.APIStatusError:
    req = httpx2.Request("POST", "http://test")
    resp = httpx2.Response(status, request=req)
    body: dict[str, Any] = {"type": error_type, "code": code, "message": message}
    cls_map: dict[int, type[openai.APIStatusError]] = {
        400: openai.BadRequestError,
        403: openai.PermissionDeniedError,
        422: openai.UnprocessableEntityError,
    }
    err_cls = cls_map.get(status, openai.APIStatusError)
    err = err_cls(message=message, response=resp, body=body)
    err.code = code
    err.type = error_type
    return err


def _openai_permission_blocked_error() -> openai.PermissionDeniedError:
    req = httpx2.Request("POST", "http://test")
    err = openai.PermissionDeniedError(
        message="This IP address is blocked by your organization",
        response=httpx2.Response(403, request=req),
        body={
            "type": "invalid_request_error",
            "code": None,
            "message": "This IP address is blocked by your organization",
        },
    )
    err.type = "invalid_request_error"
    return err


def _partial_chat_response() -> dict[str, Any]:
    from openai.types.chat import ChatCompletionChunk
    from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta

    acc = OpenAIChatStreamAccumulator()
    acc.accumulate_chunk(
        ChatCompletionChunk(
            id="cmpl_test",
            object="chat.completion.chunk",
            created=0,
            model="gpt-5",
            choices=[
                Choice(index=0, delta=ChoiceDelta(role="assistant", content="partial"))
            ],
        )
    )
    return acc.get_response()


OPENAI_ERROR_CASES = [
    pytest.param(
        _openai_api_error(
            code="bio_policy",
            error_type="invalid_request_error",
            message="bio refusal",
            bad_request=True,
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="bio refusal"),
        "bio refusal",
        id="bio_policy_400",
    ),
    pytest.param(
        _openai_api_error(
            code="bio_policy",
            error_type="invalid_request_error",
            message="bio refusal",
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="bio refusal"),
        "bio refusal",
        id="bio_policy_stream",
    ),
    pytest.param(
        _openai_api_error(
            code="cyber_policy",
            error_type="invalid_request_error",
            message="cyber refusal",
        ),
        "content_filter",
        StopDetails(
            type="refusal",
            category="cyber",
            explanation="cyber refusal",
            categories=[StopCategory(category="cyber")],
        ),
        "cyber refusal",
        id="cyber_policy",
    ),
    pytest.param(
        _openai_api_error(
            code="400",
            error_type="content_filter",
            message="filtered by moonshot",
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="filtered by moonshot"),
        "filtered by moonshot",
        id="moonshot_content_filter_type",
    ),
    pytest.param(
        _openai_api_error(
            code=None,
            error_type="invalid_request_error",
            message="Request was blocked by safety",
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="Request was blocked by safety"),
        "Request was blocked by safety",
        id="invalid_request_blocked",
    ),
    pytest.param(
        _openai_api_error(
            code="content_policy_violation",
            error_type="invalid_request_error",
            message="sdk msg",
            body_message="body policy msg",
            bad_request=True,
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="body policy msg"),
        "body policy msg",
        id="content_policy_violation_prefers_body_message",
    ),
    pytest.param(
        _openai_api_error(
            code="context_length_exceeded",
            error_type="invalid_request_error",
            message="context too long",
            bad_request=True,
        ),
        "model_length",
        None,
        "context too long",
        id="context_length_exceeded",
    ),
    pytest.param(
        _openai_status_error(
            422,
            code="context_length_exceeded",
            error_type="invalid_request_error",
            message="context too long (422)",
        ),
        "model_length",
        None,
        "context too long (422)",
        id="unprocessable_422_context_length",
    ),
    pytest.param(
        _openai_status_error(
            422,
            code="content_filter",
            error_type="invalid_request_error",
            message="filtered (422)",
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="filtered (422)"),
        "filtered (422)",
        id="unprocessable_422_content_filter",
    ),
    pytest.param(
        _openai_status_error(
            403,
            code="content_policy_violation",
            error_type="invalid_request_error",
            message="policy violation (403)",
        ),
        "content_filter",
        StopDetails(type="refusal", explanation="policy violation (403)"),
        "policy violation (403)",
        id="permission_denied_403_policy_code",
    ),
    pytest.param(
        _openai_status_error(
            413,
            code="context_length_exceeded",
            error_type="invalid_request_error",
            message="payload too large (413)",
        ),
        "model_length",
        None,
        "payload too large (413)",
        id="payload_too_large_413_context_length",
    ),
    pytest.param(
        _openai_permission_blocked_error(),
        "unknown",
        None,
        "This IP address is blocked by your organization",
        id="permission_denied_403_not_refusal",
    ),
    pytest.param(
        openai.InternalServerError(
            message="Error code: 500 - internal error",
            response=httpx2.Response(
                500, request=httpx2.Request("POST", "http://test")
            ),
            body={"message": "server failure"},
        ),
        "unknown",
        None,
        "server failure",
        id="unrecognized_api_status_error",
    ),
    pytest.param(
        RuntimeError("unexpected stream error"),
        "unknown",
        None,
        "unexpected stream error",
        id="non_openai_exception",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_stop", "expected_details", "expected_text"),
    OPENAI_ERROR_CASES,
)
async def test_openai_build_event_empty_response_errors(
    error: Exception,
    expected_stop: str,
    expected_details: StopDetails | None,
    expected_text: str,
) -> None:
    event = await OpenAIProvider().build_event(
        {
            "request": {
                "model": "gpt-5",
                "messages": [{"role": "user", "content": "hi"}],
            },
            "response": None,
            "api": "completions",
            "error": error,
        }
    )
    assert isinstance(event, ModelEvent)
    assert event.error == repr(error)
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details
    assert choice.message.text == expected_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_stop", "expected_details", "_expected_text"),
    OPENAI_ERROR_CASES,
)
async def test_openai_build_event_midstream_partial_errors(
    error: Exception,
    expected_stop: str,
    expected_details: StopDetails | None,
    _expected_text: str,
) -> None:
    event = await OpenAIProvider().build_event(
        {
            "request": {
                "model": "gpt-5",
                "messages": [{"role": "user", "content": "hi"}],
            },
            "response": _partial_chat_response(),
            "api": "completions",
            "error": error,
        }
    )
    assert isinstance(event, ModelEvent)
    assert event.error == repr(error)
    choice = event.output.choices[0]
    assert choice.message.text == "partial"
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_stop", "expected_details"),
    [
        (
            "in_progress",
            "content_filter",
            StopDetails(type="refusal", explanation="bio refusal"),
        ),
        (
            None,
            "content_filter",
            StopDetails(type="refusal", explanation="bio refusal"),
        ),
        (
            "completed",
            "stop",
            None,
        ),
    ],
    ids=[
        "in_progress_gets_refusal",
        "none_status_gets_refusal",
        "completed_keeps_stop",
    ],
)
async def test_openai_responses_midstream_refusal_respects_status(
    status: Any,
    expected_stop: str,
    expected_details: StopDetails | None,
) -> None:
    snapshot = Response(
        id="resp_test",
        object="response",
        created_at=0,
        model="gpt-5",
        output=[],
        parallel_tool_calls=False,
        tool_choice="auto",
        tools=[],
        status=status,
    )
    error = _openai_api_error(
        code="bio_policy",
        error_type="invalid_request_error",
        message="bio refusal",
    )
    event = await OpenAIProvider().build_event(
        {
            "request": {"model": "gpt-5", "input": "hi"},
            "response": snapshot,
            "api": "responses",
            "error": error,
        }
    )
    assert isinstance(event, ModelEvent)
    assert event.error == repr(error)
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details


# --------------------------------------------------------------------------- #
# OpenAI Responses API: real SDK mocked-HTTP typed error events & failed bodies
# --------------------------------------------------------------------------- #


class _InstalledOpenAIProvider(NamedTuple):
    provider: OpenAIProvider
    captures: list[dict[str, Any]]


def _install_isolated_openai_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> _InstalledOpenAIProvider:
    import openai.resources.chat.completions as chat_mod
    import openai.resources.responses as resp_mod

    for cls, attr in (
        (chat_mod.Completions, "create"),
        (chat_mod.AsyncCompletions, "create"),
        (resp_mod.Responses, "create"),
        (resp_mod.AsyncResponses, "create"),
    ):
        monkeypatch.setattr(cls, attr, getattr(cls, attr))

    captures: list[dict[str, Any]] = []
    provider = OpenAIProvider()
    provider.install(captures.append)
    return _InstalledOpenAIProvider(provider=provider, captures=captures)


def _responses_payload(
    *,
    status: str = "in_progress",
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": "resp_mock",
        "object": "response",
        "created_at": 1700000000,
        "model": "gpt-5",
        "output": [],
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "status": status,
        "error": error,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "temperature": 1.0,
        "top_p": 1.0,
        "metadata": {},
    }


def _sse_payload(events: list[dict[str, Any]]) -> bytes:
    return "".join(
        f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n" for ev in events
    ).encode()


RESPONSES_TYPED_STREAM_CASES = [
    pytest.param(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "error",
                "sequence_number": 1,
                "code": "bio_policy",
                "message": "bio blocked",
                "param": None,
            },
        ],
        [ResponseCreatedEvent, ResponseErrorEvent],
        "bio_policy",
        "bio blocked",
        "content_filter",
        StopDetails(type="refusal", explanation="bio blocked"),
        id="error_event_after_created",
    ),
    pytest.param(
        [
            {
                "type": "error",
                "sequence_number": 0,
                "code": "cyber_policy",
                "message": "cyber blocked",
                "param": None,
            },
        ],
        [ResponseErrorEvent],
        "cyber_policy",
        "cyber blocked",
        "content_filter",
        StopDetails(
            type="refusal",
            category="cyber",
            explanation="cyber blocked",
            categories=[StopCategory(category="cyber")],
        ),
        id="error_event_before_created",
    ),
    pytest.param(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "response.failed",
                "sequence_number": 1,
                "response": _responses_payload(
                    status="failed",
                    error={"code": "invalid_prompt", "message": "prompt blocked"},
                ),
            },
        ],
        [ResponseCreatedEvent, ResponseFailedEvent],
        "invalid_prompt",
        "prompt blocked",
        "content_filter",
        StopDetails(type="refusal", explanation="prompt blocked"),
        id="failed_event_refusal",
    ),
    pytest.param(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "response.failed",
                "sequence_number": 1,
                "response": _responses_payload(
                    status="failed",
                    error={"code": "server_error", "message": "internal error"},
                ),
            },
        ],
        [ResponseCreatedEvent, ResponseFailedEvent],
        "server_error",
        "internal error",
        "unknown",
        None,
        id="failed_event_server_error",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "sse_events",
        "expected_types",
        "expected_code",
        "expected_msg",
        "expected_stop",
        "expected_details",
    ),
    RESPONSES_TYPED_STREAM_CASES,
)
async def test_openai_responses_sync_stream_typed_errors_over_mocked_http(
    monkeypatch: pytest.MonkeyPatch,
    sse_events: list[dict[str, Any]],
    expected_types: list[type[Any]],
    expected_code: str,
    expected_msg: str,
    expected_stop: str,
    expected_details: StopDetails | None,
) -> None:
    """Real OpenAI sync SDK stream yields typed error/failed events unchanged while observe maps them."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(sse_events)
    transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )
    )
    client = openai.OpenAI(
        api_key="test", http_client=httpx2.Client(transport=transport)
    )

    with client.responses.create(model="gpt-5", input="hi", stream=True) as stream:
        received = list(stream)

    assert [type(ev) for ev in received] == expected_types
    assert len(captures) == 1
    event = await provider.build_event(captures[0])
    assert isinstance(event, ModelEvent)
    assert event.error is not None
    assert expected_code in event.error
    assert expected_msg in event.error
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "sse_events",
        "expected_types",
        "expected_code",
        "expected_msg",
        "expected_stop",
        "expected_details",
    ),
    RESPONSES_TYPED_STREAM_CASES,
)
async def test_openai_responses_async_stream_typed_errors_over_mocked_http(
    monkeypatch: pytest.MonkeyPatch,
    sse_events: list[dict[str, Any]],
    expected_types: list[type[Any]],
    expected_code: str,
    expected_msg: str,
    expected_stop: str,
    expected_details: StopDetails | None,
) -> None:
    """Real OpenAI async SDK stream yields typed error/failed events unchanged while observe maps them."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(sse_events)
    transport = httpx2.MockTransport(
        lambda _req: httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )
    )
    client = openai.AsyncOpenAI(
        api_key="test", http_client=httpx2.AsyncClient(transport=transport)
    )

    stream = await client.responses.create(model="gpt-5", input="hi", stream=True)
    async with stream as s:
        received = [ev async for ev in s]

    assert [type(ev) for ev in received] == expected_types
    assert len(captures) == 1
    event = await provider.build_event(captures[0])
    assert isinstance(event, ModelEvent)
    assert event.error is not None
    assert expected_code in event.error
    assert expected_msg in event.error
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details


RESPONSES_NON_STREAM_FAILED_CASES = [
    pytest.param(
        "bio_policy",
        "bio blocked",
        "content_filter",
        StopDetails(type="refusal", explanation="bio blocked"),
        id="bio_policy",
    ),
    pytest.param(
        "context_length_exceeded",
        "context too long",
        "model_length",
        None,
        id="context_length_exceeded",
    ),
    pytest.param(
        "server_error",
        "internal error",
        "unknown",
        None,
        id="server_error",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "error_msg", "expected_stop", "expected_details"),
    RESPONSES_NON_STREAM_FAILED_CASES,
)
async def test_openai_responses_non_stream_failed_over_mocked_http(
    monkeypatch: pytest.MonkeyPatch,
    error_code: str,
    error_msg: str,
    expected_stop: str,
    expected_details: StopDetails | None,
) -> None:
    """Real OpenAI sync and async SDK non-streaming failed Responses stay untouched for callers while observe maps them."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    payload = _responses_payload(
        status="failed", error={"code": error_code, "message": error_msg}
    )

    sync_client = openai.OpenAI(
        api_key="test",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
    )
    sync_resp = sync_client.responses.create(model="gpt-5", input="hi")
    assert isinstance(sync_resp, Response)
    assert sync_resp.status == "failed"
    assert sync_resp.error is not None
    assert sync_resp.error.code == error_code

    async_client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
    )
    async_resp = await async_client.responses.create(model="gpt-5", input="hi")
    assert isinstance(async_resp, Response)
    assert async_resp.status == "failed"
    assert async_resp.error is not None
    assert async_resp.error.code == error_code

    assert len(captures) == 2
    for captured in captures:
        event = await provider.build_event(captured)
        assert isinstance(event, ModelEvent)
        assert event.error is not None
        assert error_code in event.error
        assert error_msg in event.error
        choice = event.output.choices[0]
        assert choice.stop_reason == expected_stop
        assert choice.stop_details == expected_details


@pytest.mark.asyncio
async def test_openai_responses_stream_next_and_anext_inside_context_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed Responses streams support next()/anext() and still emit once."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "error",
                "sequence_number": 1,
                "code": "bio_policy",
                "message": "bio blocked",
                "param": None,
            },
        ]
    )

    sync_client = openai.OpenAI(
        api_key="test",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    with sync_client.responses.create(model="gpt-5", input="hi", stream=True) as stream:
        first_sync = next(stream)
        rest_sync = list(stream)

    assert isinstance(first_sync, ResponseCreatedEvent)
    assert [type(ev) for ev in rest_sync] == [ResponseErrorEvent]

    async_client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    async_stream = await async_client.responses.create(
        model="gpt-5", input="hi", stream=True
    )
    async with async_stream as s:
        first_async = await anext(s)
        rest_async = [ev async for ev in s]

    assert isinstance(first_async, ResponseCreatedEvent)
    assert [type(ev) for ev in rest_async] == [ResponseErrorEvent]

    assert len(captures) == 2
    for captured in captures:
        event = await provider.build_event(captured)
        assert isinstance(event, ModelEvent)
        assert event.error is not None
        assert "bio_policy" in event.error
        assert event.output.choices[0].stop_reason == "content_filter"
        assert event.output.choices[0].stop_details == StopDetails(
            type="refusal", explanation="bio blocked"
        )


@pytest.mark.asyncio
async def test_openai_responses_async_stream_early_break_emits_on_aexit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaking out of async for on an error event flushes capture on __aexit__ once."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "error",
                "sequence_number": 1,
                "code": "bio_policy",
                "message": "bio blocked",
                "param": None,
            },
            {
                "type": "response.failed",
                "sequence_number": 2,
                "response": _responses_payload(
                    status="failed",
                    error={"code": "bio_policy", "message": "bio blocked"},
                ),
            },
        ]
    )
    client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    stream = await client.responses.create(model="gpt-5", input="hi", stream=True)
    received: list[Any] = []
    async with stream as s:
        async for ev in s:
            received.append(ev)
            if isinstance(ev, ResponseErrorEvent):
                break

    assert [type(ev) for ev in received] == [ResponseCreatedEvent, ResponseErrorEvent]
    # Capture must be flushed synchronously on __aexit__, before GC closes the generator.
    assert len(captures) == 1
    event = await provider.build_event(captures[0])
    assert isinstance(event, ModelEvent)
    assert event.error is not None
    assert "bio_policy" in event.error
    assert event.output.choices[0].stop_reason == "content_filter"
    assert event.output.choices[0].stop_details == StopDetails(
        type="refusal", explanation="bio blocked"
    )


RESPONSES_PAUSE_RESUME_CASES = [
    pytest.param(
        {
            "type": "response.completed",
            "sequence_number": 1,
            "response": {
                **_responses_payload(status="completed"),
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "done",
                                "annotations": [],
                            }
                        ],
                    }
                ],
            },
        },
        ResponseCompletedEvent,
        "completed",
        None,
        "stop",
        None,
        "done",
        id="completed",
    ),
    pytest.param(
        {
            "type": "error",
            "sequence_number": 1,
            "code": "bio_policy",
            "message": "bio blocked",
            "param": None,
        },
        ResponseErrorEvent,
        "in_progress",
        "bio_policy",
        "content_filter",
        StopDetails(type="refusal", explanation="bio blocked"),
        "",
        id="error_event_refusal",
    ),
    pytest.param(
        {
            "type": "response.failed",
            "sequence_number": 1,
            "response": _responses_payload(
                status="failed",
                error={"code": "invalid_prompt", "message": "prompt blocked"},
            ),
        },
        ResponseFailedEvent,
        "failed",
        "invalid_prompt",
        "content_filter",
        StopDetails(type="refusal", explanation="prompt blocked"),
        "",
        id="failed_event_refusal",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_context", [False, True], ids=["unmanaged", "managed"])
@pytest.mark.parametrize(
    (
        "terminal_event",
        "expected_terminal_type",
        "expected_status",
        "expected_error_substr",
        "expected_stop",
        "expected_details",
        "expected_text",
    ),
    RESPONSES_PAUSE_RESUME_CASES,
)
async def test_openai_responses_sync_pause_and_resume_captures_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    use_context: bool,
    terminal_event: dict[str, Any],
    expected_terminal_type: type[Any],
    expected_status: str,
    expected_error_substr: str | None,
    expected_stop: str,
    expected_details: StopDetails | None,
    expected_text: str,
) -> None:
    """Pausing a sync Responses stream after response.created and resuming still captures the terminal event."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            terminal_event,
        ]
    )
    client = openai.OpenAI(
        api_key="test",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )

    first: list[Any] = []
    if use_context:
        with client.responses.create(model="gpt-5", input="hi", stream=True) as stream:
            for ev in stream:
                first.append(ev)
                break
            rest = list(stream)
    else:
        stream = client.responses.create(model="gpt-5", input="hi", stream=True)
        for ev in stream:
            first.append(ev)
            break
        rest = list(stream)

    assert [type(ev) for ev in first] == [ResponseCreatedEvent]
    assert [type(ev) for ev in rest] == [expected_terminal_type]
    if use_context:
        assert len(captures) == 1
    else:
        assert len(captures) >= 1

    final_capture = captures[-1]
    assert final_capture["response"].status == expected_status
    event = await provider.build_event(final_capture)
    assert isinstance(event, ModelEvent)
    if expected_error_substr is None:
        assert event.error is None
    else:
        assert event.error is not None
        assert expected_error_substr in event.error
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details
    assert choice.message.text == expected_text


@pytest.mark.asyncio
@pytest.mark.parametrize("use_context", [False, True], ids=["unmanaged", "managed"])
@pytest.mark.parametrize(
    (
        "terminal_event",
        "expected_terminal_type",
        "expected_status",
        "expected_error_substr",
        "expected_stop",
        "expected_details",
        "expected_text",
    ),
    RESPONSES_PAUSE_RESUME_CASES,
)
async def test_openai_responses_async_pause_and_resume_captures_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    use_context: bool,
    terminal_event: dict[str, Any],
    expected_terminal_type: type[Any],
    expected_status: str,
    expected_error_substr: str | None,
    expected_stop: str,
    expected_details: StopDetails | None,
    expected_text: str,
) -> None:
    """Closing an async Responses iterator after response.created and draining still captures the terminal event."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            terminal_event,
        ]
    )
    client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )

    stream = await client.responses.create(model="gpt-5", input="hi", stream=True)
    if use_context:
        async with stream as s:
            it = aiter(s)
            first_ev = await anext(it)
            assert isinstance(it, AsyncGenerator)
            await it.aclose()
            rest = [ev async for ev in s]
    else:
        it = aiter(stream)
        first_ev = await anext(it)
        assert isinstance(it, AsyncGenerator)
        await it.aclose()
        rest = [ev async for ev in stream]

    assert isinstance(first_ev, ResponseCreatedEvent)
    assert [type(ev) for ev in rest] == [expected_terminal_type]
    if use_context:
        assert len(captures) == 1
    else:
        assert len(captures) >= 1

    final_capture = captures[-1]
    assert final_capture["response"].status == expected_status
    event = await provider.build_event(final_capture)
    assert isinstance(event, ModelEvent)
    if expected_error_substr is None:
        assert event.error is None
    else:
        assert event.error is not None
        assert expected_error_substr in event.error
    choice = event.output.choices[0]
    assert choice.stop_reason == expected_stop
    assert choice.stop_details == expected_details
    assert choice.message.text == expected_text


@pytest.mark.asyncio
async def test_openai_responses_explicit_close_after_next_and_anext_emits_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit close() after next()/anext() flushes the captured snapshot once."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "error",
                "sequence_number": 1,
                "code": "bio_policy",
                "message": "bio blocked",
                "param": None,
            },
        ]
    )

    sync_client = openai.OpenAI(
        api_key="test",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    sync_stream = sync_client.responses.create(model="gpt-5", input="hi", stream=True)
    assert isinstance(next(sync_stream), ResponseCreatedEvent)
    assert isinstance(next(sync_stream), ResponseErrorEvent)
    sync_stream.close()
    sync_stream.close()

    async_client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    async_stream = await async_client.responses.create(
        model="gpt-5", input="hi", stream=True
    )
    assert isinstance(await anext(async_stream), ResponseCreatedEvent)
    assert isinstance(await anext(async_stream), ResponseErrorEvent)
    await async_stream.close()
    await async_stream.close()

    async_stream_aclose = await async_client.responses.create(
        model="gpt-5", input="hi", stream=True
    )
    assert isinstance(await anext(async_stream_aclose), ResponseCreatedEvent)
    assert isinstance(await anext(async_stream_aclose), ResponseErrorEvent)
    await async_stream_aclose.aclose()
    await async_stream_aclose.aclose()

    assert len(captures) == 3
    for captured in captures:
        event = await provider.build_event(captured)
        assert isinstance(event, ModelEvent)
        assert event.error is not None
        assert "bio_policy" in event.error
        assert event.output.choices[0].stop_reason == "content_filter"
        assert event.output.choices[0].stop_details == StopDetails(
            type="refusal", explanation="bio blocked"
        )


@pytest.mark.asyncio
async def test_openai_responses_next_and_anext_exhaustion_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draining or failing via next()/anext() emits once with the terminal state."""
    provider, captures = _install_isolated_openai_provider(monkeypatch)
    body = _sse_payload(
        [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": _responses_payload(status="in_progress"),
            },
            {
                "type": "error",
                "sequence_number": 1,
                "code": "bio_policy",
                "message": "bio blocked",
                "param": None,
            },
        ]
    )

    sync_client = openai.OpenAI(
        api_key="test",
        http_client=httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    sync_stream = sync_client.responses.create(model="gpt-5", input="hi", stream=True)
    assert isinstance(next(sync_stream), ResponseCreatedEvent)
    assert isinstance(next(sync_stream), ResponseErrorEvent)
    with pytest.raises(StopIteration):
        next(sync_stream)

    async_client = openai.AsyncOpenAI(
        api_key="test",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _req: httpx2.Response(
                    200, headers={"content-type": "text/event-stream"}, content=body
                )
            )
        ),
    )
    async_stream = await async_client.responses.create(
        model="gpt-5", input="hi", stream=True
    )
    assert isinstance(await anext(async_stream), ResponseCreatedEvent)
    assert isinstance(await anext(async_stream), ResponseErrorEvent)
    with pytest.raises(StopAsyncIteration):
        await anext(async_stream)

    assert len(captures) == 2
    for captured in captures:
        event = await provider.build_event(captured)
        assert isinstance(event, ModelEvent)
        assert event.error is not None
        assert "bio_policy" in event.error
        assert event.output.choices[0].stop_reason == "content_filter"


@pytest.mark.asyncio
async def test_openai_responses_instructions_prepended_to_event_input() -> None:
    """OpenAI Responses `instructions` become a leading system message on success and error."""
    rule = "Reply only with the airport code."
    user = {"role": "user", "content": "Toronto Pearson"}
    response = Response.model_validate(
        {
            "id": "resp_1",
            "object": "response",
            "created_at": 1700000000,
            "model": "gpt-5",
            "instructions": rule,
            "status": "completed",
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "output": [
                {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "YYZ",
                            "annotations": [],
                        }
                    ],
                }
            ],
        }
    )

    provider = OpenAIProvider()

    for input_val in ([user], "Toronto Pearson"):
        event = await provider.build_event(
            {
                "api": "responses",
                "request": {"model": "gpt-5", "instructions": rule, "input": input_val},
                "response": response,
            }
        )
        assert isinstance(event, ModelEvent)
        assert [m.role for m in event.input] == ["system", "user"]
        assert isinstance(event.input[0], ChatMessageSystem)
        assert event.input[0].text == rule
        assert event.config.system_message == rule

    bad_req = openai.BadRequestError(
        message="Invalid request",
        response=httpx.Response(
            400,
            request=httpx.Request("POST", "https://api.openai.com/v1/responses"),
        ),
        body={"error": {"message": "Invalid request", "type": "invalid_request_error"}},
    )
    err_event = await provider.build_event(
        {
            "api": "responses",
            "request": {"model": "gpt-5", "instructions": rule, "input": [user]},
            "response": None,
            "error": bad_req,
        }
    )
    assert isinstance(err_event, ModelEvent)
    assert [m.role for m in err_event.input] == ["system", "user"]
    assert isinstance(err_event.input[0], ChatMessageSystem)
    assert err_event.input[0].text == rule
    assert err_event.config.system_message == rule
