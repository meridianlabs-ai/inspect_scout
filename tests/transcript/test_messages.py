"""Tests for message extraction with compaction boundary handling."""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, Literal, Protocol

import pytest
from inspect_ai.event import CompactionEvent, Event, ModelEvent, ToolEvent
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    ContentImage,
    ContentReasoning,
    ContentText,
    Model,
    ModelOutput,
    get_model,
)
from inspect_ai.model._compaction.memory import clear_memory_content
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import (
    collapse_consecutive_user_messages,
    resolve_reasoning_history,
    tool_result_media_as_user_message,
)
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.model._trim import trim_messages
from inspect_ai.tool import ToolCall, ToolCallError, ToolInfo
from inspect_scout._scanner.extract import message_numbering
from inspect_scout._transcript.messages import (
    MessagesSegment,
    segment_messages,
    span_conversation,
    span_messages,
    span_tools,
    stream_segment_messages,
    transcript_messages,
)
from inspect_scout._transcript.timeline import (
    Timeline,
    TimelineEvent,
    TimelineMessages,
    TimelineSpan,
    timeline_filter,
    timeline_messages,
)
from inspect_scout._transcript.types import Transcript


def _make_model_event(
    input: Sequence[ChatMessage],
    output_content: str = "response",
    uuid: str | None = None,
    tools: list[ToolInfo] | None = None,
    output_id: str | None = None,
) -> ModelEvent:
    """Create a ModelEvent with the given input and output."""
    return ModelEvent(
        event="model",
        timestamp=datetime(2024, 1, 1),
        model="test-model",
        input=list(input),
        tools=tools or [],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(
            model="test-model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(content=output_content, id=output_id),
                    stop_reason="stop",
                )
            ],
        ),
        uuid=uuid,
    )


def _make_compaction_event(
    type: Literal["summary", "trim", "edit"] = "summary",
) -> CompactionEvent:
    """Create a CompactionEvent with the given type."""
    return CompactionEvent(
        event="compaction",
        timestamp=datetime(2024, 1, 1),
        type=type,
    )


def _make_tool_event() -> ToolEvent:
    """Create a ToolEvent for testing that non-model events are ignored."""
    return ToolEvent(
        event="tool",
        timestamp=datetime(2024, 1, 1),
        id="tool-call-id",
        function="test_func",
        arguments={"arg": "value"},
        result="result",
    )


def _make_timeline_span(
    name: str,
    events: list[Event] | None = None,
    children: list[TimelineSpan] | None = None,
    *,
    utility: bool = False,
    span_id: str | None = None,
) -> TimelineSpan:
    """Helper to build a TimelineSpan with events and/or child spans."""
    content: list[TimelineEvent | TimelineSpan] = []
    if events:
        content.extend(TimelineEvent(event=e) for e in events)
    if children:
        content.extend(children)
    return TimelineSpan(
        id=span_id or f"span-{name}",
        name=name,
        span_type=None,
        content=content,
        utility=utility,
    )


# -- Shared messages for tests --

_sys = ChatMessageSystem(content="You are an assistant", id="sys-1")
_user1 = ChatMessageUser(content="Hello", id="u-1")
_user2 = ChatMessageUser(content="Continue", id="u-2")
_user3 = ChatMessageUser(content="Elaborate", id="u-3")
_asst1 = ChatMessageAssistant(content="Hi there", id="a-1")
_asst2 = ChatMessageAssistant(content="Here is more", id="a-2")


# -- span_messages tests --


def test_no_compaction() -> None:
    """Events with no compaction return messages from the last ModelEvent."""
    events: list[Event] = [
        _make_model_event(
            input=[_sys, _user1],
            output_content="First response",
        ),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="Second response",
        ),
    ]

    result = span_messages(events)

    # Last ModelEvent's input + output
    assert len(result) == 5  # sys, user1, asst1, user2, output
    assert result[0].role == "system"
    assert result[1] is _user1
    assert result[3] is _user2
    assert result[4].role == "assistant"
    assert result[4].text == "Second response"


def test_summary_compaction() -> None:
    """Summary compaction grafts pre + post messages into one merged list."""
    _u_sum = ChatMessageUser(content="Summary of prior", id="u-sum")
    events: list[Event] = [
        _make_model_event(
            input=[_sys, _user1],
            output_content="Pre-compaction answer",
        ),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="More pre-compaction",
        ),
        _make_compaction_event(type="summary"),
        _make_model_event(
            input=[_sys, _u_sum],
            output_content="Post-compaction answer",
        ),
    ]

    result = span_messages(events)

    # Pre-compaction (last pre-compaction ModelEvent's input + output)
    # + post-compaction (input + output), all merged
    assert result[0].role == "system"
    assert result[1] is _user1
    assert result[2] is _asst1
    assert result[3] is _user2
    assert result[4].text == "More pre-compaction"  # pre output
    # Post-compaction segment grafted on
    assert result[5].role == "system"
    assert result[6] is _u_sum
    assert result[-1].text == "Post-compaction answer"  # post output


def test_trim_compaction() -> None:
    """Trim compaction merges trimmed prefix + post-compaction messages."""
    # Pre-compaction: [sys, u1, a1, u2] + output — full conversation
    # Post-compaction: [a1, u2, output, u3] — sys and u1 were trimmed
    pre = _make_model_event(
        input=[_sys, _user1, _asst1, _user2], output_content="Before trim"
    )
    post_msgs: list[ChatMessage] = [_asst1, _user2, pre.output.message, _user3]

    events: list[Event] = [
        pre,
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="After trim"),
    ]

    result = span_messages(events)

    # Trimmed prefix [sys, u1] + post-compaction input + output
    assert result[:6] == [_sys, _user1, *post_msgs]
    assert result[-1].text == "After trim"
    assert len(result) == 7  # prefix(2) + post input(4) + post output(1)


def test_edit_compaction() -> None:
    """Edit compaction is transparent — returns last ModelEvent's messages."""
    events: list[Event] = [
        _make_model_event(input=[_sys, _user1], output_content="Before edit"),
        _make_compaction_event(type="edit"),
        _make_model_event(
            input=[_sys, _user1, _asst1, _user2],
            output_content="After edit",
        ),
    ]

    result = span_messages(events)

    assert result[-1].text == "After edit"
    assert len(result) == 5  # sys, u1, a1, u2, output


def test_multiple_compactions() -> None:
    """Two summary compactions graft all three segments together."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]

    result = span_messages(events)

    # All grafted: [u1, "Seg 0", u2, "Seg 1", u3, "Seg 2"]
    assert result[0] is _user1
    assert result[1].text == "Seg 0"
    assert result[2] is _user2
    assert result[3].text == "Seg 1"
    assert result[4] is _user3
    assert result[5].text == "Seg 2"
    assert len(result) == 6


def test_empty_segment_omitted() -> None:
    """No ModelEvents before a compaction boundary — nothing grafted."""
    events: list[Event] = [
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user1], output_content="Only segment"),
    ]

    result = span_messages(events)

    assert result[-1].text == "Only segment"
    assert len(result) == 2  # u1 + output


def test_non_model_events_ignored() -> None:
    """ToolEvents and other events are ignored."""
    events: list[Event] = [
        _make_tool_event(),
        _make_model_event(input=[_user1], output_content="Response"),
        _make_tool_event(),
    ]

    result = span_messages(events)

    assert result[-1].text == "Response"
    assert len(result) == 2


def test_trim_empty_prefix() -> None:
    """Trim where all messages survive — no prefix prepended."""
    msgs: list[ChatMessage] = [_sys, _user1]
    pre = _make_model_event(input=msgs, output_content="Before trim")

    events: list[Event] = [
        pre,
        _make_compaction_event(type="trim"),
        _make_model_event(
            input=msgs + [pre.output.message, _user2], output_content="After trim"
        ),
    ]

    result = span_messages(events)

    # No prefix, just the post-compaction messages
    assert result[-1].text == "After trim"
    assert result[0] is _sys
    assert result[1] is _user1
    assert result[2] is pre.output.message
    assert result[3] is _user2


def test_trim_prefix_id_matching() -> None:
    """A trim that drops the first messages of the conversation."""
    a = ChatMessageUser(content="Message A", id="id-a")
    b = ChatMessageUser(content="Message B", id="id-b")
    c = ChatMessageUser(content="Message C", id="id-c")
    d = ChatMessageUser(content="Message D", id="id-d")
    e = ChatMessageUser(content="Message E", id="id-e")

    # Pre: [a, b, c, d] + output, Post: [c, d, output, e] — a and b were trimmed
    pre = _make_model_event(input=[a, b, c, d], output_content="Before")
    events: list[Event] = [
        pre,
        _make_compaction_event(type="trim"),
        _make_model_event(input=[c, d, pre.output.message, e], output_content="After"),
    ]

    result = span_messages(events)

    # prefix [a, b] + post [c, d, output, e] + output
    assert result[:6] == [a, b, c, d, pre.output.message, e]
    assert result[-1].text == "After"
    assert len(result) == 7


def test_no_events() -> None:
    """Empty event list produces empty result."""
    assert span_messages([]) == []


def test_no_model_events() -> None:
    """Only compaction events produce empty result."""
    events: list[Event] = [
        _make_compaction_event(type="summary"),
        _make_compaction_event(type="trim"),
    ]

    assert span_messages(events) == []


def test_span_messages_from_timeline_span() -> None:
    """Accepts TimelineSpan and extracts events from its content."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_user1], output_content="From span"),
        ],
    )

    result = span_messages(span)

    assert result[0] is _user1
    assert result[-1].text == "From span"
    assert len(result) == 2


def test_span_messages_compaction_last() -> None:
    """compaction="last" returns only the last ModelEvent's messages."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Final"),
    ]

    result = span_messages(events, compaction="last")

    # Only the last ModelEvent's input + output
    assert result[0] is _user3
    assert result[-1].text == "Final"
    assert len(result) == 2


def test_span_messages_compaction_int_1_same_as_last() -> None:
    """compaction=1 behaves identically to compaction="last"."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Final"),
    ]

    result = span_messages(events, compaction=1)

    assert result[0] is _user3
    assert result[-1].text == "Final"
    assert len(result) == 2


def test_span_messages_compaction_last_2_regions() -> None:
    """compaction=2 keeps the last two compaction regions."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]

    result = span_messages(events, compaction=2)

    # Should include regions 1 and 2 (the last two), merged via summary graft.
    # Region 1: [u2, "Seg 1"], Region 2: [u3, "Seg 2"]
    assert result[0] is _user2
    assert result[1].text == "Seg 1"
    assert result[2] is _user3
    assert result[3].text == "Seg 2"
    assert len(result) == 4


def test_span_messages_compaction_int_exceeds_regions() -> None:
    """compaction=N where N >= number of regions returns everything (like "all")."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
    ]

    result_int = span_messages(events, compaction=10)
    result_all = span_messages(events, compaction="all")

    assert len(result_int) == len(result_all)
    assert [m.text for m in result_int] == [m.text for m in result_all]


def test_span_messages_compaction_int_with_trim() -> None:
    """compaction=2 with a trim boundary correctly merges the last 2 regions."""
    pre_msgs: list[ChatMessage] = [_sys, _user1, _asst1, _user2]
    post_msgs: list[ChatMessage] = [_asst1, _user2, _user3]

    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Region 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=pre_msgs, output_content="Region 1"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="Region 2"),
    ]

    # Last 2 regions: region 1 and region 2, joined by a trim boundary
    result = span_messages(events, compaction=2)

    # Should have trim prefix [sys, u1] + post input [a1, u2, u3] + output
    assert result[0] is _sys
    assert result[1] is _user1
    assert result[2] is _asst1
    assert result[-1].text == "Region 2"


def test_span_messages_compaction_int_no_compaction_events() -> None:
    """compaction=N with no CompactionEvents returns all messages (single region)."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Only response"),
    ]

    result = span_messages(events, compaction=1)

    assert result[0] is _user1
    assert result[-1].text == "Only response"
    assert len(result) == 2


def test_span_messages_compaction_last_with_trim() -> None:
    """compaction="last" ignores trim boundaries too."""
    pre_msgs: list[ChatMessage] = [_sys, _user1, _asst1, _user2]
    post_msgs: list[ChatMessage] = [_asst1, _user2, _user3]

    events: list[Event] = [
        _make_model_event(input=pre_msgs, output_content="Before"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=post_msgs, output_content="After"),
    ]

    result = span_messages(events, compaction="last")

    # Only the last ModelEvent: post input + output
    assert result[0] is _asst1
    assert result[-1].text == "After"
    assert len(result) == 4  # a1, u2, u3, output


# -- span_tools tests --


@pytest.mark.parametrize(
    "events,compaction,expected",
    [
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_model_event([_sys, _user1, _asst1, _user2], uuid="m2"),
            ],
            "all",
            ["m2"],
            id="no_compaction",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_compaction_event("summary"),
                _make_model_event([_sys, _user2], uuid="m2"),
            ],
            "all",
            ["m1", "m2"],
            id="summary",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1, _asst1, _user2], uuid="m1"),
                _make_compaction_event("trim"),
                _make_model_event([_asst1, _user2, _user3], uuid="m2"),
            ],
            "all",
            ["m1", "m2"],
            id="trim",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1", output_id="out-1"),
                _make_compaction_event("trim"),
                _make_model_event(
                    [
                        _sys,
                        _user1,
                        ChatMessageAssistant(content="response", id="out-1"),
                        _user2,
                    ],
                    uuid="m2",
                ),
            ],
            "all",
            ["m2"],
            id="trim_nothing_trimmed",
        ),
        pytest.param(
            [
                _make_model_event([_sys, _user1], uuid="m1"),
                _make_compaction_event("summary"),
                _make_model_event([_sys, _user2], uuid="m2"),
            ],
            "last",
            ["m2"],
            id="last",
        ),
        pytest.param([], "all", [], id="no_events"),
    ],
)
def test_span_conversation_records_source_events(
    events: list[Event],
    compaction: Literal["all", "last"],
    expected: list[str],
) -> None:
    result = span_conversation(events, compaction=compaction)

    assert [e.uuid for e in result.model_events] == expected


# -- tool results after the last model call of a region --


def _make_calling_event(
    input: Sequence[ChatMessage], *call_ids: str, uuid: str
) -> ModelEvent:
    """A model call whose output, named `out-<uuid>`, makes the given tool calls."""
    event = _make_model_event(input, output_content=f"calls {uuid}", uuid=uuid)
    event.output.message.id = f"out-{uuid}"
    event.output.message.tool_calls = [
        ToolCall(id=call_id, function="bash", arguments={}) for call_id in call_ids
    ]
    return event


def _make_result_event(call_id: str, **fields: Any) -> ToolEvent:
    """A tool event answering `call_id`, whose message is `msg-<call_id>`."""
    return ToolEvent(
        timestamp=datetime(2024, 1, 1),
        arguments={},
        **{
            "id": call_id,
            "function": "bash",
            "result": f"result {call_id}",
            "message_id": f"msg-{call_id}",
            **fields,
        },
    )


def _make_result_message(call_id: str, **fields: Any) -> ChatMessageTool:
    return ChatMessageTool(
        function="bash",
        **{
            "id": f"msg-{call_id}",
            "tool_call_id": call_id,
            "content": f"result {call_id}",
            **fields,
        },
    )


_summary = ChatMessageUser(content="Summary of prior", id="u-sum")


@pytest.mark.parametrize(
    "events,regions",
    [
        pytest.param(
            [
                _make_calling_event([_user1], "c1", uuid="m1"),
                _make_result_event("c1"),
                _make_compaction_event("summary"),
                _make_calling_event([_summary], uuid="m2"),
            ],
            [["u-1", "out-m1", "msg-c1"], ["u-sum", "out-m2"]],
            id="before_compaction",
        ),
        pytest.param(
            [
                _make_calling_event([_user1], "c1", "c2", uuid="m1"),
                _make_result_event("c1"),
                _make_result_event("c2"),
                _make_compaction_event("summary"),
                _make_calling_event([_summary], uuid="m2"),
            ],
            [["u-1", "out-m1", "msg-c1", "msg-c2"], ["u-sum", "out-m2"]],
            id="parallel_calls",
        ),
        pytest.param(
            [
                _make_calling_event([_user1], uuid="m1"),
                _make_compaction_event("summary"),
                _make_calling_event([_summary], "c1", uuid="m2"),
                _make_result_event("c1"),
            ],
            [["u-1", "out-m1"], ["u-sum", "out-m2", "msg-c1"]],
            id="end_of_span",
        ),
        pytest.param(
            # Claude Code runs tools while the response is still arriving, so a
            # call can be answered after a later part of the same response.
            [
                _make_calling_event([_user1], "c1", "c2", uuid="m1"),
                _make_result_event("c1"),
                _make_calling_event(
                    [
                        _user1,
                        _make_calling_event([], "c1", "c2", uuid="m1").output.message,
                        _make_result_message("c1"),
                    ],
                    "c3",
                    uuid="m1b",
                ),
                _make_result_event("c2"),
                _make_result_event("c3"),
                _make_compaction_event("summary"),
                _make_calling_event([_summary], uuid="m2"),
            ],
            [
                ["u-1", "out-m1", "msg-c1", "out-m1b", "msg-c2", "msg-c3"],
                ["u-sum", "out-m2"],
            ],
            id="call_made_before_the_last_model_event",
        ),
        pytest.param(
            # Some providers number calls from zero again in a new context.
            [
                _make_calling_event([_user1], "c1", uuid="m1"),
                _make_result_event("c1"),
                _make_compaction_event("summary"),
                _make_calling_event(
                    [
                        _summary,
                        _make_calling_event([], "c1", uuid="m2").output.message,
                        _make_result_message("c1", id="msg-again", content="other"),
                    ],
                    uuid="m3",
                ),
            ],
            [
                ["u-1", "out-m1", "msg-c1"],
                ["u-sum", "out-m2", "msg-again", "out-m3"],
            ],
            id="call_id_used_again",
        ),
        pytest.param(
            [
                _make_calling_event([_user1], "c1", uuid="m1"),
                _make_result_event("c1", result="ok"),
                _make_compaction_event("summary"),
                _make_calling_event(
                    [
                        _summary,
                        ChatMessageAssistant(
                            content="",
                            id="out-m2",
                            tool_calls=[
                                ToolCall(id="c1", function="bash", arguments={"n": 2})
                            ],
                        ),
                        _make_result_message("c1", id="msg-again", content="ok"),
                    ],
                    uuid="m3",
                ),
            ],
            [
                ["u-1", "out-m1", "msg-c1"],
                ["u-sum", "out-m2", "msg-again", "out-m3"],
            ],
            id="call_id_used_again_with_the_same_result",
        ),
    ],
)
def test_tool_results_after_the_last_model_call_are_kept(
    events: list[Event], regions: list[list[str]]
) -> None:
    """No later input has these results, so they come from their tool events."""
    split = span_messages(events, split_compactions=True)
    assert [[m.id for m in region] for region in split] == regions

    merged = span_messages(events)
    assert merged == [message for region in split for message in region]
    assert merged == span_messages(events, compaction=2)


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(_make_result_message("c1"), id="same_message"),
        # Codex numbers the messages it keeps again
        pytest.param(_make_result_message("c1", id="kept-0"), id="new_id"),
        pytest.param(_make_result_message("c1", content="[cut]"), id="new_content"),
    ],
)
def test_tool_result_that_a_later_input_has_is_not_repeated(
    kept: ChatMessageTool,
) -> None:
    call = _make_calling_event([_user1], "c1", uuid="m1")
    events: list[Event] = [
        call,
        _make_result_event("c1"),
        _make_compaction_event("summary"),
        _make_calling_event([_summary, call.output.message, kept], uuid="m2"),
    ]

    before, after = span_messages(events, split_compactions=True)

    assert [m.id for m in before] == ["u-1", "out-m1"]
    assert [m.id for m in after] == ["u-sum", "out-m1", kept.id, "out-m2"]
    assert span_messages(events) == [*before, *after]


def _trimmed_calls_events() -> list[Event]:
    """Two trims that, like Inspect's, keep the system and input messages."""
    m1 = _make_calling_event([_sys, _user1], "c1", "c2", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, *map(_make_result_message, ["c1", "c2"])],
        "c3",
        uuid="m2",
    )
    m3 = _make_calling_event(
        [_sys, _user1, m2.output.message, _make_result_message("c3")], "c4", uuid="m3"
    )
    m4 = _make_calling_event(
        [_sys, _user1, m3.output.message, _make_result_message("c4")], uuid="m4"
    )
    return [
        m1,
        _make_result_event("c1"),
        _make_result_event("c2"),
        m2,
        _make_result_event("c3"),
        _make_compaction_event("trim"),
        m3,
        _make_result_event("c4"),
        _make_compaction_event("trim"),
        m4,
    ]


_image = [ContentImage(image="data:image/png;base64,AAAA")]


def _image_result_as_sent() -> list[ChatMessage]:
    """`msg-c1` as Inspect sends it to a provider that takes no images in results.

    The result is rewritten under a new ID, and its image is in a user message.
    """
    return tool_result_media_as_user_message(
        [_make_result_message("c1", content=_image)], (ContentImage,)
    )


def _kept_result_rewritten_events() -> list[Event]:
    """The trim keeps `c1`, and the next input has its result as it was sent."""
    m0 = _make_calling_event([_sys, _user1], "c0", uuid="m0")
    m1 = _make_calling_event(
        [*m0.input, m0.output.message, _make_result_message("c0")], "c1", uuid="m1"
    )
    return [
        m0,
        _make_result_event("c0"),
        m1,
        _make_result_event("c1", result=_image),
        _make_compaction_event("trim"),
        _make_calling_event(
            [_sys, _user1, m1.output.message, *_image_result_as_sent()], uuid="m2"
        ),
    ]


def _edited_again_events() -> list[Event]:
    """The trim clears a `memory` call, and a later input strips its reasoning.

    With `reasoning_history="last"`, the cleared call then has a second new ID.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], uuid="m2"
    )
    m2.output.message.content = [ContentReasoning(reasoning="r"), ContentText(text="")]
    m2.output.message.tool_calls = [
        ToolCall(id="m1", function="memory", arguments={"file_text": "note"})
    ]
    m3 = _make_calling_event(
        clear_memory_content(
            [_sys, _user1, m2.output.message, _make_result_message("m1")]
        ),
        "c3",
        uuid="m3",
    )
    m3.output.message.content = [ContentReasoning(reasoning="r"), ContentText(text="")]
    m4 = _make_calling_event(
        resolve_reasoning_history(
            [*m3.input, m3.output.message, _make_result_message("c3")],
            GenerateConfig(reasoning_history="last"),
            get_model("mockllm/model").api,
        ),
        uuid="m4",
    )
    return [
        m1,
        _make_result_event("c1"),
        m2,
        _make_result_event("m1"),
        _make_compaction_event("trim"),
        m3,
        _make_result_event("c3"),
        m4,
    ]


def _overflow_events() -> list[Event]:
    """On a context overflow, `react()` discards the failed turn and trims."""
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    conversation = [*m1.input, m1.output.message, _make_result_message("c1")]
    failed = _make_model_event(conversation, uuid="m2", output_id="failed")
    failed.output.choices[0].stop_reason = "model_length"
    return [
        m1,
        _make_result_event("c1"),
        failed,
        _make_compaction_event("trim"),
        _make_model_event(conversation, uuid="m3", output_id="good"),
    ]


def _results_without_tool_events() -> list[Event]:
    """An agent that runs its own tools records no `ToolEvent`s.

    The results are only in the next input, after the trim.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], "c2", uuid="m2"
    )
    kept: list[ChatMessage] = [m2.output.message, _make_result_message("c2")]
    events: list[Event] = [m1, m2, _make_compaction_event("trim")]
    return [*events, _make_calling_event([_sys, _user1, *kept], uuid="m3")]


def _overflow_then_user_message_events(merged: bool) -> list[Event]:
    """After a forced trim, the input ends with a prompt that starts as `u-2` does.

    With `merged`, a provider merged a new prompt into the kept `u-2`.
    Otherwise the trim dropped `u-2`, and the prompt is another message.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    conversation = [*m1.input, m1.output.message, _make_result_message("c1"), _user2]
    failed = _make_model_event(conversation, uuid="m2", output_id="failed")
    failed.output.choices[0].stop_reason = "model_length"
    added = ChatMessageUser(content="Continue, and save to memory", id="u-3")
    after: list[ChatMessage] = [added]
    if merged:
        after = collapse_consecutive_user_messages([_user2, added])
        after[0].id = "merged"
    events: list[Event] = [m1, _make_result_event("c1"), failed]
    events.append(_make_compaction_event("trim"))
    return [
        *events,
        _make_model_event([_sys, _user1, *after], uuid="m3", output_id="good"),
    ]


def _no_choices_before_trim_events() -> list[Event]:
    """The last model call before the trim has an output with no choices."""
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    conversation = [*m1.input, m1.output.message, _make_result_message("c1")]
    empty = _make_model_event(conversation, uuid="m2")
    empty.output = ModelOutput(model="test")
    return [
        m1,
        _make_result_event("c1"),
        empty,
        _make_compaction_event("trim"),
        _make_model_event(conversation, uuid="m3", output_id="out-m3"),
    ]


def _memory_kept_by_two_trims_events() -> list[Event]:
    """The first trim clears a `memory` call, and the second trim keeps it."""
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], "c2", uuid="m2"
    )
    m3 = _make_calling_event(
        [*m2.input, m2.output.message, _make_result_message("c2")], uuid="m3"
    )
    m3.output.message.tool_calls = [
        ToolCall(id="m1", function="memory", arguments={"file_text": "note"})
    ]
    m4 = _make_calling_event(
        clear_memory_content(
            [_sys, _user1, *m3.input[4:], m3.output.message, _make_result_message("m1")]
        ),
        "c4",
        uuid="m4",
    )
    m5 = _make_calling_event(
        [_sys, _user1, *m4.input[4:], m4.output.message, _make_result_message("c4")],
        uuid="m5",
    )
    return [
        m1,
        _make_result_event("c1"),
        m2,
        _make_result_event("c2"),
        m3,
        _make_result_event("m1"),
        _make_compaction_event("trim"),
        m4,
        _make_result_event("c4"),
        _make_compaction_event("trim"),
        m5,
    ]


@pytest.mark.parametrize(
    "events,compaction,expected",
    [
        pytest.param(
            _trimmed_calls_events(),
            "all",
            [
                *["sys-1", "u-1", "out-m1", "msg-c1", "msg-c2", "out-m2", "msg-c3"],
                *["out-m3", "msg-c4", "out-m4"],
            ],
            id="two_trims",
        ),
        pytest.param(
            _trimmed_calls_events(),
            2,
            ["sys-1", "u-1", "out-m2", "msg-c3", "out-m3", "msg-c4", "out-m4"],
            id="two_trims_last_two_regions",
        ),
        pytest.param(
            [
                _make_calling_event([_sys, _user1], "c1", "c2", uuid="m1"),
                _make_result_event("c1"),
                _make_result_event("c2"),
                _make_compaction_event("trim"),
                _make_calling_event([_sys, _user1, _user2], uuid="m2"),
            ],
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "msg-c2", "u-2", "out-m2"],
            id="results_after_the_last_model_call",
        ),
        pytest.param(
            [
                _make_calling_event([_sys, _user1, _asst1, _user2], "c1", uuid="m1"),
                _make_result_event("c1"),
                _make_compaction_event("trim"),
                _make_calling_event(
                    [
                        _sys,
                        _user1,
                        _make_calling_event([], "c1", uuid="m1").output.message,
                        _make_result_message("c1"),
                    ],
                    uuid="m2",
                ),
            ],
            "all",
            ["sys-1", "u-1", "a-1", "u-2", "out-m1", "msg-c1", "out-m2"],
            id="result_the_trim_kept",
        ),
        pytest.param(
            [
                _make_calling_event([_sys, _user1], "c1", uuid="m1"),
                _make_result_event("c1"),
                _make_compaction_event("trim"),
                _make_calling_event([_sys, _user1], uuid="m2"),
                _make_compaction_event("summary"),
                _make_calling_event([_sys, _summary], uuid="m3"),
            ],
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "sys-1", "u-sum", "out-m3"],
            id="summary_after_trim",
        ),
        pytest.param(
            [
                _make_calling_event([_sys, _user1], "call_0", uuid="m1"),
                _make_result_event("call_0", message_id="msg-1", result="ok"),
                _make_compaction_event("trim"),
                _make_calling_event([_sys, _user1, _user2], "call_0", uuid="m2"),
                _make_result_event("call_0", message_id="msg-2", result="ok"),
            ],
            "all",
            ["sys-1", "u-1", "out-m1", "msg-1", "u-2", "out-m2", "msg-2"],
            id="same_call_and_result_after_the_trim",
        ),
        pytest.param(
            _kept_result_rewritten_events(),
            "all",
            [
                *["sys-1", "u-1", "out-m0", "msg-c0", "out-m1"],
                *[m.id for m in _image_result_as_sent()],
                "out-m2",
            ],
            id="result_the_trim_kept_rewritten",
        ),
        pytest.param(
            _edited_again_events(),
            "all",
            [
                *["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-m1"],
                *["out-m3", "msg-c3", "out-m4"],
            ],
            id="edit_edited_again",
        ),
        pytest.param(
            _memory_kept_by_two_trims_events(),
            "all",
            [
                *["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-c2", "out-m3"],
                *["msg-m1", "out-m4", "msg-c4", "out-m5"],
            ],
            id="edit_kept_by_two_trims",
        ),
        pytest.param(
            _overflow_events(),
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "good"],
            id="output_discarded_on_overflow",
        ),
        pytest.param(
            _results_without_tool_events(),
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-c2", "out-m3"],
            id="results_only_in_the_next_input",
        ),
        pytest.param(
            _overflow_then_user_message_events(merged=True),
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "merged", "good"],
            id="user_message_merged_after_the_trim",
        ),
        pytest.param(
            _overflow_then_user_message_events(merged=False),
            "all",
            ["sys-1", "u-1", "out-m1", "msg-c1", "u-2", "u-3", "good"],
            id="user_message_that_starts_with_a_dropped_one",
        ),
        *(
            pytest.param(
                _no_choices_before_trim_events(),
                compaction,
                ["sys-1", "u-1", "out-m1", "msg-c1", "out-m3"],
                id=f"no_choices_before_trim_{compaction}",
            )
            for compaction in ("all", 2)
        ),
    ],
)
def test_messages_a_trim_dropped_are_kept(
    events: list[Event], compaction: Literal["all"] | int, expected: list[str]
) -> None:
    """A trim can keep the start of a conversation and drop messages after it."""
    result = span_messages(events, compaction=compaction)

    assert [m.id for m in result] == expected


async def _inspect_trim(conversation: list[ChatMessage]) -> list[ChatMessage]:
    """Inspect's trim, which removes the orphaned call `c2` from `out-m2`."""
    return await trim_messages(conversation, preserve=0.75)


async def _inspect_trim_and_memory(
    conversation: list[ChatMessage],
) -> list[ChatMessage]:
    """Inspect's trim, then its clearing of the memory call: two edits of `out-m2`."""
    return clear_memory_content(await _inspect_trim(conversation))


async def _drop_first_call_and_clear_memory(
    conversation: list[ChatMessage],
) -> list[ChatMessage]:
    return clear_memory_content([*conversation[:2], *conversation[4:]])


async def _drop_first_call_and_edit_under_a_random_id(
    conversation: list[ChatMessage],
) -> list[ChatMessage]:
    """As inspect_ai 0.3.289 and older edit a message: under a random ID."""
    kept = [*conversation[:2], *conversation[4:]]
    return [
        m.model_copy(update={"id": "random-id"}) if m.id == "out-m2" else m
        for m in kept
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trim",
    [
        pytest.param(_inspect_trim, id="orphaned_call"),
        pytest.param(_drop_first_call_and_clear_memory, id="memory"),
        pytest.param(_inspect_trim_and_memory, id="orphaned_call_and_memory"),
        pytest.param(_drop_first_call_and_edit_under_a_random_id, id="old_log"),
    ],
)
async def test_message_a_trim_edited_appears_once(
    trim: Callable[[list[ChatMessage]], Awaitable[list[ChatMessage]]],
) -> None:
    """A trim can edit a message it keeps, under a new ID.

    `out-m2` calls `memory` (m1), a handoff (h1) and `c2` in parallel. The
    handoff's messages come before the result of `c2`, so Inspect's trim takes
    that result as orphaned and removes `c2` from `out-m2`.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], uuid="m2"
    )
    m2.output.message.tool_calls = [
        ToolCall(id="m1", function="memory", arguments={"file_text": "note"}),
        ToolCall(id="h1", function="transfer_to_helper", arguments={}),
        ToolCall(id="c2", function="bash", arguments={}),
    ]
    helper: list[ChatMessage] = [
        ChatMessageAssistant(content="helper done", id="helper"),
        ChatMessageUser(content="The helper agent finished", id="helper-end"),
    ]
    m3 = _make_calling_event(
        [
            *m2.input,
            m2.output.message,
            *map(_make_result_message, ["m1", "h1"]),
            *helper,
            _make_result_message("c2"),
        ],
        "c3",
        uuid="m3",
    )
    post_input = await trim([*m3.input, m3.output.message, _make_result_message("c3")])
    events: list[Event] = [
        m1,
        _make_result_event("c1"),
        m2,
        *map(_make_result_event, ["m1", "h1", "c2"]),
        m3,
        _make_result_event("c3"),
        _make_compaction_event("trim"),
        _make_calling_event(post_input, uuid="m4"),
    ]

    result = span_messages(events)

    assert "out-m2" not in [m.id for m in post_input]
    assert [m.id for m in result] == [
        *["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-m1", "msg-h1"],
        *["helper", "helper-end", "msg-c2", "out-m3", "msg-c3", "out-m4"],
    ]
    assert result[4] is m2.output.message


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [["a", "h1", "b"], ["h1", "b", "c"], ["b", "h1"]])
async def test_results_of_a_trimmed_turn_keep_the_order_of_their_calls(
    calls: list[str],
) -> None:
    """A handoff runs in parallel with other calls, and a trim follows.

    Inspect's trim takes the results after the handoff's messages as orphaned.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], *calls, uuid="m2"
    )
    conversation = [*m2.input, m2.output.message]
    for call in calls:
        conversation.append(_make_result_message(call))
        if call == "h1":
            conversation += [
                ChatMessageAssistant(content="helper done", id="helper"),
                ChatMessageUser(content="The helper agent finished", id="helper-end"),
            ]
    events: list[Event] = [
        m1,
        _make_result_event("c1"),
        m2,
        *map(_make_result_event, calls),
        _make_compaction_event("trim"),
        _make_calling_event(
            await trim_messages(conversation, preserve=0.75), uuid="m3"
        ),
    ]

    result = span_messages(events)

    assert [m.tool_call_id for m in result if isinstance(m, ChatMessageTool)] == [
        "c1",
        *calls,
    ]


@pytest.mark.asyncio
async def test_messages_a_trim_kept_are_shown_when_calls_reuse_an_id() -> None:
    """Some OpenAI-compatible servers give every call the same ID."""

    def result(n: int) -> ChatMessageTool:
        return _make_result_message("call_0", id=f"msg-{n}", content=f"result {n}")

    conversation: list[ChatMessage] = [_sys, _user1]
    for n in range(1, 4):
        call = _make_calling_event([], "call_0", uuid=f"m{n}").output.message
        conversation += [call, result(n)]
    m4 = _make_calling_event(conversation, "call_0", uuid="m4")
    post_input = await trim_messages(
        [*conversation, m4.output.message, result(4)], preserve=0.6
    )
    events: list[Event] = [
        m4,
        _make_result_event("call_0", message_id="msg-4", result="result 4"),
        _make_compaction_event("trim"),
        _make_calling_event(post_input, uuid="m5"),
    ]

    result_ids = [m.id for m in span_messages(events)]

    assert "out-m1" not in [m.id for m in post_input]
    assert result_ids == [
        *["sys-1", "u-1", "out-m1", "msg-1", "out-m2", "msg-2", "out-m3", "msg-3"],
        *["out-m4", "msg-4", "out-m5"],
    ]


def _as_logged_by_0_3_289(messages: Sequence[ChatMessage]) -> list[ChatMessage]:
    """inspect_ai 0.3.210 to 0.3.289 read input messages back with one ID per content."""
    return [m.model_copy(update={"id": f"{m.role}: {m.text}"}) for m in messages]


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [[], ["call_0"]], ids=["replies", "reused_call"])
async def test_messages_a_trim_dropped_are_kept_when_messages_share_an_id(
    calls: list[str],
) -> None:
    """Eight identical turns, trimmed after every third, where messages share an ID.

    A turn is a reply and a prompt to continue, or a call and its result.
    """
    conversation: list[ChatMessage] = [_sys, _user1]
    model_input = list(conversation)
    events: list[Event] = []
    for n in range(1, 9):
        event = _make_calling_event(
            _as_logged_by_0_3_289(model_input), *calls, uuid=f"m{n}"
        )
        event.output.message.content = "working"
        events.append(event)
        if calls:
            events.append(_make_result_event("call_0", message_id=f"msg-{n}"))
            answer: ChatMessage = _make_result_message("call_0", id=f"msg-{n}")
        else:
            answer = ChatMessageUser(content="go on", id=f"go-{n}")
        conversation += [event.output.message, answer]
        model_input += [event.output.message, answer]
        if n % 3 == 0:
            model_input = await trim_messages(model_input, preserve=0.5)
            events.append(_make_compaction_event("trim"))
    last = _make_calling_event(_as_logged_by_0_3_289(model_input), uuid="m9")

    result = span_messages([*events, last])

    assert [m.text for m in result] == [
        m.text for m in [*conversation, last.output.message]
    ]


def _rebuilt_image_events() -> list[Event]:
    """A trim keeps an image message that each model call rebuilt under a new ID.

    Inspect 0.3.189 and older moved an image out of a tool result this way.
    """

    def image(uuid: str) -> ChatMessage:
        return ChatMessageUser(content=[*_image], id=f"image-{uuid}")

    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], "s1", uuid="m2"
    )
    turn: list[ChatMessage] = [m2.output.message, _make_result_message("s1")]
    m3 = _make_calling_event([*m2.input, *turn, image("m3")], "c3", uuid="m3")
    kept = [*turn, image("m4"), m3.output.message, _make_result_message("c3")]
    events: list[Event] = [m1, _make_result_event("c1"), m2, _make_result_event("s1")]
    events += [m3, _make_result_event("c3"), _make_compaction_event("trim")]
    return [*events, _make_calling_event([_sys, _user1, *kept], uuid="m4")]


def _renamed_call_events(keep: bool) -> list[Event]:
    """Inspect's agent bridge gives the call before a trim a new ID.

    The output has the model's ID, and `agent_tool_call_ids` the one the agent
    received. The trim keeps that turn, or drops it.
    """
    m1 = _make_calling_event([_sys, _user1], "c1", uuid="m1")
    m2 = _make_calling_event(
        [*m1.input, m1.output.message, _make_result_message("c1")], "c1", uuid="m2"
    )
    m2.agent_tool_call_ids = ["fresh"]
    received = m2.output.message.model_copy(
        update={
            "id": "out-m2-agent",
            "tool_calls": [ToolCall(id="fresh", function="bash", arguments={})],
        }
    )
    turn = [received, _make_result_message("fresh")] if keep else [_user2]
    events: list[Event] = [m1, _make_result_event("c1"), m2]
    events += [_make_result_event("fresh"), _make_compaction_event("trim")]
    return [*events, _make_calling_event([_sys, _user1, *turn], uuid="m3")]


@pytest.mark.parametrize(
    "events,expected",
    [
        pytest.param(
            _rebuilt_image_events(),
            ["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-s1", "image"]
            + ["out-m3", "msg-c3", "out-m4"],
            id="image_rebuilt_on_each_call",
        ),
        pytest.param(
            _renamed_call_events(keep=True),
            ["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-fresh", "out-m3"],
            id="renamed_call_kept",
        ),
        pytest.param(
            _renamed_call_events(keep=False),
            ["sys-1", "u-1", "out-m1", "msg-c1", "out-m2", "msg-fresh", "u-2"]
            + ["out-m3"],
            id="renamed_call_dropped",
        ),
    ],
)
def test_message_a_trim_kept_under_another_id_appears_once(
    events: list[Event], expected: list[str]
) -> None:
    result = span_messages(events)

    assert [
        "image" if (m.id or "").startswith("image-") else m.id for m in result
    ] == expected
    answered = [m.tool_call_id for m in result if isinstance(m, ChatMessageTool)]
    called = [
        call.id
        for m in result
        if isinstance(m, ChatMessageAssistant)
        for call in m.tool_calls or []
    ]
    assert answered == called


@pytest.mark.parametrize("compaction", ["last", 1])
def test_last_region_is_only_the_last_model_call(
    compaction: Literal["last"] | int,
) -> None:
    events: list[Event] = [
        _make_calling_event([_user1], "c1", uuid="m1"),
        _make_result_event("c1"),
    ]

    assert [m.id for m in span_messages(events, compaction=compaction)] == [
        "u-1",
        "out-m1",
    ]
    assert span_messages(events, compaction=compaction, split_compactions=True) == [
        span_messages(events, compaction=compaction)
    ]


@pytest.mark.parametrize(
    "fields,expected",
    [
        pytest.param({}, _make_result_message("c1"), id="text"),
        pytest.param(
            {"result": "", "error": ToolCallError("timeout", "Too slow")},
            _make_result_message(
                "c1", content="", error=ToolCallError("timeout", "Too slow")
            ),
            id="error",
        ),
        pytest.param(
            # as importers record a failed call
            {"result": "exit 1", "error": ToolCallError("unknown", "exit 1")},
            _make_result_message("c1", content="exit 1"),
            id="error_is_the_result",
        ),
        pytest.param(
            {"function": "renamed"}, _make_result_message("c1"), id="other_function"
        ),
        pytest.param(
            {"result": ""}, _make_result_message("c1", content=""), id="empty"
        ),
        pytest.param(
            {"result": 42}, _make_result_message("c1", content="42"), id="number"
        ),
        pytest.param(
            {"result": ContentText(text="part")},
            _make_result_message("c1", content=[ContentText(text="part")]),
            id="content",
        ),
        pytest.param(
            {"message_id": None}, _make_result_message("c1", id="m1-c1"), id="no_id"
        ),
        pytest.param({"result": "", "pending": True}, None, id="pending"),
        pytest.param({"result": "", "message_id": None}, None, id="never_answered"),
        pytest.param({"result": "", "failed": True}, None, id="tool_raised"),
        pytest.param(
            {
                "result": "",
                "failed": True,
                "error": ToolCallError("cancelled", "Tool call was cancelled."),
                "message_id": None,
            },
            None,
            id="run_stopped",
        ),
        pytest.param({"id": "c2"}, None, id="other_call"),
    ],
)
def test_message_made_from_a_tool_event(
    fields: dict[str, Any], expected: ChatMessageTool | None
) -> None:
    events: list[Event] = [
        _make_calling_event([_user1], "c1", uuid="m1"),
        _make_result_event("c1", **fields),
    ]

    added = span_messages(events)[2:]

    assert added == ([expected] if expected is not None else [])


def test_result_of_a_call_that_opened_an_agent_span_is_kept() -> None:
    """The tool event is the first event of the span its call opened."""
    agent = _make_timeline_span(
        "Explore",
        [
            _make_result_event("c1"),
            _make_calling_event([_user2], "c9", uuid="agent-m1"),
            _make_result_event("c9"),
        ],
    )
    span = _make_timeline_span(
        "main", [_make_calling_event([_user1], "c1", uuid="m1")], [agent]
    )
    span.content.extend(
        TimelineEvent(event=e)
        for e in (
            _make_compaction_event("summary"),
            _make_calling_event([_summary], uuid="m2"),
        )
    )

    assert [m.id for m in span_messages(span)] == [
        "u-1",
        "out-m1",
        "msg-c1",
        "u-sum",
        "out-m2",
    ]


# -- failed compactions --


def _make_failed_compaction_event(
    type: Literal["summary", "trim", "edit"],
) -> CompactionEvent:
    """A compaction that failed, as inspect_ai's compaction handler logs it.

    The shape (UKGovernmentBEIS/inspect_ai#6939) was captured from a trim
    whose count of the trimmed input failed and a summary whose model call
    failed. The handler's input, and so the next model call's, is unchanged.
    """
    strategies = {
        "summary": "CompactionSummary",
        "trim": "CompactionTrim",
        "edit": "CompactionEdit",
    }
    metadata: dict[str, Any] = {
        "strategy": strategies[type],
        "messages_before": 13,
        "trigger": "forced",
        "error": "RuntimeError('token-count backend unavailable')",
    }
    if type == "summary":
        metadata["error"] = "RuntimeError('summary model failed')"
        metadata["model_events"] = ["summary-call"]
    return CompactionEvent.model_validate(
        {
            "event": "compaction",
            "timestamp": "2024-01-01T00:00:00",
            "type": type,
            "source": "inspect",
            "tokens_before": 1336,
            "tokens_after": None,
            "metadata": metadata,
        }
    )


def test_failed_trim_that_ends_the_span_keeps_the_conversation() -> None:
    """A trim that failed after trimming is not a boundary: the conversation stays."""
    events: list[Event] = [
        _make_model_event([_user1], output_content="Hi there", uuid="m1"),
        _make_failed_compaction_event("trim"),
    ]

    assert [m.text for m in span_messages(events)] == ["Hello", "Hi there"]
    assert span_messages(events, split_compactions=True) == [span_messages(events)]


@pytest.mark.parametrize("type", ["summary", "trim", "edit"])
def test_failed_compaction_does_not_split_the_conversation(
    type: Literal["summary", "trim", "edit"],
) -> None:
    """The calls on both sides of a failed compaction are one region."""
    events: list[Event] = [
        _make_model_event([_user1], output_content="Hi there", uuid="m1"),
        _make_failed_compaction_event(type),
        _make_model_event([_user1, _asst1, _user2], output_content="More", uuid="m2"),
    ]
    conversation = ["Hello", "Hi there", "Continue", "More"]

    assert [m.text for m in span_messages(events)] == conversation
    (region,) = span_messages(events, split_compactions=True)
    assert [m.text for m in region] == conversation


def test_failed_compaction_does_not_count_as_a_region() -> None:
    """compaction=N counts only the compactions that happened."""
    events: list[Event] = [
        _make_model_event([_user1], output_content="Seg 0", uuid="m1"),
        _make_compaction_event(type="summary"),
        _make_model_event([_user2], output_content="Seg 1", uuid="m2"),
        _make_failed_compaction_event("summary"),
        _make_model_event([_user2, _asst2, _user3], output_content="Seg 2", uuid="m3"),
    ]

    result = span_messages(events, compaction=2)

    assert [m.text for m in result] == [
        "Hello",
        "Seg 0",
        "Continue",
        "Here is more",
        "Elaborate",
        "Seg 2",
    ]
    assert result == span_messages(events, compaction="all")


def test_edit_does_not_count_as_a_region_when_merging() -> None:
    """compaction=N counts the boundaries the merge uses: an edit is transparent.

    Split regions are still separated at an edit.
    """
    events: list[Event] = [
        _make_model_event([_user1], output_content="Seg 0", uuid="m1"),
        _make_compaction_event(type="summary"),
        _make_model_event([_user2], output_content="Seg 1", uuid="m2"),
        _make_compaction_event(type="edit"),
        _make_model_event([_user2, _asst2, _user3], output_content="Seg 2", uuid="m3"),
    ]

    result = span_messages(events, compaction=2)

    assert [m.text for m in result] == [
        "Hello",
        "Seg 0",
        "Continue",
        "Here is more",
        "Elaborate",
        "Seg 2",
    ]
    assert result == span_messages(events, compaction="all")
    split = span_messages(events, compaction=2, split_compactions=True)
    assert [[m.text for m in region] for region in split] == [
        ["Continue", "Seg 1"],
        ["Continue", "Here is more", "Elaborate", "Seg 2"],
    ]


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(
            [
                _make_model_event([_user1], uuid="m1"),
                _make_failed_compaction_event("trim"),
            ],
            id="failed_trim_at_end",
        ),
        pytest.param(
            [
                _make_model_event([_user1], uuid="m1"),
                _make_failed_compaction_event("summary"),
                _make_model_event([_user1, _asst1, _user2], uuid="m2"),
            ],
            id="failed_summary",
        ),
        pytest.param(
            [
                _make_model_event([_user1], uuid="m1"),
                _make_compaction_event(type="summary"),
                _make_model_event([_user2], uuid="m2"),
                _make_failed_compaction_event("trim"),
                _make_model_event([_user2, _asst2, _user3], uuid="m3"),
            ],
            id="failed_trim_between_regions",
        ),
        pytest.param(
            [
                _make_model_event([_user1], uuid="m1"),
                _make_compaction_event(type="summary"),
                _make_model_event([_user2], uuid="m2"),
                _make_compaction_event(type="edit"),
                _make_model_event([_user2, _asst2, _user3], uuid="m3"),
            ],
            id="edit_between_regions",
        ),
    ],
)
@pytest.mark.parametrize("compaction", ["all", "last", 2])
def test_selective_loader_reads_the_events_the_merge_uses(
    events: list[Event], compaction: Literal["all", "last"] | int
) -> None:
    """The streaming path loads exactly the model calls `span_messages` reads."""
    from inspect_scout._transcript.timeline_stream import _needed_uuids_for_span

    used = span_conversation(events, compaction=compaction).model_events
    needed = _needed_uuids_for_span(events, compaction=compaction)

    assert needed == {e.uuid for e in used}


def _tool(name: str, description: str = "") -> ToolInfo:
    return ToolInfo(name=name, description=description or f"{name} tool")


def test_span_tools_dedup_last_wins() -> None:
    """Tools are deduped by name across ModelEvents, last definition wins."""
    t_search_v1 = _tool("search", "v1")
    t_search_v2 = _tool("search", "v2")
    t_write = _tool("write")
    events: list[Event] = [
        _make_model_event(input=[_user1], tools=[t_search_v1]),
        _make_tool_event(),  # ignored
        _make_model_event(input=[_user2], tools=[t_search_v2, t_write]),
    ]

    result = span_tools(events)

    assert [t.name for t in result] == ["search", "write"]
    assert result[0].description == "v2"  # last-seen wins
    assert result[1] is t_write


def test_span_tools_from_timeline_span() -> None:
    """Accepts TimelineSpan and extracts tools from its ModelEvents."""
    t_bash = _tool("bash")
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], tools=[t_bash])],
    )

    result = span_tools(span)

    assert result == [t_bash]


def test_span_tools_empty() -> None:
    """No ModelEvents (or none with tools) → empty list."""
    assert span_tools([]) == []
    assert span_tools([_make_model_event(input=[_user1])]) == []


# -- segment_messages / stream_segment_messages tests --
#
# The two segmenters share a behavioral contract, so most tests are
# parametrized over a `segmenter` axis: "batch" runs `segment_messages` on a
# list, "stream" runs `stream_segment_messages` on an async iterator.


async def _make_source(
    msgs: list[ChatMessage],
) -> AsyncIterator[ChatMessage]:
    """Turn a plain list into an async iterator."""
    for msg in msgs:
        yield msg


class _Segmenter(Protocol):
    """Runs one of the two message segmenters over a message list."""

    async def __call__(
        self,
        msgs: list[ChatMessage],
        *,
        model: Model | None = None,
        context_window: int | None = None,
    ) -> list[MessagesSegment]: ...


async def _segment_batch(
    msgs: list[ChatMessage] | list[Event],
    *,
    model: Model | None = None,
    context_window: int | None = None,
) -> list[MessagesSegment]:
    """Collect all MessagesSegment from segment_messages (list input)."""
    model = model or get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in segment_messages(
            msgs,
            messages_as_str=msgs_as_str,
            model=model,
            context_window=context_window,
        )
    ]


async def _segment_stream(
    msgs: list[ChatMessage],
    *,
    model: Model | None = None,
    context_window: int | None = None,
) -> list[MessagesSegment]:
    """Collect all MessagesSegment from stream_segment_messages (async input)."""
    model = model or get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in stream_segment_messages(
            _make_source(msgs),
            messages_as_str=msgs_as_str,
            model=model,
            context_window=context_window,
        )
    ]


segmenter_axis = pytest.mark.parametrize(
    "segmenter",
    [
        pytest.param(_segment_batch, id="batch"),
        pytest.param(_segment_stream, id="stream"),
    ],
)


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_single_segment(segmenter: _Segmenter) -> None:
    """Small message list fits in budget → single MessagesSegment."""
    msgs: list[ChatMessage] = [_user1, _asst1, _user2]
    results = await segmenter(msgs, context_window=10_000)

    assert len(results) == 1
    assert results[0].segment == 0
    assert len(results[0].messages) == 3
    assert results[0].messages[0] is _user1
    assert results[0].messages[1] is _asst1
    assert results[0].messages[2] is _user2


@pytest.mark.anyio
async def test_segment_messages_renders_text() -> None:
    """Rendered text contains [M1], [M2] etc. from message_numbering()."""
    msgs: list[ChatMessage] = [_user1, _asst1]
    results = await _segment_batch(msgs, context_window=10_000)

    assert len(results) == 1
    text = results[0].messages_str
    assert "[M1]" in text
    assert "[M2]" in text


@pytest.mark.anyio
async def test_segment_messages_with_events() -> None:
    """Events with compaction → merged via span_messages, then chunked."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
    ]
    results = await _segment_batch(events, context_window=10_000)

    # Now produces a single merged segment (not two separate segments)
    assert len(results) == 1
    assert results[0].segment == 0
    # Contains messages from both pre and post compaction
    texts = [m.text for m in results[0].messages]
    assert "Hello" in texts  # _user1
    assert "Continue" in texts  # _user2


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_chunking(segmenter: _Segmenter) -> None:
    """Large messages exceeding budget → multiple chunks, numbered continuously."""
    long_text = "word " * 100  # ~100 tokens
    msgs: list[ChatMessage] = [
        ChatMessageUser(content=long_text, id="long-1"),
        ChatMessageUser(content=long_text, id="long-2"),
        ChatMessageUser(content=long_text, id="long-3"),
    ]
    # Set budget so each message is its own segment (budget < single message tokens)
    # 80% of 50 = 40 tokens, each message is ~100+ tokens
    results = await segmenter(msgs, context_window=50)

    assert len(results) == 3
    assert results[0].segment == 0
    assert results[1].segment == 1
    assert results[2].segment == 2
    assert len(results[0].messages) == 1
    assert len(results[1].messages) == 1
    assert len(results[2].messages) == 1
    # Message numbering is continuous across chunks.
    assert "[M1]" in results[0].messages_str
    assert "[M2]" in results[1].messages_str
    assert "[M3]" in results[2].messages_str


@pytest.mark.anyio
async def test_segment_messages_events_with_chunking() -> None:
    """Events with compaction merged then chunked by token budget."""
    long_text = "word " * 100
    events: list[Event] = [
        _make_model_event(
            input=[ChatMessageUser(content=long_text, id="a")],
            output_content=long_text,
        ),
        _make_compaction_event(type="summary"),
        _make_model_event(
            input=[ChatMessageUser(content=long_text, id="b")],
            output_content=long_text,
        ),
    ]
    results = await _segment_batch(events, context_window=50)

    # Messages are merged then chunked — segment counter should be
    # monotonically increasing
    segments = [r.segment for r in results]
    assert segments == sorted(segments)
    assert len(set(segments)) == len(segments)  # All unique
    assert len(results) >= 2  # Merged messages should still exceed budget


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_counts_in_chunks(
    segmenter: _Segmenter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token counting batches messages into chunks, not one call per message."""
    model = get_model("mockllm/model")
    count_calls: list[str] = []
    original_count = model.count_tokens

    async def spy_count_tokens(
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        assert isinstance(input, str)
        count_calls.append(input)
        return await original_count(input, config)

    monkeypatch.setattr(model, "count_tokens", spy_count_tokens)

    msgs: list[ChatMessage] = [
        ChatMessageUser(content=f"Message number {i}", id=f"m-{i}") for i in range(50)
    ]
    results = await segmenter(msgs, model=model, context_window=100_000)

    # All 50 messages fit in a single chunk → a single count_tokens call
    assert len(count_calls) == 1
    assert len(results) == 1
    assert len(results[0].messages) == 50


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_empty_input(segmenter: _Segmenter) -> None:
    """Empty input yields nothing."""
    results = await segmenter([], context_window=10_000)
    assert results == []


@pytest.mark.anyio
@segmenter_axis
async def test_segment_messages_skips_empty_renders(segmenter: _Segmenter) -> None:
    """System messages excluded by default preprocessor are skipped."""
    msgs: list[ChatMessage] = [_sys, _user1]
    results = await segmenter(msgs, context_window=10_000)

    assert len(results) == 1
    assert len(results[0].messages) == 1
    assert results[0].messages[0] is _user1
    assert "[M1]" in results[0].messages_str


# -- stream_segment_messages-only tests --


@pytest.mark.anyio
async def test_stream_segment_messages_releases_early() -> None:
    """First segment is yielded before the source iterator is exhausted."""
    long_text = "word " * 100  # ~100 tokens, forces one message per segment
    total_messages = 6
    read = 0

    async def source() -> AsyncIterator[ChatMessage]:
        nonlocal read
        for i in range(total_messages):
            read += 1
            yield ChatMessageUser(content=long_text, id=f"long-{i}")

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()

    segments_seen = 0
    async for _seg in stream_segment_messages(
        source(),
        messages_as_str=msgs_as_str,
        model=model,
        context_window=50,
    ):
        segments_seen += 1
        if segments_seen == 1:
            # Segment 0 holds the first message; the third is what closed
            # the chunk that overflowed it. Nothing beyond that is read.
            assert read == 3
            break

    assert segments_seen == 1


@pytest.mark.anyio
async def test_stream_segment_messages_equivalence() -> None:
    """Streamed segmentation matches batch segmentation on the same input."""
    msgs: list[ChatMessage] = [
        ChatMessageUser(content=f"Message number {i} " * 10, id=f"m-{i}")
        for i in range(20)
    ]

    batch_results = await _segment_batch(msgs, context_window=500)
    stream_results = await _segment_stream(msgs, context_window=500)

    # Budget should be small enough to force multiple segments.
    assert len(batch_results) >= 3

    # Streamed output equals batch output: same segment indices, same
    # rendered text, same messages.
    assert [seg.segment for seg in stream_results] == [
        seg.segment for seg in batch_results
    ]
    assert [seg.messages_str for seg in stream_results] == [
        seg.messages_str for seg in batch_results
    ]
    assert [seg.messages for seg in stream_results] == [
        seg.messages for seg in batch_results
    ]


# -- timeline_messages tests --


async def _collect_timeline(
    timeline: Timeline | TimelineSpan,
    *,
    context_window: int = 10_000,
    depth: int | None = None,
    include_utility: bool = False,
) -> list[TimelineMessages]:
    """Helper to collect all TimelineMessages from timeline_messages."""
    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[TimelineMessages] = []
    async for seg in timeline_messages(
        timeline,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=context_window,
        depth=depth,
        include_utility=include_utility,
    ):
        results.append(seg)
    return results


@pytest.mark.anyio
async def test_timeline_messages_single_span() -> None:
    """Single span with events → yields TimelineMessages with correct span."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_user1], output_content="Response"),
        ],
    )
    results = await _collect_timeline(span)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)
    assert results[0].span is span
    assert "[M1]" in results[0].messages_str


@pytest.mark.anyio
async def test_timeline_messages_nested_spans() -> None:
    """Child spans visited recursively in depth-first order."""
    child1 = _make_timeline_span(
        "Child1",
        events=[_make_model_event(input=[_user1], output_content="From child1")],
    )
    child2 = _make_timeline_span(
        "Child2",
        events=[_make_model_event(input=[_user2], output_content="From child2")],
    )
    root = _make_timeline_span("Root", children=[child1, child2])

    results = await _collect_timeline(root)

    assert len(results) == 2
    assert results[0].span is child1
    assert results[1].span is child2


@pytest.mark.anyio
async def test_timeline_messages_include_none_skips_utility() -> None:
    """Default filter skips utility spans."""
    utility_span = _make_timeline_span(
        "Helper",
        events=[_make_model_event(input=[_user1], output_content="Utility response")],
        utility=True,
    )
    normal_span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user2], output_content="Normal response")],
    )
    root = _make_timeline_span("Root", children=[utility_span, normal_span])

    results = await _collect_timeline(root)

    assert len(results) == 1
    assert results[0].span is normal_span

    with_utility = await _collect_timeline(root, include_utility=True)

    assert [seg.span for seg in with_utility] == [utility_span, normal_span]
    assert "Utility response" in with_utility[0].messages_str


@pytest.mark.anyio
async def test_timeline_messages_include_none_skips_empty() -> None:
    """Default filter skips container spans with no direct ModelEvents."""
    child = _make_timeline_span(
        "Child",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    container = _make_timeline_span("Container", children=[child])

    results = await _collect_timeline(container)

    assert len(results) == 1
    assert results[0].span is child


@pytest.mark.anyio
async def test_filter_timeline_by_name() -> None:
    """filter_timeline prunes spans not matching the predicate."""
    build_span = _make_timeline_span(
        "Build",
        events=[_make_model_event(input=[_user1], output_content="Building")],
    )
    test_span = _make_timeline_span(
        "Test",
        events=[_make_model_event(input=[_user2], output_content="Testing")],
    )
    root = _make_timeline_span("Root", children=[build_span, test_span])
    tl = Timeline(name="t", description="", root=root)

    filtered = timeline_filter(tl, lambda s: s.name.lower() == "build")
    results = await _collect_timeline(filtered)

    assert len(results) == 1
    assert results[0].span.name == "build"


@pytest.mark.anyio
async def test_filter_timeline_by_span_type() -> None:
    """filter_timeline with span_type predicate."""
    agent_span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Agent response")],
    )
    agent_span.span_type = "agent"
    other_span = _make_timeline_span(
        "Other",
        events=[_make_model_event(input=[_user2], output_content="Other response")],
    )
    root = _make_timeline_span("Root", children=[agent_span, other_span])
    tl = Timeline(name="t", description="", root=root)

    filtered = timeline_filter(tl, lambda s: s.span_type == "agent")
    results = await _collect_timeline(filtered)

    assert len(results) == 1
    assert results[0].span.name == "agent"


def test_filter_timeline_prunes_subtrees() -> None:
    """Non-matching spans and their children are removed."""
    grandchild = _make_timeline_span(
        "Grandchild",
        events=[_make_model_event(input=[_user1], output_content="Deep")],
    )
    parent = _make_timeline_span("Parent", children=[grandchild])
    sibling = _make_timeline_span(
        "Sibling",
        events=[_make_model_event(input=[_user2], output_content="Sibling")],
    )
    root = _make_timeline_span("Root", children=[parent, sibling])
    tl = Timeline(name="t", description="", root=root)

    # Prune "Parent" — grandchild should also be gone
    filtered = timeline_filter(tl, lambda s: s.name != "parent")
    child_spans = [
        item for item in filtered.root.content if isinstance(item, TimelineSpan)
    ]
    assert len(child_spans) == 1
    assert child_spans[0].name == "sibling"


def test_filter_timeline_preserves_events() -> None:
    """TimelineEvent items in parent content are kept after filtering."""
    child = _make_timeline_span(
        "Child",
        events=[_make_model_event(input=[_user1], output_content="Child")],
    )
    root = _make_timeline_span(
        "Root",
        events=[_make_model_event(input=[_user2], output_content="Root event")],
        children=[child],
    )
    tl = Timeline(name="t", description="", root=root)

    # Remove child span — root's own events should remain
    filtered = timeline_filter(tl, lambda s: s.name != "Child")
    events = [item for item in filtered.root.content if isinstance(item, TimelineEvent)]
    assert len(events) >= 1


@pytest.mark.anyio
async def test_timeline_messages_from_timeline_object() -> None:
    """Accepts Timeline (extracts .root)."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)

    results = await _collect_timeline(tl)

    assert len(results) == 1
    assert results[0].span is span


@pytest.mark.anyio
async def test_timeline_messages_depth_1_skips_synthetic_root() -> None:
    """depth=1 yields the outermost scannable spans, not the synthetic root.

    The synthetic root from ``timeline_build`` has no direct ModelEvents
    (events live in agent children). depth=1 must reach the first
    scannable level under that root rather than yielding nothing.
    """
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user1], output_content="From A")],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
    )
    root = _make_timeline_span("Root", children=[a, b])  # no direct events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 2
    assert results[0].span is a
    assert results[1].span is b


@pytest.mark.anyio
async def test_timeline_messages_depth_2_with_synthetic_root() -> None:
    """depth=2 reaches scannable grandchildren under a synthetic root."""
    e = _make_timeline_span(
        "E",
        events=[_make_model_event(input=[_user1], output_content="From E")],
    )
    c = _make_timeline_span(
        "C",
        events=[_make_model_event(input=[_user2], output_content="From C")],
    )
    d = _make_timeline_span(
        "D",
        events=[_make_model_event(input=[_user3], output_content="From D")],
        children=[e],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user1], output_content="From A")],
        children=[c],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[d],
    )
    root = _make_timeline_span("Root", children=[a, b])  # no direct events

    results = await _collect_timeline(root, depth=2)
    assert [r.span.name for r in results] == ["a", "c", "b", "d"]

    results_d1 = await _collect_timeline(root, depth=1)
    assert [r.span.name for r in results_d1] == ["a", "b"]


@pytest.mark.anyio
async def test_timeline_messages_depth_skips_pure_container() -> None:
    """A non-scannable container span does not consume a depth level."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="From agent")],
    )
    container = _make_timeline_span("Container", children=[agent])  # no events
    root = _make_timeline_span("Root", children=[container])  # no events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 1
    assert results[0].span is agent


@pytest.mark.anyio
async def test_timeline_messages_depth_with_utility_in_chain() -> None:
    """Utility spans are transparent for depth counting (and yielding)."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user2], output_content="From agent")],
    )
    util = _make_timeline_span(
        "Util",
        events=[_make_model_event(input=[_user1], output_content="From util")],
        children=[agent],
        utility=True,
    )
    root = _make_timeline_span("Root", children=[util])  # no events

    results = await _collect_timeline(root, depth=1)

    assert len(results) == 1
    assert results[0].span is agent

    # a scanned utility span consumes a depth level
    with_utility = await _collect_timeline(root, depth=1, include_utility=True)

    assert [seg.span for seg in with_utility] == [util]


@pytest.mark.anyio
async def test_timeline_messages_depth_zero_yields_nothing() -> None:
    """depth=0 yields nothing even when scannable spans exist."""
    agent = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="From agent")],
    )
    root = _make_timeline_span("Root", children=[agent])

    results = await _collect_timeline(root, depth=0)

    assert results == []


@pytest.mark.anyio
async def test_timeline_messages_depth_unlimited_matches_none() -> None:
    """A sufficiently large explicit depth matches depth=None."""
    e = _make_timeline_span(
        "E",
        events=[_make_model_event(input=[_user1], output_content="From E")],
    )
    d = _make_timeline_span(
        "D",
        events=[_make_model_event(input=[_user3], output_content="From D")],
        children=[e],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[d],
    )
    root = _make_timeline_span("Root", children=[b])

    none_results = await _collect_timeline(root, depth=None)
    big_results = await _collect_timeline(root, depth=99)

    assert [r.span.name for r in none_results] == [r.span.name for r in big_results]
    assert [r.span.name for r in none_results] == ["b", "d", "e"]


@pytest.mark.anyio
async def test_timeline_messages_depth_nested_agents() -> None:
    """Three-level realistic nesting (top → sub → tool agent)."""
    tool_agent = _make_timeline_span(
        "ToolAgent",
        events=[_make_model_event(input=[_user1], output_content="From tool")],
    )
    sub_agent = _make_timeline_span(
        "SubAgent",
        events=[_make_model_event(input=[_user2], output_content="From sub")],
        children=[tool_agent],
    )
    top_agent = _make_timeline_span(
        "TopAgent",
        events=[_make_model_event(input=[_user3], output_content="From top")],
        children=[sub_agent],
    )
    root = _make_timeline_span("Root", children=[top_agent])  # no events

    d1 = await _collect_timeline(root, depth=1)
    d2 = await _collect_timeline(root, depth=2)
    d3 = await _collect_timeline(root, depth=3)

    assert [r.span.name for r in d1] == ["topagent"]
    assert [r.span.name for r in d2] == ["topagent", "subagent"]
    assert [r.span.name for r in d3] == ["topagent", "subagent", "toolagent"]


@pytest.mark.anyio
async def test_timeline_messages_depth_does_not_descend_below_yielded_span() -> None:
    """When a span is yielded at the depth limit, its subtree is not walked."""
    c = _make_timeline_span(
        "C",
        events=[_make_model_event(input=[_user1], output_content="From C")],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user2], output_content="From B")],
        children=[c],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user3], output_content="From A")],
        children=[b],
    )
    root = _make_timeline_span("Root", children=[a])

    results = await _collect_timeline(root, depth=1)

    assert [r.span.name for r in results] == ["a"]


@pytest.mark.anyio
async def test_timeline_messages_depth_branches_independent() -> None:
    """Depth applies per-branch, not as a global count."""
    a1 = _make_timeline_span(
        "A1",
        events=[_make_model_event(input=[_user1], output_content="From A1")],
    )
    b1 = _make_timeline_span(
        "B1",
        events=[_make_model_event(input=[_user2], output_content="From B1")],
    )
    a = _make_timeline_span(
        "A",
        events=[_make_model_event(input=[_user3], output_content="From A")],
        children=[a1],
    )
    b = _make_timeline_span(
        "B",
        events=[_make_model_event(input=[_user1], output_content="From B")],
        children=[b1],
    )
    root = _make_timeline_span("Root", children=[a, b])

    d1 = await _collect_timeline(root, depth=1)
    d2 = await _collect_timeline(root, depth=2)

    assert [r.span.name for r in d1] == ["a", "b"]
    assert [r.span.name for r in d2] == ["a", "a1", "b", "b1"]


# -- transcript_messages tests --


@pytest.mark.anyio
async def test_transcript_messages_with_timelines() -> None:
    """Dispatches to timeline_messages when timelines present."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)
    transcript = Transcript(
        transcript_id="t1",
        messages=[_user1],
        timelines=[tl],
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)


@pytest.mark.anyio
async def test_transcript_messages_with_events() -> None:
    """Dispatches to timeline_messages when events are present."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Response"),
    ]
    transcript = Transcript(
        transcript_id="t2",
        messages=[_user1],
        events=events,
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert isinstance(results[0], TimelineMessages)


@pytest.mark.anyio
async def test_transcript_messages_with_messages_only() -> None:
    """Dispatches to segment_messages with messages."""
    transcript = Transcript(
        transcript_id="t3",
        messages=[_user1, _asst1],
    )

    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    results: list[MessagesSegment] = []
    async for seg in transcript_messages(
        transcript,
        messages_as_str=msgs_as_str,
        model=model,
        context_window=10_000,
    ):
        results.append(seg)

    assert len(results) == 1
    assert not isinstance(results[0], TimelineMessages)


async def _collect_transcript(
    transcript: Transcript, *, timeline: str | None = None
) -> list[MessagesSegment]:
    model = get_model("mockllm/model")
    msgs_as_str, _ = message_numbering()
    return [
        seg
        async for seg in transcript_messages(
            transcript,
            messages_as_str=msgs_as_str,
            model=model,
            context_window=10_000,
            timeline=timeline,
        )
    ]


def _two_timeline_transcript() -> Transcript:
    first = Timeline(
        name="First",
        description="",
        root=_make_timeline_span(
            "Agent",
            events=[_make_model_event(input=[_user1], output_content="From first")],
        ),
    )
    second = Timeline(
        name="Second",
        description="",
        root=_make_timeline_span(
            "Agent",
            events=[_make_model_event(input=[_user1], output_content="From second")],
        ),
    )
    return Transcript(
        transcript_id="t4",
        messages=[_user1],
        timelines=[first, second],
    )


@pytest.mark.anyio
async def test_transcript_messages_timeline_by_name() -> None:
    """Selects the named timeline; None still uses the first."""
    transcript = _two_timeline_transcript()

    named = await _collect_transcript(transcript, timeline="Second")
    assert len(named) == 1
    assert "From second" in named[0].messages_str

    default = await _collect_transcript(transcript)
    assert len(default) == 1
    assert "From first" in default[0].messages_str


@pytest.mark.anyio
async def test_transcript_messages_timeline_not_found() -> None:
    """Unknown timeline name raises ValueError listing available names."""
    transcript = _two_timeline_transcript()

    with pytest.raises(ValueError, match=r"'Missing' not found.*First.*Second"):
        await _collect_transcript(transcript, timeline="Missing")


@pytest.mark.anyio
async def test_transcript_messages_timeline_with_events() -> None:
    """Events-only transcripts match against the synthetic timeline's name."""
    transcript = Transcript(
        transcript_id="t5",
        messages=[_user1],
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )

    results = await _collect_transcript(transcript, timeline="Default")
    assert len(results) == 1

    with pytest.raises(ValueError, match="'Missing' not found"):
        await _collect_transcript(transcript, timeline="Missing")


@pytest.mark.anyio
async def test_transcript_messages_timeline_with_messages_only() -> None:
    """Naming a timeline on a messages-only transcript raises ValueError."""
    transcript = Transcript(
        transcript_id="t6",
        messages=[_user1, _asst1],
    )

    with pytest.raises(ValueError, match="no timelines"):
        await _collect_transcript(transcript, timeline="Default")


# -- span_messages split_compactions tests --


def test_split_compactions_no_compaction() -> None:
    """No CompactionEvents → single region with last ModelEvent's messages."""
    span = _make_timeline_span(
        "Agent",
        events=[
            _make_model_event(input=[_sys, _user1], output_content="First"),
            _make_model_event(
                input=[_sys, _user1, _asst1, _user2], output_content="Second"
            ),
        ],
    )

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _sys
    assert regions[0][1] is _user1
    assert regions[0][2] is _asst1
    assert regions[0][3] is _user2
    assert regions[0][-1].text == "Second"
    assert len(regions[0]) == 5


def test_split_compactions_summary() -> None:
    """Two summary compactions → three regions."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Seg 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Seg 1"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user3], output_content="Seg 2"),
    ]
    span = _make_timeline_span("Agent", events=events)

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 3
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Seg 0"
    assert regions[1][0] is _user2
    assert regions[1][-1].text == "Seg 1"
    assert regions[2][0] is _user3
    assert regions[2][-1].text == "Seg 2"


def test_split_compactions_empty() -> None:
    """No ModelEvents → empty list."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_compaction_event(type="summary")],
    )

    regions = span_messages(span, split_compactions=True)

    assert regions == []


def test_split_compactions_timeline_span() -> None:
    """Accepts TimelineSpan directly."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Response"


def test_split_compactions_timeline() -> None:
    """Accepts Timeline (extracts .root)."""
    span = _make_timeline_span(
        "Agent",
        events=[_make_model_event(input=[_user1], output_content="Response")],
    )
    tl = Timeline(name="Default", description="", root=span)

    regions = span_messages(tl, split_compactions=True)

    assert len(regions) == 1
    assert regions[0][0] is _user1
    assert regions[0][-1].text == "Response"


def test_split_compactions_mixed_types() -> None:
    """Mix of summary/trim/edit compactions all create region boundaries."""
    events: list[Event] = [
        _make_model_event(input=[_user1], output_content="Region 0"),
        _make_compaction_event(type="summary"),
        _make_model_event(input=[_user2], output_content="Region 1"),
        _make_compaction_event(type="trim"),
        _make_model_event(input=[_user3], output_content="Region 2"),
        _make_compaction_event(type="edit"),
        _make_model_event(input=[_sys], output_content="Region 3"),
    ]
    span = _make_timeline_span("Agent", events=events)

    regions = span_messages(span, split_compactions=True)

    assert len(regions) == 4
    assert regions[0][-1].text == "Region 0"
    assert regions[1][-1].text == "Region 1"
    assert regions[2][-1].text == "Region 2"
    assert regions[3][-1].text == "Region 3"
