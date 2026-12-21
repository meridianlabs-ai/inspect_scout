"""Tests for Google and OpenAI observe provider conversion via inspect_ai helpers."""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any

import httpx2
import openai
import pytest
from google import genai
from google.genai import types as genai_types
from inspect_ai.event import ModelEvent
from inspect_ai.model import StopCategory, StopDetails
from inspect_ai.tool import ToolFunction
from inspect_scout._observe.providers.google import GoogleProvider
from inspect_scout._observe.providers.openai import (
    OpenAIChatStreamAccumulator,
    OpenAIProvider,
)
from openai.types.responses import Response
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

    # Restore all four SDK methods that GoogleProvider.install() wraps.
    for attr in (
        "Models.generate_content",
        "AsyncModels.generate_content",
        "Models.generate_content_stream",
        "AsyncModels.generate_content_stream",
    ):
        cls_name, method_name = attr.split(".")
        cls = getattr(genai.models, cls_name)
        monkeypatch.setattr(cls, method_name, getattr(cls, method_name))

    monkeypatch.setattr(
        "google.genai.models.Models.generate_content", fake_generate_content
    )
    provider = GoogleProvider()
    provider.install(captures.append)

    client = genai.Client(api_key="test")
    sdk_config = genai_types.GenerateContentConfig(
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
    assert [t.name for t in event.tools] == ["get_weather", "computer"]
    assert event.tools[0].parameters.properties["city"].type == "string"
    assert event.tool_choice == ToolFunction(name="get_weather")
    assert event.config.temperature == 0.7
    assert event.config.top_p == 0.9
    assert event.config.reasoning_tokens == 2048
    assert event.config.response_schema is not None
    props = event.config.response_schema.json_schema.properties
    assert props is not None and props["name"].type == "string"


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
    ],
    ids=[
        "sdk_single_function_any",
        "camel_single_function_any",
        "snake_single_function_any",
        "sdk_multi_function_any",
        "sdk_none",
    ],
)
async def test_google_build_event_tool_choice(
    tool_config: Any, expected_choice: Any
) -> None:
    event = await _build_google_event({"config": {"tool_config": tool_config}})
    assert event.tool_choice == expected_choice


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
            "completed",
            "stop",
            None,
        ),
    ],
    ids=["in_progress_gets_refusal", "completed_keeps_stop"],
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
