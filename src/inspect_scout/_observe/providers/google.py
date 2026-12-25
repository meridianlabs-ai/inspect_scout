"""Google GenAI SDK provider for capturing LLM calls."""

import logging
from functools import cache
from typing import Any, AsyncIterator, Iterator

from inspect_ai.event import Event, ModelEvent
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_util import tool_to_tool_info
from pydantic import ConfigDict, PydanticUserError, TypeAdapter

from .provider import ObserveEmit

logger = logging.getLogger(__name__)

_GOOGLE_TOOL_KEY_ALIASES: dict[str, str] = {
    "google_search": "googleSearch",
    "google_search_retrieval": "googleSearchRetrieval",
    "computer_use": "computerUse",
}

_GOOGLE_SCHEMA_KEYS = (
    "responseSchema",
    "response_schema",
    "responseJsonSchema",
    "response_json_schema",
)

_GOOGLE_OPENAPI_TYPES = frozenset(
    {"STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT", "NULL"}
)


def _dump_google_object(obj: Any) -> Any:
    if isinstance(obj, type):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True, exclude_none=True)
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return obj


def _normalize_google_param_schema(obj: Any) -> Any:
    """Dump nested Google Schema objects, drop None fields, and lowercase OpenAPI types."""
    dumped = _dump_google_object(obj)
    if isinstance(dumped, dict):
        out: dict[str, Any] = {}
        for key, value in dumped.items():
            if value is None:
                continue
            if (
                key == "type"
                and isinstance(value, str)
                and value in _GOOGLE_OPENAPI_TYPES
            ):
                out[key] = value.lower()
            else:
                out[key] = _normalize_google_param_schema(value)
        return out
    if isinstance(dumped, list):
        return [_normalize_google_param_schema(item) for item in dumped]
    return dumped


def _normalize_google_func_decl(func_decl: dict[str, Any]) -> dict[str, Any]:
    out = dict(func_decl)
    if "parameters_json_schema" in out and "parametersJsonSchema" not in out:
        out["parametersJsonSchema"] = out.pop("parameters_json_schema")
    if out.get("parameters") is None:
        out.pop("parameters", None)
    else:
        out["parameters"] = _normalize_google_param_schema(out["parameters"])
    return out


def _normalize_google_tool_dict(tool: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in tool.items():
        if value is None:
            continue
        target_key = _GOOGLE_TOOL_KEY_ALIASES.get(key, key)
        if target_key == key or target_key not in normalized:
            normalized[target_key] = value
    for decl_key in ("functionDeclarations", "function_declarations"):
        decls = normalized.get(decl_key)
        if decls is not None:
            if not isinstance(decls, list):
                raise TypeError(
                    f"Google tool '{decl_key}' must be a list, got {type(decls).__name__}"
                )
            normalized_decls: list[dict[str, Any]] = []
            for d in decls:
                dumped = _dump_google_object(d)
                if not isinstance(dumped, dict):
                    raise TypeError(
                        "Google function declaration must be a dict, "
                        f"got {type(dumped).__name__}"
                    )
                normalized_decls.append(_normalize_google_func_decl(dumped))
            normalized[decl_key] = normalized_decls
    return normalized


def _snapshot_google_contents(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Copy the caller's `contents` list, as events are built when observe() exits."""
    contents = kwargs.get("contents")
    if isinstance(contents, list):
        return {**kwargs, "contents": list(contents)}
    return kwargs


@cache
def _google_contents_adapter() -> TypeAdapter[Any]:
    """Validator for every form that `contents` may take."""
    from google.genai.types import ContentListUnion

    # With Pillow installed, the type includes `PIL.Image.Image`.
    return TypeAdapter(
        ContentListUnion, config=ConfigDict(arbitrary_types_allowed=True)
    )


def _normalize_google_contents(contents: Any) -> list[Any]:
    """Turn `contents`, in any form its type allows, into a list of `Content`.

    Groups loose strings and parts into turns as google-genai does before sending.
    """
    from google.genai.types import Content, ModelContent, Part, UserContent

    if contents is None:
        return []
    # Turns dicts into `Content`, `Part` or `File`, as the SDK does.
    contents = _google_contents_adapter().validate_python(contents)
    turns: list[Content] = []
    loose: list[Part] = []

    def flush() -> None:
        if loose:
            turn = ModelContent if loose[0].function_call else UserContent
            turns.append(turn(parts=list(loose)))
            loose.clear()

    for item in contents if isinstance(contents, list) else [contents]:
        if isinstance(item, Content):
            flush()
            # inspect_ai reads only the first result of a `tool` turn, but every
            # result of a `user` turn.
            if item.role in (None, "", "tool", "function"):
                has_call = any(part.function_call for part in item.parts or [])
                item = item.model_copy(update={"role": "model" if has_call else "user"})
            turns.append(item)
        elif isinstance(item, list):
            flush()
            turns.append(UserContent(parts=item))
        else:
            part = UserContent(parts=item).parts[0]
            if loose and bool(loose[0].function_call) != bool(part.function_call):
                flush()
            loose.append(part)
    flush()
    return turns


def _extract_google_system_instruction(value: Any) -> str | None:
    """Normalize a Google systemInstruction (str, Content, Part, dict, or list) to text."""
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    if isinstance(value, list):
        pieces = [
            text for item in value if (text := _extract_google_system_instruction(item))
        ]
        return " ".join(pieces) if pieces else None
    dumped = _dump_google_object(value)
    if isinstance(dumped, dict):
        if isinstance(dumped.get("text"), str):
            return dumped["text"] or None
        parts = dumped.get("parts")
        if isinstance(parts, list):
            return _extract_google_system_instruction(parts)
        return None
    if hasattr(value, "parts") and value.parts:
        pieces = [
            part.text
            for part in value.parts
            if isinstance(getattr(part, "text", None), str) and part.text
        ]
        return " ".join(pieces) if pieces else None
    if isinstance(getattr(value, "text", None), str):
        return value.text or None
    return None


def _single_function_any_tool_choice(
    tool_choice: ToolChoice | None, tool_config: Any
) -> ToolChoice | None:
    """Map ANY + one allowed function to ToolFunction on inspect-ai < 0.3.298."""
    if tool_choice != "any" or not isinstance(tool_config, dict):
        return tool_choice
    fcc = tool_config.get("functionCallingConfig")
    if not isinstance(fcc, dict):
        return tool_choice
    allowed = fcc.get("allowedFunctionNames")
    if not isinstance(allowed, list) or not all(isinstance(n, str) for n in allowed):
        return tool_choice
    deduped = list(dict.fromkeys(allowed))
    if len(deduped) == 1:
        return ToolFunction(name=deduped[0])
    return tool_choice


def _normalize_google_tool_config_dict(tool_config: dict[str, Any]) -> dict[str, Any]:
    out = dict(tool_config)
    if "functionCallingConfig" not in out and "function_calling_config" in out:
        out["functionCallingConfig"] = out.pop("function_calling_config")
    fcc = out.get("functionCallingConfig")
    if fcc is not None:
        fcc = _dump_google_object(fcc)
        if isinstance(fcc, dict):
            fcc = dict(fcc)
            if "allowedFunctionNames" not in fcc and "allowed_function_names" in fcc:
                fcc["allowedFunctionNames"] = fcc.pop("allowed_function_names")
            mode = fcc.get("mode")
            if isinstance(mode, str):
                fcc["mode"] = mode.upper()
        out["functionCallingConfig"] = fcc
    return out


def _coerce_google_response_schema(gen_config: dict[str, Any]) -> dict[str, Any]:
    """Normalize nested SDK objects and Python-type responseSchema values."""
    out = dict(gen_config)
    for tc_key in ("thinkingConfig", "thinking_config"):
        tc = out.get(tc_key)
        if tc is not None and not isinstance(tc, dict):
            out[tc_key] = _dump_google_object(tc)
    for key in ("responseSchema", "response_schema"):
        schema = out.get(key)
        if schema is not None and not isinstance(schema, dict):
            dumped = _dump_google_object(schema)
            if isinstance(dumped, dict):
                out[key] = dumped
            else:
                try:
                    json_schema = TypeAdapter(schema).json_schema()
                except (PydanticUserError, TypeError, ValueError) as e:
                    logger.warning(
                        f"Failed to convert Google {key} to JSON schema: {e}"
                    )
                    out.pop(key)
                else:
                    out.pop(key)
                    if not out.get("responseJsonSchema") and not out.get(
                        "response_json_schema"
                    ):
                        out["responseJsonSchema"] = json_schema
    return out


class GoogleProvider:
    """Provider for capturing Google GenAI SDK calls.

    Patches both sync and async generate_content methods,
    including streaming variants.
    """

    def install(self, emit: ObserveEmit) -> None:
        """Install patches for Google GenAI SDK methods."""
        try:
            import google.genai  # noqa: F401
        except ImportError:
            raise ImportError(
                "The 'google-genai' package is required to use provider='google'. "
                "Install it with: pip install google-genai"
            ) from None

        from wrapt import wrap_function_wrapper

        # Check if response is a stream (generator)
        def is_sync_stream(response: Any) -> bool:
            import types

            return isinstance(response, types.GeneratorType)

        def is_async_stream(response: Any) -> bool:
            import types

            return isinstance(response, types.AsyncGeneratorType)

        def _extract_model(instance: Any, kwargs: dict[str, Any]) -> str:
            """Extract model identifier from kwargs or instance."""
            if model := kwargs.get("model"):
                return str(model)
            if hasattr(instance, "_model"):
                return str(instance._model)
            return "unknown"

        # Sync wrapper for Models.generate_content
        def sync_generate_wrapper(
            wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            model = _extract_model(instance, kwargs)
            request = {"model": model, **_snapshot_google_contents(kwargs)}
            response = wrapped(*args, **kwargs)

            # Check if streaming
            if is_sync_stream(response):
                return GoogleStreamCapture(response, request, emit)

            emit({"request": request, "response": response})
            return response

        # Async wrapper for AsyncModels.generate_content
        def async_generate_wrapper(
            wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            model = _extract_model(instance, kwargs)

            async def _async_wrapper() -> Any:
                request = {"model": model, **_snapshot_google_contents(kwargs)}
                response = await wrapped(*args, **kwargs)

                # Check if streaming
                if is_async_stream(response):
                    return GoogleAsyncStreamCapture(response, request, emit)

                emit({"request": request, "response": response})
                return response

            return _async_wrapper()

        # Sync wrapper for streaming
        def sync_stream_wrapper(
            wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            model = _extract_model(instance, kwargs)
            request = {"model": model, **_snapshot_google_contents(kwargs)}
            response = wrapped(*args, **kwargs)

            return GoogleStreamCapture(response, request, emit)

        # Async wrapper for streaming
        def async_stream_wrapper(
            wrapped: Any, instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            model = _extract_model(instance, kwargs)

            async def _async_wrapper() -> Any:
                request = {"model": model, **_snapshot_google_contents(kwargs)}
                response = await wrapped(*args, **kwargs)
                return GoogleAsyncStreamCapture(response, request, emit)

            return _async_wrapper()

        # Patch Models.generate_content
        try:
            wrap_function_wrapper(
                "google.genai.models",
                "Models.generate_content",
                sync_generate_wrapper,
            )
            wrap_function_wrapper(
                "google.genai.models",
                "AsyncModels.generate_content",
                async_generate_wrapper,
            )
        except (ImportError, AttributeError):
            pass

        # Patch streaming methods if they exist separately
        try:
            wrap_function_wrapper(
                "google.genai.models",
                "Models.generate_content_stream",
                sync_stream_wrapper,
            )
            wrap_function_wrapper(
                "google.genai.models",
                "AsyncModels.generate_content_stream",
                async_stream_wrapper,
            )
        except (ImportError, AttributeError):
            pass

    def _merge_streaming_response(
        self, last_chunk: Any, accumulated_parts: dict[int, list[Any]]
    ) -> Any:
        """Merge accumulated streaming parts into a response structure.

        Follows the pattern from inspect_ai's _stream_generate_content:
        - Merges consecutive text parts
        - Handles thinking blocks (thought=True)
        - Preserves tool calls (function_call, executable_code)
        - Handles thought signatures
        """
        try:
            from google.genai.types import Candidate, Content, GenerateContentResponse
        except ImportError:
            return last_chunk

        if not accumulated_parts:
            return last_chunk

        final_candidates = []
        for idx in sorted(accumulated_parts.keys()):
            parts = accumulated_parts[idx]
            merged_parts = self._merge_candidate_parts(parts)
            last_candidate = self._find_candidate(last_chunk, idx)

            candidate = Candidate(
                index=idx,
                content=Content(parts=merged_parts, role="model"),
                finish_reason=getattr(last_candidate, "finish_reason", None)
                if last_candidate
                else None,
                safety_ratings=getattr(last_candidate, "safety_ratings", None)
                if last_candidate
                else None,
            )
            final_candidates.append(candidate)

        return GenerateContentResponse(
            candidates=final_candidates,
            usage_metadata=getattr(last_chunk, "usage_metadata", None),
            model_version=getattr(last_chunk, "model_version", None),
        )

    def _merge_candidate_parts(self, parts: list[Any]) -> list[Any]:
        """Merge streaming parts for a single candidate.

        Handles thinking blocks, text accumulation, and tool calls.
        """
        from google.genai.types import Part

        merged: list[Part] = []
        thinking_texts: list[str] = []
        output_texts: list[str] = []

        def flush_thinking() -> None:
            if thinking_texts:
                merged.append(Part(thought=True, text="".join(thinking_texts)))
                thinking_texts.clear()

        def flush_output() -> None:
            if output_texts:
                merged.append(Part(text="".join(output_texts)))
                output_texts.clear()

        for part in parts:
            # Handle thought signature (encrypted reasoning)
            if hasattr(part, "thought_signature") and part.thought_signature:
                flush_thinking()
                self._handle_signed_part(part, merged, output_texts)

            # Handle thinking block (unencrypted reasoning)
            elif self._is_thinking_part(part):
                flush_output()
                thinking_texts.append(part.text)

            # Handle regular text
            elif hasattr(part, "text") and part.text:
                flush_thinking()
                output_texts.append(part.text)

            # Handle other parts (function calls, code, etc.)
            else:
                flush_thinking()
                flush_output()
                merged.append(part)

        # Flush remaining
        flush_thinking()
        flush_output()
        return merged

    def _handle_signed_part(
        self, part: Any, merged: list[Any], output_texts: list[str]
    ) -> None:
        """Handle a part with thought_signature."""
        from google.genai.types import Part

        if hasattr(part, "text") and part.text:
            combined = "".join(output_texts) + part.text
            merged.append(Part(thought_signature=part.thought_signature, text=combined))
            output_texts.clear()
        elif hasattr(part, "function_call") and part.function_call:
            if output_texts:
                merged.append(Part(text="".join(output_texts)))
                output_texts.clear()
            merged.append(
                Part(
                    thought_signature=part.thought_signature,
                    function_call=part.function_call,
                )
            )
        elif hasattr(part, "executable_code") and part.executable_code:
            if output_texts:
                merged.append(Part(text="".join(output_texts)))
                output_texts.clear()
            merged.append(
                Part(
                    thought_signature=part.thought_signature,
                    executable_code=part.executable_code,
                )
            )
        elif output_texts:
            merged.append(
                Part(
                    thought_signature=part.thought_signature,
                    text="".join(output_texts),
                )
            )
            output_texts.clear()

    def _is_thinking_part(self, part: Any) -> bool:
        """Check if part is a thinking block (unencrypted reasoning)."""
        return (
            hasattr(part, "thought")
            and part.thought is True
            and hasattr(part, "text")
            and part.text
        )

    def _find_candidate(self, chunk: Any, idx: int) -> Any:
        """Find candidate by index in a chunk."""
        if hasattr(chunk, "candidates") and chunk.candidates:
            for c in chunk.candidates:
                if getattr(c, "index", 0) == idx:
                    return c
        return None

    async def build_event(self, data: dict[str, Any]) -> Event:
        """Build ModelEvent from captured Google GenAI request/response."""
        from inspect_ai.agent._bridge._errors import BridgePolicyError
        from inspect_ai.agent._bridge.google_api_impl import (
            generate_config_from_google,
            tool_choice_from_google_tool_config,
            tools_from_google_tools,
        )
        from inspect_ai.model import messages_from_google, model_output_from_google

        request = data["request"]
        response = data["response"]
        error = data.get("error")
        # For streaming, we accumulate parts across chunks
        accumulated_parts = data.get("accumulated_parts")

        # google-genai passes tools, tool_config, and generation parameters inside
        # `config` (GenerateContentConfig or dict); also accept top-level keys.
        raw_config = request.get("config")
        dumped_config_arg = (
            _dump_google_object(raw_config) if raw_config is not None else None
        )
        config_dict = dumped_config_arg if isinstance(dumped_config_arg, dict) else {}

        # Extract system instruction if present
        raw_system_instruction = request.get("system_instruction")
        if raw_system_instruction is None:
            raw_system_instruction = config_dict.get("systemInstruction")
        if raw_system_instruction is None:
            raw_system_instruction = config_dict.get("system_instruction")
        system_instruction = _extract_google_system_instruction(raw_system_instruction)

        model_name = request.get("model", "unknown")

        try:
            input_messages = await messages_from_google(
                _normalize_google_contents(request.get("contents")),
                system_instruction=system_instruction,
                model=model_name,
            )
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to extract Google contents from request: {e}")
            input_messages = await messages_from_google(
                [], system_instruction=system_instruction, model=model_name
            )

        # For streaming, we need to construct a response with merged parts
        # following the pattern from inspect_ai's _stream_generate_content
        if accumulated_parts:
            response = self._merge_streaming_response(response, accumulated_parts)

        output = await model_output_from_google(response, model=model_name)

        tools: list[ToolInfo] = []
        tool_choice: ToolChoice | None = None
        config: GenerateConfig = GenerateConfig()

        # Extract tools
        try:
            google_tools = request.get("tools")
            if google_tools is None:
                google_tools = config_dict.get("tools")
            if google_tools:
                tool_dicts: list[dict[str, Any]] = []
                for tool in google_tools:
                    dumped = _dump_google_object(tool)
                    if isinstance(dumped, dict):
                        tool_dicts.append(_normalize_google_tool_dict(dumped))
                raw_tools = tools_from_google_tools(tool_dicts, {}, {})
                for t in raw_tools:
                    if isinstance(t, ToolInfo):
                        tools.append(t)
                    else:
                        tools.append(tool_to_tool_info(t))
        except (BridgePolicyError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to extract Google tools from request: {e}")

        # Extract tool choice
        try:
            tool_config = request.get("tool_config")
            if tool_config is None:
                tool_config = config_dict.get("toolConfig")
            if tool_config is None:
                tool_config = config_dict.get("tool_config")
            if tool_config:
                dumped_tool_config = _dump_google_object(tool_config)
                if isinstance(dumped_tool_config, dict):
                    dumped_tool_config = _normalize_google_tool_config_dict(
                        dumped_tool_config
                    )
                tool_choice = _single_function_any_tool_choice(
                    tool_choice_from_google_tool_config(dumped_tool_config),
                    dumped_tool_config,
                )
        except (BridgePolicyError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to extract Google tool choice from request: {e}")

        # Extract generation config
        try:
            gen_config = request.get("generation_config")
            dumped_gen = (
                _dump_google_object(gen_config)
                if gen_config is not None
                else dumped_config_arg
            )
            if dumped_gen:
                if isinstance(dumped_gen, dict):
                    dumped_gen = _coerce_google_response_schema(dumped_gen)
                try:
                    config = generate_config_from_google(dumped_gen)
                except BridgePolicyError as e:
                    if isinstance(dumped_gen, dict) and any(
                        k in dumped_gen for k in _GOOGLE_SCHEMA_KEYS
                    ):
                        logger.warning(
                            f"Failed to extract Google response schema from request: {e}"
                        )
                        without_schema = {
                            k: v
                            for k, v in dumped_gen.items()
                            if k not in _GOOGLE_SCHEMA_KEYS
                        }
                        config = generate_config_from_google(without_schema)
                    else:
                        raise
        except (BridgePolicyError, ValueError, TypeError, KeyError) as e:
            logger.warning(
                f"Failed to extract Google generation config from request: {e}"
            )

        return ModelEvent(
            model=model_name,
            input=input_messages,
            tools=tools,
            tool_choice=tool_choice if tool_choice else "auto",
            config=config,
            output=output,
            error=repr(error) if error is not None else None,
        )


# =============================================================================
# Stream Capture Wrappers
# =============================================================================


class GoogleStreamAccumulator:
    """Helper class to accumulate Google GenAI stream chunks.

    Google streams are incremental - each chunk contains new parts.
    This accumulator collects all parts by candidate index following the
    same pattern as inspect_ai's _stream_generate_content.
    """

    def __init__(self) -> None:
        self.candidates_parts: dict[int, list[Any]] = {}
        self.last_chunk: Any = None

    def accumulate_chunk(self, chunk: Any) -> None:
        """Accumulate parts from a streaming chunk."""
        self.last_chunk = chunk
        if hasattr(chunk, "candidates") and chunk.candidates:
            for candidate in chunk.candidates:
                idx = getattr(candidate, "index", 0) or 0
                if idx not in self.candidates_parts:
                    self.candidates_parts[idx] = []
                if (
                    hasattr(candidate, "content")
                    and candidate.content
                    and hasattr(candidate.content, "parts")
                    and candidate.content.parts
                ):
                    self.candidates_parts[idx].extend(candidate.content.parts)

    def get_response_data(self, request_kwargs: dict[str, Any]) -> dict[str, Any]:
        """Get the accumulated response data for emission."""
        return {
            "request": request_kwargs,
            "response": self.last_chunk,
            "accumulated_parts": self.candidates_parts,
        }


class GoogleStreamCapture:
    """Capture wrapper for Google GenAI sync streams."""

    def __init__(
        self,
        stream: Any,
        request_kwargs: dict[str, Any],
        emit: ObserveEmit,
    ) -> None:
        self._stream = stream
        self._request_kwargs = request_kwargs
        self._emit = emit
        self._accumulator = GoogleStreamAccumulator()

    def __iter__(self) -> Iterator[Any]:
        error: Exception | None = None
        try:
            for chunk in self._stream:
                self._accumulator.accumulate_chunk(chunk)
                yield chunk
        except Exception as e:
            error = e
            raise
        finally:
            if self._accumulator.last_chunk is not None:
                data = self._accumulator.get_response_data(self._request_kwargs)
                if error is not None:
                    data["error"] = error
                self._emit(data)


class GoogleAsyncStreamCapture:
    """Capture wrapper for Google GenAI async streams."""

    def __init__(
        self,
        stream: Any,
        request_kwargs: dict[str, Any],
        emit: ObserveEmit,
    ) -> None:
        self._stream = stream
        self._request_kwargs = request_kwargs
        self._emit = emit
        self._accumulator = GoogleStreamAccumulator()

    async def __aiter__(self) -> AsyncIterator[Any]:
        error: Exception | None = None
        try:
            async for chunk in self._stream:
                self._accumulator.accumulate_chunk(chunk)
                yield chunk
        except Exception as e:
            error = e
            raise
        finally:
            if self._accumulator.last_chunk is not None:
                data = self._accumulator.get_response_data(self._request_kwargs)
                if error is not None:
                    data["error"] = error
                self._emit(data)
